"""Ledger integrity and integration lock tests."""

import json
from pathlib import Path

import pytest

from repo_persistence import context as ctx
from repo_services.integration import verify as integration_verify
from git_repo_support import state_dir


def test_ledger_read_filtered_by_tid_and_fast_allocate(tmp_path):
    """验证大型账本下按 tid 快速预过滤读取与单次打开追加优化（Issue #57）。"""
    from repo_persistence import context as ctx
    from repo_persistence.ledger_store import ledger_allocate_attempt, ledger_append, ledger_read

    runtime = state_dir(tmp_path)
    runtime.mkdir(parents=True, exist_ok=True)
    ledger_path = runtime / "ledger.jsonl"
    repo = ctx.RepoContext.for_root(tmp_path)

    # 1. 模拟写入 500 条其他任务记录
    lines = [json.dumps({"tid": f"t{i:04d}", "attempt": 1, "event": "start"}) for i in range(2, 502)]
    # 加入 t0001 的 attempt 1 记录
    lines.append(json.dumps({"tid": "t0001", "attempt": 1, "event": "start"}))
    ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 2. 仅读 t0001 的记录
    t0001_events = ledger_read(tid="t0001", repo=repo)
    assert len(t0001_events) == 1
    assert t0001_events[0]["tid"] == "t0001"

    # 3. 为 t0001 分配下一个 attempt，应为 2
    allocated = ledger_allocate_attempt(
        "t0001", lambda att, ev: {"event": "attempt_reserved", "state": "running"}, repo=repo
    )
    assert allocated["attempt"] == 2
    assert allocated["tid"] == "t0001"

    # 4. 再次按 tid 读，包含两条
    t0001_events2 = ledger_read(tid="t0001", repo=repo)
    assert len(t0001_events2) == 2


def test_corrupt_tail_line_blocks_filtered_read_and_append(tmp_path):
    """P2-3：不含 tid 的损坏尾行不得被预筛跳过；写入口须先验证账本完整性。"""
    from repo_persistence import context as ctx
    from repo_persistence.ledger_store import ledger_allocate_attempt, ledger_append, ledger_read

    runtime = state_dir(tmp_path)
    runtime.mkdir(parents=True, exist_ok=True)
    ledger_path = runtime / "ledger.jsonl"
    good = json.dumps({"tid": "t0001", "attempt": 1, "event": "start"})
    corrupt = '{"event": "attempt_reserved", "ti'
    original = good + "\n" + corrupt
    ledger_path.write_text(original, encoding="utf-8")
    repo = ctx.RepoContext.for_root(tmp_path)

    with pytest.raises(ctx.TaskDataError):
        ledger_read(tid="t0001", repo=repo)
    with pytest.raises(ctx.TaskDataError):
        ledger_append({"tid": "t0001", "event": "probe"}, repo=repo)
    with pytest.raises(ctx.TaskDataError):
        ledger_allocate_attempt("t0001", lambda att, ev: {"event": "start"}, repo=repo)

    assert ledger_path.read_text(encoding="utf-8") == original


def test_ledger_unreadable_fails_closed_instead_of_reusing_attempt(tmp_path, monkeypatch):
    """账本存在但不可读时必须拒绝，不能按空账本重新分配 attempt（Issue #70）。"""
    from repo_persistence import context as ctx
    from repo_persistence.ledger_store import ledger_allocate_attempt, ledger_read

    repo_root = tmp_path / "repo"
    runtime = state_dir(repo_root)
    runtime.mkdir(parents=True, exist_ok=True)
    ledger_path = runtime / "ledger.jsonl"
    ledger_path.write_text(
        json.dumps({"tid": "t0001", "attempt": 1, "event": "start"}) + "\n",
        encoding="utf-8",
    )
    repo = ctx.RepoContext.for_root(repo_root)

    real_open = Path.open

    def denied(self, *args, **kwargs):
        mode = args[0] if args else kwargs.get("mode", "r")
        if self == ledger_path and "r" in mode and "+" not in mode:
            raise PermissionError(13, "Permission denied", str(self))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(ctx.TaskDataError, match="无法读取"):
        ledger_read(repo=repo)
    with pytest.raises(ctx.TaskDataError, match="无法读取"):
        ledger_allocate_attempt(
            "t0001", lambda att, ev: {"event": "attempt_reserved", "state": "running"}, repo=repo
        )
    with real_open(ledger_path, "r", encoding="utf-8") as stream:
        assert stream.read().count("\n") == 1


def test_chain_locked_uses_shared_file_lock(tmp_path, monkeypatch):
    """验证 integration_verify._chain_locked 统一使用 locks.file_lock（Issue #56）。"""
    from repo_persistence import locks as locks

    lock_calls = []

    real_file_lock = locks.file_lock
    def spy_file_lock(path):
        lock_calls.append(path)
        return real_file_lock(path)

    monkeypatch.setattr(integration_verify, "file_lock", spy_file_lock)
    monkeypatch.setattr(integration_verify, "_integration_lock_path", lambda repo=None: tmp_path / "integrate.lock")

    @integration_verify._chain_locked
    def my_action(val, repo=None):
        return val * 2

    assert my_action(21, repo=ctx.RepoContext.for_root(tmp_path)) == 42
    assert len(lock_calls) == 1
    assert lock_calls[0] == tmp_path / "integrate.lock"
