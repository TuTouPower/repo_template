"""集成前门禁回归：DS L218 merge 血缘认领、DS L219 主干独立改写。

真实 Git 仓库，触达 verify_integrate_ready / cmd_integrate / integrate-chain 生产链路。
"""
import pytest

from test_dispatch_integration import (
    git_repo, _git, _task_cli, _prepare_done, _cleanup, _identity_args,
    _read_ledger,
)
from repo_task import integration
from repo_task.context import RepoContext, TaskDataError

ACTIVE = "docs/tasks/t0001_alpha"


def test_claimed_merge_commit_rejects_forged_core_asset_tampering(git_repo):
    """DS L218：手工/伪造 merge 夹带核心资产篡改，认领时按自动合并一致性拒绝。

    根因修正后期望树改用 merge-tree 重算，旧「变更范围与 task 分支实现不一致」
    断言已失效并删除；伪造夹带现由「与 Git 自动合并结果不一致」门禁拦截。
    """
    identity, branch, _ = _prepare_done(git_repo, "t0001", "alpha")
    _cleanup(git_repo, "t0001", identity)
    _git(git_repo, "merge", "--no-ff", "--no-commit", "-m", "merge(t0001): t0001_alpha", branch)
    other = git_repo / "docs/tasks/t0002_beta/progress.md"
    other.write_text(other.read_text("utf-8") + "\ntampered\n", encoding="utf-8")
    _git(git_repo, "add", "docs/tasks/t0002_beta/progress.md")
    _git(git_repo, "commit", "-m", "merge(t0001): t0001_alpha")

    result = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity))
    assert result.returncode != 0
    assert "与 Git 自动合并结果不一致" in result.stderr
    assert "docs/tasks/t0002_beta/progress.md" in result.stderr
    assert not [e for e in _read_ledger(git_repo) if e["event"] == "integrated"]


def test_claimed_merge_lineage_rejects_first_parent_holding_branch_tip(git_repo):
    """DS L218：first parent 不能已含 task 分支实现，防止伪造任意主干基座。"""
    identity, branch, _ = _prepare_done(git_repo, "t0001", "alpha")
    _cleanup(git_repo, "t0001", identity)
    tip = _git(git_repo, "rev-parse", branch).stdout.strip()
    assert _git(
        git_repo, "merge", "--no-ff", "-m", "merge(t0001): t0001_alpha", branch
    ).returncode == 0
    merge = _git(git_repo, "rev-parse", "HEAD").stdout.strip()
    tree = _git(git_repo, "rev-parse", f"{merge}^{{tree}}").stdout.strip()
    # first parent 用「位于 branch tip 之上」的提交，含 task 分支实现；git 会去重相同 parent，
    # 故须另造一个 child commit 而非直接把 tip 同时作为两个 parent。
    extra = _git(
        git_repo, "commit-tree", tree, "-p", tip, "-m", "extra on branch"
    ).stdout.strip()
    forged = _git(
        git_repo, "commit-tree", tree, "-p", extra, "-p", tip,
        "-m", "merge(t0001): t0001_alpha",
    ).stdout.strip()
    _git(git_repo, "update-ref", "refs/heads/main", forged)
    with pytest.raises(TaskDataError, match="first parent 已含 task 分支实现"):
        integration._validate_merge_lineage(
            forged, tip, repo=RepoContext.for_root(git_repo)
        )


def test_main_independent_rewrite_reports_command_and_continue_succeeds(git_repo):
    """DS L219：Git 干净合并的主干独立改写须区分报告并给出可执行命令，修复后 --continue 成功。"""
    identity, branch, _ = _prepare_done(git_repo, "t0001", "alpha")
    _cleanup(git_repo, "t0001", identity)
    spec = git_repo / ACTIVE / "task.md"
    spec.write_text(spec.read_text("utf-8") + "\n主干独立追加说明\n", encoding="utf-8")
    _git(git_repo, "add", ACTIVE + "/task.md")
    _git(git_repo, "commit", "-m", "main edits spec tail")
    tip_spec = _git(git_repo, "show", f"{branch}:{ACTIVE}/task.md").stdout
    command = f"git checkout {branch} -- {ACTIVE}/task.md"

    prepared = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity))
    assert prepared.returncode != 0
    assert "独立改写" in prepared.stderr and command in prepared.stderr
    assert "原生冲突" not in prepared.stderr
    assert _git(git_repo, "diff", "--name-only", "--diff-filter=U", check=False).stdout.strip() == ""

    unfixed = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity), "--continue")
    assert unfixed.returncode != 0
    assert "未取分支实现内容" in unfixed.stderr and command in unfixed.stderr

    _git(git_repo, "checkout", branch, "--", ACTIVE + "/task.md")
    finished = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity), "--continue")
    assert finished.returncode == 0, finished.stderr
    merge = _git(git_repo, "rev-parse", "HEAD").stdout.strip()
    assert _git(git_repo, "show", f"{merge}:{ACTIVE}/task.md").stdout == tip_spec


def test_main_independent_new_member_file_reports_git_rm(git_repo):
    """DS L219：主干新增、分支不存在的成员路径，修复命令为 git rm 且可走通。"""
    identity, _, _ = _prepare_done(git_repo, "t0001", "alpha")
    _cleanup(git_repo, "t0001", identity)
    extra = git_repo / ACTIVE / "main_only.md"
    extra.write_text("main independent note\n", encoding="utf-8")
    _git(git_repo, "add", ACTIVE + "/main_only.md")
    _git(git_repo, "commit", "-m", "main adds member file")

    prepared = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity))
    assert prepared.returncode != 0
    assert "独立改写" in prepared.stderr
    assert f"git rm -f -- {ACTIVE}/main_only.md" in prepared.stderr
    _git(git_repo, "rm", "-f", "--", ACTIVE + "/main_only.md")
    finished = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity), "--continue")
    assert finished.returncode == 0, finished.stderr
    assert not (git_repo / ACTIVE / "main_only.md").exists()


def test_native_merge_conflict_is_reported_as_conflict(git_repo):
    """DS L219：真原生行级冲突仍按「解决冲突并 git add」报告，不误判为主干独立改写。"""
    identity, _, _ = _prepare_done(git_repo, "t0001", "alpha")
    _cleanup(git_repo, "t0001", identity)
    spec = git_repo / ACTIVE / "task.md"
    spec.write_text(
        spec.read_text("utf-8").replace("- [ ] AC-0001", "- [ ] AC-0001 主干改写"),
        encoding="utf-8",
    )
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-m", "main edit task.md")

    prepared = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity))
    assert prepared.returncode != 0
    assert "原生冲突" in prepared.stderr
    assert "解决冲突并 git add" in prepared.stderr
    assert ACTIVE + "/task.md" in prepared.stderr
    _git(git_repo, "merge", "--abort", check=False)
