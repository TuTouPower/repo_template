"""status/plan/apply 共用只读迁移与数据预检。"""

from dataclasses import dataclass, replace
from pathlib import Path

from repo_task.specs import validate_specs

from . import context as ctx
from .entity_storage_migration import build_migration_plan, entity_storage_migration_status
from .migrations import MIGRATIONS, _workflow_writes
from .state_root_migration import _registered_worktrees


@dataclass(frozen=True)
class SyncPreflight:
    migrations: tuple[tuple[str, tuple[str, ...]], ...]
    error: str | None = None
    entity_plan: object | None = None


def sync_preflight(src: Path, sync: ctx.SyncContext) -> SyncPreflight:
    migrations = []
    blockers = []
    try:
        worktrees = _registered_worktrees(sync)
    except ctx.SyncError as error:
        blockers.append(f"worktree: {error}")
    else:
        if worktrees:
            blockers.append("仍有已登记 worktree；先收尾：" + "、".join(worktrees))

    # 本轮统一实体计划：构建一次，供 entity-storage 的 findings / blockers 与
    # apply 的备份路径、执行复用；构建失败交回常规路径产生 BLOCKED 报告。
    entity_plan = None
    for migration in MIGRATIONS:
        try:
            if migration.kind == "entity-storage":
                wf_writes = _workflow_writes(sync, src)
                try:
                    entity_plan = build_migration_plan(
                        sync, workflow_writes=wf_writes
                    )
                except (ctx.SyncError, ctx.TaskDataError, ValueError, OSError):
                    entity_plan = None
                findings = entity_storage_migration_status(
                    sync, plan=entity_plan, workflow_writes=wf_writes
                )
            else:
                findings = migration.findings(sync, src)
        except (ctx.SyncError, ctx.TaskDataError, OSError, ValueError) as error:
            blockers.append(f"{migration.kind}: {error}")
            continue
        # entity-storage 会将 docs/archive/tasks_audit.log 直接并入 common 状态目录，提前拦截目标冲突。
        if migration.kind == "entity-storage" and (sync.consumer / "docs/archive/tasks_audit.log").is_file():
            from repo_task.context import common_state_dir
            if (common_state_dir(sync.consumer) / "tasks_audit.log").exists() or (sync.consumer / "docs/runtime/tasks_audit.log").is_file():
                blockers.append("entity-storage: tasks_audit.log 已存在；请先解决 docs/archive/tasks_audit.log 冲突")
        if findings:
            migrations.append((migration.kind, tuple(findings)))
            block_sync = replace(sync, entity_plan=entity_plan) if entity_plan is not None else sync
            blockers.extend(f"{migration.kind}: {item}" for item in migration.blockers(block_sync, src))
    # specs-layout 迁移负责补齐旧布局 front matter；之后验证正式契约（entity-storage 未收敛前兼容旧 3 位 tNNN）。
    migration_kinds = {kind for kind, _ in migrations}
    if "specs-layout" not in migration_kinds:
        blockers.extend(
            "docs/specs front matter 契约违规：" + item
            for item in validate_specs(
                sync.consumer, allow_legacy_tid=("entity-storage" in migration_kinds)
            )
        )
    if sync.legacy_state_path().exists() and (sync.consumer / ".repo_template/sync_state.json").exists():
        blockers.append("legacy-state / state-root: 两份旧 state 并存；请先核对并合并来源与 user_prompts，保留一份后再同步")
    if blockers:
        return SyncPreflight(tuple(migrations), "数据阻断项（尚未写盘）：\n- " + "\n- ".join(blockers)
                             + "\n修复方案：核对并修复以上数据，单独批准并提交修复后，再运行 plan / apply。", entity_plan)
    return SyncPreflight(tuple(migrations), entity_plan=entity_plan)
