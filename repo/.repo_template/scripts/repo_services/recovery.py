"""Read-only recovery classification. Never reserve, commit, finish, or remove files."""
import json
import sys

from repo_persistence import context as ctx
from repo_services.attempts import current_attempt_record, execution_context_path, overlapping_attempts, validate_execution_context
from repo_persistence.markdown import parse_front_matter
from repo_persistence.git_runner import run_git, is_ancestor, require_primary_worktree, worktree_paths
from repo_persistence.ledger_store import ledger_read
from repo_persistence.locks import control_locked
from repo_services.monitoring.integrate_ready import verify_integrate_ready
from repo_services.monitoring.review_scope import resolve_implementation_commit
from repo_persistence.task_location import load_task_at_ref
from repo_persistence.task_store import discover_effective_tasks, git_text_at_ref


def recovery_state(tid: str, *, repo) -> dict:
    require_primary_worktree(repo=repo)
    corrupt_detail = ""
    try:
        tasks = discover_effective_tasks(repo=repo)
    except ctx.TaskDataError as error:
        # 现场损坏时仍允许 recovery 依据持久 journal 给出诊断，不伪装为正常状态（A05）。
        tasks = discover_effective_tasks(allow_corrupt=True, repo=repo)
        corrupt_detail = str(error)
    task = tasks.get(tid)
    if task is None:
        raise ctx.TaskDataError(f"{tid} 不存在")
    events = ledger_read(repo=repo)
    record = current_attempt_record(tid, events)
    state = {"tid": tid, "phase": "needs_attention", "action": "停止并报告状态冲突"}
    txn_committed = False
    txn_drifted_paths: list[str] = []
    txn_committed_sha = ""
    if record:
        state.update({name: record[name] for name in ("attempt", "execution_id")})
        state["owner_id"] = record.get("owner_id", "")
    if overlapping_attempts(tid, events):
        state["action"] = "停止：存在 overlapping attempt，不猜 identity"
        return state
    worktree = (repo.primary_root / repo.worktree_rel(tid)).resolve()
    registered_branch = worktree_paths(repo=repo).get(str(worktree))
    branch = task.get("branch") or f"{tid}_{task['slug']}"
    state.update(branch=branch, worktree=str(worktree))

    clear_hint = (
        f"；收尾完成后运行 `python3 .repo_template/scripts/task.py recovery txn-clear {tid}` "
        "清理已完成事务"
    )

    def phase(value: str, action: str) -> dict:
        state.update(phase=value, action=action)
        if txn_committed:
            state["finish_txn"] = "committed"
            state["action"] += clear_hint
        return state

    if registered_branch and worktree.is_dir():
        from repo_services.commit_txn import (
            committed_tree_drift,
            find_committed_sha,
            judge as judge_txn,
            load as load_txn,
        )

        try:
            txn = load_txn(worktree)
        except ctx.TaskDataError as error:
            return phase("finish_txn_corrupt", f"提交事务 journal 损坏：{error}；人工核查后清理")
        if txn is not None:
            verdict, detail = judge_txn(worktree, txn)
            # committed 不短路：落入常规状态判定，给出 committed_unreported /
            # reported_uncleaned / review_mismatch / finish_txn_tree_drifted 等准确 phase（P1-2）。
            if verdict == "committed":
                commit_sha, _ = find_committed_sha(worktree, txn)
                txn_committed_sha = commit_sha or ""
                if commit_sha:
                    try:
                        txn_drifted_paths = committed_tree_drift(worktree, txn, commit_sha)
                    except ctx.TaskDataError:
                        txn_drifted_paths = ["<unknown>"]
                txn_committed = not txn_drifted_paths
            else:
                actions = {
                    "rollback_safe": "HEAD 未前进且现场未变；重跑 finish 会先幂等回滚该事务再继续",
                    "unknown": "提交结果未知或现场被外部修改；保留 journal，人工核查 HEAD、git log 与工作区后决定",
                }
                return phase(f"finish_txn_{verdict}", f"{detail}；{actions[verdict]}")
    if task.get("status") == "corrupt":
        return phase("corrupt", corrupt_detail or task.get("note") or "现场数据损坏；人工核查后处理")

    if not registered_branch:
        from repo_services.commit_txn import (
            committed_tree_drift,
            find_committed_sha,
            judge as judge_txn,
            load as load_txn,
        )

        primary = repo.primary_root.resolve()
        try:
            primary_txn = load_txn(primary)
        except ctx.TaskDataError as error:
            return phase("finish_txn_corrupt", f"提交事务 journal 损坏：{error}；人工核查后清理")
        if primary_txn is not None and primary_txn.get("tid") == tid:
            verdict, detail = judge_txn(primary, primary_txn)
            if verdict == "committed":
                commit_sha, _ = find_committed_sha(primary, primary_txn)
                if not commit_sha:
                    return phase(
                        "finish_txn_unknown",
                        f"{detail}；无法定位直修提交；保留 journal，人工核查后决定",
                    )
                try:
                    drifted = committed_tree_drift(primary, primary_txn, commit_sha)
                except ctx.TaskDataError as error:
                    return phase(
                        "finish_txn_unknown",
                        f"{detail}；{error}；保留 journal，人工核查后决定",
                    )
                if not drifted:
                    txn_committed = True
                else:
                    state["finish_txn"] = "committed_tree_drifted"
                    state["committed_sha"] = commit_sha
                    state["drifted_paths"] = drifted
                    shown = ", ".join(drifted[:10]) + (f" 等共 {len(drifted)} 项" if len(drifted) > 10 else "")
                    return phase(
                        "finish_txn_tree_drifted",
                        f"{detail}；落盘提交 {commit_sha[:12]} 的 tree 偏离事务期望"
                        f"（漂移路径：{shown}；常见原因：消费仓自动格式化提交钩子改写文件）。"
                        f"核验该提交内容与测试无误后，运行 "
                        f"`python3 .repo_template/scripts/task.py recovery txn-clear {tid} "
                        "--accept-tree-drift --reason <核验说明>` 确认并清理 journal",
                    )
            else:
                rerun_cmd = "finish --direct" if primary_txn.get("delivery_mode") == "direct" else "finish"
                actions = {
                    "rollback_safe": f"HEAD 未前进且现场未变；重跑 {rerun_cmd} 会先幂等回滚该事务再继续",
                    "unknown": "提交结果未知或现场被外部修改；保留 journal，人工核查 HEAD、git log 与工作区后决定",
                }
                return phase(f"finish_txn_{verdict}", f"{detail}；{actions[verdict]}")
        if task["status"] in ctx.TERMINAL_STATUSES and (
            not record or record["state"] in ("integrated", "rewound")
        ):
            return phase("integrated_or_terminal", "检查 Git merge 状态和 integrated 记录；不重复执行")
        if record:
            if record["state"] == "rewound":
                if task["status"] == "todo":
                    branch_exists = (
                        run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo=repo).returncode == 0
                    )
                    if branch_exists:
                        state["action"] = (
                            f"停止：上次 attempt 已由 rewind 撤回，但本地分支 {branch!r} 含保留提交；"
                            f"核查该分支后执行 `git branch -D {branch}` 删除旧分支，再运行 run-begin"
                        )
                        return state
                    return phase(
                        "pending",
                        "上次 attempt 已由 rewind 撤回，现场干净；可直接 run-begin（建分支与 worktree + 分配新 attempt + claim）",
                    )
                if task["status"] in ctx.UNSCHEDULED_STATUSES:
                    state["action"] = (
                        f"已由 rewind 撤回至未排期状态 {task['status']}；如需执行，先 promote 为 todo 再 run-begin"
                    )
                    return state
            verdict, _kind, detail = verify_integrate_ready(
                tid, record["attempt"], record["execution_id"], repo=repo
            )
            report = record.get("report") or {}
            if verdict == "ready" and record.get("terminal_status") == "completed" and report.get("status") == "done":
                return phase(
                    "closed",
                    "保留分支作下一 --base；整链完成后询问合并授权；"
                    f"若合并全量门禁检出真实缺陷，先 git merge --abort，再运行 "
                    f"`python3 .repo_template/scripts/task.py recovery reopen {tid} --owner-id <会话> --reason <原因>` 受控重开修复",
                )
            branch_exists = (
                run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo=repo).returncode == 0
            )
            if (
                task["status"] == "todo"
                and not branch_exists
                and record["state"] != "integrated"
                and record.get("terminal_status") != "completed"
                and report.get("status") != "done"
            ):
                state["action"] = (
                    f"停止：无登记 worktree，{detail}，且账本留有未撤回 attempt #{record['attempt']}"
                    f"（state={record['state']}）；若确认该 attempt 已放弃（如旧版 rewind 或外部清理），"
                    f"运行 `python3 .repo_template/scripts/task.py rewind {tid} --yes --reason <原因>` "
                    "审计闭合账本后再 run-begin；否则请核查备份"
                )
                return state
            state["action"] = f"停止：无登记 worktree，{detail}"
            return state
        if task["status"] == "todo":
            return phase("pending", "run-begin（建分支与 worktree + reserve + claim）；若同名分支残留则先处理所有权")
        return state
    if registered_branch != branch:
        state["action"] = "停止：登记 worktree 分支与 task ownership 不符"
        return state
    task_dir = worktree / task["dir"]
    state["task_dir"] = str(task_dir)
    try:
        fm, _ = parse_front_matter(task_dir / ctx.PROGRESS_FILE)
    except (OSError, ctx.TaskDataError) as error:
        return phase("corrupt", f"worktree 进展无法解析（{error}）；人工核查后处理")
    if fm.get("branch") != branch or fm.get("tid") != tid:
        return state
    if fm.get("status") not in (*ctx.TERMINAL_STATUSES, "active", "todo"):
        return phase(
            "corrupt",
            f"worktree 进展 status 非法或缺失（{fm.get('status')!r}）；人工核查后处理",
        )
    if fm["status"] == "active":
        if record is None:
            if execution_context_path(worktree).exists():
                return phase("runtime_missing", "worktree 留有执行 identity，但主仓 ledger 缺失；停止并恢复 runtime 备份，不 reserve、不猜补 active 历史")
            return phase("started_without_attempt", f"运行 `task.py recovery resume {tid} --owner-id <会话>` 补建 attempt；不重复建 worktree")
        try:
            validate_execution_context(worktree, tid, record)
        except ctx.TaskDataError as error:
            return phase("runtime_mismatch", str(error))
        if record["state"] == "running":
            if not record.get("owner_id"):
                return phase("executing", f"尚未 claim：运行 `task.py recovery resume {tid} --owner-id <会话>` 按原 identity 领取执行权（run-begin 中途失败时的现场）")
            return phase("executing", f"核对 owner_id；同一 owner 直接续行。跨会话接管必须确认原会话已停止并运行 `task.py recovery resume {tid} --owner-id <新会话> --replace-owner <原会话> --confirm-stopped`")
        if (record.get("report") or {}).get("status") in {"blocked", "failed"}:
            return phase(
                "retry_ready",
                f"task 保持 active；运行 `task.py recovery resume {tid} --owner-id <会话>` reserve 新 identity 后继续。"
                "若 statusline bind 失败会输出含 session/tid/identity 的诊断，按诊断排查",
            )
        return state
    if fm["status"] != "done" or record is None:
        return state
    if not (task_dir / "handoff.json").exists():
        head = run_git(["rev-parse", "HEAD"], root=worktree, repo=repo)
        if head.returncode == 0 and head.stdout.strip() == fm.get("diff_anchor") and record["state"] == "running":
            return phase(
                "finish_interrupted",
                "finish 在生成 handoff.json 前被中断（已 done、无 handoff、无实现 commit）：停止并报告用户；"
                f"不重复 finish、不 reserve。核对 {ctx.PROGRESS_FILE} 验证摘要后，由用户决定补写 handoff.json 并提交，或把 {ctx.PROGRESS_FILE} 还原为 active",
            )
    try:
        handoff = json.loads((task_dir / "handoff.json").read_text(encoding="utf-8"))
        expected = {"tid": tid, "branch": branch, "status": "done",
                    "attempt": record["attempt"], "execution_id": record["execution_id"],
                    "base_sha": fm["diff_anchor"],
                    "spec_source_sha": fm.get("spec_source_sha", "")}
        if any(handoff.get(key) != value for key, value in expected.items()):
            raise ValueError("handoff identity/base 不匹配")
        head = run_git(["rev-parse", "HEAD"], root=worktree)
        if head.returncode != 0:
            raise ValueError(head.stderr)
        if head.stdout.strip() == fm["diff_anchor"]:
            if record["state"] == "running":
                return phase("finished_uncommitted", "finish 在提交前被中断：核验 handoff、review 和全部 diff 后暂存并提交实现 commit（沿用原 message）；不重复 finish、不 reserve")
            raise ValueError("未提交实现 commit 却已关闭 attempt")
        resolve_implementation_commit(head.stdout.strip(), fm["diff_anchor"], repo=repo)
        _, committed_fm, _ = load_task_at_ref(tid, head.stdout.strip(), repo=repo)
        committed = json.loads(
            git_text_at_ref(head.stdout.strip(), f"{task['dir']}/handoff.json", repo=repo)
        )
        if committed_fm.get("status") != "done" or committed != handoff:
            raise ValueError("分支 tip 未包含当前 handoff")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ctx.TaskDataError) as error:
        state["action"] = f"停止：{error}"
        return state
    tip_sha = head.stdout.strip()
    diff_anchor = fm.get("diff_anchor", "")
    report = record.get("report") or {}
    report_done = report.get("status") == "done"
    gate_check = record["state"] == "running" or (
        record["state"] == "terminal" and record.get("terminal_status") == "completed"
    )
    if gate_check or report_done:
        verdict, kind, gate_detail = verify_integrate_ready(
            tid, record["attempt"], record["execution_id"], repo=repo
        )
        if verdict != "ready" and kind == "finish_tree_mismatch":
            state["finish_txn"] = "committed_tree_drifted"
            if txn_committed_sha:
                state["committed_sha"] = txn_committed_sha
            if txn_drifted_paths:
                state["drifted_paths"] = txn_drifted_paths
            if report_done:
                state["action"] = (
                    f"停止：report 已写入 done，但遗留 finish 事务落盘 tree 与期望不一致（{gate_detail}）；"
                    "人工核查后按提示决定清理"
                )
                return state
            if record["state"] != "running":
                state["action"] = (
                    f"停止：遗留 finish 事务落盘 tree 与期望不一致（{gate_detail}）；"
                    f"attempt 已是 {record['state']}:{record.get('terminal_status')}，人工核查"
                )
                return state
            return phase(
                "finish_txn_tree_drifted",
                f"实现 commit 的 review 指纹一致，但落盘 tree 与事务期望存在漂移（{gate_detail}）。"
                f"若核验确认仅为提交钩子排版改写过程文档，运行 "
                f"`python3 .repo_template/scripts/task.py recovery txn-clear {tid} "
                "--accept-tree-drift --reason <核验说明>` 清理后继续 run-close；"
                f"否则运行 `task.py recovery unwind {tid} --reason <原因>` 撤销重做。",
            )
        if verdict != "ready" and kind == "review_scope_mismatch":
            if report_done:
                state["action"] = (
                    f"停止：report 已写入 done，但实现 commit 内容偏离 review 内容（{gate_detail}）；"
                    "不可撤销、不可 amend，人工核查"
                )
                return state
            if record["state"] != "running":
                # 正常主路径下 run-close 门禁失败不写 terminal；terminal 已关闭又无 report
                # 只会来自异常关闭，recovery unwind 不处理，直接停止。
                state["action"] = (
                    f"停止：实现 commit 内容偏离 review 内容（{gate_detail}）；"
                    f"attempt 已是 {record['state']}:{record.get('terminal_status')} 且无 report，"
                    "recovery unwind 只处理 running 现场，人工核查"
                )
                return state
            try:
                has_successor = _tip_has_successor(tip_sha, branch, repo=repo)
            except ctx.TaskDataError as error:
                state["action"] = f"停止：后继分支判定失败（{error}）；人工核查"
                return state
            if has_successor:
                state["action"] = (
                    f"停止：实现 commit 内容偏离 review 内容（{gate_detail}）；"
                    f"已有后继分支包含当前 tip {tip_sha[:12]}，撤销会使其悬空，人工核查"
                )
                return state
            return phase(
                "review_mismatch",
                f"实现 commit 内容偏离 review 内容（{gate_detail}）。"
                f"无后继分支、report 未写入 done，可执行撤销：运行 "
                f"`task.py recovery unwind {tid} --reason <原因>` 把分支退回实现基点、"
                "把 progress 还原为 active，然后重新 review 再 finish；"
                "禁止 rewind、reserve、amend 修复。",
            )
        if verdict != "ready" and kind == "review_gate":
            if report_done:
                state["action"] = (
                    f"停止：report 已写入 done，但 review 门禁失败（{gate_detail}）；"
                    "不改写实现 commit、不 amend，请人工核查"
                )
                return state
            try:
                action = _review_repair_action(
                    tid, record["attempt"], record["execution_id"],
                    tip_sha, diff_anchor, gate_detail, branch, repo=repo,
                )
            except ctx.TaskDataError as error:
                state["action"] = f"停止：review 修复判定失败（{error}）；人工核查"
                return state
            return phase("review_repair", action)
    if not record.get("report"):
        return phase("committed_unreported", "验证最终提交和 review gate；按原 identity 补缺失的 terminal/report，不重复写已有事件")
    if record.get("terminal_status") == "completed" and report_done:
        return phase("reported_uncleaned", "按原 identity exact cleanup；脏改动或门禁失败时保留现场")
    return state


