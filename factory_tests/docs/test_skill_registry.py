"""skill_registry 一致性、结构化 YAML 校验、Codex 策略与调用图专项测试（Issue #82 / L90）。"""

import json
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT

import pytest

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from repo_services.skill_registry import render_registry, validate_skill_entry


def _write_skill(
    root: Path,
    name: str,
    *,
    internal: bool = False,
    model_invocable: bool = False,
    text: str = "",
    openai_yaml: str | None = None,
    skip_openai_yaml: bool = False,
) -> None:
    skill_dir = root / "skills" / name
    skill_dir.mkdir(parents=True)
    body = text or (
        "---\n"
        f"name: {name}\n"
        + (
            "description: 内部流程（仅父流程读取，禁止模型自动触发）。\n"
            if internal
            else ("" if model_invocable else "description: 仅用户显式调用测试。\n")
        )
        + ("" if model_invocable else "disable-model-invocation: true\n")
        + ("user-invocable: false\n" if internal else "")
        + "---\nrun\n"
    )
    (skill_dir / "SKILL.md").write_text(body, encoding="utf-8")
    if openai_yaml is not None:
        cfg = skill_dir / "agents" / "openai.yaml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(openai_yaml, encoding="utf-8")
    elif not model_invocable and not skip_openai_yaml:
        cfg = skill_dir / "agents" / "openai.yaml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("policy:\n  allow_implicit_invocation: false\n", encoding="utf-8")


def _write_registry(root: Path, skills: dict, calls: list | None = None) -> None:
    path = root / "skills" / "registry.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"skills": skills, "calls": calls or []}), encoding="utf-8"
    )


def test_registry_renders_consistent_tree(tmp_path):
    _write_skill(
        tmp_path, "parent",
        text=(
            "---\n"
            "name: parent\n"
            "description: 仅用户显式调用的父流程。\n"
            "disable-model-invocation: true\n"
            "---\n"
            "load child\n"
        ),
    )
    _write_skill(tmp_path, "auto_pub", model_invocable=True)
    _write_skill(tmp_path, "child", internal=True)
    _write_registry(
        tmp_path,
        {
            "parent": {"role": "public", "model_invocable": False},
            "auto_pub": {"role": "public", "model_invocable": True},
            "child": {"role": "internal", "model_invocable": False},
        },
        [{"parent": "parent", "child": "child"}],
    )
    output = render_registry(tmp_path)
    assert "|`parent`|用户入口|仅显式 `/` 入口|" in output
    assert "|`auto_pub`|用户入口|自然语言 / `/` 入口|" in output
    assert "|`child`|内部正文流程|仅父流程读取|" in output
    assert "|`parent`|`child`|" in output


def test_registry_rejects_unlisted_skill(tmp_path):
    _write_skill(tmp_path, "extra")
    _write_registry(tmp_path, {})
    with pytest.raises(ValueError, match="不一致"):
        render_registry(tmp_path)


def test_registry_rejects_unknown_role(tmp_path):
    _write_skill(tmp_path, "a")
    _write_registry(tmp_path, {"a": {"role": "owner", "model_invocable": False}})
    with pytest.raises(ValueError, match="未知 skill 角色"):
        render_registry(tmp_path)


def test_registry_rejects_missing_model_invocable(tmp_path):
    _write_skill(tmp_path, "a")
    _write_registry(tmp_path, {"a": {"role": "public"}})
    with pytest.raises(ValueError, match="model_invocable"):
        render_registry(tmp_path)


def test_registry_rejects_missing_explicit_gate(tmp_path):
    _write_skill(tmp_path, "a", text="---\nname: a\n---\nrun\n")
    _write_registry(tmp_path, {"a": {"role": "public", "model_invocable": False}})
    with pytest.raises(ValueError, match="缺显式调用门禁"):
        render_registry(tmp_path)


def test_registry_rejects_nested_disable_flag_under_metadata(tmp_path):
    _write_skill(
        tmp_path, "a",
        text=(
            "---\n"
            "name: a\n"
            "metadata:\n"
            "  disable-model-invocation: true\n"
            "---\nrun\n"
        ),
    )
    _write_registry(tmp_path, {"a": {"role": "public", "model_invocable": False}})
    with pytest.raises(ValueError, match="缺显式调用门禁"):
        render_registry(tmp_path)


def test_registry_rejects_duplicate_top_level_disable_keys(tmp_path):
    _write_skill(
        tmp_path, "a",
        text=(
            "---\n"
            "name: a\n"
            "disable-model-invocation: true\n"
            "disable-model-invocation: false\n"
            "---\nrun\n"
        ),
    )
    _write_registry(tmp_path, {"a": {"role": "public", "model_invocable": False}})
    with pytest.raises(ValueError, match="重复键"):
        render_registry(tmp_path)


def test_registry_rejects_non_bool_disable_flag(tmp_path):
    _write_skill(
        tmp_path, "a",
        text=(
            "---\n"
            "name: a\n"
            'disable-model-invocation: "true"\n'
            "---\nrun\n"
        ),
    )
    _write_registry(tmp_path, {"a": {"role": "public", "model_invocable": False}})
    with pytest.raises(ValueError, match="布尔值"):
        render_registry(tmp_path)


def test_registry_rejects_conflict_between_model_invocable_and_disable_flag(tmp_path):
    _write_skill(
        tmp_path, "a",
        model_invocable=True,
        text="---\nname: a\ndisable-model-invocation: true\n---\nrun\n",
    )
    _write_registry(tmp_path, {"a": {"role": "public", "model_invocable": True}})
    with pytest.raises(ValueError, match="冲突"):
        render_registry(tmp_path)


