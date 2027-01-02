"""v3 → v4 轻量升级迁移与当前实体校验（零兼容负担，拒绝 pre-v3）。

处理内容：
1. 校验 `.repo_template/entity_schema.json` 为 v3 或 v4（v1/v2 直接拒绝），v3 升级为 v4；
2. 清理 `$GIT_COMMON_DIR/repo_template/goal_queue.json` 与 `ledger.jsonl.bak.*`；
3. 清理 `ledger.jsonl` 中缺标准 `event` 键的早期手工畸形行；
4. 清理 `.claude/skills/` 下的受管软链（若目录已空连同空父目录一并移除，绝不删用户自有文件）；
5. 将 `docs/specs/*.md` 中的旧 `tasks:` 列表回填到对应 `docs/tasks/tNNNN_*/progress.md` 的 `spec` front matter，
   并将 `docs/specs/*.md` front matter 收敛为 `slug` + `status` 两键；
6. 补齐存量 `docs/tasks/tNNNN_*/progress.md` 缺失的 `spec: ""` 键。
"""

import json
import re
from pathlib import Path

from repo_persistence import context as task_ctx
from repo_persistence.markdown import (
    atomic_write_text,
    parse_front_matter_text,
    write_front_matter,
)
from repo_domain.entity import (
    SCHEMA_PATH,
    SCHEMA_VERSION,
    V3_SCHEMA_VERSION,
    classify_schema,
    schema_document,
)
from repo_services.specs import (
    SPEC_FM_KEYS,
    SPEC_STATUSES,
    parse_spec_slug_list,
    render_spec_text,
    validate_specs,
)
from repo_services.spikes import validate_spike_metadata
from repo_persistence.task_store import scan_tasks

from . import context as ctx
from .common import _git

_FINDING_NAME_RE = re.compile(rf"^(d{task_ctx.CANONICAL_4DIGIT_RE})_([a-z][a-z0-9_]*)\.md$")
_FINDING_ALLOWED_KEYS = frozenset({"did", "slug", "created_at", "created_at_source"})
_SPIKE_DIR_RE = re.compile(rf"^(s{task_ctx.CANONICAL_4DIGIT_RE})_([a-z][a-z0-9_]*)$")
_TASK_BRANCH_ANY_RE = re.compile(r"^t\d{3,4}_[a-z][a-z0-9_]*$")
_V3_TASK_MD_SPEC_LINE_RE = re.compile(r"^\s*-\s*关联\s*spec\s*[:：]\s*(.+?)\s*$", re.MULTILINE)
_SPEC_PATH_TOKEN_RE = re.compile(r"docs/specs/([a-z][a-z0-9_]*)\.md")
_V3_LONG_TERM_DOC_BOILERPLATE = (
    "在 active spec 的 front matter `tasks` 清单中登记当前 tid（`task.py specs --json`）；"
    "无长期 spec 变更时写 `- specs_index: not_applicable: 具体原因`。"
    "正式 spike 须有 report、现存 finding、采纳结论、后续 tid 或无需后续理由；finish 会检查这些引用。"
)
_V4_LONG_TERM_DOC_BOILERPLATE = (
    "涉及长期需求规格时，在 front matter `spec` 字段填写对应 active spec 的 `<slug>`"
    "（多个以逗号分隔，见 `task.py specs --json`）并按需更新对应 spec 正文；"
    "不触及长期规格的修复或重构留空 `spec: \"\"` 即可。"
    "正式 spike 须有 report、现存 finding、采纳结论、后续 tid 或无需后续理由；finish 会检查这些引用。"
)


def v4_state_roots(sync: ctx.SyncContext) -> tuple[str, ...]:
    """动态枚举 v4-cleanup 将修改/删除的全部 common state 文件，确保全部纳入事务快照。"""
    state_dir = sync.state_path.parent
    roots = ["goal_queue.json", "ledger.jsonl"]
    if state_dir.is_dir():
        for bak in sorted(state_dir.glob("ledger.jsonl.bak.*")):
            roots.append(bak.name)
    return tuple(roots)


