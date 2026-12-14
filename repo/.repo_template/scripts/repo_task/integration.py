"""Task worktree creation, cleanup, and exact-identity integration."""

import functools
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import repo_task.context as ctx

from .locks import control_locked, file_lock, validation_environment

from .attempts import (
    append_integrated,
    append_integrated_batch,
    current_attempt_record,
    require_exact_terminal,
    resolve_identity,
)
from .documents import (
    parse_front_matter,
    parse_front_matter_text,
    validate_task_documents,
    write_front_matter,
)
from .git_ops import (
    _HEX_OID_RE,
    _get_head,
    _get_head_short,
    _git,
    _git_bytes,
    _read_ref_sha,
    _standard_git_dirs,
    batch_cat_file,
    default_branch,
    has_unmerged_commits,
    is_ancestor,
    porcelain_entries,
    require_primary_worktree,
    resolve_local_branch,
    tracked_dirty_entries,
    worktree_paths,
)
from .handoff import validate_handoff
from .ledger import _ledger_append_safely, ledger_read
from .monitoring import (
    collect_e2e_evidence,
    git_tree_entries,
    is_task_core_asset_name,
    validate_task_core_asset_changes,
    verify_integrate_ready,
)
from .store import (
    CommitSnapshotCache,
    _local_task_branches,
    _resolve_commit_sha,
    _task_branch_names,
    append_audit,
    discover_effective_tasks,
    git_text_at_ref,
    load_task_at_ref,
    load_task_todo_baseline,
    require_status,
)
from .worktrees import (
    create_worktree,
    link_local_files,
    resolve_start_base,
    rollback_start,
    unlink_managed_links,
)

LOGGER = logging.getLogger(__name__)


def _order_by_ancestry(
    branches: list[str], *, repo: ctx.RepoContext,
) -> list[str] | None:
    """若 branches 构成单条祖先链（A→B→C，每个后继含前驱），返回有序列表；
    否则返回 None。用 git merge-base --is-ancestor 判定。"""
    if not branches:
        return []
    # ancestors[a] = 排在 a 之前（a 的祖先）的集合；pairs 语义必须用祖先，不能是后继
    ancestors = {
        a: {b for b in branches if b != a and _is_ancestor(b, a, repo=repo)}
        for a in branches
    }
    heads = [a for a in branches if not ancestors[a]]
    tails = [a for a in branches if not any(a in ancestors[b] for b in branches if b != a)]
    if len(heads) != 1 or len(tails) != 1:
        return None
    # 从 head 起按祖先链顺出
    ordered = [heads[0]]
    remaining = set(branches) - {heads[0]}
    while remaining:
        # 严格单链：candidates 应为恰好一个「紧邻链尾且其全部祖先已入链」的分支
        current_tip = ordered[-1]
        direct = [
            b for b in remaining
            if _is_ancestor(current_tip, b, repo=repo) and ancestors[b] <= set(ordered)
        ]
        if len(direct) != 1:
            return None
        ordered.append(direct[0])
        remaining.discard(direct[0])
    return ordered


_is_ancestor = is_ancestor


def _dependency_implementations(dep: str, *, repo: ctx.RepoContext) -> list[str]:
    """按 handoff 对象与唯一实现血缘定位；缺失、损坏、Git 故障分别保留诊断。"""
    refs = [resolve_local_branch(branch, repo=repo)[1] for branch in _task_branch_names(dep, repo=repo)]
    if refs:
        return refs
    main = default_branch(repo=repo)
    main_sha = _resolve_commit_sha(f"refs/heads/{main}", label=f"主干 {main!r}", repo=repo)
    task, fm, _ = load_task_at_ref(dep, main_sha, repo=repo)
    if fm["status"] != "done":
        raise ctx.TaskDataError(f"依赖 {dep} 在主干非 done：{fm['status']!r}")
    path = f"{task['dir']}/handoff.json"
    try:
        receipt = json.loads(git_text_at_ref(main_sha, path, repo=repo))
    except json.JSONDecodeError as error:
        raise ctx.TaskDataError(f"{main_sha[:12]}:{path} JSON 损坏：{error}") from error
    validate_handoff(receipt, source=f"{main_sha[:12]}:{path}")
    if receipt["tid"] != dep:
        raise ctx.TaskDataError(f"{path}: handoff tid {receipt['tid']!r} 与依赖 {dep} 不符")
    base = _resolve_commit_sha(receipt["base_sha"], label=f"{dep} handoff.base_sha", repo=repo)
    legacy_impl = receipt.get("legacy_impl_sha")
    if legacy_impl:
        impl_sha = _resolve_commit_sha(
            legacy_impl, label=f"{dep} handoff.legacy_impl_sha", repo=repo
        )
        if not is_ancestor(base, impl_sha, repo=repo):
            raise ctx.TaskDataError(
                f"{path}: legacy_impl_sha {impl_sha[:12]} 不在 base_sha {base[:12]} 之后"
            )
        if not is_ancestor(impl_sha, main_sha, repo=repo):
            raise ctx.TaskDataError(
                f"{path}: legacy_impl_sha {impl_sha[:12]} 不在主干历史中"
            )
        return [impl_sha]

    def required(args: list[str]) -> str:
        result = _git(args, repo=repo)
        if result.returncode != 0:
            raise ctx.TaskDataError(f"依赖 {dep} Git 查询失败（git {' '.join(args)}）：{result.stderr.strip()}")
        return result.stdout

    entry = required(["ls-tree", "-z", main_sha, "--", path]).split("\0")[0]
    if not entry:
        raise ctx.TaskNotFoundError(f"{main_sha[:12]}:{path} 缺 handoff 对象")
    meta = entry.split("\t", 1)[0].split()
    if len(meta) != 3 or meta[0] not in {"100644", "100755"} or meta[1] != "blob":
        raise ctx.TaskDataError(f"{path}: handoff 必须为普通 blob")
    oid = meta[2]
    candidates = required(["log", "--format=%H", "--no-merges", f"--find-object={oid}", main_sha]).splitlines()
    matches = []
    for sha in candidates:
        parents = required(["rev-parse", f"{sha}^@"]).splitlines()
        # 实现提交须单 parent；parent 可为记录 base_sha 的后继基点（多出提交已合主干
        # 并随候选进入主干历史），但记录 base_sha 必须是该 parent 的祖先（含相等）。
        # base..parent 内不得触碰本 task 的 handoff 路径：归档后编辑/路径迁移提交同理
        # 满足祖先关系，必须排除在候选外，否则会冒充或与原实现构成歧义。
        if len(parents) != 1 or not is_ancestor(base, parents[0], repo=repo):
            continue
        touched = required([
            "log", "--format=%H", f"{base}..{parents[0]}", "--",
            path, f"docs/archive/tasks/{Path(task['dir']).name}/handoff.json",
        ])
        if touched.strip():
            continue
        entries = git_tree_entries(sha, repo=repo)
        if any(mode in {"100644", "100755"} and blob == oid for mode, blob in entries.values()):
            matches.append(sha)
    if len(matches) != 1:
        detail = "没有符合 handoff 与 first-parent 的实现提交" if not matches else f"实现来源有歧义：{', '.join(matches)}"
        raise ctx.TaskDataError(f"依赖 {dep} 来源核验失败：{detail}")
    return matches


def _validate_task_dir_tree_modes(
    ref: str, task_rel: str, *, repo: ctx.RepoContext,
) -> list[tuple[str, str, str]]:
    """校验 ref:task_rel 下的完整 tree 清单，仅允许 100644/100755 普通文件（A09）。"""
    listing = _git(["ls-tree", "-r", "-z", "--end-of-options", ref, "--", task_rel], repo=repo)
    if listing.returncode != 0:
        raise ctx.TaskDataError(f"无法读取 {ref}:{task_rel}：{listing.stderr.strip()}")
    entries: list[tuple[str, str, str]] = []
    for item in listing.stdout.split("\0"):
        if not item:
            continue
        meta, rel_path = item.split("\t", 1)
        parts = meta.split()
        mode = parts[0]
        if mode not in ("100644", "100755"):
            raise ctx.TaskDataError(
                f"{ref}:{rel_path} 含不支持的 Git 对象模式 mode={mode}"
                "（task 目录仅允许 100644/100755 普通文件，拒绝 symlink/gitlink）"
            )
        oid = parts[2]
        entries.append((mode, rel_path, oid))
    if not entries:
        raise ctx.TaskDataError(f"{ref}:{task_rel} 无可物化文件")
    return entries


def _load_validated_start_task(
    tid: str, base_sha: str, effective: dict[str, dict], *, auto_selected: bool = False,
    repo: ctx.RepoContext,
) -> tuple[dict, dict, str, str]:
    """加载并校验待启动 todo task 的权威定义 (task, fm, body, source_ref)。

    分离代码基座 (base_sha) 与 todo 定义权威 (default_branch)：
    1. base_sha 中若已存在 tid，其状态必须仍为 todo（拒绝重入已执行 task）；
    2. 通过 load_task_todo_baseline 解析初始 todo 定义（主干领先于分叉点时以主干为准）；
    3. 校验 task.md 与 progress.md 文档结构，并拦截主仓工作区未提交的图变更。
    """
    try:
        _, base_fm, _ = load_task_at_ref(tid, base_sha, repo=repo)
    except ctx.TaskNotFoundError:
        base_fm = None
    if base_fm is not None:
        require_status(base_fm, "todo")

    try:
        task, ref_fm, ref_task_body, source_ref = load_task_todo_baseline(
            tid, repo=repo
        )
    except ctx.TaskNotFoundError:
        if tid in effective:
            sys.exit(f"start=FAIL：{tid} 在主干尚未提交；请先提交创建与调度变更后再 start")
        raise
    require_status(ref_fm, "todo")
    dirty_in_task = [
        p for p in porcelain_entries(include_rename_sources=True, repo=repo)
        if p == task["dir"] or p.startswith(task["dir"] + "/")
    ]
    if dirty_in_task:
        sys.exit(f"start=FAIL：{task['dir']} 在主干有未提交改动；请先提交后再 start")
    try:
        _validate_task_dir_tree_modes(source_ref, task["dir"], repo=repo)
    except ctx.TaskDataError as error:
        sys.exit(f"start=FAIL：{error}")
    spec_path = f"{task['dir']}/task.md"
    try:
        spec_text = git_text_at_ref(source_ref, spec_path, repo=repo)
    except ctx.TaskDataError:
        sys.exit("start=FAIL：缺 task.md")
    problems, _ = validate_task_documents(spec_text, ref_task_body, repo=repo)
    if problems:
        sys.exit("start=FAIL：" + "；".join(problems))
    current = effective.get(tid)
    if current and any(
        current.get(field, "") != ref_fm.get(field, "")
        for field in ("depends_on", "conflicts_with")
    ):
        if auto_selected:
            sys.exit("start=FAIL：自动选择的 base 调度图滞后；先整合图变更")
        sys.exit(
            "start=FAIL：base 调度图滞后于当前 task；先提交图变更并选择包含该图的 base，禁止按旧图启动"
        )
    return task, ref_fm, ref_task_body, source_ref


