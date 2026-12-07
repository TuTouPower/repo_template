"""开发铁律整合回归：按审阅 ①-⑥ 顺序的根因级修复负例。

每项先锁定缺陷或行为契约，再改生产代码。
"""

import os
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT

import pytest

SCRIPTS = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS))
from git_repo_support import entity_schema_text

from template_sync import context as ctx
from template_sync.entity_storage_migration import (
    MigrationError,
    build_migration_plan,
    entity_storage_migration_status,
    migrate_entity_storage,
)


def _git(repo: Path, *args: str, check: bool = True, env: dict[str, str] | None = None):
    base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    base.update({
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
        "GIT_TERMINAL_PROMPT": "0",
    })
    if env:
        base.update(env)
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        check=check, env=base,
    )


def _init_consumer(tmp_path: Path) -> Path:
    root = tmp_path / "consumer"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    (root / ".repo_template").mkdir()
    (root / ".repo_template/entity_schema.json").write_text(entity_schema_text(), encoding="utf-8")
    for d in ("docs/findings", "docs/pending", "docs/spikes", "docs/tasks"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / ".gitignore").write_text(".scratch/\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "init")
    return root


def _commit_all(root: Path, msg: str, *, at: str | None = None) -> None:
    env = None
    if at:
        env = {"GIT_AUTHOR_DATE": at, "GIT_COMMITTER_DATE": at}
    _git(root, "add", "-A")
    _git(root, "commit", "-m", msg, env=env)


def _finding(root: Path, name: str, eid: str, extra: str = "") -> None:
    (root / "docs/findings" / name).write_text(
        f"# {eid} {name[:-3]}\n\n- 结论：fact\n- 证据：data\n- 影响：无\n- 现状：有效\n{extra}",
        encoding="utf-8",
    )


def _pending(root: Path, rel: str, eid: str, slug: str, extra: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'---\npid: "{eid}"\nslug: "{slug}"\nstatus: "todo"\n---\n# {eid} {slug}\n{extra}',
        encoding="utf-8",
    )


def _sync(root: Path) -> ctx.SyncContext:
    return ctx.SyncContext.for_consumer(root)


# ---------------------------------------------------------------------------
# ① 统一「计划接管路径」派生：task 归档目录整体搬迁，内部普通 .md 不得被按旧路径回写
# ---------------------------------------------------------------------------


def _archived_task(root: Path, tid: str = "t001", slug: str = "alpha") -> Path:
    task_dir = root / "docs/archive/tasks" / f"{tid}_{slug}"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "progress.md").write_text(
        f'---\ntid: "{tid}"\nslug: "{slug}"\ntitle: "{slug}"\nstatus: "done"\n---\n'
        "## 实施笔记\n\n完成。\n",
        encoding="utf-8",
    )
    (task_dir / "task.md").write_text(f"# {tid} {slug}\n", encoding="utf-8")
    return task_dir


def test_1_archived_task_extra_md_reference_does_not_break_migration(tmp_path: Path) -> None:
    root = _init_consumer(tmp_path)
    task_dir = _archived_task(root)
    (task_dir / "notes.md").write_text(
        "- 依据 docs/pending/todo/p001_fix.md\n", encoding="utf-8"
    )
    _pending(root, "docs/pending/todo/p001_fix.md", "p001", "fix")
    _commit_all(root, "archived task with notes.md")

    migrate_entity_storage(_sync(root), write=True)

    notes = root / "docs/tasks/t0001_alpha/notes.md"
    assert notes.is_file(), "notes.md must move with the task dir"
    assert "docs/tasks/t0002_fix/task.md" in notes.read_text(encoding="utf-8")
    assert not (root / "docs/archive/tasks").exists()
    assert entity_storage_migration_status(_sync(root)) == []


# ---------------------------------------------------------------------------
# ② 引用引擎围栏感知 + ledger 来源按真实位置(history_path)解析相对链接
# ---------------------------------------------------------------------------


