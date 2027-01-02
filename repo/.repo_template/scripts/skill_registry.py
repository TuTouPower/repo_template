#!/usr/bin/env python3
"""Check the canonical skill registry and render its public/internal interface."""

from _runtime import require_python, run

require_python()

import argparse
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
START = "<!-- skill_registry:start -->"
END = "<!-- skill_registry:end -->"


def _strip_inline_comment(raw: str) -> str:
    """移除未落在引号内的 YAML 行尾注释（前置空白 + #）。"""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(raw):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#" and (idx == 0 or raw[idx - 1].isspace()):
            return raw[:idx].rstrip()
    return raw.rstrip()


def _parse_yaml_scalar(raw: str, *, label: str) -> Any:
    val = _strip_inline_comment(raw).strip()
    if val == "":
        return None
    if val == "{}":
        return {}
    if val == "[]":
        return []
    if val.startswith('"'):
        if len(val) < 2 or not val.endswith('"'):
            raise ValueError(f"{label}: 双引号字符串未闭合")
        try:
            return json.loads(val)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{label}: 非法双引号字符串：{exc}") from exc
    if val.startswith("'"):
        if len(val) < 2 or not val.endswith("'"):
            raise ValueError(f"{label}: 单引号字符串未闭合")
        return val[1:-1].replace("''", "'")
    if val == "true":
        return True
    if val == "false":
        return False
    if val in {"null", "~"}:
        return None
    return val


def _split_yaml_key_value(content: str, *, label: str) -> tuple[str, str]:
    """拆分单行 YAML 键值，支持带引号或普通键名。"""
    if content.startswith('"'):
        end = 1
        escaped = False
        while end < len(content):
            ch = content[end]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                break
            end += 1
        if end >= len(content) or end + 1 >= len(content) or content[end + 1] != ":":
            raise ValueError(f"{label}: 非法 YAML 映射行：{content!r}")
        key = json.loads(content[: end + 1])
        rest = content[end + 2:]
        if rest and not rest[0].isspace():
            raise ValueError(f"{label}: YAML 冒号后须为空白或换行：{content!r}")
        return key, rest.lstrip()
    if content.startswith("'"):
        end = content.find("'", 1)
        if end == -1 or end + 1 >= len(content) or content[end + 1] != ":":
            raise ValueError(f"{label}: 非法 YAML 映射行：{content!r}")
        key = content[1:end]
        rest = content[end + 2:]
        if rest and not rest[0].isspace():
            raise ValueError(f"{label}: YAML 冒号后须为空白或换行：{content!r}")
        return key, rest.lstrip()
    colon = content.find(":")
    if colon <= 0:
        raise ValueError(f"{label}: 非法 YAML 映射行：{content!r}")
    rest = content[colon + 1:]
    if rest and not rest[0].isspace():
        raise ValueError(f"{label}: YAML 冒号后须为空白或换行：{content!r}")
    return content[:colon].strip(), rest.lstrip()


