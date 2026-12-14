"""status/plan/apply 共用只读迁移与数据预检。"""

from dataclasses import dataclass
from pathlib import Path

from repo_task.specs import validate_specs

from . import context as ctx
from .migrations import MIGRATIONS
from .skills_links import unmanaged_template_skills
from .v4_cleanup_migration import (
    registered_worktrees,
    unmerged_task_branches,
    validate_current_entities,
    validate_findings_and_spikes,
)


@dataclass(frozen=True)
class SyncPreflight:
    migrations: tuple[tuple[str, tuple[str, ...]], ...]
    error: str | None = None
    entity_plan: object | None = None


def sync_preflight(src: Path, sync: ctx.SyncContext) -> SyncPreflight:
    migrations = []
    blockers = []
    try:
        worktrees = registered_worktrees(sync)
    except ctx.SyncError as error:
        blockers.append(f"worktree: {error}")
    else:
        if worktrees:
            blockers.append("仍有已登记 worktree；先收尾：" + "、".join(worktrees))

    try:
        unmerged = unmerged_task_branches(sync)
    except ctx.SyncError as error:
        blockers.append(f"branch: {error}")
    else:
        if unmerged:
            blockers.append("仍有未合入的 task 分支；先完成 integrate 或清理：" + "、".join(unmerged))

    if sync.skills_src.is_symlink():
        blockers.append(
            ".repo_template/skills 为软链目录，拒绝硬同步（防止越界或误删）"
        )
    else:
        unknown_skills = unmanaged_template_skills(src, sync)
        if unknown_skills:
            blockers.append(
                ".repo_template/skills/ 含非模板未知目录："
                + "、".join(unknown_skills)
                + "；.repo_template/ 为模板单向硬同步镜像，直接 apply 会将其整目录删除。"
                "若为消费仓自有业务 skill，请先迁出为 .agents/skills/<name>/ 真实目录"
                "（同步器原生保留），并清理对应的 .agents/skills/<name> 旧软链及"
                " .repo_template/skills/registry.json 自定义条目后再同步"
            )

    for migration in MIGRATIONS:
        try:
            findings = migration.findings(sync, src)
        except (ctx.SyncError, ctx.TaskDataError, OSError, ValueError) as error:
            blockers.append(f"{migration.kind}: {error}")
            continue
        if findings:
            migrations.append((migration.kind, tuple(findings)))
            blockers.extend(f"{migration.kind}: {item}" for item in migration.blockers(sync, src))

    migration_kinds = {kind for kind, _ in migrations}
    spec_errors = validate_specs(sync.consumer)
    if "v4-cleanup" in migration_kinds:
        spec_errors = [
            item for item in spec_errors
            if not item.endswith("front matter 只允许 slug/status 两个键，多余字段：tasks")
        ]
    blockers.extend(
        "docs/specs front matter 契约违规：" + item
        for item in spec_errors
    )

    if not blockers:
        try:
            if "v4-cleanup" in migration_kinds:
                validate_findings_and_spikes(sync)
            else:
                validate_current_entities(sync)
        except (ctx.SyncError, ctx.TaskDataError, OSError, ValueError) as error:
            blockers.append(f"entities: {error}")

    if blockers:
        return SyncPreflight(
            tuple(migrations),
            "数据阻断项（尚未写盘）：\n- "
            + "\n- ".join(blockers)
            + "\n修复方案：核对并修复以上数据，单独批准并提交修复后，再运行 plan / apply。",
            None,
        )
    return SyncPreflight(tuple(migrations), entity_plan=None)
