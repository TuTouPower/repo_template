"""视图/worktree 主题：worktrees 路径规范化与失败语义回归（工厂集成测试，不进产物）。

覆盖采纳项：DS L266、L270、L271、L276。
"""
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT
from git_repo_support import fast_copy_repo, git_run
from task_flow_support import run_task_cli

import pytest

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from repo_persistence import context as ctx
from repo_services import worktrees as worktrees


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )


@pytest.fixture
def git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@e.c")
    _git(repo, "config", "user.name", "t")
    (repo / "base.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def test_normalize_rel_preserves_dot_prefix():
    """lstrip('./') 会剥掉 .venv/.env 点前缀；规范化只去显式 './' 与尾 '/'. """
    assert worktrees._normalize_rel(".venv/") == ".venv"
    assert worktrees._normalize_rel(".env") == ".env"
    assert worktrees._normalize_rel("./.env") == ".env"
    assert worktrees._normalize_rel("vendor/") == "vendor"
    assert worktrees._normalize_rel("./vendor/") == "vendor"


def test_find_unignored_env_symlinks_detects_dot_prefixed_dir_rule(git_repo, tmp_path):
    """点前缀软链命中 .venv/ / .env/ 目录规则时应被诊断（Issue #91 边界）。"""
    (git_repo / ".gitignore").write_text(".venv/\n.env/\n", encoding="utf-8")
    _git(git_repo, "add", ".gitignore")
    _git(git_repo, "commit", "-m", "ignore dot env dirs")

    ext = tmp_path / "external"
    ext.mkdir()
    (git_repo / ".venv").symlink_to(ext)
    (git_repo / ".env").symlink_to(ext)

    diagnostics = worktrees.find_unignored_env_symlinks(git_repo, [".venv", ".env"])
    assert ".venv" in diagnostics
    assert ".venv/" in diagnostics[".venv"]
    assert ".env" in diagnostics
    assert ".env/" in diagnostics[".env"]


def test_remove_worktree_reports_orphan_dir(git_repo):
    """未登记且目录残留时 remove_worktree 返回 False，不静默成功。"""
    orphan = git_repo / "worktrees" / "t001_orphan"
    orphan.mkdir(parents=True)
    ok, message = worktrees.remove_worktree(
        "worktrees/t001_orphan", repo=ctx.RepoContext.for_root(git_repo), tid="t001"
    )
    assert ok is False
    assert orphan.exists()
    assert "仍存在" in message


def test_discard_worktree_reports_orphan_dir(git_repo):
    """discard_worktree 同样在 prune 后校验路径，拒绝静默返回成功。"""
    orphan = git_repo / "worktrees" / "t002_orphan"
    orphan.mkdir(parents=True)
    ok, message = worktrees.discard_worktree(
        "worktrees/t002_orphan", repo=ctx.RepoContext.for_root(git_repo), tid="t002"
    )
    assert ok is False
    assert orphan.exists()
    assert "仍存在" in message


def test_remove_worktree_succeeds_when_path_absent(git_repo):
    """未登记且路径确实不存在时 prune 后返回成功。"""
    ok, _ = worktrees.remove_worktree(
        "worktrees/already_gone", repo=ctx.RepoContext.for_root(git_repo), tid="t009"
    )
    assert ok is True


def test_link_local_files_fails_closed_on_git_error(git_repo, monkeypatch):
    """git 查询失败不再静默 pass，TaskDataError 带诊断向上传播。"""
    (git_repo / ".env").write_text("X=1\n", encoding="utf-8")
    worktree = git_repo / "wt"
    worktree.mkdir()

    def boom(*args, **kwargs):
        raise ctx.TaskDataError("git ls-files 失败：模拟故障")

    monkeypatch.setattr(worktrees, "_untracked_in", boom)
    with pytest.raises(ctx.TaskDataError, match="模拟故障"):
        worktrees.link_local_files(worktree, repo=ctx.RepoContext.for_root(git_repo))


def test_ensure_links_ignored_fails_closed_without_git_root(tmp_path):
    """缺少 .git 时不再静默 return；误配置由后续 git 调用显式报错。"""
    root = tmp_path / "repo"
    root.mkdir()
    worktree = tmp_path / "wt"
    worktree.mkdir()
    with pytest.raises(ctx.TaskDataError):
        worktrees._ensure_links_ignored(
            worktree, ["ext_data"], repo=ctx.RepoContext.for_root(root)
        )


# --- F01 回归：破坏性 worktree 操作强制校验 tid ---


def test_remove_and_discard_worktree_reject_foreign_worktree_and_branch(
    tmp_path, workflow_three_tasks_seed, monkeypatch,
):
    """A 的 worktree/branch 同源指向 B 时 remove_worktree / discard_worktree 拒绝，B 资源原样保留。"""
    repo_dir = fast_copy_repo(workflow_three_tasks_seed, tmp_path / "repo", tmp_path, monkeypatch)
    added = run_task_cli(repo_dir, "add", "--title", "delta", "--slug", "delta")
    assert added.returncode == 0, added.stderr
    tid_a = "t0004"
    target_a = next((repo_dir / "docs/tasks").glob(f"{tid_a}_*"))

    b_rel = f"../{repo_dir.name}_t0002"
    b_path = repo_dir.parent / f"{repo_dir.name}_t0002"
    git_run(repo_dir, "worktree", "add", "-b", "t0002_beta", b_rel)
    b_head = git_run(repo_dir, "rev-parse", "t0002_beta").stdout.strip()
    try:
        repo = ctx.RepoContext.for_root(repo_dir)
        ok_rm, msg_rm = worktrees.remove_worktree(
            b_rel, expected_branch="t0002_beta", repo=repo, tid=tid_a
        )
        assert not ok_rm
        assert "拒绝操作非归属 worktree" in msg_rm

        ok_disc, msg_disc = worktrees.discard_worktree(b_rel, repo=repo, tid=tid_a)
        assert not ok_disc
        assert "拒绝操作非归属 worktree" in msg_disc

        assert target_a.exists()
        assert b_path.exists()
        assert git_run(repo_dir, "rev-parse", "t0002_beta").stdout.strip() == b_head
    finally:
        git_run(repo_dir, "worktree", "remove", "--force", str(b_path), check=False)


def test_destructive_worktree_helpers_require_tid(git_repo):
    """remove/discard/归属校验缺 tid 时由签名报类型错误，不留弱校验路径。"""
    repo = ctx.RepoContext.for_root(git_repo)
    with pytest.raises(TypeError, match="tid"):
        worktrees.remove_worktree("", repo=repo)
    with pytest.raises(TypeError, match="tid"):
        worktrees.discard_worktree("", repo=repo)
    with pytest.raises(TypeError, match="tid"):
        worktrees._check_worktree_ownership("../repo_t0001", None, repo=repo)
    with pytest.raises(TypeError):
        worktrees._check_worktree_ownership("../repo_t0001", None, "t0001", repo=repo)