def parse_yaml_mapping(text: str, *, label: str) -> dict[str, Any]:
    """严格解析缩进感知的 YAML 映射（零第三方依赖），拒绝重复键与非法缩进。"""
    entries: list[tuple[int, int, str]] = []
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        if "\t" in raw_line[: len(raw_line) - len(raw_line.lstrip(" \t"))]:
            raise ValueError(f"{label}:{lineno}: 禁止使用 Tab 缩进")
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        entries.append((lineno, indent, raw_line[indent:]))

    if not entries:
        return {}

    def _parse_block(idx: int, expected_indent: int) -> tuple[Any, int]:
        if entries[idx][2].startswith("- ") or entries[idx][2] == "-":
            items: list[Any] = []
            while idx < len(entries):
                lineno, indent, content = entries[idx]
                if indent < expected_indent:
                    break
                if indent > expected_indent:
                    raise ValueError(f"{label}:{lineno}: 列表项缩进异常")
                if not (content.startswith("- ") or content == "-"):
                    break
                rest = content[1:].lstrip()
                idx += 1
                if rest:
                    items.append(_parse_yaml_scalar(rest, label=f"{label}:{lineno}"))
                elif idx < len(entries) and entries[idx][1] > expected_indent:
                    child, idx = _parse_block(idx, entries[idx][1])
                    items.append(child)
                else:
                    items.append(None)
            return items, idx

        mapping: dict[str, Any] = {}
        while idx < len(entries):
            lineno, indent, content = entries[idx]
            if indent < expected_indent:
                break
            if indent > expected_indent:
                raise ValueError(f"{label}:{lineno}: 映射键缩进异常")
            key, rest = _split_yaml_key_value(content, label=f"{label}:{lineno}")
            if key in mapping:
                raise ValueError(f"{label}:{lineno}: 重复键 {key!r}")
            idx += 1
            if rest in {"|", ">", "|-", ">-", "|+", ">+"}:
                block_lines: list[str] = []
                while idx < len(entries) and entries[idx][1] > expected_indent:
                    block_lines.append(entries[idx][2])
                    idx += 1
                mapping[key] = "\n".join(block_lines)
            elif rest == "":
                if idx < len(entries) and entries[idx][1] > expected_indent:
                    child, idx = _parse_block(idx, entries[idx][1])
                    mapping[key] = child
                else:
                    mapping[key] = None
            else:
                mapping[key] = _parse_yaml_scalar(rest, label=f"{label}:{lineno}")
        return mapping, idx

    if entries[0][1] != 0:
        raise ValueError(f"{label}:{entries[0][0]}: 顶层键不得缩进")
    parsed, end_idx = _parse_block(0, 0)
    if end_idx != len(entries):
        raise ValueError(f"{label}:{entries[end_idx][0]}: 存在未解析尾部内容")
    if not isinstance(parsed, dict):
        raise ValueError(f"{label}: 顶层须为 YAML 映射")
    return parsed


def _contains_key(obj: Any, target: str) -> bool:
    if isinstance(obj, dict):
        if target in obj:
            return True
        return any(_contains_key(v, target) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_key(item, target) for item in obj)
    return False