def _materialize_task_dir_from_ref(
    ref: str, task_rel: str, worktree: Path, *, repo: ctx.RepoContext,
) -> None:
    """将主干 todo 权威 ref 中的 task 目录完整物化到新创建的 worktree（A09）。"""
    entries = _validate_task_dir_tree_modes(ref, task_rel, repo=repo)
    oids = [oid for _, _, oid in entries]
    contents = batch_cat_file(oids, repo=repo)
    blobs: list[tuple[str, str, bytes]] = []
    for mode, rel_path, oid in entries:
        blob_bytes = contents.get(oid)
        if blob_bytes is None:
            raise ctx.TaskDataError(f"无法读取 {ref}:{rel_path}")
        blobs.append((mode, rel_path, blob_bytes))
    target_dir = worktree / task_rel
    if target_dir.exists():
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    for mode, rel_path, content in blobs:
        dest = worktree / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        dest.chmod(0o755 if mode == "100755" else 0o644)


@control_locked
def cmd_start(args):
    repo = args.repo
    require_primary_worktree(repo=repo)
    from .validation import load_policy, ValidationError
    try:
        load_policy(repo.root)
    except ValidationError as error:
        sys.exit(f"start=FAIL：{error}")
    # 前置验证 ledger 可读：创建 branch/worktree 后再追加 ledger 若因损坏
    # fail-closed 抛错，会留下完整副作用却返回非零。提前校验，失败即无副作用。
    ledger_read(repo=repo)
    base_arg = getattr(args, "base", None)
    base_branch, base_sha = resolve_start_base(base_arg, repo=repo)
    effective = discover_effective_tasks(repo=repo)
    task, ref_fm, ref_task_body, source_ref = _load_validated_start_task(
        args.tid, base_sha, effective, repo=repo
    )
    depends_on = [t for t in str(ref_fm.get("depends_on", "")).split(",") if t.strip()]
    conflicts_with = [t for t in str(ref_fm.get("conflicts_with", "")).split(",") if t.strip()]

    # 依赖硬拒（完成口径：done 即满足，不要求已合并主干；dropped 为原位终止态、不产出代码，
    # 引用 dropped 的边非法，start 对 dropped 依赖直接拒）。
    unmet = []
    for dep in depends_on:
        dep_task = effective.get(dep)
        dep_status = dep_task["status"] if dep_task else None
        if dep_status != "done":
            unmet.append(f"{dep}({dep_status or '缺失'})")
    if unmet:
        sys.exit(f"start=FAIL：{args.tid} 依赖未满足：{', '.join(unmet)}")

    # 冲突只警告：「正在运行」= 登记 worktree 存在 且 status=active。
    running_conflicts = []
    for c in conflicts_with:
        c_task = effective.get(c)
        if not c_task:
            continue
        if c_task["status"] == "active":
            c_wt = (repo.primary_root / repo.worktree_rel(c)).resolve()
            if str(c_wt) in worktree_paths(repo=repo):
                running_conflicts.append(c)

    # 用户未显式指定 base 时，若前置未合并主干，自动落到其分支 tip。
    # 多依赖时：所有未合并依赖必须位于同一祖先链（链式自然形态）；
    # 否则拒绝 start——手动合并前置或先 integrate 主干后再跑。
    if base_arg is None and depends_on:
        unmerged_dep_branches = []
        for dep in depends_on:
            for branch in _task_branch_names(dep, repo=repo):
                if has_unmerged_commits(branch, repo=repo):
                    unmerged_dep_branches.append(branch)
        if unmerged_dep_branches:
            chosen_branch = None
            if len(unmerged_dep_branches) == 1:
                chosen_branch = unmerged_dep_branches[0]
            else:
                ordered = _order_by_ancestry(unmerged_dep_branches, repo=repo)
                if ordered is None:
                    sys.exit(
                        f"start=FAIL：{args.tid} 多个未合并依赖分支不构成单条祖先链："
                        f"{', '.join(unmerged_dep_branches)}；"
                        "请先把这些前置 integrate 进主干，或显式指定 --base"
                    )
                chosen_branch = ordered[-1]
            base_branch, base_sha = resolve_start_base(chosen_branch, repo=repo)
            # 重读 task/spec 于新 base，确保文档校验针对实际起点。
            task, ref_fm, ref_task_body, source_ref = _load_validated_start_task(
                args.tid, base_sha, effective, auto_selected=True, repo=repo
            )

    from .validation import parse_policy
    try:
        parse_policy(git_text_at_ref(base_sha, "docs/blueprint/testing.md", repo=repo))
    except (ValidationError, ctx.TaskDataError) as error:
        sys.exit(f"start=FAIL：实际 base 的验证策略未就绪：{error}")

    # 实际起点（显式或自动选出的 base）须包含每个依赖的实现 SHA。
    # 用「实现是否 base 祖先」而非「是否已合入当前 main」推导——已合入 main 的
    # 依赖若合入于 base 分支 fork 之后，base 仍缺其代码（t023 合 main、t025 分支
    # fork 于旧 main 时，start t028 --base t025 会缺 t023）。
    if depends_on:
        missing_in_base = []
        for dep in depends_on:
            for ref in _dependency_implementations(dep, repo=repo):
                if not is_ancestor(ref, base_sha, repo=repo):
                    missing_in_base.append(f"{dep}（实现 {ref[:12]} 不在 base {base_branch!r}）")
        if missing_in_base:
            sys.exit(
                f"start=FAIL：{args.tid} base {base_branch!r} 缺依赖实现："
                f"{', '.join(missing_in_base)}；请以依赖分支为 --base 或先 integrate 前置"
            )

    branch = f"{ref_fm['tid']}_{ref_fm['slug']}"
    worktree_rel = repo.worktree_rel(ref_fm["tid"])
    worktree = (repo.primary_root / worktree_rel).resolve()
    if _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo=repo).returncode == 0:
        sys.exit(f"分支 {branch!r} 已存在；请先处理后再 start")
    if worktree.exists() or str(worktree) in worktree_paths(repo=repo):
        sys.exit(f"{worktree_rel} 已存在；请先处理后再 start")
    created_worktree = False
    try:
        rel = create_worktree(ref_fm["tid"], branch, base_sha, repo=repo)
        created_worktree = True
        _materialize_task_dir_from_ref(source_ref, task["dir"], worktree, repo=repo)
        task_path = worktree / task["dir"] / ctx.PROGRESS_FILE
        fm, body = parse_front_matter(task_path)
        if fm.get("status") != "todo":
            raise ctx.TaskDataError(f"{task['dir']}/{ctx.PROGRESS_FILE} status={fm.get('status')!r}，需要 todo")
        fm["status"] = "active"
        fm["branch"] = branch
        fm["worktree"] = worktree_rel
        fm["diff_anchor"] = base_sha
        fm["spec_source_sha"] = source_ref
        write_front_matter(task_path, fm, body)
        linked = link_local_files(worktree, repo=repo)
    except (OSError, ctx.TaskDataError) as error:
        rollback_error = None
        if created_worktree:
            rollback_error = rollback_start(
                base_sha=base_sha, branch=branch, worktree_rel=worktree_rel, repo=repo
            )
        else:
            try:
                branch_result = _git(
                    ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo=repo
                )
                if branch_result.returncode not in (0, 1):
                    raise ctx.TaskDataError(f"无法查询分支：{branch_result.stderr.strip()}")
                if (
                    worktree.exists()
                    or str(worktree) in worktree_paths(repo=repo)
                    or branch_result.returncode == 0
                ):
                    rollback_error = "创建结果未确认，已保留可能存在的 worktree 或分支"
            except (OSError, ctx.TaskDataError) as inspect_error:
                rollback_error = f"创建结果未确认，无法核实现场：{inspect_error}"
        if rollback_error:
            sys.exit(
                f"start 失败（{error}）；自动补偿不完整：{rollback_error}。"
                f"请检查 {worktree_rel}、分支 {branch!r} 与主仓 HEAD 后手动恢复"
            )
        msg = "已清理本次新建分支与 worktree，主仓未修改" if created_worktree else "主仓与外部资源未修改"
        sys.exit(f"start 失败（{error}）；{msg}")
    print(
        f"{args.tid} status=active branch={branch} base={base_branch} "
        f"diff_anchor={fm['diff_anchor']}"
    )
    print(f"工作位置：worktree {rel}")
    if linked:
        print(f"已软链本地配置：{', '.join(linked)}")
    print(f"下一步：cd {worktree_rel} 后在该工作区执行 preflight 与后续所有步骤")
    if running_conflicts:
        print(
            f"警告：{args.tid} 与正在运行的 task 冲突：{', '.join(running_conflicts)}"
            "（冲突为静态推导，已放行；合并撞车由 git 报错收场）"
        )
    _ledger_append_safely({
        "event": "start", "tid": args.tid, "branch": branch, "worktree": worktree_rel,
        "spec_source_sha": fm["spec_source_sha"],
    }, repo=repo)


def _resolve_integrate_branch(
    tid: str, *, repo: ctx.RepoContext, cache: CommitSnapshotCache | None = None,
) -> tuple[str, str]:
    branches = _task_branch_names(tid, repo=repo)
    if not branches:
        raise ctx.TaskDataError(f"{tid} 没有本地 task 分支；无可合并内容")
    if len(branches) > 1:
        raise ctx.TaskDataError(f"{tid} 存在多个本地 task 分支：{', '.join(branches)}；请先处理")
    branch, sha = resolve_local_branch(branches[0], repo=repo)
    _, fm, _ = load_task_at_ref(tid, sha, repo=repo, cache=cache)
    expected = f"{tid}_{fm.get('slug', '')}"
    if branch != expected:
        raise ctx.TaskDataError(f"分支 {branch!r} 与 {tid} slug 不符（应为 {expected!r}）")
    if fm.get("status") not in ctx.TERMINAL_STATUSES:
        raise ctx.TaskDataError(
            f"{tid} 在分支 {branch!r} 中 status={fm.get('status')!r}，须为 done/dropped"
        )
    return branch, sha


def _require_execution_gate(
    tid: str, attempt: int, execution_id: str, *, allow_integrated: bool = False,
    repo: ctx.RepoContext,
) -> tuple[dict, list[dict]]:
    events = ledger_read(repo=repo)
    record = require_exact_terminal(
        tid, attempt, execution_id, events,
        allow_integrated=allow_integrated,
    )
    if record["state"] == "terminal":
        if record["terminal_status"] != "completed":
            raise ctx.TaskDataError(
                f"{tid} attempt={attempt} terminal status={record['terminal_status']!r}，"
                "只有 completed 可 cleanup/integrate"
            )
        report = record.get("report") or {}
        if report.get("status") != "done":
            raise ctx.TaskDataError(
                f"{tid} attempt={attempt} execution_id={execution_id!r} terminal 后 report 未 done"
                f"（report status={report.get('status') or '缺失'}）；先 report"
            )
    return record, events


def _verify_exact_handoff(
    tid: str, attempt: int, execution_id: str, *, repo,
) -> None:
    verdict, _kind, detail = verify_integrate_ready(
        tid, attempt, execution_id, repo=repo
    )
    if verdict != "ready":
        raise ctx.TaskDataError(
            f"{tid} attempt={attempt} execution_id={execution_id!r} refs/handoff 验证失败：{detail}"
        )


