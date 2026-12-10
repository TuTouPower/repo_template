"""entity-storage 一次性统一实体迁移（v1/v2 → v3 单事务并轨与四位化）。

职责：
1. 将历史 pending（docs/pending/*.md、todo/parked/archive、docs/pending.md）按 Strategy 1
   全量顺序分配至全仓最大已占 tid 之后，拆入统一 `docs/tasks/tNNNN_{slug}/{task.md, progress.md}`
   （closed/resolved 生成 `delivery_mode=direct` + `handoff.json`），收尾清理 docs/pending/。
2. 将存量 tasks / findings / spikes、docs/specs/*.md、受影响 @state/* 文件及精确路径引用
   一次性升级至四位编号（0001~9999）与 v3 结构；对历史 done handoff 解析并锁定
   `legacy_impl_sha`，防止后续 `depends_on` 血缘校验断链。
3. d / p / s 同号多条先按首次提交时间消重改号；t 重复直接阻断。
"""

import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from _id_scan import (
    ENTITIES,
    IdScanError,
    canonical_entry_id,
    parse_entry_dir_name,
    parse_entry_file_name,
)
from repo_task.context import (
    DEFAULT_REVIEW_LEVEL,
    DELIVERY_MODES,
    DROP_RESOLUTIONS,
    FRONT_MATTER_KEYS,
    HEADING_RE,
    FenceState,
    IMPLEMENTATION_NOTE_GUIDANCE,
    PROGRESS_FILE,
    PROGRESS_TITLE,
    REVIEW_LEVELS,
    SLUG_RE,
    TASK_KINDS,
    TID_RE,
    DID_RE,
    VALID_STATUSES,
    RepoContext,
    TaskDataError,
    common_state_dir,
    validate_created_at,
)
from repo_task.documents import (
    atomic_write_text,
    dump_front_matter,
    parse_front_matter_text,
)
from repo_task.entity_schema import (
    SCHEMA_PATH,
    classify_schema,
    current_schema,
    schema_document,
)
from repo_task.git_ops import default_branch
from repo_task.handoff import (
    COMMON_HANDOFF_TYPES,
    STANDARD_EXTRA_TYPES,
    validate_handoff,
)
from repo_task.review import is_separator_row, table_cells
from repo_task.specs import SPEC_FM_KEYS, build_spec, render_spec_text
from repo_task.spikes import ENTRY_DIR_RE as SPIKE_DIR_RE, SPIKE_SID_RE, validate_spike_metadata
from repo_task.store import scan_tasks, task_record

from . import context as ctx
from .common import _git
from .duplicate_ids_migration import (
    CandidateIdentity,
    assign_final_ids,
    build_reference_reports,
    check_other_branch_duplicates,
    collect_tracked_project_files,
    is_protected_task_asset,
    occupied_max_ids,
    update_exact_path_references,
    validate_and_rewrite_h1,
)
from .legacy_ledgers import plan_legacy_migration
from .retired_docs_migration import _inspect_doc as inspect_retired_doc

LEGACY_ENTITY_DIRS = {
    "docs/archive/tasks": "tasks",
    "docs/archive/spikes": "spikes",
    "docs/archive/pending": "pending",
    "docs/pending/todo": "pending",
    "docs/pending/parked": "pending",
}
_CLEANABLE_NAMES = frozenset({".DS_Store", ".gitkeep"})
_STALE_INDEX_RELS = ("docs/tasks_index.json", "docs/archive/tasks_index.json")
LEDGER_RELS = ("docs/pending.md", "docs/findings.md")

PENDING_ALLOWED_FM_KEYS = frozenset({
    "pid", "slug", "status", "resolution", "reason", "fix_ref",
    "created_at", "created_at_source",
})
PENDING_VALID_RESOLUTIONS = ("resolved", "obsolete", "duplicate", "transferred")
PENDING_FILE_RE = re.compile(r"^p([0-9]{3,4})_([a-z0-9_]+)\.md$")
LEGACY_TASK_DIR_RE = re.compile(r"^(t([0-9]{3,4}))_([a-z0-9_]+)$")
LEGACY_SPIKE_DIR_RE = re.compile(r"^s([0-9]{3,4})_([a-z0-9_]+)$")
LEGACY_FINDING_FILE_RE = re.compile(r"^d([0-9]{3,4})_([a-z0-9_]+)\.md$")
LEGACY_ANY_PENDING_FILE_RE = re.compile(r"^p([0-9]{3,})_([a-z0-9_]+)\.md$")
LEGACY_ANY_TASK_DIR_RE = re.compile(r"^(t([0-9]{3,}))_([a-z0-9_]+)$")
LEGACY_ANY_SPIKE_DIR_RE = re.compile(r"^s([0-9]{3,})_([a-z0-9_]+)$")
LEGACY_ANY_FINDING_FILE_RE = re.compile(r"^d([0-9]{3,})_([a-z0-9_]+)\.md$")
_TASK_OR_LEGACY_BRANCH_RE = re.compile(r"^t([0-9]{3,4})_[a-z][a-z0-9_]*$")
_STATUS_HISTORY_LINE_RE = re.compile(
    r"^[ \t]*-[ \t]*(?:处理|暂搁|闭环|状态纠正|引用变更)[ \t]*[:：].*$"
)
_BUG_PHENOMENON_RE = re.compile(r"^[ \t]*-[ \t]*现象[ \t]*[:：]")
_BUG_ROOT_CAUSE_RE = re.compile(r"^[ \t]*-[ \t]*根因[ \t]*[:：]")
_AC_3DIGIT_RE = re.compile(r"(?<![A-Za-z0-9_])AC-(?!000(?![0-9]))([0-9]{3})(?![A-Za-z0-9_])")
_FINDING_TAG_3TO4_RE = re.compile(
    r"(?<![A-Za-z0-9_])t(?!000_|0000_)([0-9]{3,4})_(code|test|gen)_f(?!000(?![0-9])|0000(?![0-9]))([0-9]{3,4})(?![A-Za-z0-9_])"
)
_TID_3DIGIT_RE = re.compile(r"(?<![A-Za-z0-9_])t(?!000(?![0-9]))([0-9]{3})(?![A-Za-z0-9_])")
_DID_3DIGIT_RE = re.compile(r"(?<![A-Za-z0-9_])d(?!000(?![0-9]))([0-9]{3})(?![A-Za-z0-9_])")
_PID_3OR4_RE = re.compile(r"(?<![A-Za-z0-9_])p(?!000(?![0-9])|0000(?![0-9]))([0-9]{3,4})(?![A-Za-z0-9_])")
# branch/base_branch 字符串内的 tNNN_ 前缀（含下划线），保护 t000_ 占位。
_TID_PATH_3TO4_RE = re.compile(r"(?<![A-Za-z0-9_])t(?!000_|0000_)([0-9]{3})_")
# worktree 路径（如 ../repo_t001 或 /abs/repo_t001）末尾或斜杠前的 _tNNN，保护 _t000 占位。
_WORKTREE_TID_3TO4_RE = re.compile(r"_t(?!000(?![0-9]))([0-9]{3})(?=$|/)")
# spike 正文里的 finding 引用 dNNN/dNNNN；ASCII 边界，汉字紧邻也能命中。
_FINDING_REF_RE = re.compile(r"(?<![A-Za-z0-9_])(d[0-9]{3,})(?![A-Za-z0-9_])")
_MARKDOWN_REF_DEF_RE = re.compile(r"^[ \t]*\[[^\]]+\]:[ \t]+\S")
_PROTECTED_LINK_OR_PATH_RE = re.compile(
    r"\]\(\s*<?[^)>\s]+(?:[?#][^)>\s]*)?>?(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)"
    r"|<https?://[^>]+>|<mailto:[^>]+>"
    r"|https?://[^\s<>)\]`\"'\u0080-\uffff]+|mailto:[^\s<>)\]`\"'\u0080-\uffff]+"
    r"|(?<![A-Za-z0-9_./-])\.\.?/[A-Za-z0-9_./-]+"
    r"|(?<![A-Za-z0-9_./-])[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,10}(?![A-Za-z0-9_.-])"
)


class MigrationError(ctx.SyncError):
    """实体存储迁移阻断异常。"""


def _valid_entity_num(raw_digits: str, *, label: str) -> int:
    num = int(raw_digits)
    if num == 0:
        raise MigrationError(f"{label}: 条目编号不得为全零占位：{raw_digits!r}")
    if num > 9999:
        raise MigrationError(f"{label}: 条目编号超出 v3 四位上限 9999：{raw_digits!r}")
    if len(raw_digits) not in (3, 4):
        raise MigrationError(
            f"{label}: 条目编号位数/零填充非法（须 3~4 位，实得 {raw_digits!r}）"
        )
    return num


def _normalize_3to4(prefix: str, token: str) -> str:
    m = re.fullmatch(rf"{prefix}([0-9]{{3,4}})", token)
    if not m:
        return token
    num = int(m.group(1))
    if 1 <= num <= 9999:
        return f"{prefix}{num:04d}"
    return token


def _split_front_matter_prefix(text: str) -> tuple[str, str]:
    """将带 YAML front matter 的文本无损切分为 (front matter 前缀含闭合 --- 行, 正文)。"""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return "", text
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return "".join(lines[:idx + 1]), "".join(lines[idx + 1:])
    return "", text


def _rewrite_outside_fences(text: str, transform) -> str:
    fence = FenceState()
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        ending = line[len(stripped):]
        if fence.feed(stripped):
            out.append(line)
            continue
        out.append(transform(stripped) + ending)
    return "".join(out)


def _rewrite_prose_segments(line: str, transform: Callable[[str], str]) -> str:
    """仅改写单行中的普通正文片段，原样保护 Markdown 链接目标、外链 URL 与文件路径 token。"""
    if _MARKDOWN_REF_DEF_RE.match(line):
        return line
    parts: list[str] = []
    pos = 0
    for match in _PROTECTED_LINK_OR_PATH_RE.finditer(line):
        start, end = match.span()
        if start > pos:
            parts.append(transform(line[pos:start]))
        parts.append(match.group(0))
        pos = end
    if pos < len(line):
        parts.append(transform(line[pos:]))
    return "".join(parts)


def _upgrade_finding_tags(line: str) -> str:
    def _sub(match: re.Match[str]) -> str:
        tnum = int(match.group(1))
        axis = match.group(2)
        fnum = int(match.group(3))
        if tnum < 1 or tnum > 9999 or fnum < 1 or fnum > 9999:
            return match.group(0)
        return f"t{tnum:04d}_{axis}_f{fnum:04d}"

    return _rewrite_prose_segments(line, lambda seg: _FINDING_TAG_3TO4_RE.sub(_sub, seg))


def _render_front_matter(fm: dict, body: str) -> str:
    clean = body.lstrip("\r\n").rstrip()
    return dump_front_matter(fm) + "\n" + (clean + "\n" if clean else "")


def _render_finding_identity(text: str, did: str, slug: str, *, source_label: str) -> str:
    fm, body = parse_front_matter_text(text, source=source_label)
    fm["did"] = did
    fm["slug"] = slug
    order = ("did", "slug", "created_at", "created_at_source")
    lines = ["---"]
    for key in order:
        if key in fm:
            lines.append(f"{key}: {json.dumps(str(fm[key]), ensure_ascii=False)}")
    for key in fm:
        if key not in order:
            lines.append(f"{key}: {json.dumps(str(fm[key]), ensure_ascii=False)}")
    lines.append("---")
    clean = body.lstrip("\r\n").rstrip()
    return "\n".join(lines) + "\n\n" + (clean + "\n" if clean else "")


def _validate_finding_fm(
    text: str, expected_did: str, expected_slug: str, *, source_label: str, strict_4digit: bool
) -> None:
    if not text.startswith("---"):
        return
    fm, _ = parse_front_matter_text(text, source=source_label)
    declared_did = fm.get("did")
    if declared_did is not None:
        if strict_4digit and str(declared_did) != expected_did:
            raise MigrationError(
                f"{source_label}: finding did 声明 {declared_did!r} 与文件名身份 {expected_did!r} 不一致"
            )
        if not strict_4digit and str(declared_did) not in (
            expected_did,
            _normalize_3to4("d", expected_did),
        ):
            raise MigrationError(
                f"{source_label}: finding did 声明 {declared_did!r} 与文件名身份 {expected_did!r} 不一致"
            )
    declared_slug = fm.get("slug")
    if declared_slug is not None and str(declared_slug) != expected_slug:
        raise MigrationError(
            f"{source_label}: finding slug 声明 {declared_slug!r} 与文件名身份 {expected_slug!r} 不一致"
        )
    created = fm.get("created_at")
    if created:
        try:
            validate_created_at(str(created))
        except ValueError as error:
            raise MigrationError(f"{source_label}: {error}") from error


def _validate_spike_fm(
    fm: dict, raw_sid: str, slug: str, rep: Path, sync: ctx.SyncContext, *, strict_4digit: bool
) -> None:
    check_fm = dict(fm)
    declared_sid = check_fm.get("sid")
    if declared_sid is not None:
        if not isinstance(declared_sid, str) or ("\n" in declared_sid or "\r" in declared_sid):
            raise MigrationError(f"{sync.rel(rep)}: spike Front Matter 非法：sid 类型或格式非法")
        if strict_4digit:
            if declared_sid != raw_sid:
                raise MigrationError(
                    f"{sync.rel(rep)}: spike Front Matter 非法：sid {declared_sid!r} != {raw_sid!r}"
                )
        else:
            norm_raw = _normalize_3to4("s", raw_sid)
            if declared_sid not in (raw_sid, norm_raw):
                raise MigrationError(
                    f"{sync.rel(rep)}: spike Front Matter 非法：sid {declared_sid!r} != {raw_sid!r}"
                )
            check_fm["sid"] = norm_raw
    expected_sid = raw_sid if strict_4digit else _normalize_3to4("s", raw_sid)
    if not strict_4digit and isinstance(check_fm.get("superseded_by"), str) and check_fm["superseded_by"]:
        check_fm["superseded_by"] = _normalize_3to4("s", check_fm["superseded_by"])
    try:
        validate_spike_metadata(check_fm, expected_sid=expected_sid, expected_slug=slug)
    except (ValueError, TaskDataError) as err:
        raise MigrationError(f"{sync.rel(rep)}: spike Front Matter 非法：{err}") from err


def _validate_legacy_pending_fm(
    fm: dict, *, raw_pid: str, slug: str, source: str
) -> None:
    if not isinstance(fm, dict):
        raise MigrationError(f"{source}: pending front matter 必须为 dict")
    unknown = set(fm) - PENDING_ALLOWED_FM_KEYS
    if unknown:
        raise MigrationError(
            f"{source}: 包含未知 Front Matter 字段 {sorted(unknown)}，拒绝丢弃迁移"
        )
    declared_pid = fm.get("pid")
    if not isinstance(declared_pid, str) or declared_pid != raw_pid:
        raise MigrationError(
            f"{source}: 身份与文件名矛盾（声明 pid {declared_pid!r} != 文件编号 {raw_pid}），"
            "拒绝静默改写，请人工对齐后重跑"
        )
    declared_slug = fm.get("slug")
    if not isinstance(declared_slug, str) or declared_slug != slug:
        raise MigrationError(
            f"{source}: 身份与文件名矛盾（声明 slug {declared_slug!r} != 文件名 slug {slug!r}），"
            "拒绝静默改写，请人工对齐后重跑"
        )
    status = fm.get("status")
    if status not in ("todo", "parked", "closed"):
        raise MigrationError(f"{source}: 非法 Front Matter status={status!r}")
    for key in ("created_at", "created_at_source"):
        val = fm.get(key)
        if val is not None and not isinstance(val, str):
            raise MigrationError(f"{source}: 非法 Front Matter {key}")
    if fm.get("created_at"):
        try:
            validate_created_at(fm["created_at"])
        except ValueError as error:
            raise MigrationError(f"{source}: 非法 Front Matter：{error}") from error
    if status == "todo":
        for k in ("resolution", "reason", "fix_ref"):
            if fm.get(k):
                raise MigrationError(f"{source}: 非法 Front Matter（todo 不得含 {k}）")
    elif status == "parked":
        if not str(fm.get("reason", "")).strip():
            raise MigrationError(f"{source}: 暂搁条目缺少暂搁依据 (reason)")
        for k in ("resolution", "fix_ref"):
            if fm.get(k):
                raise MigrationError(f"{source}: 非法 Front Matter（parked 不得含 {k}）")
    else:
        res = fm.get("resolution")
        if res not in PENDING_VALID_RESOLUTIONS:
            raise MigrationError(
                f"{source}: 闭环条目缺少有效闭环结论 (resolution 缺失或非法：{res!r})"
            )
        if not str(fm.get("reason", "")).strip():
            raise MigrationError(f"{source}: 闭环条目缺少闭环依据 (reason)")