def test_2_fenced_code_paths_are_not_rewritten(tmp_path: Path) -> None:
    root = _init_consumer(tmp_path)
    _finding(root, "d001_a.md", "d001")
    _finding(root, "d001_b.md", "d001")
    (root / "docs/guide.md").write_text(
        "见 docs/findings/d001_b.md\n\n"
        "```text\n"
        "docs/findings/d001_b.md\n"
        "```\n\n"
        "再见 docs/findings/d001_b.md\n",
        encoding="utf-8",
    )
    _commit_all(root, "guide with fenced example")

    migrate_entity_storage(_sync(root), write=True)
    text = (root / "docs/guide.md").read_text(encoding="utf-8")
    assert text.count("docs/findings/d0002_b.md") == 2, text
    assert "```text\ndocs/findings/d001_b.md\n```" in text, text


def test_2_ledger_relative_link_resolves_from_ledger_position(tmp_path: Path) -> None:
    root = _init_consumer(tmp_path)
    _pending(root, "docs/pending/p001_fix.md", "p001", "fix")
    (root / "docs/findings.md").write_text(
        "# 发现\n\n## d010 link\n\n- 现状：有效\n\n[ref](pending/p001_fix.md)\n",
        encoding="utf-8",
    )
    _commit_all(root, "ledger with relative link")

    plan = build_migration_plan(_sync(root))
    ledger = [f for f in plan.findings if f.from_ledger][0]
    assert "../tasks/t0001_fix/task.md" in ledger.content, ledger.content

    migrate_entity_storage(_sync(root), write=True)
    final = next(p for p in (root / "docs/findings").glob("d0010_*.md"))
    assert "../tasks/t0001_fix/task.md" in final.read_text(encoding="utf-8")
    assert (final.parent / "../tasks/t0001_fix/task.md").resolve().is_file()


# ---------------------------------------------------------------------------
# ③ 来源身份模型：计划键 / 解析基准 / Git 历史路径显式分离，不再三义混于一个字符串
# ---------------------------------------------------------------------------


def test_3_source_identity_separates_key_base_history() -> None:
    from template_sync.duplicate_ids_migration import CandidateIdentity

    file_source = CandidateIdentity.from_file(
        "d", 1, "d001", "x", "docs/findings/d001_x.md"
    )
    assert file_source.identity_key == "docs/findings/d001_x.md"
    assert file_source.doc_base == "docs/findings/d001_x.md"
    assert file_source.history_path == "docs/findings/d001_x.md"
    assert file_source.ordinal == 0 and not file_source.ledger and not file_source.is_dir

    later = CandidateIdentity.from_ledger("d", 1, "d001", "y", "docs/findings.md", 10)
    earlier = CandidateIdentity.from_ledger("d", 1, "d001", "x", "docs/findings.md", 2)
    assert later.identity_key == "docs/findings.md#10"
    assert later.doc_base == "docs/findings.md"
    assert later.history_path == "docs/findings.md"
    assert later.ordinal == 10 and later.ledger
    assert not hasattr(later, "source_rel"), "ambiguous source_rel must be gone"
    # 真实路径 + 整数 ordinal 排序不依赖 #ordinal 身份串
    assert sorted([later, earlier], key=lambda c: (c.doc_base, c.ordinal))[0].ordinal == 2


# ---------------------------------------------------------------------------
# ④ 删除死代码/死分支 + 软链策略单点化
# ---------------------------------------------------------------------------


def test_4_dead_allocation_helpers_and_state_removed() -> None:
    import dataclasses
    import inspect

    import _id_scan
    from template_sync.entity_storage_migration import MigrationPlan

    for dead in (
        "scan_occupied_max_id", "_numbers_from_branch",
        "_numbers_from_index", "_effective_history_dirs",
    ):
        assert not hasattr(_id_scan, dead), f"dead helper still present: {dead}"
    assert "extra_specs" not in inspect.signature(_id_scan.scan_occupied_max_ids).parameters
    assert list(inspect.signature(_id_scan.scan_max_id).parameters) == ["repo_root", "prefix"]
    assert "findings_final_texts" not in {f.name for f in dataclasses.fields(MigrationPlan)}


