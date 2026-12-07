"""状态迁入 Git common dir；事务由 apply 统一管理。"""

import shutil
from pathlib import Path

from repo_task import file_transaction
from repo_task.context import common_state_dir

from . import context as ctx
from .common import _git, finished_legacy_transactions

LEDGER = "dispatch_ledger.jsonl"
LEDGER_LOCK = "dispatch_ledger.lock"
AUDIT = "tasks_audit.log"
GOAL = "goal_queue.json"
STATUSLINE = "statusline_workdir.jsonl"
SYNC_STATE = "sync_state.json"
EXECUTION_CONTEXT = "execution_context.json"
LEGACY_RUNTIME = ("docs", "runtime")
LEGACY_SCRATCH = ".scratch"
KNOWN_RUNTIME_NAMES = frozenset(
    {LEDGER, LEDGER_LOCK, AUDIT, GOAL, STATUSLINE, EXECUTION_CONTEXT}
)


def _state_file_root(sync: ctx.SyncContext) -> Path:
    return common_state_dir(sync.consumer)


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _statusline_source(sync: ctx.SyncContext) -> Path | None:
    runtime = sync.consumer.joinpath(*LEGACY_RUNTIME) / STATUSLINE
    scratch = sync.consumer / LEGACY_SCRATCH / STATUSLINE
    if _present(runtime) and _present(scratch):
        raise ctx.SyncError(
            f"{sync.rel(runtime)} 与 {sync.rel(scratch)} 同时存在，"
            "无法判断旧 statusline 来源；停止迁移，人工保留一个后再执行"
        )
    if _present(scratch):
        return scratch
    if _present(runtime):
        return runtime
    return None


def retired_graph_transaction(sync: ctx.SyncContext) -> Path | None:
    """检查 common 状态目录中已废弃的 graph_transaction/ 目录；未结束或损坏立即阻断，已结束返回路径供清理。"""
    from repo_task.file_transaction import FINISHED_STATUSES
    import json

    gt_dir = _state_file_root(sync) / "graph_transaction"
    try:
        if gt_dir.parent.is_symlink() or gt_dir.is_symlink():
            raise ValueError("路径是软链")
        if not gt_dir.exists():
            return None
        if not gt_dir.is_dir():
            raise ValueError("路径不是目录")
        journal = gt_dir / "transaction.json"
        if journal.is_symlink():
            raise ValueError("journal 是软链")
        if not journal.exists() and not any(gt_dir.iterdir()):
            return gt_dir
        data = json.loads(journal.read_text(encoding="utf-8"))
        status = data.get("status") if isinstance(data, dict) else None
        if not isinstance(status, str) or status not in FINISHED_STATUSES:
            raise ValueError(f"未结束或状态非法：{status!r}")
    except (OSError, UnicodeError, ValueError) as error:
        raise ctx.SyncError(
            f"旧图事务 @state/graph_transaction 无法退役（{error}）；停止迁移并保留现场，"
            "须先在旧版本完成恢复或人工核验后再同步"
        ) from error
    return gt_dir


def _unknown_runtime_entries(sync: ctx.SyncContext) -> list[Path]:
    runtime = sync.consumer.joinpath(*LEGACY_RUNTIME)
    if not runtime.is_dir():
        return []
    unknown = []
    for entry in sorted(runtime.iterdir(), key=lambda path: path.name):
        if entry.name not in KNOWN_RUNTIME_NAMES:
            unknown.append(entry)
        elif entry.name == LEDGER_LOCK and not (entry.is_file() or entry.is_symlink()):
            unknown.append(entry)
    return unknown


def _locks(sync: ctx.SyncContext) -> list[Path]:
    lock = sync.consumer.joinpath(*LEGACY_RUNTIME) / LEDGER_LOCK
    return [lock] if lock.is_file() or lock.is_symlink() else []


def _sources(sync: ctx.SyncContext) -> list[tuple[Path, Path]]:
    consumer = sync.consumer
    runtime = consumer.joinpath(*LEGACY_RUNTIME)
    pairs: list[tuple[Path, Path]] = []
    for name, target in (
        (LEDGER, "ledger.jsonl"),
        (AUDIT, AUDIT),
        (GOAL, GOAL),
    ):
        source = runtime / name
        if _present(source):
            pairs.append((source, _state_file_root(sync) / target))
    statusline = _statusline_source(sync)
    if statusline is not None:
        pairs.append((statusline, _state_file_root(sync) / STATUSLINE))
    legacy_state = consumer / ".repo_template" / SYNC_STATE
    if _present(legacy_state):
        pairs.append((legacy_state, _state_file_root(sync) / SYNC_STATE))
    return pairs