def test_registry_rejects_retired_opencode_autoinvoke_field(tmp_path):
    _write_skill(
        tmp_path, "a",
        text=(
            "---\n"
            "name: a\n"
            "disable-model-invocation: true\n"
            "metadata:\n"
            '  opencode/autoinvoke: "false"\n'
            "---\nrun\n"
        ),
    )
    _write_registry(tmp_path, {"a": {"role": "public", "model_invocable": False}})
    with pytest.raises(ValueError, match="opencode/autoinvoke"):
        render_registry(tmp_path)


def test_registry_rejects_missing_codex_openai_yaml(tmp_path):
    _write_skill(tmp_path, "a", skip_openai_yaml=True)
    _write_registry(tmp_path, {"a": {"role": "public", "model_invocable": False}})
    with pytest.raises(ValueError, match="agents/openai.yaml"):
        render_registry(tmp_path)


def test_registry_rejects_codex_openai_yaml_without_false_policy(tmp_path):
    _write_skill(
        tmp_path, "a",
        openai_yaml="policy:\n  allow_implicit_invocation: true\n",
    )
    _write_registry(tmp_path, {"a": {"role": "public", "model_invocable": False}})
    with pytest.raises(ValueError, match="allow_implicit_invocation: false"):
        render_registry(tmp_path)


def test_registry_rejects_codex_openai_yaml_conflict_when_model_invocable_true(tmp_path):
    _write_skill(
        tmp_path, "a",
        model_invocable=True,
        openai_yaml="policy:\n  allow_implicit_invocation: false\n",
    )
    _write_registry(tmp_path, {"a": {"role": "public", "model_invocable": True}})
    with pytest.raises(ValueError, match="冲突"):
        render_registry(tmp_path)


def test_registry_rejects_internal_user_invocable(tmp_path):
    _write_skill(
        tmp_path, "a",
        text="---\nname: a\ndisable-model-invocation: true\n---\nrun\n",
    )
    _write_registry(tmp_path, {"a": {"role": "internal", "model_invocable": False}})
    with pytest.raises(ValueError, match="内部 skill 不能成为用户入口"):
        render_registry(tmp_path)


def test_registry_rejects_internal_model_invocable_true(tmp_path):
    _write_skill(
        tmp_path, "a",
        model_invocable=True,
        text="---\nname: a\nuser-invocable: false\n---\nrun\n",
    )
    _write_registry(tmp_path, {"a": {"role": "internal", "model_invocable": True}})
    with pytest.raises(ValueError, match="内部 skill 不能允许模型自动调用"):
        render_registry(tmp_path)


def test_registry_rejects_public_user_invocable_false(tmp_path):
    _write_skill(
        tmp_path, "a",
        model_invocable=True,
        text="---\nname: a\nuser-invocable: false\n---\nrun\n",
    )
    _write_registry(tmp_path, {"a": {"role": "public", "model_invocable": True}})
    with pytest.raises(ValueError, match="公开 skill 不得设置 user-invocable: false"):
        render_registry(tmp_path)


def test_registry_rejects_call_without_body_evidence(tmp_path):
    _write_skill(tmp_path, "parent")
    _write_skill(tmp_path, "child")
    _write_registry(
        tmp_path,
        {
            "parent": {"role": "public", "model_invocable": False},
            "child": {"role": "public", "model_invocable": False},
        },
        [{"parent": "parent", "child": "child"}],
    )
    with pytest.raises(ValueError, match="调用边无正文依据"):
        render_registry(tmp_path)


def test_registry_requires_explicit_description_guard_for_internal_and_locked_public(tmp_path):
    # #61/#62：model_invocable=false 公开 skill 与 internal skill 均须在 description 显式声明防自动触发守卫
    _write_skill(
        tmp_path,
        "locked_pub",
        text="---\nname: locked_pub\ndescription: 普通描述没有显式守卫。\ndisable-model-invocation: true\n---\nrun\n",
    )
    _write_registry(tmp_path, {"locked_pub": {"role": "public", "model_invocable": False}})
    with pytest.raises(ValueError, match="声明显式调用守卫"):
        render_registry(tmp_path)

    (tmp_path / "skills" / "locked_pub" / "SKILL.md").write_text(
        "---\nname: locked_pub\ndescription: 仅用户显式调用。\ndisable-model-invocation: true\n---\nload inner\n",
        encoding="utf-8",
    )
    _write_skill(
        tmp_path,
        "inner",
        internal=True,
        text="---\nname: inner\ndescription: 缺少内部禁止自动触发描述。\ndisable-model-invocation: true\nuser-invocable: false\n---\nrun\n",
    )
    _write_registry(
        tmp_path,
        {
            "locked_pub": {"role": "public", "model_invocable": False},
            "inner": {"role": "internal", "model_invocable": False},
        },
        [{"parent": "locked_pub", "child": "inner"}],
    )
    with pytest.raises(ValueError, match="内部读取与禁止自动触发守卫"):
        render_registry(tmp_path)


def test_factory_issue_handler_has_codex_and_claude_explicit_gates():
    issue_dir = FACTORY_ROOT / ".agents" / "skills" / "issue-handler"
    validate_skill_entry(issue_dir, "issue-handler", role="public", model_invocable=False)
