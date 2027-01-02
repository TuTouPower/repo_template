"""task.py rewind 回退 流程用例。

从 test_task_start_flow 拆分；fixture 与 helper 仍由 test_task_start_flow 提供。"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT
from types import SimpleNamespace

import pytest

from repo_services import task_state_service as lifecycle_task_state_service


SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
TASK_TEMPLATE_DIR = SCRIPTS_DIR.parent / "docs" / "task_template"
sys.path.insert(0, str(SCRIPTS_DIR))

from review_support import ensure_review_evidence, configure_project_verification, valid_spec
from task_flow_support import mark_done, finish_cli, prepare_finish

from repo_persistence import context as ctx
from repo_services import attempts as attempts
from repo_services import control as control
from repo_services.monitoring.review_scope import review_scope_fingerprint
from repo_persistence.markdown import parse_front_matter, write_front_matter


from test_task_start_flow import (
    _check_ac, _finish_commit_cleanup, _git, _handoff, _identity_args, _ledger,
    _reserve, _rewind, _set_spec, _start, _task_cli, _terminal, _valid_spec,
    _valid_task_body, _worktree_path, _write_handoff, _write_worktree_include,
    git_repo, state_file,
)


def test_rewind_discards_uncommitted_activation_and_removes_empty_branch(git_repo):
    _start(git_repo)
    worktree = _worktree_path(git_repo)

    lifecycle_task_state_service.cmd_rewind(
        argparse.Namespace(
            tid="t0001", to="todo", reason="撤回", yes=True,
            repo=ctx.RepoContext.for_root(git_repo),
        )
    )

    assert not worktree.exists()
    assert _git(git_repo, "branch", "--list", "t0001_alpha").stdout.strip() == ""
    fm, _ = parse_front_matter(git_repo / "docs/tasks/t0001_alpha/progress.md")
    assert fm["status"] == "todo"
    assert fm["worktree"] == ""
    assert "rewound: effective=active -> todo" in fm["note"]
    assert "main 记录为 todo" in fm["note"]

def test_rewind_keeps_branch_with_own_commits_and_guides(git_repo, capsys):
    """T1：rewind 后分支有 task commit 时保留分支并输出恢复指引。"""
    _start(git_repo)
    worktree = _worktree_path(git_repo)
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "checkpoint")

    _rewind(git_repo)

    # 分支保留（own_commits=True，不删除）
    assert _git(git_repo, "branch", "--list", "t0001_alpha").stdout.strip() == "t0001_alpha"
    assert not worktree.exists()
    fm, _ = parse_front_matter(git_repo / "docs/tasks/t0001_alpha/progress.md")
    assert fm["status"] == "todo"
    assert fm["branch"] == ""

def test_rewind_without_yes_warns_branch_kept_and_recovery(git_repo, monkeypatch, capsys):
    """rewind 交互确认时输出分支保留与恢复指引。"""
    _start(git_repo)
    worktree = _worktree_path(git_repo)
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "checkpoint")
    monkeypatch.setattr("builtins.input", lambda: "y")

    _rewind(git_repo, yes=False)

    err = capsys.readouterr().err
    assert "将保留" in err
    assert "git branch -D t0001_alpha" in err
    assert "git worktree add" in err

def test_rewind_todo_not_covered_by_stale_branch(git_repo):
    """A31：rewind 保留分支后，view 读到 main 的 todo，而非旧分支 active。"""
    _start(git_repo)
    worktree = _worktree_path(git_repo)
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "checkpoint")
    _rewind(git_repo, "t0001")
    # 分支保留（own commit），main 已显式回 todo
    assert _git(git_repo, "branch", "--list", "t0001_alpha").stdout.strip() == "t0001_alpha"
    assert not worktree.exists()

    result = _task_cli(git_repo, "view")

    assert result.returncode == 0, result.stderr
    assert "[运行中] active 0" in result.stdout
    assert "t0001  alpha" in result.stdout

def test_rewind_rejects_foreign_registered_branch(git_repo):
    """rewind 拒绝强制删除登记为其他分支的 worktree。"""
    _start(git_repo)
    worktree = _worktree_path(git_repo)
    # 把 worktree 切到另一个分支（模拟路径被其他分支占用）
    _git(worktree, "switch", "-c", "t0999_other")

    with pytest.raises(SystemExit, match="不符"):
        _rewind(git_repo)

    assert worktree.exists()

def test_rewind_audit_failure_persists_trace_and_reports_real_state(git_repo, monkeypatch):
    """审计失败时按实际状态提示，并把结果写入 note 以便追溯（Issue #76）。"""
    _start(git_repo, "t0001")

    def fail_audit(*args, **kwargs):
        raise ctx.TaskDataError("audit unavailable")

    monkeypatch.setattr(lifecycle_task_state_service, "append_audit", fail_audit)
    with pytest.raises(SystemExit, match="审计写入失败"):
        lifecycle_task_state_service.cmd_rewind(
            argparse.Namespace(
                tid="t0001", to=None, reason="audit failure", yes=True,
                repo=ctx.RepoContext.for_root(git_repo),
            )
        )
    note = git_repo / "docs/tasks/t0001_alpha/progress.md"
    fm, body = parse_front_matter(note)
    assert fm["status"] == "todo"
    assert "rewind audit failed" in fm["note"]
    assert not _worktree_path(git_repo, "t0001").exists()