def _successor_branches(tip_sha: str, current_branch: str, *, repo: ctx.RepoContext) -> list[str]:
    """返回所有包含 tip_sha 的其它本地分支（后继分支或已合入主干）。"""
    result = run_git(["branch", "--format=%(refname:short)"], repo=repo)
    if result.returncode != 0:
        raise ctx.TaskDataError(f"无法列出本地分支，后继判定失败：{result.stderr.strip()}")
    found: list[str] = []
    for branch in [line.strip() for line in result.stdout.splitlines() if line.strip()]:
        if branch == current_branch:
            continue
        if is_ancestor(tip_sha, branch, repo=repo):
            found.append(branch)
    return found


def _tip_has_successor(tip_sha: str, current_branch: str, *, repo: ctx.RepoContext) -> bool:
    """tip 是否已被其它本地分支包含（后继分支或已合入）。"""
    return bool(_successor_branches(tip_sha, current_branch, repo=repo))


def _review_repair_action(
    tid: str, attempt: int, execution_id: str, tip_sha: str, diff_anchor: str,
    detail: str, branch: str, *, repo: ctx.RepoContext,
) -> str:
    if _tip_has_successor(tip_sha, branch, repo=repo):
        return (
            f"review 修复：review 门禁失败（{detail}）。"
            f"已有后继分支以 tip {tip_sha[:12]} 为 ancestor；停止并报告，不 amend。"
        )
    return (
        f"review 修复：review 门禁失败（{detail}）。"
        f"在原 worktree 对当前 tip {tip_sha[:12]} 的交付内容重新 review；"
        "只改 review 过程文件"
        f"（{ctx.PROGRESS_FILE} 正文、review_*.md、渲染的 review prompt），不得改 handoff.json、交付文件或其它路径；"
        "用 `git commit --amend --no-edit` 把改动并入同一实现 commit；"
        f"worktree 干净后在主仓运行 `run-close {tid} --owner-id ... --result done`；"
        "禁止 rewind、reserve。"
    )


