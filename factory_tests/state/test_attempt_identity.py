"""C4/C5：attempt reserve 无 --executor；exact identity 省略时自动解析，显式值须一致。"""

from argparse import Namespace
import json

import pytest

from test_dispatch_integration import (
    git_repo, _git, _task_cli, _prepare_done, _reserve, _identity_args,
    _worktree, _read_ledger,
)
from git_repo_support import state_file, worktree_state_file
from repo_services import attempts as attempts
from repo_persistence import context as ctx

from repo_services.integration import start as integration_start


def _ledger_count(repo):
    return len(_read_ledger(repo))


def _start(repo, tid="t0001"):
    integration_start.cmd_start(Namespace(tid=tid, base=None, repo=ctx.RepoContext.for_root(repo)))


def test_reserve_executor_flag_is_removed_but_ledger_still_records_inline(git_repo):
    rejected = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", "owner-a", "--executor", "inline")
    assert rejected.returncode != 0
    assert "--executor" in rejected.stderr
    assert not [e for e in _read_ledger(git_repo) if e["event"] == "attempt_reserved"]

    _start(git_repo, "t0001")
    event = _reserve(git_repo, "t0001")
    assert event["executor"] == "inline"
    reserved = [e for e in _read_ledger(git_repo) if e["event"] == "attempt_reserved"]
    assert [e["executor"] for e in reserved] == ["inline"]


def test_identity_flags_are_optional_in_help(git_repo):
    for command in (("recovery", "resume"), ("recovery", "unwind"), ("integrate",)):
        result = _task_cli(git_repo, *command, "--help")
        assert result.returncode == 0, result.stderr
        usage = result.stdout.split("\n\n", 1)[0]
        assert "[--attempt ATTEMPT]" in usage and "[--execution-id EXECUTION_ID]" in usage


def test_claim_terminal_report_resolve_current_identity_from_ledger(git_repo):
    _start(git_repo, "t0001")
    identity = _reserve(git_repo, "t0001")

    claim = _task_cli(git_repo, "recovery", "resume", "t0001", "--owner-id", "owner-a")
    assert claim.returncode == 0, claim.stderr
    claimed = json.loads(claim.stdout)
    assert (claimed["attempt"], claimed["execution_id"]) == (identity["attempt"], identity["execution_id"])
    assert claimed["owner_id"] == "owner-a"

    # claim 的 owner 核对规则不变：另一 owner 不带接管参数仍被拒绝
    conflict = _task_cli(git_repo, "recovery", "resume", "t0001", "--owner-id", "owner-b")
    assert conflict.returncode != 0
    assert "ownership conflict" in conflict.stderr

    closed = _task_cli(
        git_repo, "run-close", "t0001", "--owner-id", "owner-a",
        "--result", "blocked", "--reason", "manual pause",
    )
    assert closed.returncode == 0, closed.stderr
    events = [e for e in _read_ledger(git_repo) if e["event"] in ("attempt_terminal", "report")]
    assert {(e["attempt"], e["execution_id"]) for e in events} == {
        (identity["attempt"], identity["execution_id"])
    }


def test_cleanup_and_integrate_resolve_current_identity_from_ledger(git_repo):
    identity, branch, head = _prepare_done(git_repo, "t0001", "alpha", terminal=False)
    repo_ctx = ctx.RepoContext.for_root(git_repo)
    attempts.claim_execution(
        "t0001", identity["attempt"], identity["execution_id"], "owner-a", repo=repo_ctx
    )
    closed = _task_cli(
        git_repo, "run-close", "t0001", "--owner-id", "owner-a", "--result", "done"
    )
    assert closed.returncode == 0, closed.stderr
    assert not _worktree(git_repo, "t0001").exists()

    prepared = _task_cli(git_repo, "integrate", "t0001")
    assert prepared.returncode == 0, prepared.stderr
    done = _task_cli(git_repo, "integrate", "t0001", "--continue")
    assert done.returncode == 0, done.stderr
    integrated = [e for e in _read_ledger(git_repo) if e["event"] == "integrated"]
    assert [(e["attempt"], e["execution_id"]) for e in integrated] == [
        (identity["attempt"], identity["execution_id"])
    ]


@pytest.mark.parametrize(("command", "extra"), [
    (("recovery", "resume"), ("--owner-id", "owner-a")),
    (("integrate",), ()),
])
def test_explicit_identity_must_match_resolved_identity(git_repo, command, extra):
    if command == ("integrate",):
        identity, _, _ = _prepare_done(git_repo, "t0001", "alpha")
        integration_start._cleanup_worktree(
            "t0001", identity["attempt"], identity["execution_id"],
            repo=ctx.RepoContext.for_root(git_repo),
        )
    else:
        _start(git_repo, "t0001")
        identity = _reserve(git_repo, "t0001")
    before = _ledger_count(git_repo)

    wrong = _task_cli(
        git_repo, *command, "t0001",
        "--attempt", str(identity["attempt"]), "--execution-id", "wrong", *extra,
    )

    assert wrong.returncode != 0
    assert "不一致" in wrong.stderr
    assert _ledger_count(git_repo) == before


