"""迁移与同步共用事务：v4 迁移失败/拒绝全量恢复，批准后单 commit。"""

import argparse
import json
from pathlib import Path

import pytest

from git_repo_support import install_fake_md_kx, state_file
from repo_persistence.context import common_state_dir
from repo_domain.entity import ENTITY_SPECS
from repo_persistence.transaction_store import SYNC_TRANSACTION_DIR, state_transaction
from repo_services.sync import context as ctx
from repo_services.sync.apply import cmd_apply
from repo_services.sync.migrations import MIGRATIONS, Migration
from repo_services.sync.preflight import build_sync_plan
from repo_services.sync.transaction import cmd_transaction
from test_repo_sync import _commit_consumer_baseline, _git, env
from test_sync_preflight import _assets


def _prepare(env, tmp_path, monkeypatch):
    install_fake_md_kx(tmp_path, monkeypatch)
    _commit_consumer_baseline(env["consumer"])
    return argparse.Namespace(sync=env["sync"], skip_tests=True, decisions={})


def _v3_legacy(env):
    """构造同时触发 v4-cleanup、reviews、retired-hooks 三类内置迁移的 v3 消费仓基线。"""
    root = env["consumer"]
    (root / ".repo_template/entity_schema.json").write_text(
        json.dumps({"version": 3, "entities": ENTITY_SPECS}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (root / "docs/specs").mkdir(parents=True, exist_ok=True)
    (root / "docs/specs/feature.md").write_text(
        "---\nslug: feature\nstatus: active\ntasks: [t0001]\n---\n\n# Feature\n\n原始需求。\n",
        encoding="utf-8",
    )
    task_dir = root / "docs/tasks/t0001_alpha"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "task.md").write_text("# Task spec\n\n## 背景\n\n测试。\n", encoding="utf-8")
    (task_dir / "progress.md").write_text(
        '---\ntid: "t0001"\nslug: "alpha"\ntitle: "alpha"\nkind: "entry"\n'
        'created_at: "2026-01-01T00:00:00+08:00"\nstatus: "todo"\ndelivery_mode: ""\n'
        'resolution: ""\nbranch: ""\nworktree: ""\nreview_level: "full"\n'
        'review_limit: 5\nverify_limit: 5\ndiff_anchor: ""\nspec_source_sha: ""\n'
        'depends_on: ""\nconflicts_with: ""\nnote: ""\n---\n\n# Task 进展\n',
        encoding="utf-8",
    )
    for idx in range(1, 7):
        review_dir = root / f"docs/reviews/review_2026010{idx}_120000"
        review_dir.mkdir(parents=True, exist_ok=True)
        (review_dir / "review_general.md").write_text("PASS\n", encoding="utf-8")
    guard = root / ".claude/hooks/merge_guard.py"
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.symlink_to("../../.repo_template/hooks/merge_guard.py")
    state_file(root, "goal_queue.json").write_text('{"version": 2, "queue": ["t0001"]}\n', encoding="utf-8")
    legacy = root / ".agents/skills/repo-template-sync/sync_state.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text('{"user_prompts": [{"at": "2026-01-01T00:00:00+08:00", "text": "旧规则", "tags": []}]}\n', encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "v3 layout")


def test_apply_and_rejection_restore_entire_baseline(env, tmp_path, monkeypatch):
    args = _prepare(env, tmp_path, monkeypatch)
    _v3_legacy(env)
    before = _assets(env["consumer"])
    state_before = env["state_file"].read_bytes()
    goal_before = (common_state_dir(env["consumer"]) / "goal_queue.json").read_bytes()
    head = _git(env["consumer"], "rev-parse", "HEAD").stdout
    assert cmd_apply(args) == 0
    assert _git(env["consumer"], "rev-parse", "HEAD").stdout == head
    tx = state_transaction(env["consumer"], SYNC_TRANSACTION_DIR)
    assert tx.read()["status"] == "applied"
    assert not (common_state_dir(env["consumer"]) / "goal_queue.json").exists()
    assert 'spec: "feature"' in (env["consumer"] / "docs/tasks/t0001_alpha/progress.md").read_text(encoding="utf-8")
    assert len(list((env["consumer"] / "docs/reviews").glob("review_*"))) == 5
    tx.rollback()
    assert _assets(env["consumer"]) == before
    assert env["state_file"].read_bytes() == state_before
    assert (common_state_dir(env["consumer"]) / "goal_queue.json").read_bytes() == goal_before
    assert not _git(env["consumer"], "status", "--porcelain").stdout


@pytest.mark.parametrize("phase", [migration.kind for migration in MIGRATIONS] + ["sync", "format", "validate"])
def test_failure_anywhere_rolls_back_all_types(env, tmp_path, monkeypatch, phase):
    args = _prepare(env, tmp_path, monkeypatch)
    _v3_legacy(env)
    from dataclasses import replace
    from repo_services.sync import apply as module

    def wrap(item):
        original_execute = item.execute

        def execute(sync):
            reports = original_execute(sync)
            if item.kind == phase:
                raise OSError("injected failure")
            return reports

        return replace(item, execute=execute)

    monkeypatch.setattr(module, "MIGRATIONS", tuple(wrap(item) for item in MIGRATIONS))
    if phase in {"sync", "format", "validate"}:
        name = {"sync": "apply_sync_write", "format": "format_markdown", "validate": "validate_sync_result"}[phase]
        original_phase = getattr(module, name)

        def fail(*a, **kw):
            original_phase(*a, **kw)
            raise OSError("injected failure")

        monkeypatch.setattr(module, name, fail)
    before = _assets(env["consumer"])
    state_before = env["state_file"].read_bytes()
    goal_before = (common_state_dir(env["consumer"]) / "goal_queue.json").read_bytes()
    assert cmd_apply(args) == 1
    assert _assets(env["consumer"]) == before
    assert env["state_file"].read_bytes() == state_before
    assert (common_state_dir(env["consumer"]) / "goal_queue.json").read_bytes() == goal_before
    assert state_transaction(env["consumer"], SYNC_TRANSACTION_DIR).read()["status"] == "rolled_back"


@pytest.mark.parametrize("dirty", ["tracked", "staged", "untracked"])
def test_dirty_workspace_is_zero_write_blocker(env, tmp_path, monkeypatch, dirty, capsys):
    args = _prepare(env, tmp_path, monkeypatch)
    path = env["consumer"] / ("README.md" if dirty == "untracked" else ".repo_template/entity_schema.json")
    path.write_text("dirty\n")
    if dirty == "staged":
        _git(env["consumer"], "add", "-A")
    before = _assets(env["consumer"])
    assert cmd_apply(args) == 1
    assert "完全干净" in capsys.readouterr().err
    assert _assets(env["consumer"]) == before
    assert state_transaction(env["consumer"], SYNC_TRANSACTION_DIR).read() is None


def test_data_blocker_does_not_start_transaction(env, tmp_path, monkeypatch, capsys):
    args = _prepare(env, tmp_path, monkeypatch)
    _v3_legacy(env)
    (env["consumer"] / "docs/specs/feature.md").write_text(
        "---\nslug: feature\nstatus: broken\n---\n\n# Feature\n",
        encoding="utf-8",
    )
    _git(env["consumer"], "add", "-A")
    _git(env["consumer"], "commit", "-m", "invalid spec status")
    before = _assets(env["consumer"])
    assert cmd_apply(args) == 1
    assert "status 只允许" in capsys.readouterr().err
    assert _assets(env["consumer"]) == before
    assert state_transaction(env["consumer"], SYNC_TRANSACTION_DIR).read() is None


def test_accept_requires_single_commit_and_unchanged_common_state(env, tmp_path, monkeypatch):
    args = _prepare(env, tmp_path, monkeypatch)
    _v3_legacy(env)
    assert cmd_apply(args) == 0
    from repo_services.sync import transaction as module

    monkeypatch.setattr(module, "run_contract_tests", lambda root: True)
    action = argparse.Namespace(sync=env["sync"], action="accept")
    with pytest.raises(ctx.SyncError, match="须提交"):
        cmd_transaction(action)
    _git(env["consumer"], "add", "-A")
    _git(env["consumer"], "commit", "-m", "sync")
    tx = state_transaction(env["consumer"], SYNC_TRANSACTION_DIR)
    with pytest.raises(ValueError, match="已提交"):
        tx.rollback(confirm_restore=True)
    baseline = env["state_file"].read_bytes()
    env["state_file"].write_bytes(b"{}")
    with pytest.raises(ctx.SyncError, match="common 状态发生变化"):
        cmd_transaction(action)
    env["state_file"].write_bytes(baseline)
    assert cmd_transaction(action) == 0
    assert tx.read()["status"] == "accepted"


@pytest.mark.parametrize("error_type", [KeyboardInterrupt, SystemExit])
def test_catchable_interrupt_restores_everything(env, tmp_path, monkeypatch, error_type):
    args = _prepare(env, tmp_path, monkeypatch)
    _v3_legacy(env)
    before = _assets(env["consumer"])
    state_before = env["state_file"].read_bytes()

    def interrupt(*a, **kw):
        raise error_type("interrupted")

    monkeypatch.setattr("repo_services.sync.apply.format_markdown", interrupt)
    with pytest.raises(error_type):
        cmd_apply(args)
    assert _assets(env["consumer"]) == before
    assert env["state_file"].read_bytes() == state_before
    assert state_transaction(env["consumer"], SYNC_TRANSACTION_DIR).read()["status"] == "rolled_back"


def test_non_task_worktree_blocks_preflight_and_apply(env, tmp_path, monkeypatch, capsys):
    args = _prepare(env, tmp_path, monkeypatch)
    linked = tmp_path / "linked"
    _git(env["consumer"], "worktree", "add", "-b", "feature", str(linked))
    result = build_sync_plan(env["src"], env["sync"])
    assert result.error and "worktree" in result.error
    assert cmd_apply(args) == 1
    assert "worktree" in capsys.readouterr().err
    assert state_transaction(env["consumer"], SYNC_TRANSACTION_DIR).read() is None


def test_accept_rejects_commit_outside_transaction_scope(env, tmp_path, monkeypatch):
    args = _prepare(env, tmp_path, monkeypatch)
    assert cmd_apply(args) == 0
    (env["consumer"] / "notes.txt").write_text("outside\n", encoding="utf-8")
    _git(env["consumer"], "add", "-A")
    _git(env["consumer"], "commit", "-m", "sync plus unrelated")
    monkeypatch.setattr("repo_services.sync.transaction.run_contract_tests", lambda root: True)
    with pytest.raises(ctx.SyncError, match="事务范围外"):
        cmd_transaction(argparse.Namespace(sync=env["sync"], action="accept"))
    assert state_transaction(env["consumer"], SYNC_TRANSACTION_DIR).read()["status"] == "applied"
