"""声明式迁移目录（v4 精简版）：只保留现役迁移与常态维护迁移。"""

from dataclasses import dataclass
from pathlib import Path

from . import context as ctx
from .hooks import migrate_retired_hooks, retired_hooks_status
from .reviews_migration import migrate_reviews, reviews_migration_status
from .v4_cleanup_migration import migrate_v4, v4_migration_status, v4_state_roots


@dataclass(frozen=True)
class Migration:
    kind: str
    ROOTS: tuple[str, ...]
    STATE_ROOTS: tuple[str, ...] = ()

    def state_roots(self, sync: ctx.SyncContext) -> tuple[str, ...]:
        if self.kind == "v4-cleanup":
            return tuple(sorted({*self.STATE_ROOTS, *v4_state_roots(sync)}))
        return self.STATE_ROOTS

    def findings(self, sync: ctx.SyncContext, src: Path) -> list[str]:
        return _FINDINGS[self.kind](sync=sync)

    def blockers(self, sync: ctx.SyncContext, src: Path) -> list[str]:
        try:
            self._run(sync, src, write=False)
        except (ctx.SyncError, ctx.TaskDataError, ValueError, OSError) as error:
            return [str(error)]
        return []

    def _run(self, sync: ctx.SyncContext, src: Path, *, write: bool):
        if self.kind == "retired-hooks":
            return migrate_retired_hooks(sync=sync) if write else retired_hooks_status(sync)
        return _EXECUTORS[self.kind](sync, write=write)

    def execute(self, sync: ctx.SyncContext, src: Path) -> list[str]:
        return self._run(sync, src, write=True)


_FINDINGS = {
    "v4-cleanup": v4_migration_status,
    "reviews": reviews_migration_status,
    "retired-hooks": retired_hooks_status,
}
_EXECUTORS = {
    "v4-cleanup": migrate_v4,
    "reviews": migrate_reviews,
}

MIGRATIONS = (
    Migration(
        "v4-cleanup",
        (".repo_template/entity_schema.json", ".claude", "docs/specs", "docs/tasks"),
        ("goal_queue.json", "ledger.jsonl"),
    ),
    Migration("reviews", ("docs/reviews", "docs/archive/reviews")),
    Migration("retired-hooks", (".claude/hooks", ".claude/settings.json")),
)
