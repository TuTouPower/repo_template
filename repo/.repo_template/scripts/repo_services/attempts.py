"""Attempt lifecycle domain model and exact-identity commands."""

import uuid
import json
from pathlib import Path

import repo_persistence.context as ctx

from repo_persistence.ledger_store import (
    ledger_allocate_attempt,
    ledger_locked_append,
    ledger_locked_append_many,
    ledger_next_attempt,
)


OPEN_STATES = {"reserved", "running"}


def _valid_attempt(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _require_identity_values(attempt: int, execution_id: str) -> None:
    if not _valid_attempt(attempt):
        raise ctx.TaskDataError("attempt 必须是正整数且不能是 bool")
    if not isinstance(execution_id, str) or not execution_id:
        raise ctx.TaskDataError("execution_id 必须是非空字符串")


def project_attempts(events: list[dict]) -> dict[tuple[str, int, str], dict]:
    """Project immutable ledger events into exact attempt records."""
    records: dict[tuple[str, int, str], dict] = {}
    for event in events:
        tid = event.get("tid")
        attempt = event.get("attempt")
        execution_id = event.get("execution_id")
        if not (
            isinstance(tid, str)
            and _valid_attempt(attempt)
            and isinstance(execution_id, str)
            and execution_id
        ):
            continue
        key = (tid, attempt, execution_id)
        kind = event.get("event")
        if kind == "attempt_reserved":
            records[key] = {
                "tid": tid,
                "attempt": attempt,
                "execution_id": execution_id,
                "executor": event.get("executor", ""),
                "model": event.get("model", ""),
                "state": event.get("state", "running"),
                "terminal_status": "",
                "reserved": event,
                "terminal": None,
                "report": None,
                "rewound": None,
                "integrated": None,
                "owner_id": "",
            }
            continue
        record = records.get(key)
        if record is None:
            continue
        if kind == "attempt_terminal":
            record["state"] = "terminal"
            record["terminal_status"] = event.get("status", "")
            record["terminal"] = event
        elif kind == "execution_claimed":
            record["owner_id"] = event["owner_id"]
        elif kind == "report":
            record["report"] = event
        elif kind == "attempt_reopened":
            record["reopened"] = event
        elif kind == "attempt_rewound":
            record["state"] = "rewound"
            record["rewound"] = event
        elif kind == "integrated":
            record["state"] = "integrated"
            record["integrated"] = event
    return records


def attempts_for_tid(tid: str, events: list[dict]) -> list[dict]:
    records = [record for record in project_attempts(events).values() if record["tid"] == tid]
    return sorted(records, key=lambda record: (record["attempt"], record["execution_id"]))


def current_attempt_record(tid: str, events: list[dict]) -> dict | None:
    records = attempts_for_tid(tid, events)
    return records[-1] if records else None


def current_attempt(tid: str, events: list[dict]) -> int | None:
    record = current_attempt_record(tid, events)
    return record["attempt"] if record else None


def current_identity(tid: str, events: list[dict]) -> tuple[int, str] | None:
    record = current_attempt_record(tid, events)
    if record is None:
        return None
    return record["attempt"], record["execution_id"]


def attempt_for_identity(
    tid: str, attempt: int, execution_id: str, events: list[dict]
) -> dict | None:
    if not _valid_attempt(attempt) or not isinstance(execution_id, str) or not execution_id:
        return None
    return project_attempts(events).get((tid, attempt, execution_id))


def overlapping_attempts(tid: str, events: list[dict]) -> set[int]:
    """Return attempt numbers that were involved in an illegal overlap.

    An overlap is recorded when an ``attempt_reserved`` arrives while another
    identity is still open (reserved/running). The ``invalid`` set is
    conservative: an attempt stays flagged until *every* identity it overlapped
    with has reached ``attempt_terminal``. Once all partner identities are
    closed, the flag is released so the tid can resume normal handling.
    """
    open_identities: dict[tuple[int, str], None] = {}
    invalid: set[int] = set()
    partners: dict[int, set[tuple[int, str]]] = {}
    for event in events:
        if event.get("tid") != tid:
            continue
        attempt = event.get("attempt")
        execution_id = event.get("execution_id")
        if not _valid_attempt(attempt) or not isinstance(execution_id, str) or not execution_id:
            continue
        identity = (attempt, execution_id)
        if event.get("event") == "attempt_reserved":
            if open_identities:
                invalid.add(attempt)
                partners.setdefault(attempt, set()).update(open_identities)
                for partner in open_identities:
                    invalid.add(partner[0])
                    partners.setdefault(partner[0], set()).add(identity)
            open_identities[identity] = None
        elif event.get("event") == "attempt_terminal":
            open_identities.pop(identity, None)
    for attempt_number in list(invalid):
        partner_set = partners.get(attempt_number, set())
        if partner_set and all(partner not in open_identities for partner in partner_set):
            invalid.discard(attempt_number)
    return invalid


def _require_exact_current(
    tid: str,
    attempt: int,
    execution_id: str,
    events: list[dict],
) -> dict:
    _require_identity_values(attempt, execution_id)
    current = current_attempt_record(tid, events)
    if current is None:
        raise ctx.TaskDataError(f"{tid} 尚未 reserve attempt")
    if current["attempt"] != attempt or current["execution_id"] != execution_id:
        raise ctx.TaskDataError(
            f"{tid} 当前 identity=({current['attempt']}, {current['execution_id']!r})，"
            f"收到旧或不匹配 identity=({attempt}, {execution_id!r})"
        )
    return current


def require_exact_terminal(
    tid: str,
    attempt: int,
    execution_id: str,
    events: list[dict],
    *,
    allow_integrated: bool = False,
) -> dict:
    record = _require_exact_current(tid, attempt, execution_id, events)
    allowed = {"terminal"}
    if allow_integrated:
        allowed.add("integrated")
    if record["state"] not in allowed:
        raise ctx.TaskDataError(
            f"{tid} attempt={attempt} execution_id={execution_id!r} state={record['state']!r}，"
            "须先 terminal"
        )
    if attempt in overlapping_attempts(tid, events):
        raise ctx.TaskDataError(f"{tid} attempt={attempt} 存在重叠 attempt，拒绝继续")
    return record


def execution_context_path(worktree):
    return ctx.git_private_dir(Path(worktree)) / "repo-task-execution.json"


def validate_execution_context(worktree, tid, current):
    path = execution_context_path(worktree)
    if not path.exists():
        return
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ctx.TaskDataError(f"execution_context 无法读取，拒绝覆盖：{error}") from error
    if not isinstance(receipt, dict) or receipt.get("tid") != tid:
        raise ctx.TaskDataError("execution_context 的 tid 不匹配；拒绝覆盖执行历史")
    _require_identity_values(receipt.get("attempt"), receipt.get("execution_id"))
    if current is None:
        raise ctx.TaskDataError("worktree 有执行 identity 但主仓 ledger 缺失；恢复 runtime 备份，禁止猜测 reserve")
    if any(receipt[key] != current[key] for key in ("tid", "attempt", "execution_id")):
        raise ctx.TaskDataError("execution_context 与当前 ledger identity 不一致，可能恢复了旧 ledger；停止并核对备份，拒绝分配或覆盖")


def resolve_identity(
    tid: str, attempt: int | None = None, execution_id: str | None = None,
    *, repo: ctx.RepoContext,
) -> tuple[int, str]:
    """Resolve the exact ``(attempt, execution_id)`` of ``tid``.

    主仓从 ledger 的当前 attempt 解析；task worktree 从
    worktree 私有 Git 目录的 ``repo-task-execution.json`` 解析，并与主仓 ledger 当前 identity 交叉核对。
    显式提供的值（recovery 指定 exact identity）必须与解析结果一致。
    """
    if (attempt is None) != (execution_id is None):
        raise ctx.TaskDataError(
            "--attempt 与 --execution-id 须同时提供（recovery 指定 exact identity）或同时省略"
        )
    from repo_persistence.git_runner import in_primary_worktree
    from repo_persistence.ledger_store import ledger_read

    if in_primary_worktree(repo=repo):
        resolved = current_identity(tid, ledger_read(tid=tid, repo=repo))
        if resolved is None:
            raise ctx.TaskDataError(
                f"{tid} 尚无 attempt（ledger 无记录）；先 run-begin，或按 recovery 判定处理"
            )
    else:
        resolved = _execution_context_identity(repo.root, tid, repo=repo)
        current = current_identity(tid, ledger_read(tid=tid, repo=repo))
        if current != resolved:
            raise ctx.TaskDataError(
                f"execution_context identity={resolved!r} 与主仓 ledger 当前 identity={current!r} 不一致；"
                "停止并运行 task.py recovery"
            )
    if attempt is not None and (attempt, execution_id) != resolved:
        raise ctx.TaskDataError(
            f"{tid} 当前 identity=({resolved[0]}, {resolved[1]!r})，"
            f"收到旧或不匹配 identity=({attempt}, {execution_id!r})；显式值与解析结果不一致"
        )
    return resolved


def _execution_context_identity(
    worktree, tid: str, *, repo: ctx.RepoContext,
) -> tuple[int, str]:
    path = execution_context_path(worktree)
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ctx.TaskDataError(
            f"无法从 {repo.rel(path)} 解析 identity（{error}）；确认已在 task worktree 内，"
            "或运行 task.py recovery"
        ) from error
    if not isinstance(receipt, dict) or receipt.get("tid") != tid:
        raise ctx.TaskDataError(f"{repo.rel(path)} 的 tid 与 {tid} 不匹配")
    _require_identity_values(receipt.get("attempt"), receipt.get("execution_id"))
    return receipt["attempt"], receipt["execution_id"]


def reserve_attempt(
    tid: str, model: str | None = None, *, repo: ctx.RepoContext,
) -> dict:
    if not ctx.TID_RE.fullmatch(tid):
        raise ctx.TaskDataError(f"tid 非法：{tid!r}")

    # 领域层门禁：task 目录存在时校验 tid 存在、未归档，且必须已 start
    # （effective active + worktree 已登记）。防孤儿 running identity（RT-006）：
    # reserve 在 start 前执行会在 start 失败时留下无 worktree 的 running 记录，
    # 阻塞该 tid 后续执行。effective 状态（登记 worktree / 未合并分支 / main）为
    # active 即表示 start 已发生且 worktree 已登记——start 只写 worktree 副本，
    # main 视角恒为 todo，不能用 scan_tasks()。
    worktree = None
    if repo.tasks_dir.is_dir():
        from repo_persistence.task_store import discover_effective_tasks
        task = discover_effective_tasks(repo=repo).get(tid)
        if task is None:
            raise ctx.TaskDataError(f"{tid} 不存在于 task 目录；拒绝 reserve 孤立 attempt")
        status = task.get("status", "")
        if status in ctx.TERMINAL_STATUSES:
            raise ctx.TaskDataError(
                f"{tid} 已是终态（{status}）；拒绝 reserve 新 attempt。"
                "review 失效的修复见 recovery（amend 补审进同一实现 commit）；"
                "禁止 rewind/reserve 新 attempt。"
            )
        if status != "active":
            raise ctx.TaskDataError(
                f"{tid} 有效状态为 {status}；reserve 须在 start 之后"
                "（active + worktree 已登记）"
            )
        worktree = (repo.primary_root / repo.worktree_rel(tid)).resolve()
        # worktree 必须真实登记：effective active 可能来自手改 main front matter
        # （无 worktree），那种情况 reserve 会产生孤儿 running identity，同样拒绝
        from repo_persistence.git_runner import worktree_paths
        wt_rel = repo.worktree_rel(tid)
        if str((repo.primary_root / wt_rel).resolve()) not in worktree_paths(repo=repo):
            raise ctx.TaskDataError(
                f"{tid} worktree {wt_rel} 未登记；reserve 须在 start 之后"
            )

    def build(attempt: int, events: list[dict]) -> dict:
        current = current_attempt_record(tid, events)
        if worktree is not None:
            validate_execution_context(worktree, tid, current)
        if current:
            report = current.get("report") or {}
            if current["state"] in OPEN_STATES:
                raise ctx.TaskDataError(
                    f"{tid} 当前 attempt={current['attempt']} state={current['state']} 尚未 terminal；"
                    "拒绝 reserve 新 attempt"
                )
            if current["state"] == "integrated":
                raise ctx.TaskDataError(f"{tid} 当前 attempt 已 integrated；拒绝 reserve 新 attempt")
            if current["state"] != "rewound":
                if current["state"] == "terminal" and current.get("report") is None:
                    raise ctx.TaskDataError(
                        f"{tid} 当前 attempt={current['attempt']} terminal 后尚未 report；"
                        "先 report 再 reserve 新 attempt"
                    )
                retryable = (
                    current.get("terminal_status") in {"failed", "stopped"}
                    or report.get("status") in {"failed", "blocked"}
                )
                if not retryable:
                    raise ctx.TaskDataError(
                        f"{tid} 当前 attempt={current['attempt']} terminal="
                        f"{current.get('terminal_status')!r} 尚待 integrate；"
                        "completed attempt 不可被新 reserve 顶掉"
                    )
        execution_id = uuid.uuid4().hex
        event = {
            "event": "attempt_reserved",
            "execution_id": execution_id,
            "executor": "inline",
            "state": "running",
        }
        if model:
            event["model"] = model
        return event

    event = ledger_allocate_attempt(tid, build, repo=repo)
    if worktree is not None:
        from repo_persistence.markdown import atomic_write_text
        atomic_write_text(execution_context_path(worktree),
                          json.dumps(event, ensure_ascii=False, indent=2) + "\n")
    return event


def reopen_attempt(
    tid: str,
    *,
    owner_id: str,
    branch: str,
    worktree_rel: str,
    spec_source_sha: str,
    reopened_from: str,
    target_base: str,
    reason: str,
    model: str | None = None,
    repo: ctx.RepoContext,
) -> dict:
    """将尚未 integrated 的 completed/done 标准任务受控重开为新 attempt 并原子 claim。

    原 attempt 的 terminal/report 历史原样保留，追加显式 attempt_reopened 事件后
    在同一锁内原子写入 start + attempt_reserved + execution_claimed，并落盘
    worktree 私有 repo-task-execution.json。
    """
    if not ctx.TID_RE.fullmatch(tid):
        raise ctx.TaskDataError(f"tid 非法：{tid!r}")
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ctx.TaskDataError("owner_id 必须是非空会话标识")
    if not isinstance(reason, str) or not reason.strip():
        raise ctx.TaskDataError("reopen 必须提供非空 --reason")
    worktree = (repo.primary_root / worktree_rel).resolve()
    from repo_persistence.git_runner import worktree_paths
    if str(worktree) not in worktree_paths(repo=repo):
        raise ctx.TaskDataError(f"{tid} worktree {worktree_rel} 未登记；拒绝写入 reopen 账本")

    new_execution_id = uuid.uuid4().hex

    def build(events: list[dict]) -> list[dict]:
        if overlapping_attempts(tid, events):
            raise ctx.TaskDataError(f"{tid} 存在重叠 attempt，拒绝 reopen")
        current = current_attempt_record(tid, events)
        if current is None:
            raise ctx.TaskDataError(f"{tid} 尚无 standard attempt 记录，不支持 reopen")
        if current["state"] == "integrated":
            raise ctx.TaskDataError(f"{tid} 已 integrated 合入主干，历史不可逆；请新建 task 修复")
        report = current.get("report") or {}
        if (
            current["state"] != "terminal"
            or current.get("terminal_status") != "completed"
            or report.get("status") != "done"
        ):
            raise ctx.TaskDataError(
                f"{tid} 当前 attempt={current['attempt']} state={current['state']!r} "
                f"terminal={current.get('terminal_status')!r} report={report.get('status')!r}；"
                "仅已完成关闭（completed/done）且未合入主干的标准任务可 reopen"
            )
        new_attempt = ledger_next_attempt(tid, events)
        reserved_event = {
            "event": "attempt_reserved",
            "tid": tid,
            "attempt": new_attempt,
            "execution_id": new_execution_id,
            "executor": "inline",
            "state": "running",
        }
        if model:
            reserved_event["model"] = model
        return [
            {
                "event": "attempt_reopened",
                "tid": tid,
                "attempt": current["attempt"],
                "execution_id": current["execution_id"],
                "reopened_from": reopened_from,
                "target_base": target_base,
                "reason": reason.strip(),
            },
            {
                "event": "start",
                "tid": tid,
                "branch": branch,
                "worktree": worktree_rel,
                "spec_source_sha": spec_source_sha,
                "reopened": True,
            },
            reserved_event,
            {
                "event": "execution_claimed",
                "tid": tid,
                "attempt": new_attempt,
                "execution_id": new_execution_id,
                "owner_id": owner_id.strip(),
                "previous_owner": "",
                "confirmed_stopped": False,
            },
        ]

    written = ledger_locked_append_many(build, repo=repo)
    reserved = next(ev for ev in written if ev.get("event") == "attempt_reserved")
    from repo_persistence.markdown import atomic_write_text
    atomic_write_text(
        execution_context_path(worktree),
        json.dumps(reserved, ensure_ascii=False, indent=2) + "\n",
    )
    return reserved


def rewind_attempt(
    tid: str,
    *,
    from_status: str,
    to_status: str,
    reason: str,
    branch_retained: bool = False,
    repo: ctx.RepoContext,
) -> dict | None:
    """将当前未完成的 attempt 原子记账为 rewound（重入安全，attempt 号永不复用）。

    原 attempt 为 open（reserved/running）时，在同一账本锁内先写
    ``attempt_terminal(status="stopped")`` 再写 ``attempt_rewound``，保持
    「每个 attempt_reserved 必有 attempt_terminal」与 overlapping 判定不变量。
    """
    if not ctx.TID_RE.fullmatch(tid):
        raise ctx.TaskDataError(f"tid 非法：{tid!r}")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ctx.TaskDataError("rewind_attempt 必须提供非空 reason")

    existing_rewound: list[dict | None] = [None]

    def build(events: list[dict]) -> list[dict]:
        if overlapping_attempts(tid, events):
            raise ctx.TaskDataError(f"{tid} 存在重叠 attempt，拒绝 rewind 账本")
        current = current_attempt_record(tid, events)
        if current is None:
            return []
        if current["state"] == "rewound":
            existing_rewound[0] = current.get("rewound")
            return []
        if current["state"] == "integrated":
            raise ctx.TaskDataError(f"{tid} 已 integrated 合入主干，历史不可逆；禁止 rewind")
        report = current.get("report") or {}
        if current.get("terminal_status") == "completed" or report.get("status") == "done":
            raise ctx.TaskDataError(
                f"{tid} 当前 attempt={current['attempt']} 已完成（completed/done），禁止 rewind；"
                "未合入主干的修复请走 recovery reopen"
            )
        attempt = current["attempt"]
        execution_id = current["execution_id"]
        pending: list[dict] = []
        if current["state"] in OPEN_STATES:
            pending.append({
                "event": "attempt_terminal",
                "tid": tid,
                "attempt": attempt,
                "execution_id": execution_id,
                "status": "stopped",
            })
        pending.append({
            "event": "attempt_rewound",
            "tid": tid,
            "attempt": attempt,
            "execution_id": execution_id,
            "from_status": from_status,
            "to_status": to_status,
            "branch_retained": bool(branch_retained),
            "reason": clean_reason,
        })
        return pending

    written = ledger_locked_append_many(build, repo=repo)
    if written:
        return next(ev for ev in written if ev.get("event") == "attempt_rewound")
    return existing_rewound[0]


def claim_execution(
    tid, attempt, execution_id, owner_id, *, replace_owner=None, confirm_stopped=False,
    repo: ctx.RepoContext,
):
    """Compare-and-swap ownership. No expiry: time cannot prove an agent stopped."""
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ctx.TaskDataError("owner_id 必须是非空会话标识")

    def build(events):
        record = _require_exact_current(tid, attempt, execution_id, events)
        if record["state"] != "running":
            raise ctx.TaskDataError("只可领取 running attempt 的执行权")
        previous = record["owner_id"]
        if previous and previous != owner_id:
            if not confirm_stopped or replace_owner != previous:
                raise ctx.TaskDataError(
                    f"execution ownership conflict: owner_id={previous!r}；"
                    "确认原会话已停止后，用 --replace-owner 原owner --confirm-stopped 显式接管"
                )
        elif replace_owner is not None and replace_owner != previous:
            raise ctx.TaskDataError("ownership 已变化；拒绝过期接管")
        return {"event": "execution_claimed", "tid": tid, "attempt": attempt,
                "execution_id": execution_id, "owner_id": owner_id,
                "previous_owner": previous, "confirmed_stopped": confirm_stopped}

    return ledger_locked_append(build, repo=repo)

def terminal_attempt(
    tid: str, attempt: int, execution_id: str, status: str,
    *, repo: ctx.RepoContext,
) -> dict:
    if status not in ctx.LEDGER_TERMINAL_STATUSES:
        raise ctx.TaskDataError("terminal status 必须是 completed/failed/stopped")

    def build(events: list[dict]) -> dict:
        record = _require_exact_current(tid, attempt, execution_id, events)
        if record["state"] != "running":
            raise ctx.TaskDataError(f"attempt state={record['state']!r}，不能 terminal")
        return {
            "event": "attempt_terminal",
            "tid": tid,
            "attempt": attempt,
            "execution_id": execution_id,
            "status": status,
        }

    return ledger_locked_append(build, repo=repo)


def report_attempt(
    tid: str,
    attempt: int,
    execution_id: str,
    status: str,
    *,
    sha: str | None = None,
    fail_class: str | None = None,
    reason: str | None = None,
    repo: ctx.RepoContext,
) -> dict:
    if status not in ctx.LEDGER_REPORT_STATUSES:
        raise ctx.TaskDataError("report status 必须是 done/blocked/failed")
    if fail_class is not None and fail_class not in ctx.LEDGER_FAIL_CLASSES:
        raise ctx.TaskDataError("report class 非法")

    def build(events: list[dict]) -> dict:
        record = _require_exact_current(tid, attempt, execution_id, events)
        if record["state"] != "terminal":
            raise ctx.TaskDataError(
                f"attempt state={record['state']!r}，report 必须在 terminal 后写入"
            )
        terminal_status = record.get("terminal_status", "")
        if status == "done" and terminal_status != "completed":
            raise ctx.TaskDataError(
                f"terminal_status={terminal_status!r} 不可写 report=done；"
                "done 仅匹配 terminal completed"
            )
        if record.get("report") is not None:
            raise ctx.TaskDataError("exact attempt 已存在 report；拒绝覆盖最终业务报告")
        event = {
            "event": "report",
            "tid": tid,
            "attempt": attempt,
            "execution_id": execution_id,
            "status": status,
        }
        if sha:
            event["sha"] = sha
        if fail_class:
            event["class"] = fail_class
        if reason:
            event["reason"] = reason
        return event

    return ledger_locked_append(build, repo=repo)


def append_integrated(
    tid: str,
    attempt: int,
    execution_id: str,
    merge_sha: str,
    *, repo: ctx.RepoContext,
) -> dict:
    events = append_integrated_batch([{
        "tid": tid,
        "attempt": attempt,
        "execution_id": execution_id,
    }], merge_sha, repo=repo)
    if events:
        return events[0]
    raise ctx.TaskDataError(
        f"{tid} attempt={attempt} execution_id={execution_id!r} "
        "append_integrated_batch 返回空：所有 member 已 integrated 到同一 merge_sha"
    )


def append_integrated_batch(
    members: list[dict], merge_sha: str, *, repo: ctx.RepoContext,
) -> list[dict]:
    """Atomically preflight and append every missing exact integrated event."""
    if not isinstance(merge_sha, str) or not merge_sha:
        raise ctx.TaskDataError("merge_sha 必须是非空字符串")

    def build(events: list[dict]) -> list[dict]:
        pending = []
        seen = set()
        for member in members:
            tid = member.get("tid")
            attempt = member.get("attempt")
            execution_id = member.get("execution_id")
            if not isinstance(tid, str) or not ctx.TID_RE.fullmatch(tid):
                raise ctx.TaskDataError(f"integrated member tid 非法：{tid!r}")
            _require_identity_values(attempt, execution_id)
            identity = (tid, attempt, execution_id)
            if identity in seen:
                raise ctx.TaskDataError(f"integrated batch 重复 identity：{identity!r}")
            seen.add(identity)
            record = _require_exact_current(tid, attempt, execution_id, events)
            if record["state"] == "integrated":
                existing_sha = (record.get("integrated") or {}).get("merge_sha")
                if existing_sha != merge_sha:
                    raise ctx.TaskDataError(
                        f"{tid} exact attempt 已 integrated 到 {existing_sha!r}，"
                        f"与 transaction merge_sha={merge_sha!r} 不符"
                    )
                continue
            record = require_exact_terminal(
                tid, attempt, execution_id, events
            )
            if record["terminal_status"] != "completed":
                raise ctx.TaskDataError(
                    f"{tid} terminal status={record['terminal_status']!r}，不能 integrated"
                )
            pending.append({
                "event": "integrated",
                "tid": tid,
                "attempt": attempt,
                "execution_id": execution_id,
                "merge_sha": merge_sha,
            })
        return pending

    return ledger_locked_append_many(build, repo=repo)


def in_flight_attempts(events: list[dict]) -> list[tuple[str, int, dict]]:
    """Return exact attempts that still occupy control-plane capacity."""
    rows = []
    tids = sorted({record["tid"] for record in project_attempts(events).values()})
    for tid in tids:
        records = attempts_for_tid(tid, events)
        current = records[-1] if records else None
        overlaps = overlapping_attempts(tid, events)
        for record in records:
            if record["state"] in {"reserved", "running", "terminal"} and (
                record is current or record["attempt"] in overlaps
            ):
                rows.append((tid, record["attempt"], record))
    return rows


def next_attempt(tid: str, events: list[dict]) -> int:
    return ledger_next_attempt(tid, events)
