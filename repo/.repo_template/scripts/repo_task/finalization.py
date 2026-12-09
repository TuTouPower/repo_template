"""Mechanical closure checks for specs and formal spike evidence."""

import re

from . import context as ctx
from .documents import (
    _visible_markdown_lines,
    _strip_inline_code,
    parse_front_matter,
    parse_front_matter_text,
)
from .spikes import SpikeMetadataError, validate_spike_metadata
from .specs import SpecError, active_specs


def _prose(text):
    return "\n".join(_visible_markdown_lines(re.sub(r"<!--.*?-->", "", text, flags=re.S)))


_CANONICAL_NUM_RE = r"(?:000[1-9]|00[1-9][0-9]|0[1-9][0-9]{2}|[1-9][0-9]{3})"


def _references(text, prefix):
    # Inline bare IDs and docs links are references; executable inline snippets
    # and fenced examples are not. IDs use canonical 4-digit range (0001~9999).
    text = _prose(text)
    def inline(match):
        content = match.group(1).strip()
        if re.fullmatch(rf"{prefix}{_CANONICAL_NUM_RE}", content) or content.startswith("docs/"):
            return content
        return ""
    text = re.sub(r"`([^`\n]+)`", inline, text)
    identifiers = set(re.findall(rf"(?<![a-zA-Z0-9_]){prefix}{_CANONICAL_NUM_RE}(?![a-zA-Z0-9_])", text))
    directory = "findings" if prefix == "d" else "spikes"
    identifiers.update(re.findall(rf"docs/{directory}/({prefix}{_CANONICAL_NUM_RE})_[a-z0-9_]+", text))
    return identifiers


def validate_spike(root, directory):
    report = directory / "report.md"
    if not report.is_file():
        raise ValueError(f"正式 spike 缺 report.md：{directory.name}")
    text = report.read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise ctx.TaskDataError(f"正式 spike 报告必须以 YAML front matter (---) 开头：{report.as_posix()}")
    try:
        fm, prose_text = parse_front_matter_text(text, source=report.as_posix())
        validate_spike_metadata(fm)
    except SpikeMetadataError as err:
        raise ctx.TaskDataError(f"spike 元数据非法：{err}") from err
    prose = _prose(prose_text)
    if ctx.TEMPLATE_PLACEHOLDER_RE.search(_strip_inline_code(prose)):
        raise ValueError(f"spike report 仍有占位符：{directory.name}")
    findings = _references(prose_text, "d")
    if not findings or any(not list((root / "docs/findings").glob(f"{did}_*.md")) for did in findings):
        raise ValueError(f"spike 结论须关联现存 findings：{directory.name}")
    if not re.search(r"(?m)^ {0,3}##[ \t]+结论[ \t]*$", prose) or not re.search(
        r"(?m)^ {0,3}[-*+][ \t]+决定[ \t]*[:：][ \t]*[是否](?:[ \t]*$|[ \t，。,;；（(])", prose
    ):
        raise ValueError(f"spike 缺结论或采纳决定：{directory.name}")
    if not re.search(rf"后续 task[ \t]*[:：][ \t]*`?t{_CANONICAL_NUM_RE}(?![0-9])", prose) and not re.search(r"无需后续理由[ \t]*[:：][ \t]*\S+", prose):
        raise ValueError(f"spike 须有后续 tid 或无需后续理由：{directory.name}")


def _resolve_and_validate_spike(root, sid, visited=None):
    if visited is None:
        visited = []
    if sid in visited:
        chain = " -> ".join(visited + [sid])
        raise ValueError(f"正式 spike 替代链存在循环引用：{chain}")
    visited.append(sid)

    directories = [path for path in (root / "docs/spikes").glob(f"{sid}_*") if path.is_dir()]
    if len(directories) != 1:
        raise ValueError(f"正式 spike 引用缺失或重复：{sid}")
    spike_dir = directories[0]
    report = spike_dir / "report.md"
    if not report.is_file():
        raise ValueError(f"正式 spike 缺 report.md：{spike_dir.name}")

    try:
        fm, _ = parse_front_matter(report)
        validate_spike_metadata(fm, expected_sid=sid)
    except (ctx.TaskDataError, SpikeMetadataError) as err:
        raise ValueError(f"正式 spike {sid} 元数据校验失败：{err}") from err

    status = fm.get("status")
    if status == "active":
        raise ValueError(f"正式 spike 尚未完成（status 为 active）：{sid}")
    elif status == "completed":
        try:
            validate_spike(root, spike_dir)
        except (ValueError, ctx.TaskDataError) as err:
            raise ValueError(f"正式 spike {sid} 证据校验未通过：{err}") from err
        return spike_dir
    elif status == "superseded":
        successor_sid = fm.get("superseded_by")
        if not successor_sid:
            raise ValueError(f"正式 spike {sid} 已被替代但未指定后继 superseded_by")
        return _resolve_and_validate_spike(root, successor_sid, visited)
    else:
        raise ValueError(f"正式 spike {sid} 状态非法：{status!r}")


def check_finalization(root, tid, task_dir):
    try:
        specs = active_specs(root)
    except SpecError as error:
        raise ValueError(f"spec front matter 校验失败：{error}") from error
    included = any(tid in spec["tasks"] for spec in specs)
    note_text = (task_dir / ctx.PROGRESS_FILE).read_text(encoding="utf-8")
    if not included and not re.search(r"(?m)^- specs_index: not_applicable: \S.+$", note_text):
        candidates = "\n".join(f"- {spec['path']} tasks={spec['tasks']}" for spec in specs) or "- （无 active spec）"
        raise ValueError(
            f"当前 task 未进入任何 active spec 的 tasks；候选 spec：\n{candidates}\n"
            f"无长期 spec 变更时在 {ctx.PROGRESS_FILE} 写 - specs_index: not_applicable: 原因"
        )
    combined = note_text + "\n" + (task_dir / "task.md").read_text(encoding="utf-8")
    for sid in _references(combined, "s"):
        _resolve_and_validate_spike(root, sid)