def test_rewind_write_failure_appends_failed_audit_marker(git_repo, monkeypatch):
    """验证 rewind 状态写入失败时记录 rewind_failed 审计标记，权威状态与审计不分叉（Issue #36）。"""
    import argparse

    _start(git_repo, "t0001")
    audit_file = state_file(git_repo, "tasks_audit.log")

    def fail_write(*args, **kwargs):
        raise OSError("injected disk failure")

    monkeypatch.setattr(lifecycle_task_state_service, "write_front_matter", fail_write)

    # 尝试 rewind，预期失败退出
    with pytest.raises(SystemExit, match="rewind 状态写入失败"):
        lifecycle_task_state_service.cmd_rewind(argparse.Namespace(
            tid="t0001", to=None, reason="test failure", yes=True,
            repo=ctx.RepoContext.for_root(git_repo),
        ))

    audit_text = audit_file.read_text(encoding="utf-8")
    assert "rewind_failed" in audit_text
    assert "injected disk failure" in audit_text


def test_rewind_todo_not_covered_by_dropped_branch(git_repo):
    """worktree 内 drop 后 rewind 保留分支，view 不得再把 dropped 当有效状态。"""
    _start(git_repo)
    worktree = _worktree_path(git_repo)
    note = worktree / "docs/tasks/t0001_alpha/progress.md"
    fm, body = parse_front_matter(note)
    fm["status"] = "dropped"
    fm["resolution"] = "obsolete"
    fm["note"] = "dropped in worktree"
    write_front_matter(note, fm, body)
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "drop in worktree")

    _rewind(git_repo, "t0001")

    assert _git(git_repo, "branch", "--list", "t0001_alpha").stdout.strip() == "t0001_alpha"
    result = _task_cli(git_repo, "view")
    assert result.returncode == 0, result.stderr
    assert "[运行中] active 0" in result.stdout
    assert "t0001  alpha" in result.stdout