def test_partial_explicit_identity_is_rejected(git_repo):
    _start(git_repo, "t0001")
    identity = _reserve(git_repo, "t0001")
    before = _ledger_count(git_repo)

    only_attempt = _task_cli(
        git_repo, "recovery", "resume", "t0001", "--attempt", str(identity["attempt"]),
        "--owner-id", "owner-a",
    )
    only_execution = _task_cli(
        git_repo, "recovery", "resume", "t0001", "--execution-id", identity["execution_id"],
        "--owner-id", "owner-a",
    )

    for result in (only_attempt, only_execution):
        assert result.returncode != 0
        assert "同时提供" in result.stderr
    assert _ledger_count(git_repo) == before


def test_missing_attempt_is_reported_instead_of_guessed(git_repo):
    _start(git_repo, "t0001")
    result = _task_cli(
        git_repo, "run-close", "t0001", "--owner-id", "owner-a",
        "--result", "blocked", "--reason", "probe",
    )
    assert result.returncode != 0
    assert "尚无 attempt" in result.stderr


def test_old_explicit_identity_is_rejected_after_new_attempt(git_repo):
    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", "owner-a")
    assert begun.returncode == 0, begun.stderr
    first = json.loads(begun.stdout)
    closed = _task_cli(
        git_repo, "run-close", "t0001", "--owner-id", "owner-a",
        "--result", "blocked", "--reason", "first pause",
    )
    assert closed.returncode == 0, closed.stderr
    resumed = _task_cli(git_repo, "recovery", "resume", "t0001", "--owner-id", "owner-a")
    assert resumed.returncode == 0, resumed.stderr
    second = json.loads(resumed.stdout)
    assert second["attempt"] == first["attempt"] + 1

    stale = _task_cli(
        git_repo, "recovery", "resume", "t0001", *_identity_args(first), "--owner-id", "owner-a",
    )
    assert stale.returncode != 0
    assert "不一致" in stale.stderr

    current = _task_cli(
        git_repo, "run-close", "t0001", "--owner-id", "owner-a",
        "--result", "blocked", "--reason", "second pause",
    )
    assert current.returncode == 0, current.stderr
    assert json.loads(current.stdout)["attempt"] == second["attempt"]


def test_worktree_resolves_identity_from_execution_context(git_repo):
    _start(git_repo, "t0001")
    identity = _reserve(git_repo, "t0001")
    worktree = _worktree(git_repo, "t0001")
    repo = ctx.RepoContext.for_root(worktree)

    assert attempts.resolve_identity("t0001", repo=repo) == (identity["attempt"], identity["execution_id"])
    assert attempts.resolve_identity(
        "t0001", identity["attempt"], identity["execution_id"], repo=repo
    ) == (identity["attempt"], identity["execution_id"])
    with pytest.raises(ctx.TaskDataError, match="不一致"):
        attempts.resolve_identity("t0001", identity["attempt"], "wrong", repo=repo)

    context_path = worktree_state_file(worktree, "repo-task-execution.json")
    receipt = json.loads(context_path.read_text(encoding="utf-8"))
    receipt["execution_id"] = "stale"
    context_path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ctx.TaskDataError, match="与主仓 ledger 当前 identity"):
        attempts.resolve_identity("t0001", repo=repo)

    context_path.unlink()
    with pytest.raises(ctx.TaskDataError, match="无法从"):
        attempts.resolve_identity("t0001", repo=repo)


def test_omitted_identity_keeps_terminal_gate_and_missing_attempt_error(git_repo):
    # 无 attempt 时省略 identity：明确报错，不猜测
    for args in (("integrate", "t0001"), ("run-close", "t0001", "--owner-id", "owner-a", "--result", "done")):
        result = _task_cli(git_repo, *args)
        assert result.returncode != 0
        assert "尚无 attempt" in result.stderr

    # 当前 attempt 仍 running：省略 identity 解析到它，随后被 terminal 门禁拒绝
    identity, _, _ = _prepare_done(git_repo, "t0001", "alpha", terminal=False)
    result = _task_cli(git_repo, "integrate", "t0001")
    assert result.returncode != 0
    assert "须先 terminal" in result.stderr
    with pytest.raises(SystemExit, match="须先 terminal"):
        integration_start._cleanup_worktree(
            "t0001", *attempts.resolve_identity("t0001", repo=ctx.RepoContext.for_root(git_repo)),
            repo=ctx.RepoContext.for_root(git_repo),
        )
