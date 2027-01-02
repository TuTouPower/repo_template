"""Task finish and delivery execution services."""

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
from repo_services.preflight_service import _check_done_ready, cmd_preflight


def _closed_task_front_matter(
    fm: dict, status: str, note: str | None, *, worktree_cleared: bool, repo,
    delivery_mode: str = "", resolution: str = "",
) -> dict:
    """done / dropped 收尾共用的 front matter 变更，finish 与 _close_task 共用。

    finish 在自己的 worktree 内提交，只需清空 worktree 归属；_close_task
    视 worktree 是否真实移除决定是否留 note。
    """
    closed = dict(fm)
    closed["status"] = status
    if status == "done":
        closed["delivery_mode"] = delivery_mode or "standard"
        closed["resolution"] = ""
    elif status == "dropped":
        closed["delivery_mode"] = ""
        closed["resolution"] = resolution
    if note:
        append_note(closed, note)
    if worktree_cleared:
        closed["worktree"] = ""
    else:
        append_note(closed, f"worktree 未移除：{repo.effective_worktree(closed)}")
    return closed


def _close_task(
    args, status: str, note: str | None, *, repo,
    resolution: str = "", impl_note: str | None = None,
) -> None:
    """done / dropped 收尾：原位写 front matter，所有 task 终生存储于 docs/tasks/。"""
    task, path, fm, body = load_task(args.tid, repo=repo)
    if status == "done":
        require_status(fm, "active")
        require_own_task_worktree(fm, repo=repo)
        _check_done_ready(args.tid, path.parent, repo=repo)
    elif fm["status"] in ctx.TERMINAL_STATUSES:
        sys.exit(f"{args.tid} 已是 {fm['status']}")
    elif fm["status"] == "active":
        require_own_task_worktree(fm, repo=repo)
    else:
        require_primary_worktree(repo=repo)
        if status == "dropped":
            covered = task_effective_state(args.tid, fm, repo=repo)
            if covered:
                sys.exit(
                    f"{args.tid} 在主干中为 {fm['status']}，但{covered}；"
                    "主干副本已滞后。请到对应 worktree 执行 drop，或先合并该 task 分支"
                )

    in_own_worktree = in_own_task_worktree(fm, repo=repo)
    if in_own_worktree:
        removed, wt_msg = False, (
            f"worktree {fm['worktree']} 待主仓 run-close 清理"
        )
    else:
        removed, wt_msg = remove_worktree(
            repo.effective_worktree(fm), expected_branch=fm.get("branch"), repo=repo,
            tid=args.tid,
        )

    fm = _closed_task_front_matter(
        fm, status, note, worktree_cleared=in_own_worktree or removed, repo=repo,
        resolution=resolution,
    )
    if impl_note:
        body = _append_impl_note_entry(body, impl_note)
    write_front_matter(path, fm, body)
    print(f"{args.tid} status={status}; 目录留在 {task['dir']}; {wt_msg}")
    if not removed and not in_own_worktree:
        print("WARNING: worktree 未移除，已记入 note；请手动清理", file=sys.stderr)


def _unstaged_outside(task_dirs: tuple[str, ...], *, repo) -> list[str]:
    """task 目录之外未暂存或未跟踪的非忽略路径；git 失败时 fail-closed。"""
    result = _git(["status", "--porcelain", "-z", "--untracked-files=all"], repo=repo)
    if result.returncode != 0:
        raise ctx.TaskDataError(f"git status 失败：{result.stderr.strip()}")
    fields, index, found = result.stdout.split("\0"), 0, set()
    while index < len(fields):
        entry = fields[index]
        index += 1
        if not entry:
            continue
        code, path = entry[:2], entry[3:]
        if code[0] in ("R", "C"):
            index += 1
        if any(path == item or path.startswith(item + "/") for item in task_dirs):
            continue
        if code == "??" or code[1] != " ":
            found.add(path)
    return sorted(found)


def _load_md_format():
    try:
        import md_format
    except ImportError:
        return None
    return md_format


def _markdown_paths_to_check(md_format, task_dir: Path, *, repo) -> list[str]:
    result = _git(["diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR", "--", "*.md"], repo=repo)
    if result.returncode != 0:
        sys.exit(f"finish=FAIL：无法列出已暂存 .md：{result.stderr.strip()}；零写入退出")
    rels = {
        path for path in result.stdout.split("\0")
        if path and not path.startswith(md_format.BLACKLIST_PREFIXES)
    }
    for path in task_dir.rglob("*.md"):
        rel = path.relative_to(repo.root).as_posix()
        if not rel.startswith(md_format.BLACKLIST_PREFIXES):
            rels.add(rel)
    return sorted(rels)


