#!/usr/bin/env python3
"""render_review_prompts.py - 从 task 的权威 worktree 渲染 full/single reviewer prompt。

提示词模板从 task 锁定的 spec_source_sha（Git commit）读取，规则与 spec 基线同源；
与 cwd、入口脚本位置、主仓当前模板内容无关。

review_level=full 使用 code + test；review_level=single 使用 general。

reviewer 不再自行去读 task：契约区与上下文区正文直接注入 prompt，消除信息不对称。
契约区自 spec 锁定来源后有变更时，prompt 末尾附「契约区 drift 警告」与 diff 供 reviewer 核对。

用法（唯一入口以 --tid 定位）：
  python3 .repo_template/scripts/render_review_prompts.py --tid t0001
  python3 .repo_template/scripts/render_review_prompts.py --tid t0001 --out-dir .scratch/review_prompts
  python3 .repo_template/scripts/render_review_prompts.py --tid t0001 --root /path/to/repo

准入：active（执行期）或 done（review_repair 补审）且存在登记 worktree。
todo 主仓副本是滞后快照，明确拒绝。
每次渲染都会同步任务 worktree 内唯一权威目录 `.scratch/review_prompts`，并把同一份内容输出到 stdout。
`--out-dir` 只接受该固定目录；prompt 内含 task_dir/repo_root 绝对路径，禁止写入其他位置。
"""

from _runtime import require_python, run

require_python()

import argparse
import difflib
import re
import subprocess
import sys
from pathlib import Path

from repo_persistence import context as ctx
from repo_persistence.context import PROGRESS_FILE, RepoContext, TaskDataError
from repo_persistence.markdown import (
    atomic_write_text,
    extract_ac_statuses,
    extract_h2_section_lines,
    parse_front_matter as _parse_front_matter,
    validate_draft_task_documents,
)
from repo_persistence.git_runner import run_git
from repo_services.monitoring.artifact_checks import REVIEW_PROCESS_FILES, REVIEW_PROMPT_OUTPUT_FILES
from repo_services.monitoring.review_scope import review_scope_fingerprint as monitoring_scope_fingerprint
from repo_persistence.task_location import load_review_templates, resolve_baseline_spec_text, resolve_task_location
from repo_persistence.task_store import task_record
from repo_services.specs import load_spec, parse_spec_slug_list

PLACEHOLDER_RE = re.compile(
    r"\{(tid|slug|spec_path|task_dir_rel|task_dir|repo_root|diff_anchor|review_level|contract_section|context_section|review_scope_fingerprint)\}"
)
CONTRACT_HEADING = "## 契约区"
CONTEXT_HEADING = "## 上下文区"
VALID_REVIEW_LEVELS = {"full", "single"}
PROMPT_OUT_DIR = ".scratch/review_prompts"


def parse_front_matter(task_path: Path) -> dict:
    """front matter 解析统一委托 repo_persistence.markdown；格式非法以 sys.exit 终止。"""
    try:
        fm, _ = _parse_front_matter(task_path)
    except TaskDataError as error:
        sys.exit(f"{task_path}: {error}")
    return fm


def extract_section(spec_text: str, heading: str) -> str:
    """抽取精确二级小节正文，忽略 fenced code 内的伪标题（委托 documents.extract_h2_section_lines）。"""
    return "\n".join(
        extract_h2_section_lines(spec_text, heading, keep_code_and_quotes=True)
    ).strip()


def resolve_repo_path(path: Path, *, repo: RepoContext, label: str, require_file: bool = False) -> tuple[Path, str]:
    """解析仓库内路径，返回绝对路径与 POSIX 仓库相对路径；根由注入的 repo 决定。"""
    root = repo.root.resolve()
    candidate = path if path.is_absolute() else root / path
    candidate = candidate.resolve()
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        sys.exit(f"{label} must stay inside repository: {path}")
    if require_file and not candidate.is_file():
        sys.exit(f"missing {label}: {relative.as_posix()}")
    return candidate, relative.as_posix()