def _require_handoff_base_merged(
    tid: str, ref: str, base_ref: str, *, repo: ctx.RepoContext,
    cache: CommitSnapshotCache | None = None,
) -> None:
    """handoff.base_sha 必须是 base_ref 的祖先；否则前驱会被单 task merge 夹带进主干。"""
    try:
        task, _, _ = load_task_at_ref(tid, ref, repo=repo, cache=cache)
        handoff = json.loads(git_text_at_ref(ref, f"{task['dir']}/handoff.json", repo=repo))
        base_sha = handoff["base_sha"]
    except (ctx.TaskDataError, ValueError, KeyError, TypeError) as error:
        raise ctx.TaskDataError(f"{tid} 的 handoff.base_sha 无法读取：{error}") from error
    if not is_ancestor(base_sha, base_ref, repo=repo):
        raise ctx.TaskDataError(
            f"{tid} 的 handoff.base_sha {base_sha[:12]} 不是 {base_ref} 的祖先；"
            "先 integrate 前驱，或对链尾执行 integrate 整链合并"
        )


def _preserve_worktree_e2e_evidence(
    worktree_path: Path, tid: str, attempt: int, *, repo: ctx.RepoContext,
) -> str | None:
    """worktree 删除前，以 SHA-256 完整性校验将 `.scratch/e2e_{tid}/` 幂等归档至主仓 `.scratch/e2e_{tid}/attempt_{attempt}/`。"""
    wt_scratch = worktree_path / ".scratch"
    if wt_scratch.is_symlink():
        raise ctx.TaskDataError(
            f"拒绝清理 worktree：{worktree_path.name}/.scratch 为符号链接，请先核对 E2E 证据"
        )
    e2e_src = wt_scratch / f"e2e_{tid}"
    if not e2e_src.exists() and not e2e_src.is_symlink():
        return None

    src_inv = collect_e2e_evidence(e2e_src, repo_root=worktree_path)

    primary_scratch = repo.primary_root / ".scratch"
    if primary_scratch.is_symlink():
        raise ctx.TaskDataError("主仓 .scratch 为符号链接，无法安全归档 E2E 证据")
    dest_root = primary_scratch / f"e2e_{tid}"
    if dest_root.is_symlink():
        raise ctx.TaskDataError(f"主仓 .scratch/e2e_{tid} 为符号链接，无法安全归档 E2E 证据")
    dest_root.mkdir(parents=True, exist_ok=True)
    dest_dir = dest_root / f"attempt_{attempt}"

    # #16：目标归档目录已存在时先比对 SHA-256 清单——一致则幂等复用，不一致则保留双方并阻断
    if dest_dir.exists() or dest_dir.is_symlink():
        if dest_dir.is_symlink() or not dest_dir.is_dir():
            raise ctx.TaskDataError(f"主仓目标归档路径为软链或非目录：{dest_dir}")
        existing_inv = collect_e2e_evidence(dest_dir, repo_root=repo.primary_root)
        if existing_inv == src_inv:
            return f".scratch/e2e_{tid}/attempt_{attempt}"
        raise ctx.TaskDataError(
            f"主仓已存在内容不一致的归档目录 .scratch/e2e_{tid}/attempt_{attempt}；"
            "已保留已有归档与 worktree 双方现场，拒绝覆盖，请人工核对"
        )

    tmp_dir = dest_root / f".attempt_{attempt}.tmp.{os.getpid()}"
    if tmp_dir.exists() or tmp_dir.is_symlink():
        shutil.rmtree(tmp_dir)
    try:
        shutil.copytree(e2e_src, tmp_dir, symlinks=False)
        copied_inv = collect_e2e_evidence(tmp_dir, repo_root=repo.primary_root)
        if copied_inv != src_inv:
            raise ctx.TaskDataError("E2E 证据归档 SHA-256 完整性校验失败")
        tmp_dir.rename(dest_dir)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return f".scratch/e2e_{tid}/attempt_{attempt}"


def _cleanup_worktree(
    tid: str,
    attempt: int,
    execution_id: str,
    *,
    repo: ctx.RepoContext,
    _verified_branch: str | None = None,
    _verified_sha: str | None = None,
) -> str:
    """Exact cleanup of one terminal attempt's worktree; returns the result line."""
    try:
        _require_execution_gate(tid, attempt, execution_id, repo=repo)
        if _verified_branch is not None and _verified_sha is not None:
            branch, current_sha = resolve_local_branch(_verified_branch, repo=repo)
            if current_sha != _verified_sha:
                raise ctx.TaskDataError(
                    f"分支 {branch!r} tip 在关闭期间发生变化"
                    f"（已验证 {_verified_sha[:12]}，当前 {current_sha[:12]}）；拒绝清理 worktree"
                )
        else:
            branch, _ = _resolve_integrate_branch(tid, repo=repo)
            _verify_exact_handoff(tid, attempt, execution_id, repo=repo)
    except ctx.TaskDataError as error:
        sys.exit(str(error))
    rel = repo.worktree_rel(tid)
    path = (repo.primary_root / rel).resolve()
    registered_branch = worktree_paths(repo=repo).get(str(path))
    if registered_branch is None:
        _git(["worktree", "prune"], repo=repo)
        if path.exists():
            sys.exit(f"{rel} 存在但未登记为 git worktree；拒绝删除未知内容")
        return f"worktree 已清理：{rel}（幂等）"
    if registered_branch != branch:
        sys.exit(f"{rel} 登记分支为 {registered_branch!r}，预期 {branch!r}；拒绝清理")
    current = _git(["rev-parse", "--abbrev-ref", "HEAD"], root=path, repo=repo)
    if current.returncode != 0 or current.stdout.strip() != branch:
        sys.exit(f"{rel} 当前分支与登记 ownership 不符；拒绝清理")
    if _verified_sha is not None:
        wt_head = _get_head(repo=ctx.RepoContext(root=path, primary_root=repo.primary_root))
        if wt_head != _verified_sha:
            sys.exit(
                f"{rel} 当前 HEAD {wt_head[:12]} 与已验证提交 {_verified_sha[:12]} 不符；拒绝清理"
            )
    dirty = porcelain_entries(path, repo=repo)
    if dirty:
        sys.exit(
            f"{rel} 有 {len(dirty)} 项未提交改动：{', '.join(dirty[:5])}；先完成 task commit"
        )
    try:
        archived_e2e = _preserve_worktree_e2e_evidence(path, tid, attempt, repo=repo)
    except (ctx.TaskDataError, OSError) as error:
        sys.exit(f"归档 E2E 证据失败，已保留 worktree {rel}：{error}")
    unlink_managed_links(path, repo=repo)
    result = _git(["worktree", "remove", str(path)], repo=repo)
    if result.returncode != 0:
        sys.exit(f"git worktree remove 失败：{result.stderr.strip()}")
    _git(["worktree", "prune"], repo=repo)
    suffix = f"；E2E 证据已归档至 {archived_e2e}" if archived_e2e else ""
    return f"worktree 已移除：{rel}；分支 {branch!r} 保留{suffix}"


def _merge_in_progress(*, repo: ctx.RepoContext) -> bool:
    try:
        git_dir = ctx.require_git_private_dir(repo.root)
    except ctx.TaskDataError as error:
        raise ctx.TaskDataError("无法解析 git 目录，无法判断 merge 状态") from error
    return (git_dir / "MERGE_HEAD").exists()


def _conflicted_paths(*, repo: ctx.RepoContext) -> list[str]:
    result = _git(["diff", "--name-only", "--diff-filter=U"], repo=repo)
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _registered_for_branch(branch: str, *, repo: ctx.RepoContext) -> list[str]:
    return [path for path, name in worktree_paths(repo=repo).items() if name == branch]


def _ensure_primary_merge_ready(*, repo: ctx.RepoContext) -> None:
    if _merge_in_progress(repo=repo):
        raise ctx.TaskDataError("存在进行中的 merge；先继续或 git merge --abort")
    dirty = tracked_dirty_entries(repo=repo)
    if dirty:
        raise ctx.TaskDataError(
            f"主仓有 {len(dirty)} 项已跟踪文件未提交：{', '.join(dirty[:5])}；"
            "merge 前请先提交或还原。未跟踪文件不阻塞合并"
        )


def _delete_branches(branches: list[str], *, repo: ctx.RepoContext) -> None:
    base = default_branch(repo=repo)
    dirs = _standard_git_dirs(repo.root)
    existing: list[str] = []
    for branch in branches:
        if dirs is not None:
            if _read_ref_sha(dirs[1], f"refs/heads/{branch}") is None:
                continue
        elif _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo=repo).returncode != 0:
            continue
        if not is_ancestor(f"refs/heads/{branch}", "HEAD", repo=repo):
            raise ctx.TaskDataError(f"分支 {branch!r} 未完全合入 {base}；保留分支")
        existing.append(branch)
    # Delete the tail last so an interrupted cleanup can be re-entered by tail tid.
    for branch in existing:
        result = _git(["branch", "-d", "--", branch], repo=repo)
        if result.returncode != 0:
            raise ctx.TaskDataError(f"删除分支 {branch!r} 失败：{result.stderr.strip()}；已保留")
        print(f"分支已删除：{branch}")


def _find_merge_commit(
    second_parent: str, subject_prefix: str, *, repo: ctx.RepoContext,
) -> str | None:
    # 优先在 second_parent 到 HEAD 的祖先路径上查找，避免受后续无关 merge 数量截断（Issue #62）
    candidates: list[str] = []
    if _git(["cat-file", "-e", f"{second_parent}^{{commit}}"], repo=repo).returncode == 0:
        res = _git(
            ["rev-list", "--merges", "--ancestry-path", f"{second_parent}..HEAD"], repo=repo
        )
        if res.returncode == 0 and res.stdout.strip():
            candidates = res.stdout.splitlines()
    if not candidates:
        res = _git(["rev-list", "--merges", "HEAD"], repo=repo)
        if res.returncode == 0 and res.stdout.strip():
            candidates = res.stdout.splitlines()

    for candidate in candidates:
        second = _git(["rev-parse", f"{candidate}^2"], repo=repo)
        subject = _git(["show", "-s", "--format=%s", candidate], repo=repo)
        if (
            second.returncode == 0
            and second.stdout.strip() == second_parent
            and subject.returncode == 0
            and subject.stdout.strip().startswith(subject_prefix)
        ):
            return candidate
    return None


def _validate_merge_lineage(
    merge_sha: str, second_parent: str, *, repo: ctx.RepoContext,
) -> str:
    """校验被认领 merge commit 的父血缘，返回其 first parent（主干侧）。

    first parent 必须在当前主干历史中，且不含 second parent 的实现，防止把
    task 分支实现当作主干基座或伪造任意 first parent 来构造「合法」merge。
    """
    parents_res = _git(["rev-list", "--parents", "-n", "1", merge_sha], repo=repo)
    if parents_res.returncode != 0:
        raise ctx.TaskDataError("无法解析被认领 merge commit 的父提交")
    fields = parents_res.stdout.split()
    if len(fields) != 3:
        raise ctx.TaskDataError("被认领的 merge commit 不是恰好双亲提交")
    first_parent, actual_second = fields[1], fields[2]
    if actual_second != second_parent:
        raise ctx.TaskDataError("被认领的 merge commit second parent 与 task 分支 tip 不符")
    if not is_ancestor(first_parent, "HEAD", repo=repo):
        raise ctx.TaskDataError("被认领的 merge commit first parent 不在当前主干历史中")
    if is_ancestor(second_parent, first_parent, repo=repo):
        raise ctx.TaskDataError("被认领的 merge commit first parent 已含 task 分支实现")
    return first_parent