def _check_markdown_format(task_dir: Path, *, repo) -> None:
    md_format = _load_md_format()
    if md_format is None:
        sys.exit("finish=FAIL：缺 md_format.py，无法执行 Markdown 格式检查；零写入退出")
    rels = _markdown_paths_to_check(md_format, task_dir, repo=repo)
    if not rels:
        return
    try:
        drifted = md_format.format_paths(rels, repo=repo, check=True)
    except md_format.MdFormatError as error:
        sys.exit(f"finish=FAIL：Markdown 格式检查失败：{error}；零写入退出")
    if drifted:
        sys.exit(
            "finish=FAIL：Markdown 格式漂移："
            + ", ".join(drifted)
            + "。先运行 `python3 .repo_template/scripts/md_format.py --changed`；"
            "交付内容变化须重新 review。零写入退出"
        )


def _verify_post_commit_scope(
    review_scope: str, diff_anchor: str, task_rel: str, tid: str, *, repo,
    before_entries=None,
    ref: str = "HEAD",
) -> None:
    """提交后统一核对 review scope 重算（正常路径与所有 committed 分支共用，P1-2）。

    指纹重算失败同样 fail-closed：不回滚已产生的实现 commit，按 recovery 继续收尾。
    """
    from repo_services.monitoring.review_scope import review_scope_fingerprint

    try:
        actual_scope = review_scope_fingerprint(
            diff_anchor, task_rel, ref=ref, repo=repo, before_entries=before_entries,
        )
    except ctx.TaskDataError as error:
        sys.exit(
            f"finish=FAIL：提交后 review 指纹重算失败（{error}）；HEAD 已前移不回滚，"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}`："
            "判为 review_mismatch 后用 recovery unwind 撤销实现 commit"
        )
    if actual_scope != review_scope:
        sys.exit(
            f"finish=FAIL：提交内容与 review 内容不一致（review_scope={review_scope!r}，"
            f"HEAD 重算={actual_scope!r}）；HEAD 已前移不回滚，"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}`："
            "判为 review_mismatch 后用 recovery unwind 撤销实现 commit"
        )


def _read_and_validate_message_file(message_file: str, task_dir: Path) -> Path:
    """校验 --message-file 不位于 task 目录、不是软链且非空（L210 安全边界）。"""
    raw_message = Path(os.path.abspath(os.path.expanduser(message_file)))
    task_dir_abs = Path(os.path.abspath(task_dir))
    if raw_message == task_dir_abs or task_dir_abs in raw_message.parents:
        sys.exit(
            f"finish=FAIL：--message-file {message_file} 位于当前 task 目录内，"
            "会被一并提交；移到仓外或 .scratch/。零写入退出"
        )
    if raw_message.is_symlink():
        sys.exit(
            f"finish=FAIL：--message-file {message_file} 是软链，拒绝；"
            "改用仓外真实文件。零写入退出"
        )
    message_path = raw_message.resolve()
    task_dir_resolved = task_dir_abs.resolve()
    if message_path == task_dir_resolved or task_dir_resolved in message_path.parents:
        sys.exit(
            f"finish=FAIL：--message-file {message_file} 解析后仍位于当前 task 目录内，"
            "会被一并提交；移到仓外或 .scratch/。零写入退出"
        )
    try:
        message = message_path.read_text(encoding="utf-8")
    except OSError as error:
        sys.exit(f"finish=FAIL：无法读取 --message-file {message_file}（{error}）")
    if not message.strip():
        sys.exit(f"finish=FAIL：--message-file {message_file} 为空；写入实现 commit message")
    return message_path