def resolve_out_dir(raw: str, *, repo: RepoContext) -> Path:
    """解析 --out-dir 并统一校验唯一权威输出落点，返回绝对路径。

    prompt 内含 task_dir/repo_root 本机绝对路径，固定落在 task worktree 的
    `.scratch/review_prompts`，避免同一 task 产生多个互不一致的 prompt 副本。
    """
    out_dir = Path(raw)
    if not out_dir.is_absolute():
        out_dir = repo.root / out_dir
    root = repo.root.resolve()
    resolved = out_dir.resolve()
    try:
        rel = resolved.relative_to(root)
    except ValueError:
        sys.exit(
            f"--out-dir 必须在仓库内（收到 {raw!r}）；拒绝越界写入"
        )
    if rel.parts[:2] == ("docs", "tasks"):
        sys.exit(
            "--out-dir 不得落在 docs/tasks/ 下（prompt 内含 task_dir/repo_root 绝对路径，"
            f"会被一并提交）；请改用 --out-dir {PROMPT_OUT_DIR}"
        )
    if rel.as_posix() != PROMPT_OUT_DIR:
        sys.exit(
            f"--out-dir 只能是 {PROMPT_OUT_DIR}（收到 {raw!r}）；"
            "prompt 文件必须只有一个权威输出目录"
        )
    return resolved


