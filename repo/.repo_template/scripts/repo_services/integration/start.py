"""Task worktree start and setup helpers."""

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

import repo_persistence.context as ctx

from repo_persistence.locks import control_locked, file_lock, validation_environment

from repo_services.attempts import (
    append_integrated,
    append_integrated_batch,
    current_attempt_record,
    require_exact_terminal,
    resolve_identity,
)

from repo_persistence.markdown import (
    parse_front_matter,
    parse_front_matter_text,
    validate_task_documents,
    write_front_matter,
)

from repo_persistence.git_runner import (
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

from repo_domain.handoff import validate_handoff

from repo_persistence.ledger_store import _ledger_append_safely, ledger_read

from repo_services.monitoring.artifact_checks import collect_e2e_evidence, git_tree_entries, is_task_core_asset_name, validate_task_core_asset_changes
from repo_services.monitoring.integrate_ready import verify_integrate_ready

from repo_persistence.task_location import append_audit, load_task_at_ref, load_task_todo_baseline, require_status

from repo_persistence.task_store import CommitSnapshotCache, _local_task_branches, _resolve_commit_sha, _task_branch_names, discover_effective_tasks, git_text_at_ref

from repo_services.worktrees import (
    create_worktree,
    link_local_files,
    resolve_start_base,
    rollback_start,
    unlink_managed_links,
)



LOGGER = logging.getLogger(__name__)


_is_ancestor = is_ancestor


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
    from repo_persistence.policy import load_policy, ValidationError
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

    from repo_persistence.policy import parse_policy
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