def _ensure_clean_delivery_staging(task_rel: str, *, repo) -> None:
    """除当前 task 目录外，所有交付文件必须已 git add 暂存且无未跟踪环境软链。"""
    loose = _unstaged_outside((task_rel,), repo=repo)
    if not loose:
        return
    from repo_services.worktrees import find_unignored_env_symlinks
    env_symlinks = find_unignored_env_symlinks(repo.root, loose)
    if env_symlinks:
        details = "\n".join(
            f"- {path}：命中规则 {rule}（因尾斜杠 '/' 仅忽略真实目录，未忽略同名软链）"
            for path, rule in env_symlinks.items()
        )
        sys.exit(
            f"finish=FAIL：检测到未被忽略的环境软链：\n{details}\n"
            "处理方式：\n"
            "1. 若为本地环境资产：在 .gitignore 或 info/exclude 中补充不带尾斜杠的精准规则（如 "
            + ", ".join(f"/{p}" for p in env_symlinks)
            + "），或在主仓 .worktreeinclude 中声明；\n"
            "2. 若为代码交付物：请执行 git add 暂存该软链。\n"
            "零写入退出"
        )
    shown = ", ".join(loose[:8]) + (f" 等共 {len(loose)} 项" if len(loose) > 8 else "")
    sys.exit(
        f"finish=FAIL：存在未暂存或未跟踪的非忽略文件：{shown}。"
        "交付文件先 `git add` 暂存（`git add -N` 不算暂存）；临时文件删除或移入 .scratch/；"
        "message file 放在仓外或 .scratch/。零写入退出"
    )


_PURE_DOC_EXTENSIONS = frozenset({".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc"})


_PURE_DOC_EXACT_NAMES = frozenset({".gitkeep", "LICENSE", "COPYING", "README", "CHANGELOG"})


def _is_doc_only_delivery_path(rel_path: str) -> bool:
    """严格按文档后缀/精确文件名判定纯文档，不放行 docs/ 内脚本、配置或 README_*.py 等代码文件。"""
    p = Path(rel_path)
    return p.suffix.lower() in _PURE_DOC_EXTENSIONS or p.name in _PURE_DOC_EXACT_NAMES


def _validate_live_e2e_evidence(
    tid: str, task_rel: str, summary: dict, policy: dict[str, str], *, repo
) -> None:
    """配置了 live_verify_guide 且含非文档交付时，要求实景声明与非空证据清单。"""
    if not policy.get("live_verify_guide"):
        return
    staged_res = _git(["diff", "--cached", "--name-only", "-z", "HEAD", "--"], repo=repo)
    if staged_res.returncode != 0:
        sys.exit(f"finish=FAIL：无法检查已暂存交付路径：{staged_res.stderr.strip()}；零写入退出")
    owner_prefix = task_rel.rstrip("/") + "/"
    delivered = [
        p for p in staged_res.stdout.split("\0")
        if p and p != task_rel and not p.startswith(owner_prefix)
    ]
    non_doc = [p for p in delivered if not _is_doc_only_delivery_path(p)]
    if not non_doc:
        return
    blackbox_claim = summary["blackbox"]
    if "纯文档" in blackbox_claim or "无运行时变更" in blackbox_claim:
        sys.exit(
            f"finish=FAIL：本次交付包含非文档变更（{', '.join(non_doc[:5])}），"
            f"但 `- 黑盒：` 仍声明为纯文档/无运行时变更（{blackbox_claim!r}）；"
            f"请按 docs/blueprint/testing.md 的 live_verify_guide 执行端到端实景验效并将证据落盘至 .scratch/e2e_{tid}/。零写入退出"
        )
    if not summary.get("evidence"):
        sys.exit(f"finish=FAIL：请在 `- 证据：` 下逐行列出 .scratch/e2e_{tid}/ 内的相对文件路径；零写入退出")


