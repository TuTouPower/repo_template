"""同步期实体 created_at 回填迁移（只在同步事务内运行，运行期保持零兼容）。

`created_at` 由创建命令写入一次，此后不改。存量实体按**实体身份**（t/p/d/s 编号）
从 Git 历史回填：取该身份任一历史路径首次加入提交的作者时间，写
`created_at_source: git-backfill`；旧总账拆出的实体取总账首次加入时间，写
`ledger-backfill`；完全没有历史的未提交实体才回退文件 mtime，写 `fs-mtime`。

只读解析与计数用于 status/plan；apply 才写盘，幂等跳过已有字段，损坏 front matter
立即阻断。Git 查询失败不降级为 mtime，避免把错误时间固化。
"""

import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from repo_task import context as repo_ctx
from repo_task.documents import atomic_write_text, parse_front_matter_text
from repo_task.entity_schema import current_schema
from _id_scan import canonical_entry_id, parse_entry_dir_name, parse_entry_file_name

from . import context as ctx
from .common import _git
from .entity_storage_migration import entity_storage_migration_status

KIND_ORDER = ("task", "finding", "spike")
_ID_PATTERNS = {
    "task": ("t", re.compile(r"^docs/(?:archive/)?tasks/(t[0-9]+)_")),
    "pending": ("p", re.compile(r"^docs/(?:archive/)?pending/(?:(?:todo|parked)/)?(p[0-9]+)_")),
    "finding": ("d", re.compile(r"^docs/(?:archive/)?findings/(d[0-9]+)_")),
    "spike": ("s", re.compile(r"^docs/(?:archive/)?spikes/(s[0-9]+)_")),
}
_LEDGERS = {"finding": "docs/findings.md", "pending": "docs/pending.md"}


@dataclass(frozen=True)
class Backfill:
    kind: str
    path: Path
    content: str


def _entity_storage_converged(sync: ctx.SyncContext) -> bool:
    """schema 与实体布局均收敛；未收敛时回填交由前序 entity-storage 迁移先完成。

    显式丢弃调用方注入的 entity_plan：apply 传入的是迁移前计划，复用会把已完成
    的引用更新误报成待办。
    """
    try:
        if not current_schema(sync.consumer):
            return False
        fresh = replace(sync, entity_plan=None)
        return not entity_storage_migration_status(fresh)
    except (ctx.SyncError, OSError, ValueError):
        return False


def _earlier(current: str | None, candidate: str) -> str:
    if current is None:
        return candidate
    try:
        return min(current, candidate, key=datetime.fromisoformat)
    except ValueError:
        return current


def _git_added_index(
    sync: ctx.SyncContext,
) -> tuple[dict[str, str], dict[str, str]]:
    """返回 (身份 → 首次加入时间, 类别 → 旧总账首次加入时间)。

    一次 git log 覆盖全部实体目录；按身份归并历史路径，rename / 搬迁 / 改号前的
    提交都能归到同一实体。Git 故障直接阻断，不伪造 mtime。
    """
    result = _git(
        sync.consumer,
        "log", "--diff-filter=A", "--name-only", "--format=%x00%aI",
        "--",
        "docs/tasks", "docs/archive/tasks",
        "docs/pending", "docs/archive/pending", "docs/pending.md",
        "docs/findings", "docs/findings.md",
        "docs/spikes", "docs/archive/spikes",
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-300:]
        raise ctx.SyncError(
            f"无法读取 Git 创建时间历史（{detail or 'git log 失败'}）；"
            "拒绝用文件 mtime 伪造 created_at"
        )
    stamps: dict[str, str] = {}
    ledgers: dict[str, str] = {}
    current = ""
    for raw in result.stdout.splitlines():
        if raw.startswith("\x00"):
            current = raw[1:].strip()
            continue
        rel = raw.strip()
        if not rel or not current:
            continue
        if repo_ctx.CREATED_AT_RE.match(current):
            for _kind, (prefix, pattern) in _ID_PATTERNS.items():
                match = pattern.match(rel)
                if match:
                    raw_id = match.group(1)
                    num = int(raw_id[1:])
                    if 1 <= num <= 9999:
                        norm_id = f"{prefix}{num:04d}"
                        stamps[norm_id] = _earlier(stamps.get(norm_id), current)
            for lkind, ledger in _LEDGERS.items():
                if rel == ledger:
                    ledgers[lkind] = _earlier(ledgers.get(lkind), current)
    return stamps, ledgers


