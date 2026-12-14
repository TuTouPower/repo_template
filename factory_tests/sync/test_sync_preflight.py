"""同步预检：v4 迁移指引与当前布局 spec 契约阻断口径一致。"""

import argparse
import json
import stat
from pathlib import Path

import pytest

from repo_task.entity_schema import ENTITY_SPECS
from repo_task.file_transaction import SYNC_TRANSACTION_DIR, state_transaction
from template_sync.apply import cmd_apply
from template_sync.status_plan import cmd_plan, cmd_status
from test_repo_sync import _commit_consumer_baseline, env


VALID = "---\nslug: feature\nstatus: active\n---\n\n# Feature\n"


def _write_spec(root: Path, text: str) -> None:
    path = root / "docs/specs/feature.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _assets(root: Path) -> dict:
    snapshot = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if ".git" in rel.parts:
            continue
        mode = path.lstat().st_mode
        data = str(path.readlink()) if path.is_symlink() else path.read_bytes() if path.is_file() else None
        snapshot[rel.as_posix()] = (stat.S_IFMT(mode), stat.S_IMODE(mode), data)
    return snapshot


def _blocked_outputs(env, capsys) -> tuple[list[str], str]:
    root, sync = env["consumer"], env["sync"]
    _commit_consumer_baseline(root)
    before = _assets(root)
    state_before = env["state_file"].read_bytes()
    previews = []
    for command in (cmd_status, cmd_plan):
        assert command(argparse.Namespace(sync=sync, fetch=False)) == 0
        previews.append(capsys.readouterr().out)
        assert _assets(root) == before
    assert cmd_apply(argparse.Namespace(sync=sync, skip_tests=True, decisions={})) == 1
    error = capsys.readouterr().err.removeprefix("错误: ").strip()
    assert error
    assert _assets(root) == before
    assert env["state_file"].read_bytes() == state_before
    assert state_transaction(root, SYNC_TRANSACTION_DIR).read() is None
    for output in previews:
        assert "BLOCKED" in output
        assert error in output
    return previews, error


