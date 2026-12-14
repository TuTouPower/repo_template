"""来源与消费仓隔离下的迁移接口测试（v4-cleanup / reviews / retired-hooks）。"""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT
from git_repo_support import state_file

import pytest

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from repo_task.entity_schema import ENTITY_SPECS
from template_sync import context as ctx
from template_sync.hooks import _RETIRED_MERGE_GUARD_COMMAND, retired_hooks_status
from template_sync.status_plan import cmd_plan
from migration_support import exercise_migrations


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