def _default_branch_ref(sync: ctx.SyncContext) -> str:
    """解析主干默认分支完整 ref（优先 refs/heads/<default_branch>，兜底 HEAD）。"""
    from repo_persistence.git_runner import default_branch

    repo = task_ctx.RepoContext.for_root(sync.consumer)
    try:
        base = default_branch(repo=repo)
    except task_ctx.TaskDataError:
        base = ""
    if base:
        full_ref = f"refs/heads/{base}"
        check = _git(sync.consumer, "show-ref", "--verify", "--quiet", full_ref)
        if check.returncode == 0:
            return full_ref
    return "HEAD"


def unmerged_task_branches(sync: ctx.SyncContext) -> list[str]:
    """返回尚未合入主干默认分支的本地 task 分支（兼容 3 位与 4 位任务分支名，不受同名 tag 干扰）。"""
    result = _git(sync.consumer, "for-each-ref", "--format=%(refname)", "refs/heads/")
    if result.returncode != 0:
        raise ctx.SyncError(f"无法枚举本地分支：{result.stderr.strip()}")
    target_ref = _default_branch_ref(sync)
    head_sym = _git(sync.consumer, "symbolic-ref", "--quiet", "HEAD")
    head_branch = (
        head_sym.stdout.strip().removeprefix("refs/heads/")
        if head_sym.returncode == 0 and head_sym.stdout.strip().startswith("refs/heads/")
        else ""
    )
    unmerged: list[str] = []
    for raw_ref in sorted(line.strip() for line in result.stdout.splitlines() if line.strip()):
        if not raw_ref.startswith("refs/heads/"):
            continue
        branch = raw_ref.removeprefix("refs/heads/")
        if not _TASK_BRANCH_ANY_RE.fullmatch(branch):
            continue
        if branch == head_branch and f"refs/heads/{branch}" != target_ref:
            unmerged.append(branch)
            continue
        merged = _git(sync.consumer, "merge-base", "--is-ancestor", raw_ref, target_ref)
        if merged.returncode == 1:
            unmerged.append(branch)
        elif merged.returncode != 0:
            raise ctx.SyncError(
                f"无法检查分支 {branch} 是否已合入 {target_ref}：{merged.stderr.strip()}"
            )
    return unmerged


def registered_worktrees(sync: ctx.SyncContext) -> list[str]:
    """返回除主工作区外的已登记 worktree 列表。"""
    result = _git(sync.consumer, "worktree", "list", "--porcelain")
    if result.returncode != 0:
        raise ctx.SyncError(f"无法检查 worktree：{result.stderr.strip()}")
    entries = []
    current: dict[str, str] = {}
    for line in result.stdout.splitlines() + [""]:
        if not line:
            if current.get("worktree"):
                entries.append(current)
            current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    primary = str(sync.consumer.resolve())
    extra = [item for item in entries if str(Path(item["worktree"]).resolve()) != primary]
    return [item.get("branch", item["worktree"]) for item in extra]