def test_4_scan_max_id_prefix_lookup_is_equivalent(tmp_path: Path) -> None:
    from _id_scan import scan_max_id

    root = _init_consumer(tmp_path)
    _finding(root, "d0001_a.md", "d0001")
    _commit_all(root, "one finding")

    assert scan_max_id(root, "d") == 1
    assert scan_max_id(root, "s") == 0
    assert scan_max_id(root, "t") == 0


def test_4_symlink_policy_single_point_blocks_finding_symlink(tmp_path: Path) -> None:
    """软链拒绝只在 _reject_symlink_entities 定义；validate/plan 行为仍一致。"""
    root = _init_consumer(tmp_path)
    _finding(root, "d001_a.md", "d001")
    (root / "docs/findings/d001_b.md").symlink_to("d001_a.md")
    _commit_all(root, "finding symlink")

    status = entity_storage_migration_status(_sync(root))
    assert any("BLOCKED" in s or "软链" in s for s in status), status
    with pytest.raises(MigrationError):
        build_migration_plan(_sync(root))


# ---------------------------------------------------------------------------
# ⑤ apply 单次建计划（注入复用）+ extra_rels 去静默吞错 + task.py add 统一锁
# ---------------------------------------------------------------------------


def test_5_injected_entity_plan_is_reused_without_rebuild(monkeypatch, tmp_path: Path) -> None:
    from dataclasses import replace

    import template_sync.entity_storage_migration as esm

    root = _init_consumer(tmp_path)
    _finding(root, "d001_a.md", "d001")
    _finding(root, "d001_b.md", "d001")
    _commit_all(root, "duplicates")

    sync = _sync(root)
    plan = esm.build_migration_plan(sync)
    injected = replace(sync, entity_plan=plan)

    calls = {"n": 0}
    real = esm.build_migration_plan

    def counted(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(esm, "build_migration_plan", counted)
    esm.migrate_entity_storage(injected, write=True)
    assert calls["n"] == 0, f"plan rebuilt {calls['n']} times"


def test_5_silent_extra_rels_helper_removed() -> None:
    from template_sync import migrations as m

    assert not hasattr(m, "entity_storage_extra_rels")


def test_5_task_add_uses_unified_id_lock() -> None:
    import inspect

    from repo_task import lifecycle

    src = inspect.getsource(lifecycle.cmd_add)
    assert "id_lock" in src, "task.py add must use id_lock (scrubs GIT_* redirects)"
    assert "git_common_lock" not in src


# ---------------------------------------------------------------------------
# ⑥ 合并四份实体路径表为唯一实体描述，运行期与迁移共用
# ---------------------------------------------------------------------------


def test_6_single_entity_description_is_only_path_source() -> None:
    import inspect

    import _id_scan
    from template_sync import entity_storage_migration as esm

    assert hasattr(_id_scan, "ENTITIES"), "missing single entity table"
    assert not hasattr(_id_scan, "HISTORY_SCAN_DIRS"), "history dirs must come from ENTITIES"
    for prefix, spec in _id_scan.ENTITIES.items():
        assert spec.prefix == prefix
        assert spec.current_dir in spec.history_dirs
    assert _id_scan.ENTRY_KINDS == tuple(
        (p, s.current_dir, s.kind) for p, s in _id_scan.ENTITIES.items()
    )
    legacy = set(esm.LEGACY_ENTITY_DIRS)
    assert legacy == (
        {
            d
            for s in _id_scan.ENTITIES.values()
            for d in s.history_dirs
            if d != s.current_dir
        }
        | {"docs/pending/todo", "docs/pending/parked", "docs/archive/pending"}
    ), legacy
    assert "dirs" not in inspect.signature(_id_scan.allocate).parameters
    assert "dirs" not in inspect.signature(_id_scan.allocate_dir).parameters