def _finish_prechecks(args) -> dict:
    """finish 的全部前置检查；任何一项失败都在写入前 sys.exit，零写入。"""
    repo = args.repo
    from repo_services.attempts import current_attempt_record, resolve_identity
    from repo_persistence.ledger_store import ledger_read
    from repo_services.monitoring.artifact_checks import allowed_new_draft_task_dirs, git_index_entries, validate_legacy_disposition_refs
    from repo_services.monitoring.governance import build_handoff, read_verification_summary
    from repo_services.monitoring.review_scope import review_scope_fingerprint
    from repo_domain.errors import ReviewDataError
    from repo_persistence.review_document import legacy_follow_up_refs
    from repo_services.review_service import evaluate_review
    from repo_persistence.task_store import scan_tasks, scan_tasks_at_ref
    from repo_persistence.policy import ValidationError, load_policy

    tid = args.tid
    task, path, fm, body = load_task(tid, repo=repo)
    require_status(fm, "active")
    require_own_task_worktree(fm, repo=repo)
    task_dir = path.parent
    message_path = _read_and_validate_message_file(args.message_file, task_dir)

    in_progress = in_progress_git_operations(root=repo.root, repo=repo)
    if in_progress:
        sys.exit(
            f"finish=FAIL：当前存在未完成的 Git 操作（{', '.join(in_progress)}）；"
            "先完成或中止该操作后再 finish。零写入退出"
        )

    # 1. 严格 preflight（等价 preflight --require-verified --owner-id）
    try:
        cmd_preflight(argparse.Namespace(
            tid=tid, allow_todo=False, creation=False, ref=None,
            require_verified=True, owner_id=args.owner_id, repo=repo,
        ))
    except SystemExit as stop:
        if stop.code not in (0, None):
            sys.exit("finish=FAIL：严格 preflight 未通过（见上）；零写入退出")
        raise

    # 2. AC 全部打勾 + finalization 闭环
    _check_done_ready(tid, task_dir, repo=repo)

    # 3. 核心资产所有权校验：diff_anchor 与本次完整交付候选；owner 只能是当前 tid 目录（放行纯新增合法 draft 旁支）
    from repo_services.monitoring.artifact_checks import git_tree_entries, git_worktree_entries, validate_task_core_asset_changes
    before_entries = git_tree_entries(fm["diff_anchor"], repo=repo)
    after_entries = git_worktree_entries(repo.root, repo=repo)
    try:
        validate_task_core_asset_changes(
            before_entries,
            after_entries,
            {task_dir.name},
            blob_reader=lambda rel, _oid: (repo.root / rel).read_text(encoding="utf-8"),
        )
    except ctx.TaskDataError as error:
        sys.exit(f"finish=FAIL：{error}；零写入退出")

    # 4. Markdown 零写入格式检查（含已暂存 .md 与当前 task 目录）
    _check_markdown_format(task_dir, repo=repo)

    # 5. 除 finish 自身改动的 task 目录外，交付文件须已暂存且无未跟踪文件
    _ensure_clean_delivery_staging(task["dir"], repo=repo)
    head = _get_head(repo=repo)
    if head != fm.get("diff_anchor"):
        sys.exit(
            f"finish=FAIL：HEAD {head[:12]} 不是 diff_anchor {str(fm.get('diff_anchor'))[:12]}；"
            "finish 之前不得创建中间 commit，实现 commit 由 finish 提交。零写入退出"
        )
    if not fm.get("spec_source_sha"):
        sys.exit("finish=FAIL：spec_source_sha 缺失或为空；零写入退出")

    # 5b. 提前校验验证摘要与实景 E2E 证据（确保空值/占位错误优先于 stale 指纹提示）
    try:
        policy = load_policy(repo.root)
        summary = read_verification_summary(body, root=repo.root, tid=tid)
    except (ValidationError, ctx.TaskDataError) as error:
        sys.exit(f"finish=FAIL：{error}；零写入退出")
    _validate_live_e2e_evidence(tid, task["dir"], summary, policy, repo=repo)

    # 6. review 门禁
    scope = review_scope_fingerprint(
        fm.get("diff_anchor", ""), task["dir"], repo=repo, before_entries=before_entries,
        evidence=summary.get("evidence", {}),
    )
    try:
        review = evaluate_review(task_dir, fm, scope or None)
    except (ReviewDataError, ctx.TaskDataError) as error:
        sys.exit(f"finish=FAIL：review 门禁无法评估：{error}")
    if review["overall"] != "PASS":
        sys.exit(
            f"finish=FAIL：review 门禁未通过 overall={review['overall']} "
            f"review_scope={review['review_scope']} "
            f"missing_disposition={review['missing_disposition'] or '-'} "
            f"ac_review={review['ac_review']} "
            f"ac_review_detail={review['ac_review_detail']} "
            f"next_action={review['next_action']}；零写入退出"
        )

    # 7. 身份与执行权：execution_context 与主仓 ledger 一致，且 owner 持有 running attempt
    try:
        attempt, execution_id = resolve_identity(tid, repo=repo)
        ledger = repo.ledger_path
        record = current_attempt_record(tid, ledger_read(ledger, tid=tid, repo=repo))
    except ctx.TaskDataError as error:
        sys.exit(f"finish=FAIL：{error}；零写入退出")
    if record["state"] != "running" or record.get("owner_id") != args.owner_id:
        sys.exit(
            f"finish=FAIL：attempt={attempt} state={record['state']!r} "
            f"owner_id={record.get('owner_id')!r}，与 --owner-id 不符；零写入退出"
        )

    # 8. 校验最后一轮遗留 fix_ref 并机器生成 handoff.json（progress.md 验证摘要为空或仍是占位时拒绝）
    try:
        legacy_refs = legacy_follow_up_refs(path)
        if legacy_refs:
            staged_entries = git_index_entries(repo.root)
            allowed_drafts = allowed_new_draft_task_dirs(
                before_entries,
                staged_entries,
                {task_dir.name},
                blob_reader=lambda rel, _oid: (repo.root / rel).read_text(encoding="utf-8"),
            )
            base_tasks = {t["tid"]: t for t in scan_tasks_at_ref(head, repo=repo)}
            primary_tasks = {
                t["tid"]: t for t in scan_tasks(repo=repo.primary_context)
            }
            validated_legacy = validate_legacy_disposition_refs(
                tid,
                legacy_refs,
                allowed_new_draft_tids={name.split("_", 1)[0] for name in allowed_drafts},
                existing_tasks={**base_tasks, **primary_tasks},
                allow_existing_done=False,
            )
        else:
            validated_legacy = []
        handoff = build_handoff(
            tid=tid, attempt=attempt, execution_id=execution_id, branch=fm["branch"],
            base_sha=head, spec_source_sha=fm["spec_source_sha"],
            review_scope=scope, summary=summary, root=repo.root,
            owner_dir_name=task_dir.name,
            extra_follow_ups=validated_legacy,
        )
    except (ReviewDataError, ctx.TaskDataError) as error:
        sys.exit(f"finish=FAIL：{error}；零写入退出")
    return {
        "args": args, "message_path": message_path, "note_path": path, "task_dir": task_dir,
        "task_rel": task["dir"], "handoff": handoff, "diff_anchor": head,
        "review_scope": scope, "before_entries": before_entries,
    }