def cmd_recovery(args) -> None:
    repo = args.repo
    if not ctx.TID_RE.fullmatch(args.tid):
        sys.exit(f"tid 非法：{args.tid!r}")
    print(json.dumps(recovery_state(args.tid, repo=repo), ensure_ascii=False, indent=2))


@control_locked
def cmd_recovery_resume(args) -> None:
    """恢复中断或跨会话接管 active worktree：按 phase 执行安全 claim 或 reserve+claim。"""
    repo = args.repo
    require_primary_worktree(repo=repo)
    tid = args.tid
    owner_id = (getattr(args, "owner_id", None) or "").strip()
    if not ctx.TID_RE.fullmatch(tid):
        sys.exit(f"tid 非法：{tid!r}")
    if not owner_id:
        sys.exit("recovery resume 必须提供非空 --owner-id")
    state = recovery_state(tid, repo=repo)
    phase = state.get("phase")
    from repo_services.attempts import claim_execution, reserve_attempt, resolve_identity
    from repo_services.control import _bind_statusline, _print_json, _resolve_session_id

    if phase in ("started_without_attempt", "retry_ready"):
        if getattr(args, "replace_owner", None) or getattr(args, "confirm_stopped", False):
            sys.exit(f"phase={phase} 需新建 attempt，不应传 --replace-owner / --confirm-stopped")
        reserved = reserve_attempt(tid, getattr(args, "model", None), repo=repo)
        claimed = claim_execution(
            tid, reserved["attempt"], reserved["execution_id"], owner_id, repo=repo
        )
        attempt, execution_id = reserved["attempt"], reserved["execution_id"]
    elif phase == "executing":
        attempt, execution_id = resolve_identity(
            tid, getattr(args, "attempt", None), getattr(args, "execution_id", None), repo=repo
        )
        claimed = claim_execution(
            tid,
            attempt,
            execution_id,
            owner_id,
            repo=repo,
            replace_owner=getattr(args, "replace_owner", None),
            confirm_stopped=bool(getattr(args, "confirm_stopped", False)),
        )
    else:
        sys.exit(
            f"recovery resume 拒绝：当前 phase={phase!r}（{state.get('action', '')}）；"
            "仅支持 started_without_attempt / retry_ready / executing 现场"
        )
    session_id = _resolve_session_id(getattr(args, "session_id", None))
    if session_id:
        _bind_statusline(repo, owner_id, tid, attempt, execution_id, session_id)
    _print_json(claimed)


