"""repo_services.spikes - Spike entity metadata schema and resolution helpers."""

import re
from pathlib import Path

from repo_persistence import context as repo_ctx
from repo_persistence.context import TaskDataError
from repo_persistence.markdown import parse_front_matter_text, parse_front_matter

_CANONICAL_SPIKE_NUM = r"(?:000[1-9]|00[1-9][0-9]|0[1-9][0-9]{2}|[1-9][0-9]{3})"
SPIKE_SID_RE = re.compile(rf"^s{_CANONICAL_SPIKE_NUM}$")
SLUG_RE = re.compile(r"^[a-z0-9]+(_[a-z0-9]+)*$")
# 与 _id_scan._CANONICAL_NUMBER 同一规则：严格四位定长 0001~9999（0000 占位符拒绝）。
ENTRY_DIR_RE = re.compile(rf"^s({_CANONICAL_SPIKE_NUM})_[a-z0-9_]+$")
VALID_STATUSES = frozenset({"active", "completed", "superseded"})
ALLOWED_FRONT_MATTER_KEYS = frozenset({
    "sid", "slug", "status", "created_at", "created_at_source",
    "superseded_by", "reason",
})


class SpikeMetadataError(TaskDataError, ValueError):
    """Spike front matter schema or state error."""


def _canonical_sid(sid: str) -> int:
    """规范四位编号校验：仅接受 s0001~s9999，拒绝 s0000、三位及五位及以上。"""
    if not SPIKE_SID_RE.match(sid):
        raise SpikeMetadataError(f"spike sid 格式非法：{sid!r}（期望四位 s0001~s9999）")
    try:
        number = int(sid[1:])
    except ValueError as error:
        raise SpikeMetadataError(f"spike sid 格式非法：{sid!r}") from error
    if number < 1 or number > 9999 or sid != f"s{number:04d}":
        raise SpikeMetadataError(
            f"spike sid 须为规范四位编号（s0001~s9999）：收到 {sid!r}"
        )
    return number


def _assert_no_symlink(repo_root: Path, path: Path) -> None:
    """repo_task 内置软链边界检查（避免依赖 _id_scan 造成循环导入）。"""
    import os

    root = Path(os.path.abspath(repo_root))
    absolute = Path(os.path.abspath(path))
    try:
        rel = absolute.relative_to(root)
    except ValueError as error:
        raise SpikeMetadataError(f"目标路径越出仓库边界：{path}") from error
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise SpikeMetadataError(f"拒绝向软链路径写入：{current}")