def _accept_finish_txn(
    worktree: Path,
    transaction: dict,
    *,
    accept_tree_drift: bool = False,
    drift_reason: str = "",
    repo=None,
    before_entries=None,
    _verified_commit_sha: str | None = None,
) -> tuple[str, list[str]]:
    """所有 committed 收尾共享验证顺序；任一验证失败都保留 journal 和快照。"""
    from repo_services.commit_txn import finalize, verify_committed_tree

    worktree_resolved = worktree.resolve()
    worktree_repo = (
        repo
        if repo is not None and repo.root.resolve() == worktree_resolved
        else ctx.RepoContext.for_root(worktree)
    )
    if transaction.get("delivery_mode", "standard") == "standard":
        _verify_post_commit_scope(
            transaction["review_scope"], transaction["diff_anchor"], transaction["task_rel"], transaction["tid"],
            repo=worktree_repo,
            before_entries=before_entries,
            ref=_verified_commit_sha or "HEAD",
        )
    commit_sha, drifted = verify_committed_tree(
        worktree,
        transaction,
        accept_tree_drift=accept_tree_drift,
        _verified_commit_sha=_verified_commit_sha,
    )
    if accept_tree_drift and drifted:
        clean_reason = drift_reason.strip()
        if not clean_reason:
            raise ctx.TaskDataError("--accept-tree-drift 必须提供非空 --reason 说明人工核验依据")
        shown = ",".join(drifted[:10]) + (f"(+{len(drifted) - 10})" if len(drifted) > 10 else "")
        append_audit(
            "finish_txn_accept_drift",
            tid=transaction["tid"],
            fr=transaction["expected_tree"][:12],
            to=commit_sha[:12],
            reason=f"mode={transaction['delivery_mode']} paths={shown} | {clean_reason}",
            repo=repo or worktree_repo,
        )
    finalize(worktree)
    return commit_sha, drifted


def _settle_finish_txn_failure(worktree: Path, txn: dict, tid: str, reason: str) -> None:
    """依据 Git 实际状态决定恢复或保留现场；禁止在结果未知时自动回滚。"""
    from repo_services.commit_txn import judge, mark_phase, rollback

    verdict, detail = judge(worktree, txn)
    if verdict == "committed":
        # committed 退出前统一完成验证并清理已完成事务，
        # 避免 journal 残留形成 recovery/run-close 互锁（P1-2）。
        mark_phase(worktree, txn, "committed")
        try:
            _accept_finish_txn(worktree, txn)
        except ctx.TaskDataError as error:
            sys.exit(
                f"finish=FAIL：{reason}\n提交已产生（{detail}）；"
                f"提交事务清理失败（{error}），不回滚，"
                f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 核对并继续收尾；"
                f"收尾完成后用 recovery txn-clear {tid} 清理"
            )
        sys.exit(
            f"finish=FAIL：{reason}\n提交已产生（{detail}）；不回滚，"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 核对并继续收尾"
        )
    if verdict == "unknown":
        sys.exit(
            f"finish=FAIL：{reason}\n提交结果未知（{detail}）；已保留 journal 与现场，"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 判定，禁止盲目重试"
        )
    try:
        problems = rollback(worktree, txn)
    except ctx.TaskDataError as error:
        sys.exit(
            f"finish=FAIL：{reason}\n回滚被拒绝（{error}）；已保留 journal 与现场，"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 判定，禁止盲目重试"
        )
    if problems:
        sys.exit(
            f"finish=FAIL：{reason}\n回滚未完成：{'；'.join(problems)}。"
            f"现场不一致，运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 判定，"
            "勿重复 finish"
        )
    sys.exit(f"finish=FAIL：{reason}\nfinish 自身写入已全部回滚（progress.md、handoff.json、暂存）")