def test_v3_specs_with_tasks_preview_and_apply_via_v4_cleanup(env, capsys):
    root = env["consumer"]
    (root / ".repo_template/entity_schema.json").write_text(
        json.dumps({"version": 3, "entities": ENTITY_SPECS}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _write_spec(root, "---\nslug: feature\nstatus: active\ntasks: [baseline]\n---\n\n# Feature\n")
    _commit_consumer_baseline(root)
    before = _assets(root)
    for command in (cmd_status, cmd_plan):
        assert command(argparse.Namespace(sync=env["sync"], fetch=False)) == 0
        output = capsys.readouterr().out
        assert "v4-cleanup" in output and "apply 内置迁移" in output
        assert "BLOCKED" not in output
        assert _assets(root) == before
    assert cmd_apply(argparse.Namespace(sync=env["sync"], skip_tests=True, decisions={})) == 0
    upgraded = (root / "docs/specs/feature.md").read_text(encoding="utf-8")
    assert "slug: feature" in upgraded and "tasks:" not in upgraded


@pytest.mark.parametrize("text, diagnostic", [
    (VALID.replace("active", "invalid"), "status 只允许"),
    (VALID.replace("status: active", "status: active\nextra: forbidden"), "多余字段"),
    ("---\nslug: feature\nstatus: active\n", "未闭合"),
    (VALID.replace("slug: feature", "slug: feature\nslug: feature"), "重复键"),
])
def test_current_layout_invalid_specs_have_same_contract_blocker(env, capsys, text, diagnostic):
    _write_spec(env["consumer"], text)
    previews, error = _blocked_outputs(env, capsys)
    for output in [*previews, error]:
        assert "docs/specs front matter 契约违规" in output
        assert diagnostic in output


def test_migration_backlog_and_invalid_current_spec_are_both_reported(env, capsys):
    root = env["consumer"]
    _write_spec(root, VALID.replace("active", "invalid"))
    (root / ".repo_template/entity_schema.json").write_text(
        json.dumps({"version": 3, "entities": ENTITY_SPECS}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    previews, error = _blocked_outputs(env, capsys)
    for output in previews:
        assert "v4-cleanup" in output
    for output in [*previews, error]:
        assert "契约违规" in output


def test_current_legal_spec_allows_previews_and_apply(env, capsys):
    _write_spec(env["consumer"], VALID)
    for command in (cmd_status, cmd_plan):
        assert command(argparse.Namespace(sync=env["sync"], fetch=False)) == 0
        output = capsys.readouterr().out
        assert "同步预检通过" in output
        assert "front matter 契约违规" not in output
    _commit_consumer_baseline(env["consumer"])
    assert cmd_apply(argparse.Namespace(sync=env["sync"], skip_tests=True, decisions={})) == 0
    assert (env["consumer"] / "docs/specs/feature.md").read_text(encoding="utf-8") == VALID


def test_legacy_only_state_points_to_source(env, capsys):
    legacy = env["sync"].legacy_state_path()
    legacy.parent.mkdir(parents=True)
    legacy.write_text("{}", encoding="utf-8")
    env["state_file"].unlink()
    for command in (cmd_status, cmd_plan):
        assert command(argparse.Namespace(sync=env["sync"], fetch=False)) == 0
        output = capsys.readouterr().out
        assert "--source" in output
        assert "init --source" not in output


def test_preflight_blocks_unmanaged_custom_skill_inside_template_mirror_and_unblocks_after_move(
    env, capsys,
):
    """Issue #113：消费仓误把业务 skill 放入 .repo_template/skills/ 时，预检与 apply 必须阻断防误删；
    迁出至 .agents/skills/<name>/ 真实目录后预检通过且 apply 原生保留该业务 skill。
    """
    import shutil

    root = env["consumer"]
    custom_in_mirror = root / ".repo_template/skills/obot-api"
    custom_in_mirror.mkdir(parents=True)
    (custom_in_mirror / "SKILL.md").write_text(
        "---\nname: obot-api\ndescription: obot open api\n---\n# obot-api\n",
        encoding="utf-8",
    )
    reg_path = root / ".repo_template/skills/registry.json"
    reg = {"skills": {"obot-api": {"role": "public", "model_invocable": True}}, "calls": []}
    reg_path.write_text(json.dumps(reg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    previews, error = _blocked_outputs(env, capsys)
    for output in [*previews, error]:
        assert "obot-api" in output
        assert ".agents/skills/" in output
    assert any("unmanaged" in out for out in previews)
    assert (custom_in_mirror / "SKILL.md").is_file()

    # 迁出至 .agents/skills/obot-api/ 真实目录并清理镜像内自定义项
    custom_in_agents = root / ".agents/skills/obot-api"
    shutil.move(str(custom_in_mirror), str(custom_in_agents))
    del reg["skills"]["obot-api"]
    reg_path.write_text(json.dumps(reg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _commit_consumer_baseline(root)

    for command in (cmd_status, cmd_plan):
        assert command(argparse.Namespace(sync=env["sync"], fetch=False)) == 0
        output = capsys.readouterr().out
        assert "同步预检通过" in output
        assert "obot-api" in output and ("keep" in output or "consumer_only" in output)
    assert cmd_apply(argparse.Namespace(sync=env["sync"], skip_tests=True, decisions={})) == 0
    assert (custom_in_agents / "SKILL.md").read_text(encoding="utf-8").endswith("# obot-api\n")
    assert not (root / ".repo_template/skills/obot-api").exists()


def test_retired_template_skill_in_mirror_is_reported_as_retire_and_cleaned_by_apply(env, capsys):
    """Issue #113：历史已退役模板 skill（如 task-preflight）不被误拦，status/plan 标 retire 且 apply 清理。"""
    root = env["consumer"]
    retired = root / ".repo_template/skills/task-preflight"
    retired.mkdir(parents=True)
    (retired / "SKILL.md").write_text("---\nname: task-preflight\ndescription: old\n---\n", encoding="utf-8")
    reg_path = root / ".repo_template/skills/registry.json"
    reg = {"skills": {"task-preflight": {"role": "public", "model_invocable": True}}, "calls": []}
    reg_path.write_text(json.dumps(reg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _commit_consumer_baseline(root)

    for command in (cmd_status, cmd_plan):
        assert command(argparse.Namespace(sync=env["sync"], fetch=False)) == 0
        output = capsys.readouterr().out
        assert "同步预检通过" in output
        assert "task-preflight" in output and ("retire" in output or "retired_template" in output)
    assert cmd_apply(argparse.Namespace(sync=env["sync"], skip_tests=True, decisions={})) == 0
    assert not retired.exists()