def validate_spike_metadata(
    fm: dict,
    *,
    expected_sid: str | None = None,
    expected_slug: str | None = None,
) -> None:
    if not isinstance(fm, dict):
        raise SpikeMetadataError(f"spike front matter 必须为 dict，收到 {type(fm).__name__}")

    for key, val in fm.items():
        if not isinstance(key, str):
            raise SpikeMetadataError(f"spike front matter 键必须为 str：{key!r}")
        if not isinstance(val, str):
            raise SpikeMetadataError(
                f"spike front matter 字段 {key!r} 类型非法：期望 str，收到 {type(val).__name__}"
            )

    unknown_keys = set(fm) - ALLOWED_FRONT_MATTER_KEYS
    if unknown_keys:
        raise SpikeMetadataError(
            f"spike front matter 包含未知字段：{', '.join(sorted(unknown_keys))}"
        )

    for k in (
        "sid", "slug", "status", "created_at", "created_at_source",
        "superseded_by", "reason",
    ):
        v = fm.get(k)
        if v is not None and ("\n" in v or "\r" in v):
            raise SpikeMetadataError(f"spike {k} 严禁包含换行符：{v!r}")

    created_at = fm.get("created_at")
    if created_at:
        try:
            repo_ctx.validate_created_at(created_at)
        except ValueError as error:
            raise SpikeMetadataError(str(error)) from error
    created_source = fm.get("created_at_source")
    if created_source is not None and created_source not in repo_ctx.CREATED_AT_SOURCES:
        raise SpikeMetadataError(
            f"spike created_at_source 非法：{created_source!r}"
            f"（期望 {sorted(repo_ctx.CREATED_AT_SOURCES)}）"
        )

    sid = fm.get("sid")
    if not sid or not sid.strip():
        raise SpikeMetadataError("spike sid 不能为空")
    _canonical_sid(sid)
    if expected_sid is not None:
        _canonical_sid(expected_sid)
        if sid != expected_sid:
            raise SpikeMetadataError(f"spike sid 与预期不符：{sid} != {expected_sid}")

    slug = fm.get("slug")
    if not slug or not slug.strip():
        raise SpikeMetadataError("spike slug 不能为空")
    if not SLUG_RE.match(slug):
        raise SpikeMetadataError(f"spike slug 格式非法：{slug!r}（期望 snake_case）")
    if expected_slug is not None and slug != expected_slug:
        raise SpikeMetadataError(f"spike slug 与预期不符：{slug} != {expected_slug}")

    status = fm.get("status")
    if not status or not status.strip():
        raise SpikeMetadataError("spike status 不能为空")
    if status not in VALID_STATUSES:
        raise SpikeMetadataError(
            f"spike status 非法：{status!r}（必须是 active/completed/superseded）"
        )

    if status in ("active", "completed"):
        if fm.get("superseded_by"):
            raise SpikeMetadataError(f"status 为 {status} 时不得填写 superseded_by")
        if fm.get("reason"):
            raise SpikeMetadataError(f"status 为 {status} 时不得填写 reason")
    elif status == "superseded":
        succ = fm.get("superseded_by")
        if not succ or not succ.strip():
            raise SpikeMetadataError(
                f"status 为 superseded 时必须提供合法的 superseded_by（收到 {succ!r}）"
            )
        _canonical_sid(succ)
        reason = fm.get("reason")
        if not reason or not reason.strip():
            raise SpikeMetadataError("status 为 superseded 时 reason 不能为空")


def find_spike_dir(repo_root: Path, sid: str) -> Path:
    spikes_dir = repo_root / "docs/spikes"
    if spikes_dir.is_symlink():
        raise SpikeMetadataError(f"拒绝经软链目录定位 spike：{spikes_dir}")
    if not spikes_dir.is_dir():
        raise SpikeMetadataError("缺目录 docs/spikes")
    _assert_no_symlink(repo_root, spikes_dir)
    target_number = _canonical_sid(sid)
    matches = [
        p
        for p in spikes_dir.iterdir()
        if not p.is_symlink()
        and p.is_dir()
        and (match := ENTRY_DIR_RE.match(p.name))
        and int(match.group(1)) == target_number
        and p.name.startswith(f"{sid}_")
    ]
    if not matches:
        raise SpikeMetadataError(f"未找到 spike：{sid}")
    if len(matches) > 1:
        raise SpikeMetadataError(
            f"spike {sid} 匹配到多个目录：{', '.join(p.name for p in sorted(matches, key=lambda x: x.name))}"
        )
    found = matches[0]
    _assert_no_symlink(repo_root, found)
    return found


def spike_dir_slug(spike_dir: Path) -> str:
    """从规范 spike 目录名提取 slug；非法目录名拒绝，防止文件身份与目录分叉。"""
    if not ENTRY_DIR_RE.match(spike_dir.name):
        raise SpikeMetadataError(f"spike 目录名不符合规范 sNNNN_slug：{spike_dir.name}")
    return spike_dir.name.split("_", 1)[1]


def load_validated_spike(repo_root: Path, sid: str) -> tuple[Path, Path, dict, str]:
    """定位 spike 目录、校验软链边界、读取 report.md 并核验 sid/slug 元数据（单一入口校验）。"""
    _canonical_sid(sid)
    spike_dir = find_spike_dir(repo_root, sid)
    _assert_no_symlink(repo_root, spike_dir)
    report = spike_dir / "report.md"
    if report.is_symlink() or not report.is_file():
        rel = report.relative_to(repo_root).as_posix()
        raise FileNotFoundError(f"缺 {rel}")
    _assert_no_symlink(repo_root, report)
    fm, body = parse_front_matter(report)
    validate_spike_metadata(fm, expected_sid=sid, expected_slug=spike_dir_slug(spike_dir))
    return spike_dir, report, fm, body