def cmd_recovery_unwind(args) -> None:
    """recovery unwind 统一入口：委托 lifecycle.cmd_finish_unwind。"""
    from repo_services.task_state_service import cmd_finish_unwind
    cmd_finish_unwind(args)


@control_locked
def cmd_recovery_reopen(args) -> None:
    """将已关闭（done）但尚未合入主干的标准通道分支受控重开为 active 新 attempt（支持 --onto 重放）。"""
    import shutil
    from pathlib import Path

    from repo_services.attempts import reopen_attempt, resolve_identity
    from repo_services.control import _bind_statusline, _print_json, _resolve_session_id
    from repo_persistence.markdown import parse_tid_list, write_front_matter
    from repo_persistence.git_runner import default_branch, in_progress_git_operations
    from repo_domain.handoff import validate_handoff
    from repo_services.integration.merge import _normalize_spec_checkboxes
    from repo_services.integration.start import _dependency_implementations, _resolve_integrate_branch
    from repo_services.task_service import _append_impl_note_entry
    from repo_persistence.task_location import append_audit, append_note
    from repo_persistence.task_store import _task_branch_names
    from repo_persistence.policy import ValidationError, parse_policy
    from repo_services.worktrees import link_local_files, unlink_managed_links

    repo = args.repo
    require_primary_worktree(repo=repo)
    tid = args.tid
    owner_id = (getattr(args, "owner_id", None) or "").strip()
    reason = (getattr(args, "reason", None) or "").strip()
    if not ctx.TID_RE.fullmatch(tid):
        sys.exit(f"reopen 拒绝：tid 非法：{tid!r}")
    if not owner_id:
        sys.exit("reopen 拒绝：必须提供非空 --owner-id")
    if not reason:
        sys.exit("reopen 拒绝：必须提供非空 --reason")

    in_progress = in_progress_git_operations(root=repo.primary_root, repo=repo)
    if in_progress:
        sys.exit(
            f"reopen 拒绝：主仓存在未完成的 Git 操作（{', '.join(in_progress)}）；"
            "请先完成或 `git merge --abort` 后再执行 recovery reopen"
        )

    events = ledger_read(repo=repo)
    if overlapping_attempts(tid, events):
        sys.exit(f"reopen 拒绝：{tid} 存在 overlapping attempt，先排查 ledger")
    try:
        attempt, execution_id = resolve_identity(
            tid, getattr(args, "attempt", None), getattr(args, "execution_id", None), repo=repo
        )
    except ctx.TaskDataError as error:
        sys.exit(f"reopen 拒绝：{error}")
    record = current_attempt_record(tid, events)
    if record is None:
        sys.exit(f"reopen 拒绝：{tid} 无 standard attempt 账本记录（直修 direct 任务不可重开）")
    if record["state"] == "integrated":
        sys.exit(f"reopen 拒绝：{tid} 已 integrated 合入主干，历史不可逆；请新建 task 修复")
    report = record.get("report") or {}
    if (
        record["state"] != "terminal"
        or record.get("terminal_status") != "completed"
        or report.get("status") != "done"
    ):
        sys.exit(
            f"reopen 拒绝：{tid} 当前 attempt={record['attempt']} state={record['state']!r} "
            f"terminal={record.get('terminal_status')!r} report={report.get('status')!r}；"
            "仅已完成关闭（completed/done）且未合入主干的标准分支支持 recovery reopen"
        )

    try:
        branch, old_tip = _resolve_integrate_branch(tid, repo=repo)
    except ctx.TaskDataError as error:
        sys.exit(f"reopen 拒绝：{error}")
    main_branch = default_branch(repo=repo)
    if is_ancestor(old_tip, f"refs/heads/{main_branch}", repo=repo):
        sys.exit(f"reopen 拒绝：分支 {branch!r} 已合入主干 {main_branch!r}，历史不可逆；请新建 task 修复")

    worktree_rel = repo.worktree_rel(tid)
    worktree = (repo.primary_root / worktree_rel).resolve()
    wt_map = worktree_paths(repo=repo)
    if str(worktree) in wt_map or worktree.exists():
        sys.exit(
            f"reopen 拒绝：worktree {worktree_rel} 已存在或仍处于登记状态；"
            f"请先运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 排查现场"
        )

    try:
        task, tip_fm, tip_body = load_task_at_ref(tid, old_tip, repo=repo)
    except ctx.TaskDataError as error:
        sys.exit(f"reopen 拒绝：无法读取分支 {branch!r} tip 的 task 状态（{error}）")
    if tip_fm.get("status") != "done" or tip_fm.get("delivery_mode") != "standard":
        sys.exit(
            f"reopen 拒绝：分支 {branch!r} tip status={tip_fm.get('status')!r} "
            f"delivery_mode={tip_fm.get('delivery_mode')!r}（须为 standard done）"
        )
    handoff_rel = f"{task['dir']}/handoff.json"
    try:
        handoff = json.loads(git_text_at_ref(old_tip, handoff_rel, repo=repo))
        validate_handoff(handoff, source=f"{branch}:{handoff_rel}")
    except (ValueError, ctx.TaskDataError) as error:
        sys.exit(f"reopen 拒绝：分支 {branch!r} tip 执行回执无效（{error}）")
    expected_handoff = {
        "tid": tid,
        "attempt": attempt,
        "execution_id": execution_id,
        "status": "done",
        "delivery_mode": "standard",
        "branch": branch,
    }
    for key, expected_val in expected_handoff.items():
        if handoff.get(key) != expected_val:
            sys.exit(
                f"reopen 拒绝：{handoff_rel} {key}={handoff.get(key)!r} 与账本当前身份 {expected_val!r} 不符"
            )
    if not tip_fm.get("spec_source_sha"):
        sys.exit(f"reopen 拒绝：分支 {branch!r} 缺 spec_source_sha")
    try:
        impl_sha, effective_base = resolve_implementation_commit(old_tip, handoff["base_sha"], repo=repo)
    except ctx.TaskDataError as error:
        sys.exit(f"reopen 拒绝：分支形状不符（{error}）")

    # 检查后继分支：若任一后继分支仍挂有活跃 worktree，拒绝移动前驱以免破坏进行中工作区；
    # 已关闭的后继分支允许保留原父提交对象（Git 历史安全不丢），重开完成后再以 --onto 依次重放。
    downstream_branches = _successor_branches(old_tip, branch, repo=repo)
    active_downstream = [
        b for b in downstream_branches if b in set(wt_map.values())
    ]
    if active_downstream:
        sys.exit(
            f"reopen 拒绝：后继分支 {', '.join(active_downstream)} 仍登记有活跃 worktree；"
            "请先关闭或处置活跃后继分支后再重开前驱"
        )

    explicit_onto = (getattr(args, "onto", None) or "").strip()
    if explicit_onto:
        onto_res = run_git(["rev-parse", "--verify", "--end-of-options", f"{explicit_onto}^{{commit}}"], repo=repo)
        if onto_res.returncode != 0 or not onto_res.stdout.strip():
            sys.exit(f"reopen 拒绝：无法解析目标基线 --onto {explicit_onto!r}：{onto_res.stderr.strip()}")
        target_base_sha = onto_res.stdout.strip()
        onto_label = explicit_onto
    else:
        target_base_sha = effective_base
        onto_label = effective_base[:12]

    try:
        parse_policy(git_text_at_ref(target_base_sha, "docs/blueprint/testing.md", repo=repo))
    except (ValidationError, ctx.TaskDataError) as error:
        sys.exit(f"reopen 拒绝：目标基线 {onto_label} 的验证策略未就绪（{error}）")

    # 校验所有 depends_on 实现提交均已落入目标基线祖先链（防链前驱已重做却未传 --onto）。
    effective_tasks = discover_effective_tasks(repo=repo)
    depends_on = parse_tid_list(tip_fm.get("depends_on", ""), field=f"{tid}.depends_on")
    for dep in depends_on:
        dep_task = effective_tasks.get(dep)
        if not dep_task or dep_task.get("status") != "done":
            dep_st = dep_task.get("status") if dep_task else "缺失"
            sys.exit(
                f"reopen 拒绝：前置依赖 {dep} 当前有效状态为 {dep_st!r}（须为 done）；"
                "若前置依赖正在修复重开中，请先完成其 finish 与 run-close"
            )
        dep_shas = _dependency_implementations(dep, repo=repo)
        if not dep_shas or not any(is_ancestor(sha, target_base_sha, repo=repo) for sha in dep_shas):
            dep_branches = _task_branch_names(dep, repo=repo)
            hint = f"；请传 `--onto {dep_branches[0]}` 重放至修复后的前驱分支" if dep_branches else ""
            sys.exit(
                f"reopen 拒绝：目标基线 {onto_label}（{target_base_sha[:12]}）未包含前置依赖 {dep} 的最新实现{hint}"
            )

    def _wt_conflicts() -> list[str]:
        res = run_git(["diff", "--name-only", "--diff-filter=U", "-z"], root=worktree)
        if res.returncode != 0:
            raise ctx.TaskDataError(f"无法读取重放冲突清单：{res.stderr.strip()}")
        return [p for p in res.stdout.split("\0") if p]

    worktree_created = False
    links_created = False
    branch_moved = False
    ledger_written = False

    def _rollback_reopen() -> list[str]:
        rb_errors: list[str] = []
        if links_created:
            try:
                unlink_managed_links(worktree, repo=repo)
            except Exception as err:
                rb_errors.append(f"清理软链失败（{err}）")
        if branch_moved:
            restore = run_git(["update-ref", f"refs/heads/{branch}", old_tip], repo=repo)
            if restore.returncode != 0:
                rb_errors.append(f"恢复分支 {branch!r} 至 {old_tip[:12]} 失败（{restore.stderr.strip()}）")
        if worktree_created:
            rm = run_git(["worktree", "remove", "--force", str(worktree)], repo=repo)
            if rm.returncode != 0 and worktree.exists():
                try:
                    shutil.rmtree(worktree)
                except OSError as err:
                    rb_errors.append(f"删除临时 worktree 失败（{err}）")
            run_git(["worktree", "prune"], repo=repo)
        return rb_errors

    conflicts: list[str] = []
    linked: list[str] = []
    reserved: dict = {}
    try:
        wt_add = run_git(["worktree", "add", "--detach", str(worktree), target_base_sha], repo=repo)
        if wt_add.returncode != 0:
            raise ctx.TaskDataError(f"创建重开 worktree 失败：{wt_add.stderr.strip()}")
        worktree_created = True

        cp = run_git(["cherry-pick", "--no-commit", impl_sha], root=worktree, timeout=120)
        if cp.returncode != 0:
            conflicts = _wt_conflicts()
            if not conflicts:
                raise ctx.TaskDataError(
                    f"重放实现提交 {impl_sha[:12]} 至基线 {onto_label} 失败："
                    f"{(cp.stderr or cp.stdout).strip()}"
                )
        # 清理 cherry-pick --no-commit 遗留的辅助文件（避免影响后续 commit 提示）
        wt_git_dir_res = run_git(["rev-parse", "--absolute-git-dir"], root=worktree)
        if wt_git_dir_res.returncode == 0 and wt_git_dir_res.stdout.strip():
            wt_git_dir = Path(wt_git_dir_res.stdout.strip())
            for aux in ("AUTO_MERGE", "MERGE_MSG"):
                (wt_git_dir / aux).unlink(missing_ok=True)

        # 移除旧 attempt 的 handoff.json（finish 会按新 attempt 重新生成）
        run_git(["rm", "-f", "--ignore-unmatch", "--", handoff_rel], root=worktree)
        (worktree / handoff_rel).unlink(missing_ok=True)

        # 若自身 task.md 仅在 AC 勾选符号上产生 add/add 伪冲突，自动采用原实现版本
        spec_rel = f"{task['dir']}/task.md"
        if spec_rel in _wt_conflicts():
            try:
                base_spec = git_text_at_ref(target_base_sha, spec_rel, repo=repo)
                impl_spec = git_text_at_ref(impl_sha, spec_rel, repo=repo)
                if _normalize_spec_checkboxes(base_spec) == _normalize_spec_checkboxes(impl_spec):
                    (worktree / spec_rel).write_text(impl_spec, encoding="utf-8")
                    run_git(["add", "--", spec_rel], root=worktree)
            except ctx.TaskDataError:
                pass

        # 原子写回 active 状态与新 diff_anchor，保留历史 review/verify 上限与过程笔记
        prog_rel = f"{task['dir']}/{ctx.PROGRESS_FILE}"
        new_fm = dict(tip_fm)
        new_fm["status"] = "active"
        new_fm["branch"] = branch
        new_fm["worktree"] = worktree_rel
        new_fm["diff_anchor"] = target_base_sha
        new_fm["delivery_mode"] = ""
        append_note(new_fm, f"reopened from {old_tip[:12]} (onto={onto_label}): {reason}")
        new_body = _append_impl_note_entry(
            tip_body,
            f"reopened from {old_tip[:12]} (attempt {attempt}, onto={onto_label}): {reason}",
        )
        write_front_matter(worktree / prog_rel, new_fm, new_body)
        run_git(["add", "--", prog_rel], root=worktree)
        run_git(["reset", "--", prog_rel], root=worktree)

        conflicts = _wt_conflicts()
        linked = link_local_files(worktree, repo=repo)
        links_created = True

        # 所有工作区与重放就绪后，以 CAS 方式移动分支引用并挂载到 worktree HEAD
        upd = run_git(["update-ref", f"refs/heads/{branch}", target_base_sha, old_tip], repo=repo)
        if upd.returncode != 0:
            raise ctx.TaskDataError(f"更新分支 {branch!r} 指针失败（可能发生并发修改）：{upd.stderr.strip()}")
        branch_moved = True
        sym = run_git(["symbolic-ref", "HEAD", f"refs/heads/{branch}"], root=worktree)
        if sym.returncode != 0:
            raise ctx.TaskDataError(f"挂载分支 {branch!r} 到 worktree 失败：{sym.stderr.strip()}")

        reserved = reopen_attempt(
            tid,
            owner_id=owner_id,
            branch=branch,
            worktree_rel=worktree_rel,
            spec_source_sha=tip_fm["spec_source_sha"],
            reopened_from=old_tip,
            target_base=target_base_sha,
            reason=reason,
            model=getattr(args, "model", None),
            repo=repo,
        )
        ledger_written = True
    except (OSError, ctx.TaskDataError) as error:
        if not ledger_written:
            rb_errors = _rollback_reopen()
            suffix = (
                f"；回滚出现残留：{'；'.join(rb_errors)}"
                if rb_errors
                else "；已完整回滚分支与临时 worktree，零副作用退出"
            )
            sys.exit(f"reopen 失败：{error}{suffix}")
        sys.exit(f"reopen 账本已写入，但后续步骤失败：{error}；请运行 recovery inspect {tid}")

    try:
        append_audit(
            "recovery_reopen",
            tid=tid,
            fr=old_tip[:12],
            to=target_base_sha[:12],
            reason=f"attempt={attempt}->{reserved['attempt']} onto={onto_label} | {reason}",
            repo=repo,
        )
    except ctx.TaskDataError as error:
        print(f"WARNING: reopen 审计写入失败（{error}）；工作区与新 attempt 已建立，请人工补记审计", file=sys.stderr)

    session_id = _resolve_session_id(getattr(args, "session_id", None))
    if session_id:
        _bind_statusline(repo, owner_id, tid, reserved["attempt"], reserved["execution_id"], session_id)

    if linked:
        print(f"已软链本地配置：{', '.join(linked)}", file=sys.stderr)
    if conflicts:
        print(
            f"提示：重放至 {onto_label} 存在 {len(conflicts)} 个冲突路径，请进入 {worktree_rel} 解决并 git add："
            + ", ".join(conflicts),
            file=sys.stderr,
        )
    if downstream_branches:
        print(
            f"提示：以下后继分支原基于 {branch} 旧提交 {old_tip[:12]}："
            + ", ".join(downstream_branches)
            + f"。待 {tid} 修复 finish 并 run-close 后，请依次对后继成员执行 "
            f"`python3 .repo_template/scripts/task.py recovery reopen <后继tid> --onto {branch} --owner-id <会话> --reason <原因>` 重放并重审。",
            file=sys.stderr,
        )

    _print_json({
        "tid": tid,
        "attempt": reserved["attempt"],
        "execution_id": reserved["execution_id"],
        "branch": branch,
        "worktree": str(worktree),
        "owner_id": owner_id,
        "reopened_from": old_tip,
        "diff_anchor": target_base_sha,
        "conflicts": conflicts,
        "downstream_branches": downstream_branches,
    })


