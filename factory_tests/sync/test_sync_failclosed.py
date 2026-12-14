"""sync fail-closed 回归：registry 降级、自同步阻断、state 结构校验与 prompt 加固。"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT

import pytest

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from template_sync import context as ctx
from template_sync.skills_links import cmd_link_skills, opencode_commands_status
from template_sync.state import cmd_prompt
from template_sync.status_plan import cmd_plan, cmd_status
from git_repo_support import entity_schema_text, state_file


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=check,
    )


def _pair(tmp_path: Path):
    src = tmp_path / "src"
    (src / ".repo_template/scripts").mkdir(parents=True)
    (src / ".repo_template/scripts/task.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (src / ".repo_template/skills").mkdir(parents=True)
    _git(src, "init", "-b", "main")
    _git(src, "config", "user.email", "t@e.c")
    _git(src, "config", "user.name", "T")
    _git(src, "add", "-A")
    _git(src, "commit", "-m", "src")
    consumer = tmp_path / "consumer"
    consumer.mkdir()
    _git(consumer, "init", "-b", "main")
    _git(consumer, "config", "user.email", "t@e.c")
    _git(consumer, "config", "user.name", "T")
    (consumer / ".repo_template").mkdir(parents=True)
    (consumer / ".repo_template/entity_schema.json").write_text(entity_schema_text(), encoding="utf-8")
    (state_file(consumer, "sync_state.json")).write_text(json.dumps({
        "template_source": {"kind": "path", "value": str(src)},
        "last_synced_commit": None, "last_synced_at": None, "user_prompts": [],
    }), encoding="utf-8")
    (consumer / ".gitignore").write_text(".scratch/\n", encoding="utf-8")
    _git(consumer, "add", "-A")
    _git(consumer, "commit", "-m", "init")
    return src, consumer, ctx.SyncContext.for_consumer(consumer)


def test_status_plan_downgrade_missing_registry_to_blocked(tmp_path, capsys):
    src, consumer, sync = _pair(tmp_path)
    (consumer / ".repo_template/skills/a").mkdir(parents=True)
    (consumer / ".repo_template/skills/a/SKILL.md").write_text(
        "---\nname: a\ndescription: d\n---\nbody\n", encoding="utf-8")
    assert cmd_status(argparse.Namespace(sync=sync, fetch=False)) == 0
    out = capsys.readouterr().out
    assert "BLOCKED" in out and "registry.json" in out
    assert cmd_plan(argparse.Namespace(sync=sync, fetch=False)) == 0
    out = capsys.readouterr().out
    assert "BLOCKED" in out and "补登记" in out
    with pytest.raises(ctx.SyncError, match="registry.json 缺失"):
        opencode_commands_status(sync)
    with pytest.raises(ctx.SyncError, match="registry.json|未登记"):
        cmd_link_skills(argparse.Namespace(sync=sync))


def test_registry_malformed_entry_raises_sync_error_not_attribute_error(tmp_path):
    _, consumer, sync = _pair(tmp_path)
    (consumer / ".repo_template/skills/a").mkdir(parents=True)
    (consumer / ".repo_template/skills/a/SKILL.md").write_text(
        "---\nname: a\ndescription: d\n---\nbody\n", encoding="utf-8")
    (consumer / ".repo_template/skills/registry.json").write_text(
        json.dumps({"skills": {"a": "not-a-dict"}}), encoding="utf-8")
    with pytest.raises(ctx.SyncError, match="条目结构错误"):
        opencode_commands_status(sync)


def test_status_rejects_self_source(tmp_path):
    _, consumer, _ = _pair(tmp_path)
    (consumer / ".repo_template/scripts/task.py").parent.mkdir(parents=True, exist_ok=True)
    (consumer / ".repo_template/scripts/task.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    sync_self = ctx.SyncContext.for_consumer(consumer)
    (state_file(consumer, "sync_state.json")).write_text(json.dumps({
        "template_source": {"kind": "path", "value": str(consumer)},
        "last_synced_commit": None, "last_synced_at": None, "user_prompts": [],
    }), encoding="utf-8")
    with pytest.raises(ctx.SyncError, match="禁止在模板仓"):
        cmd_status(argparse.Namespace(sync=sync_self, fetch=False))


def test_state_malformed_template_source_is_sync_error(tmp_path):
    _, consumer, sync = _pair(tmp_path)
    (state_file(consumer, "sync_state.json")).write_text(json.dumps({
        "template_source": "not-a-dict",
        "last_synced_commit": None, "user_prompts": [],
    }), encoding="utf-8")
    with pytest.raises(ctx.SyncError, match="template_source 结构错误"):
        cmd_status(argparse.Namespace(sync=sync, fetch=False))


def test_manifest_only_prompt_add_blocked(tmp_path):
    _, consumer, sync = _pair(tmp_path)
    (state_file(consumer, "sync_state.json")).unlink()
    (consumer / ".repo_template/sync_manifest.json").write_text(
        json.dumps({"version": 1, "resolved_commit": "abc"}), encoding="utf-8")
    with pytest.raises(ctx.SyncError, match="未记录来源"):
        cmd_prompt(argparse.Namespace(
            sync=sync, action="add", text="hi", tags="", id=None, scope="local"))
    assert not (state_file(consumer, "sync_state.json")).exists()