def _renumbered_ids(sync: ctx.SyncContext) -> dict[str, str]:
    """最终编号 → 原编号；apply 使用预检计划，单独调用时按当前布局重建。"""
    plan = getattr(sync, "entity_plan", None)
    if plan is None:
        try:
            from .entity_storage_migration import build_migration_plan

            plan = build_migration_plan(sync=sync)
        except (ctx.SyncError, ValueError, OSError):
            return {}
    mapping: dict[str, str] = {}
    for finding in getattr(plan, "findings", []):
        parsed = re.fullmatch(r"d([0-9]+)", str(getattr(finding, "orig_id", "") or ""))
        if parsed is not None:
            orig = canonical_entry_id("d", int(parsed.group(1)))
            if finding.final_id != orig:
                mapping[finding.final_id] = orig
    for pending in getattr(plan, "pendings", []):
        if getattr(pending, "final_tid", ""):
            orig_p = getattr(pending, "orig_pid_4d", "")
            if not orig_p:
                raw_orig = str(getattr(pending, "orig_pid", "") or "")
                parsed_p = re.fullmatch(r"p([0-9]+)", raw_orig)
                orig_p = canonical_entry_id("p", int(parsed_p.group(1))) if parsed_p is not None else raw_orig
            if orig_p:
                mapping[pending.final_tid] = orig_p
    for spike in getattr(plan, "spikes", []):
        parsed = re.match(r"^s([0-9]+)_", Path(spike.source_rel).name)
        if parsed is not None:
            orig = canonical_entry_id("s", int(parsed.group(1)))
            if spike.final_id != orig:
                mapping[spike.final_id] = orig
    return mapping


def _ledger_entities(sync: ctx.SyncContext) -> dict[str, str]:
    """预检计划里来自旧总账、需要按总账时间回填的最终编号 -> 原总账类别。"""
    plan = getattr(sync, "entity_plan", None)
    if plan is None:
        return {}
    kinds: dict[str, str] = {}
    for finding in getattr(plan, "findings", []):
        if finding.from_ledger:
            kinds[finding.final_id] = "finding"
    for pending in getattr(plan, "pendings", []):
        if pending.from_ledger and getattr(pending, "final_tid", ""):
            kinds[pending.final_tid] = "pending"
    return kinds


def _mtime_iso(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, repo_ctx.TZ_CN).isoformat(
        timespec="seconds"
    )


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _set_fields(text: str, fields: dict[str, str]) -> str:
    """在既有 front matter 原位替换或追加字段，正文逐字节保留。"""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ctx.SyncError("实体文件缺少 front matter；拒绝回填")
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            end = index
            break
    if end is None:
        raise ctx.SyncError("实体 front matter 未闭合；拒绝回填")
    for key, value in fields.items():
        replacement = f"{key}: {_quote(value)}"
        for index in range(1, end):
            if lines[index].split(":", 1)[0].strip() == key:
                lines[index] = replacement
                break
        else:
            lines.insert(end, replacement)
            end += 1
    return "\n".join(lines)


def _finding_without_front_matter(body: str, fields: dict[str, str]) -> str:
    head = "---\n" + "\n".join(
        f"{key}: {_quote(value)}" for key, value in fields.items()
    ) + "\n---\n\n"
    return head + body.lstrip("\n")


def _timestamp(
    entity_id: str | None,
    kind: str,
    path: Path,
    *,
    stamps: dict[str, str],
    ledgers: dict[str, str],
    renumbered: dict[str, str],
    ledger_ids: dict[str, str],
) -> tuple[str, str]:
    for candidate in (entity_id, renumbered.get(entity_id or "")):
        if candidate and candidate in stamps:
            return stamps[candidate], "git-backfill"
    ledger_kind = ledger_ids.get(entity_id or "")
    if ledger_kind and ledger_kind in ledgers:
        return ledgers[ledger_kind], "ledger-backfill"
    return _mtime_iso(path), "fs-mtime"


def _backfill_item(
    kind: str,
    path: Path,
    entity_id: str | None,
    *,
    sync: ctx.SyncContext,
    stamps: dict[str, str],
    ledgers: dict[str, str],
    renumbered: dict[str, str],
    ledger_ids: dict[str, str],
) -> Backfill | None:
    rel = path.relative_to(sync.consumer).as_posix()
    text = path.read_text(encoding="utf-8")
    if kind == "finding" and not text.startswith("---"):
        assert entity_id is not None
        stamp, source = _timestamp(
            entity_id, kind, path,
            stamps=stamps, ledgers=ledgers, renumbered=renumbered, ledger_ids=ledger_ids,
        )
        parsed = parse_entry_file_name("d", path.name)
        if parsed is None:
            raise ctx.SyncError(f"非法 finding 文件名：{rel}")
        fields = {
            "did": canonical_entry_id("d", parsed[0]),
            "slug": parsed[1],
            "created_at": stamp,
            "created_at_source": source,
        }
        return Backfill(kind, path, _finding_without_front_matter(text, fields))

    fm, _body = parse_front_matter_text(text, source=rel)
    created = fm.get("created_at", "")
    source_value = fm.get("created_at_source", "")
    if source_value and source_value not in repo_ctx.CREATED_AT_SOURCES:
        raise ctx.SyncError(f"{rel}: created_at_source 非法（{source_value!r}）")
    if created:
        try:
            repo_ctx.validate_created_at(str(created))
        except ValueError as error:
            raise ctx.SyncError(f"{rel}: {error}") from error
        return None

    if kind == "finding":
        parsed = parse_entry_file_name("d", path.name)
        if parsed is None:
            raise ctx.SyncError(f"非法 finding 文件名：{rel}")
        expected = {"did": canonical_entry_id("d", parsed[0]), "slug": parsed[1]}
        for key, value in expected.items():
            declared = fm.get(key)
            if declared is not None and declared != value:
                raise ctx.SyncError(
                    f"{rel}: finding {key} 声明 {declared!r} 与文件名身份 {value!r} 不一致"
                )

    stamp, source = _timestamp(
        entity_id, kind, path,
        stamps=stamps, ledgers=ledgers, renumbered=renumbered, ledger_ids=ledger_ids,
    )
    fields = {"created_at": stamp, "created_at_source": source}
    if kind == "finding":
        fields = {"did": canonical_entry_id("d", parsed[0]), "slug": parsed[1], **fields}
    content = _set_fields(text, fields)
    try:
        check_fm, _ = parse_front_matter_text(content, source=rel)
        repo_ctx.validate_created_at(str(check_fm.get("created_at", "")))
    except (ValueError, ctx.TaskDataError) as error:
        raise ctx.SyncError(f"{rel}: 回填结果非法：{error}") from error
    return Backfill(kind, path, content)


