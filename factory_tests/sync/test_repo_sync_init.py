"""repo_sync 初始化、legacy state 迁移与来源校验。

从 test_repo_sync 拆分；fixture 与 helper 仍由 test_repo_sync 提供。"""

import contextlib
import json
import os
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

from factory_paths import FACTORY_ROOT
from types import SimpleNamespace

import pytest

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from repo_services.sync import context as ctx
from repo_services.sync.agents_merge import _apply_agents_sectioned, agents_section_status
from repo_services.sync.apply import _assert_distributable_tree, cmd_apply
from repo_services.sync.assets import retired_template_warnings, sync_dir, sync_file
from repo_services.sync.cli import _parse_decisions, main as repo_sync_main
from repo_services.sync.common import _detect_json_indent, _git as sync_git
from repo_services.sync.gates import run_contract_tests
from repo_services.sync.hooks import (
    _RETIRED_MERGE_GUARD_COMMAND,
    cmd_install_hooks,
    migrate_retired_hooks,
)
from repo_services.sync.shared_files import (
    _PRETTIERIGNORE_HEADER,
    _PRETTIERIGNORE_OLD_HEADER,
    _sanitize_mcp_servers,
    merge_gitignore,
    merge_mcp,
    merge_prettierignore,
)
from repo_services.sync.skills_links import (
    cmd_link_skills,
    opencode_commands_status,
    repair_symlinks,
    skill_status,
    symlink_status,
    sync_opencode_commands,
)
from repo_services.sync.source import assert_not_self, resolve_src, source_identity
from repo_services.sync.state import (
    active_prompts,
    cmd_init,
    cmd_prompt,
    prompt_substrings,
    read_state,
    write_state,
)
from repo_services.sync.status_plan import cmd_plan, cmd_status
from repo_services.export_template_service import export_template
from review_support import configure_project_verification


from test_repo_sync import (
    CONSUMER_AGENTS, _add_prompt, _bind_repo_task_context, _commit_consumer_baseline,
    _ensure_hook, _git, _install_current_workflow_templates, _old_task_documents,
    _task_branch, _write_public_registry, env,
)


def test_assert_not_self(env):
    src = env["src"]
    # 无关路径 → 不拒绝
    other = env["consumer"].parent / "unrelated"
    assert_not_self(other, sync=env["sync"])
    # 以 src 为消费仓的显式身份 → 同一路径拒绝
    with pytest.raises(ctx.SyncError):
        assert_not_self(src, sync=ctx.SyncContext.for_consumer(src))

def test_init_writes_template_source(env):
    cmd_init(Namespace(sync=env["sync"], source=str(env["src"])))
    state = read_state(env["sync"])
    assert state["template_source"]["kind"] == "path"
    assert state["template_source"]["value"] == str(env["src"])

def test_init_refuses_legacy_state_and_requires_explicit_migration(env):
    """A11：只有旧布局 state 时普通 init 拒绝，并指向显式迁移入口。"""
    consumer = env["consumer"]
    legacy = consumer / ".agents/skills/repo-template-sync/sync_state.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({
        "template_source": {"kind": "path", "value": str(env["src"])},
        "last_synced_commit": "abc123",
        "user_prompts": [{"at": "2026-01-01T00:00:00+08:00", "text": "旧规则", "tags": []}],
    }), encoding="utf-8")
    env["state_file"].unlink()

    with pytest.raises(ctx.SyncError, match="apply 内置迁移"):
        cmd_init(Namespace(sync=env["sync"], source=str(env["src"])))
    assert legacy.is_file()
    assert not env["state_file"].exists()

def test_file_transaction_refuses_orphan_backup_without_journal(env):
    """缺少 journal 的非空事务目录不得被下一次 begin 直接删除。"""
    consumer = env["consumer"]
    from repo_persistence.transaction_store import SYNC_TRANSACTION_DIR, state_transaction

    transaction = state_transaction(consumer, SYNC_TRANSACTION_DIR)
    transaction.backup.mkdir(parents=True, exist_ok=True)
    leftover = transaction.backup / "leftover.txt"
    leftover.write_text("backup\n", encoding="utf-8")

    with pytest.raises(ValueError, match="缺少 journal"):
        transaction.begin(["README.md"])

    assert leftover.is_file()

def test_resolve_src_rejects_invalid(env):
    state = read_state(env["sync"])
    state["template_source"]["value"] = "/nonexistent/not_a_template"
    with pytest.raises(ctx.SyncError):
        resolve_src(state, sync=env["sync"])

def test_source_identity_rejects_option_like_string():
    """验证 source 参数为 option-like 格式时被明确拒绝（Issue #40）。"""
    with pytest.raises(ctx.SyncError, match="option 格式参数"):
        source_identity("--upload-pack")
    with pytest.raises(ctx.SyncError, match="option 格式参数"):
        source_identity("-o")
    with pytest.raises(ctx.SyncError, match="不能为空"):
        source_identity("")

def test_init_rejects_non_template_local_directory(env, tmp_path):
    """验证 init 传入非模板的普通目录时拒绝并保留原有有效 state（Issue #23）。"""
    not_a_template = tmp_path / "empty_dir"
    not_a_template.mkdir()

    orig_state = read_state(env["sync"])
    with pytest.raises(ctx.SyncError, match="不是有效模板源"):
        source_identity(str(not_a_template))

    # 验证原有 state 中的 template_source 保持不变
    assert read_state(env["sync"])["template_source"] == orig_state["template_source"]
