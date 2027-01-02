"""Project verification policy parsing, shared by task and sync."""

import re
from pathlib import Path

from repo_domain.errors import ValidationError

from repo_persistence import context as ctx


def sections(text: str) -> dict[str, str]:
    """按 H2 切分。围栏按 (字符, 长度) 识别，闭栏须同字符且不短于开栏。"""
    result = {}
    current = None
    fence = None
    for line in text.splitlines():
        if fence is None:
            marker = ctx.FENCE_RE.match(line)
            if marker:
                fence = (marker.group(1)[0], len(marker.group(1)))
                if current is not None:
                    result[current] += line + "\n"
                continue
            heading = re.match(r"^##\s+(.+?)\s*$", line)
            if heading:
                current = heading[1]
                if current in result:
                    raise ValidationError(f"testing.md 重复章节：{current}")
                result[current] = ""
            elif current is not None:
                result[current] += line + "\n"
        else:
            close = ctx.FENCE_CLOSE_RE.match(line)
            if close and close.group(1)[0] == fence[0] and len(close.group(1)) >= fence[1]:
                fence = None
            if current is not None:
                result[current] += line + "\n"
    return result


def _bash_blocks(body: str) -> list[str]:
    """提取 bash/sh 围栏块正文；支持任意长度围栏与嵌套较短围栏行。"""
    blocks = []
    fence = None
    current = None
    for line in body.splitlines():
        if fence is None:
            marker = ctx.FENCE_RE.match(line)
            if marker:
                raw = marker.group(1)
                fence = (raw[0], len(raw))
                info = line[marker.end():].strip()
                current = [] if info in ("bash", "sh") else None
            continue
        close = ctx.FENCE_CLOSE_RE.match(line)
        if close and close.group(1)[0] == fence[0] and len(close.group(1)) >= fence[1]:
            if current is not None:
                blocks.append("\n".join(current))
            fence = None
            current = None
            continue
        if current is not None:
            current.append(line)
    return blocks


def load_policy(root: Path) -> dict[str, str]:
    path = root / "docs/blueprint/testing.md"
    if not path.is_file():
        raise ValidationError("缺 docs/blueprint/testing.md；先明确项目验证策略")
    return parse_policy(path.read_text(encoding="utf-8"))


_LEGACY_V3_HEADINGS = ("doctor_cmd", "test_cmd", "blackbox_verify")


_TEMPLATE_DEFAULT_CONTRACT_CMD = "uv run --project .repo_template/tooling --locked --group dev pytest .repo_template/tests -q -m contract"


def _executable_lines(block: str) -> list[str]:
    return [
        line.strip()
        for line in block.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def parse_policy(text: str) -> dict[str, str]:
    """解析 v4 验证契约：verification_policy + verification_notes + full_gate_cmd + live_verify_guide。"""
    values = sections(text)
    legacy = [name for name in _LEGACY_V3_HEADINGS if name in values]
    if legacy:
        raise ValidationError(
            f"testing.md 包含已退役的 v3 门禁章节（{', '.join(legacy)}）；"
            "请迁移至 v4 双章节契约（## full_gate_cmd 与 ## live_verify_guide）"
        )
    if values.get("verification_policy", "").strip() != "project_configured":
        raise ValidationError(
            "项目验证策略尚未确认：verification_policy 须为 project_configured；模板默认不能代替业务验收"
        )
    notes = values.get("verification_notes", "").strip()
    if not notes:
        raise ValidationError("verification_notes 必须记录项目验证范围与分层策略")
    if "尚未选择业务验证策略" in notes:
        raise ValidationError("verification_notes 仍为模板占位说明；须填写项目实际验证范围")

    gate_body = values.get("full_gate_cmd", "").strip()
    blocks = _bash_blocks(gate_body)
    if gate_body == "无":
        full_gate_cmd = ""
    elif gate_body.startswith("not_applicable:"):
        reason = gate_body[len("not_applicable:"):].strip()
        if not reason or "\n" in reason or blocks:
            raise ValidationError(
                "full_gate_cmd 使用 `not_applicable: <理由>` 时须为单行非空理由，且不得夹带 bash/sh 代码块"
            )
        full_gate_cmd = ""
    else:
        if len(blocks) > 1:
            raise ValidationError(
                f"full_gate_cmd 只允许一个 bash/sh 代码块，检测到 {len(blocks)} 个；"
                "示例或说明请改用非 bash/sh 围栏或写在正文"
            )
        if not blocks or not blocks[0].strip():
            raise ValidationError(
                "full_gate_cmd 必须包含一个可执行 bash/sh 代码块（供 integrate 合并前全量回归），或写「无」/「not_applicable: <理由>」并在 verification_notes 说明理由"
            )
        exec_lines = _executable_lines(blocks[0])
        if not exec_lines:
            raise ValidationError("full_gate_cmd 代码块仅含注释或空行，缺少可执行验证命令")
        if exec_lines == [_TEMPLATE_DEFAULT_CONTRACT_CMD]:
            raise ValidationError(
                "full_gate_cmd 仅包含模板默认契约自测（uv run --project .repo_template/tooling --locked --group dev pytest .repo_template/tests -q -m contract）；"
                "模板自测不能代替业务全量回归，请补充项目实际验证命令或显式写「无」/「not_applicable: <理由>」"
            )
        full_gate_cmd = blocks[0]

    live_guide = values.get("live_verify_guide", "").strip()
    if not live_guide:
        raise ValidationError(
            "缺 live_verify_guide 章节：须说明本项目真实运行态的隔离拉起方式与端到端实景验效手段（纯文档仓写「无」并在 verification_notes 说明理由）"
        )
    if "尚未填写实景验效指南" in live_guide:
        raise ValidationError("live_verify_guide 仍为模板占位说明；须填写项目实际端到端实景验效指引")

    return {
        "full_gate_cmd": full_gate_cmd,
        "live_verify_guide": "" if live_guide == "无" else live_guide,
    }