def cmd_recovery_ledger_tail(args) -> None:
    """recovery ledger-tail 统一入口：委托 control.cmd_ledger_tail。"""
    from repo_services.control import cmd_ledger_tail
    cmd_ledger_tail(args)


@control_locked
def cmd_ledger_import(args):
    """Recover only a proven completed standard execution; never invent a running owner."""
    repo = args.repo
    require_primary_worktree(repo=repo)
    if not ctx.TID_RE.fullmatch(args.tid):
        sys.exit(f"tid 非法：{args.tid!r}")
    if not args.confirm_stopped:
        raise ctx.TaskDataError("导入前须确认原执行会话已停止：--confirm-stopped")
    task = discover_effective_tasks(repo=repo).get(args.tid)
    if not task or task["status"] != "done":
        raise ctx.TaskDataError("仅可从现存标准通道 done task 分支及 committed handoff 重建；active 或缺证据须恢复 runtime 备份")
    if task.get("delivery_mode") == "direct" or not task.get("branch"):
        raise ctx.TaskDataError(
            f"{args.tid} 为主仓直修 direct 模式（无分支 / 无 attempt 账本），无需且不支持 ledger-import"
        )
    branch = task["branch"]
    try:
        handoff = json.loads(git_text_at_ref(branch, f"{task['dir']}/handoff.json", repo=repo))
    except (ValueError, ctx.TaskDataError) as error:
        raise ctx.TaskDataError(f"拒绝导入：handoff 无法读取（{error}）") from error
    if not isinstance(handoff, dict):
        raise ctx.TaskDataError("拒绝导入：handoff 非 JSON 对象")
    attempt, execution_id = handoff.get("attempt"), handoff.get("execution_id")
    verdict, _kind, detail = verify_integrate_ready(args.tid, attempt, execution_id, repo=repo)
    if verdict != "ready":
        raise ctx.TaskDataError(f"拒绝导入：{detail}")
    worktree = (repo.primary_root / repo.worktree_rel(args.tid)).resolve()
    if str(worktree) in worktree_paths(repo=repo):
        from repo_persistence.git_runner import porcelain_entries
        if porcelain_entries(root=worktree, repo=repo):
            raise ctx.TaskDataError("worktree 有未提交改动；先恢复或保存，不据 Git tip 猜测现场")
    sha = run_git(["rev-parse", branch], repo=repo).stdout.strip()
    from repo_persistence.ledger_store import ledger_locked_append_many

    def build(events):
        if any(event.get("tid") == args.tid for event in events):
            raise ctx.TaskDataError("已有该 tid 的 ledger 事件；拒绝覆盖或猜补部分历史，请恢复备份")
        identity = {"tid": args.tid, "attempt": attempt, "execution_id": execution_id,
                    "recovered_from": sha}
        return [{**identity, "event": "attempt_reserved", "executor": "inline", "state": "running"},
                {**identity, "event": "attempt_terminal", "status": "completed"},
                {**identity, "event": "report", "status": "done", "sha": sha}]

    ledger_locked_append_many(build, repo=repo)
    print(json.dumps({"tid": args.tid, "attempt": attempt, "execution_id": execution_id,
                      "recovered_from": sha}, ensure_ascii=False))


