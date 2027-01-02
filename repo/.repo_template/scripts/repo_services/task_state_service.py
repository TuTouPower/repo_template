"""Task drop, rewind, and finish-unwind state services."""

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
from repo_services.execution_service import _close_task


@control_locked
def cmd_drop(args):
    repo = args.repo
    if not ctx.TID_RE.fullmatch(args.tid):
        sys.exit(f"tid 非法：{args.tid!r}")
    resolution = getattr(args, "resolution", None)
    if resolution not in ctx.VALID_DROP_RESOLUTIONS:
        sys.exit(f"drop --resolution 非法：{resolution!r}（须为 {ctx.VALID_DROP_RESOLUTIONS}）")
    reason = (args.reason or "").strip()
    if not reason:
        sys.exit("drop 必须提供非空 --reason")
    references = task_schedule_references(args.tid, repo=repo)
    if references:
        sys.exit(
            f"{args.tid} 仍被调度图引用：{', '.join(references)}；"
            "先用 task.py edit 清理依赖/冲突引用后再 drop"
        )
    _close_task(
        args,
        "dropped",
        f"dropped({resolution}): {reason}",
        repo=repo,
        resolution=resolution,
        impl_note=f"dropped ({resolution}): {reason}",
    )


@control_locked
def cmd_rewind(args):
    from repo_services.attempts import current_attempt_record, overlapping_attempts, rewind_attempt
    from repo_services.control import _resolve_session_id, _unbind_statusline
    from repo_persistence.ledger_store import ledger_read

    repo = args.repo
    if not ctx.TID_RE.fullmatch(args.tid):
        sys.exit(f"tid 非法：{args.tid!r}")
    reason = (args.reason or "").strip()
    if not reason:
        sys.exit("rewind 必须提供非空 --reason")
    task, path, fm, body = load_task(args.tid, repo=repo)
    primary_fm = dict(fm)
    primary_body = body
    worktree_rel = repo.effective_worktree(fm)
    worktree = (repo.root / worktree_rel).resolve()

    # 新 run-begin 不回写 main；从主仓 rewind 时读取登记 worktree 中的 active/dropped 状态。
    from_worktree = False
    if fm["status"] == "todo" and str(worktree) in worktree_paths(repo=repo):
        worktree_note = worktree / task["dir"] / ctx.PROGRESS_FILE
        if worktree_note.is_file():
            worktree_fm, worktree_body = parse_front_matter(worktree_note)
            if worktree_fm.get("status") in ("active", "dropped"):
                fm = worktree_fm
                body = worktree_body
                from_worktree = True

    effective = fm["status"]
    recorded = primary_fm["status"]
    if effective in ("draft", "parked"):
        sys.exit(f"{args.tid} 已是 {effective}，无可撤回")

    if effective == "todo":
        require_primary_worktree(repo=repo)
        requested_to = getattr(args, "to", None)
        if requested_to is not None and requested_to != "todo":
            sys.exit(f"{args.tid} 当前已是 todo，账本补闭合仅支持目标 todo；收到 --to {requested_to!r}")
        events = ledger_read(tid=args.tid, repo=repo)
        current_record = current_attempt_record(args.tid, events)
        if current_record is None or current_record["state"] == "rewound":
            sys.exit(f"{args.tid} 已是 {effective}，无可撤回")
        if overlapping_attempts(args.tid, events):
            sys.exit(
                f"rewind 拒绝：{args.tid} 存在 overlapping attempt；"
                f"请先运行 `python3 .repo_template/scripts/task.py recovery inspect {args.tid}` 核查"
            )
        report = current_record.get("report") or {}
        if (
            current_record["state"] == "integrated"
            or current_record.get("terminal_status") == "completed"
            or report.get("status") == "done"
        ):
            sys.exit(
                f"rewind 拒绝：{args.tid} 当前 attempt={current_record['attempt']} 已完成或已集成，禁止 rewind"
            )
        residual_branches = _task_branch_names(args.tid, repo=repo)
        if residual_branches:
            sys.exit(
                f"rewind 拒绝：{args.tid} 仍存在本地分支 {', '.join(residual_branches)}；"
                "请先核查该分支是否含需保留提交并手动处理后再补闭合账本"
            )
        if os.path.lexists(repo.primary_root / worktree_rel) or str(worktree) in worktree_paths(repo=repo):
            sys.exit(
                f"rewind 拒绝：{args.tid} 仍存在 worktree 路径 {worktree_rel}；"
                f"请先运行 `python3 .repo_template/scripts/task.py recovery inspect {args.tid}` 核查"
            )
        if not args.yes:
            print(
                f"WARNING: {args.tid} 主仓已为 todo 且无 worktree/分支，但账本留有未撤回 "
                f"attempt #{current_record['attempt']}（state={current_record['state']}）；"
                "继续将把该 attempt 记账为 rewound（后续 run-begin 将分配新 attempt）。继续？(y/N)",
                file=sys.stderr,
            )
            try:
                answer = input()
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                sys.exit("rewind aborted by user")
        rewind_attempt(
            args.tid,
            from_status="todo",
            to_status="todo",
            reason=reason,
            branch_retained=False,
            repo=repo,
        )
        session_id = _resolve_session_id(None)
        if session_id:
            _unbind_statusline(repo, current_record.get("owner_id", ""), args.tid, session_id)
        try:
            append_audit(
                "rewind",
                tid=args.tid,
                fr=f"ledger:{current_record['state']}",
                to="todo",
                reason=reason,
                repo=repo,
            )
        except ctx.TaskDataError as error:
            sys.exit(
                f"rewind 账本已闭合（attempt #{current_record['attempt']} -> rewound），"
                f"但审计写入失败（{error}）；请人工补记审计"
            )
        print(
            f"{args.tid} status=todo (rewound ledger attempt #{current_record['attempt']} -> rewound)"
        )
        return

    targets = ctx.REWIND_TARGETS.get(effective)
    if targets is None:
        sys.exit(
            f"{args.tid} status={effective}；rewind 只处理 {tuple(ctx.REWIND_TARGETS)}。"
            "done 不可 rewind；review 失效的修复见 recovery"
            "（amend 补审进同一实现 commit），禁止 rewind/reserve 新 attempt。"
        )
    requested_to = getattr(args, "to", None)
    if requested_to is not None and requested_to not in targets:
        sys.exit(f"{args.tid} status={effective} 只能 rewind 到 {targets}；收到 --to {requested_to!r}")

    require_primary_worktree(repo=repo)

    # 删 worktree/分支前先校验账本完整性与可撤回门禁（fail-closed）
    events = ledger_read(tid=args.tid, repo=repo)
    if overlapping_attempts(args.tid, events):
        sys.exit(
            f"rewind 拒绝：{args.tid} 存在 overlapping attempt；"
            f"请先运行 `python3 .repo_template/scripts/task.py recovery inspect {args.tid}` 核查"
        )
    current_record = current_attempt_record(args.tid, events)
    if current_record is not None:
        if current_record["state"] == "integrated":
            sys.exit(f"rewind 拒绝：{args.tid} 当前 attempt={current_record['attempt']} 已 integrated，禁止 rewind")
        report = current_record.get("report") or {}
        if current_record.get("terminal_status") == "completed" or report.get("status") == "done":
            sys.exit(
                f"rewind 拒绝：{args.tid} 当前 attempt={current_record['attempt']} 已完成（completed/done），禁止 rewind；"
                "未合入主干的修复请走 recovery reopen"
            )

    has_wt_or_branch = (
        effective == "active"
        or from_worktree
        or bool(fm.get("branch"))
        or bool(fm.get("worktree"))
        or (bool(worktree_rel) and str(worktree) in worktree_paths(repo=repo))
    )

    spec_path = path.parent / "task.md"
    spec_text_primary = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
    if effective == "active":
        target = "todo"
    else:
        # dropped：根据目标契约完整性差异化判定 draft / todo
        contract_ok = False
        contract_problems: list[str] = []
        if has_contract_section(spec_text_primary):
            contract_problems, _ = validate_task_documents(
                spec_text_primary, primary_body if from_worktree else body,
                creation=True, repo=repo,
            )
            contract_ok = not contract_problems
        if requested_to is None:
            target = "todo" if contract_ok else "draft"
        else:
            target = requested_to
            if target == "todo" and not contract_ok:
                detail = (
                    "；".join(contract_problems) if contract_problems
                    else "task.md 缺 ## 契约区，仅含草稿结构"
                )
                sys.exit(
                    f"rewind=FAIL：{args.tid} 不具备完整合法契约，只能 rewind 到 draft（原因：{detail}）"
                )

    wt_msg = ""
    retained_note = ""
    ledger_closed = False
    if has_wt_or_branch:
        branch = fm.get("branch", "")
        registered_branch = worktree_paths(repo=repo).get(str(worktree))
        if str(worktree) in worktree_paths(repo=repo):
            if branch and registered_branch and registered_branch != branch:
                sys.exit(
                    f"{worktree_rel} 登记分支为 {registered_branch!r}，"
                    f"与 {args.tid} front matter 分支 {branch!r} 不符；"
                    "拒绝强制移除其他分支的 worktree"
                )
        dirty = porcelain_entries(worktree, repo=repo) if worktree.is_dir() else []
        anchor = fm.get("diff_anchor", "")
        own_commits = False
        if branch and anchor:
            r = _git(["rev-list", "--count", f"{anchor}..{branch}"], repo=repo)
            own_commits = r.returncode != 0 or r.stdout.strip() != "0"
        if (dirty or own_commits) and not args.yes:
            details = []
            if dirty:
                details.append(f"worktree 有 {len(dirty)} 项未提交改动")
            if own_commits:
                details.append(f"分支 {branch!r} 有当前 task commit")
            print(
                f"WARNING: {'；'.join(details)}；rewind 会丢弃 worktree 改动并使未合并分支游离。\n"
                f"分支 {branch!r} 将保留。恢复方式：\n"
                f"  - 继续用旧分支：git worktree add {worktree_rel} {branch}\n"
                f"  - 或删除后重来：git branch -D {branch}\n"
                "继续？(y/N)",
                file=sys.stderr,
            )
            try:
                answer = input()
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                sys.exit("rewind aborted by user")
        removed, wt_msg = discard_worktree(worktree_rel, repo=repo, tid=args.tid)
        if not removed:
            sys.exit(f"{wt_msg}\nrewind 中止：worktree 未清理时不能回到 {target}")
        branch_match = ctx.TASK_BRANCH_RE.fullmatch(branch) if branch else None
        branch_ours = bool(branch_match and branch_match.group(1) == args.tid)
        if branch and not own_commits and branch_ours:
            result = _git(["branch", "-D", branch], repo=repo)
            if result.returncode != 0:
                print(
                    f"WARNING: 删除分支 {branch!r} 失败（{result.stderr.strip()}）；"
                    f"请手动执行 git branch -D {branch}", file=sys.stderr
                )
        elif branch:
            retained_note = (
                f"分支 {branch!r} 不属于 {args.tid}，已保留待人工处理"
                if not branch_ours
                else f"分支 {branch!r} 含未合并提交，已保留待人工处理"
            )
            print(
                f"WARNING: {retained_note}；重新 run-begin 前需人工决定复用或删除"
                f"（git branch -D {branch}）",
                file=sys.stderr,
            )
        if current_record is not None and current_record["state"] != "rewound":
            rewind_attempt(
                args.tid,
                from_status=effective,
                to_status=target,
                reason=reason,
                branch_retained=bool(retained_note),
                repo=repo,
            )
            ledger_closed = True
            session_id = _resolve_session_id(None)
            if session_id:
                _unbind_statusline(repo, current_record.get("owner_id", ""), args.tid, session_id)
        fm = primary_fm
        body = primary_body

    fm["branch"] = ""
    fm["worktree"] = ""
    fm["diff_anchor"] = ""
    fm["spec_source_sha"] = ""
    fm["delivery_mode"] = ""
    fm["resolution"] = ""
    if target == "draft":
        fm["review_level"] = ""
        fm["depends_on"] = ""
        fm["conflicts_with"] = ""
    elif not fm.get("review_level"):
        fm["review_level"] = ctx.DEFAULT_REVIEW_LEVEL

    fm["status"] = target
    if effective == recorded:
        transition = f"{effective} -> {target}"
    else:
        transition = (
            f"effective={effective} -> {target}（main 记录为 {recorded}）"
        )
    note_suffix = f"；{retained_note}" if retained_note else ""
    append_note(fm, f"rewound: {transition}; {reason}{note_suffix}")
    body = _append_impl_note_entry(body, f"rewound: {transition}; {reason}{note_suffix}")
    try:
        append_audit("rewind", tid=args.tid, fr=effective, to=target, reason=reason, repo=repo)
    except ctx.TaskDataError as error:
        append_note(fm, f"rewind audit failed: {error}")
        if recorded == target:
            state_hint = f"main 记录已是 {recorded}，重试会以「已是 {target}」退出"
        else:
            state_hint = f"{ctx.PROGRESS_FILE} 仍为 {effective}"
        try:
            write_front_matter(path, fm, body)
        except (OSError, ctx.TaskDataError) as write_error:
            sys.exit(
                f"rewind 审计写入失败（{error}）；{state_hint}；"
                f"结果写回 {ctx.PROGRESS_FILE} 也失败（{write_error}）。"
                "worktree/分支可能已清理，请人工核查后补记审计与状态"
            )
        sys.exit(
            f"rewind 审计写入失败（{error}）；{state_hint}；"
            f"已把 rewind 结果与审计失败写入 {ctx.PROGRESS_FILE} 供追溯，"
            "本次不会自动补审计，请人工补记"
        )
    try:
        write_front_matter(path, fm, body)
    except (OSError, ctx.TaskDataError) as error:
        append_audit(
            "rewind_failed", tid=args.tid, fr=target, to=effective,
            reason=f"write_front_matter failed: {error}", repo=repo,
        )
        sys.exit(
            f"rewind 状态写入失败（{error}）；权威状态仍处 {effective}，审计已记录失败标记，请排查原因后重试"
        )
    if not ledger_closed and current_record is not None and current_record["state"] != "rewound":
        rewind_attempt(
            args.tid,
            from_status=effective,
            to_status=target,
            reason=reason,
            branch_retained=bool(retained_note),
            repo=repo,
        )
        session_id = _resolve_session_id(None)
        if session_id:
            _unbind_statusline(repo, current_record.get("owner_id", ""), args.tid, session_id)
    print(
        f"{args.tid} status={target} (rewound from {effective})"
        f"{'; ' + wt_msg if wt_msg else ''}"
        f"{'; ' + retained_note if retained_note else ''}"
    )


