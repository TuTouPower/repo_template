"""声明式同步迁移目录：每项显式声明根路径、预览、阻断与执行动作。"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from .context import SyncContext, SyncError
from repo_domain.errors import TaskDataError
from .hooks import migrate_retired_hooks, retired_hooks_status
from .reviews_migration import migrate_reviews, reviews_migration_status
from .state import legacy_state_blockers, legacy_state_roots, legacy_state_status, migrate_legacy_state
from .v4_cleanup_migration import migrate_v4, v4_migration_status, v4_state_roots


@dataclass(frozen=True)
class Migration:
    kind: str
    roots: tuple[str, ...]
    findings: Callable[[SyncContext], list[str]]
    blockers: Callable[[SyncContext], list[str]]
    execute: Callable[[SyncContext], list[str]]
    state_roots: Callable[[SyncContext], tuple[str, ...]]


def _no_state_roots(sync: SyncContext) -> tuple[str, ...]:
    return ()


def _no_blockers(sync: SyncContext) -> list[str]:
    return []


def reviews_blockers(sync: SyncContext) -> list[str]:
    try:
        migrate_reviews(sync, write=False)
    except (SyncError, TaskDataError, ValueError, OSError) as error:
        return [str(error)]
    return []


MIGRATIONS = (
    Migration(
        kind="legacy-state",
        roots=(".agents/skills",),
        findings=legacy_state_status,
        blockers=legacy_state_blockers,
        execute=partial(migrate_legacy_state, write=True),
        state_roots=legacy_state_roots,
    ),
    Migration(
        kind="v4-cleanup",
        roots=(".repo_template/entity_schema.json", ".claude", "docs/specs", "docs/tasks"),
        findings=v4_migration_status,
        blockers=_no_blockers,
        execute=partial(migrate_v4, write=True),
        state_roots=v4_state_roots,
    ),
    Migration(
        kind="reviews",
        roots=("docs/reviews", "docs/archive/reviews"),
        findings=reviews_migration_status,
        blockers=reviews_blockers,
        execute=partial(migrate_reviews, write=True),
        state_roots=_no_state_roots,
    ),
    Migration(
        kind="retired-hooks",
        roots=(".claude/hooks", ".claude/settings.json"),
        findings=retired_hooks_status,
        blockers=_no_blockers,
        execute=migrate_retired_hooks,
        state_roots=_no_state_roots,
    ),
)
