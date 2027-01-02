"""来源与消费仓隔离下的迁移接口测试（v4-cleanup / reviews / retired-hooks）。"""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT
from git_repo_support import entity_schema_text, install_fake_md_kx, state_file

import pytest

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from repo_domain.entity import ENTITY_SPECS
from repo_services.sync import context as ctx
from repo_services.sync import reviews_migration
from repo_services.sync.hooks import _RETIRED_MERGE_GUARD_COMMAND, retired_hooks_status
from repo_services.sync.reviews_migration import migrate_reviews, reviews_migration_status
from repo_services.sync.shared_files import merge_gitignore
from repo_services.sync.status_plan import cmd_plan
from migration_support import exercise_migrations, findings
from test_repo_sync import env  # noqa: F401


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=check,
    )


def _make_source(path: Path) -> Path:
    """最小来源产物树：PRODUCT_MARKER + 真实 task_template。"""
    path.mkdir(parents=True)
    (path / ".repo_template/scripts").mkdir(parents=True)
    (path / ".repo_template/scripts/task.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    template_dir = path / ".repo_template/docs/task_template"
    template_dir.mkdir(parents=True)
    real = SCRIPTS_DIR.parent / "docs/task_template"
    for name in ("task.md", "progress.md"):
        shutil.copy(real / name, template_dir / name)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Tester")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "init source")
    return path


def _make_consumer(path: Path, src: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Tester")
    state = state_file(path, "sync_state.json")
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({
        "template_source": {"kind": "path", "value": str(src)},
        "last_synced_commit": None,
        "last_synced_at": None,
        "user_prompts": [],
    }), encoding="utf-8")
    (path / ".repo_template").mkdir(parents=True, exist_ok=True)
    (path / ".repo_template/entity_schema.json").write_text(
        json.dumps({"version": 3, "entities": ENTITY_SPECS}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (path / ".gitignore").write_text(".scratch/\n", encoding="utf-8")
    (path / "README.md").write_text("# consumer\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "init consumer")
    return path


def _retired_guard(consumer: Path) -> tuple[Path, Path]:
    retired = consumer / ".repo_template/hooks/merge_guard.py"
    retired.parent.mkdir(parents=True, exist_ok=True)
    retired.write_text("# guard\n", encoding="utf-8")
    guard = consumer / ".claude/hooks/merge_guard.py"
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.symlink_to("../../.repo_template/hooks/merge_guard.py")
    return guard, retired


def test_migrate_retired_hooks_uses_directory_transaction_root(tmp_path):
    """P1-8：事务根为 .claude/hooks 目录，软链子项可快照，迁移后 status 收敛。"""
    src = _make_source(tmp_path / "source")
    consumer = _make_consumer(tmp_path / "consumer", src)
    sync = ctx.SyncContext.for_consumer(consumer)

    guard, _ = _retired_guard(consumer)
    settings = consumer / ".claude/settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({
        "hooks": {"PreToolUse": [{
            "hooks": [{"type": "command", "command": _RETIRED_MERGE_GUARD_COMMAND}],
        }]},
    }), encoding="utf-8")
    _git(consumer, "add", "-A")
    _git(consumer, "commit", "-m", "legacy hooks")

    assert retired_hooks_status(sync=sync)
    assert exercise_migrations(argparse.Namespace(kind="retired-hooks", write=True, sync=sync)) is not None
    assert not guard.is_symlink()
    assert retired_hooks_status(sync=sync) == []


def test_retired_hooks_status_rejects_non_object_settings(tmp_path):
    """DS L235：settings 顶层非对象转 SyncError，不抛 AttributeError。"""
    src = _make_source(tmp_path / "source")
    consumer = _make_consumer(tmp_path / "consumer", src)
    sync = ctx.SyncContext.for_consumer(consumer)
    settings = consumer / ".claude/settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text("[1, 2, 3]\n", encoding="utf-8")

    with pytest.raises(ctx.SyncError, match="不能安全移除"):
        retired_hooks_status(sync=sync)
    assert settings.read_text(encoding="utf-8") == "[1, 2, 3]\n"


def test_plan_reports_v4_cleanup_and_retired_hooks_backlog(tmp_path, capsys):
    """status/plan 报告 v4-cleanup 与 retired-hooks 待办并给出可执行命令。"""
    src = _make_source(tmp_path / "source")
    consumer = _make_consumer(tmp_path / "consumer", src)
    sync = ctx.SyncContext.for_consumer(consumer)
    _retired_guard(consumer)
    _git(consumer, "add", "-A")
    _git(consumer, "commit", "-m", "legacy layout")

    assert cmd_plan(argparse.Namespace(sync=sync, fetch=False)) == 0
    out = capsys.readouterr().out
    assert "迁移待办" in out
    assert "v4-cleanup" in out
    assert "retired-hooks" in out
    assert "apply 内置迁移" in out


# --- 迁移后日常编辑不变量、reviews 裁剪/归档迁移与 .gitignore 托管块保护 ---


@pytest.mark.parametrize("kind", ["v4-cleanup", "retired-hooks"])
def test_migrated_layout_stays_current_after_daily_edit(env, tmp_path, monkeypatch, kind):
    """迁移后合法日常编辑不重建遗留物。"""
    root, sync = env["consumer"], env["sync"]
    install_fake_md_kx(tmp_path, monkeypatch)
    if kind == "v4-cleanup":
        (root / ".repo_template/entity_schema.json").write_text(
            json.dumps({"version": 3, "entities": ENTITY_SPECS}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        state_file(root, "goal_queue.json").write_text('{"version": 2, "queue": []}\n', encoding="utf-8")
    else:
        _retired_guard(root)

    assert findings(kind, sync, src=env["src"])
    assert exercise_migrations(argparse.Namespace(sync=sync, kind=kind, write=True)) is not None
    assert findings(kind, sync, src=env["src"]) == []

    if kind == "v4-cleanup":
        (root / "docs/specs").mkdir(parents=True, exist_ok=True)
        (root / "docs/specs/feature.md").write_text(
            "---\nslug: feature\nstatus: active\n---\n\n# Feature\n\n日常修订。\n",
            encoding="utf-8",
        )
    else:
        path = root / ".claude/settings.json"
        path.write_text('{"permissions": {"allow": ["Bash(pytest *)"]}}\n', encoding="utf-8")
    assert findings(kind, sync, src=env["src"]) == []


@pytest.fixture
def ownership_consumer(tmp_path: Path) -> Path:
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


def _ownership_source(tmp_path: Path) -> Path:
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


def test_reviews_migration_keeps_latest_five(ownership_consumer):
    reviews = ownership_consumer / "docs/reviews"
    for index in range(1, 8):
        directory = reviews / f"review_2026010{index}_120000"
        directory.mkdir(parents=True)
        (directory / "review_general.md").write_text("PASS\n", encoding="utf-8")
    _git(ownership_consumer, "add", "-A")
    _git(ownership_consumer, "commit", "-m", "reviews")
    sync = ctx.SyncContext.for_consumer(ownership_consumer)
    migrate_reviews(sync, write=True)
    kept = sorted(path.name for path in reviews.glob("review_*"))
    assert kept == [f"review_2026010{i}_120000" for i in range(3, 8)]


def test_gitignore_managed_block_preserves_outside_rules(ownership_consumer, tmp_path):
    src = _ownership_source(tmp_path)
    (ownership_consumer / ".gitignore").write_text("keep.txt\n", encoding="utf-8")
    sync = ctx.SyncContext.for_consumer(ownership_consumer)
    info = merge_gitignore(src, [], set(), sync)
    text = (ownership_consumer / ".gitignore").read_text(encoding="utf-8")
    assert "keep.txt" in text.splitlines()
    assert "node_modules/" in text.splitlines()
    assert "*.log" in info["added"]


def test_reviews_migration_rolls_back_on_delete_failure(ownership_consumer, monkeypatch):
    reviews = ownership_consumer / "docs/reviews"
    for index in range(1, 7):
        directory = reviews / f"review_2026010{index}_120000"
        directory.mkdir(parents=True)
        (directory / "review_general.md").write_text("PASS\n", encoding="utf-8")
    _git(ownership_consumer, "add", "-A")
    _git(ownership_consumer, "commit", "-m", "reviews")

    def boom(_path):
        raise OSError("injected delete failure")

    monkeypatch.setattr(reviews_migration.shutil, "rmtree", boom)
    with pytest.raises(OSError, match="injected delete failure"):
        exercise_migrations(
            argparse.Namespace(sync=ctx.SyncContext.for_consumer(ownership_consumer), kind="reviews", write=True)
        )
    assert len(list(reviews.glob("review_*"))) == 6


def _init_archive_review_consumer(tmp_path: Path) -> Path:
    root = tmp_path / "consumer"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Tester")
    (root / ".repo_template").mkdir()
    (root / ".repo_template/entity_schema.json").write_text(entity_schema_text(), encoding="utf-8")
    (root / "README.md").write_text("# Repo\n", encoding="utf-8")
    return root


def _write_archive_review(root: Path, name: str, *, with_meta: bool = True) -> Path:
    directory = root / "docs/archive/reviews" / name
    directory.mkdir(parents=True)
    (directory / "review_general.md").write_text("PASS\n", encoding="utf-8")
    if with_meta:
        (directory / "_meta").mkdir()
        (directory / "_meta/run.log").write_text("process\n", encoding="utf-8")
    return directory


def _untracked_meta(root: Path) -> list[str]:
    result = _git(root, "status", "--porcelain", "--untracked-files=all")
    return [line for line in result.stdout.splitlines() if "_meta" in line]


def test_reviews_migration_deletes_referenced_archive_review_with_meta(tmp_path: Path) -> None:
    """超出 5 个的被引用旧目录连同 _meta/ 一律 rmtree，archive 不留残留。"""
    root = _init_archive_review_consumer(tmp_path)
    for index in range(1, 7):
        _write_archive_review(root, f"review_2026010{index}_120000", with_meta=False)
    referenced = root / "docs/archive/reviews/review_20260101_120000"
    (root / "docs/handoff.md").write_text(
        f"- 历史评审见 {referenced.relative_to(root).as_posix()}\n", encoding="utf-8"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: archive reviews")
    (referenced / "_meta").mkdir()
    (referenced / "_meta/run.log").write_text("process\n", encoding="utf-8")
    sync = ctx.SyncContext.for_consumer(root)

    rel = referenced.relative_to(root).as_posix()
    status = reviews_migration_status(sync)
    assert rel in status
    assert len(status) == 6
    assert sum("->" in item for item in status) == 5

    reports = migrate_reviews(sync, write=False)
    assert f"删除旧 review：{rel}" in reports
    assert sum("->" in report for report in reports) == 5
    assert referenced.is_dir()
    assert (referenced / "_meta/run.log").is_file()

    migrate_reviews(sync, write=True)

    assert not referenced.exists()
    assert not (referenced / "_meta").exists()
    assert not (referenced / "_meta/run.log").exists()
    assert sorted(path.name for path in (root / "docs/reviews").glob("review_*")) == [
        f"review_2026010{index}_120000" for index in range(2, 7)
    ]
    assert not (root / "docs/archive/reviews").exists()
    assert _untracked_meta(root) == []
    assert reviews_migration_status(sync) == []


def test_reviews_migration_deletes_untracked_archive_review_with_meta(tmp_path: Path) -> None:
    """整体未跟踪的旧目录连同 _meta/ 一律 rmtree，未跟踪不再跳过。"""
    root = _init_archive_review_consumer(tmp_path)
    for index in range(2, 7):
        _write_archive_review(root, f"review_2026010{index}_120000", with_meta=False)
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: archive reviews")
    untracked = _write_archive_review(root, "review_20260101_120000")
    sync = ctx.SyncContext.for_consumer(root)

    rel = untracked.relative_to(root).as_posix()
    status = reviews_migration_status(sync)
    assert rel in status
    assert len(status) == 6
    assert sum("->" in item for item in status) == 5

    reports = migrate_reviews(sync, write=True)

    assert f"删除旧 review：{rel}" in reports
    assert sum("->" in report for report in reports) == 5
    assert not untracked.exists()
    assert not (untracked / "_meta").exists()
    assert not (untracked / "_meta/run.log").exists()
    assert sorted(path.name for path in (root / "docs/reviews").glob("review_*")) == [
        f"review_2026010{index}_120000" for index in range(2, 7)
    ]
    assert not (root / "docs/archive/reviews").exists()
    assert _untracked_meta(root) == []
    assert reviews_migration_status(sync) == []
