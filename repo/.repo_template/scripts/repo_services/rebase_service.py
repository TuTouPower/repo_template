"""Task branch rebase service."""

import argparse

import json

import os

import re

import subprocess

import sys

from pathlib import Path

import repo_persistence.context as ctx

from repo_persistence.locks import control_locked

from repo_persistence.markdown import (
    append_contract_skeleton,
    atomic_write_text,
    draft_task_md,
    dump_front_matter,
    dump_tid_list,
    has_contract_section,
    parse_front_matter,
    parse_tid_list,
    tid_sort_key,
    validate_draft_task_documents,
    validate_task_documents,
    validate_tid_references,
    write_front_matter,
    write_front_matter_many,
)

from repo_persistence.git_runner import (
    _get_head,
    _git,
    default_branch,
    has_unmerged_commits,
    in_own_task_worktree,
    in_primary_worktree,
    in_progress_git_operations,
    is_ancestor,
    porcelain_entries,
    require_own_task_worktree,
    require_primary_or_task_worktree,
    require_primary_worktree,
    resolve_local_branch,
    worktree_paths,
)

from repo_domain.graph import dependency_cycle

from repo_persistence.task_location import append_audit, append_note, load_task, load_task_at_ref, load_task_document_at_ref, require_status

from repo_persistence.task_store import _task_branch_names, discover_effective_bundle, find_task, git_text_at_ref, scan_tasks, scan_tasks_at_ref, task_effective_state, task_schedule_references

from repo_services.worktrees import discard_worktree, remove_worktree

from repo_services.task_service import _append_impl_note_entry