def test_rewind_after_run_begin_closes_ledger_and_allows_clean_restart(git_repo, tmp_path):
    """Issue #121：run-begin 后无提交 rewind 须闭合账本（attempt_terminal + attempt_rewound），
    recovery inspect 返回 pending，提交维护改动后可重新 run-begin 分配 attempt=2 并走通全流程。
    """
    owner = "owner-121"
    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    first = json.loads(begun.stdout)
    assert first["attempt"] == 1

    rewound = _task_cli(git_repo, "rewind", "t0001", "--yes", "--reason", "误启动撤回")
    assert rewound.returncode == 0, rewound.stderr

    assert not _worktree_path(git_repo, "t0001").exists()
    assert _git(git_repo, "branch", "--list", "t0001_alpha").stdout.strip() == ""

    events = _ledger(git_repo)
    assert [e["event"] for e in events] == [
        "start", "attempt_reserved", "execution_claimed", "attempt_terminal", "attempt_rewound",
    ]
    assert events[-2]["status"] == "stopped"
    assert events[-1]["attempt"] == 1
    assert events[-1]["execution_id"] == first["execution_id"]
    assert events[-1]["from_status"] == "active"
    assert events[-1]["to_status"] == "todo"
    assert events[-1]["branch_retained"] is False
    assert attempts.in_flight_attempts(events) == []

    inspected = _task_cli(git_repo, "recovery", "inspect", "t0001")
    assert inspected.returncode == 0, inspected.stderr
    state = json.loads(inspected.stdout)
    assert state["phase"] == "pending"
    assert state["attempt"] == 1

    # 已撤回的 attempt 禁止再 run-close（含 blocked）
    close_rejected = _task_cli(
        git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "blocked", "--reason", "dup",
    )
    assert close_rejected.returncode != 0
    assert "rewind" in close_rejected.stderr

    # 提交主仓 rewind 维护记录后重新 run-begin：分配 attempt #2，全流程可 finish/run-close/integrate
    _git(git_repo, "add", "docs/tasks/t0001_alpha/progress.md")
    _git(git_repo, "commit", "-m", "chore(task): rewind t0001")

    begun2 = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun2.returncode == 0, begun2.stderr
    second = json.loads(begun2.stdout)
    assert second["attempt"] == 2
    assert second["execution_id"] != first["execution_id"]

    wt2 = Path(second["worktree"])
    msg = prepare_finish(
        wt2, "t0001", "alpha",
        mutate=lambda w: (w / "restarted.txt").write_text("ok\n", encoding="utf-8"),
    )
    assert finish_cli(wt2, "t0001", owner, msg).returncode == 0
    closed = _task_cli(git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "done")
    assert closed.returncode == 0, closed.stderr
    assert _task_cli(git_repo, "integrate", "t0001").returncode == 0
    assert _task_cli(git_repo, "integrate", "t0001", "--continue").returncode == 0
    assert (git_repo / "restarted.txt").read_text(encoding="utf-8") == "ok\n"


def test_rewind_after_failed_run_close_appends_rewound_and_restarts(git_repo):
    """run-close --result failed 保留 worktree 后执行 rewind，追加 attempt_rewound 且可重启。"""
    owner = "owner-failed-rewind"
    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    closed = _task_cli(
        git_repo, "run-close", "t0001", "--owner-id", owner,
        "--result", "failed", "--class", "infra", "--reason", "环境故障",
    )
    assert closed.returncode == 0, closed.stderr

    rewound = _task_cli(git_repo, "rewind", "t0001", "--yes", "--reason", "撤回重来")
    assert rewound.returncode == 0, rewound.stderr

    events = _ledger(git_repo)
    assert [e["event"] for e in events] == [
        "start", "attempt_reserved", "execution_claimed", "attempt_terminal", "report", "attempt_rewound",
    ]
    state = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0001").stdout)
    assert state["phase"] == "pending"

    _git(git_repo, "add", "docs/tasks/t0001_alpha/progress.md")
    _git(git_repo, "commit", "-m", "chore(task): rewind after failed")
    begun2 = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun2.returncode == 0, begun2.stderr
    assert json.loads(begun2.stdout)["attempt"] == 2


def test_rewind_with_retained_branch_blocks_restart_until_branch_deleted(git_repo):
    """分支含提交被 rewind 保留时：recovery inspect 报 needs_attention 指引删分支，删后变 pending 可重启。"""
    owner = "owner-retained"
    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    wt = _worktree_path(git_repo, "t0001")
    (wt / "wip.txt").write_text("wip\n", encoding="utf-8")
    _git(wt, "add", "wip.txt")
    _git(wt, "commit", "-m", "wip checkpoint")

    rewound = _task_cli(git_repo, "rewind", "t0001", "--yes", "--reason", "先回退")
    assert rewound.returncode == 0, rewound.stderr
    assert _git(git_repo, "branch", "--list", "t0001_alpha").stdout.strip() == "t0001_alpha"

    state = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0001").stdout)
    assert state["phase"] == "needs_attention"
    assert "git branch -D t0001_alpha" in state["action"]

    blocked = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert blocked.returncode != 0
    assert "分支" in blocked.stderr

    _git(git_repo, "branch", "-D", "t0001_alpha")
    _git(git_repo, "add", "docs/tasks/t0001_alpha/progress.md")
    _git(git_repo, "commit", "-m", "chore(task): rewind with retained branch cleaned")

    state2 = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0001").stdout)
    assert state2["phase"] == "pending"
    begun2 = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun2.returncode == 0, begun2.stderr
    assert json.loads(begun2.stdout)["attempt"] == 2


