"""C2：RepoContext 缓存 common/state 路径解析，重复访问不再启动 git。"""

import os
import subprocess
from pathlib import Path

import pytest

from git_repo_support import build_full_product_tree_repo, git_run
from render_review_prompts import extract_section
from repo_persistence import context as ctx
from repo_persistence.markdown import _visible_markdown_lines
from repo_persistence.review_document import visible_markdown_lines as review_visible_lines


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key, raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    git_run(root, "init", "-b", "main")
    git_run(root, "config", "user.email", "test@example.com")
    git_run(root, "config", "user.name", "test")
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    git_run(root, "add", "-A")
    git_run(root, "commit", "-m", "init")
    return root


def test_repeated_path_access_resolves_common_dir_once(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    real_run = ctx.subprocess.run

    def counting_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and "--git-common-dir" in cmd:
            calls.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(ctx.subprocess, "run", counting_run)

    context = ctx.RepoContext.for_root(repo)
    for _ in range(5):
        context.common_dir
        context.state_dir
        context.ledger_path
        context.audit_path
        context.statusline_path
        context.sync_state_path

    assert len(calls) == 1
    assert context.state_dir == repo.resolve() / ".git/repo_template"


# --- DS L216 / L223：完整产物树布局下的 fence 规则一致性与 RepoContext.from_code_location ---


@pytest.fixture(scope="module")
def full_tree_repo(tmp_path_factory):
    return build_full_product_tree_repo(tmp_path_factory.mktemp("full_tree") / "repo")


_FENCE_TEXT = (
    "````markdown\n"
    "## 契约区\n"
    "伪内容\n"
    "````md\n"           # 带 info string 的同宽围栏行：是内容，不是闭栏
    "### 伪标题\n"
    "````\n"
    "## 契约区\n"
    "真实内容\n"
)


def test_fence_rules_are_unified_across_consumers():
    """DS L223：context/documents/review/render 共用单一 fence 规则。"""
    lines = _FENCE_TEXT.splitlines()
    state = ctx.FenceState()
    assert all(state.feed(line) for line in lines[:6])  # 带 info 的围栏行仍在块内
    assert not state.feed(lines[6])
    assert "伪内容" not in _visible_markdown_lines(_FENCE_TEXT)
    assert "### 伪标题" not in _visible_markdown_lines(_FENCE_TEXT)
    assert "### 伪标题" not in review_visible_lines(_FENCE_TEXT)
    assert extract_section(_FENCE_TEXT, "## 契约区") == "真实内容"


def test_from_code_location_resolves_toolkit_ancestor(full_tree_repo):
    resolved = ctx.RepoContext.from_code_location(
        full_tree_repo / ".repo_template" / "scripts" / "task.py"
    )
    assert resolved.root == full_tree_repo.resolve()


def test_from_code_location_rejects_unresolvable_root(tmp_path):
    with pytest.raises(ctx.TaskDataError, match="定位"):
        ctx.RepoContext.from_code_location(tmp_path / "unrelated" / "module.py")