def parse_skill_frontmatter(name: str, text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        raise ValueError(f"缺合法 frontmatter：{name}")
    end = text.find("\n---\n", 4)
    if end == -1:
        raise ValueError(f"frontmatter 未闭合：{name}")
    fm = parse_yaml_mapping(text[4:end], label=f"{name}/SKILL.md frontmatter")
    body = text[end + 5:]
    return fm, body


def _validate_codex_policy(skill_dir: Path, name: str, *, model_invocable: bool) -> None:
    openai_yaml = skill_dir / "agents" / "openai.yaml"
    if not openai_yaml.exists():
        if not model_invocable:
            raise ValueError(f"缺 Codex 显式调用约束 agents/openai.yaml：{name}")
        return
    if not openai_yaml.is_file() or openai_yaml.is_symlink():
        raise ValueError(f"非法 agents/openai.yaml（须为普通文件）：{name}")
    data = parse_yaml_mapping(
        openai_yaml.read_text(encoding="utf-8"),
        label=f"{name}/agents/openai.yaml",
    )
    policy = data.get("policy")
    if policy is not None and not isinstance(policy, dict):
        raise ValueError(f"agents/openai.yaml 的 policy 须为映射：{name}")
    allow_implicit = policy.get("allow_implicit_invocation") if isinstance(policy, dict) else None
    if allow_implicit is not None and not isinstance(allow_implicit, bool):
        raise ValueError(f"agents/openai.yaml allow_implicit_invocation 须为布尔值：{name}")
    if not model_invocable:
        if allow_implicit is not False:
            raise ValueError(f"agents/openai.yaml 缺 policy.allow_implicit_invocation: false：{name}")
    elif allow_implicit is False:
        raise ValueError(
            f"model_invocable=true 与 agents/openai.yaml allow_implicit_invocation: false 冲突：{name}"
        )


def validate_skill_entry(
    skill_dir: Path,
    name: str,
    *,
    role: str,
    model_invocable: bool,
) -> tuple[dict[str, Any], str]:
    """校验单个 skill 的 frontmatter 顶层字段与 Codex agents/openai.yaml 策略。"""
    if role not in {"public", "internal"}:
        raise ValueError(f"未知 skill 角色：{name}")
    if not isinstance(model_invocable, bool):
        raise ValueError(f"缺或非法 model_invocable 声明：{name}")
    if role == "internal" and model_invocable:
        raise ValueError(f"内部 skill 不能允许模型自动调用：{name}")
    text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    fm, body = parse_skill_frontmatter(name, text)
    if _contains_key(fm, "opencode/autoinvoke"):
        raise ValueError(f"禁止残留冗余字段 opencode/autoinvoke：{name}")

    disable_val = fm.get("disable-model-invocation")
    if disable_val is not None and not isinstance(disable_val, bool):
        raise ValueError(f"disable-model-invocation 须为布尔值：{name}")
    if not model_invocable and disable_val is not True:
        raise ValueError(f"缺显式调用门禁：{name}")
    if model_invocable and disable_val is True:
        raise ValueError(f"model_invocable=true 与 disable-model-invocation: true 冲突：{name}")

    user_val = fm.get("user-invocable")
    if user_val is not None and not isinstance(user_val, bool):
        raise ValueError(f"user-invocable 须为布尔值：{name}")
    if role == "internal" and user_val is not False:
        raise ValueError(f"内部 skill 不能成为用户入口：{name}")
    if role == "public" and user_val is False:
        raise ValueError(f"公开 skill 不得设置 user-invocable: false：{name}")

    _validate_codex_policy(skill_dir, name, model_invocable=model_invocable)
    if not model_invocable:
        desc = str(fm.get("description") or "")
        if role == "public":
            if not any(token in desc for token in ("仅用户显式", "仅在用户显式", "仅限用户", "禁止自然语言")):
                raise ValueError(
                    f"model_invocable=false 的公开 skill 须在 description 声明显式调用守卫（防 Antigravity 等宿主隐式触发）：{name}"
                )
        elif role == "internal":
            if not any(token in desc for token in ("仅父流程读取", "禁止模型自动触发", "禁止自然语言")):
                raise ValueError(
                    f"internal skill 须在 description 声明内部读取与禁止自动触发守卫：{name}"
                )
    return fm, body


def _trigger_label(role: str, model_invocable: bool) -> str:
    if role == "internal":
        return "仅父流程读取"
    return "自然语言 / `/` 入口" if model_invocable else "仅显式 `/` 入口"


def render_registry(root=ROOT):
    registry = json.loads((root / "skills/registry.json").read_text(encoding="utf-8"))
    files = {p.parent.name: p for p in (root / "skills").glob("*/SKILL.md")}
    if set(files) != set(registry["skills"]):
        raise ValueError("registry 与 canonical skills 清单不一致")
    lines = [START, "", "|skill|角色|触发方式|", "|---|---|---|"]
    bodies: dict[str, str] = {}
    for name, entry in registry["skills"].items():
        role = entry.get("role")
        model_invocable = entry.get("model_invocable")
        _, body = validate_skill_entry(
            files[name].parent, name, role=role, model_invocable=model_invocable
        )
        bodies[name] = body
        lines.append(
            f"|`{name}`|{'用户入口' if role == 'public' else '内部正文流程'}|{_trigger_label(role, model_invocable)}|"
        )
    lines.extend(["", "|父流程|子流程（直接读取 canonical 正文）|", "|---|---|"])
    for edge in registry["calls"]:
        parent, child = edge["parent"], edge["child"]
        if parent not in files or child not in files or child not in bodies[parent]:
            raise ValueError(f"调用边无正文依据：{parent} -> {child}")
        lines.append(f"|`{parent}`|`{child}`|")
    lines.extend(["", END])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    path = ROOT / "docs/usage.md"
    text = path.read_text(encoding="utf-8")
    before, tail = text.split(START, 1)
    _, after = tail.split(END, 1)
    expected = before + render_registry() + after
    if args.write:
        from repo_persistence.markdown import atomic_write_text

        try:
            atomic_write_text(path, expected)
        except (OSError, ValueError) as error:
            parser.exit(1, f"注册表写入失败：{error}\n")
    elif text != expected:
        parser.exit(1, "skill 注册表文档过时；运行 skill_registry.py --write\n")


if __name__ == "__main__":
    run(main)
