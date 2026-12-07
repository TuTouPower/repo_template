"""entity-created-at 同步期回填迁移：来源、幂等、dry-run 与 mtime 回退。"""

import argparse
import shutil
from datetime import datetime
from pathlib import Path


from git_repo_support import entity_schema_text
from migration_support import exercise_migrations, findings
from repo_task.context import TZ_CN
from repo_task.documents import parse_front_matter
from template_sync.entity_created_at_migration import migrate_entity_created_at
from test_repo_sync import _git, env

KIND = "entity-created-at"


def _init_consumer(env_dict: dict) -> Path:
    consumer = env_dict["consumer"]
    schema = consumer / ".repo_template/entity_schema.json"
    schema.parent.mkdir(parents=True, exist_ok=True)
    schema.write_text(entity_schema_text(), encoding="utf-8")
    return consumer


def _write_task(
    consumer: Path,
    tid: str = "t0001",
    slug: str = "alpha",
    *,
    status: str = "todo",
    base: Path | None = None,
) -> Path:
    task_dir = (base or consumer / "docs/tasks") / f"{tid}_{slug}"
    task_dir.mkdir(parents=True, exist_ok=True)
    if status == "draft":
        (task_dir / "task.md").write_text(f"# Task spec\n\n## 背景\n\n{tid} {slug}\n", encoding="utf-8")
    else:
        (task_dir / "task.md").write_text(f"# Task spec\n\n- [ ] AC-0001 {slug}\n", encoding="utf-8")
    review_level = "" if status == "draft" else "full"
    progress = task_dir / "progress.md"
    progress.write_text(
        "---\n"
        f'tid: "{tid}"\n'
        f'slug: "{slug}"\n'
        f'title: "{slug}"\n'
        'kind: "entry"\n'
        f'status: "{status}"\n'
        'delivery_mode: ""\n'
        'resolution: ""\n'
        'branch: ""\n'
        'worktree: ""\n'
        f'review_level: "{review_level}"\n'
        'review_limit: "5"\n'
        'verify_limit: "5"\n'
        'diff_anchor: ""\n'
        'spec_source_sha: ""\n'
        'depends_on: ""\n'
        'conflicts_with: ""\n'
        'note: ""\n'
        "---\n\n# Task 进展\n\n## 实施笔记\n\n无\n\n"
        "## Review 处置\n\n## 收尾报告\n",
        encoding="utf-8",
    )
    return progress


def _write_finding(consumer: Path, did: str = "d0001", slug: str = "fact") -> Path:
    path = consumer / f"docs/findings/{did}_{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# {did} {slug}\n\n- 现状：有效\n", encoding="utf-8")
    return path


def _write_spike(consumer: Path, sid: str = "s0001", slug: str = "probe") -> Path:
    path = consumer / f"docs/spikes/{sid}_{slug}/report.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'---\nsid: "{sid}"\nslug: "{slug}"\nstatus: "active"\n---\n# Spike report\n',
        encoding="utf-8",
    )
    return path


def _commit(consumer: Path, message: str) -> None:
    _git(consumer, "add", "-A")
    _git(consumer, "commit", "-m", message)


def _first_commit_time(consumer: Path, rel: str) -> str:
    return _git(
        consumer, "log", "--diff-filter=A", "--format=%aI", "-1", "--", rel
    ).stdout.strip()


def test_backfills_from_first_commit_and_is_idempotent(env):
    consumer = _init_consumer(env)
    _write_task(consumer)
    draft_prog = _write_task(consumer, "t0002", "later", status="draft")
    finding = _write_finding(consumer)
    spike = _write_spike(consumer)
    _commit(consumer, "v3 entities")

    expected = _first_commit_time(consumer, "docs/tasks/t0001_alpha/progress.md")
    assert expected

    sync = env["sync"]
    assert findings(KIND, sync)

    reports = exercise_migrations(argparse.Namespace(sync=sync, kind=KIND, write=True))
    assert any("4 个实体" in report for report in reports)

    task_fm, task_body = parse_front_matter(consumer / "docs/tasks/t0001_alpha/progress.md")
    assert task_fm["created_at"] == expected
    assert task_fm["created_at_source"] == "git-backfill"
    assert "## 实施笔记" in task_body

    for path in (draft_prog, spike):
        fm, _ = parse_front_matter(path)
        assert fm["created_at"] == expected
        assert fm["created_at_source"] == "git-backfill"

    finding_fm, finding_body = parse_front_matter(finding)
    assert finding_fm == {
        "did": "d0001",
        "slug": "fact",
        "created_at": expected,
        "created_at_source": "git-backfill",
    }
    assert finding_body.startswith("# d0001 fact")

    assert findings(KIND, sync) == []
    before = {path: path.read_bytes() for path in (draft_prog, finding, spike)}
    exercise_migrations(argparse.Namespace(sync=sync, kind=KIND, write=True))
    assert {path: path.read_bytes() for path in before} == before