def _settle_stale_finish_txn(tid: str, *, repo) -> None:
    """start/finish 前置：处理遗留提交事务，幂等判定并恢复或阻断（A01）。"""
    from repo_services.commit_txn import judge, load, rollback
    from repo_persistence.git_runner import worktree_paths

    worktree = repo.root.resolve()
    if str(worktree) not in worktree_paths(repo=repo):
        return
    try:
        existing = load(worktree)
    except ctx.TaskDataError as error:
        sys.exit(f"finish=FAIL：{error}；运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}`")
    if existing is None:
        return
    if existing.get("tid") != tid:
        sys.exit(
            f"finish=FAIL：当前 worktree 存在 {existing.get('tid')} 的提交事务残留；"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {existing.get('tid')}`"
        )
    verdict, detail = judge(worktree, existing)
    if verdict == "committed":
        # committed 统一完成 scope 重算，再给出收尾/清理出口（P1-2）。
        _accept_finish_txn(worktree, existing)
        sys.exit(
            f"finish=FAIL：上次提交已产生并验证、事务已清理（{detail}）；不重复提交，"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 继续收尾"
        )
    if verdict == "rollback_safe":
        problems = rollback(worktree, existing)
        if problems:
            sys.exit(
                f"finish=FAIL：恢复上次提交事务失败：{'；'.join(problems)}；"
                f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}`"
            )
        print("提示：已幂等回滚上次中断的提交事务，继续本次 finish", file=sys.stderr)
        return
    sys.exit(
        f"finish=FAIL：上次提交事务结果未知（{detail}）；保留现场，"
        f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 判定，禁止盲目重试"
    )