@control_locked
def cmd_rebase(args):
    """活跃 worktree 原生重定基：将未 finish 的 active worktree 安全前移至目标基线并更新 diff_anchor。"""
    from repo_services.attempts import attempt_for_identity, resolve_identity
    from repo_services.integration.start import _dependency_implementations
    from repo_persistence.ledger_store import ledger_read

    repo = args.repo
    tid = args.tid
    owner_id = (getattr(args, "owner_id", "") or "").strip()
    if not ctx.TID_RE.fullmatch(tid):
        sys.exit(f"rebase=FAIL：tid 非法：{tid!r}")
    if not owner_id:
        sys.exit("rebase=FAIL：必须提供非空 --owner-id")

    task, path, fm, body = load_task(tid, repo=repo)
    require_status(fm, "active")
    require_own_task_worktree(fm, repo=repo)

    try:
        attempt, execution_id = resolve_identity(tid, repo=repo)
        record = attempt_for_identity(tid, attempt, execution_id, ledger_read(tid=tid, repo=repo))
    except ctx.TaskDataError as error:
        sys.exit(f"rebase=FAIL：{error}")
    if record.get("state") != "running":
        sys.exit(
            f"rebase=FAIL：attempt={attempt} 当前 state={record.get('state')!r}（须为 running）；"
            "已阻断/失败或已终态的 attempt 请先走 recovery resume 恢复后再 rebase"
        )
    if record.get("owner_id") != owner_id:
        sys.exit(
            f"rebase=FAIL：owner_id 与 ledger claim 不一致（claim={record.get('owner_id')!r}）"
        )

    in_progress = in_progress_git_operations(root=repo.root, repo=repo)
    if in_progress:
        sys.exit(f"rebase=FAIL：存在未完成的 Git 操作（{', '.join(in_progress)}）")

    old_anchor = str(fm.get("diff_anchor") or "").strip()
    head = _get_head(repo=repo)
    if not old_anchor or head != old_anchor:
        sys.exit(
            f"rebase=FAIL：当前 HEAD={head[:12]} 不等于 diff_anchor={old_anchor[:12]}；"
            "仅未提交实现 commit 的 active worktree 可 rebase（已提交请用 recovery unwind）"
        )

    explicit_onto = getattr(args, "onto", None)
    if explicit_onto:
        onto_ref = explicit_onto
        rev_spec = f"{onto_ref}^{{commit}}"
    else:
        onto_ref = default_branch(repo=repo)
        rev_spec = f"refs/heads/{onto_ref}^{{commit}}"
    resolved = _git(["rev-parse", "--verify", "--end-of-options", rev_spec], repo=repo)
    if resolved.returncode != 0:
        sys.exit(f"rebase=FAIL：无法解析目标基线 {onto_ref!r}：{resolved.stderr.strip()}")
    target_sha = resolved.stdout.strip()
    if target_sha == old_anchor:
        print(f"rebase=OK {tid} diff_anchor={target_sha[:12]}（已在目标基线，无变更）")
        return

    # 校验所有 depends_on 锚定实现 SHA 均在目标基线祖先链中
    depends_on = parse_tid_list(fm.get("depends_on", ""), field=f"{tid}.depends_on")
    for dep in depends_on:
        dep_shas = _dependency_implementations(dep, repo=repo)
        if not dep_shas:
            sys.exit(f"rebase=FAIL：依赖 {dep} 尚无有效 done 实现提交")
        if not any(
            _git(["merge-base", "--is-ancestor", sha, target_sha], repo=repo).returncode == 0
            for sha in dep_shas
        ):
            sys.exit(
                f"rebase=FAIL：目标基线 {onto_ref}（{target_sha[:12]}）未包含前置依赖 {dep} 的实现提交"
            )

    # 校验目标基线必须是当前 diff_anchor 的后继提交（禁止倒退或切向无关历史）
    if _git(["merge-base", "--is-ancestor", old_anchor, target_sha], repo=repo).returncode != 0:
        sys.exit(
            f"rebase=FAIL：目标基线 {onto_ref}（{target_sha[:12]}）不是当前 diff_anchor（{old_anchor[:12]}）的后继提交；"
            "rebase 仅允许沿基线单调前移，禁止倒退或切到无关分支"
        )

    # 独立快照隔离保存 index + working tree（不碰全局共享 refs/stash；先摘除 intent-to-add 避免 stash create 失败）
    snapshot_ref = f"refs/repo-task-rebase/{tid}"
    existing_snap = _git(["show-ref", "--verify", "--quiet", snapshot_ref], repo=repo)
    if existing_snap.returncode == 0:
        sys.exit(
            f"rebase=FAIL：检测到上次未清理的 rebase 快照 {snapshot_ref}；"
            "请先核对工作区状态并人工恢复后再删除该引用"
        )

    porcelain = _git(["status", "--porcelain", "-z", "--untracked-files=all"], repo=repo)
    if porcelain.returncode != 0:
        sys.exit(f"rebase=FAIL：无法读取工作区状态：{porcelain.stderr.strip()}")
    old_tree_res = _git(["ls-tree", "-r", "-z", "--name-only", old_anchor], repo=repo)
    if old_tree_res.returncode != 0:
        sys.exit(f"rebase=FAIL：无法读取旧基线文件树：{old_tree_res.stderr.strip()}")
    old_anchor_paths = {p for p in old_tree_res.stdout.split("\0") if p}

    ita_paths: list[str] = []
    untracked_paths: list[str] = []
    check_shadow_candidates: set[str] = set()
    raw_entries = porcelain.stdout.split("\0")
    idx = 0
    while idx < len(raw_entries):
        entry = raw_entries[idx]
        idx += 1
        if not entry:
            continue
        code = entry[:2]
        rel_path = entry[3:]
        orig_path = ""
        if code[0] in ("R", "C") or code[1] in ("R", "C"):
            if idx < len(raw_entries):
                orig_path = raw_entries[idx]
                idx += 1
        if "U" in code:
            sys.exit(f"rebase=FAIL：工作区存在未合并冲突条目：{rel_path}")
        if code == " A":
            ita_paths.append(rel_path)
        elif code == "??":
            untracked_paths.append(rel_path)
        if code[0] in ("D", "T") or code[1] in ("D", "T"):
            check_shadow_candidates.add(rel_path)
        if orig_path and (code[0] == "R" or code[1] == "R"):
            check_shadow_candidates.add(orig_path)

    shadowed_paths: set[str] = set()
    for cand in sorted(check_shadow_candidates):
        disk_path = repo.root / cand
        if disk_path.exists() or disk_path.is_symlink():
            shadowed_paths.add(cand)
    # 检查所有未跟踪路径是否遮挡旧基线将被 reset --hard 重新物化的任意路径（含文件/目录互换）
    for u_path in untracked_paths:
        if u_path in old_anchor_paths:
            shadowed_paths.add(u_path)
            continue
        parts = u_path.split("/")
        for depth in range(1, len(parts)):
            ancestor = "/".join(parts[:depth])
            if ancestor in old_anchor_paths:
                shadowed_paths.add(ancestor)
                break

    if shadowed_paths:
        shown = ", ".join(sorted(shadowed_paths)[:5])
        sys.exit(
            "rebase=FAIL：检测到被删除/重命名/类型变更的旧基线路径在工作区存在同名未跟踪文件或目录"
            f"（{shown}）；为防止 git reset --hard 覆盖或删除未跟踪内容，请先移走工作区同名路径后再 rebase"
        )

    literal_ita = [f":(literal){p}" for p in ita_paths]
    ita_unstaged = False
    snapshot_pinned = False
    hard_reset_done = False
    moved_head = False
    stash_sha = ""

    def _rollback_and_exit(reason_msg: str) -> None:
        if hard_reset_done or moved_head:
            if stash_sha:
                reset_back = _git(["reset", "--hard", old_anchor], repo=repo)
                if reset_back.returncode != 0:
                    sys.exit(
                        f"{reason_msg}\n"
                        f"严重告警：自动回滚至 {old_anchor[:12]} 失败（{reset_back.stderr.strip()}）；"
                        f"已保留隔离快照 {snapshot_ref}（{stash_sha}），请手工运行：\n"
                        f"  git reset --hard {old_anchor} && git stash apply --index {stash_sha}"
                    )
                apply_back = _git(["stash", "apply", "--index", stash_sha], repo=repo)
                if apply_back.returncode != 0:
                    sys.exit(
                        f"{reason_msg}\n"
                        f"严重告警：恢复原工作区与暂存区快照失败（{(apply_back.stdout + apply_back.stderr).strip()}）；"
                        f"已保留隔离快照 {snapshot_ref}（{stash_sha}），绝未删除，请手工恢复：\n"
                        f"  git stash apply --index {stash_sha}"
                    )
                if ita_unstaged:
                    re_ita = _git(["add", "-N", "--", *literal_ita], repo=repo)
                    if re_ita.returncode != 0:
                        sys.exit(
                            f"{reason_msg}\n"
                            f"严重告警：恢复 intent-to-add 路径失败（{re_ita.stderr.strip()}）；"
                            f"已保留快照 {snapshot_ref}（{stash_sha}）"
                        )
                if snapshot_pinned:
                    _git(["update-ref", "-d", snapshot_ref], repo=repo)
            else:
                reset_back = _git(["reset", "--merge", old_anchor], repo=repo)
                if reset_back.returncode != 0:
                    sys.exit(
                        f"{reason_msg}\n"
                        f"严重告警：回退基线至 {old_anchor[:12]} 失败（{reset_back.stderr.strip()}）"
                    )
                if ita_unstaged:
                    _git(["add", "-N", "--", *literal_ita], repo=repo)
        else:
            if snapshot_pinned:
                _git(["update-ref", "-d", snapshot_ref], repo=repo)
            if ita_unstaged:
                _git(["add", "-N", "--", *literal_ita], repo=repo)
        sys.exit(reason_msg)

    try:
        if literal_ita:
            unstage_ita = _git(["reset", "--", *literal_ita], repo=repo)
            if unstage_ita.returncode != 0:
                sys.exit(f"rebase=FAIL：临时摘除 intent-to-add 路径失败：{unstage_ita.stderr.strip()}")
            ita_unstaged = True

        tracked_dirty = (
            _git(["diff", "--quiet", "HEAD"], repo=repo).returncode != 0
            or _git(["diff", "--cached", "--quiet"], repo=repo).returncode != 0
        )
        if tracked_dirty:
            create_res = _git(["stash", "create", f"repo_task_rebase_{tid}"], repo=repo)
            stash_sha = create_res.stdout.strip()
            if create_res.returncode != 0 or not stash_sha:
                _rollback_and_exit(
                    f"rebase=FAIL：无法创建隔离工作区快照（git stash create 失败）：{create_res.stderr.strip()}"
                )
            pin_res = _git(["update-ref", snapshot_ref, stash_sha], repo=repo)
            if pin_res.returncode != 0:
                _rollback_and_exit(
                    f"rebase=FAIL：锁定隔离快照 {snapshot_ref} 失败：{pin_res.stderr.strip()}"
                )
            snapshot_pinned = True
            clean_res = _git(["reset", "--hard", old_anchor], repo=repo)
            if clean_res.returncode != 0:
                sys.exit(
                    f"rebase=FAIL：清理已追踪改动准备重定基失败（快照已安全保留于 {snapshot_ref}={stash_sha}）："
                    f"{clean_res.stderr.strip()}"
                )
            hard_reset_done = True

        move_res = _git(["reset", "--merge", target_sha], repo=repo)
        if move_res.returncode != 0:
            _rollback_and_exit(
                f"rebase=FAIL：基线前移至 {target_sha[:12]} 失败（可能与未跟踪文件冲突），已恢复原现场："
                f"{move_res.stderr.strip()}"
            )
        moved_head = True

        if stash_sha:
            apply_res = _git(["stash", "apply", "--index", stash_sha], repo=repo)
            if apply_res.returncode != 0:
                _rollback_and_exit(
                    f"rebase=FAIL：工作区或暂存区改动与目标基线 {onto_ref}（{target_sha[:12]}）冲突，已恢复原现场：\n"
                    f"{(apply_res.stdout + apply_res.stderr).strip()[:1200]}"
                )

        # 重新读取 progress.md（防止基线侧携带新内容或状态差异），原子写回 active 与新 diff_anchor
        # 注意：intent-to-add 路径延迟至元数据与审计写入成功后再重放，防止中途失败回滚时 reset --hard 误删新文件
        latest_fm, latest_body = parse_front_matter(path, repo=repo)
        latest_fm.update({
            "status": "active",
            "branch": fm["branch"],
            "worktree": fm["worktree"],
            "review_level": fm["review_level"],
            "review_limit": fm.get("review_limit", "5"),
            "verify_limit": fm.get("verify_limit", "5"),
            "diff_anchor": target_sha,
            "spec_source_sha": fm["spec_source_sha"],
        })
        note_entry = f"rebased diff_anchor: {old_anchor[:12]} -> {target_sha[:12]} (onto={onto_ref})"
        latest_body = _append_impl_note_entry(latest_body, note_entry)
        write_front_matter(path, latest_fm, latest_body)
        append_audit(
            "rebase",
            tid=tid,
            fr=old_anchor[:12],
            to=target_sha[:12],
            reason=f"onto={onto_ref}",
            repo=repo,
        )

        if literal_ita:
            re_ita_ok = _git(["add", "-N", "--", *literal_ita], repo=repo)
            if re_ita_ok.returncode != 0:
                _rollback_and_exit(
                    f"rebase=FAIL：重放 intent-to-add 路径失败，已恢复原现场：{re_ita_ok.stderr.strip()}"
                )
    except SystemExit:
        raise
    except BaseException as exc:
        _rollback_and_exit(f"rebase=FAIL：重定基过程中发生异常（{type(exc).__name__}: {exc}），已尝试回滚至原现场")

    if snapshot_pinned:
        _git(["update-ref", "-d", snapshot_ref], repo=repo)
    print(f"rebase=OK {tid} diff_anchor={old_anchor[:12]}->{target_sha[:12]} onto={onto_ref}")