@control_locked
def cmd_finish_unwind(args):
    repo = args.repo
    """撤销与 review 内容不一致的实现 commit：分支退回实现基点，progress 还原 active。

    只处理 recovery `review_mismatch` 现场：attempt 为 running、恰好一个实现 commit、
    tip 重算指纹与 handoff.review_scope 不一致、无后继分支、report 未写入 done、
    worktree 干净。撤销后重新 review 再 finish；禁止用 rewind/amend 处理此类现场。
    """
    from repo_services.attempts import current_attempt_record, resolve_identity
    from repo_persistence.ledger_store import ledger_read
    from repo_services.monitoring.integrate_ready import verify_integrate_ready
    from repo_services.monitoring.review_scope import resolve_implementation_commit
    from repo_persistence.task_store import discover_effective_tasks
    require_primary_worktree(repo=repo)
    tid = args.tid
    try:
        attempt, execution_id = resolve_identity(tid, args.attempt, args.execution_id, repo=repo)
    except ctx.TaskDataError as error:
        sys.exit(str(error))
    record = current_attempt_record(tid, ledger_read(repo=repo))
    if record is None:
        sys.exit(f"{tid} 无 attempt 记录；按 recovery 判定处理，不撤销")
    report = (record.get("report") or {})
    if report.get("status") == "done":
        sys.exit(f"{tid} report 已写入 done；实现 commit 不可撤销，停止并人工核查")
    # 正常主路径下 run-close 门禁失败不写 terminal；terminal 已关闭又无 report 只会来自
    # 手工 attempt terminal，撤销后 task 回 active 将无路可走，此处直接拒绝。
    if record["state"] != "running":
        sys.exit(f"{tid} attempt state={record['state']!r}；recovery unwind 只处理 running 现场，停止并人工核查")
    effective = discover_effective_tasks(repo=repo).get(tid)
    if effective is None:
        sys.exit(f"{tid} 不存在")
    branch = effective.get("branch") or f"{tid}_{effective['slug']}"
    worktree = (repo.root / repo.worktree_rel(tid)).resolve()
    from repo_services.commit_txn import (load as load_finish_txn, judge as judge_finish_txn,
                             finalize as finalize_finish_txn, txn_lock_path)
    from repo_persistence.locks import file_lock
    with file_lock(txn_lock_path(worktree)):
        registered = worktree_paths(repo=repo).get(str(worktree))
        if registered is None:
            sys.exit(f"{tid} 无登记 worktree；按 recovery 判定处理，不撤销")
        if registered != branch:
            sys.exit(f"{tid} 登记分支 {registered!r} 与 task ownership {branch!r} 不符；停止并报告")
        transaction = load_finish_txn(worktree)
        if transaction is not None and judge_finish_txn(worktree, transaction)[0] != "committed":
            sys.exit("recovery unwind 拒绝：遗留事务无法认领，保留 journal 与快照")
        task_dir = worktree / effective["dir"]
        try:
            wt_fm, wt_body = parse_front_matter(task_dir / ctx.PROGRESS_FILE)
        except (OSError, ctx.TaskDataError) as error:
            sys.exit(f"{tid} worktree 进展无法解析（{error}）；停止并人工核查")
        if wt_fm.get("status") != "done":
            sys.exit(f"{tid} worktree 进展 status={wt_fm.get('status')!r}；只有 done 且提交偏离时可撤销")
        diff_anchor = wt_fm.get("diff_anchor") or ""
        head = _git(["rev-parse", "HEAD"], root=worktree)
        if head.returncode != 0:
            sys.exit(f"{tid} worktree HEAD 无法解析：{head.stderr.strip()}")
        tip_sha = head.stdout.strip()
        if tip_sha == diff_anchor:
            sys.exit(f"{tid} 分支 tip 已在 diff_anchor，无实现 commit 可撤销；按 recovery 判定处理")
        try:
            _, effective_base = resolve_implementation_commit(tip_sha, diff_anchor, repo=repo)
        except ctx.TaskDataError as error:
            sys.exit(f"{tid} 分支形状不符（{error}）；只有恰好一个实现 commit 时可撤销")
        try:
            _, committed_fm, _ = load_task_at_ref(tid, tip_sha, repo=repo)
            committed = json.loads(git_text_at_ref(tip_sha, f"{effective['dir']}/handoff.json", repo=repo))
            handoff = json.loads((task_dir / "handoff.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError, TypeError, ctx.TaskDataError) as error:
            sys.exit(f"{tid} tip 执行回执无法核验（{error}）；停止并人工核查")
        expected = {"tid": tid, "branch": branch, "status": "done",
                    "attempt": attempt, "execution_id": execution_id, "base_sha": diff_anchor}
        if (
            any(handoff.get(key) != value for key, value in expected.items())
            or committed != handoff or committed_fm.get("status") != "done"
        ):
            sys.exit(f"{tid} tip 未包含当前 handoff；现场与 ledger 不一致，停止并人工核查")
        verdict, kind, detail = verify_integrate_ready(tid, attempt, execution_id, repo=repo)
        if verdict == "ready":
            sys.exit(f"{tid} 门禁已通过，无需撤销；按正常流程 run-close")
        if kind not in {"review_scope_mismatch", "finish_tree_mismatch"}:
            sys.exit(f"{tid} 当前失败不是内容不一致（{detail}）；按 recovery 判定处理，不撤销")
        listing = _git(["branch", "--format=%(refname:short)"], repo=repo)
        if listing.returncode != 0:
            sys.exit(f"无法列出分支：{listing.stderr.strip()}")
        for other in [name.strip() for name in listing.stdout.splitlines() if name.strip()]:
            if other == branch:
                continue
            if is_ancestor(tip_sha, other, repo=repo):
                sys.exit(f"已有后继分支 {other!r} 包含当前 tip；撤销会使其悬空，停止并报告")
        dirty = porcelain_entries(worktree, repo=repo)
        if dirty:
            sys.exit(f"worktree 有 {len(dirty)} 项未提交改动：{', '.join(dirty[:5])}；先恢复干净再撤销")
        reset = _git(["reset", "--soft", effective_base], root=worktree)
        if reset.returncode != 0:
            sys.exit(f"{tid} git reset --soft 失败（{reset.stderr.strip()}）；分支未动，人工核查后重试")
        wt_fm = dict(wt_fm)
        wt_fm["status"] = "active"
        # 实现基点已前移（多出提交已合主干）时同步 diff_anchor，保证重做 finish 的
        # HEAD==diff_anchor 与新 handoff.base_sha 以有效基点为准；正常形状下相等。
        wt_fm["diff_anchor"] = effective_base
        # _close_task 在 done 写入时清空了 worktree 归属并写入 delivery_mode；
        # 撤销后必须恢复 worktree 归属并清空 delivery_mode，否则 active 状态校验或 finish 拒绝。
        wt_fm["worktree"] = repo.worktree_rel(tid)
        wt_fm["delivery_mode"] = ""
        append_note(wt_fm, f"recovery-unwind: 撤销与 review 不一致的实现 commit {tip_sha[:12]}，回到 active 重做（{args.reason}）")
        wt_body = _append_impl_note_entry(
            wt_body, f"recovery-unwind: 撤销实现 commit {tip_sha[:12]} 回到 active（{args.reason}）"
        )
        try:
            write_front_matter(task_dir / ctx.PROGRESS_FILE, wt_fm, wt_body)
        except (OSError, ctx.TaskDataError) as error:
            sys.exit(
                f"{tid} 分支已退回 {effective_base[:12]}，但 {ctx.PROGRESS_FILE} 写回 active 失败（{error}）；"
                "手动把 status 改回 active 后重新 review 再 finish"
            )
        try:
            append_audit("finish_unwind", tid=tid, fr="done", to="active", reason=args.reason, repo=repo)
        except ctx.TaskDataError as error:
            sys.exit(
                f"{tid} 已撤销且进展已回 active，仅审计缺失（{error}）；"
                "人工补记审计后重新 review 再 finish"
            )
        if transaction is not None:
            finalize_finish_txn(worktree)
        print(
            f"{tid} 已撤销实现 commit {tip_sha[:12]}：分支退回 {effective_base[:12]}，进展回到 active。"
            "旧 handoff.json 仍暂存于 worktree，finish 会重新生成，无需手动处理。"
            "后续：重新 review（报告须对应当前内容），再跑 finish；禁止 amend 旧 commit。"
        )