@control_locked
def _finish_direct_locked(args) -> None:
    """主仓 main 直修收尾：draft -> done[delivery_mode=direct] + 持久事务单次 commit；失败按事务语义恢复。"""
    from repo_services.commit_txn import (
        begin, find_committed_sha, judge, mark_phase, stage, write_file, run_git_commit,
        txn_lock_path,
    )
    from repo_services.finalization import check_finalization
    from repo_persistence.locks import file_lock
    from repo_services.monitoring.artifact_checks import git_tree_entries, git_worktree_entries, validate_task_core_asset_changes
    from repo_services.monitoring.governance import build_direct_handoff
    from repo_persistence.policy import ValidationError, load_policy

    repo = args.repo
    tid = args.tid
    if not ctx.TID_RE.fullmatch(tid):
        sys.exit(f"finish=FAIL：tid 非法：{tid!r}（须四位 t0001~t9999）；零写入退出")
    if getattr(args, "owner_id", None):
        sys.exit("finish=FAIL：--direct 主仓直修不使用 --owner-id；零写入退出")
    require_primary_worktree(repo=repo)
    expected_default = default_branch(repo=repo)
    current_branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], repo=repo)
    if current_branch.returncode != 0 or current_branch.stdout.strip() != expected_default:
        sys.exit(
            f"finish=FAIL：--direct 只能在主仓默认分支 {expected_default!r} 执行"
            f"（当前 {current_branch.stdout.strip()!r}）；零写入退出"
        )

    primary = repo.primary_root.resolve()
    with file_lock(txn_lock_path(primary)):
        _settle_stale_finish_txn(tid, repo=repo)
        in_progress = in_progress_git_operations(root=primary, repo=repo)
        if in_progress:
            sys.exit(
                f"finish=FAIL：当前存在未完成的 Git 操作（{', '.join(in_progress)}）；"
                "先完成或中止该操作后再 finish --direct。零写入退出"
            )

        task, path, fm, body = load_task(tid, repo=repo)
        require_status(fm, "draft")
        covered = task_effective_state(tid, fm, repo=repo)
        if covered:
            sys.exit(f"finish=FAIL：{tid} {covered}；main 副本状态冲突，零写入退出")
        if _task_branch_names(tid, repo=repo):
            sys.exit(f"finish=FAIL：{tid} 存在同名本地分支；--direct 仅用于无分支草稿直修，零写入退出")
        wt_rel = repo.worktree_rel(tid)
        wt_abs = (repo.primary_root / wt_rel).resolve()
        if str(wt_abs) in worktree_paths(repo=repo) or wt_abs.exists():
            sys.exit(f"finish=FAIL：{tid} 存在 worktree {wt_rel}；零写入退出")

        task_dir = path.parent
        if (task_dir / "handoff.json").exists() or (task_dir / "handoff.json").is_symlink():
            sys.exit(f"finish=FAIL：{repo.rel(task_dir / 'handoff.json')} 已存在；零写入退出")
        message_path = _read_and_validate_message_file(args.message_file, task_dir)
        spec_path = task_dir / "task.md"
        if not spec_path.is_file():
            sys.exit(f"finish=FAIL：缺 {repo.rel(spec_path)}；零写入退出")
        spec_text = spec_path.read_text(encoding="utf-8")
        if has_contract_section(spec_text):
            sys.exit(
                f"finish=FAIL：{tid} 的 task.md 已包含 ## 契约区，不能走 --direct 直修；"
                f"请走 promote {tid} + /task-todo-run 标准通道。零写入退出"
            )
        draft_problems, _ = validate_draft_task_documents(spec_text, body)
        if draft_problems:
            sys.exit("finish=FAIL：" + "；".join(draft_problems) + "；零写入退出")
        try:
            policy = load_policy(repo.root)
            check_finalization(repo.root, tid, task_dir)
        except (ValidationError, ValueError) as error:
            sys.exit(f"finish=FAIL：{error}；零写入退出")

        before_entries = git_tree_entries("HEAD", repo=repo)
        after_entries = git_worktree_entries(repo.root, repo=repo)
        try:
            validate_task_core_asset_changes(
                before_entries,
                after_entries,
                {task_dir.name},
                blob_reader=lambda rel, _oid: (repo.root / rel).read_text(encoding="utf-8"),
            )
        except ctx.TaskDataError as error:
            sys.exit(f"finish=FAIL：{error}；零写入退出")

        _check_markdown_format(task_dir, repo=repo)
        _ensure_clean_delivery_staging(task["dir"], repo=repo)

        head = _get_head(repo=repo)
        from repo_services.monitoring.governance import read_verification_summary
        try:
            summary = read_verification_summary(body, root=repo.root, tid=tid)
        except ctx.TaskDataError as error:
            sys.exit(f"finish=FAIL：{error}；零写入退出")
        _validate_live_e2e_evidence(tid, task["dir"], summary, policy, repo=repo)
        try:
            handoff = build_direct_handoff(
                tid=tid, base_sha=head, summary=summary, root=repo.root,
                owner_dir_name=task_dir.name,
            )
        except ctx.TaskDataError as error:
            sys.exit(f"finish=FAIL：{error}；零写入退出")

        txn = begin(
            primary, tid=tid, attempt=0, execution_id="",
            branch=expected_default, diff_anchor=head, review_scope="",
            task_rel=task["dir"], message_file=str(message_path),
            delivery_mode="direct",
        )
        try:
            new_fm = _closed_task_front_matter(
                fm, "done", None, worktree_cleared=True, repo=repo,
                delivery_mode="direct",
            )
            new_body = _append_impl_note_entry(
                body, f"finished: draft -> done (delivery_mode=direct; base={head[:12]})"
            )
            write_file(primary, txn, ctx.PROGRESS_FILE, dump_front_matter(new_fm) + "\n" + new_body)
            write_file(
                primary, txn, "handoff.json",
                json.dumps(handoff, ensure_ascii=False, indent=2) + "\n",
            )
            stage(primary, txn)
            committed = run_git_commit(primary, str(message_path))
        except (SystemExit, OSError, ctx.TaskDataError, subprocess.SubprocessError) as error:
            detail = error.code if isinstance(error, SystemExit) else error
            _settle_finish_txn_failure(primary, txn, tid, str(detail))
        if committed.returncode != 0:
            detail = (committed.stderr.strip() or committed.stdout.strip())[-1500:]
            _settle_finish_txn_failure(
                primary, txn, tid,
                f"git commit 失败（pre-commit / commit-msg hook 拒绝或其它原因）：\n{detail}",
            )
        verdict, detail = judge(primary, txn)
        if verdict != "committed":
            sys.exit(
                f"finish=FAIL：提交无法认领（{detail}）；保留 journal 与快照，"
                f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 核查"
            )
        mark_phase(primary, txn, "committed")
        try:
            _accept_finish_txn(primary, txn, repo=repo)
        except ctx.TaskDataError as error:
            hint = (
                ""
                if "recovery txn-clear" in str(error)
                else f"；运行 `python3 .repo_template/scripts/task.py recovery txn-clear {tid}`"
            )
            sys.exit(f"finish=FAIL：直修提交已验证，事务清理失败（{error}）{hint}")
        print(f"finish=OK {tid} mode=direct commit={_get_head(repo=repo)}")