def sync_prompt_outputs(out_dir: Path, prompts: dict[str, str]) -> None:
    """同步唯一权威 prompt 目录，清理另一种 review level 的遗留产物。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    all_names = {
        filename
        for filenames in REVIEW_PROMPT_OUTPUT_FILES.values()
        for filename in filenames
    }
    stale_paths = [out_dir / filename for filename in sorted(all_names - prompts.keys())]
    for path in (*stale_paths, *(out_dir / filename for filename in prompts)):
        if path.is_symlink():
            sys.exit(f"prompt 输出路径不能是软链：{path}")
        if path.exists() and not path.is_file():
            sys.exit(f"prompt 输出路径不是普通文件：{path}")

    for filename, prompt in prompts.items():
        atomic_write_text(out_dir / filename, prompt)
    for path in stale_paths:
        if path.exists():
            path.unlink()


def validate_diff_anchor(diff_anchor: str, *, repo: RepoContext) -> str:
    """校验 revision 并返回完整 commit SHA（git 调用绑定注入的权威 repo）。"""
    try:
        result = run_git(
            ["rev-parse", "--verify", "--end-of-options", f"{diff_anchor}^{{commit}}"],
            repo=repo, timeout=15,
        )
    except TaskDataError as error:
        sys.exit(f"diff_anchor validation failed: {error}")
    if result.returncode != 0:
        detail = result.stderr.strip() or "unknown revision"
        sys.exit(f"invalid diff_anchor {diff_anchor!r}: {detail}")
    return result.stdout.strip()


def review_scope_fingerprint(diff_anchor: str, rel_task_dir: str, *, repo: RepoContext) -> str:
    """被审 diff 指纹：委托 monitoring.review_scope_fingerprint（单一真相源）。

    reviewer 把本值写回报告 `reviewed_scope:`；checker 重算当前指纹比对。
    review 后改动代码/测试/spec 会改变指纹，PASS 随即失效（防「PASS 后继续改」）。
    空指纹（git 失败/anchor 无效）显式失败，绝不注入空的 reviewed_scope。
    """
    fingerprint = monitoring_scope_fingerprint(diff_anchor, rel_task_dir, repo_root=repo.root)
    if not fingerprint:
        sys.exit(
            f"review scope 指纹无法计算（{diff_anchor}:{rel_task_dir}）："
            "拒绝把空 reviewed_scope 注入 prompt"
        )
    return fingerprint


def apply_placeholders(template: str, values: dict) -> str:
    return PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], template)


def validate_output_format_template(template: str, *, source: str | Path) -> None:
    """锁死模板 `## 输出格式` 章节：禁止包含本机绝对路径占位符 `{repo_root}` 或 `{task_dir}`。"""
    section = extract_section(template, "## 输出格式")
    for forbidden in ("{repo_root}", "{task_dir}"):
        if forbidden in section:
            sys.exit(
                f"{source}: `## 输出格式` 不得引用本机绝对路径占位符 {forbidden}；"
                "请改用仓库相对路径（如 `git diff {diff_anchor}`、`{task_dir_rel}`）"
            )


def linked_spec_summary(fm: dict, *, repo: RepoContext) -> str:
    try:
        slugs = parse_spec_slug_list(fm.get("spec", ""), source=f"{fm.get('tid', '?')}.spec")
    except TaskDataError as error:
        sys.exit(f"关联 spec 声明非法：{error}")
    if not slugs:
        return ""
    require_active = fm.get("status") == "active"
    blocks = ["## 关联 spec", ""]
    for slug in slugs:
        rel = f"docs/specs/{slug}.md"
        path, _rel = resolve_repo_path(Path(rel), repo=repo, label="关联 spec", require_file=True)
        try:
            spec = load_spec(path, root=repo.root)
        except TaskDataError as error:
            sys.exit(f"关联 spec 无法读取：{error}")
        if require_active and spec["status"] != "active":
            sys.exit(
                f"关联 spec 状态非法：{rel} 当前为 {spec['status']!r}（active task 仅允许关联 active spec）"
            )
        blocks.append(f"- `{rel}` — {spec['title']}（status={spec['status']}）")
    blocks.append("请核对实现是否破坏上述 spec 描述的既有行为；需要时直接读取路径。")
    return "\n".join(blocks) + "\n"


def validate_review_freeze_gate(
    task_dir: Path, fm: dict, spec_text: str, *, repo: RepoContext,
) -> None:
    """派审前冻结门禁：AC 非空且唯一全勾、Markdown 零漂移、无未分类未跟踪文件、旁支草稿合法。"""
    # 1. AC 勾选完整性（必须至少有 1 条 AC 且无重复 ID）
    from repo_persistence.markdown import _extract_markdown_section, _strip_code_blocks

    ac_statuses = extract_ac_statuses(spec_text)
    if not ac_statuses:
        sys.exit(
            "派审冻结门禁失败：task.md 验收标准未定义任何合法 AC（至少须有 1 条 `- [x] AC-NNNN：...`）；"
            "请先补齐并验证验收标准后再渲染 review prompt"
        )
    acceptance_section = _strip_code_blocks(_extract_markdown_section(spec_text, 3, "验收标准") or "")
    ac_line_re = re.compile(
        rf"^\s*-\s*\[[ xX]\]\s*(?:\[deploy\]\s*)?(AC-{ctx.CANONICAL_4DIGIT_RE})(?![0-9])"
    )
    seen_acs: set[str] = set()
    dup_acs: list[str] = []
    for line in acceptance_section.splitlines():
        m_ac = ac_line_re.match(line)
        if not m_ac:
            continue
        ac_id = m_ac.group(1)
        if ac_id in seen_acs and ac_id not in dup_acs:
            dup_acs.append(ac_id)
        seen_acs.add(ac_id)
    if dup_acs:
        sys.exit(
            f"派审冻结门禁失败：task.md 存在重复 AC 编号（{', '.join(dup_acs)}）；请去重后再派审"
        )
    unchecked = [ac_id for ac_id, checked in ac_statuses if not checked]
    if unchecked:
        sys.exit(
            f"派审冻结门禁失败：task.md 仍有未勾选 AC（{', '.join(unchecked)}）；"
            "请先完成验证并将全部 AC 勾选为 `- [x]` 后再渲染 review prompt"
        )

    if fm.get("status") != "active":
        return

    # 2. Markdown 零格式漂移
    from repo_persistence import markdown_format as md_format
    try:
        changed_md = md_format.collect_changed(repo=repo)
        if changed_md:
            drift = md_format.format_paths(changed_md, repo=repo, check=True)
            if drift:
                sys.exit(
                    f"派审冻结门禁失败：存在 Markdown 格式漂移（{', '.join(drift)}）；"
                    "请先运行 `python3 .repo_template/scripts/md_format.py --changed` 后再派审"
                )
    except md_format.MdFormatError as error:
        sys.exit(f"派审冻结门禁失败（Markdown 格式校验）：{error}")

    # 3. 扫描未跟踪文件 & 4. 校验新增旁支 draft 合规性（同时覆盖未跟踪与已 git add -N / 暂存的新增旁支目录）
    others_res = run_git(["ls-files", "--others", "--exclude-standard", "-z"], repo=repo)
    if others_res.returncode != 0:
        sys.exit(f"派审冻结门禁失败：git ls-files --others 失败：{others_res.stderr.strip()}")
    untracked = [p for p in others_res.stdout.split("\0") if p]
    added_tasks_res = run_git(["diff", "--name-only", "--diff-filter=A", "-z", "HEAD", "--", "docs/tasks"], repo=repo)
    if added_tasks_res.returncode != 0:
        sys.exit(f"派审冻结门禁失败：git diff HEAD -- docs/tasks 失败：{added_tasks_res.stderr.strip()}")
    added_task_paths = [p for p in added_tasks_res.stdout.split("\0") if p]
    owner_prefix = f"docs/tasks/{task_dir.name}/"
    side_draft_dirs: dict[str, list[str]] = {}
    unclassified: list[str] = []
    for rel in untracked:
        if rel.startswith(owner_prefix) and rel[len(owner_prefix):] in REVIEW_PROCESS_FILES:
            continue
        if rel.startswith((".scratch/", "docs/findings/")):
            continue
        if rel.startswith("docs/tasks/"):
            parts = rel.split("/")
            if len(parts) >= 3 and parts[2] != task_dir.name:
                side_draft_dirs.setdefault(parts[2], []).append(rel)
                continue
        unclassified.append(rel)
    for rel in added_task_paths:
        if rel.startswith("docs/tasks/"):
            parts = rel.split("/")
            if len(parts) >= 3 and parts[2] != task_dir.name:
                bucket = side_draft_dirs.setdefault(parts[2], [])
                if rel not in bucket:
                    bucket.append(rel)

    for dir_name, files in sorted(side_draft_dirs.items()):
        side_dir = repo.root / "docs/tasks" / dir_name
        if side_dir.is_symlink() or not side_dir.is_dir():
            sys.exit(
                f"派审冻结门禁失败：旁支目录 docs/tasks/{dir_name}/ 必须是常规目录（拒绝软链）"
            )
        head_check = run_git(
            ["ls-tree", "-z", "--name-only", "HEAD", "--", f"docs/tasks/{dir_name}"],
            repo=repo,
        )
        if head_check.returncode != 0:
            sys.exit(f"派审冻结门禁失败：无法检查基线旁支目录：{head_check.stderr.strip()}")
        if head_check.stdout.strip("\0"):
            sys.exit(
                f"派审冻结门禁失败：docs/tasks/{dir_name}/ 在基线 HEAD 已存在；"
                "旁支豁免仅允许本分支纯新增的 draft 目录，禁止修改存量任务目录"
            )
        all_children = list(side_dir.rglob("*"))
        invalid_children = [
            child.relative_to(side_dir).as_posix()
            for child in all_children
            if child.is_symlink()
            or not child.is_file()
            or child.parent != side_dir
            or child.name not in {"task.md", PROGRESS_FILE}
        ]
        if invalid_children:
            sys.exit(
                f"派审冻结门禁失败：旁支目录 docs/tasks/{dir_name}/ 含非草稿/嵌套/软链条目"
                f"（{', '.join(sorted(invalid_children))}）；仅允许顶层常规文件 task.md 与 {PROGRESS_FILE}"
            )
        side_task_md = side_dir / "task.md"
        side_prog_md = side_dir / PROGRESS_FILE
        if not (side_task_md.is_file() and side_prog_md.is_file()):
            sys.exit(
                f"派审冻结门禁失败：旁支草稿 docs/tasks/{dir_name}/ 缺少 task.md 或 {PROGRESS_FILE}"
            )
        try:
            s_fm, s_body = _parse_front_matter(side_prog_md, repo=repo)
            rec = task_record(s_fm, directory=f"docs/tasks/{dir_name}", source=f"docs/tasks/{dir_name}/{PROGRESS_FILE}")
        except TaskDataError as error:
            sys.exit(f"派审冻结门禁失败：旁支草稿 docs/tasks/{dir_name}/ 元数据非法：{error}")
        if rec["status"] != "draft":
            sys.exit(
                f"派审冻结门禁失败：旁支目录 docs/tasks/{dir_name}/ status={rec['status']!r}（须为 draft）"
            )
        draft_problems, _ = validate_draft_task_documents(
            side_task_md.read_text(encoding="utf-8"), s_body,
        )
        if draft_problems:
            sys.exit(
                f"派审冻结门禁失败：旁支草稿 docs/tasks/{dir_name}/ 未通过草稿校验（{'；'.join(draft_problems)}）；"
                "存在占位符或残缺会导致跌出指纹豁免白名单"
            )

    if unclassified:
        sys.exit(
            f"派审冻结门禁失败：存在未分类未跟踪文件（{', '.join(sorted(unclassified))}）；"
            "交付新文件请先执行 `git add -N -- <path...>` 纳入 diff，临时/探针文件请移入 `.scratch/`"
        )


def _normalize_checkboxes(text: str) -> str:
    """归一化 markdown checkbox，将 - [x] / - [X] 替换为 - [ ]，以便仅对比契约语义漂移。"""
    return re.sub(r"^(\s*-\s*)\[[xX]\]", r"\1[ ]", text, flags=re.MULTILINE)


def contract_drift_notice(
    spec_rel: str, diff_anchor: str, current_contract: str, *, tid: str = "",
    spec_source_sha: str = "", repo: RepoContext,
) -> str:
    """契约区相对基线有变更时返回追加给 reviewer 的警告块（A04/C90）。

    基线读取统一委托 repo_persistence.task_location.resolve_baseline_spec_text（从 spec_source_sha 读取）。
    忽略仅 checkbox 勾选状态（[ ] -> [x]）的变化。
    基线读取或 Git 失败时直接 sys.exit 阻断渲染，不降级为无 drift；
    基线 spec 真实无「## 契约区」小节时返回明确业务提示块。
    """
    if not spec_source_sha:
        sys.exit(f"契约区 drift 基线读取失败（{spec_rel}）：缺 spec_source_sha")
    try:
        anchored_text, source_sha = resolve_baseline_spec_text(
            tid, spec_rel, spec_source_sha, repo=repo,
        )
    except (OSError, subprocess.SubprocessError, TaskDataError) as e:
        sys.exit(f"契约区 drift 基线读取失败（{spec_source_sha[:12]}:{spec_rel}）：{e}")
    anchored = extract_section(anchored_text, CONTRACT_HEADING)
    if not anchored:
        return (
            "## 契约区 drift 警告\n\n"
            f"基线（{source_sha[:12]}:{spec_rel}）无「{CONTRACT_HEADING}」小节。"
            "请核对当前契约区是否为经用户确认的完整 AC 定义。"
        )
    if _normalize_checkboxes(anchored) == _normalize_checkboxes(current_contract):
        return ""
    diff = "\n".join(
        difflib.unified_diff(
            anchored.splitlines(),
            current_contract.splitlines(),
            fromfile=f"{source_sha[:12]} 契约区",
            tofile="当前契约区",
            lineterm="",
        )
    )
    return (
        "## 契约区 drift 警告\n\n"
        f"契约区自规格基准（{source_sha[:12]}）以来有变更。"
        "请核对是否为经用户确认的需求变更；未经确认的 AC 变更按 blocking finding 处理。\n\n"
        f"```diff\n{diff}\n```"
    )


def render_review_prompts(
    task_dir: Path, *, repo: RepoContext, templates: dict[str, str],
    task_path: Path | None = None,
) -> dict[str, str]:
    task_dir, rel_task_dir = resolve_repo_path(task_dir, repo=repo, label="task directory")
    task_path = task_path or task_dir / PROGRESS_FILE
    task_path, _ = resolve_repo_path(task_path, repo=repo, label="task file", require_file=True)

    required_templates = {"code_prompt.md", "test_prompt.md", "general_prompt.md", "share_prompt.md"}
    missing_templates = required_templates - templates.keys()
    if missing_templates:
        sys.exit(f"missing prompt template: {', '.join(sorted(missing_templates))}")
    for name, template in templates.items():
        validate_output_format_template(template, source=f"<locked-template:{name}>")

    fm = parse_front_matter(task_path)
    for key in ("tid", "slug", "diff_anchor", "spec_source_sha"):
        if not fm.get(key):
            sys.exit(f"front matter requires tid, slug, diff_anchor, spec_source_sha (got {fm})")

    if not ctx.TID_RE.fullmatch(fm["tid"]):
        sys.exit(f"tid must be 4-digit task id like t0001 (got {fm['tid']!r})")

    level = fm.get("review_level") or "full"
    if level not in VALID_REVIEW_LEVELS:
        sys.exit(
            f"review_level must be one of {sorted(VALID_REVIEW_LEVELS)} "
            f"(got {level!r})"
        )
    diff_anchor = validate_diff_anchor(fm["diff_anchor"], repo=repo)

    spec_value = fm.get("spec_path") or f"{rel_task_dir}/task.md"
    if "\\" in spec_value:
        sys.exit(f"spec_path must use POSIX separators: {spec_value!r}")
    spec_input = Path(spec_value)
    if spec_input.is_absolute():
        sys.exit(f"spec_path must be repository-relative: {spec_value!r}")
    spec_abs, spec_rel = resolve_repo_path(
        spec_input, repo=repo, label="spec", require_file=True
    )
    spec_text = spec_abs.read_text(encoding="utf-8")

    contract = extract_section(spec_text, CONTRACT_HEADING)
    if not contract:
        sys.exit(f"{spec_rel}: 缺「{CONTRACT_HEADING}」小节；reviewer 无 AC 锚点，拒绝渲染")
    context = extract_section(spec_text, CONTEXT_HEADING) or "（spec 未填上下文区）"

    # 派审前冻结门禁：AC 全勾、Markdown 零漂移、无未分类未跟踪文件、旁支草稿合法。
    validate_review_freeze_gate(task_dir, fm, spec_text, repo=repo)

    # 先做契约区基线校验（失败时给出可定位的基线错误），再算被审指纹。
    drift = contract_drift_notice(
        spec_rel, diff_anchor, contract, tid=fm["tid"], spec_source_sha=fm["spec_source_sha"], repo=repo
    )
    fingerprint = review_scope_fingerprint(diff_anchor, rel_task_dir, repo=repo)

    # task_dir 注入绝对路径（reviewer 写文件落点与 cwd 无关）；
    # task_dir_rel 仓库内相对路径（模板在输出指令行展示，供报告引用与相对 git 路径）。
    values = {
        "tid": fm["tid"],
        "slug": fm["slug"],
        "spec_path": spec_rel,
        "task_dir": task_dir.as_posix(),
        "task_dir_rel": rel_task_dir,
        "repo_root": str(repo.root.resolve()),
        "diff_anchor": diff_anchor,
        "review_level": level,
        "contract_section": contract,
        "context_section": context,
        "review_scope_fingerprint": fingerprint,
    }
    shared = templates["share_prompt.md"]

    if level == "single":
        (general_name,) = REVIEW_PROMPT_OUTPUT_FILES["single"]
        prompts = {
            general_name: apply_placeholders(
                templates["general_prompt.md"] + "\n" + shared,
                values,
            ),
        }
    else:
        code_name, test_name = REVIEW_PROMPT_OUTPUT_FILES["full"]
        prompts = {
            code_name: apply_placeholders(
                templates["code_prompt.md"] + "\n" + shared,
                values,
            ),
            test_name: apply_placeholders(
                templates["test_prompt.md"] + "\n" + shared,
                values,
            ),
        }

    linked = linked_spec_summary(fm, repo=repo)
    extras = "\n".join(part for part in (linked, drift) if part)
    if extras:
        prompts = {
            name: f"{content.rstrip()}\n\n{extras}\n" for name, content in prompts.items()
        }
    return prompts


def main():
    parser = argparse.ArgumentParser(
        description="渲染 active task 的 code/test reviewer prompt（唯一入口）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--tid", required=True, help="task id（如 t0001）；位置由 tid 唯一决定")
    parser.add_argument("--root", help="仓库根；默认由入口脚本 .repo_template 祖先定位")
    parser.add_argument(
        "--out-dir",
        help=f"输出目录；固定为 {PROMPT_OUT_DIR}，省略时仍同步该目录并输出 stdout",
    )
    args = parser.parse_args()

    repo = (
        RepoContext.for_root(Path(args.root))
        if args.root else RepoContext.from_code_location(Path(__file__))
    )
    try:
        location = resolve_task_location(args.tid, repo=repo)
        if location.worktree_root is None:
            raise TaskDataError(
                f"{args.tid} 无登记 worktree；主仓副本是滞后快照，拒绝渲染"
            )
        if location.status not in ("active", "done"):
            raise TaskDataError(
                f"{args.tid} 权威状态为 {location.status!r}；"
                "渲染只服务 active（执行期）与 done（review_repair 补审）"
            )
        templates = load_review_templates(location.spec_source_sha, repo=repo)
        prompts = render_review_prompts(
            location.task_dir, repo=location.repo, templates=templates
        )
    except TaskDataError as error:
        sys.exit(f"render=FAIL：{error}")

    out_dir = resolve_out_dir(args.out_dir or PROMPT_OUT_DIR, repo=location.repo)
    sync_prompt_outputs(out_dir, prompts)
    for filename, prompt in prompts.items():
        print(f"===== {filename.removesuffix('.md')} =====")
        print(prompt)


if __name__ == "__main__":
    run(main)
