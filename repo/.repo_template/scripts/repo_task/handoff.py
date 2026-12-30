"""唯一 handoff 结构契约；提交、依赖与集成入口复用（支持 standard / direct 双交付通道）。"""
import re

from . import context as ctx
from .context import TaskDataError

COMMON_HANDOFF_TYPES = {
    "tid": str,
    "status": str,
    "delivery_mode": str,
    "base_sha": str,
    "tests": str,
    "blackbox": str,
    "review": str,
    "follow_up_tasks": list,
    "findings": list,
}

STANDARD_EXTRA_TYPES = {
    "attempt": int,
    "execution_id": str,
    "branch": str,
    "spec_source_sha": str,
    "review_scope": str,
}

OPTIONAL_TYPES = {
    "legacy_impl_sha": str,
    "evidence": dict,
}

# 向后供静态检查读取公共契约字段字典
HANDOFF_TYPES = {**COMMON_HANDOFF_TYPES, **STANDARD_EXTRA_TYPES}


def _check_typed_fields(value: dict, schema: dict[str, type], *, source: str) -> None:
    for key, expected in schema.items():
        if key not in value:
            raise TaskDataError(f"{source}: handoff 缺必填字段 {key}")
        item = value[key]
        if not isinstance(item, expected) or (expected is int and isinstance(item, bool)):
            raise TaskDataError(f"{source}: handoff 字段 {key} 类型或值非法")
        if expected is str and not item.strip():
            raise TaskDataError(f"{source}: handoff 字段 {key} 不能为空")


def validate_evidence_path(path: str) -> None:
    parts = path.split("/")
    if (
        not path.strip() or any(part in {"", ".", ".."} for part in parts)
        or parts[0] == ".scratch" or re.search(r"[`\\\x00-\x1f]|^[A-Za-z]:", path)
    ):
        raise TaskDataError(f"证据须为当前任务证据目录内的相对文件路径：{path!r}")


def validate_handoff(value, *, source: str) -> None:
    if not isinstance(value, dict):
        raise TaskDataError(f"{source}: handoff 非 JSON 对象")
    _check_typed_fields(value, COMMON_HANDOFF_TYPES, source=source)

    if not ctx.TID_RE.fullmatch(value["tid"]):
        raise TaskDataError(f"{source}: handoff tid 非法：{value['tid']!r}（须四位 t0001~t9999）")
    if value["status"] != "done":
        raise TaskDataError(
            f"{source}: handoff status 必须为 done（实际 status={value['status']!r}）"
        )

    mode = value["delivery_mode"]
    if mode == "standard":
        _check_typed_fields(value, STANDARD_EXTRA_TYPES, source=source)
        if value["attempt"] <= 0:
            raise TaskDataError(
                f"{source}: handoff attempt 必须为正整数（实际 attempt={value['attempt']!r}）"
            )
        allowed_keys = set(COMMON_HANDOFF_TYPES) | set(STANDARD_EXTRA_TYPES) | set(OPTIONAL_TYPES)
    elif mode == "direct":
        forbidden = [k for k in STANDARD_EXTRA_TYPES if k in value]
        if forbidden:
            raise TaskDataError(
                f"{source}: direct 模式 handoff 不得包含 standard 专属字段：{', '.join(forbidden)}"
            )
        allowed_keys = set(COMMON_HANDOFF_TYPES) | set(OPTIONAL_TYPES)
    else:
        raise TaskDataError(
            f"{source}: handoff delivery_mode 非法（{mode!r}；须为 'standard' 或 'direct'）"
        )

    unknown = sorted(set(value) - allowed_keys)
    if unknown:
        raise TaskDataError(f"{source}: handoff 包含未知字段：{', '.join(unknown)}")

    for key, expected in OPTIONAL_TYPES.items():
        if key in value:
            item = value[key]
            if not isinstance(item, expected) or (expected is str and not item.strip()):
                raise TaskDataError(f"{source}: handoff 可选字段 {key} 类型或值非法")

    for path, digest in value.get("evidence", {}).items():
        validate_evidence_path(path)
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise TaskDataError(f"{source}: 证据 {path!r} 的 SHA-256 非法")

    for key, pat in (("follow_up_tasks", ctx.TID_RE), ("findings", ctx.DID_RE)):
        for item in value[key]:
            if not isinstance(item, str) or not pat.fullmatch(item):
                raise TaskDataError(f"{source}: handoff {key} 包含非法四位条目：{item!r}")
