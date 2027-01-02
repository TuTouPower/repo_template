"""Integration cleanup, lineage verification, and gate receipts."""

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

from repo_services.integration.start import (
    LOGGER, _cleanup_worktree, _is_ancestor, _order_by_ancestry, _require_execution_gate,
    _require_handoff_base_merged, _resolve_integrate_branch, _verify_exact_handoff,
)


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


def _owner_of_member_path(path: str, names: list[str]) -> str | None:
    return next((name for name in names if path.startswith(f"docs/tasks/{name}/")), None)


def _main_rewrite_command(path: str, ref: str, *, repo: ctx.RepoContext) -> str:
    """生成「取分支 tip 内容」的可执行命令：分支有该路径则 checkout，否则删除主干新增项。"""
    exists = _git(["cat-file", "-e", f"{ref}:{path}"], repo=repo).returncode == 0
    if exists:
        return f"git checkout {shlex.quote(ref)} -- {shlex.quote(path)}"
    return f"git rm -f -- {shlex.quote(path)}"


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
    from repo_persistence.policy import ValidationError, parse_policy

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
    from repo_persistence.markdown import atomic_write_text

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
