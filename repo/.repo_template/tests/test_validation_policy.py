"""验证策略门禁契约（v4）：full_gate_cmd 单块校验、live_verify_guide 必填与退役旧章节拒绝。"""

import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from repo_persistence.policy import ValidationError, parse_policy

pytestmark = pytest.mark.contract


def _policy_text(*, full_gate="```bash\necho gate\n```", live_guide="启动本地服务并实测关键路径，证据留档 .scratch/e2e_{tid}/。"):
    parts = [
        "# 测试", "",
        "## verification_policy", "project_configured", "",
        "## verification_notes", "门禁为隔离测试替身；断言由外层 pytest 执行。", "",
        "## full_gate_cmd", full_gate, "",
        "## live_verify_guide", live_guide, "",
    ]
    return "\n".join(parts)


def test_full_gate_cmd_rejects_multiple_bash_blocks():
    two_blocks = "```bash\necho first\n```\n\n```bash\necho second\n```"
    with pytest.raises(ValidationError, match="只允许一个 bash/sh 代码块"):
        parse_policy(_policy_text(full_gate=two_blocks))


def test_full_gate_cmd_allows_single_bash_block_with_non_bash_example():
    gate = "```text\n这是示例说明，不会执行\n```\n\n```bash\necho full_gate\n```"
    parsed = parse_policy(_policy_text(full_gate=gate))
    assert parsed["full_gate_cmd"] == "echo full_gate"
    assert "e2e" in parsed["live_verify_guide"]


def test_full_gate_cmd_allows_not_applicable():
    parsed = parse_policy(_policy_text(full_gate="not_applicable: 纯文档仓无构建与自动化测试"))
    assert parsed["full_gate_cmd"] == ""


def test_live_verify_guide_must_be_non_empty():
    with pytest.raises(ValidationError, match="live_verify_guide"):
        parse_policy(_policy_text(live_guide=""))


@pytest.mark.parametrize("legacy_heading", ["doctor_cmd", "test_cmd", "blackbox_verify"])
def test_legacy_v3_headings_are_rejected(legacy_heading):
    text = _policy_text() + f"\n## {legacy_heading}\n\n无\n"
    with pytest.raises(ValidationError, match=legacy_heading):
        parse_policy(text)


@pytest.mark.parametrize("bad_na", [
    "not_applicable:",
    "not_applicable:   ",
    "not_applicable: 原因\n\n```bash\necho extra\n```",
])
def test_full_gate_cmd_not_applicable_requires_standalone_reason(bad_na):
    with pytest.raises(ValidationError, match="not_applicable"):
        parse_policy(_policy_text(full_gate=bad_na))


def test_full_gate_cmd_rejects_template_default_contract_only():
    default_only = "```bash\n# 注释\nuv run --project .repo_template/tooling --locked --group dev pytest .repo_template/tests -q -m contract\n```"
    with pytest.raises(ValidationError, match="模板默认契约自测"):
        parse_policy(_policy_text(full_gate=default_only))
