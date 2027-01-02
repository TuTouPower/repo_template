"""task.py finish / cleanup worktree 流程用例。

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

from repo_services.integration import start as integration_start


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
    git_repo,
)


def test_finish_rejects_uncompleted_ac(git_repo):
    """finish 拦截未打勾的 AC，且零写入。"""
    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", "owner-a")
    assert begun.returncode == 0, begun.stderr
    worktree = _worktree_path(git_repo)
    message = prepare_finish(worktree, "t0001", "alpha", tick_ac=False)
    before = _git(worktree, "status", "--porcelain").stdout

    finished = finish_cli(worktree, "t0001", "owner-a", message)

    assert finished.returncode != 0
    assert "存在未完成 AC（未打勾）：AC-0001" in finished.stderr
    assert _git(worktree, "status", "--porcelain").stdout == before
    assert not (worktree / "docs/archive/tasks/t0001_alpha").exists()


def _cleanup_raises(repo, tid, identity):
    with pytest.raises(SystemExit) as exc:
        integration_start._cleanup_worktree(
            tid, identity["attempt"], identity["execution_id"],
            repo=ctx.RepoContext.for_root(repo),
        )
    return str(exc.value)


def test_cleanup_worktree_requires_clean_commit_and_is_idempotent(git_repo):
    repo_ctx = ctx.RepoContext.for_root(git_repo)
    _start(git_repo)
    identity = _reserve(git_repo, "t0001")
    attempts.claim_execution(
        "t0001", identity["attempt"], identity["execution_id"], "owner-a", repo=repo_ctx
    )
    # 未 finish 的 active 分支：run-close --result done 与 _cleanup_worktree 均拒绝
    not_done = _task_cli(git_repo, "run-close", "t0001", "--owner-id", "owner-a", "--result", "done")
    assert not_done.returncode != 0
    assert "非终态" in not_done.stderr or "拒绝" in not_done.stderr
    with pytest.raises(ctx.TaskDataError, match="须先 terminal|未 terminal|尚未"):
        integration_start._require_execution_gate(
            "t0001", identity["attempt"], identity["execution_id"], repo=repo_ctx
        )

    # 已 finish 且提交（分支 ref=done），但 worktree 新增脏改动：run-close 写 terminal+report 后于清理前拒绝
    worktree = _worktree_path(git_repo)
    _check_ac(worktree, "t0001", "alpha")
    mark_done(worktree, "t0001")
    base_sha = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    _write_handoff(worktree, "t0001", "alpha", identity, base_sha)
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "feat(t0001): complete alpha")
    (worktree / "dirty.txt").write_text("x", encoding="utf-8")
    dirty = _task_cli(git_repo, "run-close", "t0001", "--owner-id", "owner-a", "--result", "done")
    assert dirty.returncode != 0
    assert "未提交改动" in dirty.stderr

    # 清掉脏改动后 run-close 重入成功且 _cleanup_worktree 幂等
    (worktree / "dirty.txt").unlink()
    branch = "t0001_alpha"
    cleaned = _task_cli(git_repo, "run-close", "t0001", "--owner-id", "owner-a", "--result", "done")
    assert cleaned.returncode == 0, cleaned.stderr
    assert not worktree.exists()
    repeated = integration_start._cleanup_worktree(
        "t0001", identity["attempt"], identity["execution_id"], repo=repo_ctx
    )
    assert "幂等" in repeated
    assert _git(git_repo, "branch", "--list", branch).stdout.strip() == branch


def test_cleanup_worktree_rejects_wrong_registered_branch(git_repo):
    repo_ctx = ctx.RepoContext.for_root(git_repo)
    _start(git_repo)
    identity = _reserve(git_repo, "t0001")
    worktree = _worktree_path(git_repo)
    _check_ac(worktree, "t0001", "alpha")
    mark_done(worktree, "t0001")
    base_sha = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    _write_handoff(worktree, "t0001", "alpha", identity, base_sha)
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "feat(t0001): complete alpha")
    head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    attempts.terminal_attempt("t0001", identity["attempt"], identity["execution_id"], "completed", repo=repo_ctx)
    control.require_report_done_ready("t0001", identity["attempt"], identity["execution_id"], repo=repo_ctx)
    attempts.report_attempt("t0001", identity["attempt"], identity["execution_id"], "done", sha=head, repo=repo_ctx)
    _git(worktree, "switch", "-c", "t0999_other")

    err = _cleanup_raises(git_repo, "t0001", identity)
    assert "登记分支" in err
    assert "预期 't0001_alpha'" in err


def test_cleanup_worktree_rejects_unregistered_directory(git_repo):
    _start(git_repo)
    identity, _, _ = _finish_commit_cleanup(git_repo, "t0001", "alpha")
    unknown = _worktree_path(git_repo)
    unknown.mkdir()
    marker = unknown / "keep.txt"
    marker.write_text("user data\n", encoding="utf-8")

    err = _cleanup_raises(git_repo, "t0001", identity)
    assert "未登记为 git worktree" in err
    assert marker.read_text(encoding="utf-8") == "user data\n"


def test_cleanup_worktree_rejects_active_even_when_clean(git_repo):
    """T2：active task 有 checkpoint commit 使 worktree clean 时，cleanup 仍拒绝。"""
    repo_ctx = ctx.RepoContext.for_root(git_repo)
    _start(git_repo)
    identity = _reserve(git_repo, "t0001")
    worktree = _worktree_path(git_repo)
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "checkpoint")
    assert _git(worktree, "status", "--porcelain").stdout.strip() == ""
    attempts.terminal_attempt("t0001", identity["attempt"], identity["execution_id"], "completed", repo=repo_ctx)
    with pytest.raises(SystemExit, match="非终态"):
        control.require_report_done_ready("t0001", identity["attempt"], identity["execution_id"], repo=repo_ctx)

    err = _cleanup_raises(git_repo, "t0001", identity)
    assert "未 done" in err or "report" in err
    assert worktree.exists()


def test_cleanup_worktree_rejects_prefix_collision_branch(git_repo):
    """cleanup 拒绝 t0001_scratch 这类仅共享前缀的非 task 分支。"""
    repo_ctx = ctx.RepoContext.for_root(git_repo)
    _start(git_repo)
    identity = _reserve(git_repo, "t0001")
    worktree = _worktree_path(git_repo)
    _check_ac(worktree, "t0001", "alpha")
    mark_done(worktree, "t0001")
    base_sha = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    _write_handoff(worktree, "t0001", "alpha", identity, base_sha)
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "feat(t0001): complete alpha")
    head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    attempts.terminal_attempt("t0001", identity["attempt"], identity["execution_id"], "completed", repo=repo_ctx)
    control.require_report_done_ready("t0001", identity["attempt"], identity["execution_id"], repo=repo_ctx)
    attempts.report_attempt("t0001", identity["attempt"], identity["execution_id"], "done", sha=head, repo=repo_ctx)
    _git(worktree, "switch", "-c", "t0001_scratch")

    err = _cleanup_raises(git_repo, "t0001", identity)
    assert "存在多个本地 task 分支" in err
    assert "t0001_scratch" in err
    assert worktree.exists()


def test_cleanup_worktree_rejects_when_verified_sha_drifted(git_repo):
    """run-close 传入 _verified_sha 后，若分支 tip 在清理前发生漂移，拒绝删除 worktree。"""
    repo_ctx = ctx.RepoContext.for_root(git_repo)
    _start(git_repo)
    identity = _reserve(git_repo, "t0001")
    worktree = _worktree_path(git_repo)
    _check_ac(worktree, "t0001", "alpha")
    mark_done(worktree, "t0001")
    base_sha = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    _write_handoff(worktree, "t0001", "alpha", identity, base_sha)
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-m", "feat(t0001): complete alpha")
    verified_sha = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    attempts.terminal_attempt("t0001", identity["attempt"], identity["execution_id"], "completed", repo=repo_ctx)
    attempts.report_attempt("t0001", identity["attempt"], identity["execution_id"], "done", sha=verified_sha, repo=repo_ctx)
    # 模拟外部 git 在写账本后、删 worktree 前推进分支 tip（worktree 依然干净）
    _git(worktree, "commit", "--allow-empty", "-m", "unexpected post-verify commit")
    assert _git(worktree, "status", "--porcelain").stdout.strip() == ""

    with pytest.raises(SystemExit) as exc:
        integration_start._cleanup_worktree(
            "t0001",
            identity["attempt"],
            identity["execution_id"],
            repo=repo_ctx,
            _verified_branch="t0001_alpha",
            _verified_sha=verified_sha,
        )
    assert "发生变化" in str(exc.value)
    assert worktree.exists()
