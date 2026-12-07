from factory_paths import FACTORY_ROOT
"""E2：阻塞只停所在链；goal-check 在阻塞时 STOPPED，列出阻塞成员与同链被跳过成员（real-git）。"""

import argparse
import contextlib
import io
import pytest

from test_dispatch_integration import git_repo, _task_cli, _prepare_done, _cleanup
from test_queue_topology import _relate
from repo_task import context as ctx
from repo_task import control
from repo_task import goal
from repo_task.goal import _stops_with_skipped

OWNER = "owner-queue"


def _freeze(repo, *tids):
    context = ctx.RepoContext.for_root(repo)
    with contextlib.redirect_stdout(io.StringIO()):
        goal.cmd_goal(argparse.Namespace(tids=list(tids), reset=False, clear=False, check=False, yes=True, repo=context))


def _run_close(repo, tid, result, *extra):
    reason = None
    if "--reason" in extra:
        idx = extra.index("--reason")
        if idx + 1 < len(extra):
            reason = extra[idx + 1]
    fail_class = None
    if "--class" in extra:
        idx = extra.index("--class")
        if idx + 1 < len(extra):
            fail_class = extra[idx + 1]
    context = ctx.RepoContext.for_root(repo)
    with contextlib.redirect_stdout(io.StringIO()):
        control.cmd_run_close(argparse.Namespace(
            tid=tid, owner_id=OWNER, result=result, fail_class=fail_class, reason=reason, repo=context
        ))


def _block(repo, tid, base=None):
    context = ctx.RepoContext.for_root(repo)
    with contextlib.redirect_stdout(io.StringIO()):
        control.cmd_run_begin(argparse.Namespace(tid=tid, owner_id=OWNER, base=base, repo=context))
    _run_close(repo, tid, "blocked", "--reason", "缺密钥")


def _done(repo, tid, slug, **kwargs):
    identity, _, _ = _prepare_done(repo, tid, slug, **kwargs)
    _cleanup(repo, tid, identity)


@pytest.mark.parametrize(
    "relation",
    [
        {"t0002": {"depends_on": "t0001"}},
        {"t0002": {"conflicts_with": "t0001"}},  # 后者单向声明
        {"t0001": {"conflicts_with": "t0002"}},  # 前者单向声明
    ],
)
def test_goal_check_blocked_chain_skips_members_and_other_chain_keeps_goal_going(git_repo, relation):
    for tid, values in relation.items():
        _relate(git_repo, tid, **values)
    _freeze(git_repo, "t0001", "t0002", "t0003")
    _block(git_repo, "t0001")

    # 无关链的 t0003 仍可继续：INCOMPLETE，但保留阻塞点与被跳过成员
    result = _task_cli(git_repo, "goal", "--check")
    assert result.returncode == 2
    assert "stopped_at=t0001 state=blocked skipped=t0002" in result.stdout
    assert "t0003" not in result.stdout.split("skipped=")[1].splitlines()[0]
    assert "GOAL_QUEUE_INCOMPLETE: 0/3 closed" in result.stdout
    assert "GOAL_QUEUE_STOPPED" not in result.stdout

    # 其它链全部闭环后无可继续成员：STOPPED
    _done(git_repo, "t0003", "gamma")
    result = _task_cli(git_repo, "goal", "--check")
    assert result.returncode == 3
    assert "stopped_at=t0001 state=blocked skipped=t0002" in result.stdout
    assert "GOAL_QUEUE_STOPPED: t0001=blocked" in result.stdout


@pytest.mark.parametrize("field", ["depends_on", "conflicts_with"])
def test_goal_check_keeps_frozen_edges_after_main_relation_removed(git_repo, field):
    _relate(git_repo, "t0002", **{field: "t0001"})
    _freeze(git_repo, "t0001", "t0002", "t0003")
    _relate(git_repo, "t0002", **{field: ""})
    _block(git_repo, "t0001")

    result = _task_cli(git_repo, "goal", "--check")
    assert result.returncode == 2
    assert "stopped_at=t0001 state=blocked skipped=t0002" in result.stdout
    assert "GOAL_QUEUE_INCOMPLETE: 0/3 closed" in result.stdout


@pytest.mark.parametrize("field", ["depends_on", "conflicts_with"])
def test_goal_check_ignores_main_edges_added_after_freeze(git_repo, field):
    _freeze(git_repo, "t0001", "t0002")
    _relate(git_repo, "t0002", **{field: "t0001"})
    _block(git_repo, "t0001")

    result = _task_cli(git_repo, "goal", "--check")
    assert result.returncode == 2
    assert "stopped_at=t0001 state=blocked skipped=-" in result.stdout
    assert "GOAL_QUEUE_INCOMPLETE: 0/2 closed" in result.stdout