def _check_schema_version(sync: ctx.SyncContext) -> int:
    path = sync.consumer / SCHEMA_PATH
    if path.is_symlink():
        raise ctx.SyncError(f"{SCHEMA_PATH} 不能是软链")
    if not path.exists():
        raise ctx.SyncError(
            f"缺失 {SCHEMA_PATH}；本版本仅支持从 entity_schema v{V3_SCHEMA_VERSION} 升级至 v{SCHEMA_VERSION}"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ctx.SyncError(f"无法解析 {SCHEMA_PATH}：{error}") from error
    try:
        is_current = classify_schema(data, source=SCHEMA_PATH)
    except task_ctx.TaskDataError as error:
        raise ctx.SyncError(str(error)) from error
    return SCHEMA_VERSION if is_current else V3_SCHEMA_VERSION


def _malformed_ledger_lines(ledger_path: Path) -> tuple[list[str], int]:
    """返回 (合法保留行, 被过滤的缺 event 键畸形行数量)；非对象或非法 event 值 fail-closed。"""
    if not ledger_path.is_file():
        return [], 0
    kept: list[str] = []
    dropped = 0
    with ledger_path.open("r", encoding="utf-8") as fh:
        for lineno, raw_line in enumerate(fh, 1):
            raw = raw_line.rstrip("\r\n")
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError as error:
                raise ctx.SyncError(f"ledger.jsonl:{lineno} JSON 损坏：{error}") from error
            if not isinstance(obj, dict):
                raise ctx.SyncError(
                    f"ledger.jsonl:{lineno} 不是 JSON 对象（拒绝静默丢弃）：{type(obj).__name__}"
                )
            if "event" not in obj:
                dropped += 1
                continue
            event_val = obj["event"]
            if not isinstance(event_val, str) or not event_val.strip():
                raise ctx.SyncError(
                    f"ledger.jsonl:{lineno} event 字段非法（{event_val!r}），拒绝静默丢弃"
                )
            kept.append(raw)
    return kept, dropped


def _managed_claude_links(sync: ctx.SyncContext) -> list[Path]:
    claude_root = sync.consumer / ".claude"
    if claude_root.is_symlink():
        raise ctx.SyncError(".claude 不能是软链目录（拒绝跟随软链清理）")
    claude_dir = sync.skills_claude
    if claude_dir.is_symlink():
        raise ctx.SyncError(".claude/skills 不能是软链目录（拒绝跟随软链清理）")
    if not claude_dir.exists() or not claude_dir.is_dir():
        return []
    skills_src_resolved = sync.skills_src.resolve()
    managed: list[Path] = []
    for item in sorted(claude_dir.iterdir()):
        if not item.is_symlink():
            continue
        try:
            target = item.resolve(strict=False)
            if target != skills_src_resolved and target.is_relative_to(skills_src_resolved):
                managed.append(item)
        except (OSError, ValueError):
            continue
    return managed


def _legacy_spec_upgrades(sync: ctx.SyncContext) -> tuple[list[tuple[Path, str, str, str]], dict[str, list[str]]]:
    """扫描含旧 tasks 字段的 docs/specs/*.md，返回 (重写计划, tid -> [spec_slug])。"""
    specs_dir = sync.consumer / "docs/specs"
    if not specs_dir.is_dir():
        return [], {}
    rewrites: list[tuple[Path, str, str, str]] = []
    tid_to_specs: dict[str, list[str]] = {}
    for path in sorted(specs_dir.glob("*.md")):
        if path.is_symlink():
            raise ctx.SyncError(f"spec 不能是软链：{sync.rel(path)}")
        text = path.read_text(encoding="utf-8")
        try:
            fm, body = parse_front_matter_text(text, source=sync.rel(path))
        except task_ctx.TaskDataError as error:
            raise ctx.SyncError(str(error)) from error
        extra = set(fm) - SPEC_FM_KEYS
        if not extra:
            continue
        if extra != {"tasks"}:
            raise ctx.SyncError(
                f"{sync.rel(path)}: front matter 包含未知字段：{', '.join(sorted(extra))}"
            )
        slug = str(fm.get("slug", "")).strip()
        status = str(fm.get("status", "")).strip()
        if not slug or slug != path.stem or not task_ctx.SLUG_RE.fullmatch(slug):
            raise ctx.SyncError(f"{sync.rel(path)}: slug 非法或与文件名不符：{slug!r}")
        if status not in SPEC_STATUSES:
            raise ctx.SyncError(f"{sync.rel(path)}: status 非法：{status!r}")
        raw_tasks = str(fm.get("tasks", "")).strip()
        if raw_tasks.startswith("[") and raw_tasks.endswith("]"):
            raw_tasks = raw_tasks[1:-1]
        tokens = [t.strip() for t in raw_tasks.split(",") if t.strip()]
        if not tokens:
            raise ctx.SyncError(f"{sync.rel(path)}: 旧 tasks 字段不能为空")
        seen_tokens: set[str] = set()
        for token in tokens:
            if token in seen_tokens:
                raise ctx.SyncError(f"{sync.rel(path)}: 旧 tasks 字段包含重复项：{token!r}")
            seen_tokens.add(token)
            if token == "baseline":
                continue
            if not task_ctx.TID_RE.fullmatch(token):
                raise ctx.SyncError(
                    f"{sync.rel(path)}: 旧 tasks 字段包含非法项 {token!r}（仅允许四位 tNNNN 或 baseline）"
                )
            tid_to_specs.setdefault(token, [])
            if slug not in tid_to_specs[token]:
                tid_to_specs[token].append(slug)
        rewrites.append((path, slug, status, body))

    # 校验所有被引用的 tid 均存在于当前 docs/tasks/，防止剥离 tasks 后静默丢弃悬空关联
    if tid_to_specs:
        existing_tids: set[str] = set()
        tasks_dir = sync.consumer / "docs/tasks"
        if tasks_dir.is_dir():
            for entry in tasks_dir.iterdir():
                progress = entry / task_ctx.PROGRESS_FILE
                if (
                    not entry.is_dir()
                    or entry.is_symlink()
                    or entry.name.startswith(".tmp_")
                    or not progress.is_file()
                    or progress.is_symlink()
                ):
                    continue
                try:
                    tfm, _ = parse_front_matter_text(progress.read_text(encoding="utf-8"), source=sync.rel(progress))
                except task_ctx.TaskDataError:
                    continue
                tid_val = str(tfm.get("tid", "")).strip()
                if task_ctx.TID_RE.fullmatch(tid_val):
                    existing_tids.add(tid_val)
        dangling = sorted(tid for tid in tid_to_specs if tid not in existing_tids)
        if dangling:
            details = ", ".join(f"{tid}（引用自 {'/'.join(tid_to_specs[tid])}）" for tid in dangling)
            raise ctx.SyncError(
                f"docs/specs 旧 tasks 字段引用了不存在的 task（拒绝静默丢弃关联）：{details}；"
                "请先核对并修正对应 spec 的 tasks 字段后再升级"
            )
    return rewrites, tid_to_specs


def _all_spec_statuses(sync: ctx.SyncContext) -> dict[str, str]:
    """读取 docs/specs/*.md 的 {slug: status}（兼容待迁移的旧 tasks 字段）。"""
    specs_dir = sync.consumer / "docs/specs"
    if specs_dir.is_symlink():
        raise ctx.SyncError("docs/specs 不能是软链目录")
    if not specs_dir.is_dir():
        return {}
    statuses: dict[str, str] = {}
    for path in sorted(specs_dir.glob("*.md")):
        if path.is_symlink():
            raise ctx.SyncError(f"spec 不能是软链：{sync.rel(path)}")
        try:
            fm, _ = parse_front_matter_text(path.read_text(encoding="utf-8"), source=sync.rel(path))
        except (task_ctx.TaskDataError, OSError, UnicodeDecodeError) as error:
            raise ctx.SyncError(str(error)) from error
        slug = str(fm.get("slug", "")).strip()
        status = str(fm.get("status", "")).strip()
        if slug and status in SPEC_STATUSES:
            statuses[slug] = status
    return statuses


def _task_md_declared_specs(task_md: Path, *, sync: ctx.SyncContext) -> list[str]:
    """仅从 v3 task.md 的 `## 上下文区` 可见正文（跳过围栏代码块与引用块）提取 `- 关联 spec：docs/specs/<slug>.md`（#19）。"""
    from repo_persistence.markdown import _extract_markdown_section, _visible_markdown_lines

    if task_md.is_symlink():
        raise ctx.SyncError(f"task.md 不能是软链：{sync.rel(task_md)}")
    if not task_md.is_file():
        return []
    text = task_md.read_text(encoding="utf-8")
    context_section = _extract_markdown_section(text, 2, "上下文区")
    if not context_section:
        return []
    found: list[str] = []
    for line in _visible_markdown_lines(context_section):
        match = _V3_TASK_MD_SPEC_LINE_RE.match(line)
        if not match:
            continue
        value = match.group(1).strip()
        if not value or value in ("无", "无。") or "{" in value:
            continue
        for spec_match in _SPEC_PATH_TOKEN_RE.finditer(value):
            slug = spec_match.group(1)
            if slug not in found:
                found.append(slug)
    return found


def _validate_task_spec_targets(
    slugs: list[str],
    status: str,
    spec_statuses: dict[str, str],
    *,
    source: str,
) -> None:
    if not slugs:
        return
    is_terminal = status in task_ctx.TERMINAL_STATUSES
    for slug in slugs:
        if slug not in spec_statuses:
            raise ctx.SyncError(
                f"{source}: spec 引用了不存在的 docs/specs/{slug}.md；请先核对并修正"
            )
        if not is_terminal and spec_statuses[slug] != "active":
            raise ctx.SyncError(
                f"{source}: 非终态任务（status={status!r}）引用了已退役 spec：{slug}（status={spec_statuses[slug]!r}）"
            )


def _tasks_needing_spec_key(
    sync: ctx.SyncContext,
    tid_to_specs: dict[str, list[str]],
    *,
    is_v3_upgrade: bool = False,
) -> list[tuple[Path, dict, str]]:
    tasks_dir = sync.consumer / "docs/tasks"
    if tasks_dir.is_symlink():
        raise ctx.SyncError("docs/tasks 不能是软链目录")
    if not tasks_dir.is_dir():
        return []
    spec_statuses = _all_spec_statuses(sync)
    updates: list[tuple[Path, dict, str]] = []
    for entry in sorted(tasks_dir.iterdir()):
        if entry.is_symlink():
            raise ctx.SyncError(f"task 目录不能是软链：{sync.rel(entry)}")
        if not entry.is_dir() or entry.name.startswith(".tmp_"):
            continue
        progress = entry / task_ctx.PROGRESS_FILE
        if progress.is_symlink():
            raise ctx.SyncError(f"progress.md 不能是软链：{sync.rel(progress)}")
        if not progress.is_file():
            continue
        text = progress.read_text(encoding="utf-8")
        try:
            fm, body = parse_front_matter_text(text, source=sync.rel(progress))
        except task_ctx.TaskDataError as error:
            raise ctx.SyncError(str(error)) from error
        tid = str(fm.get("tid", ""))
        status = str(fm.get("status", ""))
        existing = parse_spec_slug_list(fm.get("spec", ""), source=sync.rel(progress))
        from_specs = tid_to_specs.get(tid, [])
        # #18：旧 task.md 正文 `- 关联 spec：` 仅在 v3 -> v4 一次性升级阶段提取；v4 仓只认 progress.md 单向声明
        from_task_md = _task_md_declared_specs(entry / "task.md", sync=sync) if is_v3_upgrade else []
        merged = list(existing)
        for slug in (*from_specs, *from_task_md):
            if slug not in merged:
                merged.append(slug)
        _validate_task_spec_targets(merged, status, spec_statuses, source=sync.rel(progress))
        merged_str = ",".join(merged)
        new_body = body
        if _V3_LONG_TERM_DOC_BOILERPLATE in new_body:
            new_body = new_body.replace(
                _V3_LONG_TERM_DOC_BOILERPLATE,
                _V4_LONG_TERM_DOC_BOILERPLATE,
            )
        if "spec" not in fm or fm.get("spec", "") != merged_str or new_body != body:
            new_fm = dict(fm)
            new_fm["spec"] = merged_str
            updates.append((progress, new_fm, new_body))
    return updates


def v4_migration_status(sync: ctx.SyncContext) -> list[str]:
    findings: list[str] = []
    version = _check_schema_version(sync)
    is_v3_upgrade = version == V3_SCHEMA_VERSION
    if is_v3_upgrade:
        findings.append(f"{SCHEMA_PATH} 需由 v{V3_SCHEMA_VERSION} 升至 v{SCHEMA_VERSION}")

    state_dir = sync.state_path.parent
    goal_file = state_dir / "goal_queue.json"
    if goal_file.exists() or goal_file.is_symlink():
        findings.append("清理已退役状态文件 goal_queue.json")
    if state_dir.is_dir():
        baks = sorted(state_dir.glob("ledger.jsonl.bak.*"))
        if baks:
            findings.append(f"清理 {len(baks)} 个历史 ledger 备份文件")
        _, dropped = _malformed_ledger_lines(state_dir / "ledger.jsonl")
        if dropped:
            findings.append(f"清理 ledger.jsonl 中 {dropped} 行缺 event 字段的历史畸形记录")

    claude_links = _managed_claude_links(sync)
    if claude_links:
        findings.append(f"清理 {len(claude_links)} 条已退役 .claude/skills 受管软链")

    spec_rewrites, tid_to_specs = _legacy_spec_upgrades(sync)
    if spec_rewrites:
        findings.append(f"升级 {len(spec_rewrites)} 份 docs/specs/*.md 为两键 front matter（回填任务 spec）")
    task_updates = _tasks_needing_spec_key(sync, tid_to_specs, is_v3_upgrade=is_v3_upgrade)
    if task_updates:
        findings.append(f"为 {len(task_updates)} 个 task progress.md 补齐/回填 spec 字段")
    return findings


def migrate_v4(sync: ctx.SyncContext, *, write: bool = True) -> list[str]:
    findings = v4_migration_status(sync)
    if not write or not findings:
        return findings

    reports: list[str] = []
    version = _check_schema_version(sync)
    is_v3_upgrade = version == V3_SCHEMA_VERSION
    if is_v3_upgrade:
        atomic_write_text(
            sync.consumer / SCHEMA_PATH,
            json.dumps(schema_document(), ensure_ascii=False, indent=2) + "\n",
        )
        reports.append(f"{SCHEMA_PATH} 已升至 v{SCHEMA_VERSION}")

    state_dir = sync.state_path.parent
    goal_file = state_dir / "goal_queue.json"
    if goal_file.exists() or goal_file.is_symlink():
        goal_file.unlink()
        reports.append("已删除退役状态文件 goal_queue.json")
    if state_dir.is_dir():
        from repo_persistence.transaction_store import SYNC_TRANSACTION_DIR, state_transaction

        active_txn = state_transaction(sync.consumer, SYNC_TRANSACTION_DIR).read()
        registered_state = (
            set((active_txn.get("state_paths") or {}).keys())
            if isinstance(active_txn, dict) and active_txn.get("status") in ("preparing", "applying")
            else None
        )
        for bak in sorted(state_dir.glob("ledger.jsonl.bak.*")):
            if registered_state is not None and bak.name not in registered_state:
                raise ctx.SyncError(
                    f"检测到事务快照外新增的历史备份 {bak.name}（TOCTOU 防护）；"
                    "拒绝无快照删除，请重新运行 apply"
                )
            bak.unlink()
            reports.append(f"已删除历史备份 {bak.name}")
        ledger_path = state_dir / "ledger.jsonl"
        kept, dropped = _malformed_ledger_lines(ledger_path)
        if dropped:
            content = ("\n".join(kept) + "\n") if kept else ""
            atomic_write_text(ledger_path, content)
            reports.append(f"已清理 ledger.jsonl 中 {dropped} 行畸形记录")

    claude_links = _managed_claude_links(sync)
    for link in claude_links:
        link.unlink()
    if claude_links:
        reports.append(f"已清理 {len(claude_links)} 条 .claude/skills 受管软链")
        for candidate in (sync.skills_claude, sync.consumer / ".claude"):
            if candidate.is_dir() and not candidate.is_symlink() and not any(candidate.iterdir()):
                candidate.rmdir()

    spec_rewrites, tid_to_specs = _legacy_spec_upgrades(sync)
    task_updates = _tasks_needing_spec_key(sync, tid_to_specs, is_v3_upgrade=is_v3_upgrade)
    for progress_path, new_fm, body in task_updates:
        write_front_matter(progress_path, new_fm, body)
    if task_updates:
        reports.append(f"已为 {len(task_updates)} 个 task progress.md 补齐/回填 spec 字段")

    for spec_path, slug, status, body in spec_rewrites:
        atomic_write_text(spec_path, render_spec_text(slug, status, body))
    if spec_rewrites:
        reports.append(f"已将 {len(spec_rewrites)} 份 docs/specs/*.md 收敛为两键 front matter")

    return reports


def validate_findings_and_spikes(sync: ctx.SyncContext) -> None:
    """校验 findings 与 spikes 实体结构、软链禁用与 front matter 身份一致性（供 preflight 与验收共用）。"""
    for rel in ("docs/findings", "docs/spikes"):
        base = sync.consumer / rel
        if base.is_symlink():
            raise ctx.SyncError(f"{rel} 不能是软链目录")
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if child.is_symlink():
                    raise ctx.SyncError(f"实体路径不能是软链：{sync.rel(child)}")

    findings_dir = sync.consumer / "docs/findings"
    if findings_dir.is_dir():
        seen_d: set[str] = set()
        for path in sorted(findings_dir.iterdir()):
            if path.is_dir() and not path.name.startswith(".tmp_"):
                raise ctx.SyncError(f"finding 目录禁止嵌套目录：{sync.rel(path)}")
            if not path.is_file() or not path.name.startswith("d") or path.name == ".gitkeep":
                continue
            m = _FINDING_NAME_RE.fullmatch(path.name)
            if not m:
                raise ctx.SyncError(f"{sync.rel(path)} 文件名不符合 dNNNN_slug.md")
            did, slug = m.group(1), m.group(2)
            if did in seen_d:
                raise ctx.SyncError(f"重复 finding：{did}")
            seen_d.add(did)
            try:
                fm, _ = parse_front_matter_text(
                    path.read_text(encoding="utf-8"), source=sync.rel(path),
                )
            except (task_ctx.TaskDataError, OSError, UnicodeDecodeError) as error:
                raise ctx.SyncError(f"finding 元数据非法（{sync.rel(path)}）：{error}") from error
            extra = sorted(set(fm) - _FINDING_ALLOWED_KEYS)
            if extra:
                raise ctx.SyncError(f"{sync.rel(path)} 包含未知 front matter 字段：{', '.join(extra)}")
            if fm.get("did") != did:
                raise ctx.SyncError(f"{sync.rel(path)} did={fm.get('did')!r} 与文件名 {did!r} 不符")
            if fm.get("slug") != slug:
                raise ctx.SyncError(f"{sync.rel(path)} slug={fm.get('slug')!r} 与文件名 {slug!r} 不符")
            created_at = fm.get("created_at", "")
            if not created_at:
                raise ctx.SyncError(f"{sync.rel(path)} 缺 created_at")
            try:
                task_ctx.validate_created_at(created_at)
            except ValueError as error:
                raise ctx.SyncError(f"{sync.rel(path)} {error}") from error
            created_src = fm.get("created_at_source")
            if created_src is not None and created_src not in task_ctx.CREATED_AT_SOURCES:
                raise ctx.SyncError(f"{sync.rel(path)} created_at_source 非法：{created_src!r}")

    spikes_dir = sync.consumer / "docs/spikes"
    if spikes_dir.is_dir():
        seen_s: set[str] = set()
        for path in sorted(spikes_dir.iterdir()):
            if not path.is_dir() or path.name.startswith("."):
                continue
            m = _SPIKE_DIR_RE.fullmatch(path.name)
            if not m:
                raise ctx.SyncError(f"{sync.rel(path)} 目录名不符合 sNNNN_slug")
            sid, slug = m.group(1), m.group(2)
            if sid in seen_s:
                raise ctx.SyncError(f"重复 spike：{sid}")
            seen_s.add(sid)
            report = path / "report.md"
            if report.is_symlink():
                raise ctx.SyncError(f"spike report.md 不能是软链：{sync.rel(report)}")
            if not report.is_file():
                raise ctx.SyncError(f"spike 缺 report.md：{sync.rel(path)}")
            fm, _ = parse_front_matter_text(
                report.read_text(encoding="utf-8"), source=sync.rel(report),
            )
            validate_spike_metadata(fm, expected_sid=sid, expected_slug=slug)


def validate_current_entities(sync: ctx.SyncContext) -> None:
    """严格验收 v4 目标模型：仅 t/d/s 四位实体、无软链实体、无 docs/pending、specs 两键合规。"""
    version = _check_schema_version(sync)
    if version != SCHEMA_VERSION:
        raise ctx.SyncError(f"{SCHEMA_PATH} 版本为 v{version}，预期 v{SCHEMA_VERSION}")

    pending_root = sync.consumer / "docs/pending"
    if pending_root.is_symlink() or pending_root.exists():
        raise ctx.SyncError("已废弃 docs/pending/，请删除或迁移后再同步")

    for rel in ("docs/tasks", "docs/specs"):
        base = sync.consumer / rel
        if base.is_symlink():
            raise ctx.SyncError(f"{rel} 不能是软链目录")
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if child.is_symlink():
                    raise ctx.SyncError(f"实体路径不能是软链：{sync.rel(child)}")

    tasks_dir = sync.consumer / "docs/tasks"
    if tasks_dir.is_dir():
        for entry in sorted(tasks_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith(".tmp_"):
                continue
            for identity_file in (task_ctx.PROGRESS_FILE, "task.md"):
                candidate = entry / identity_file
                if candidate.is_symlink():
                    raise ctx.SyncError(f"task 身份文件不能是软链：{sync.rel(candidate)}")

    spec_errors = validate_specs(sync.consumer)
    if spec_errors:
        raise ctx.SyncError("docs/specs front matter 校验失败：" + "；".join(spec_errors))

    spec_statuses = _all_spec_statuses(sync)
    tasks = scan_tasks(repo=task_ctx.RepoContext.for_root(sync.consumer))
    for task in tasks:
        raw_spec = str(task.get("spec", "") or "").strip()
        if raw_spec:
            slugs = parse_spec_slug_list(raw_spec, source=f"{task['dir']}/{task_ctx.PROGRESS_FILE}")
            _validate_task_spec_targets(
                slugs,
                str(task.get("status", "")),
                spec_statuses,
                source=f"{task['dir']}/{task_ctx.PROGRESS_FILE}",
            )

    validate_findings_and_spikes(sync)
