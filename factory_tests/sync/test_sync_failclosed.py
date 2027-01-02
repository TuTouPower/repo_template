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

from repo_services.sync import context as ctx
from repo_services.sync.apply import cmd_apply
from repo_services.sync.skills_links import cmd_link_skills, opencode_commands_status, sync_opencode_commands
from repo_services.sync.source import resolve_src
from repo_services.sync.state import cmd_prompt
from repo_services.sync.status_plan import cmd_plan, cmd_status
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


# --- DS L245 / L246：registry fail-closed、显式 SyncContext 与零模块级状态 ---


@pytest.fixture
def pair(tmp_path: Path) -> dict:
    src, consumer, sync = _pair(tmp_path)
    return {"src": src, "consumer": consumer, "sync": sync}


def _skill(consumer: Path, name: str) -> None:
    d = consumer / ".repo_template/skills" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} desc\n---\nbody\n", encoding="utf-8"
    )


def test_missing_registry_fails_closed(pair):
    """registry 缺失不再放行全部 skill：状态与生成均 fail-closed。"""
    sync, consumer = pair["sync"], pair["consumer"]
    _skill(consumer, "task-run")
    with pytest.raises(ctx.SyncError, match="registry.json 缺失"):
        opencode_commands_status(sync)
    with pytest.raises(ctx.SyncError, match="registry.json 缺失"):
        sync_opencode_commands(set(), sync)


def test_malformed_registry_fails_closed(pair):
    """registry 结构非法（skills 非对象）同样 fail-closed。"""
    sync, consumer = pair["sync"], pair["consumer"]
    _skill(consumer, "task-run")
    (consumer / ".repo_template/skills/registry.json").write_text(
        json.dumps({"skills": ["task-run"]}), encoding="utf-8"
    )
    with pytest.raises(ctx.SyncError, match="结构错误"):
        opencode_commands_status(sync)


def test_private_role_skill_generates_no_command(pair):
    """非 public 角色不生成命令：fail-closed 只放行登记为 public 的 skill。"""
    sync, consumer = pair["sync"], pair["consumer"]
    _skill(consumer, "internal-tool")
    (consumer / ".repo_template/skills/registry.json").write_text(
        json.dumps({"skills": {"internal-tool": {"role": "internal"}}}), encoding="utf-8"
    )
    assert opencode_commands_status(sync) == []
    changed: set[Path] = set()
    assert sync_opencode_commands(changed, sync) == []
    assert changed == set()
    assert not (consumer / ".opencode/commands/internal-tool.md").exists()


def test_cmd_without_sync_is_rejected(pair):
    """cmd_* 无 args.sync 时拒绝执行，不回退任何默认身份。"""
    with pytest.raises(ctx.SyncError, match="显式 SyncContext"):
        cmd_status(argparse.Namespace())
    with pytest.raises(ctx.SyncError, match="显式 SyncContext"):
        cmd_plan(argparse.Namespace())
    with pytest.raises(ctx.SyncError, match="显式 SyncContext"):
        cmd_apply(argparse.Namespace(skip_tests=True, decisions={}))


def test_helper_without_sync_is_a_type_error(pair):
    """helper 的 sync 为必填位置参数：缺失即 TypeError，无静默回退。"""
    with pytest.raises(TypeError):
        opencode_commands_status()
    with pytest.raises(TypeError):
        sync_opencode_commands(set())


def test_no_module_level_sync_state():
    """模块级可变同步身份彻底消除：无 current_sync、无 override、无派生路径。"""
    for name in (
        "current_sync", "CONSUMER", "STATE_PATH", "SKILLS_SRC", "SKILLS_AGENTS",
        "SKILLS_CLAUDE", "COMMANDS_OPENCODE", "CONVENTIONS_PATH",
        "SOURCE_OVERRIDE", "CHECKOUT_OVERRIDE", "_rel",
    ):
        assert not hasattr(ctx, name), f"ctx.{name} 残留"


def test_overrides_live_in_sync_context(pair, tmp_path):
    """覆盖语义收进 SyncContext：checkout 覆盖改变解析产物。"""
    other = tmp_path / "other"
    (other / ".repo_template/scripts").mkdir(parents=True)
    (other / ".repo_template/scripts/task.py").write_text("print('other')\n", encoding="utf-8")
    pinned = ctx.SyncContext.for_consumer(pair["consumer"], checkout_override=other)
    assert resolve_src(
        {"template_source": {"kind": "path", "value": str(pair["src"])}},
        sync=pinned,
    ) == other.resolve()
    assert cmd_apply is not None and cmd_status is not None
