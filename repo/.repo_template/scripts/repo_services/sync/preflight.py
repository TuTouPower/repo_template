"""status/plan/apply 共用只读同步计划与全部数据阻断判定。"""

from dataclasses import dataclass
from pathlib import Path

from repo_services.specs import validate_specs

from . import context as ctx
from .agents_merge import agents_preflight_blockers
from .migrations import MIGRATIONS
from .skills_links import unmanaged_template_skills
from .v4_cleanup_migration import (
    registered_worktrees,
    unmerged_task_branches,
    validate_current_entities,
    validate_findings_and_spikes,
)


@dataclass(frozen=True)
class SyncPlan:
    migrations: tuple[tuple[str, tuple[str, ...]], ...]
    blockers: tuple[str, ...]
    roots: tuple[str, ...]
    state_roots: tuple[str, ...]

    @property
    def error(self) -> str | None:
        if not self.blockers:
            return None
        return (
            "数据阻断项（尚未写盘）：\n- "
            + "\n- ".join(self.blockers)
            + "\n修复方案：核对并修复以上数据，单独批准并提交修复后，再运行 plan / apply。"
        )

    @property
    def migration_kinds(self) -> tuple[str, ...]:
        return tuple(kind for kind, _ in self.migrations)


def _transaction_roots(paths: list[str]) -> tuple[str, ...]:
    roots: list[str] = []
    for path in sorted(set(paths), key=lambda value: (value.count("/"), value)):
        if not any(path == root or path.startswith(root + "/") for root in roots):
            roots.append(path)
    return tuple(roots)


def build_sync_plan(src: Path, sync: ctx.SyncContext) -> SyncPlan:
    migrations: list[tuple[str, tuple[str, ...]]] = []
    blockers: list[str] = []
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

    blockers.extend(agents_preflight_blockers(src, sync))

    selected = []
    for migration in MIGRATIONS:
        try:
            findings = migration.findings(sync)
        except (ctx.SyncError, ctx.TaskDataError, OSError, ValueError) as error:
            blockers.append(f"{migration.kind}: {error}")
            continue
        try:
            migration_blockers = migration.blockers(sync)
        except (ctx.SyncError, ctx.TaskDataError, OSError, ValueError) as error:
            migration_blockers = [str(error)]
        if findings:
            migrations.append((migration.kind, tuple(findings)))
            selected.append(migration)
        blockers.extend(f"{migration.kind}: {item}" for item in migration_blockers if item)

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

    roots = _transaction_roots(
        [*ctx.SYNC_BASE_ROOTS, *(root for migration in selected for root in migration.roots)]
    )
    state_roots = tuple(sorted({
        sync.state_path.name,
        *(root for migration in selected for root in migration.state_roots(sync)),
    }))
    return SyncPlan(
        migrations=tuple(migrations),
        blockers=tuple(blockers),
        roots=roots,
        state_roots=state_roots,
    )