def _merge_tree_result(
    first: str, second: str, *, repo: ctx.RepoContext,
) -> tuple[str, set[str]]:
    """用 git merge-tree 重算 first+second 的自动合并结果，返回 (tree_oid, conflict_paths)。

    与 Git 合并语义一致：非冲突路径以自动合并为准，冲突路径需人工解决。
    调用方不得用 base..tip 差异冒充期望合并结果（重叠文件干净合并即反例）。
    """
    result = _git(
        ["merge-tree", "--write-tree", "--name-only", "-z", first, second],
        timeout=120, repo=repo,
    )
    fields = result.stdout.split("\0")
    tree = fields[0] if fields else ""
    if result.returncode not in {0, 1} or not re.fullmatch(r"[0-9a-f]{40,64}", tree):
        detail = result.stderr.strip()
        if result.returncode == 129 or "unknown option" in detail.lower():
            raise ctx.TaskDataError("内容门禁需要 Git >= 2.38（merge-tree --write-tree --name-only）")
        raise ctx.TaskDataError(
            "无法重算 Git 自动合并结果，不能校验 merge 内容"
            + (f"：{detail}" if detail else "")
        )
    try:
        end = fields.index("", 1)
    except ValueError:
        end = len(fields)
    return tree, {path for path in fields[1:end] if path}


def _validate_entry_snapshot(
    ref: str, *, repo: ctx.RepoContext, tree_entries: dict[str, tuple[str, str]] | None = None,
) -> None:
    from _id_scan import IdScanError, validate_snapshot_ids
    try:
        validate_snapshot_ids(repo.root, ref, tree_entries=tree_entries)
    except IdScanError as error:
        raise ctx.TaskDataError(f"合并条目编号校验失败：{error}") from error


def _validate_automated_merge_result(
    divergence: set[str],
    conflict_paths: set[str],
    main_touched: set[str],
) -> None:
    """提交前与认领共用的自动合并结果合法性校验。

    自动合并结果与实际结果的差异路径，减去冲突解决路径、再减去主干独立改写的
    成员路径（A06 授权取分支 tip），剩余才是未被 handoff/review 覆盖的非法偏离。
    两处共用同一规则，确保提交前已放行的合法 A06 结果在认领时得出一致结论，
    避免 --continue 提交后、写 integrated 前中断导致的恢复阻断。
    """
    unexpected = sorted(divergence - conflict_paths - main_touched)
    if unexpected:
        raise ctx.TaskDataError(
            "非冲突文件偏离 Git 自动合并结果"
            "（被认领的 merge commit 或暂存树内容与 Git 自动合并结果不一致）："
            + ", ".join(unexpected[:10])
            + "；这些内容未被 task handoff/review 覆盖，请恢复后再继续或拒绝认领。"
            "若需修复全量门禁暴露的缺陷，请先 git merge --abort，再用 "
            "`python3 .repo_template/scripts/task.py recovery reopen <tid> --owner-id <会话> --reason <原因>` 受控重开修复"
        )


def _validate_claimed_merge_commit(
    merge_sha: str,
    second_parent: str,
    *,
    repo: ctx.RepoContext,
    names: list[str] | None = None,
    member_tips: dict[str, str] | None = None,
) -> None:
    """认领既有 merge commit 前复验血缘、自动合并一致性、核心资产（防伪造 merge 绕过门禁）。

    根因修正：期望合并结果必须用 ``git merge-tree --write-tree`` 重算，而非
    ``base..tip`` 差异冒充。分支与主干重叠修改同一文件不同行时，Git 干净合并
    结果同时包含两侧改动（与 tip 不等），旧的逐路径 ``tip == merge`` 断言会误拒
    合法 clean merge，导致 --continue 重入与幂等清理不可重入（恢复阻断）。
    自动合并结果与实际结果的差异由共用验证器判定：冲突解决路径与主干独立
    改写的成员路径（A06 取分支 tip）均显式放行，叠加核心资产（成员核心资产
    必须等于已验证 tip）校验。
    """
    first_parent = _validate_merge_lineage(merge_sha, second_parent, repo=repo)
    auto_tree_oid, conflict_paths = _merge_tree_result(first_parent, second_parent, repo=repo)
    auto_entries = git_tree_entries(auto_tree_oid, repo=repo)
    merge_entries = git_tree_entries(merge_sha, repo=repo)
    divergence = {
        path for path in set(auto_entries) | set(merge_entries)
        if auto_entries.get(path) != merge_entries.get(path)
    }
    resolved_names = list(names) if names else []
    tips = dict(member_tips) if member_tips else {}
    main_touched: set[str] = set()
    if resolved_names:
        mb = _git(["merge-base", first_parent, second_parent], repo=repo)
        if mb.returncode != 0 or not mb.stdout.strip():
            raise ctx.TaskDataError("无法解析被认领 merge commit 的 merge-base")
        main_touched = set(_member_paths_changed_between(
            mb.stdout.strip(), first_parent, resolved_names, repo=repo
        ))
    _validate_automated_merge_result(divergence, conflict_paths, main_touched)
    if resolved_names:
        _validate_main_touched_from_tip(
            main_touched - conflict_paths, resolved_names, tips, merge_entries, repo=repo
        )
        _validate_member_core_from_tips(merge_entries, resolved_names, tips, repo=repo)
    _validate_entry_snapshot(merge_sha, repo=repo, tree_entries=merge_entries)
    LOGGER.debug(
        "claimed merge validated: merge=%s first=%s second=%s conflicts=%d",
        merge_sha[:12], first_parent[:12], second_parent[:12], len(conflict_paths),
    )


def _merge_head(*, repo: ctx.RepoContext) -> str:
    try:
        merge_head_file = ctx.require_git_private_dir(repo.root) / "MERGE_HEAD"
        if merge_head_file.is_file():
            raw = merge_head_file.read_text(encoding="utf-8", errors="strict").splitlines()
            if raw and _HEX_OID_RE.fullmatch(raw[0].strip()):
                return raw[0].strip()
    except (ctx.TaskDataError, OSError, UnicodeError):
        pass
    result = _git(["rev-parse", "MERGE_HEAD"], repo=repo)
    if result.returncode != 0 or not result.stdout.strip():
        raise ctx.TaskDataError("当前无进行中的 merge")
    return result.stdout.strip()


def _integration_lock_path(repo) -> Path:
    try:
        git_dir = ctx.require_git_private_dir(repo.root)
    except ctx.TaskDataError as error:
        raise ctx.TaskDataError("无法解析 git 目录") from error
    return git_dir / "repo-task" / "integrate.lock"


def _repo_from_decorator(args, kwargs):
    repo = kwargs.get("repo")
    if repo is None and args:
        repo = getattr(args[0], "repo", None)
    if repo is None:
        raise ctx.TaskDataError("命令必须显式携带 repo 上下文")
    return repo