@pytest.mark.parametrize("close_failed", [False, True])
def test_rewind_reconciles_legacy_unclosed_ledger_after_todo_rewind(git_repo, close_failed):
    """Issue #121 存量现场：旧版 rewind 已删 worktree/分支且主仓为 todo，但账本留有未撤回 attempt
    （running 或 failed）；recovery inspect 报 needs_attention 并指引 rewind，执行 rewind 补闭合后可重启。
    """
    owner = "owner-legacy"
    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    if close_failed:
        closed = _task_cli(
            git_repo, "run-close", "t0001", "--owner-id", owner,
            "--result", "failed", "--class", "infra", "--reason", "manual close",
        )
        assert closed.returncode == 0, closed.stderr
    # 模拟旧版 rewind：只删 worktree 和空分支，主仓保持 todo，未写 attempt_rewound
    wt = _worktree_path(git_repo, "t0001")
    _git(git_repo, "worktree", "remove", "--force", str(wt))
    _git(git_repo, "branch", "-D", "t0001_alpha")

    state = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0001").stdout)
    assert state["phase"] == "needs_attention"
    assert "task.py rewind t0001 --yes --reason" in state["action"]

    # 未显式 rewind 闭合前，run-begin 必须拒绝（不做隐式恢复）
    rejected = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert rejected.returncode != 0
    assert "attempt" in rejected.stderr

    # 执行 rewind 幂等补闭合账本（不动主仓 progress.md）
    before_progress = (git_repo / "docs/tasks/t0001_alpha/progress.md").read_text(encoding="utf-8")
    reconciled = _task_cli(git_repo, "rewind", "t0001", "--yes", "--reason", "补闭合旧版撤回账本")
    assert reconciled.returncode == 0, reconciled.stderr
    assert (git_repo / "docs/tasks/t0001_alpha/progress.md").read_text(encoding="utf-8") == before_progress

    state2 = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0001").stdout)
    assert state2["phase"] == "pending"

    begun2 = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun2.returncode == 0, begun2.stderr
    assert json.loads(begun2.stdout)["attempt"] == 2


def test_rewind_rejects_completed_and_integrated_attempts_and_clears_statusline(git_repo):
    """防护边界：completed/done 或 integrated 的 attempt 拒绝 rewind；合法 rewind 立刻使 statusline 失效。"""
    from repo_services import statusline as statusline

    owner = "owner-guard"
    begun = _task_cli(
        git_repo, "run-begin", "t0001", "--owner-id", owner, "--session-id", "sess-121",
    )
    assert begun.returncode == 0, begun.stderr
    assert statusline.current_worktree(str(git_repo), "sess-121") == str(_worktree_path(git_repo, "t0001").resolve())

    rewound = _task_cli(git_repo, "rewind", "t0001", "--yes", "--reason", "撤回检验 statusline")
    assert rewound.returncode == 0, rewound.stderr
    assert statusline.resolve_worktree(str(git_repo), "t0001") == ""
    assert statusline.current_worktree(str(git_repo), "sess-121") == ""

    # completed/done 后即使本地分支丢失，主仓 todo 仍拒绝通过 rewind 抹除 completed attempt
    begun_b = _task_cli(git_repo, "run-begin", "t0002", "--owner-id", owner)
    assert begun_b.returncode == 0, begun_b.stderr
    wt_b = _worktree_path(git_repo, "t0002")
    msg_b = prepare_finish(
        wt_b, "t0002", "beta",
        mutate=lambda w: (w / "b.txt").write_text("b\n", encoding="utf-8"),
    )
    assert finish_cli(wt_b, "t0002", owner, msg_b).returncode == 0
    assert _task_cli(git_repo, "run-close", "t0002", "--owner-id", owner, "--result", "done").returncode == 0
    _git(git_repo, "branch", "-D", "t0002_beta")

    deny = _task_cli(git_repo, "rewind", "t0002", "--yes", "--reason", "非法撤回 completed")
    assert deny.returncode != 0
    assert "已完成或已集成" in deny.stderr
    state_b = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0002").stdout)
    assert state_b["phase"] == "needs_attention"
    assert "task.py rewind" not in state_b["action"]