def _reject_symlink_entities(consumer: Path, sync: ctx.SyncContext) -> None:
    roots = (
        "docs/tasks", "docs/archive/tasks",
        "docs/pending", "docs/pending/todo", "docs/pending/parked", "docs/archive/pending",
        "docs/findings",
        "docs/spikes", "docs/archive/spikes",
    )
    for rel in roots:
        parent = consumer / rel
        if parent.is_symlink():
            raise MigrationError(f"{rel} 是软链目录，拒绝沿软链迁移实体")
        if not parent.is_dir():
            continue
        for child in parent.iterdir():
            if child.is_symlink() and rel not in LEGACY_ENTITY_DIRS:
                raise MigrationError(
                    f"{sync.rel(child)} 是软链，拒绝沿软链迁移实体（仓外写入风险）"
                )


def _assert_within_consumer(path: Path, sync: ctx.SyncContext) -> None:
    if not sync.contains(path):
        raise MigrationError(f"{sync.rel(path)} 解析到消费仓外，拒绝写入")


def _git_head_sha(consumer: Path) -> str:
    res = _git(consumer, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    return res.stdout.strip() if res.returncode == 0 else ""


def _resolve_legacy_impl_sha(
    consumer: Path,
    orig_dir_name: str,
    old_handoff_path: Path,
    old_handoff: dict,
    *,
    source_label: str,
) -> str:
    """改写历史 standard handoff.json 前定位唯一实现 commit SHA；无法证实立即阻断。"""
    old_base = old_handoff.get("base_sha")
    if not isinstance(old_base, str) or not old_base.strip():
        raise MigrationError(f"{source_label}: 缺有效 base_sha，拒绝改写历史回执")
    base_res = _git(consumer, "rev-parse", "--verify", "--quiet", f"{old_base}^{{commit}}")
    if base_res.returncode != 0 or not base_res.stdout.strip():
        raise MigrationError(
            f"{source_label}: base_sha 无法解析有效 commit（{old_base!r}），拒绝改写历史回执"
        )
    base_sha = base_res.stdout.strip()

    existing = old_handoff.get("legacy_impl_sha")
    if existing is not None:
        if not isinstance(existing, str) or not existing.strip():
            raise MigrationError(f"{source_label}: legacy_impl_sha 非法（{existing!r}），拒绝改写历史回执")
        impl_res = _git(consumer, "rev-parse", "--verify", "--quiet", f"{existing.strip()}^{{commit}}")
        if impl_res.returncode != 0 or not impl_res.stdout.strip():
            raise MigrationError(
                f"{source_label}: legacy_impl_sha 无法解析有效 commit（{existing!r}），拒绝改写历史回执"
            )
        impl_sha = impl_res.stdout.strip()
        if _git(consumer, "merge-base", "--is-ancestor", base_sha, impl_sha).returncode != 0:
            raise MigrationError(
                f"{source_label}: legacy_impl_sha {impl_sha[:12]} 不在 base_sha {base_sha[:12]} 之后"
            )
        if _git(consumer, "merge-base", "--is-ancestor", impl_sha, "HEAD").returncode != 0:
            raise MigrationError(
                f"{source_label}: legacy_impl_sha {impl_sha[:12]} 不在当前主干历史中"
            )
        return impl_sha

    if not old_handoff_path.is_file():
        raise MigrationError(f"{source_label}: 缺历史 handoff 文件，无法验证实现提交")
    hash_res = _git(consumer, "hash-object", str(old_handoff_path))
    if hash_res.returncode != 0 or not hash_res.stdout.strip():
        raise MigrationError(f"{source_label}: 无法计算 handoff.json Git blob OID")
    old_oid = hash_res.stdout.strip()
    log_res = _git(
        consumer, "log", "--no-merges", f"--find-object={old_oid}", "--format=%H", "HEAD"
    )
    if log_res.returncode != 0:
        raise MigrationError(f"{source_label}: 查询 handoff 历史实现 commit 失败：{log_res.stderr.strip()}")

    matches: list[str] = []
    for sha in log_res.stdout.splitlines():
        sha = sha.strip()
        if not sha:
            continue
        parents_res = _git(consumer, "rev-parse", f"{sha}^@")
        parents = parents_res.stdout.splitlines() if parents_res.returncode == 0 else []
        # 实现提交须单 parent；parent 可为记录 base_sha 的后继基点（多出提交已在
        # HEAD 历史中），但记录 base_sha 必须是该 parent 的祖先（含相等）。
        # base..parent 内不得触碰本 task 的 handoff 路径：归档后编辑/迁移提交同理
        # 满足祖先关系，必须排除在候选外，否则会冒充原实现提交。
        if len(parents) != 1:
            continue
        if _git(consumer, "merge-base", "--is-ancestor", base_sha, parents[0]).returncode != 0:
            continue
        touched_res = _git(
            consumer, "log", "--format=%H", f"{base_sha}..{parents[0]}", "--",
            f"docs/tasks/{orig_dir_name}/handoff.json",
            f"docs/archive/tasks/{orig_dir_name}/handoff.json",
        )
        if touched_res.returncode != 0 or touched_res.stdout.strip():
            continue
        tree_res = _git(
            consumer,
            "ls-tree", "-z", sha, "--",
            f"docs/tasks/{orig_dir_name}/handoff.json",
            f"docs/archive/tasks/{orig_dir_name}/handoff.json",
        )
        if tree_res.returncode != 0:
            continue
        matched_blob = False
        for item in tree_res.stdout.split("\0"):
            if not item or "\t" not in item:
                continue
            meta = item.split("\t", 1)[0].split()
            if len(meta) >= 3 and meta[0] in ("100644", "100755") and meta[1] == "blob" and meta[2] == old_oid:
                matched_blob = True
                break
        if matched_blob:
            matches.append(sha)

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        cands = ", ".join(m[:12] for m in matches[:5])
        raise MigrationError(
            f"{source_label}: 历史实现提交不唯一（多候选：{cands}），拒绝猜补 legacy_impl_sha"
        )
    raise MigrationError(
        f"{source_label}: 无法按当前 handoff 对象与 base_sha（{base_sha[:12]}）定位唯一实现提交"
        "（疑似归档后改写回执或历史缺失），拒绝用同步前 HEAD 冒充实现锚点"
    )


@dataclass
class TaskUpgrade:
    num: int
    orig_tid: str
    final_tid: str
    slug: str
    source_dir: Path
    target_dir: Path
    status: str
    files_to_write: dict[Path, str] = field(default_factory=dict)
    needs_write: bool = False


@dataclass
class PendingItem:
    orig_pid: str
    orig_pid_4d: str
    final_tid: str
    slug: str
    kind: str
    source_path: Path
    target_dir: Path
    status: str
    resolution: str = ""
    note: str = ""
    task_md_content: str = ""
    progress_md_content: str = ""
    handoff_json_content: str | None = None
    source_rel: str = ""
    from_ledger: bool = False
    doc_base_rel: str = ""


@dataclass
class FindingItem:
    orig_id: str
    final_id: str
    slug: str
    source_path: Path
    target_path: Path
    content: str = ""
    source_rel: str = ""
    from_ledger: bool = False
    doc_base_rel: str = ""


@dataclass
class SpikeItem:
    orig_id: str
    final_id: str
    slug: str
    source_dir: Path
    target_dir: Path
    status: str
    report_content: str = ""
    source_rel: str = ""


@dataclass
class StateUpdate:
    name: str
    legacy_rels: tuple[str, ...]
    new_content: str


@dataclass
class MigrationPlan:
    tasks: list[TaskUpgrade]
    pendings: list[PendingItem]
    spikes: list[SpikeItem]
    findings: list[FindingItem] = field(default_factory=list)
    legacy_ledgers: list[Path] = field(default_factory=list)
    audit_log_move: tuple[Path, Path] | None = None
    handoff_archive_remove: Path | None = None
    specs_updates: list[tuple[Path, str, str]] = field(default_factory=list)
    spec_targets: list[tuple[Path, str]] = field(default_factory=list)
    path_mappings: list[tuple[str, str, bool]] = field(default_factory=list)
    state_updates: list[StateUpdate] = field(default_factory=list)
    reference_updates: list[tuple[Path, str, str]] = field(default_factory=list)
    dirs_to_clean: list[Path] = field(default_factory=list)
    clean_files: list[Path] = field(default_factory=list)
    stale_index_paths: list[Path] = field(default_factory=list)
    non_entities: list[Path] = field(default_factory=list)
    renumber_reports: list[str] = field(default_factory=list)
    reference_reports: list[str] = field(default_factory=list)
    transaction_extra_rels: list[str] = field(default_factory=list)


def _check_worktrees_clean(root: Path) -> None:
    try:
        r = _git(root, "worktree", "list", "--porcelain")
    except ctx.SyncError as error:
        raise MigrationError(f"无法查询 git worktree（{error}）；拒绝放行迁移") from error
    if r.returncode != 0:
        raise MigrationError(f"无法查询 git worktree（{r.stderr.strip()}）；拒绝放行迁移")
    active_wt = []
    current_root = None
    for line in r.stdout.splitlines() + [""]:
        if line.startswith("worktree "):
            current_root = Path(line.removeprefix("worktree ")).resolve()
        elif line.startswith("branch refs/heads/") and current_root:
            branch = line.removeprefix("branch refs/heads/")
            if current_root != root.resolve() and re.match(r"^t\d{3,4}_", branch):
                active_wt.append(f"{branch} @ {current_root}")
        elif not line:
            current_root = None
    if active_wt:
        raise MigrationError(
            "迁移前须清理或收尾已登记 task worktree：\n- " + "\n- ".join(active_wt)
        )


def _check_unmerged_task_branches(consumer: Path) -> None:
    is_v3 = current_schema(consumer)
    listed = _git(consumer, "branch", "--format=%(refname:short)", "--list", "t[0-9]*_*")
    if listed.returncode != 0:
        raise MigrationError(f"无法查询 task 分支（{listed.stderr.strip()}）；拒绝放行迁移")
    branches = [
        line.strip()
        for line in listed.stdout.splitlines()
        if _TASK_OR_LEGACY_BRANCH_RE.fullmatch(line.strip())
    ]
    if not branches:
        return
    base = default_branch(consumer)
    unmerged = _git(consumer, "branch", "--format=%(refname:short)", "--no-merged", base, "--list", "t[0-9]*_*")
    if unmerged.returncode != 0:
        raise MigrationError(
            f"无法判断 task 分支是否已合入 {base}（{unmerged.stderr.strip()}）；拒绝放行迁移"
        )
    pending = {line.strip() for line in unmerged.stdout.splitlines()}
    blocking = []
    for branch in sorted(branches):
        if branch not in pending:
            continue
        if is_v3 and not re.match(r"^t[0-9]{3}_", branch):
            continue
        blocking.append(branch)
    if blocking:
        raise MigrationError(
            f"迁移前存在未合入 {base} 的本地 task 分支：{', '.join(blocking)}；"
            "请先完成 integrate 或清理废弃分支后再同步"
        )


def validate_current_entities(
    sync: ctx.SyncContext, *, workflow_writes: dict[Path, str] | None = None
) -> None:
    """目标 v3 模型严格验收：仅 t / d / s，全部四位定长 0001~9999，禁软链与 docs/pending/。"""
    try:
        _reject_symlink_entities(sync.consumer, sync)
        pending_root = sync.consumer / "docs/pending"
        if pending_root.is_symlink() or pending_root.exists():
            raise MigrationError("v3 模型已废弃 docs/pending/，须并入 docs/tasks/ 后删除")

        scan_tasks(repo=RepoContext.for_root(sync.consumer), overrides=workflow_writes)

        base = sync.consumer / "docs/findings"
        if base.is_dir():
            seen: set[str] = set()
            for path in sorted(base.iterdir()):
                if path.is_dir() and not path.name.startswith(".tmp_"):
                    raise MigrationError(f"当前 finding 布局禁止嵌套目录：{sync.rel(path)}")
                if path.is_symlink() or not path.is_file():
                    continue
                if not re.match(r"^d[0-9]", path.name):
                    continue
                parsed = parse_entry_file_name("d", path.name)
                if parsed is None:
                    raise MigrationError(f"{sync.rel(path)} 文件名不符合规范 dNNNN_slug.md")
                eid = canonical_entry_id("d", parsed[0])
                if eid in seen:
                    raise MigrationError(f"重复 finding：{eid}")
                seen.add(eid)
                finding_text = path.read_text(encoding="utf-8")
                validate_and_rewrite_h1(
                    finding_text, "d", eid, eid, source_label=sync.rel(path)
                )
                _validate_finding_fm(
                    finding_text, eid, parsed[1], source_label=sync.rel(path), strict_4digit=True
                )

        seen_spikes: set[str] = set()
        spikes_dir = sync.consumer / "docs/spikes"
        if spikes_dir.is_dir():
            for path in sorted(spikes_dir.iterdir()):
                if path.name.startswith(".") or path.name in _CLEANABLE_NAMES or not path.name.startswith("s"):
                    continue
                if not path.is_dir():
                    raise MigrationError(f"非法 spike 项：{sync.rel(path)}")
                match = SPIKE_DIR_RE.fullmatch(path.name)
                if match is None:
                    raise MigrationError(f"非法 spike 目录：{sync.rel(path)}（须为 sNNNN_slug）")
                sid = canonical_entry_id("s", int(match.group(1)))
                if sid in seen_spikes:
                    raise MigrationError(f"重复 spike：{sid}")
                seen_spikes.add(sid)
                report = path / "report.md"
                if report.is_symlink() or not report.is_file():
                    raise MigrationError(f"{sync.rel(path)}: 缺 report.md")
                fm, _ = parse_front_matter_text(report.read_text(encoding="utf-8"), source=sync.rel(report))
                _validate_spike_fm(fm, sid, path.name.split("_", 1)[1], report, sync, strict_4digit=True)
    except (OSError, TaskDataError, ValueError) as error:
        raise MigrationError(f"目标实体 schema 非法：{error}") from error


def _is_entity(item: Path, kind: str) -> bool:
    if item.is_symlink():
        return False
    pattern = {
        "tasks": LEGACY_ANY_TASK_DIR_RE,
        "spikes": LEGACY_ANY_SPIKE_DIR_RE,
        "pending": LEGACY_ANY_PENDING_FILE_RE,
    }[kind]
    return bool(pattern.fullmatch(item.name)) and (item.is_file() if kind == "pending" else item.is_dir())


def _non_entities(sync: ctx.SyncContext) -> list[Path]:
    return [
        item for rel, kind in LEGACY_ENTITY_DIRS.items()
        if (directory := sync.consumer / rel).is_dir() and not directory.is_symlink()
        for item in sorted(directory.iterdir()) if not _is_entity(item, kind)
    ]


def _non_entity_reports(sync: ctx.SyncContext) -> list[str]:
    reports = []
    for item in _non_entities(sync):
        kind = "软链" if item.is_symlink() else "目录" if item.is_dir() else "文件"
        line = f"删除旧归档目录非实体项：{sync.rel(item)}（{kind}）"
        if kind == "目录":
            files = [sync.rel(path) for path in sorted(item.rglob("*")) if path.is_file() or path.is_symlink()]
            line += "；内部文件：" + ("、".join(files) or "（空）")
        reports.append(line)
    return reports


def _parse_legacy_pending_content(
    path: Path, raw_text: str, default_status: str, source_label: str, source_sub: str
) -> tuple[dict[str, Any], str]:
    fm: dict[str, Any] = {}
    body = raw_text
    if raw_text.startswith("---"):
        try:
            fm, body = parse_front_matter_text(raw_text, source=source_label)
        except (TaskDataError, ValueError, KeyError) as err:
            raise MigrationError(f"{source_label}: Front Matter 解析失败：{err}") from err
        unknown = set(fm) - PENDING_ALLOWED_FM_KEYS
        if unknown:
            raise MigrationError(
                f"{source_label}: 包含未知 Front Matter 字段 {sorted(unknown)}，拒绝丢弃迁移"
            )

    file_match = PENDING_FILE_RE.fullmatch(path.name)
    if not file_match:
        raise MigrationError(f"{source_label}: 文件名不符合规范 pNNN_slug.md 或 pNNNN_slug.md")
    _valid_entity_num(file_match.group(1), label=source_label)
    raw_pid = f"p{file_match.group(1)}"
    slug = file_match.group(2)

    declared_pid = fm.get("pid")
    if declared_pid is not None and str(declared_pid) != raw_pid:
        raise MigrationError(
            f"{source_label}: 身份与文件名矛盾（声明 pid {declared_pid!r} != 文件编号 {raw_pid}），"
            "拒绝静默改写，请人工对齐后重跑"
        )
    declared_slug = fm.get("slug")
    if declared_slug is not None and str(declared_slug) != slug:
        raise MigrationError(
            f"{source_label}: 身份与文件名矛盾（声明 slug {declared_slug!r} != 文件名 slug {slug!r}），"
            "拒绝静默改写，请人工对齐后重跑"
        )

    declared_status = fm.get("status")
    if source_sub == "archive":
        if declared_status is not None and declared_status != "closed":
            raise MigrationError(
                f"{source_label}: 状态与所在目录矛盾（归档目录中却声明 status: {declared_status!r}）"
            )
        status = "closed"
    elif source_sub == "todo":
        if declared_status is not None and declared_status != "todo":
            raise MigrationError(
                f"{source_label}: 状态与所在目录矛盾（todo 目录中却声明 status: {declared_status!r}）"
            )
        status = "todo"
    elif source_sub == "parked":
        if declared_status is not None and declared_status != "parked":
            raise MigrationError(
                f"{source_label}: 状态与所在目录矛盾（parked 目录中却声明 status: {declared_status!r}）"
            )
        status = "parked"
    elif source_sub == "flat":
        if not declared_status:
            raise MigrationError(f"{source_label}: 扁平 docs/pending 下必须声明 status")
        status = declared_status
    else:
        status = declared_status or default_status

    resolution = fm.get("resolution")
    reason = fm.get("reason")
    fix_ref = fm.get("fix_ref")

    if status == "parked" and not reason:
        m = re.search(r"^[ \t]*-[ \t]*暂搁[ \t]*[:：][ \t]*(.*)$", body, re.MULTILINE)
        if m and m.group(1).strip():
            reason = m.group(1).strip()
    if status == "parked" and reason in ("未开", "不办", "无"):
        reason = None

    if status == "closed":
        m = re.search(r"^[ \t]*-[ \t]*处理[ \t]*[:：][ \t]*(.*)$", body, re.MULTILINE)
        if m:
            line = m.group(1).strip()
            free_parts: list[str] = []
            for part in [p.strip() for p in re.split(r"[；;]", line) if p.strip()]:
                if part.startswith("resolution="):
                    resolution = part.split("=", 1)[1].strip()
                elif part.startswith("fix_ref="):
                    fix_ref = part.split("=", 1)[1].strip()
                elif part.startswith("reason="):
                    reason = part.split("=", 1)[1].strip()
                else:
                    free_parts.append(part)
            for part in free_parts:
                if re.match(r"^t\d{3,}$", part) or part in ("main", "PR", "untracked"):
                    if not fix_ref:
                        fix_ref = part
                elif not reason and part not in ("未开", "不办", "无"):
                    reason = part
        if reason in ("未开", "不办", "无"):
            reason = None

    result_fm: dict[str, Any] = {
        "pid": raw_pid,
        "slug": slug,
        "status": status,
    }
    for key in ("created_at", "created_at_source"):
        if fm.get(key):
            result_fm[key] = fm[key]
    if status == "parked":
        if not reason or not str(reason).strip():
            raise MigrationError(f"{source_label}: 暂搁条目缺少暂搁依据 (reason)")
        result_fm["reason"] = str(reason).strip()
    elif status == "closed":
        if not resolution or resolution not in PENDING_VALID_RESOLUTIONS:
            raise MigrationError(
                f"{source_label}: 闭环条目缺少有效闭环结论 (resolution 缺失或非法：{resolution!r})"
            )
        if not reason or not str(reason).strip():
            raise MigrationError(f"{source_label}: 闭环条目缺少闭环依据 (reason)")
        result_fm["resolution"] = resolution
        result_fm["reason"] = str(reason).strip()
        if fix_ref:
            result_fm["fix_ref"] = str(fix_ref).strip()

    return result_fm, body


def _validate_spike_findings_references(
    report_text: str, source_label: str, consumer: Path, finding_nums: set[int]
) -> None:
    finding_refs = set(_FINDING_REF_RE.findall(report_text))
    finding_refs.update(re.findall(r"docs/findings/(d\d{3,})_[a-z0-9_]+", report_text))
    for did in sorted(finding_refs):
        num = int(did[1:])
        findings_dir = consumer / "docs/findings"
        matches = (
            list(findings_dir.glob(f"d{num:03d}_*.md")) + list(findings_dir.glob(f"d{num:04d}_*.md"))
            if findings_dir.is_dir() else []
        )
        if num not in finding_nums and not any(m.is_file() for m in matches):
            raise MigrationError(
                f"{source_label}: 引用的 finding {did} 在 docs/findings/ 中不存在真实文件"
            )


def _validate_spike_closed_evidence(
    report_text: str, source_label: str, consumer: Path, finding_nums: set[int]
) -> None:
    if not report_text.strip():
        raise MigrationError(f"{source_label}: report.md 为空")
    for ph in ("{结论}", "{采纳决定}", "{Findings}", "{结论与采纳}"):
        if ph in report_text:
            raise MigrationError(f"{source_label}: report.md 仍包含未替换占位符 {ph}")
    has_conclusion = any(
        kw in report_text for kw in ("## 结论", "## 结果", "## 决策", "结论：", "结论:")
    )
    if not has_conclusion:
        raise MigrationError(f"{source_label}: report.md 缺少实质结论与闭环证据")
    finding_refs = set(_FINDING_REF_RE.findall(report_text))
    finding_refs.update(re.findall(r"docs/findings/(d\d{3,})_[a-z0-9_]+", report_text))
    if not finding_refs:
        raise MigrationError(
            f"{source_label}: report.md 缺少有效 findings 关联（未包含 dNNN 引用）"
        )
    _validate_spike_findings_references(report_text, source_label, consumer, finding_nums)


def _task_sources(
    sync: ctx.SyncContext, workflow_writes: dict[Path, str]
) -> tuple[list[dict[str, Any]], list[Path]]:
    """收集已有 tasks（当前 + 归档）；支持 3/4 位编号，按数字查重（重复阻断）。"""
    consumer = sync.consumer
    records: list[dict[str, Any]] = []
    dirs_to_clean: list[Path] = []
    seen: dict[int, Path] = {}
    active_dir = consumer / "docs/tasks"
    archive_dir = consumer / "docs/archive/tasks"

    allowed_pre_v3_keys = set(FRONT_MATTER_KEYS)

    def _collect_dir(parent: Path, *, archived: bool) -> None:
        if not parent.is_dir():
            return
        for child in sorted(parent.iterdir()):
            if archived and not _is_entity(child, "tasks"):
                continue
            if not archived:
                if child.name.startswith(".tmp_") or child.name == "task_template":
                    continue
                if child.is_file() and child.name in _CLEANABLE_NAMES:
                    continue
                if not child.is_dir():
                    continue
            m = LEGACY_ANY_TASK_DIR_RE.fullmatch(child.name)
            if not m:
                raise MigrationError(f"非法 task 目录：{sync.rel(child)}")
            orig_tid, raw_digits, slug = m.group(1), m.group(2), m.group(3)
            num = _valid_entity_num(raw_digits, label=sync.rel(child))
            if not SLUG_RE.fullmatch(slug):
                raise MigrationError(f"非法 task slug：{sync.rel(child)}")
            if num in seen:
                raise MigrationError(
                    f"同号多处：t{num:04d} @ {sync.rel(seen[num])} 与 {sync.rel(child)}"
                )
            seen[num] = child
            prog = child / PROGRESS_FILE
            if not prog.is_file() and prog not in workflow_writes:
                label = f"{sync.rel(child)} 缺 progress.md；须先转换 workflow schema" if archived else f"{sync.rel(child)}: 缺失 {PROGRESS_FILE}"
                raise MigrationError(label)
            prog_text = workflow_writes[prog] if prog in workflow_writes else prog.read_text(encoding="utf-8")
            fm, prog_body = parse_front_matter_text(prog_text, source=sync.rel(prog))
            if fm.get("tid") != orig_tid:
                raise MigrationError(
                    f"{sync.rel(prog)}: front matter tid {fm.get('tid')!r} 与目录 {orig_tid!r} 不一致"
                )
            if fm.get("slug") != slug:
                raise MigrationError(
                    f"{sync.rel(prog)}: front matter slug {fm.get('slug')!r} 与目录 {slug!r} 不一致"
                )
            unknown_keys = sorted(set(fm) - allowed_pre_v3_keys)
            if unknown_keys:
                raise MigrationError(
                    f"{sync.rel(prog)}: 包含未知 front matter 字段：{', '.join(unknown_keys)}"
                )
            status = fm.get("status", "")
            if status not in VALID_STATUSES:
                raise MigrationError(f"{sync.rel(prog)}: status 非法（{status!r}）")
            if archived and status not in ("done", "dropped"):
                raise MigrationError(
                    f"{sync.rel(child)}: 归档任务状态与目录矛盾，必须为 done 或 dropped（实际为 {status!r}）"
                )
            created_at = fm.get("created_at")
            if created_at:
                try:
                    validate_created_at(str(created_at))
                except ValueError as error:
                    raise MigrationError(f"{sync.rel(prog)}: {error}") from error
            final_tid = canonical_entry_id("t", num)
            target_dir = active_dir / f"{final_tid}_{slug}"
            if archived and target_dir.exists() and target_dir.as_posix() not in {p.as_posix() for p in seen.values()}:
                raise MigrationError(f"目标占用：{sync.rel(target_dir)} 已存在")
            records.append({
                "num": num,
                "orig_tid": orig_tid,
                "final_tid": final_tid,
                "slug": slug,
                "source_dir": child,
                "target_dir": target_dir,
                "status": status,
                "fm": fm,
                "prog_text": prog_text,
                "prog_body": prog_body,
            })

    _collect_dir(active_dir, archived=False)
    if archive_dir.is_dir():
        dirs_to_clean.append(archive_dir)
        _collect_dir(archive_dir, archived=True)
    return records, dirs_to_clean


def _collect_sources(
    sync: ctx.SyncContext,
) -> tuple[dict[str, list[CandidateIdentity]], dict[tuple, dict], list[Path], list[Path], dict[str, list[int]], list[Path]]:
    """统一收集 d / p / s 全部来源（3/4 位），返回候选与内容数据。"""
    consumer = sync.consumer
    candidates: dict[str, list[CandidateIdentity]] = {"d": [], "p": [], "s": []}
    source_data: dict[tuple, dict] = {}
    dirs_to_clean: list[Path] = []
    legacy_ledgers: list[Path] = []
    ledger_nums: dict[str, list[int]] = {"d": [], "p": []}
    clean_files: list[Path] = []

    # ---- findings：扁平文件 + docs/findings.md 旧总账 ----
    fdir = consumer / "docs/findings"
    if fdir.is_dir():
        for path in sorted(fdir.iterdir()):
            if path.name.startswith(".tmp_"):
                continue
            if path.is_dir():
                raise MigrationError(f"当前 findings 布局禁止嵌套目录：{sync.rel(path)}")
            if not path.is_file():
                continue
            if not re.match(r"^d[0-9]", path.name):
                continue
            m = LEGACY_ANY_FINDING_FILE_RE.fullmatch(path.name)
            if m is None:
                raise MigrationError(f"{sync.rel(path)} 文件名不符合规范 dNNN_slug.md 或 dNNNN_slug.md")
            num = _valid_entity_num(m.group(1), label=sync.rel(path))
            orig_id = f"d{m.group(1)}"
            slug = m.group(2)
            rel = f"docs/findings/{path.name}"
            text = path.read_text(encoding="utf-8")
            _validate_finding_fm(text, orig_id, slug, source_label=rel, strict_4digit=False)
            cand = CandidateIdentity.from_file("d", num, orig_id, slug, rel)
            candidates["d"].append(cand)
            source_data[("d", cand.identity_key, cand.ordinal)] = {
                "kind": "finding_file", "path": path, "text": text,
            }

    f_ledger = consumer / "docs/findings.md"
    if f_ledger.exists() or f_ledger.is_symlink():
        if f_ledger.is_symlink():
            raise MigrationError("旧总账是软链，拒绝迁移：docs/findings.md")
        legacy_ledgers.append(f_ledger)
        for item in plan_legacy_migration(consumer, prefix="d", ledger_rel="docs/findings.md", target_dir=fdir):
            cand = CandidateIdentity.from_ledger(
                "d", item.number, item.entry_id, item.slug, "docs/findings.md", item.ordinal
            )
            candidates["d"].append(cand)
            ledger_nums["d"].append(item.number)
            source_data[("d", cand.identity_key, cand.ordinal)] = {
                "kind": "finding_ledger", "title": item.title, "body": item.body,
            }

    # ---- pending：扁平 + todo/parked/archive + docs/pending.md 旧总账 ----
    p_sources: list[tuple[Path, str]] = []
    pending_flat_dir = consumer / "docs/pending"
    if pending_flat_dir.is_dir():
        dirs_to_clean.append(pending_flat_dir)
        for f in sorted(pending_flat_dir.iterdir()):
            if f.name.startswith(".tmp_") or f.name in _CLEANABLE_NAMES:
                continue
            if f.is_dir() and f.name in ("todo", "parked"):
                continue
            if f.name == "README.md":
                if f.is_symlink():
                    raise MigrationError("docs/pending/README.md 是软链，拒绝迁移")
                kind, _custom = inspect_retired_doc(sync, "docs/pending/README.md")
                if kind == "obsolete_pure":
                    clean_files.append(f)
                    continue
                raise MigrationError(
                    "docs/pending/README.md 含消费仓自定义或未知内容，请迁出后删除再重试迁移"
                )
            if f.is_dir() and not f.is_symlink():
                raise MigrationError(f"当前 pending 布局禁止嵌套目录：{sync.rel(f)}")
            if not f.is_file() or not LEGACY_ANY_PENDING_FILE_RE.fullmatch(f.name):
                raise MigrationError(f"非法 pending 项：{sync.rel(f)}")
            p_sources.append((f, "flat"))

    for rel_dir, sub in (
        ("docs/pending/todo", "todo"),
        ("docs/pending/parked", "parked"),
        ("docs/archive/pending", "archive"),
    ):
        base = consumer / rel_dir
        if base.is_dir():
            # todo/parked inserted BEFORE docs/pending so children clean before parent!
            dirs_to_clean.insert(0, base)
            for f in sorted(base.glob("p*.md")):
                if not f.is_symlink() and f.is_file() and LEGACY_ANY_PENDING_FILE_RE.fullmatch(f.name):
                    p_sources.append((f, sub))

    for path, sub in p_sources:
        match = LEGACY_ANY_PENDING_FILE_RE.fullmatch(path.name)
        assert match is not None
        num = _valid_entity_num(match.group(1), label=sync.rel(path))
        orig_id = f"p{match.group(1)}"
        slug = match.group(2)
        rel = path.relative_to(consumer).as_posix()
        fm, body = _parse_legacy_pending_content(path, path.read_text(encoding="utf-8"), sub, rel, sub)
        _validate_legacy_pending_fm(fm, raw_pid=orig_id, slug=slug, source=rel)
        cand = CandidateIdentity.from_file("p", num, orig_id, slug, rel)
        candidates["p"].append(cand)
        source_data[("p", cand.identity_key, cand.ordinal)] = {
            "kind": "pending_file", "path": path, "fm": fm, "body": body,
        }

    p_ledger = consumer / "docs/pending.md"
    if p_ledger.exists() or p_ledger.is_symlink():
        if p_ledger.is_symlink():
            raise MigrationError("旧总账是软链，拒绝迁移：docs/pending.md")
        legacy_ledgers.append(p_ledger)
        for item in plan_legacy_migration(
            consumer, prefix="p", ledger_rel="docs/pending.md", target_dir=consumer / "docs/pending"
        ):
            cand = CandidateIdentity.from_ledger(
                "p", item.number, item.entry_id, item.slug, "docs/pending.md", item.ordinal
            )
            candidates["p"].append(cand)
            ledger_nums["p"].append(item.number)
            source_data[("p", cand.identity_key, cand.ordinal)] = {
                "kind": "pending_ledger", "title": item.title, "body": item.body,
            }

    # ---- spikes：当前 + 归档 ----
    s_sources: list[tuple[Path, bool]] = []
    adir = consumer / "docs/spikes"
    sdir = consumer / "docs/archive/spikes"
    if adir.is_dir():
        for child in sorted(adir.iterdir()):
            if child.name.startswith(".") or child.name in _CLEANABLE_NAMES or not child.name.startswith("s"):
                continue
            m = LEGACY_ANY_SPIKE_DIR_RE.fullmatch(child.name)
            if not child.is_dir() or m is None:
                raise MigrationError(f"非法 spike 项：{sync.rel(child)}")
            s_sources.append((child, False))
    if sdir.is_dir():
        dirs_to_clean.append(sdir)
        for child in sorted(sdir.iterdir()):
            if _is_entity(child, "spikes"):
                s_sources.append((child, True))

    for child, from_archive in s_sources:
        m = LEGACY_ANY_SPIKE_DIR_RE.fullmatch(child.name)
        assert m is not None
        num = _valid_entity_num(m.group(1), label=sync.rel(child))
        orig_id = f"s{m.group(1)}"
        slug = m.group(2)
        rel = child.relative_to(consumer).as_posix()
        rep = child / "report.md"
        if rep.is_symlink() or not rep.is_file():
            raise MigrationError(f"{sync.rel(child)}: 缺 report.md")
        rep_text = rep.read_text(encoding="utf-8")
        declared_status = None
        if rep_text.startswith("---"):
            fm, body = parse_front_matter_text(rep_text, source=sync.rel(rep))
            declared_status = fm.get("status")
            status = declared_status or "active"
        else:
            fm = {"sid": orig_id, "slug": slug}
            body = rep_text
            status = "active"
        if from_archive:
            if declared_status == "active":
                raise MigrationError(f"{sync.rel(rep)}: 归档 spike 状态与目录矛盾（声明为 active）")
            status = "superseded" if declared_status == "superseded" else "completed"
        final_fm = dict(fm)
        final_fm["status"] = status
        if not final_fm.get("sid"):
            final_fm["sid"] = orig_id
        if not final_fm.get("slug"):
            final_fm["slug"] = slug
        _validate_spike_fm(final_fm, orig_id, slug, rep, sync, strict_4digit=False)
        cand = CandidateIdentity.from_file("s", num, orig_id, slug, rel, is_dir=True)
        candidates["s"].append(cand)
        source_data[("s", cand.identity_key, cand.ordinal)] = {
            "kind": "spike_dir", "path": child, "fm": final_fm, "body": body,
            "report_text": rep_text, "from_archive": from_archive,
        }

    return candidates, source_data, dirs_to_clean, legacy_ledgers, ledger_nums, clean_files


def _strip_h1_and_extract_title(body: str, orig_id: str, slug: str, *, source_label: str) -> tuple[str, str]:
    """校验并剥离围栏外首个 `# pNNN {title}` 标题行，提取 title 与剩余业务正文。"""
    validated = validate_and_rewrite_h1(body, "p", orig_id, orig_id, source_label=source_label)
    fence = FenceState()
    lines = validated.splitlines()
    title = ""
    kept: list[str] = []
    removed_h1 = False
    for line in lines:
        if fence.feed(line):
            kept.append(line)
            continue
        if not removed_h1:
            m = re.match(r"^ {0,3}#[ \t]+(.*)$", line)
            if m:
                raw_title = m.group(1).strip()
                m_id = re.match(r"^p[0-9]{3,4}(?![0-9])[ \t]*(.*)$", raw_title)
                title = (m_id.group(1).strip() if m_id else raw_title) or slug
                removed_h1 = True
                continue
        kept.append(line)
    remaining = "\n".join(kept).lstrip("\r\n").rstrip()
    return title or slug, remaining


def _split_pending_body(remaining_body: str) -> tuple[str, list[str], str]:
    """拆分业务正文与状态审计行，并基于围栏外 `- 现象：` + `- 根因：` 判别 kind。"""
    fence = FenceState()
    business_lines: list[str] = []
    history_lines: list[str] = []
    has_phenomenon = False
    has_root_cause = False

    for line in remaining_body.splitlines():
        if fence.feed(line):
            business_lines.append(line)
            continue
        if _STATUS_HISTORY_LINE_RE.match(line):
            history_lines.append(line.rstrip())
            continue
        if _BUG_PHENOMENON_RE.match(line):
            has_phenomenon = True
        if _BUG_ROOT_CAUSE_RE.match(line):
            has_root_cause = True
        business_lines.append(line)

    kind = "bug" if (has_phenomenon and has_root_cause) else "entry"
    business_body = "\n".join(business_lines).strip()
    return kind, history_lines, business_body


def _map_transferred_target(fix_ref: str | None, p_to_t: dict[str, str]) -> str:
    if not fix_ref:
        return ""
    ref = fix_ref.strip()
    if ref in p_to_t:
        return p_to_t[ref]
    m_t = _TID_3DIGIT_RE.fullmatch(ref)
    if m_t:
        return f"t{int(m_t.group(1)):04d}"
    return ref


def _render_converted_progress_body(
    *,
    status: str,
    orig_id: str,
    note_summary: str,
    history_lines: list[str],
    reason: str = "",
) -> str:
    note_entries = list(history_lines)
    note_entries.append(f"- 迁移来源：原 {orig_id}")
    parts = [
        f"# {PROGRESS_TITLE}",
        "",
        "front matter 只经 `task.py` 修改；reviewer 只写对应 `review_*.md`。",
        "",
        "## 实施笔记",
        "",
        IMPLEMENTATION_NOTE_GUIDANCE[0],
        "",
        IMPLEMENTATION_NOTE_GUIDANCE[1],
        "",
        *note_entries,
        "",
        "## Review 处置",
        "",
        "无",
        "",
        "## 收尾报告",
        "",
        "### 验收与验证",
        "",
        "- task：[`task.md`](task.md)",
    ]
    if status == "done":
        parts.extend([
            "- 结果：全部满足",
            f"- 测试：{reason}（历史 pending resolved 迁移）",
            "- 黑盒：历史直修迁移，无独立黑盒重跑",
            "- review：无（delivery_mode=direct，历史 pending resolved 迁移）",
            "- AC 判定：草稿直修不适用",
            "",
            "### 结果摘要",
            "",
            f"- 原 pending `{orig_id}` 已闭环（resolved）：{note_summary}",
            "",
            "### 长期文档闭环",
            "",
            f"- specs_index: not_applicable: 历史 pending {orig_id} 迁移",
        ])
    else:
        parts.extend([
            "- 结果：全部满足 / 未满足",
            "- 测试：待执行时填写",
            "- 黑盒：待执行时填写",
            "- review：待执行时填写",
            "- AC 判定：见 `task.md` 行内打勾",
            "",
            "### 结果摘要",
            "",
            "- 待执行时填写；遗留只写引用，不复制正文",
            "",
            "### 长期文档闭环",
            "",
            "在 active spec 的 front matter `tasks` 清单中登记当前 tid（`task.py specs --json`）；"
            "无长期 spec 变更时写 `- specs_index: not_applicable: 具体原因`。",
        ])
    return "\n".join(parts) + "\n"


def _build_converted_pending_item(
    *,
    cand: CandidateIdentity,
    data: dict[str, Any],
    final_tid: str,
    target_dir: Path,
    p_to_t: dict[str, str],
    pre_sync_head: str,
    path_mappings: list[tuple[str, str, bool]],
    consumer: Path,
) -> PendingItem:
    raw_fm = dict(data["fm"]) if data["kind"] == "pending_file" else {
        "pid": cand.orig_id, "slug": cand.slug, "status": "todo",
    }
    if data["kind"] == "pending_ledger":
        title = str(data.get("title", "")).strip() or cand.slug
        remaining = str(data.get("body", "")).strip()
    else:
        title, remaining = _strip_h1_and_extract_title(
            data["body"], cand.orig_id, cand.slug, source_label=cand.identity_key
        )
    kind, history_lines, business_body = _split_pending_body(remaining)

    legacy_status = raw_fm["status"]
    legacy_res = raw_fm.get("resolution", "")
    legacy_reason = str(raw_fm.get("reason", "")).strip()
    legacy_fix_ref = str(raw_fm.get("fix_ref", "")).strip()

    delivery_mode = ""
    resolution = ""
    note = ""
    handoff_json_text: str | None = None

    if legacy_status == "todo":
        new_status = "draft"
    elif legacy_status == "parked":
        new_status = "parked"
        note = legacy_reason
    elif legacy_res == "resolved":
        new_status = "done"
        delivery_mode = "direct"
        mapped_fix = _map_transferred_target(legacy_fix_ref, p_to_t) if legacy_fix_ref else ""
        note = f"{legacy_reason}（原 fix_ref: {mapped_fix}）" if mapped_fix else legacy_reason
        if not pre_sync_head:
            raise MigrationError(
                f"{cand.identity_key}: 仓库无 HEAD 提交，无法为已闭环条目生成 handoff base_sha"
            )
        handoff_dict = {
            "tid": final_tid,
            "status": "done",
            "delivery_mode": "direct",
            "base_sha": pre_sync_head,
            "tests": f"{legacy_reason}（历史 pending resolved 迁移）",
            "blackbox": "历史直修迁移，无独立黑盒重跑",
            "review": "无（delivery_mode=direct，历史 pending resolved 迁移）",
            "follow_up_tasks": [],
            "findings": [],
            "legacy_impl_sha": pre_sync_head,
        }
        validate_handoff(handoff_dict, source=f"{final_tid}/handoff.json")
        handoff_json_text = json.dumps(handoff_dict, ensure_ascii=False, indent=2) + "\n"
    elif legacy_res in ("obsolete", "duplicate"):
        new_status = "dropped"
        resolution = legacy_res
        note = legacy_reason
    elif legacy_res == "transferred":
        new_status = "dropped"
        resolution = "combined"
        mapped_target = _map_transferred_target(legacy_fix_ref, p_to_t)
        if mapped_target:
            note = f"transferred to {mapped_target}: {legacy_reason}"
        else:
            note = f"transferred: {legacy_reason}"
    else:
        raise MigrationError(f"{cand.identity_key}: 不支持的 pending 状态/resolution：{legacy_status}/{legacy_res}")

    origin_line = f"- 迁移来源：原 {cand.orig_id}"
    if business_body:
        raw_task_md = f"# Task spec\n\n## 背景\n\n{business_body}\n\n{origin_line}\n"
    else:
        raw_task_md = f"# Task spec\n\n## 背景\n\n{origin_line}\n"

    rel_dir = f"docs/tasks/{final_tid}_{cand.slug}"
    final_task_rel = f"{rel_dir}/task.md"
    final_prog_rel = f"{rel_dir}/{PROGRESS_FILE}"

    final_task_md = _rewrite_task_spec_text(
        raw_task_md,
        doc_rel=cand.doc_base,
        final_doc_rel=final_task_rel,
        path_mappings=path_mappings,
        consumer=consumer,
    )

    fm_out: dict[str, Any] = {
        "tid": final_tid,
        "slug": cand.slug,
        "title": title,
        "kind": kind,
        "created_at": raw_fm.get("created_at", ""),
        "status": new_status,
        "delivery_mode": delivery_mode,
        "resolution": resolution,
        "branch": "",
        "worktree": "",
        "review_level": "",
        "review_limit": "5",
        "verify_limit": "5",
        "diff_anchor": "",
        "spec_source_sha": "",
        "depends_on": "",
        "conflicts_with": "",
        "note": note,
    }
    if raw_fm.get("created_at_source"):
        fm_out["created_at_source"] = raw_fm["created_at_source"]
    else:
        fm_out["created_at_source"] = ""

    task_record(fm_out, directory=rel_dir, source=final_prog_rel)

    raw_prog_body = _render_converted_progress_body(
        status=new_status,
        orig_id=cand.orig_id,
        note_summary=note,
        history_lines=history_lines,
        reason=legacy_reason,
    )
    final_prog_body = _rewrite_progress_body_text(
        raw_prog_body,
        p_to_t=p_to_t,
        doc_rel=cand.doc_base,
        final_doc_rel=final_prog_rel,
        path_mappings=path_mappings,
        consumer=consumer,
    )
    final_prog_md = dump_front_matter(fm_out) + "\n" + final_prog_body.lstrip("\r\n")

    return PendingItem(
        orig_pid=cand.orig_id,
        orig_pid_4d=f"p{cand.orig_num:04d}",
        final_tid=final_tid,
        slug=cand.slug,
        kind=kind,
        source_path=(consumer / "docs/pending.md" if cand.ledger else data["path"]),
        target_dir=consumer / rel_dir,
        status=new_status,
        resolution=resolution,
        note=note,
        task_md_content=final_task_md,
        progress_md_content=final_prog_md,
        handoff_json_content=handoff_json_text,
        source_rel=cand.identity_key,
        from_ledger=cand.ledger,
        doc_base_rel=cand.doc_base,
    )


def _table_cell_spans(line: str) -> list[tuple[int, int]] | None:
    """与 repo_task.review.table_cells 同构的单元格切片定位，保留转义与行内反引号原样。"""
    stripped = line.strip()
    if not stripped.startswith("|") or not stripped.endswith("|") or len(stripped) < 2:
        return None
    lead = len(line) - len(line.lstrip())
    start = lead
    end = lead + len(stripped) - 1
    spans: list[tuple[int, int]] = []
    cell_start = start + 1
    code_fence = ""
    index = start + 1
    while index < end:
        char = line[index]
        if char == "\\" and index + 1 < end:
            index += 2
            continue
        if char == "`":
            run_end = index
            while run_end < end and line[run_end] == "`":
                run_end += 1
            marker = line[index:run_end]
            if not code_fence:
                code_fence = marker
            elif marker == code_fence:
                code_fence = ""
            index = run_end
            continue
        if char == "|" and not code_fence:
            spans.append((cell_start, index))
            cell_start = index + 1
        index += 1
    spans.append((cell_start, end))
    return spans


def _rewrite_progress_body_text(
    body: str,
    *,
    p_to_t: dict[str, str],
    doc_rel: str,
    final_doc_rel: str,
    path_mappings: list[tuple[str, str, bool]],
    consumer: Path,
) -> str:
    relocated = update_exact_path_references(
        body, doc_rel=doc_rel, final_doc_rel=final_doc_rel,
        path_mappings=path_mappings, consumer=consumer,
    )

    def _rewrite_fix_cell(seg: str) -> str:
        seg = _PID_3OR4_RE.sub(
            lambda m: p_to_t.get(f"p{m.group(1)}", p_to_t.get(f"p{int(m.group(1)):04d}", m.group(0))),
            seg,
        )
        return _TID_3DIGIT_RE.sub(lambda m: f"t{int(m.group(1)):04d}", seg)

    fence = FenceState()
    in_review_disposition = False
    fix_ref_col: int | None = None
    pending_header_cols: int | None = None
    pending_fix_col: int | None = None
    out: list[str] = []

    for line in relocated.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        ending = line[len(stripped):]
        if fence.feed(stripped):
            out.append(line)
            continue
        updated = _upgrade_finding_tags(stripped)
        heading_match = HEADING_RE.fullmatch(updated)
        if heading_match and len(heading_match.group(1)) == 2:
            in_review_disposition = heading_match.group(2).strip() == "Review 处置"
            fix_ref_col = None
            pending_header_cols = None
            pending_fix_col = None
            out.append(updated + ending)
            continue
        if in_review_disposition:
            cells = table_cells(updated)
            spans = _table_cell_spans(updated) if cells is not None else None
            if cells is None or spans is None:
                fix_ref_col = None
                pending_header_cols = None
                pending_fix_col = None
            elif pending_header_cols is not None:
                if len(cells) == pending_header_cols and is_separator_row(cells):
                    fix_ref_col = pending_fix_col
                    pending_header_cols = None
                    pending_fix_col = None
                else:
                    pending_header_cols = None
                    pending_fix_col = None
                    fix_ref_col = None
                    if "finding_id" in cells and "fix_ref" in cells:
                        pending_header_cols = len(cells)
                        pending_fix_col = cells.index("fix_ref")
            elif fix_ref_col is None:
                if "finding_id" in cells and "fix_ref" in cells:
                    pending_header_cols = len(cells)
                    pending_fix_col = cells.index("fix_ref")
            else:
                if fix_ref_col < len(spans):
                    c_start, c_end = spans[fix_ref_col]
                    new_cell = _rewrite_prose_segments(updated[c_start:c_end], _rewrite_fix_cell)
                    updated = updated[:c_start] + new_cell + updated[c_end:]
        out.append(updated + ending)

    return "".join(out)


def _normalize_ac_3to4(line: str) -> str:
    return _rewrite_prose_segments(
        line, lambda seg: _AC_3DIGIT_RE.sub(lambda m: f"AC-{int(m.group(1)):04d}", seg)
    )


def _upgrade_ac_ids(text: str) -> str:
    """三位 AC 编号统一升四位（围栏、链接目标、外链与文件路径原样保留）。"""
    return _rewrite_outside_fences(text, _normalize_ac_3to4)


def _rewrite_task_spec_text(
    text: str,
    *,
    doc_rel: str,
    final_doc_rel: str,
    path_mappings: list[tuple[str, str, bool]],
    consumer: Path,
) -> str:
    relocated = update_exact_path_references(
        text,
        doc_rel=doc_rel,
        final_doc_rel=final_doc_rel,
        path_mappings=path_mappings,
        consumer=consumer,
    )
    return _upgrade_ac_ids(relocated)


def _rewrite_review_report(text: str) -> str:
    def _transform_line(line: str) -> str:
        if line.lstrip().startswith("reviewed_scope:"):
            return line
        updated = _normalize_ac_3to4(line)
        updated = _upgrade_finding_tags(updated)
        return updated

    return _rewrite_outside_fences(text, _transform_line)


def _fm_semantically_current(
    fm_old: dict[str, Any], ordered_fm: dict[str, str], *, rel_dir: str
) -> bool:
    """判断存量 progress.md front matter 是否已在语义上等价于目标 v3 规范。"""
    try:
        task_record(fm_old, directory=rel_dir, source=f"{rel_dir}/{PROGRESS_FILE}")
    except TaskDataError:
        return False
    for k, exp in ordered_fm.items():
        raw = fm_old.get(k, "")
        old_str = "" if raw is None else str(raw)
        if k in ("review_limit", "verify_limit") and old_str == "" and exp == "5":
            continue
        if old_str != str(exp):
            return False
    return True


def _is_already_valid_v3_handoff(data: dict, *, expected_tid: str) -> bool:
    try:
        validate_handoff(data, source=expected_tid)
    except TaskDataError:
        return False
    return data.get("tid") == expected_tid


def _upgrade_existing_task(
    rec: dict[str, Any],
    *,
    consumer: Path,
    workflow_writes: dict[Path, str],
    p_to_t: dict[str, str],
    d_id_map: dict[str, str],
    path_mappings: list[tuple[str, str, bool]],
    pre_sync_head: str,
) -> TaskUpgrade:
    orig_tid = rec["orig_tid"]
    final_tid = rec["final_tid"]
    slug = rec["slug"]
    source_dir = rec["source_dir"]
    target_dir = rec["target_dir"]
    rel_src_dir = source_dir.relative_to(consumer).as_posix()
    rel_dst_dir = target_dir.relative_to(consumer).as_posix()
    fm_old = dict(rec["fm"])
    status = rec["status"]

    files_to_write: dict[Path, str] = {}
    needs_write = source_dir != target_dir

    # ---- inspect existing handoff.json ----
    handoff_src = source_dir / "handoff.json"
    handoff_dst = target_dir / "handoff.json"
    old_handoff_raw: dict[str, Any] | None = None
    inferred_delivery_mode = ""

    if handoff_src.is_file() and not handoff_src.is_symlink():
        try:
            loaded = json.loads(handoff_src.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise MigrationError(f"{rel_src_dir}/handoff.json 解析失败：{error}") from error
        if not isinstance(loaded, dict) or "tid" not in loaded or "status" not in loaded:
            raise MigrationError(
                f"{rel_src_dir}/handoff.json 结构损坏：须为包含 tid 与 status 的 JSON 对象"
            )
        old_handoff_raw = loaded
        raw_mode = loaded.get("delivery_mode")
        if raw_mode is not None:
            if raw_mode not in ("standard", "direct"):
                raise MigrationError(
                    f"{rel_src_dir}/handoff.json delivery_mode 非法：{raw_mode!r}"
                )
            detected_mode = raw_mode
        elif any(k in loaded for k in STANDARD_EXTRA_TYPES):
            detected_mode = "standard"
        else:
            detected_mode = "direct"
        if status == "done":
            inferred_delivery_mode = detected_mode

        if not _is_already_valid_v3_handoff(loaded, expected_tid=final_tid):
            upgraded_h: dict[str, Any] = {}
            upgraded_h["tid"] = final_tid
            upgraded_h["status"] = loaded["status"]
            mode = inferred_delivery_mode or detected_mode
            upgraded_h["delivery_mode"] = mode
            upgraded_h["base_sha"] = loaded.get("base_sha", "")
            upgraded_h["tests"] = loaded.get("tests", "")
            upgraded_h["blackbox"] = loaded.get("blackbox", "")
            upgraded_h["review"] = loaded.get("review", "")
            if mode == "standard":
                for k in ("attempt", "execution_id", "spec_source_sha", "review_scope"):
                    if k in loaded:
                        upgraded_h[k] = loaded[k]
                if not str(upgraded_h.get("spec_source_sha") or "").strip():
                    fallback_spec_sha = str(
                        fm_old.get("spec_source_sha") or loaded.get("base_sha") or ""
                    ).strip()
                    if fallback_spec_sha:
                        upgraded_h["spec_source_sha"] = fallback_spec_sha
                branch_val = str(loaded.get("branch", ""))
                if branch_val:
                    upgraded_h["branch"] = re.sub(
                        r"^t([0-9]{3})_", lambda m: f"t{int(m.group(1)):04d}_", branch_val
                    )
            raw_follow = loaded.get("follow_up_tasks")
            if raw_follow is None:
                raw_follow = loaded.get("pending", [])
            if not isinstance(raw_follow, list):
                raise MigrationError(f"{rel_src_dir}/handoff.json pending/follow_up_tasks 非数组")
            mapped_follow: list[str] = []
            for item in raw_follow:
                if not isinstance(item, str):
                    raise MigrationError(f"{rel_src_dir}/handoff.json follow-up 非字符串：{item!r}")
                if item in p_to_t:
                    mapped_follow.append(p_to_t[item])
                elif re.fullmatch(r"p[0-9]{3,4}", item):
                    key4 = f"p{int(item[1:]):04d}"
                    if key4 not in p_to_t:
                        raise MigrationError(
                            f"{rel_src_dir}/handoff.json 引用无法确定映射的 pending {item!r}"
                        )
                    mapped_follow.append(p_to_t[key4])
                elif TID_RE.fullmatch(item):
                    mapped_follow.append(item)
                elif _TID_3DIGIT_RE.fullmatch(item):
                    mapped_follow.append(f"t{int(item[1:]):04d}")
                else:
                    raise MigrationError(f"{rel_src_dir}/handoff.json follow-up ID 非法：{item!r}")
            upgraded_h["follow_up_tasks"] = sorted(set(mapped_follow), key=lambda x: int(x[1:]))

            raw_findings = loaded.get("findings", [])
            if not isinstance(raw_findings, list):
                raise MigrationError(f"{rel_src_dir}/handoff.json findings 非数组")
            mapped_findings: list[str] = []
            for item in raw_findings:
                if not isinstance(item, str):
                    raise MigrationError(f"{rel_src_dir}/handoff.json finding 非字符串：{item!r}")
                if item in d_id_map:
                    mapped_findings.append(d_id_map[item])
                elif DID_RE.fullmatch(item):
                    mapped_findings.append(item)
                elif _DID_3DIGIT_RE.fullmatch(item):
                    mapped_findings.append(f"d{int(item[1:]):04d}")
                else:
                    raise MigrationError(f"{rel_src_dir}/handoff.json finding ID 非法：{item!r}")
            upgraded_h["findings"] = sorted(set(mapped_findings), key=lambda x: int(x[1:]))

            impl_sha = _resolve_legacy_impl_sha(
                consumer,
                source_dir.name,
                handoff_src,
                loaded,
                source_label=f"{rel_src_dir}/handoff.json",
            )
            upgraded_h["legacy_impl_sha"] = impl_sha
            try:
                validate_handoff(upgraded_h, source=f"{rel_dst_dir}/handoff.json")
            except TaskDataError as error:
                raise MigrationError(str(error)) from error
            new_h_text = json.dumps(upgraded_h, ensure_ascii=False, indent=2) + "\n"
            files_to_write[handoff_dst] = new_h_text
            needs_write = True
    elif status == "done" and pre_sync_head:
        # 历史无 handoff.json 的归档 done 任务：合成合法 direct handoff，绑定迁移前主干 HEAD
        inferred_delivery_mode = "direct"
        synth = {
            "tid": final_tid,
            "status": "done",
            "delivery_mode": "direct",
            "base_sha": pre_sync_head,
            "tests": "历史迁移（未记录细节）",
            "blackbox": "历史迁移（未记录细节）",
            "review": "无（delivery_mode=direct，历史 done 无回执迁移）",
            "follow_up_tasks": [],
            "findings": [],
            "legacy_impl_sha": pre_sync_head,
        }
        validate_handoff(synth, source=f"{rel_dst_dir}/handoff.json")
        files_to_write[handoff_dst] = json.dumps(synth, ensure_ascii=False, indent=2) + "\n"
        needs_write = True

    # ---- upgrade progress.md ----
    new_fm = dict(fm_old)
    new_fm["tid"] = final_tid
    new_fm["slug"] = slug
    new_fm.setdefault("title", slug)
    if new_fm.get("kind") not in TASK_KINDS:
        new_fm["kind"] = "entry"
    new_fm.setdefault("created_at", "")
    new_fm.setdefault("created_at_source", "")
    if status == "done":
        declared_mode = str(fm_old.get("delivery_mode", "") or "")
        if declared_mode in ("standard", "direct"):
            mode = declared_mode
        elif inferred_delivery_mode in ("standard", "direct"):
            mode = inferred_delivery_mode
        else:
            mode = "direct"
        new_fm["delivery_mode"] = mode
    else:
        new_fm["delivery_mode"] = ""
        mode = ""

    if status == "dropped":
        res = fm_old.get("resolution", "")
        if res not in ("obsolete", "duplicate", "combined", "rejected"):
            note_lower = str(fm_old.get("note", "")).lower()
            res = "combined" if any(k in note_lower for k in ("合并", "merge", "combined")) else "rejected"
        new_fm["resolution"] = res
        if not str(fm_old.get("note", "")).strip():
            new_fm["note"] = "历史已放弃任务（迁移补齐）"
        else:
            new_fm["note"] = str(fm_old["note"])
    else:
        new_fm["resolution"] = ""
        new_fm["note"] = str(fm_old.get("note", ""))

    for edge_key in ("depends_on", "conflicts_with"):
        raw_edge = str(fm_old.get(edge_key, ""))
        if raw_edge.strip():
            items = [x.strip() for x in raw_edge.split(",") if x.strip()]
            new_fm[edge_key] = ",".join(_normalize_3to4("t", x) for x in items)
        else:
            new_fm[edge_key] = ""

    for str_key in ("branch", "worktree", "diff_anchor", "spec_source_sha"):
        val = str(fm_old.get(str_key, ""))
        if str_key == "branch" and val:
            val = _TID_PATH_3TO4_RE.sub(lambda m: f"t{int(m.group(1)):04d}_", val)
        elif str_key == "worktree" and val:
            val = _WORKTREE_TID_3TO4_RE.sub(lambda m: f"_t{int(m.group(1)):04d}", val)
        new_fm[str_key] = val

    # 六态交叉字段归一：只用回执/迁移前版本等已有证据补齐，缺证据的调度字段清空到合法形态。
    own_branch = f"{final_tid}_{slug}"
    derived_worktree = f"../{consumer.name}_{final_tid}"

    def _is_derived_worktree(value: str) -> bool:
        parts = PurePosixPath(value).parts if value else ()
        return (
            len(parts) == 2 and parts[0] == ".."
            and parts[1].endswith(f"_{final_tid}") and "\\" not in value
        )

    if status == "todo":
        for clear_k in ("branch", "worktree", "diff_anchor", "spec_source_sha"):
            new_fm[clear_k] = ""
    elif status == "active":
        new_fm["branch"] = own_branch
        if not _is_derived_worktree(str(new_fm.get("worktree", "") or "")):
            new_fm["worktree"] = derived_worktree
        if not new_fm.get("diff_anchor"):
            new_fm["diff_anchor"] = pre_sync_head
        if not new_fm.get("spec_source_sha"):
            new_fm["spec_source_sha"] = pre_sync_head
    elif status == "done" and mode == "standard":
        if new_fm.get("branch") != own_branch:
            new_fm["branch"] = own_branch
        new_fm["worktree"] = ""
        handoff_raw = old_handoff_raw or {}
        if not new_fm.get("diff_anchor"):
            new_fm["diff_anchor"] = str(handoff_raw.get("base_sha", "") or "")
        if not new_fm.get("spec_source_sha"):
            new_fm["spec_source_sha"] = str(
                handoff_raw.get("spec_source_sha", "") or handoff_raw.get("base_sha", "") or ""
            )
    elif status == "dropped":
        started_complete = (
            new_fm.get("branch") == own_branch
            and bool(new_fm.get("diff_anchor"))
            and bool(new_fm.get("spec_source_sha"))
        )
        if not started_complete:
            for clear_k in ("branch", "worktree", "diff_anchor", "spec_source_sha"):
                new_fm[clear_k] = ""
        elif not _is_derived_worktree(str(new_fm.get("worktree", "") or "")):
            new_fm["worktree"] = ""

    if status in ("draft", "parked") or (status == "done" and mode == "direct"):
        for clear_k in ("branch", "worktree", "diff_anchor", "spec_source_sha", "review_level"):
            new_fm[clear_k] = ""
        if status in ("draft", "parked"):
            new_fm["depends_on"] = ""
            new_fm["conflicts_with"] = ""
    elif status == "dropped":
        rl = fm_old.get("review_level", "")
        if new_fm.get("branch") and rl not in REVIEW_LEVELS:
            new_fm["review_level"] = DEFAULT_REVIEW_LEVEL
        else:
            new_fm["review_level"] = rl if (rl == "" or rl in REVIEW_LEVELS) else DEFAULT_REVIEW_LEVEL
    else:
        rl = fm_old.get("review_level", "")
        new_fm["review_level"] = rl if rl in REVIEW_LEVELS else DEFAULT_REVIEW_LEVEL

    new_fm["review_limit"] = str(fm_old.get("review_limit", "") or "5")
    new_fm["verify_limit"] = str(fm_old.get("verify_limit", "") or "5")

    ordered_fm = {k: new_fm.get(k, "") for k in FRONT_MATTER_KEYS}
    task_record(ordered_fm, directory=rel_dst_dir, source=f"{rel_dst_dir}/{PROGRESS_FILE}")

    new_prog_body = _rewrite_progress_body_text(
        rec["prog_body"],
        p_to_t=p_to_t,
        doc_rel=f"{rel_src_dir}/{PROGRESS_FILE}",
        final_doc_rel=f"{rel_dst_dir}/{PROGRESS_FILE}",
        path_mappings=path_mappings,
        consumer=consumer,
    )
    fm_current = (
        source_dir == target_dir
        and orig_tid == final_tid
        and _fm_semantically_current(fm_old, ordered_fm, rel_dir=rel_dst_dir)
    )
    body_changed = new_prog_body != rec["prog_body"]
    if not fm_current or body_changed or source_dir != target_dir:
        new_prog_text = dump_front_matter(ordered_fm) + "\n" + new_prog_body.lstrip("\r\n")
        if new_prog_text != rec["prog_text"] or source_dir != target_dir:
            files_to_write[target_dir / PROGRESS_FILE] = new_prog_text
            if not fm_current or body_changed:
                needs_write = True

    # ---- upgrade task.md ----
    spec_src = source_dir / "task.md"
    if spec_src.is_file() or spec_src in workflow_writes:
        old_spec = workflow_writes[spec_src] if spec_src in workflow_writes else spec_src.read_text(encoding="utf-8")
        new_spec = _rewrite_task_spec_text(
            old_spec,
            doc_rel=f"{rel_src_dir}/task.md",
            final_doc_rel=f"{rel_dst_dir}/task.md",
            path_mappings=path_mappings,
            consumer=consumer,
        )
        if new_spec != old_spec:
            files_to_write[target_dir / "task.md"] = new_spec
            needs_write = True

    # ---- upgrade review_*.md ----
    for rev_path in sorted(source_dir.glob("review_*.md")):
        if rev_path.is_symlink() or not rev_path.is_file():
            continue
        old_rev = rev_path.read_text(encoding="utf-8")
        new_rev = _rewrite_review_report(old_rev)
        if new_rev != old_rev:
            files_to_write[target_dir / rev_path.name] = new_rev
            needs_write = True

    return TaskUpgrade(
        num=rec["num"],
        orig_tid=orig_tid,
        final_tid=final_tid,
        slug=slug,
        source_dir=source_dir,
        target_dir=target_dir,
        status=status,
        files_to_write=files_to_write,
        needs_write=needs_write,
    )


def _upgrade_spec_file(
    path: Path,
    *,
    consumer: Path,
    path_mappings: list[tuple[str, str, bool]],
    final_path: Path | None = None,
    orig_rel: str | None = None,
) -> tuple[Path, str, str] | None:
    if path.is_symlink() or not path.is_file():
        return None
    target = final_path or path
    text = path.read_text(encoding="utf-8")
    doc_rel = orig_rel or path.relative_to(consumer).as_posix()
    final_rel = target.relative_to(consumer).as_posix()
    if not text.startswith("---"):
        new_body = update_exact_path_references(
            text, doc_rel=doc_rel, final_doc_rel=final_rel,
            path_mappings=path_mappings, consumer=consumer,
        )
        return (target, text, new_body) if new_body != text else None
    try:
        fm, body = parse_front_matter_text(text, source=doc_rel)
    except TaskDataError:
        return None
    if not SPEC_FM_KEYS.issubset(fm):
        new_text = update_exact_path_references(
            text, doc_rel=doc_rel, final_doc_rel=final_rel,
            path_mappings=path_mappings, consumer=consumer,
        )
        return (target, text, new_text) if new_text != text else None
    tasks_raw = fm.get("tasks", "")
    tokens = (
        [t.strip() for t in str(tasks_raw).strip("[]").split(",") if t.strip()]
        if isinstance(tasks_raw, str)
        else list(tasks_raw)
    )
    upgraded_tokens = [
        _normalize_3to4("t", tok) if _TID_3DIGIT_RE.fullmatch(tok) else tok for tok in tokens
    ]
    new_body = update_exact_path_references(
        body, doc_rel=doc_rel, final_doc_rel=final_rel,
        path_mappings=path_mappings, consumer=consumer,
    )
    extra = sorted(set(fm) - SPEC_FM_KEYS)
    if extra:
        raise MigrationError(
            f"{final_rel}: front matter 只允许 slug/status/tasks 三个键，多余字段：{', '.join(extra)}"
        )
    if upgraded_tokens == tokens and new_body == body:
        return None
    try:
        rec = build_spec(
            str(fm["slug"]), str(fm["status"]), upgraded_tokens, new_body, source=final_rel, path=target
        )
    except TaskDataError as error:
        raise MigrationError(f"{final_rel}: {error}") from error
    new_text = render_spec_text(rec["slug"], rec["status"], rec["tasks"], rec["body"])
    return (target, text, new_text) if new_text != text else None


def _read_state_source(consumer: Path, state_name: str, legacy_rels: tuple[str, ...]) -> tuple[Path, str] | None:
    common_path = common_state_dir(consumer) / state_name
    if common_path.is_file() and not common_path.is_symlink():
        return common_path, common_path.read_text(encoding="utf-8")
    for rel in legacy_rels:
        candidate = consumer / rel
        if candidate.is_file() and not candidate.is_symlink():
            return candidate, candidate.read_text(encoding="utf-8")
    return None


def _upgrade_ledger_text(raw: str) -> str:
    out_lines: list[str] = []
    any_changed = False
    for raw_line in raw.splitlines():
        if not raw_line.strip():
            out_lines.append(raw_line)
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            out_lines.append(raw_line)
            continue
        if not isinstance(obj, dict):
            out_lines.append(raw_line)
            continue
        line_changed = False
        for key in ("tid",):
            if isinstance(obj.get(key), str) and _TID_3DIGIT_RE.fullmatch(obj[key]):
                obj[key] = _normalize_3to4("t", obj[key])
                line_changed = True
        for key in ("branch", "base_branch"):
            if isinstance(obj.get(key), str) and obj[key]:
                updated = _TID_PATH_3TO4_RE.sub(
                    lambda m: f"t{int(m.group(1)):04d}_",
                    obj[key],
                )
                if updated != obj[key]:
                    obj[key] = updated
                    line_changed = True
        if isinstance(obj.get("worktree"), str) and obj["worktree"]:
            updated_wt = _WORKTREE_TID_3TO4_RE.sub(
                lambda m: f"_t{int(m.group(1)):04d}",
                obj["worktree"],
            )
            if updated_wt != obj["worktree"]:
                obj["worktree"] = updated_wt
                line_changed = True
        for key in ("members", "tids", "chain"):
            if isinstance(obj.get(key), list):
                updated_list = [
                    _normalize_3to4("t", item) if isinstance(item, str) and _TID_3DIGIT_RE.fullmatch(item) else item
                    for item in obj[key]
                ]
                if updated_list != obj[key]:
                    obj[key] = updated_list
                    line_changed = True
        if line_changed:
            any_changed = True
            out_lines.append(json.dumps(obj, ensure_ascii=False))
        else:
            out_lines.append(raw_line)
    if not any_changed:
        return raw
    return "\n".join(out_lines) + ("\n" if raw.endswith("\n") and out_lines else "")


def _upgrade_goal_text(raw: str) -> str:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if not isinstance(data, dict):
        return raw
    changed = False
    if isinstance(data.get("queue"), list):
        updated_queue = [
            _normalize_3to4("t", x) if isinstance(x, str) and _TID_3DIGIT_RE.fullmatch(x) else x
            for x in data["queue"]
        ]
        if updated_queue != data["queue"]:
            data["queue"] = updated_queue
            changed = True
    if isinstance(data.get("edges"), list):
        for edge in data["edges"]:
            if isinstance(edge, dict):
                for k in ("from", "to"):
                    if isinstance(edge.get(k), str) and _TID_3DIGIT_RE.fullmatch(edge[k]):
                        edge[k] = _normalize_3to4("t", edge[k])
                        changed = True
    if not changed:
        return raw
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _upgrade_audit_text(raw: str) -> str:
    return _TID_3DIGIT_RE.sub(lambda m: f"t{int(m.group(1)):04d}", raw)


def _upgrade_statusline_text(raw: str) -> str:
    return _upgrade_ledger_text(raw)


def _collect_state_updates(consumer: Path) -> list[StateUpdate]:
    specs = (
        ("ledger.jsonl", ("docs/runtime/dispatch_ledger.jsonl",), _upgrade_ledger_text),
        ("tasks_audit.log", ("docs/runtime/tasks_audit.log",), _upgrade_audit_text),
        ("goal_queue.json", ("docs/runtime/goal_queue.json",), _upgrade_goal_text),
        ("statusline_workdir.jsonl", (".scratch/statusline_workdir.jsonl", "docs/runtime/statusline_workdir.jsonl"), _upgrade_statusline_text),
    )
    updates: list[StateUpdate] = []
    for name, legacy_rels, upgrader in specs:
        loaded = _read_state_source(consumer, name, legacy_rels)
        if loaded is None:
            continue
        _src_path, raw = loaded
        converted = upgrader(raw)
        if converted != raw:
            updates.append(StateUpdate(name=name, legacy_rels=legacy_rels, new_content=converted))
    return updates


def build_migration_plan(
    sync: ctx.SyncContext, *, workflow_writes: dict[Path, str] | None = None
) -> MigrationPlan:
    consumer = sync.consumer
    workflow_writes = workflow_writes or {}

    for issue in check_other_branch_duplicates(consumer):
        raise MigrationError(issue)

    try:
        current_schema(consumer)
    except TaskDataError as error:
        raise MigrationError(str(error)) from error

    for rel in LEGACY_ENTITY_DIRS:
        if (consumer / rel).is_symlink():
            raise MigrationError(f"{rel} 是软链目录；请替换为真实目录后再迁移")

    _check_worktrees_clean(consumer)
    _check_unmerged_task_branches(consumer)
    _reject_symlink_entities(consumer, sync)

    task_records, task_dirs = _task_sources(sync, workflow_writes)
    candidates, source_data, source_dirs, legacy_ledgers, ledger_nums, clean_files = _collect_sources(sync)
    dirs_to_clean = task_dirs + source_dirs

    occupied = occupied_max_ids(consumer, ledger_nums)
    decisions = assign_final_ids(consumer, candidates, occupied)

    all_finding_nums = {c.orig_num for c in candidates["d"]}
    for key, data in source_data.items():
        if data["kind"] == "spike_dir":
            if data["from_archive"] and data["fm"].get("status") == "completed":
                _validate_spike_closed_evidence(data["report_text"], key[1], consumer, all_finding_nums)
            else:
                _validate_spike_findings_references(data["report_text"], key[1], consumer, all_finding_nums)

    # 判定每个 prefix 中存在重复原编号的 id（用于模糊引用告警）
    orig_counts: dict[tuple[str, int], int] = {}
    for prefix in ("d", "p", "s"):
        for c in candidates[prefix]:
            orig_counts[(prefix, c.orig_num)] = orig_counts.get((prefix, c.orig_num), 0) + 1

    d_id_map: dict[str, str] = {}
    s_id_map: dict[str, str] = {}
    findings_plan: list[FindingItem] = []
    spikes_plan: list[SpikeItem] = []
    renumber_reports: list[str] = []
    renumbered_decisions = []
    all_entity_texts: dict[str, tuple[str, str]] = {}

    for cand in candidates["d"]:
        dec = decisions[("d", cand.identity_key, cand.ordinal)]
        data = source_data[("d", cand.identity_key, cand.ordinal)]
        target_path = consumer / dec.target_rel
        if dec.renumbered:
            renumber_reports.append(
                f"{dec.orig_id}: {dec.source_rel} -> {dec.target_rel}（保留 {dec.kept_source_rel}）"
            )
            renumbered_decisions.append(dec)
        if orig_counts[("d", cand.orig_num)] == 1:
            d_id_map[cand.orig_id] = dec.final_id
            d_id_map[f"d{cand.orig_num:04d}"] = dec.final_id

        if data["kind"] == "finding_ledger":
            text = f"# {dec.final_id} {data['title']}\n\n{data['body'].strip()}\n"
        else:
            text = validate_and_rewrite_h1(
                data["text"], "d", dec.orig_id, dec.final_id, source_label=cand.identity_key
            )
            if dec.final_id != dec.orig_id and text.startswith("---"):
                text = _render_finding_identity(
                    text, dec.final_id, cand.slug, source_label=cand.identity_key
                )
        findings_plan.append(FindingItem(
            dec.orig_id, dec.final_id, cand.slug,
            consumer / "docs/findings.md" if cand.ledger else data["path"],
            target_path, text, cand.identity_key, cand.ledger, cand.doc_base,
        ))
        all_entity_texts[dec.target_rel] = (dec.final_id, text)

    for cand in candidates["s"]:
        dec = decisions[("s", cand.identity_key, cand.ordinal)]
        if orig_counts[("s", cand.orig_num)] == 1:
            s_id_map[cand.orig_id] = dec.final_id
            s_id_map[f"s{cand.orig_num:04d}"] = dec.final_id

    for cand in candidates["s"]:
        dec = decisions[("s", cand.identity_key, cand.ordinal)]
        data = source_data[("s", cand.identity_key, cand.ordinal)]
        target_path = consumer / dec.target_rel
        if dec.renumbered:
            renumber_reports.append(
                f"{dec.orig_id}: {dec.source_rel} -> {dec.target_rel}（保留 {dec.kept_source_rel}）"
            )
            renumbered_decisions.append(dec)
        fm = dict(data["fm"])
        fm["sid"] = dec.final_id
        if isinstance(fm.get("superseded_by"), str) and fm["superseded_by"]:
            succ = fm["superseded_by"]
            fm["superseded_by"] = s_id_map.get(succ, _normalize_3to4("s", succ))
        validate_spike_metadata(fm, expected_sid=dec.final_id, expected_slug=cand.slug)
        new_body = validate_and_rewrite_h1(
            data["body"], "s", dec.orig_id, dec.final_id, source_label=cand.identity_key
        )
        report_content = _render_front_matter(fm, new_body)
        spikes_plan.append(SpikeItem(
            dec.orig_id, dec.final_id, cand.slug, data["path"], target_path,
            fm["status"], report_content, cand.identity_key,
        ))
        all_entity_texts[dec.target_rel + "/report.md"] = (dec.final_id, report_content)

    # ---- Strategy 1: pending -> task（按原编号序紧随全局最大 tid 顺序分配四位 tNNNN） ----
    max_tid = max([occupied.get("t", 0), *(rec["num"] for rec in task_records)])
    sorted_p = sorted(
        candidates["p"],
        key=lambda c: (
            c.orig_num,
            0 if not decisions[("p", c.identity_key, c.ordinal)].renumbered else 1,
            decisions[("p", c.identity_key, c.ordinal)].final_num,
            c.doc_base,
            c.ordinal,
        ),
    )
    p_allocations: list[tuple[CandidateIdentity, Any, str]] = []
    p_to_t: dict[str, str] = {}
    for cand in sorted_p:
        dec = decisions[("p", cand.identity_key, cand.ordinal)]
        max_tid += 1
        if max_tid > 9999:
            raise MigrationError("Strategy 1 分配 tNNNN 超出四位上限 t9999，拒绝迁移")
        final_tid = canonical_entry_id("t", max_tid)
        p_allocations.append((cand, dec, final_tid))
        if dec.renumbered:
            renumbered_decisions.append(dec)
            renumber_reports.append(
                f"{dec.orig_id}: {dec.source_rel} -> docs/tasks/{final_tid}_{cand.slug}/（保留 {dec.kept_source_rel}）"
            )
        if orig_counts[("p", cand.orig_num)] == 1:
            p_to_t[cand.orig_id] = final_tid
            p_to_t[f"p{cand.orig_num:04d}"] = final_tid

    # 精确路径映射：d / s / 存量 task / migrated pending -> target task.md
    path_mappings: list[tuple[str, str, bool]] = []
    for prefix in ("d", "s"):
        for cand in candidates[prefix]:
            if cand.ledger:
                continue
            dec = decisions[(prefix, cand.identity_key, cand.ordinal)]
            if cand.doc_base != dec.target_rel:
                path_mappings.append((cand.doc_base, dec.target_rel, cand.is_dir))
    for rec in task_records:
        src_rel = rec["source_dir"].relative_to(consumer).as_posix()
        dst_rel = rec["target_dir"].relative_to(consumer).as_posix()
        if src_rel != dst_rel:
            path_mappings.append((src_rel, dst_rel, True))
    for cand, _dec, final_tid in p_allocations:
        if not cand.ledger:
            path_mappings.append((cand.doc_base, f"docs/tasks/{final_tid}_{cand.slug}/task.md", False))

    pre_sync_head = _git_head_sha(consumer)
    pendings_plan: list[PendingItem] = []
    for cand, _dec, final_tid in p_allocations:
        data = source_data[("p", cand.identity_key, cand.ordinal)]
        item = _build_converted_pending_item(
            cand=cand,
            data=data,
            final_tid=final_tid,
            target_dir=consumer / "docs/tasks" / f"{final_tid}_{cand.slug}",
            p_to_t=p_to_t,
            pre_sync_head=pre_sync_head,
            path_mappings=path_mappings,
            consumer=consumer,
        )
        pendings_plan.append(item)
        all_entity_texts[f"docs/tasks/{final_tid}_{cand.slug}/task.md"] = (final_tid, item.task_md_content)
        all_entity_texts[f"docs/tasks/{final_tid}_{cand.slug}/{PROGRESS_FILE}"] = (final_tid, item.progress_md_content)

    tasks_plan: list[TaskUpgrade] = [
        _upgrade_existing_task(
            rec,
            consumer=consumer,
            workflow_writes=workflow_writes,
            p_to_t=p_to_t,
            d_id_map=d_id_map,
            path_mappings=path_mappings,
            pre_sync_head=pre_sync_head,
        )
        for rec in task_records
    ]
    rec_by_target = {rec["target_dir"].as_posix(): rec for rec in task_records}
    for t in tasks_plan:
        target_rel = t.target_dir.relative_to(consumer).as_posix()
        rec = rec_by_target[t.target_dir.as_posix()]
        prog_content = t.files_to_write.get(t.target_dir / PROGRESS_FILE, rec["prog_text"])
        all_entity_texts[f"{target_rel}/{PROGRESS_FILE}"] = (t.final_tid, prog_content)
        spec_target = t.target_dir / "task.md"
        if spec_target in t.files_to_write:
            spec_content = t.files_to_write[spec_target]
        elif (t.source_dir / "task.md").is_file():
            spec_content = (t.source_dir / "task.md").read_text(encoding="utf-8")
        elif (t.source_dir / "task.md") in workflow_writes:
            spec_content = workflow_writes[t.source_dir / "task.md"]
        else:
            spec_content = ""
        if spec_content:
            all_entity_texts[f"{target_rel}/task.md"] = (t.final_tid, spec_content)

    # 校验目标唯一性与占位保护
    all_target_files = [f.target_path for f in findings_plan]
    all_target_dirs = (
        [s.target_dir for s in spikes_plan]
        + [t.target_dir for t in tasks_plan]
        + [p.target_dir for p in pendings_plan]
    )
    if len({p.as_posix() for p in all_target_files}) != len(all_target_files):
        raise MigrationError("最终目标文件冲突：存在两个来源指向同一路径")
    if len({p.as_posix() for p in all_target_dirs}) != len(all_target_dirs):
        raise MigrationError("最终目标目录冲突：存在两个来源指向同一路径")
    source_paths = (
        {f.source_path.as_posix() for f in findings_plan if not f.from_ledger}
        | {s.source_dir.as_posix() for s in spikes_plan}
        | {t.source_dir.as_posix() for t in tasks_plan}
    )
    for p in all_target_files + all_target_dirs:
        if (p.exists() or p.is_symlink()) and p.as_posix() not in source_paths:
            raise MigrationError(f"最终目标占用：{sync.rel(p)} 已存在且不属于本轮迁移来源")

    for finding in findings_plan:
        new_text = update_exact_path_references(
            finding.content,
            doc_rel=finding.doc_base_rel,
            final_doc_rel=finding.target_path.relative_to(consumer).as_posix(),
            path_mappings=path_mappings,
            consumer=consumer,
        )
        finding.content = new_text
        all_entity_texts[finding.target_path.relative_to(consumer).as_posix()] = (finding.final_id, new_text)

    def _upgrade_did_in_spike(m: re.Match[str]) -> str:
        digits = m.group(1)
        raw = f"d{digits}"
        if raw in d_id_map:
            return d_id_map[raw]
        num = int(digits)
        if orig_counts.get(("d", num), 0) > 1:
            return raw
        return f"d{num:04d}"

    for spike in spikes_plan:
        relocated = update_exact_path_references(
            spike.report_content,
            doc_rel=spike.source_rel + "/report.md",
            final_doc_rel=spike.target_dir.relative_to(consumer).as_posix() + "/report.md",
            path_mappings=path_mappings,
            consumer=consumer,
        )
        fm_prefix, body_text = _split_front_matter_prefix(relocated)
        upgraded_body = _rewrite_outside_fences(
            body_text,
            lambda ln: _rewrite_prose_segments(
                ln,
                lambda seg: _TID_3DIGIT_RE.sub(
                    lambda m: f"t{int(m.group(1)):04d}",
                    _DID_3DIGIT_RE.sub(_upgrade_did_in_spike, seg),
                ),
            ),
        )
        spike.report_content = fm_prefix + upgraded_body
        all_entity_texts[spike.target_dir.relative_to(consumer).as_posix() + "/report.md"] = (
            spike.final_id, spike.report_content
        )

    # docs/specs/*.md 与 docs/archive/specs/*.md 升级（后者经 specs-layout 迁入 docs/specs/）
    specs_updates: list[tuple[Path, str, str]] = []
    spec_targets: list[tuple[Path, str]] = []
    for spec_dir_rel in ("docs/specs", "docs/archive/specs"):
        s_dir = consumer / spec_dir_rel
        if not s_dir.is_dir():
            continue
        for spec_path in sorted(s_dir.glob("*.md")):
            orig_rel = spec_path.relative_to(consumer).as_posix()
            final_spec = consumer / "docs/specs" / spec_path.name
            upd = _upgrade_spec_file(
                spec_path,
                consumer=consumer,
                path_mappings=path_mappings,
                final_path=final_spec,
                orig_rel=orig_rel,
            )
            if upd is not None:
                specs_updates.append(upd)
                spec_targets.append((final_spec, orig_rel))

    # 外部文档精确路径引用更新
    reference_updates: list[tuple[Path, str, str]] = []
    transaction_extra_rels: list[str] = []
    outside_doc_texts: dict[str, str] = {}
    protected_asset_texts: dict[str, str] = {}
    handled_rels = (
        {f.target_path.relative_to(consumer).as_posix() for f in findings_plan}
        | {cand.doc_base for prefix in candidates for cand in candidates[prefix] if not cand.ledger}
        | {p.relative_to(consumer).as_posix() for p in legacy_ledgers}
        | {f"docs/specs/{p.name}" for p in ([u[0] for u in specs_updates])}
    )
    for t in tasks_plan:
        for base_dir in (t.source_dir, t.target_dir):
            base_rel = base_dir.relative_to(consumer).as_posix()
            handled_rels.add(f"{base_rel}/task.md")
            handled_rels.add(f"{base_rel}/{PROGRESS_FILE}")
    en_bloc_moves: list[tuple[str, str]] = []
    for s in spikes_plan:
        src_pref = s.source_rel + "/"
        dst_pref = s.target_dir.relative_to(consumer).as_posix() + "/"
        handled_rels.add(src_pref + "report.md")
        handled_rels.add(dst_pref + "report.md")
        en_bloc_moves.append((src_pref, dst_pref))
    for t in tasks_plan:
        src_pref = t.source_dir.relative_to(consumer).as_posix() + "/"
        dst_pref = t.target_dir.relative_to(consumer).as_posix() + "/"
        if src_pref != dst_pref:
            en_bloc_moves.append((src_pref, dst_pref))

    for rel in collect_tracked_project_files(consumer):
        if rel in handled_rels:
            continue
        move = next((m for m in en_bloc_moves if rel.startswith(m[0])), None)
        final_rel = (move[1] + rel[len(move[0]):]) if move else rel
        path = consumer / rel
        if path.is_symlink() or not path.is_file():
            continue
        if rel.startswith(("docs/specs/", "docs/archive/specs/")) and rel.endswith(".md"):
            continue
        if rel.startswith(("docs/tasks/", "docs/archive/tasks/")) and rel.rsplit("/", 1)[-1] in ("spec.md", "note.md"):
            continue
        protected = is_protected_task_asset(rel)
        if not protected and not (rel.endswith(".md") or rel == "README.md"):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if protected:
            protected_asset_texts[final_rel] = text
            continue
        new_text = update_exact_path_references(
            text, doc_rel=rel, final_doc_rel=final_rel,
            path_mappings=path_mappings, consumer=consumer,
        )
        outside_doc_texts[final_rel] = new_text
        if new_text != text:
            reference_updates.append((consumer / final_rel, text, new_text))
            transaction_extra_rels.append(final_rel)

    deterministic_mappings: dict[str, tuple[str, str]] = {}
    deterministic_old_rels: dict[str, str] = {}
    for t in tasks_plan:
        if t.orig_tid != t.final_tid:
            deterministic_mappings[t.orig_tid] = (t.final_tid, f"docs/tasks/{t.final_tid}_{t.slug}")
            src_t_rel = t.source_dir.relative_to(consumer).as_posix()
            dst_t_rel = t.target_dir.relative_to(consumer).as_posix()
            if src_t_rel != dst_t_rel:
                deterministic_old_rels[src_t_rel] = t.orig_tid
    for f in findings_plan:
        f_num = int(f.orig_id[1:])
        if f.orig_id != f.final_id and orig_counts.get(("d", f_num), 0) == 1:
            target_f_rel = f.target_path.relative_to(consumer).as_posix()
            deterministic_mappings[f.orig_id] = (f.final_id, target_f_rel)
            if not f.from_ledger and f.doc_base_rel != target_f_rel:
                deterministic_old_rels[f.doc_base_rel] = f.orig_id
    for s in spikes_plan:
        s_num = int(s.orig_id[1:])
        if s.orig_id != s.final_id and orig_counts.get(("s", s_num), 0) == 1:
            target_s_rel = s.target_dir.relative_to(consumer).as_posix()
            deterministic_mappings[s.orig_id] = (s.final_id, target_s_rel)
            if s.source_rel != target_s_rel:
                deterministic_old_rels[s.source_rel] = s.orig_id
    for p in pendings_plan:
        p_num = int(p.orig_pid[1:])
        if orig_counts.get(("p", p_num), 0) == 1:
            target_p_rel = f"docs/tasks/{p.final_tid}_{p.slug}"
            deterministic_mappings[p.orig_pid] = (p.final_tid, target_p_rel)
            if p.orig_pid_4d != p.orig_pid:
                deterministic_mappings[p.orig_pid_4d] = (p.final_tid, target_p_rel)
            if not p.from_ledger:
                deterministic_old_rels[p.doc_base_rel] = p.orig_pid

    bare_reports, protected_reports = build_reference_reports(
        renumbered=renumbered_decisions,
        entity_final_texts=all_entity_texts,
        outside_doc_texts=outside_doc_texts,
        protected_asset_texts=protected_asset_texts,
        deterministic_mappings=deterministic_mappings,
        deterministic_old_rels=deterministic_old_rels,
    )
    reference_reports = bare_reports + protected_reports

    # 审计日志 / handoff 归档 / 陈旧派生索引 / 状态文件升级
    old_audit = consumer / "docs/archive/tasks_audit.log"
    common_dir = common_state_dir(consumer)
    common_audit = common_dir / "tasks_audit.log"
    runtime_audit = consumer / "docs/runtime/tasks_audit.log"
    audit_move = None
    if old_audit.is_file():
        if common_audit.exists() or runtime_audit.is_file():
            raise MigrationError(
                f"目标占用：{sync.rel(common_audit)} 或 docs/runtime/tasks_audit.log 已存在，禁止擅自覆盖或删除旧归档日志，请人工介入处理"
            )
        audit_move = (old_audit, common_audit)

    old_handoff = consumer / "docs/archive/handoff.md"
    handoff_remove = None
    if old_handoff.is_file():
        diff_res = _git(consumer, "diff", "--quiet", "--", "docs/archive/handoff.md")
        cached_diff = _git(consumer, "diff", "--cached", "--quiet", "--", "docs/archive/handoff.md")
        ls_res = _git(consumer, "ls-files", "--error-unmatch", "docs/archive/handoff.md")
        if diff_res.returncode != 0 or cached_diff.returncode != 0 or ls_res.returncode != 0:
            raise MigrationError(
                "docs/archive/handoff.md 含有未提交修改或未入库内容，请先提交或备份到 Git 历史"
            )
        handoff_remove = old_handoff

    stale_index_paths = [consumer / rel for rel in _STALE_INDEX_RELS if (consumer / rel).is_file()]
    state_updates = _collect_state_updates(consumer)

    return MigrationPlan(
        tasks=tasks_plan,
        pendings=pendings_plan,
        spikes=spikes_plan,
        findings=findings_plan,
        legacy_ledgers=legacy_ledgers,
        audit_log_move=audit_move,
        handoff_archive_remove=handoff_remove,
        specs_updates=specs_updates,
        spec_targets=spec_targets,
        path_mappings=path_mappings,
        state_updates=state_updates,
        reference_updates=reference_updates,
        dirs_to_clean=dirs_to_clean,
        clean_files=clean_files,
        stale_index_paths=stale_index_paths,
        non_entities=_non_entities(sync),
        renumber_reports=renumber_reports,
        reference_reports=reference_reports,
        transaction_extra_rels=sorted(set(transaction_extra_rels)),
    )


def entity_storage_migration_status(
    sync: ctx.SyncContext,
    *,
    plan: MigrationPlan | None = None,
    workflow_writes: dict[Path, str] | None = None,
) -> list[str]:
    consumer = sync.consumer
    problems: list[str] = []
    try:
        if not current_schema(consumer):
            problems.append(f"{SCHEMA_PATH} 需升级或建立 v3 schema 边界")
    except TaskDataError as error:
        problems.append(f"BLOCKED: {error}")

    try:
        validate_current_entities(sync, workflow_writes=workflow_writes)
    except MigrationError as error:
        problems.append(str(error))

    for ledger in LEDGER_RELS:
        if (consumer / ledger).exists() or (consumer / ledger).is_symlink():
            problems.append(f"{ledger} 待拆分并纳入统一四位编号")

    pending_dir = consumer / "docs/pending"
    if pending_dir.is_symlink():
        problems.append("BLOCKED: docs/pending 是软链目录，拒绝迁移；请替换为真实目录")
    elif pending_dir.is_dir():
        problems.append("docs/pending 待并入 docs/tasks/ 并清理")

    for rel in LEGACY_ENTITY_DIRS:
        directory = consumer / rel
        if directory.is_symlink():
            problems.append(f"BLOCKED: {rel} 是软链目录，拒绝迁移；请替换为真实目录")
        elif directory.is_dir():
            problems.append(f"{rel} 待收敛并清理")

    problems.extend(_non_entity_reports(sync))

    old_audit = consumer / "docs/archive/tasks_audit.log"
    common_audit = common_state_dir(consumer) / "tasks_audit.log"
    runtime_audit = consumer / "docs/runtime/tasks_audit.log"
    if old_audit.is_file():
        if common_audit.exists() or runtime_audit.is_file():
            problems.append(
                "目标占用：tasks_audit.log 已存在，禁止擅自覆盖或删除旧归档日志，请人工介入处理"
            )
        else:
            problems.append("docs/archive/tasks_audit.log 需迁至 @state/tasks_audit.log")
    if (consumer / "docs/archive/handoff.md").is_file():
        problems.append("docs/archive/handoff.md 待退役移除")
    for rel in _STALE_INDEX_RELS:
        if (consumer / rel).is_file():
            problems.append(f"{rel} 为已废弃派生索引，迁移将删除")

    try:
        _reject_symlink_entities(consumer, sync)
    except MigrationError as error:
        problems.append(f"BLOCKED: {error}")

    resolved = plan if plan is not None else getattr(sync, "entity_plan", None)
    try:
        resolved = resolved if resolved is not None else build_migration_plan(sync=sync)
    except (MigrationError, ctx.SyncError, TaskDataError, IdScanError, OSError, ValueError) as error:
        marker = f"BLOCKED: {error}"
        if marker not in problems:
            problems.append(marker)
    else:
        for t in resolved.tasks:
            if t.needs_write:
                problems.append(f"Task {t.orig_tid} -> {t.final_tid} 待升级四位与 v3 结构")
        for p in resolved.pendings:
            problems.append(f"Pending {p.orig_pid} -> Task {p.final_tid} 待并入 docs/tasks/")
        for spec_path, _, _ in resolved.specs_updates:
            problems.append(f"Spec {sync.rel(spec_path)} 待升级四位 tid / 路径引用")
        for st in resolved.state_updates:
            problems.append(f"@state/{st.name} 待升级四位 tid")
        problems.extend(resolved.renumber_reports)
        for path, _, _ in resolved.reference_updates:
            problems.append(f"更新普通文档精确路径引用：{sync.rel(path)}")
        problems.extend(resolved.reference_reports)

    return sorted(set(problems))


def _plan_has_work(plan: MigrationPlan) -> bool:
    if any(t.needs_write or t.source_dir != t.target_dir for t in plan.tasks):
        return True
    if plan.pendings:
        return True
    if any(f.source_path != f.target_path or f.from_ledger or f.final_id != f.orig_id for f in plan.findings):
        return True
    if any(s.source_dir != s.target_dir or s.final_id != s.orig_id for s in plan.spikes):
        return True
    if plan.legacy_ledgers or plan.audit_log_move or plan.handoff_archive_remove:
        return True
    if plan.specs_updates or plan.state_updates or plan.reference_updates:
        return True
    if plan.dirs_to_clean or plan.clean_files or plan.stale_index_paths or plan.non_entities:
        return True
    if plan.renumber_reports:
        return True
    return False


def _clean_empty_dir_strictly(dir_path: Path, sync: ctx.SyncContext) -> None:
    if not dir_path.exists():
        return
    if not dir_path.is_dir():
        raise MigrationError(f"清理失败：{sync.rel(dir_path)} 不是目录")

    for item in sorted(dir_path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if item.is_file():
            if item.name in _CLEANABLE_NAMES:
                item.unlink()
            else:
                raise MigrationError(
                    f"清理旧目录失败：{sync.rel(dir_path)} 仍包含非空残留文件 {sync.rel(item)}"
                )
        elif item.is_dir():
            try:
                item.rmdir()
            except OSError as err:
                raise MigrationError(
                    f"清理旧子目录失败（非空）：{sync.rel(item)} - {err}"
                ) from err

    try:
        dir_path.rmdir()
    except OSError as err:
        raise MigrationError(
            f"清理旧目录失败（非空）：{sync.rel(dir_path)} - {err}"
        ) from err


def migrate_entity_storage(sync: ctx.SyncContext, *, write: bool = False) -> list[str]:
    consumer = sync.consumer
    if not entity_storage_migration_status(sync):
        return []
    plan = (
        sync.entity_plan
        if getattr(sync, "entity_plan", None) is not None
        else build_migration_plan(sync=sync)
    )
    if not _plan_has_work(plan) and current_schema(consumer):
        return []
    reports: list[str] = [f"目标 v3 实体 schema 验收并写入 {SCHEMA_PATH}"]

    for t in plan.tasks:
        if t.source_dir != t.target_dir:
            reports.append(f"Task {t.final_tid}: {sync.rel(t.source_dir)} -> {sync.rel(t.target_dir)} (status: {t.status})")
        elif t.needs_write:
            reports.append(f"Task {t.final_tid}: 原位升级 v3 ({sync.rel(t.source_dir)}, status: {t.status})")
        else:
            reports.append(f"Task {t.final_tid}: 原位保留 {sync.rel(t.source_dir)} (status: {t.status})")
    for p in plan.pendings:
        reports.append(
            f"Pending -> Task {p.final_tid} ({p.kind}): {p.source_rel} -> {sync.rel(p.target_dir)} (status: {p.status})"
        )
    for f in plan.findings:
        reports.append(f"Finding {f.final_id}: {f.source_rel} -> {sync.rel(f.target_path)}")
    for s in plan.spikes:
        reports.append(f"Spike {s.final_id}: {s.source_rel} -> {sync.rel(s.target_dir)} (status: {s.status})")
    for ledger in plan.legacy_ledgers:
        reports.append(f"旧总账拆分并移除：{sync.rel(ledger)}")
    if plan.audit_log_move:
        reports.append(f"Audit log: {sync.rel(plan.audit_log_move[0])} -> @state/tasks_audit.log")
    if plan.handoff_archive_remove:
        reports.append(f"Handoff archive: 移除 {sync.rel(plan.handoff_archive_remove)}")
    for sp, _, _ in plan.specs_updates:
        reports.append(f"Spec: 升级四位 tid {sync.rel(sp)}")
    for st in plan.state_updates:
        reports.append(f"State: 升级四位 tid @state/{st.name}")
    for doc_path, _, _ in plan.reference_updates:
        reports.append(f"Reference update: 更新 {sync.rel(doc_path)} 中精确路径引用")
    for index_path in plan.stale_index_paths:
        reports.append(f"Stale index: 删除 {sync.rel(index_path)}（已废弃派生索引）")
    reports.extend(plan.renumber_reports)
    reports.extend(plan.reference_reports)
    reports.extend(_non_entity_reports(sync))

    if not write:
        return reports

    # 1. 删除旧归档目录中的非实体项
    for item in plan.non_entities:
        if item.is_symlink() or not item.is_dir():
            item.unlink()
        else:
            shutil.rmtree(item)

    # 2. 写全部 findings（内容与路径已确定）
    all_target_paths: set[str] = set()
    for f in plan.findings:
        _assert_within_consumer(f.target_path, sync)
        f.target_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(f.target_path, f.content)
        all_target_paths.add(f.target_path.as_posix())

    # 3. 搬移与改写 spikes（先 staging 再落最终目标，防改号链碰撞）
    staged_spikes: list[tuple[Path, SpikeItem]] = []
    for index, s in enumerate(plan.spikes):
        _assert_within_consumer(s.source_dir, sync)
        stage = s.source_dir.parent / f".tmp_mig_{index}_{s.source_dir.name}"
        os.replace(s.source_dir, stage)
        staged_spikes.append((stage, s))
    for stage, s in staged_spikes:
        _assert_within_consumer(s.target_dir, sync)
        s.target_dir.parent.mkdir(parents=True, exist_ok=True)
        os.replace(stage, s.target_dir)
        atomic_write_text(s.target_dir / "report.md", s.report_content)
        all_target_paths.add((s.target_dir / "report.md").as_posix())

    # 4. 搬移与升级存量 tasks（先 staging 搬移目录再写盘，避免归档/改名碰撞）
    staged_tasks: list[tuple[Path, TaskUpgrade]] = []
    for index, t in enumerate(plan.tasks):
        if t.source_dir != t.target_dir:
            _assert_within_consumer(t.source_dir, sync)
            stage = t.source_dir.parent / f".tmp_mig_{index}_{t.source_dir.name}"
            os.replace(t.source_dir, stage)
            staged_tasks.append((stage, t))
    for stage, t in staged_tasks:
        _assert_within_consumer(t.target_dir, sync)
        t.target_dir.parent.mkdir(parents=True, exist_ok=True)
        os.replace(stage, t.target_dir)
    for t in plan.tasks:
        for file_path, content in t.files_to_write.items():
            _assert_within_consumer(file_path, sync)
            atomic_write_text(file_path, content)

    # 5. 写入由 pending 转换而来的统一双文件 task
    for p in plan.pendings:
        _assert_within_consumer(p.target_dir, sync)
        p.target_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(p.target_dir / "task.md", p.task_md_content)
        atomic_write_text(p.target_dir / PROGRESS_FILE, p.progress_md_content)
        if p.handoff_json_content is not None:
            atomic_write_text(p.target_dir / "handoff.json", p.handoff_json_content)

    # 6. 删除不再作为目标的旧 findings 与全部已并入 task 的旧 pending 源
    for f in plan.findings:
        if f.from_ledger:
            continue
        sp = f.source_path
        if sp.as_posix() not in all_target_paths and sp != f.target_path and (sp.exists() or sp.is_symlink()):
            _assert_within_consumer(sp, sync)
            sp.unlink()
    for p in plan.pendings:
        if p.from_ledger:
            continue
        sp = p.source_path
        if sp.exists() or sp.is_symlink():
            _assert_within_consumer(sp, sync)
            sp.unlink()
    for cf in plan.clean_files:
        if cf.exists() and not cf.is_symlink():
            _assert_within_consumer(cf, sync)
            cf.unlink()

    # 7. 删除旧总账
    for ledger in plan.legacy_ledgers:
        if ledger.exists() or ledger.is_symlink():
            _assert_within_consumer(ledger, sync)
            ledger.unlink()

    # 8. 审计日志 / handoff 归档 / 陈旧索引
    if plan.audit_log_move:
        src_log, dst_log = plan.audit_log_move
        _assert_within_consumer(src_log, sync)
        dst_log.parent.mkdir(parents=True, exist_ok=True)
        converted_audit = _upgrade_audit_text(src_log.read_text(encoding="utf-8"))
        atomic_write_text(dst_log, converted_audit)
        src_log.unlink()
    if plan.handoff_archive_remove and plan.handoff_archive_remove.exists():
        _assert_within_consumer(plan.handoff_archive_remove, sync)
        plan.handoff_archive_remove.unlink()
    for index_path in plan.stale_index_paths:
        if index_path.is_file():
            _assert_within_consumer(index_path, sync)
            index_path.unlink()

    # 9. docs/specs/*.md（在 specs-layout 之后现读现改，保留新生成的 front matter）、外部引用与状态文件升级
    for target_spec_path, orig_rel in plan.spec_targets:
        _assert_within_consumer(target_spec_path, sync)
        if target_spec_path.is_file():
            upd = _upgrade_spec_file(
                target_spec_path,
                consumer=consumer,
                path_mappings=plan.path_mappings,
                final_path=target_spec_path,
                orig_rel=orig_rel,
            )
            if upd is not None:
                atomic_write_text(upd[0], upd[2])
    for doc_path, _, new_content in plan.reference_updates:
        _assert_within_consumer(doc_path, sync)
        atomic_write_text(doc_path, new_content)
    common_dir = common_state_dir(consumer)
    for st in plan.state_updates:
        target = common_dir / st.name
        if not target.exists():
            legacy = next((consumer / r for r in st.legacy_rels if (consumer / r).is_file()), None)
            if legacy is not None:
                target = legacy
        atomic_write_text(target, st.new_content)

    # 10. 清理空旧目录（严格逐级 rmdir；todo/parked 排在 docs/pending 之前）
    seen_dirs: set[str] = set()
    ordered_dirs = []
    for d in plan.dirs_to_clean:
        key = d.as_posix()
        if key not in seen_dirs:
            seen_dirs.add(key)
            ordered_dirs.append(d)
    ordered_dirs.sort(key=lambda p: len(p.parts), reverse=True)
    for d in ordered_dirs:
        if d.exists() and d.is_dir():
            _clean_empty_dir_strictly(d, sync)

    # 11. 严格 v3 验收与 schema 落盘
    _assert_converged(consumer, sync)
    atomic_write_text(
        consumer / SCHEMA_PATH,
        json.dumps(schema_document(), ensure_ascii=False, indent=2) + "\n",
    )
    return reports


def _assert_converged(consumer: Path, sync: ctx.SyncContext) -> None:
    validate_current_entities(sync)
    for ledger in LEDGER_RELS:
        if (consumer / ledger).exists() or (consumer / ledger).is_symlink():
            raise MigrationError(f"迁移后仍残留旧总账：{ledger}")
    if (consumer / "docs/pending").exists() or (consumer / "docs/pending").is_symlink():
        raise MigrationError("迁移后仍残留 docs/pending/")
    for rel in LEGACY_ENTITY_DIRS:
        if (consumer / rel).is_dir():
            raise MigrationError(f"迁移后仍残留旧布局目录：{rel}")