@control_locked
def cmd_finish_txn_clear(args):
    """显式清理已完成（committed）的 finish 提交事务（P1-2 出口）。

    unknown 保留现场、rollback_safe 交给重跑 finish 幂等回滚、committed 才
    finalize，避免清理掉唯一现场证据。与 finish
    共用同一 txn 锁，防止清理与提交并发交错。
    """
    from repo_services.commit_txn import find_committed_sha, judge, load, txn_lock_path
    from repo_persistence.git_runner import worktree_paths
    from repo_services.execution_service import _accept_finish_txn
    from repo_persistence.locks import file_lock
    from repo_persistence.task_store import git_text_at_ref

    repo = args.repo
    require_primary_worktree(repo=repo)
    tid = args.tid
    accept_tree_drift = bool(getattr(args, "accept_tree_drift", False))
    drift_reason = (getattr(args, "reason", None) or "").strip()
    if accept_tree_drift and not drift_reason:
        sys.exit("拒绝清理：--accept-tree-drift 必须提供非空 --reason 说明人工核验依据")
    if drift_reason and not accept_tree_drift:
        sys.exit("拒绝清理：--reason 仅能配合 --accept-tree-drift 使用")
    worktree = (repo.primary_root / repo.worktree_rel(tid)).resolve()
    primary = repo.primary_root.resolve()
    target_root: Path | None = None
    txn: dict | None = None

    def _run_clear(root_path: Path, loaded_txn: dict) -> None:
        if loaded_txn.get("tid") != tid:
            sys.exit(f"拒绝清理：提交事务内是 {loaded_txn.get('tid')}，不是 {tid}")
        verdict, detail = judge(root_path, loaded_txn)
        if verdict == "unknown":
            sys.exit(f"拒绝清理：提交结果未知（{detail}）；保留 journal 与现场，按 recovery 人工核查")
        if verdict == "rollback_safe":
            rerun_cmd = "finish --direct" if loaded_txn.get("delivery_mode") == "direct" else "finish"
            sys.exit(f"拒绝清理：HEAD 未前进（{detail}）；重跑 {rerun_cmd} 会幂等回滚该事务，无需手工清理")
        commit_sha, find_detail = find_committed_sha(root_path, loaded_txn)
        if not commit_sha:
            sys.exit(f"拒绝清理：无法定位实现 commit（{find_detail}）")
        # 核对 journal 对应实现 commit：提交的执行回执身份须与 journal 一致，
        # 否则实现 commit 对应关系不明（被外部提交顶替），保留现场人工核查。
        try:
            committed_handoff = json.loads(
                git_text_at_ref(commit_sha, f"{loaded_txn['task_rel']}/handoff.json", repo=repo)
            )
        except (ValueError, ctx.TaskDataError) as error:
            sys.exit(f"拒绝清理：实现 commit 缺少可核对的执行回执（{error}）；保留现场人工核查")
        from repo_domain.handoff import validate_handoff
        validate_handoff(committed_handoff, source=f"{commit_sha}:{loaded_txn['task_rel']}/handoff.json")
        if loaded_txn.get("delivery_mode", "standard") == "direct":
            identity_ok = (
                isinstance(committed_handoff, dict)
                and committed_handoff.get("tid") == loaded_txn["tid"]
                and committed_handoff.get("status") == "done"
                and committed_handoff.get("delivery_mode") == "direct"
                and committed_handoff.get("base_sha") == loaded_txn["original_head"]
            )
        else:
            identity_ok = (
                isinstance(committed_handoff, dict)
                and committed_handoff.get("delivery_mode") == "standard"
                and committed_handoff.get("base_sha") == loaded_txn["original_head"]
                and all(committed_handoff.get(key) == loaded_txn[key] for key in ("tid", "attempt", "execution_id"))
            )
        if not identity_ok:
            sys.exit(
                "拒绝清理：tip 执行回执与该提交事务身份不符，实现 commit 对应关系不明；"
                "保留 journal 与现场，按 recovery 人工核查"
            )
        _, drifted = _accept_finish_txn(
            root_path,
            loaded_txn,
            accept_tree_drift=accept_tree_drift,
            drift_reason=drift_reason,
            repo=repo,
        )
        if drifted:
            print(
                f"{tid} 已按人工核验确认接受 tree 漂移（{len(drifted)} 项，已写审计）并清理提交事务 journal"
            )
        else:
            print(f"{tid} 已清理已完成的提交事务 journal")

    if worktree.is_dir() and str(worktree) in worktree_paths(repo=repo):
        with file_lock(txn_lock_path(worktree)):
            wt_txn = load(worktree)
            if wt_txn is not None:
                target_root = worktree
                txn = wt_txn
                _run_clear(target_root, txn)
                return

    with file_lock(txn_lock_path(primary)):
        p_txn = load(primary)
        if p_txn is None:
            print(f"{tid} 无遗留提交事务")
            return
        _run_clear(primary, p_txn)