def _entity_id(kind: str, path: Path) -> str | None:
    if kind == "task":
        parsed = parse_entry_dir_name("t", path.parent.name)
    elif kind == "spike":
        parsed = parse_entry_dir_name("s", path.parent.name)
    else:
        parsed = parse_entry_file_name("d", path.name)
    if parsed is None:
        return None
    prefix = {"task": "t", "finding": "d", "spike": "s"}[kind]
    return canonical_entry_id(prefix, parsed[0])


def _identity_files(sync: ctx.SyncContext) -> list[tuple[str, Path]]:
    consumer = sync.consumer
    items: list[tuple[str, Path]] = []
    tasks = consumer / "docs/tasks"
    if tasks.is_dir() and not tasks.is_symlink():
        for path in sorted(tasks.iterdir()):
            if path.is_symlink() or not path.is_dir():
                continue
            meta = path / "progress.md"
            if meta.is_file() and not meta.is_symlink():
                items.append(("task", meta))
    base = consumer / "docs/findings"
    if base.is_dir() and not base.is_symlink():
        for path in sorted(base.iterdir()):
            if path.is_symlink() or not path.is_file():
                continue
            if parse_entry_file_name("d", path.name) is None:
                continue
            items.append(("finding", path))
    spikes = consumer / "docs/spikes"
    if spikes.is_dir() and not spikes.is_symlink():
        for path in sorted(spikes.iterdir()):
            if path.is_symlink() or not path.is_dir():
                continue
            meta = path / "report.md"
            if meta.is_file() and not meta.is_symlink():
                items.append(("spike", meta))
    return items


def _build_plan(sync: ctx.SyncContext) -> list[Backfill] | None:
    """未收敛返回 None（前序 entity-storage 迁移先完成）；收敛后返回待回填项。"""
    if not _entity_storage_converged(sync):
        return None
    stamps, ledgers = _git_added_index(sync)
    renumbered = _renumbered_ids(sync)
    ledger_ids = _ledger_entities(sync)
    plan: list[Backfill] = []
    for kind, path in _identity_files(sync):
        entity_id = _entity_id(kind, path)
        if entity_id is None:
            continue
        item = _backfill_item(
            kind, path, entity_id,
            sync=sync, stamps=stamps, ledgers=ledgers,
            renumbered=renumbered, ledger_ids=ledger_ids,
        )
        if item is not None:
            plan.append(item)
    return plan


def _summary(plan: list[Backfill], *, verb: str) -> str:
    counts = Counter(item.kind for item in plan)
    detail = " / ".join(f"{kind} {counts[kind]}" for kind in KIND_ORDER if counts[kind])
    return f"created_at {verb}：{len(plan)} 个实体（{detail}）"


def entity_created_at_migration_status(sync: ctx.SyncContext) -> list[str]:
    """status/plan 只读入口：返回待回填摘要，零写入。"""
    plan = _build_plan(sync)
    if plan is None:
        return ["待实体存储迁移完成后回填 created_at"]
    return [_summary(plan, verb="待回填")] if plan else []


def migrate_entity_created_at(sync: ctx.SyncContext, *, write: bool = False) -> list[str]:
    plan = _build_plan(sync)
    if plan is None:
        if not write:
            return ["待实体存储迁移完成后回填 created_at"]
        raise ctx.SyncError(
            "实体存储迁移尚未收敛；先完成 entity-storage 迁移后重试 created_at 回填"
        )
    if not plan:
        return []
    if not write:
        return [_summary(plan, verb="待回填")]
    for item in plan:
        atomic_write_text(item.path, item.content)
    return [_summary(plan, verb="已回填")]
