"""Task merge, chain integration, and integrate command."""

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
    _dependency_implementations, _is_ancestor, _load_validated_start_task, _materialize_task_dir_from_ref, _order_by_ancestry, _validate_task_dir_tree_modes,
)
from repo_services.integration.verify import (
    _chain_locked, _collect_chain, _conflicted_paths, _delete_branches, _ensure_primary_merge_ready, _expected_auto_merge, _find_merge_commit, _integrate_gate_receipt_path, _main_rewrite_command, _main_touched_member_paths, _member_paths_changed_between, _merge_head, _merge_in_progress, _merge_tree_result, _owner_of_member_path, _preflight_chain, _registered_for_branch, _require_execution_gate, _require_handoff_base_merged, _require_integrate_gate_receipt, _resolve_integrate_branch, _run_integrate_verify, _validate_automated_merge_result, _validate_claimed_merge_commit, _validate_core_assets, _validate_entry_snapshot, _validate_main_touched_from_tip, _validate_member_core_from_tips, _validate_merge_lineage, _validate_merge_staged_scope, _verify_exact_handoff,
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