def test_goal_check_other_chain_running_keeps_goal_incomplete(git_repo):
    _relate(git_repo, "t0002", depends_on="t0001")
    _freeze(git_repo, "t0001", "t0002", "t0003")
    _block(git_repo, "t0001")
    started = _task_cli(git_repo, "run-begin", "t0003", "--owner-id", OWNER)
    assert started.returncode == 0, started.stderr

    result = _task_cli(git_repo, "goal", "--check")
    assert result.returncode == 2
    assert "t0003 running" in result.stdout
    assert "stopped_at=t0001 state=blocked skipped=t0002" in result.stdout


def test_goal_check_stopped_when_only_skipped_members_remain(git_repo):
    _relate(git_repo, "t0002", depends_on="t0001")
    _freeze(git_repo, "t0001", "t0002")
    _block(git_repo, "t0001")

    result = _task_cli(git_repo, "goal", "--check")
    assert result.returncode == 3
    assert "t0002 pending" in result.stdout
    assert "stopped_at=t0001 state=blocked skipped=t0002" in result.stdout
    assert "GOAL_QUEUE_STOPPED: t0001=blocked" in result.stdout


def test_goal_check_stopped_even_when_other_chains_are_fully_executed(git_repo):
    _relate(git_repo, "t0002", depends_on="t0001")
    _freeze(git_repo, "t0001", "t0002", "t0003")
    _block(git_repo, "t0001")
    _done(git_repo, "t0003", "gamma")

    result = _task_cli(git_repo, "goal", "--check")
    assert result.returncode == 3
    assert "t0003 closed" in result.stdout
    assert "stopped_at=t0001 state=blocked skipped=t0002" in result.stdout
    assert "GOAL_QUEUE_STOPPED: t0001=blocked" in result.stdout
    assert "GOAL_QUEUE_COMPLETE" not in result.stdout


def test_goal_check_skips_only_members_after_the_block_in_a_chain(git_repo):
    _relate(git_repo, "t0002", depends_on="t0001")
    _relate(git_repo, "t0003", depends_on="t0002")
    _freeze(git_repo, "t0001", "t0002", "t0003")
    _done(git_repo, "t0001", "alpha")
    _block(git_repo, "t0002", base="t0001_alpha")

    result = _task_cli(git_repo, "goal", "--check")
    assert result.returncode == 3
    assert "t0001 closed" in result.stdout
    assert "stopped_at=t0002 state=blocked skipped=t0003" in result.stdout


def test_goal_check_blocked_last_member_has_no_skipped(git_repo):
    _freeze(git_repo, "t0001", "t0002", "t0003")
    _done(git_repo, "t0001", "alpha")
    _block(git_repo, "t0002")
    # t0003 无关且未执行：可继续
    result = _task_cli(git_repo, "goal", "--check")
    assert result.returncode == 2
    assert "stopped_at=t0002 state=blocked skipped=-" in result.stdout

    _done(git_repo, "t0003", "gamma")
    result = _task_cli(git_repo, "goal", "--check")
    assert result.returncode == 3
    assert "stopped_at=t0002 state=blocked skipped=-" in result.stdout
    assert "GOAL_QUEUE_STOPPED: t0002=blocked" in result.stdout


def test_goal_check_without_block_stays_incomplete_with_pending_chains(git_repo):
    _relate(git_repo, "t0002", depends_on="t0001")
    _freeze(git_repo, "t0001", "t0002", "t0003")
    _done(git_repo, "t0001", "alpha")

    result = _task_cli(git_repo, "goal", "--check")
    assert result.returncode == 2
    assert "GOAL_QUEUE_INCOMPLETE: 1/3 closed" in result.stdout
    assert "stopped_at=" not in result.stdout


def test_goal_check_complete_output_is_unchanged_by_chains(git_repo):
    _relate(git_repo, "t0002", depends_on="t0001")
    _freeze(git_repo, "t0001", "t0002", "t0003")
    _done(git_repo, "t0001", "alpha")
    _done(git_repo, "t0002", "beta", base="t0001_alpha")
    _done(git_repo, "t0003", "gamma")

    result = _task_cli(git_repo, "goal", "--check")
    assert result.returncode == 0, result.stdout
    assert "execution_complete=true integrated=0/3" in result.stdout
    assert "awaiting_merge=3 tids=t0001,t0002,t0003" in result.stdout
    assert "GOAL_QUEUE_COMPLETE" in result.stdout
    assert "stopped_at=" not in result.stdout


def test_stops_with_skipped_assigns_members_to_nearest_previous_stop():
    edges = [
        {"type": "dep", "from": "t0001", "to": "t0002"},
        {"type": "dep", "from": "t0002", "to": "t0003"},
        {"type": "dep", "from": "t0003", "to": "t0004"},
    ]
    states = {"t0001": "blocked", "t0002": "pending", "t0003": "failed", "t0004": "pending", "t0005": "pending"}
    assert _stops_with_skipped(["t0001", "t0002", "t0003", "t0004", "t0005"], edges, states) == [
        ("t0001", "blocked", ["t0002"]),
        ("t0003", "failed", ["t0004"]),
    ]
