"""迁移器与托管块边界：reviews 5 目录裁剪、.gitignore 托管块保护与失败回滚。"""

import subprocess
import sys
from argparse import Namespace
from pathlib import Path

from factory_paths import FACTORY_ROOT

import pytest

SCRIPTS = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from template_sync import context as ctx
from template_sync.reviews_migration import migrate_reviews
from template_sync.shared_files import merge_gitignore


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


@pytest.fixture
def consumer(tmp_path: Path) -> Path:
    root = tmp_path / "consumer"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "test")
    (root / ".repo_template").mkdir()
    (root / "README.md").write_text("# consumer\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "init")
    return root


def _source(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    (src / "AGENTS.md").write_text(
        "模板项目\n\n<!-- repo-template:begin -->\n## 开发原则\n模板原则\n<!-- repo-template:end -->\n",
        encoding="utf-8",
    )
    (src / ".gitignore").write_text(
        "# repo-template:begin\nnode_modules/\n*.log\n# repo-template:end\n", encoding="utf-8"
    )
    return src


def test_reviews_migration_keeps_latest_five(consumer):
    reviews = consumer / "docs/reviews"
    for index in range(1, 8):
        directory = reviews / f"review_2026010{index}_120000"
        directory.mkdir(parents=True)
        (directory / "review_general.md").write_text("PASS\n", encoding="utf-8")
    _git(consumer, "add", "-A")
    _git(consumer, "commit", "-m", "reviews")
    sync = ctx.SyncContext.for_consumer(consumer)
    migrate_reviews(sync, write=True)
    kept = sorted(path.name for path in reviews.glob("review_*"))
    assert kept == [f"review_2026010{i}_120000" for i in range(3, 8)]


def test_gitignore_managed_block_preserves_outside_rules(consumer, tmp_path):
    src = _source(tmp_path)
    (consumer / ".gitignore").write_text("keep.txt\n", encoding="utf-8")
    sync = ctx.SyncContext.for_consumer(consumer)
    info = merge_gitignore(src, [], set(), sync)
    text = (consumer / ".gitignore").read_text(encoding="utf-8")
    assert "keep.txt" in text.splitlines()
    assert "node_modules/" in text.splitlines()
    assert "*.log" in info["added"]


def test_reviews_migration_rolls_back_on_delete_failure(consumer, monkeypatch):
    reviews = consumer / "docs/reviews"
    for index in range(1, 7):
        directory = reviews / f"review_2026010{index}_120000"
        directory.mkdir(parents=True)
        (directory / "review_general.md").write_text("PASS\n", encoding="utf-8")
    _git(consumer, "add", "-A")
    _git(consumer, "commit", "-m", "reviews")
    from migration_support import exercise_migrations
    from template_sync import reviews_migration

    def boom(_path):
        raise OSError("injected delete failure")

    monkeypatch.setattr(reviews_migration.shutil, "rmtree", boom)
    with pytest.raises(OSError, match="injected delete failure"):
        exercise_migrations(Namespace(sync=ctx.SyncContext.for_consumer(consumer), kind="reviews", write=True))
    assert len(list(reviews.glob("review_*"))) == 6