def cmd_finish(args):
    """done 原子收尾：标准 worktree 提交事务，或 --direct 主仓草稿直修单提交。"""
    if getattr(args, "direct", False):
        _finish_direct_locked(args)
        return
    if not (getattr(args, "owner_id", None) or "").strip():
        sys.exit("finish=FAIL：标准通道 finish 必须传 --owner-id（主仓直修请传 --direct）")
    _finish_standard_locked(args)


@control_locked
def _finish_standard_locked(args) -> None:
    """标准通道收尾与其它控制面写命令同域互斥（控制锁外层、txn 锁内层，与 direct 同序）。"""
    from repo_services.commit_txn import (
        begin, find_committed_sha, judge, mark_phase, stage, write_file, run_git_commit,
        txn_lock_path,
    )
    from repo_persistence.locks import file_lock

    repo = args.repo
    tid = args.tid
    if not ctx.TID_RE.fullmatch(tid):
        sys.exit(f"finish=FAIL：tid 非法：{tid!r}（须四位 t0001~t9999）；零写入退出")
    worktree = repo.root.resolve()
    # settle → precheck → begin → commit → finalize 全程互斥，消除 TOCTOU（DS L209）。
    with file_lock(txn_lock_path(worktree)):
        # 遗留提交事务必须先于任何前置检查处理：现场可能处于半写状态。
        _settle_stale_finish_txn(tid, repo=repo)
        plan = _finish_prechecks(args)
        message_path = plan["message_path"]

        attempt, execution_id = plan["handoff"]["attempt"], plan["handoff"]["execution_id"]
        txn = begin(
            worktree, tid=tid, attempt=attempt, execution_id=execution_id,
            branch=plan["handoff"]["branch"], diff_anchor=plan["diff_anchor"],
            review_scope=plan["review_scope"], task_rel=plan["task_rel"],
            message_file=str(message_path),
            delivery_mode="standard",
        )

        try:
            fm, body = parse_front_matter(plan["note_path"])
            fm = _closed_task_front_matter(
                fm, "done", None, worktree_cleared=True, repo=repo,
                delivery_mode="standard",
            )
            write_file(worktree, txn, ctx.PROGRESS_FILE, dump_front_matter(fm) + "\n" + body)
            write_file(
                worktree, txn, "handoff.json",
                json.dumps(plan["handoff"], ensure_ascii=False, indent=2) + "\n",
            )
            stage(worktree, txn)
            committed = run_git_commit(worktree, str(message_path))
        except (SystemExit, OSError, ctx.TaskDataError, subprocess.SubprocessError) as error:
            detail = error.code if isinstance(error, SystemExit) else error
            _settle_finish_txn_failure(worktree, txn, tid, str(detail))
        if committed.returncode != 0:
            detail = (committed.stderr.strip() or committed.stdout.strip())[-1500:]
            _settle_finish_txn_failure(
                worktree, txn, tid,
                f"git commit 失败（pre-commit / commit-msg hook 拒绝或其它原因）：\n{detail}",
            )
        committed_sha, detail = find_committed_sha(worktree, txn)
        if committed_sha is None:
            _, jdetail = judge(worktree, txn)
            sys.exit(f"finish=FAIL：提交无法认领（{detail or jdetail}）；保留 journal 与快照，按 recovery inspect {tid} 核查")
        mark_phase(worktree, txn, "committed")
        try:
            _accept_finish_txn(
                worktree,
                txn,
                repo=repo,
                before_entries=plan["before_entries"],
                _verified_commit_sha=committed_sha,
            )
        except ctx.TaskDataError as error:
            hint = (
                ""
                if "recovery txn-clear" in str(error)
                else f"；运行 `python3 .repo_template/scripts/task.py recovery txn-clear {tid}`"
            )
            sys.exit(f"finish=FAIL：实现提交已验证，事务清理失败（{error}）{hint}")
        print(f"finish=OK {tid} commit={committed_sha}")