def state_root_migration_status(sync: ctx.SyncContext) -> list[str]:
    findings = []
    try:
        findings.extend(f"删除已结束旧事务：{sync.rel(path)}" for path in finished_legacy_transactions(sync))
        if retired_graph_transaction(sync) is not None:
            findings.append("删除已退役旧图事务目录：@state/graph_transaction")
    except ctx.SyncError as error:
        findings.append(str(error))
    runtime = sync.consumer.joinpath(*LEGACY_RUNTIME)
    if _present(runtime / EXECUTION_CONTEXT):
        findings.append(
            f"{sync.rel(runtime / EXECUTION_CONTEXT)} 残留 worktree 执行上下文；"
            "先收尾所有 worktree 并人工处理，不能静默迁移"
        )
    for path in _unknown_runtime_entries(sync):
        findings.append(
            f"{sync.rel(path)} 为未知残留；写入前需人工处理，state-root 迁移会停止"
        )
    try:
        sources = _sources(sync)
    except ctx.SyncError as error:
        findings.append(str(error))
        sources = []
    for source, target in sources:
        findings.append(f"{sync.rel(source)} -> {sync.rel(target)}")
    for lock in _locks(sync):
        findings.append(f"清理 {sync.rel(lock)}")
    return findings


def _registered_worktrees(sync: ctx.SyncContext) -> list[str]:
    result = _git(sync.consumer, "worktree", "list", "--porcelain")
    if result.returncode != 0:
        raise ctx.SyncError(f"无法检查 worktree：{result.stderr.strip()}")
    entries = []
    current = {}
    for line in result.stdout.splitlines() + [""]:
        if not line:
            if current.get("worktree"):
                entries.append(current)
            current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    primary = str(sync.consumer.resolve())
    extra = [item for item in entries if str(Path(item["worktree"]).resolve()) != primary]
    return [item.get("branch", item["worktree"]) for item in extra]


def _copy_verify(source: Path, target: Path) -> None:
    file_transaction._copy(source, target)
    if source.is_file() and not source.is_symlink():
        if source.read_bytes() != target.read_bytes():
            raise ctx.SyncError(f"迁移校验失败：{source} 与 {target} 字节不一致")
    elif source.is_dir():
        for path in source.rglob("*"):
            if path.is_file() and not path.is_symlink():
                relative = path.relative_to(source)
                if path.read_bytes() != (target / relative).read_bytes():
                    raise ctx.SyncError(f"迁移校验失败：{path} 与 {(target / relative)} 字节不一致")


def migrate_state_root(sync: ctx.SyncContext, *, write: bool = False) -> list[str]:
    if not (sync.consumer / ".git").exists():
        raise ctx.SyncError("state-root 迁移需要 Git 仓库")
    worktrees = _registered_worktrees(sync)
    if worktrees:
        raise ctx.SyncError(
            "仍有已登记 worktree，停止 state-root 迁移：\n- " + "\n- ".join(worktrees)
        )
    runtime = sync.consumer.joinpath(*LEGACY_RUNTIME)
    if _present(runtime / EXECUTION_CONTEXT):
        raise ctx.SyncError(
            f"{sync.rel(runtime / EXECUTION_CONTEXT)} 残留 worktree 执行上下文；先收尾所有 worktree"
        )
    unknown = _unknown_runtime_entries(sync)
    if unknown:
        raise ctx.SyncError(
            "docs/runtime 存在未知残留，停止 state-root 迁移：\n- "
            + "\n- ".join(sync.rel(path) for path in unknown)
        )
    retired = finished_legacy_transactions(sync)
    retired_gt = retired_graph_transaction(sync)
    if retired_gt is not None:
        retired = [*retired, retired_gt]
    sources = _sources(sync)
    locks = _locks(sync)
    for source, _target in sources:
        if source.is_symlink() or not source.is_file():
            raise ctx.SyncError(f"{sync.rel(source)} 不是普通状态文件；请先人工核对")
    if not sources and not locks and not retired:
        return []
    conflicts = [str(target) for _source, target in sources if _present(target)]
    if conflicts:
        raise ctx.SyncError(
            "目标 common 状态目录已有文件，拒绝覆盖：\n- " + "\n- ".join(conflicts)
        )
    reports = [f"{sync.rel(source)} -> {sync.rel(target)}" for source, target in sources]
    reports.extend(f"清理 {sync.rel(lock)}" for lock in locks)
    reports.extend(
        f"删除已结束旧事务：{sync.rel(path) if sync.contains(path) else '@state/' + path.name}"
        for path in retired
    )
    if not write:
        return reports

    for path in retired:
        shutil.rmtree(path)
    for source, target in sources:
        _copy_verify(source, target)
        source.unlink()
    for lock in locks:
        lock.unlink()
    if runtime.is_dir() and not any(runtime.iterdir()):
        runtime.rmdir()
    for source, target in sources:
        if _present(source):
            raise ctx.SyncError(f"旧路径未清空：{source}")
        if not _present(target):
            raise ctx.SyncError(f"新路径缺失：{target}")
    return reports