def _chain_locked(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            lock_path = _integration_lock_path(_repo_from_decorator(args, kwargs))
        except ctx.TaskDataError as error:
            sys.exit(str(error))
        with file_lock(lock_path):
            return func(*args, **kwargs)
    return wrapper


INTEGRATE_VERIFY_TIMEOUT = 1800


def _integrate_gate_receipt_path(repo: ctx.RepoContext) -> Path:
    return _integration_lock_path(repo).parent / "integrate_gate.json"


def _cmd_sha(cmd_text: str) -> str:
    return hashlib.sha256(cmd_text.encode("utf-8")).hexdigest()


def _load_policy_from_tree(tree_or_commit: str, *, repo: ctx.RepoContext) -> dict[str, str]:
    """从目标 tree/commit 读取 docs/blueprint/testing.md，彻底杜绝未暂存工作区篡改门禁策略（#5）。"""
    from .validation import ValidationError, parse_policy

    show_res = _git(["show", f"{tree_or_commit}:docs/blueprint/testing.md"], repo=repo)
    if show_res.returncode != 0:
        raise ctx.TaskDataError(
            f"目标快照 {tree_or_commit[:12]} 缺 docs/blueprint/testing.md，无法解析验证策略"
        )
    try:
        return parse_policy(show_res.stdout)
    except ValidationError as error:
        raise ctx.TaskDataError(str(error)) from error


def _require_worktree_matches_staged_tree(*, repo: ctx.RepoContext) -> None:
    """要求主仓工作区与暂存区完全一致且无非忽略未跟踪文件，确保验证与提交执行同一快照（#4）。"""
    diff_res = _git(["diff", "--name-only", "-z", "--"], repo=repo)
    if diff_res.returncode != 0:
        raise ctx.TaskDataError(f"无法检查工作区未暂存改动：{diff_res.stderr.strip()}")
    unstaged = [p for p in diff_res.stdout.split("\0") if p]
    if unstaged:
        raise ctx.TaskDataError(
            f"工作区存在未暂存改动（{', '.join(unstaged[:5])}），与待提交 staged tree 不一致；"
            "请先 git add 或还原工作区后再运行 integrate --verify"
        )
    untracked_res = _git(["ls-files", "--others", "--exclude-standard", "-z"], repo=repo)
    if untracked_res.returncode != 0:
        raise ctx.TaskDataError(f"无法检查未跟踪文件：{untracked_res.stderr.strip()}")
    untracked = [p for p in untracked_res.stdout.split("\0") if p]
    if untracked:
        raise ctx.TaskDataError(
            f"工作区存在未跟踪文件（{', '.join(untracked[:5])}），可能干扰全量回归验证结果；"
            "请移入 .scratch/ 或清理后再运行 integrate --verify"
        )


def _resolve_pending_merge_scope(
    args, *, repo: ctx.RepoContext,
) -> tuple[str, list[str], dict[str, str]]:
    """统一解析进行中 merge 的单体或链式成员边界与已验证 tips（--verify 与 --continue 同源）。"""
    tid = args.tid
    if not tid or not ctx.TID_RE.fullmatch(tid):
        raise ctx.TaskDataError(f"tid 非法：{tid!r}")
    tail_branch, expected_head = _resolve_integrate_branch(tid, repo=repo)
    if not _merge_in_progress(repo=repo):
        raise ctx.TaskDataError("当前无 pending merge；先执行 `task.py integrate <tid>` 准备合并")
    conflicts = _conflicted_paths(repo=repo)
    if conflicts:
        raise ctx.TaskDataError(f"仍有未解决冲突：{', '.join(conflicts[:5])}；先解决并 git add")
    if _merge_head(repo=repo) != expected_head:
        raise ctx.TaskDataError("MERGE_HEAD 与目标分支 tip 不符")
    chain = _collect_chain(tid, base_ref="HEAD", require_base_merged=False, repo=repo)
    if len(chain) > 1:
        members = _preflight_chain(tid, continue_merge=True, repo=repo)
        tail = members[-1]
        if getattr(args, "attempt", None) is not None and args.attempt != tail["attempt"]:
            raise ctx.TaskDataError(
                f"链尾 {tid} 当前 attempt={tail['attempt']}，与 --attempt {args.attempt} 不符"
            )
        if getattr(args, "execution_id", None) and args.execution_id != tail["execution_id"]:
            raise ctx.TaskDataError(
                f"链尾 {tid} 当前 execution_id={tail['execution_id']!r}，与指定不符"
            )
        names = [member["branch"] for member in members]
        member_tips = {member["branch"]: member["sha"] for member in members}
        return tail["sha"], names, member_tips
    attempt, execution_id = resolve_identity(
        tid, getattr(args, "attempt", None), getattr(args, "execution_id", None), repo=repo
    )
    _require_execution_gate(tid, attempt, execution_id, allow_integrated=True, repo=repo)
    _verify_exact_handoff(tid, attempt, execution_id, repo=repo)
    registered = _registered_for_branch(tail_branch, repo=repo)
    if registered:
        raise ctx.TaskDataError(
            f"分支 {tail_branch!r} 仍登记 worktree：{', '.join(registered)}；先 run-close --result done"
        )
    return expected_head, [tail_branch], {tail_branch: expected_head}


@_chain_locked
@control_locked
def _prepare_verify_snapshot(args) -> dict:
    """短持锁阶段：校验 pending merge 与可合并树合法性、废止旧凭证、按 staged tree 读取策略并锁定验证快照。

    与 --continue 共用 _validate_merge_staged_scope：任何偏离自动合并树或违反核心资产规则的
    暂存树在 --verify 执行前即拒绝，绝不浪费全量门禁时间或为不可合并树签发 PASS 凭证（Issue #114）。
    """
    repo = args.repo
    require_primary_worktree(repo=repo)
    expected_head, names, member_tips = _resolve_pending_merge_scope(args, repo=repo)
    # 新验证开始前立即废止旧凭证（#8）
    _integrate_gate_receipt_path(repo).unlink(missing_ok=True)
    _require_worktree_matches_staged_tree(repo=repo)
    head_sha = _get_head(repo=repo)
    tree_oid = _validate_merge_staged_scope(
        expected_head, names, member_tips=member_tips, repo=repo
    )
    policy = _load_policy_from_tree(tree_oid, repo=repo)
    return {
        "tid": args.tid,
        "head": head_sha,
        "merge_head": expected_head,
        "tree": tree_oid,
        "cmd_text": policy["full_gate_cmd"],
        "cmd_sha": _cmd_sha(policy["full_gate_cmd"]),
    }


@_chain_locked
@control_locked
def _finalize_verify_receipt(args, snapshot: dict) -> None:
    """短持锁阶段：子进程完成后复验快照未被并发修改，再原子写入凭证与持久审计日志。"""
    from .documents import atomic_write_text

    repo = args.repo
    if not _merge_in_progress(repo=repo):
        raise ctx.TaskDataError("full_gate_cmd 执行期间 pending merge 已消失；拒绝写入凭证")
    if _get_head(repo=repo) != snapshot["head"] or _merge_head(repo=repo) != snapshot["merge_head"]:
        raise ctx.TaskDataError("full_gate_cmd 执行期间 HEAD 或 MERGE_HEAD 发生变化；请重跑 integrate --verify")
    tree_after = _git(["write-tree"], repo=repo)
    if tree_after.returncode != 0 or tree_after.stdout.strip() != snapshot["tree"]:
        raise ctx.TaskDataError("full_gate_cmd 执行期间暂存树发生变化；请检查后重跑 integrate --verify")
    _require_worktree_matches_staged_tree(repo=repo)
    policy_after = _load_policy_from_tree(snapshot["tree"], repo=repo)
    if _cmd_sha(policy_after["full_gate_cmd"]) != snapshot["cmd_sha"]:
        raise ctx.TaskDataError("full_gate_cmd 策略在验证期间发生变化；请重跑 integrate --verify")
    payload = {
        "tid": snapshot["tid"],
        "head": snapshot["head"],
        "merge_head": snapshot["merge_head"],
        "tree": snapshot["tree"],
        "cmd_sha": snapshot["cmd_sha"],
        "kind": "verified",
        "ts": ctx.now_iso(),
    }
    atomic_write_text(_integrate_gate_receipt_path(repo), json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    append_audit(
        "integrate_verify",
        tid=snapshot["tid"],
        fr=snapshot["head"][:12],
        to=snapshot["merge_head"][:12],
        reason=f"tree={snapshot['tree'][:12]}",
        repo=repo,
    )
    print(f"integrate --verify PASS {snapshot['tid']} tree={snapshot['tree'][:12]}")


def _run_integrate_verify(args) -> None:
    """两段锁外验证流程：锁内锁定快照 → 锁外隔离执行 full_gate_cmd（防死锁+超时）→ 锁内复验落盘（#4/#5/#6/#8）。"""
    repo = args.repo
    snapshot = _prepare_verify_snapshot(args)
    cmd_text = snapshot["cmd_text"]
    if cmd_text:
        try:
            res = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", cmd_text],
                cwd=repo.root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=INTEGRATE_VERIFY_TIMEOUT,
                env=validation_environment(repo.root, common_dir=repo.common_dir),
            )
        except subprocess.TimeoutExpired as error:
            _integrate_gate_receipt_path(repo).unlink(missing_ok=True)
            raise ctx.TaskDataError(
                f"integrate --verify 超时（>{INTEGRATE_VERIFY_TIMEOUT}s）；已废止验证凭证"
            ) from error
        except BaseException:
            _integrate_gate_receipt_path(repo).unlink(missing_ok=True)
            raise
        if res.returncode != 0:
            _integrate_gate_receipt_path(repo).unlink(missing_ok=True)
            tail = (res.stdout + "\n" + res.stderr).strip()[-1500:]
            raise ctx.TaskDataError(
                f"integrate --verify 失败（full_gate_cmd exit={res.returncode}）：\n{tail}\n"
                "提示：若为真实缺陷，请勿在合并暂存区修改非冲突文件；先执行 `git merge --abort`，"
                "再运行 `python3 .repo_template/scripts/task.py recovery reopen <tid> --owner-id <会话> --reason <原因>` "
                "受控重开修复（链前驱修复后可用 `--onto <新基线>` 重放后继成员）"
            )
    _finalize_verify_receipt(args, snapshot)


def _require_integrate_gate_receipt(
    tid: str,
    expected_head: str,
    validated_tree: str,
    *,
    skip_gate: bool,
    skip_reason: str,
    repo: ctx.RepoContext,
) -> None:
    """commit 前从待提交 staged tree 读取策略并核验完整凭证；--skip-gate 强制落持久审计（#5/#8/#9）。"""
    policy = _load_policy_from_tree(validated_tree, repo=repo)
    cmd_text = policy["full_gate_cmd"]
    if not cmd_text:
        return
    head_sha = _get_head(repo=repo)
    cmd_sha = _cmd_sha(cmd_text)
    if skip_gate:
        reason_clean = skip_reason.strip()
        if not reason_clean:
            raise ctx.TaskDataError("使用 --skip-gate 必须提供非空 --reason（须经用户明确批准）")
        append_audit(
            "integrate_skip_gate",
            tid=tid,
            fr=head_sha[:12],
            to=expected_head[:12],
            reason=f"tree={validated_tree[:12]} {reason_clean}",
            repo=repo,
        )
        print(
            f"WARNING: 已按用户显式豁免跳过 full_gate_cmd 并写入审计（tid={tid}, reason={reason_clean}）",
            file=sys.stderr,
        )
        return
    receipt_path = _integrate_gate_receipt_path(repo)
    if not receipt_path.is_file():
        raise ctx.TaskDataError(
            "合并前全量回归门禁尚未通过（缺少 full_gate_cmd 验证凭证）；"
            f"先运行 `python3 .repo_template/scripts/task.py integrate {tid} --verify`，"
            "或在用户明确批准后传 `--continue --skip-gate --reason <理由>`"
        )
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ctx.TaskDataError(f"full_gate_cmd 验证凭证损坏：{error}；请重跑 integrate {tid} --verify") from error
    if (
        not isinstance(receipt, dict)
        or receipt.get("tid") != tid
        or receipt.get("head") != head_sha
        or receipt.get("merge_head") != expected_head
        or receipt.get("tree") != validated_tree
        or receipt.get("cmd_sha") != cmd_sha
        or receipt.get("kind") != "verified"
    ):
        raise ctx.TaskDataError(
            "full_gate_cmd 验证凭证与当前合并身份（tid/HEAD/MERGE_HEAD/staged tree/门禁命令）不匹配；"
            f"请重跑 `python3 .repo_template/scripts/task.py integrate {tid} --verify`"
        )


def _normalize_spec_checkboxes(text: str) -> str:
    return re.sub(r"^(\s*-\s*)\[[xX]\]", r"\1[ ]", text, flags=re.MULTILINE)


def _is_pure_todo_to_done_member_conflict(
    branch: str, names: list[str], path: str, *, repo: ctx.RepoContext,
) -> bool:
    """三方比较判断 merge 冲突是否仅源于「主干保留 todo 初态，分支合法演进为 done 终态」（A06）。

    保护规则：
    1. 存在任何未知 front matter 字段时拒绝自动消解；
    2. 定义字段（tid, slug, title, depends_on, conflicts_with）在主干与分支必须完全相等；
    3. review_level 仅允许相等，或分支经 CLI 记录 single -> full（note 含升级证据且主干未相对 merge-base 改写）；
    4. review_limit / verify_limit 仅允许相等，或分支经 CLI 记录调大（note 含 budget 证据且主干未相对 merge-base 改写）；
    5. 主干 note 若非空，必须是分支 note 的精确值或 `; ` 前缀；且主干未相对 merge-base 独立改写 note；
    6. progress.md 正文：若 merge-base 存在该文件，主干正文必须等于 merge-base 正文（无主干独立正文修改）；
       若 merge-base 不存在该文件（分叉后主干新建），主干非占位正文行必须全部保留在分支正文中。

    第 3、4 条只确认上限变化带有 CLI 留下的记录，是一致性检查，不是授权证明；
    「用户批准后调大上限」是调用方必须遵守的流程约束，代码不核验批准来源。
    merge-base 命令失败、或 merge-base 处文件存在但读取/解析失败时返回 False（fail-closed）。
    """
    matched_name = next(
        (name for name in names if path.startswith(f"docs/tasks/{name}/")),
        None,
    )
    if matched_name is None:
        return False
    rel = path[len(f"docs/tasks/{matched_name}/"):]
    if rel not in (ctx.PROGRESS_FILE, "task.md"):
        return False
    progress_path = f"docs/tasks/{matched_name}/{ctx.PROGRESS_FILE}"
    try:
        head_fm, head_body = parse_front_matter_text(
            git_text_at_ref("HEAD", progress_path, repo=repo), source=f"HEAD:{progress_path}"
        )
        branch_fm, branch_body = parse_front_matter_text(
            git_text_at_ref(branch, progress_path, repo=repo), source=f"{branch}:{progress_path}"
        )
    except ctx.TaskDataError:
        return False
    if head_fm.get("status") != "todo" or branch_fm.get("status") not in ctx.TERMINAL_STATUSES:
        return False
    if (set(head_fm.keys()) | set(branch_fm.keys())) - set(ctx.FRONT_MATTER_KEYS):
        return False
    if any(head_fm.get(key, "") != "" for key in ("branch", "worktree", "diff_anchor", "spec_source_sha")):
        return False
    if any(
        head_fm.get(key, "") != branch_fm.get(key, "")
        for key in ("tid", "slug", "title", "kind", "created_at", "depends_on", "conflicts_with")
    ):
        return False

    base_fm = None
    base_body = None
    mb = _git(["merge-base", "HEAD", branch], repo=repo)
    if mb.returncode != 0 or not mb.stdout.strip():
        return False
    mb_sha = mb.stdout.strip()
    base_listing = _git(
        ["ls-tree", "-z", "--name-only", "--end-of-options", mb_sha, "--", progress_path],
        repo=repo,
    )
    if base_listing.returncode != 0:
        return False
    if base_listing.stdout.strip("\0"):
        try:
            base_fm, base_body = parse_front_matter_text(
                git_text_at_ref(mb_sha, progress_path, repo=repo), source=f"{mb_sha}:{progress_path}"
            )
        except ctx.TaskDataError:
            return False

    head_spec = head_fm.get("spec", "")
    branch_spec = branch_fm.get("spec", "")
    if head_spec != branch_spec:
        if not (base_fm is not None and head_spec == base_fm.get("spec", "")):
            return False

    branch_note = branch_fm.get("note", "")
    head_level = head_fm.get("review_level", "full")
    branch_level = branch_fm.get("review_level", "full")
    if branch_level != head_level:
        if not (
            head_level == "single"
            and branch_level == "full"
            and "review single -> full:" in branch_note
            and (base_fm is None or head_level == base_fm.get("review_level", "full"))
        ):
            return False

    for limit_field in ("review_limit", "verify_limit"):
        head_lim = str(head_fm.get(limit_field, "5"))
        branch_lim = str(branch_fm.get(limit_field, "5"))
        if branch_lim != head_lim:
            if not (head_lim.isdigit() and branch_lim.isdigit()):
                return False
            if not (
                int(branch_lim) > int(head_lim)
                and f"{limit_field}: {head_lim}->{branch_lim}" in branch_note
                and (base_fm is None or head_lim == str(base_fm.get(limit_field, "5")))
            ):
                return False

    head_note = head_fm.get("note", "")
    if head_note and not (branch_note == head_note or branch_note.startswith(head_note + "; ")):
        return False
    if base_fm is not None and head_note != base_fm.get("note", ""):
        if not (branch_note == head_note or branch_note.startswith(head_note + "; ")):
            return False

    if rel == ctx.PROGRESS_FILE:
        if base_body is not None:
            return head_body == base_body or head_body == branch_body
        branch_lines = {line.strip() for line in branch_body.splitlines() if line.strip()}
        for raw_line in head_body.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped == "无" or "待执行时填写" in stripped:
                continue
            if stripped not in branch_lines:
                return False
        return True

    try:
        head_spec = git_text_at_ref("HEAD", path, repo=repo)
        branch_spec = git_text_at_ref(branch, path, repo=repo)
    except ctx.TaskDataError:
        return False
    return _normalize_spec_checkboxes(head_spec) == _normalize_spec_checkboxes(branch_spec)


def _member_paths_changed_between(
    base_ref: str, head_ref: str, names: list[str], *, repo: ctx.RepoContext,
) -> list[str]:
    """返回 head_ref 相对 base_ref 在成员 task 目录下新增或修改的路径（fail-closed）。

    git diff 失败一律抛 TaskDataError，绝不返回空集合让调用方误判「主干无改写」。
    """
    prefixes = [f"docs/tasks/{name}" for name in names]
    diff = _git(
        ["diff", "--name-only", "-z", base_ref, head_ref, "--", *prefixes], repo=repo
    )
    if diff.returncode != 0:
        raise ctx.TaskDataError(
            f"无法比较 {base_ref[:12]}..{head_ref[:12]} 的成员目录变更：{diff.stderr.strip()}"
        )
    return [p for p in diff.stdout.split("\0") if p]


def _main_touched_member_paths(
    branch: str, names: list[str], *, repo: ctx.RepoContext,
    main_ref: str = "HEAD",
    merge_base_sha: str | None = None,
) -> list[str]:
    """返回主干 main_ref 相对 merge-base(main_ref, branch) 在成员 task 目录下新增或修改的路径。"""
    if merge_base_sha is None:
        mb = _git(["merge-base", main_ref, branch], repo=repo)
        if mb.returncode != 0 or not mb.stdout.strip():
            raise ctx.TaskDataError("无法解析 merge-base，不能判定主干独立改写")
        merge_base_sha = mb.stdout.strip()
    if main_ref == "HEAD" and merge_base_sha == _get_head(repo=repo):
        return []
    return _member_paths_changed_between(merge_base_sha, main_ref, names, repo=repo)


def _owner_of_member_path(path: str, names: list[str]) -> str | None:
    return next((name for name in names if path.startswith(f"docs/tasks/{name}/")), None)


def _main_rewrite_command(path: str, ref: str, *, repo: ctx.RepoContext) -> str:
    """生成「取分支 tip 内容」的可执行命令：分支有该路径则 checkout，否则删除主干新增项。"""
    exists = _git(["cat-file", "-e", f"{ref}:{path}"], repo=repo).returncode == 0
    if exists:
        return f"git checkout {shlex.quote(ref)} -- {shlex.quote(path)}"
    return f"git rm -f -- {shlex.quote(path)}"


def _resolve_todo_member_conflicts(
    branch: str, names: list[str], conflicts: list[str], *, repo: ctx.RepoContext,
) -> tuple[list[str], list[str]]:
    """收敛成员 task 目录内 todo -> done 伪冲突，返回 (原生冲突, 主干独立改写待确认路径)。

    原生冲突：Git 仍标记 unmerged、需人工解决行级冲突的路径。
    主干独立改写：主干 HEAD 相对 merge-base 改写了成员目录但 Git 可干净合并（无 unmerged
    条目），A06 保护规则不允许自动取分支内容，须人工确认后显式取成员 tip（L219）。
    """
    for path in conflicts:
        if not _is_pure_todo_to_done_member_conflict(branch, names, path, repo=repo):
            continue
        checkout = _git(["checkout", "--theirs", "--", path], repo=repo)
        if checkout.returncode == 0:
            _git(["add", "--", path], repo=repo)
    native = set(_conflicted_paths(repo=repo)) if conflicts else set()
    main_rewrites = []
    for path in _main_touched_member_paths(branch, names, repo=repo):
        if path in native:
            continue
        if _is_pure_todo_to_done_member_conflict(branch, names, path, repo=repo):
            checkout = _git(["checkout", "--theirs", "--", path], repo=repo)
            if checkout.returncode == 0:
                _git(["add", "--", path], repo=repo)
        else:
            main_rewrites.append(path)
    return sorted(native), sorted(main_rewrites)


def _prepare_native_merge(
    branch: str, message: str, names: list[str], *, repo: ctx.RepoContext,
) -> None:
    try:
        _expected_auto_merge(branch, repo=repo)
    except ctx.TaskDataError as error:
        sys.exit(f"merge 尚未开始：{error}")
    # 新一轮准备合并前废止任何旧凭证，防跨合并复用（#8）
    _integrate_gate_receipt_path(repo).unlink(missing_ok=True)
    result = _git(
        ["merge", "--no-ff", "--no-commit", "-m", message, branch], timeout=120, repo=repo
    )
    initial_conflicts = _conflicted_paths(repo=repo)
    if result.returncode != 0 and not initial_conflicts:
        if _merge_in_progress(repo=repo):
            sys.exit(f"merge 未完成：{result.stderr.strip()}；修复后 --continue，或 git merge --abort")
        sys.exit(f"merge 失败：{result.stderr.strip()}")
    try:
        native, main_rewrites = _resolve_todo_member_conflicts(
            branch, names, initial_conflicts, repo=repo
        )
    except ctx.TaskDataError as error:
        sys.exit(f"无法判定主干独立改写：{error}")
    if native:
        print(f"merge 原生冲突，共 {len(native)} 个文件：", file=sys.stderr)
        for path in native:
            print(f"  {path}", file=sys.stderr)
        sys.exit("解决冲突并 git add 后运行项目验证；通过后重跑 --continue，或 git merge --abort")
    if main_rewrites:
        print(
            "主干在成员 task 目录内有独立改写（Git 已自动合并，但内容未经 review 授权）：",
            file=sys.stderr,
        )
        for path in main_rewrites:
            owner = _owner_of_member_path(path, names)
            print(
                f"  {_main_rewrite_command(path, owner or branch, repo=repo)}",
                file=sys.stderr,
            )
        sys.exit(
            "确认取分支实现内容后逐条执行上述命令，再运行项目验证；"
            "通过后重跑 --continue，或 git merge --abort"
        )
    print("合并结果已准备但尚未 commit。请运行合并后验证：通过后重跑 --continue；失败则 git merge --abort。")


def _expected_auto_merge(
    expected_head: str, *, repo: ctx.RepoContext,
) -> tuple[str, set[str]]:
    """Recompute Git's merge result without touching the current index.

    merge-tree returns the synthetic tree first.  With --name-only -z, paths
    between that tree id and the first empty field are the original conflicts.
    """
    return _merge_tree_result("HEAD", expected_head, repo=repo)


def _validate_core_assets(
    head_entries: dict[str, tuple[str, str]],
    after_entries: dict[str, tuple[str, str]],
    names: list[str],
    tips: dict[str, str],
    *, repo: ctx.RepoContext,
    blob_reader=None,
    tip_trees: dict[str, dict[str, tuple[str, str]]] | None = None,
) -> None:
    """核心资产门禁两层严格保护（方案第 212 行），供进行中 merge 提交前校验：
    第一层：非成员核心资产相对 before 必须完全不变（worktree 纯新增合法 draft 除外）；
    第二层：成员核心资产必须等于该成员已验证实现 tip 中的相应条目，缺失也视为条目差异。

    注意：第一层要求 owner 集合完整。链恢复时部分成员分支已清理，owner 不完整，
    认领路径不得用第一层误报合法合并（改用 _validate_member_core_from_tips 只做第二层）。
    """
    validate_task_core_asset_changes(
        head_entries, after_entries, set(names), blob_reader=blob_reader
    )
    if tip_trees is not None:
        _validate_member_core_from_tips(after_entries, names, tips, repo=repo, tip_trees=tip_trees)
    else:
        _validate_member_core_from_tips(after_entries, names, tips, repo=repo)


def _validate_member_core_from_tips(
    after_entries: dict[str, tuple[str, str]],
    names: list[str],
    tips: dict[str, str],
    *, repo: ctx.RepoContext,
    tip_trees: dict[str, dict[str, tuple[str, str]]] | None = None,
) -> None:
    """核心资产第二层（成员核心资产必须等于已验证 tip），预检与认领共用。

    链恢复时部分成员分支已清理，owner 集合不完整，第一层（非成员不变）会把
    已清理成员的合法核心资产误报为「夹带」。篡改拦截由自动合并一致性承担
    （非冲突路径必须等于 merge-tree 重算结果），认领路径单独调用本层。
    """
    cache = tip_trees if tip_trees is not None else {}
    for name in names:
        tip_sha = tips.get(name)
        if not tip_sha:
            continue
        member_tip_entries = cache.get(tip_sha)
        if member_tip_entries is None:
            member_tip_entries = cache[tip_sha] = git_tree_entries(tip_sha, repo=repo)
        prefix = f"docs/tasks/{name}/"
        core_paths = {
            p for p in set(member_tip_entries) | set(after_entries)
            if p.startswith(prefix) and is_task_core_asset_name(p.split("/")[-1])
        }
        for p in sorted(core_paths):
            if member_tip_entries.get(p) != after_entries.get(p):
                raise ctx.TaskDataError(
                    f"成员 {name} 核心资产与已验证实现 tip 不一致：{p}；"
                    "成员核心资产只能在所属实现提交中变更，不得在 merge 期间修改或覆盖"
                )


def _validate_main_touched_from_tip(
    main_touched: set[str],
    names: list[str],
    tips: dict[str, str],
    after_entries: dict[str, tuple[str, str]],
    *, repo: ctx.RepoContext,
    tip_trees: dict[str, dict[str, tuple[str, str]]] | None = None,
) -> None:
    """A06：主干独立改写的成员路径必须取成员已验证实现 tip 的内容（L219）。"""
    if not main_touched:
        return
    cache = tip_trees if tip_trees is not None else {}
    for path in sorted(main_touched):
        owner = _owner_of_member_path(path, names)
        if owner is None:
            continue
        tip_sha = tips.get(owner)
        if not tip_sha:
            expected = None
        else:
            owner_tree = cache.get(tip_sha)
            if owner_tree is None:
                owner_tree = cache[tip_sha] = git_tree_entries(tip_sha, repo=repo)
            expected = owner_tree.get(path)
        if after_entries.get(path) != expected:
            raise ctx.TaskDataError(
                f"主干独立改写成员路径 {path} 未取分支实现内容；"
                f"执行 `{_main_rewrite_command(path, owner, repo=repo)}` 后重跑 --continue"
            )


def _validate_merge_staged_scope(
    expected_head: str,
    names: list[str],
    *,
    member_tips: dict[str, str] | None = None,
    repo: ctx.RepoContext,
) -> str:
    """校验进行中 merge 的 staged 范围/内容/核心资产，返回已校验的 staged tree oid。"""
    merge_base = _git(["merge-base", "HEAD", expected_head], repo=repo)
    if merge_base.returncode != 0 or not merge_base.stdout.strip():
        raise ctx.TaskDataError("无法解析 merge-base，不能校验 staged 范围")
    merge_base_sha = merge_base.stdout.strip()
    # Only paths changed by the task side are allowed. A direct HEAD..tail diff
    # would also include main-only changes and make the whitelist too broad.
    expected_result = _git([
        "diff", "--no-renames", "--name-only", "-z", merge_base_sha, expected_head,
    ], repo=repo)
    staged_result = _git(
        ["diff", "--no-renames", "--cached", "--name-only", "-z"], repo=repo
    )
    if expected_result.returncode != 0 or staged_result.returncode != 0:
        raise ctx.TaskDataError("无法校验 merge staged 范围")
    member_prefixes = tuple(f"docs/tasks/{name}/" for name in names)
    expected = {path for path in expected_result.stdout.split("\0") if path}
    staged = {path for path in staged_result.stdout.split("\0") if path}
    unexpected = sorted(
        path for path in staged - expected if not path.startswith(member_prefixes)
    )
    if unexpected:
        raise ctx.TaskDataError(
            "merge staged 范围含无关路径：" + ", ".join(unexpected[:10])
            + "；移出暂存区后再继续"
        )

    auto_tree, conflict_paths = _expected_auto_merge(expected_head, repo=repo)
    current_tree = _git(["write-tree"], repo=repo)
    if current_tree.returncode != 0 or not current_tree.stdout.strip():
        raise ctx.TaskDataError("无法读取当前 staged tree，不能校验 merge 内容")
    current_tree_oid = current_tree.stdout.strip()
    if auto_tree == current_tree_oid:
        changed: set[str] = set()
    else:
        changed_result = _git([
            "diff", "--no-renames", "--name-only", "-z", auto_tree, current_tree_oid,
        ], repo=repo)
        if changed_result.returncode != 0:
            raise ctx.TaskDataError("无法比较 staged tree 与 Git 自动合并结果")
        changed = {path for path in changed_result.stdout.split("\0") if path}
    main_touched = set(
        _main_touched_member_paths(
            expected_head, names, repo=repo, merge_base_sha=merge_base_sha,
        )
    )
    _validate_automated_merge_result(changed, conflict_paths, main_touched)

    head_entries = git_tree_entries("HEAD", repo=repo)
    staged_entries = git_tree_entries(current_tree_oid, repo=repo)
    tips = member_tips or {name: expected_head for name in names}
    tip_trees: dict[str, dict[str, tuple[str, str]]] = {}
    # 原生冲突路径（Git merge-tree 报告）由核心资产第二层把关；仅对「Git 可干净合并
    # 却被主干独立改写」的成员路径要求显式取分支 tip，并给出可执行修复命令（L219）。
    _validate_main_touched_from_tip(
        main_touched - conflict_paths, names, tips, staged_entries, repo=repo, tip_trees=tip_trees,
    )
    _validate_core_assets(
        head_entries,
        staged_entries,
        names,
        tips,
        repo=repo,
        blob_reader=lambda path, _oid: git_text_at_ref(current_tree_oid, path, repo=repo),
        tip_trees=tip_trees,
    )
    _validate_entry_snapshot(current_tree_oid, repo=repo, tree_entries=staged_entries)
    return current_tree_oid


def _commit_native_merge(
    expected_head: str,
    subject_prefix: str,
    names: list[str],
    *,
    tid: str = "",
    skip_gate: bool = False,
    skip_reason: str = "",
    member_tips: dict[str, str] | None = None,
    repo: ctx.RepoContext,
) -> str:
    if _merge_in_progress(repo=repo):
        conflicts = _conflicted_paths(repo=repo)
        if conflicts:
            raise ctx.TaskDataError(f"仍有未解决冲突：{', '.join(conflicts[:5])}")
        if _merge_head(repo=repo) != expected_head:
            raise ctx.TaskDataError("MERGE_HEAD 与目标分支 tip 不符")
        validated_tree = _validate_merge_staged_scope(
            expected_head, names, member_tips=member_tips, repo=repo
        )
        _require_integrate_gate_receipt(
            tid or subject_prefix,
            expected_head,
            validated_tree,
            skip_gate=skip_gate,
            skip_reason=skip_reason,
            repo=repo,
        )
        result = _git(["commit", "--no-edit"], timeout=120, repo=repo)
        if result.returncode != 0:
            raise ctx.TaskDataError(f"merge commit 失败：{result.stderr.strip()}")
        _integrate_gate_receipt_path(repo).unlink(missing_ok=True)
        new_head = _get_head(repo=repo)
        landed = _git(["rev-parse", f"{new_head}^{{tree}}"], repo=repo)
        if landed.returncode != 0 or not landed.stdout.strip():
            raise ctx.TaskDataError("无法读取落盘 merge commit 的 tree，不能复验已校验内容")
        if landed.stdout.strip() != validated_tree:
            raise ctx.TaskDataError(
                "merge commit 落盘 tree 与已校验 staged tree 不一致"
                "（疑似 pre-commit hook 改写已校验内容）；拒绝认领，请检查 hook 后重做 merge"
            )
        return new_head
    existing = _find_merge_commit(expected_head, subject_prefix, repo=repo)
    if existing is None:
        raise ctx.TaskDataError("当前无对应 pending merge 或已完成 merge commit；无法安全继续")
    _validate_claimed_merge_commit(
        existing, expected_head, names=names, member_tips=member_tips, repo=repo
    )
    return existing


def _list_integrate_candidates(repo) -> None:
    ready: dict[str, list[dict]] = {}
    for branch in _local_task_branches(repo=repo):
        if not has_unmerged_commits(branch, repo=repo):
            continue
        match = ctx.TASK_BRANCH_RE.fullmatch(branch)
        if not match:
            continue
        try:
            members = _preflight_chain(match.group(1), continue_merge=False, repo=repo)
        except ctx.TaskDataError:
            continue
        ready[branch] = members
    covered_ancestors = {
        member["branch"]
        for members in ready.values()
        for member in members[:-1]
    }
    tails = [
        (branch, members)
        for branch, members in ready.items()
        if branch not in covered_ancestors
    ]
    if not tails:
        print("没有待合并的 task 分支")
        return
    print("待合并单体/链尾（需用户明确授权；脚本不自动 merge）：")
    for branch, members in tails:
        if len(members) > 1:
            chain_desc = " -> ".join(member["branch"] for member in members)
            print(f"- {branch}（链：{chain_desc}）")
        else:
            print(f"- {branch}")


def _integrate_single(
    args, repo: ctx.RepoContext, *, cache: CommitSnapshotCache | None = None,
) -> None:
    try:
        attempt, execution_id = resolve_identity(
            args.tid, args.attempt, args.execution_id, repo=repo
        )
        record, _ = _require_execution_gate(
            args.tid, attempt, execution_id, allow_integrated=True, repo=repo
        )
        if record["state"] == "integrated" and not _task_branch_names(args.tid, repo=repo):
            print(f"{args.tid} 已 integrated，分支已清理（幂等）")
            return
        branch, sha = _resolve_integrate_branch(args.tid, repo=repo, cache=cache)
        _verify_exact_handoff(args.tid, attempt, execution_id, repo=repo)
        registered = _registered_for_branch(branch, repo=repo)
        if registered:
            raise ctx.TaskDataError(
                f"分支 {branch!r} 仍登记 worktree：{', '.join(registered)}；先 run-close --result done"
            )
    except ctx.TaskDataError as error:
        sys.exit(str(error))
    subject = f"merge({args.tid}):"
    already_merged = is_ancestor(sha, "HEAD", repo=repo)
    if args.keep_branch and not args.continue_merge and not already_merged and record["state"] != "integrated":
        sys.exit("--keep-branch 只在 --continue 收尾或已合入幂等清理时生效；准备 merge 时不持久化该选项")
    if args.continue_merge:
        try:
            merge_sha = _commit_native_merge(
                sha,
                subject,
                [branch],
                tid=args.tid,
                skip_gate=getattr(args, "skip_gate", False),
                skip_reason=getattr(args, "reason", None) or "",
                member_tips={branch: sha},
                repo=repo,
            )
            if record["state"] != "integrated":
                append_integrated(args.tid, attempt, execution_id, merge_sha, repo=repo)
            if not args.keep_branch:
                _delete_branches([branch], repo=repo)
        except ctx.TaskDataError as error:
            sys.exit(str(error))
        print(f"integrate 完成：{args.tid} merge={merge_sha[:12]}")
        return
    if record["state"] == "integrated":
        if not args.keep_branch:
            try:
                _delete_branches([branch], repo=repo)
            except ctx.TaskDataError as error:
                sys.exit(str(error))
        print(f"{args.tid} 已 integrated（幂等）")
        return
    try:
        _ensure_primary_merge_ready(repo=repo)
    except ctx.TaskDataError as error:
        sys.exit(str(error))
    if already_merged:
        merge_sha = _find_merge_commit(sha, subject, repo=repo)
        if merge_sha is None:
            sys.exit(
                f"{branch} 已合入 {default_branch(repo=repo)}，但找不到对应的 {subject} merge commit；"
                "拒绝认领无关历史"
            )
        try:
            _validate_claimed_merge_commit(
                merge_sha, sha, names=[branch], member_tips={branch: sha}, repo=repo
            )
            append_integrated(args.tid, attempt, execution_id, merge_sha, repo=repo)
            if not args.keep_branch:
                _delete_branches([branch], repo=repo)
        except ctx.TaskDataError as error:
            sys.exit(str(error))
        print(f"{branch} 已合入，跳过 merge；integrate 完成：merge={merge_sha[:12]}")
        return
    try:
        _require_handoff_base_merged(args.tid, sha, "HEAD", repo=repo, cache=cache)
    except ctx.TaskDataError as error:
        sys.exit(str(error))
    _prepare_native_merge(branch, f"merge({args.tid}): {branch}", [branch], repo=repo)


def _integrate_chain_tail(
    args, repo: ctx.RepoContext, *, continue_merge: bool, claimed_merge: str | None = None,
    cache: CommitSnapshotCache | None = None,
) -> None:
    try:
        members = _preflight_chain(
            args.tid, continue_merge=(continue_merge or claimed_merge is not None), repo=repo,
            cache=cache,
        )
    except ctx.TaskDataError as error:
        sys.exit(str(error))
    tail = members[-1]
    if args.attempt is not None and args.attempt != tail["attempt"]:
        sys.exit(f"链尾 {args.tid} 当前 attempt={tail['attempt']}，与 --attempt {args.attempt} 不符")
    if args.execution_id and args.execution_id != tail["execution_id"]:
        sys.exit(f"链尾 {args.tid} 当前 execution_id={tail['execution_id']!r}，与指定不符")
    subject = f"merge-chain({args.tid}):"
    if args.keep_branch and not continue_merge and claimed_merge is None:
        sys.exit("--keep-branch 只在 --continue 收尾或已合入幂等清理时生效；准备 merge 时不持久化该选项")
    if continue_merge or claimed_merge is not None:
        try:
            member_tips = {member["branch"]: member["sha"] for member in members}
            merge_sha = _commit_native_merge(
                tail["sha"],
                subject,
                [member["branch"] for member in members],
                tid=args.tid,
                skip_gate=getattr(args, "skip_gate", False),
                skip_reason=getattr(args, "reason", None) or "",
                member_tips=member_tips,
                repo=repo,
            )
            events = ledger_read(repo=repo)
            pending_members = [
                member for member in members
                if (current_attempt_record(member["tid"], events) or {}).get("state") != "integrated"
            ]
            if pending_members:
                append_integrated_batch(pending_members, merge_sha, repo=repo)
            if not args.keep_branch:
                _delete_branches([member["branch"] for member in members], repo=repo)
        except ctx.TaskDataError as error:
            sys.exit(str(error))
        prefix = f"{tail['branch']} 已合入，跳过 merge；" if claimed_merge else ""
        print(f"{prefix}integrate 完成：{args.tid} merge={merge_sha[:12]}（链={len(members)}）")
        return
    try:
        _ensure_primary_merge_ready(repo=repo)
    except ctx.TaskDataError as error:
        sys.exit(str(error))
    _prepare_native_merge(
        tail["branch"], f"merge-chain({args.tid}): {tail['branch']}",
        [member["branch"] for member in members], repo=repo,
    )


def cmd_integrate(args):
    """集成单体分支或线性 task 链尾（--verify 锁外执行防死锁，其余阶段全程持双锁）。"""
    verify_flag = getattr(args, "verify", False)
    skip_gate_flag = getattr(args, "skip_gate", False)
    continue_flag = getattr(args, "continue_merge", False)
    if verify_flag and continue_flag:
        sys.exit("--verify 与 --continue 不能同时使用；先运行 --verify，通过后再 --continue")
    if skip_gate_flag and not continue_flag:
        sys.exit("--skip-gate 仅能配合 --continue --reason <理由> 使用")
    if verify_flag:
        try:
            _run_integrate_verify(args)
        except ctx.TaskDataError as error:
            sys.exit(str(error))
        return
    _cmd_integrate_locked(args)


@_chain_locked
@control_locked
def _cmd_integrate_locked(args):
    repo = args.repo
    require_primary_worktree(repo=repo)
    if not getattr(args, "tid", None):
        _list_integrate_candidates(repo)
        return
    if not ctx.TID_RE.fullmatch(args.tid):
        sys.exit(f"tid 非法：{args.tid!r}")
    cache = CommitSnapshotCache()
    branches = _task_branch_names(args.tid, repo=repo)
    if not branches:
        _integrate_single(args, repo, cache=cache)
        return
    try:
        tail_branch, tail_sha = _resolve_integrate_branch(args.tid, repo=repo, cache=cache)
    except ctx.TaskDataError as error:
        sys.exit(str(error))
    if args.continue_merge:
        if _merge_in_progress(repo=repo):
            if _merge_head(repo=repo) != tail_sha:
                sys.exit("MERGE_HEAD 与目标分支 tip 不符")
            try:
                chain = _collect_chain(
                    args.tid, base_ref="HEAD", require_base_merged=False, repo=repo, cache=cache,
                )
            except ctx.TaskDataError as error:
                sys.exit(str(error))
            if len(chain) > 1:
                _integrate_chain_tail(args, repo, continue_merge=True, cache=cache)
            else:
                _integrate_single(args, repo, cache=cache)
            return
        chain_merge = _find_merge_commit(tail_sha, f"merge-chain({args.tid}):", repo=repo)
        if chain_merge is not None:
            _integrate_chain_tail(args, repo, continue_merge=True, cache=cache)
        else:
            _integrate_single(args, repo, cache=cache)
        return
    if is_ancestor(tail_sha, "HEAD", repo=repo):
        chain_merge = _find_merge_commit(tail_sha, f"merge-chain({args.tid}):", repo=repo)
        if chain_merge is not None:
            _integrate_chain_tail(
                args, repo, continue_merge=False, claimed_merge=chain_merge, cache=cache,
            )
        else:
            _integrate_single(args, repo, cache=cache)
        return
    try:
        chain = _collect_chain(
            args.tid, base_ref="HEAD", require_base_merged=False, repo=repo, cache=cache,
        )
    except ctx.TaskDataError as error:
        sys.exit(str(error))
    if len(chain) > 1:
        _integrate_chain_tail(args, repo, continue_merge=False, cache=cache)
    else:
        _integrate_single(args, repo, cache=cache)


def _collect_chain(
    tail_tid: str, *, base_ref: str = "HEAD", require_base_merged: bool = True,
    repo: ctx.RepoContext,
    cache: CommitSnapshotCache | None = None,
) -> list[tuple[str, str, str]]:
    tail_branch, tail_sha = _resolve_integrate_branch(tail_tid, repo=repo, cache=cache)
    candidates = []
    for branch in _local_task_branches(repo=repo):
        _, sha = resolve_local_branch(branch, repo=repo)
        if branch != tail_branch and sha == tail_sha:
            # 刚从链尾分叉、尚未产生独立提交的下游分支与 tail_sha 重合，不是祖先成员。
            continue
        if not is_ancestor(sha, tail_sha, repo=repo):
            continue
        # A chain merge covers only commits added relative to its first parent.
        # Retained branches integrated by an older merge are ancestors of
        # base_ref and must never be claimed by the current batch.
        if is_ancestor(sha, base_ref, repo=repo):
            continue
        match = ctx.TASK_BRANCH_RE.fullmatch(branch)
        if match:
            candidates.append((match.group(1), branch, sha))
    if not any(branch == tail_branch for _, branch, _ in candidates):
        raise ctx.TaskDataError(f"链尾 {tail_branch!r} 不在本次 merge 覆盖范围")
    for index, left in enumerate(candidates):
        for right in candidates[index + 1:]:
            if not (
                _is_ancestor(left[2], right[2], repo=repo)
                or _is_ancestor(right[2], left[2], repo=repo)
            ):
                raise ctx.TaskDataError(f"链成员非线性：{left[1]!r} 与 {right[1]!r}")
    candidates = sorted(candidates, key=lambda item: sum(
        _is_ancestor(other[2], item[2], repo=repo) for other in candidates if other != item
    ))
    if candidates[-1][1] != tail_branch:
        raise ctx.TaskDataError("链尾不是线性 ancestry 的最后成员")
    if require_base_merged:
        _require_handoff_base_merged(
            candidates[0][0], candidates[0][2], base_ref, repo=repo, cache=cache,
        )
    for previous, current in zip(candidates, candidates[1:]):
        parent = _git(["rev-parse", f"{current[2]}^1"], repo=repo)
        if parent.returncode != 0 or parent.stdout.strip() != previous[2]:
            raise ctx.TaskDataError(
                f"链不连续：{current[1]!r} 的 first parent 不是 {previous[1]!r} tip"
            )
    return candidates


def _chain_continue_base(
    tail_tid: str, tail_sha: str, *, repo: ctx.RepoContext,
) -> str:
    if _merge_in_progress(repo=repo):
        if _merge_head(repo=repo) != tail_sha:
            raise ctx.TaskDataError("MERGE_HEAD 与链尾 tip 不符")
        return "HEAD"
    subject = f"merge-chain({tail_tid}):"
    existing = _find_merge_commit(tail_sha, subject, repo=repo)
    if existing is None:
        raise ctx.TaskDataError("当前无对应 pending chain merge 或刚完成的 merge commit")
    _validate_merge_lineage(existing, tail_sha, repo=repo)
    return f"{existing}^1"


def _preflight_chain(
    tail_tid: str, *, continue_merge: bool = False, repo: ctx.RepoContext,
    cache: CommitSnapshotCache | None = None,
) -> list[dict]:
    _, tail_sha = _resolve_integrate_branch(tail_tid, repo=repo, cache=cache)
    base_ref = (
        _chain_continue_base(tail_tid, tail_sha, repo=repo) if continue_merge else "HEAD"
    )
    # 已完成的 chain merge 重入只做清理/补记，不再准备新 merge，基座祖先检查无防护对象。
    require_base_merged = not (continue_merge and not _merge_in_progress(repo=repo))
    chain = _collect_chain(
        tail_tid, base_ref=base_ref, require_base_merged=require_base_merged,
        repo=repo, cache=cache,
    )
    events = ledger_read(repo=repo)
    members = []
    for tid, branch, sha in chain:
        current = current_attempt_record(tid, events)
        if current is None:
            raise ctx.TaskDataError(f"链成员 {tid} 无 current attempt")
        # Continue may re-enter after ledger write but before branch delete.
        _require_execution_gate(
            tid, current["attempt"], current["execution_id"],
            allow_integrated=continue_merge, repo=repo,
        )
        _verify_exact_handoff(
            tid, current["attempt"], current["execution_id"], repo=repo
        )
        registered = _registered_for_branch(branch, repo=repo)
        if registered:
            raise ctx.TaskDataError(f"链成员 {branch!r} 仍登记 worktree：{', '.join(registered)}")
        members.append({
            "tid": tid, "branch": branch, "sha": sha,
            "attempt": current["attempt"], "execution_id": current["execution_id"],
        })
    return members