def test_uncommitted_entity_falls_back_to_mtime(env):
    consumer = _init_consumer(env)
    draft_prog = _write_task(consumer, "t0002", "uncommitted", status="draft")
    expected = datetime.fromtimestamp(draft_prog.stat().st_mtime, TZ_CN).isoformat(
        timespec="seconds"
    )

    sync = env["sync"]
    assert findings(KIND, sync)
    exercise_migrations(argparse.Namespace(sync=sync, kind=KIND, write=True))

    fm, _ = parse_front_matter(draft_prog)
    assert fm["created_at_source"] == "fs-mtime"
    assert fm["created_at"] == expected


def test_dry_run_writes_nothing(env):
    consumer = _init_consumer(env)
    draft_prog = _write_task(consumer, "t0001", "later", status="draft")
    _commit(consumer, "v3 draft task")
    before = draft_prog.read_bytes()

    reports = migrate_entity_created_at(env["sync"], write=False)
    assert any("待回填" in report for report in reports)
    assert draft_prog.read_bytes() == before
    assert findings(KIND, env["sync"])


def test_moved_entity_uses_original_identity_history(env):
    """实体先提交在旧布局、随后搬迁：回填取原路径首提交，而不是搬迁后的 mtime。"""
    consumer = _init_consumer(env)
    archive_root = consumer / "docs/archive/tasks"
    _write_task(consumer, base=archive_root)
    _commit(consumer, "archived task")
    expected = _first_commit_time(
        consumer, "docs/archive/tasks/t0001_alpha/progress.md"
    )
    assert expected

    target = consumer / "docs/tasks/t0001_alpha"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(archive_root / "t0001_alpha"), str(target))
    archive_root.rmdir()
    (consumer / "docs/archive").rmdir()

    exercise_migrations(argparse.Namespace(sync=env["sync"], kind=KIND, write=True))
    fm, _ = parse_front_matter(target / "progress.md")
    assert fm["created_at"] == expected
    assert fm["created_at_source"] == "git-backfill"


def test_empty_created_at_is_replaced_without_duplicate_key(env):
    """已存在空 created_at 时原位替换，不追加同名键。"""
    consumer = _init_consumer(env)
    draft_prog = _write_task(consumer, "t0001", "later", status="draft")
    text = draft_prog.read_text(encoding="utf-8").replace(
        'status: "draft"',
        'created_at: ""\ncreated_at_source: "fs-mtime"\nstatus: "draft"',
    )
    draft_prog.write_text(text, encoding="utf-8")
    _commit(consumer, "partial backfill")
    expected = _first_commit_time(consumer, "docs/tasks/t0001_later/progress.md")

    exercise_migrations(argparse.Namespace(sync=env["sync"], kind=KIND, write=True))
    rewritten = draft_prog.read_text(encoding="utf-8")
    assert rewritten.count('created_at: "') == 1
    fm, _ = parse_front_matter(draft_prog)
    assert fm["created_at"] == expected
    assert fm["created_at_source"] == "git-backfill"


def test_entity_storage_preserves_existing_created_at(env):
    """entity-storage 迁移旧布局 pending 并入 task 时不得丢弃已有创建时间。"""
    consumer = _init_consumer(env)
    legacy = consumer / "docs/pending/todo/p001_later.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(
        '---\npid: "p001"\nslug: "later"\ncreated_at: "2026-01-02T03:04:05+08:00"\n'
        'created_at_source: "git-backfill"\nstatus: "todo"\n---\n# p001 later\n',
        encoding="utf-8",
    )
    _commit(consumer, "legacy pending")

    exercise_migrations(argparse.Namespace(sync=env["sync"], kind="entity-storage", write=True))

    final_dir = consumer / "docs/tasks/t0001_later"
    assert (final_dir / "task.md").is_file()
    final = final_dir / "progress.md"
    assert final.is_file()
    fm, _ = parse_front_matter(final)
    assert fm["created_at"] == "2026-01-02T03:04:05+08:00"
    assert fm["created_at_source"] == "git-backfill"
    assert not (consumer / "docs/pending").exists()
