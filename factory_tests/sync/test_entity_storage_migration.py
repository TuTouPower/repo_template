"""test_entity_storage_migration.py - 实体存储一次性迁移端到端测试。

覆盖：
1. dry-run：默认执行不改写任何文件，输出详细计划；
2. --write 真实写入：
   - docs/archive/tasks/tNNN_slug/ -> docs/tasks/tNNN_slug/ (校验状态字段为 done/dropped；迁移不复验 handoff/实现血缘，使用时核验)
   - docs/tasks/tNNN_slug/ 原位保留
   - docs/pending/todo/pNNN.md -> docs/pending/pNNN.md (status: todo)
   - docs/pending/parked/pNNN.md -> docs/pending/pNNN.md (status: parked, 保留 reason)
   - docs/archive/pending/pNNN.md -> docs/pending/pNNN.md (status: closed, 保留 resolution 与 reason)
   - docs/archive/spikes/sNNN/ -> docs/spikes/sNNN/ (status: completed，校验报告与 findings 闭环证据)
   - docs/archive/tasks_audit.log -> docs/runtime/tasks_audit.log (保持原始字节)
   - 移除旧 docs/archive/handoff.md
   - 更新 docs/handoff.md 中的引用并清理空旧目录（含仅剩占位文件的旧目录）
3. 重跑零写入（幂等性）
4. 阻断条件：
   - 同号多处、目标占用
   - 缺少闭环依据（缺少 resolution 或 reason，无兜底）
   - 同字节 audit.log 存在时严格阻断，绝不擅自删除
   - 身份与文件名不符（声明 pid/slug 与文件名不一致，拒绝静默改写）
   - 归档 spike 报告缺少有效 findings 关联（dNNN）
   - 目录来源与 Front Matter 状态矛盾（归档 pending 声明 todo，todo pending 声明 closed，归档 spike 声明 active）
   - 工作区存在未暂存或已暂存修改（仅 entity-storage 生效）
   - 清理旧目录非空直接阻断报错
5. 事务保护与失败回滚（逐项事务，已完成步骤保留）
6. apply 门禁阻断与提示
7. 迁移后依赖实现 (dependency implementations) 统一在使用时查验（迁移不复验血缘）
"""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT

import pytest

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from git_repo_support import state_file
from git_repo_support import entity_schema_text

from repo_task.context import RepoContext, TaskDataError
from repo_task.documents import parse_front_matter_text
from repo_task.integration import _dependency_implementations
from repo_task.spikes import validate_spike_metadata
from template_sync import context as ctx
from template_sync.apply import cmd_apply
from template_sync.entity_storage_migration import (
    MigrationError,
    _upgrade_ledger_text,
    _validate_spike_closed_evidence,
    entity_storage_migration_status,
    migrate_entity_storage,
)
from migration_support import exercise_migrations


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _docs_snapshot(root: Path) -> dict[str, bytes]:
    """docs/ 全树相对路径 -> 字节内容，用于回滚后整体比对。"""
    docs = root / "docs"
    return {
        path.relative_to(docs).as_posix(): path.read_bytes()
        for path in sorted(docs.rglob("*")) if path.is_file()
    }


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "consumer"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Tester")

    # 创建基本目录
    (root / "docs/tasks").mkdir(parents=True)
    (root / "docs/pending").mkdir(parents=True)
    (root / "docs/spikes").mkdir(parents=True)
    (root / "docs/findings").mkdir(parents=True)
    (root / "docs/runtime").mkdir(parents=True)
    (root / "docs/archive/reviews").mkdir(parents=True)

    # 初始提交（.scratch/ 备份不得进入 Git）
    (root / ".gitignore").write_text(".scratch/\n", encoding="utf-8")
    (root / "README.md").write_text("# Repo\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: initial commit")
    return root


def _setup_legacy_repo(repo: Path) -> dict[str, str]:
    """在 repo 中构造包含旧 Task、Pending、Spike、Audit、Handoff 归档的场景。"""
    # 1. Active task: docs/tasks/t002_beta
    t2 = repo / "docs/tasks/t002_beta"
    t2.mkdir(parents=True)
    (t2 / "task.md").write_text("# t002 beta\n", encoding="utf-8")
    (t2 / "progress.md").write_text(
        "---\ntid: \"t002\"\nslug: \"beta\"\nstatus: \"active\"\n---\n# Task 进展\n",
        encoding="utf-8",
    )

    # 2. Archived task (done): docs/archive/tasks/t001_alpha
    t1 = repo / "docs/archive/tasks/t001_alpha"
    t1.mkdir(parents=True)
    (t1 / "task.md").write_text("# t001 alpha\n", encoding="utf-8")
    (t1 / "progress.md").write_text(
        "---\ntid: \"t001\"\nslug: \"alpha\"\nstatus: \"done\"\n---\n# Task 进展\n",
        encoding="utf-8",
    )
    # 创建真实的实现 commit 与 handoff.json，以便后续测试依赖实现统一查找
    head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    handoff_data = {
        "tid": "t001",
        "attempt": 1,
        "execution_id": "exec_t001",
        "status": "done",
        "branch": "t001_alpha",
        "base_sha": head_before,
        "spec_source_sha": head_before,
        "tests": "pytest passed",
        "blackbox": "passed",
        "review": "PASS",
        "review_scope": "docs/tasks/t001_alpha/task.md",
        "pending": [],
        "findings": [],
    }
    (t1 / "handoff.json").write_text(json.dumps(handoff_data, indent=2) + "\n", encoding="utf-8")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src/alpha.py").write_text("# alpha implementation\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "feat(t001): implement alpha")
    impl_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # 3. Pending todo: docs/pending/todo/p001_fix_cli.md
    p1 = repo / "docs/pending/todo/p001_fix_cli.md"
    p1.parent.mkdir(parents=True, exist_ok=True)
    p1.write_text("# p001 fix cli\n\n- 来源：用户提出\n- 内容：修复 cli 退出码\n- 处理：未开\n", encoding="utf-8")

    # 4. Pending parked: docs/pending/parked/p002_wait_dep.md
    p2 = repo / "docs/pending/parked/p002_wait_dep.md"
    p2.parent.mkdir(parents=True, exist_ok=True)
    p2.write_text(
        "# p002 wait dep\n\n- 来源：架构评审\n- 内容：升级网络库\n- 暂搁：2026-10-01 等待上游稳定\n- 处理：不办\n",
        encoding="utf-8",
    )

    # 5. Pending closed: docs/archive/pending/p003_closed_item.md
    p3 = repo / "docs/archive/pending/p003_closed_item.md"
    p3.parent.mkdir(parents=True, exist_ok=True)
    p3.write_text(
        "# p003 closed item\n\n- 来源：自查\n- 内容：历史问题\n- 处理：t001；resolution=resolved；reason=已在 t001 修复并验证通过\n",
        encoding="utf-8",
    )

    # 6. Archived spike: docs/archive/spikes/s001_kv_store (包含 d001 关联)
    s1 = repo / "docs/archive/spikes/s001_kv_store"
    s1.mkdir(parents=True, exist_ok=True)
    (s1 / "report.md").write_text(
        "# Spike s001: kv_store\n\n## 背景\n测试选型。\n\n## 结论\n采纳 SQLite方案。\n\n## 关联 findings\n- `d001`\n\n## 采纳决定\n直接进入后续任务。\n",
        encoding="utf-8",
    )
    f1 = repo / "docs/findings/d001_kv_bench.md"
    f1.parent.mkdir(parents=True, exist_ok=True)
    f1.write_text("# d001 kv bench\n\n- 结论：SQLite 满足需求\n", encoding="utf-8")

    # 7. Active spike: docs/spikes/s002_network
    s2 = repo / "docs/spikes/s002_network"
    s2.mkdir(parents=True, exist_ok=True)
    (s2 / "report.md").write_text(
        "---\nsid: \"s002\"\nslug: \"network\"\nstatus: \"active\"\n---\n# Spike s002\n\n调研网络驱动。\n",
        encoding="utf-8",
    )

    # 8. tasks_audit.log
    old_audit = repo / "docs/archive/tasks_audit.log"
    old_audit.parent.mkdir(parents=True, exist_ok=True)
    old_audit.write_text("2026-10-01 rewind t001\n2026-10-02 finish t001\n", encoding="utf-8")

    # 9. docs/archive/handoff.md (提交到 git)
    old_handoff = repo / "docs/archive/handoff.md"
    old_handoff.write_text("# 历史交接\n\n## 2026-09-01 旧交接\n- note: foo\n", encoding="utf-8")

    # 10. docs/handoff.md (当前交接，含有对旧路径的引用)
    handoff_doc = repo / "docs/handoff.md"
    handoff_doc.write_text(
        "# 项目交接\n\n- 参考历史任务 [t001](docs/archive/tasks/t001_alpha)\n- 待办见 [p001](docs/pending/todo/p001_fix_cli.md)\n",
        encoding="utf-8",
    )

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: setup legacy layout")

    return {"impl_sha": impl_sha, "base_sha": head_before}


def test_entity_storage_migration_dry_run(repo, monkeypatch, capsys):
    _setup_legacy_repo(repo)
    sync = ctx.SyncContext.for_consumer(repo)

    # dry-run
    args = argparse.Namespace(kind="entity-storage", write=False, sync=sync)
    res = exercise_migrations(args)
    assert res is not None
    out = capsys.readouterr().out
    assert "未写盘" in out
    assert "Task t0001" in out
    assert "Pending -> Task t0003" in out

    # 验证文件完全未动
    assert (repo / "docs/archive/tasks/t001_alpha").is_dir()
    assert not (repo / "docs/tasks/t0001_alpha").exists()
    assert (repo / "docs/pending/todo/p001_fix_cli.md").is_file()
    assert not (repo / "docs/tasks/t0003_fix_cli").exists()
    assert (repo / "docs/archive/handoff.md").is_file()


def test_entity_storage_migration_write_e2e(repo, capsys):
    shas = _setup_legacy_repo(repo)
    sync = ctx.SyncContext.for_consumer(repo)

    # 显式落盘迁移
    args = argparse.Namespace(kind="entity-storage", write=True, sync=sync)
    res = exercise_migrations(args)
    assert res is not None
    out = capsys.readouterr().out
    assert "目标 v3 实体 schema" in out

    # 1. Tasks
    t1_target = repo / "docs/tasks/t0001_alpha"
    assert t1_target.is_dir()
    assert not (repo / "docs/archive/tasks").exists()
    prog_text = (t1_target / "progress.md").read_text(encoding="utf-8")
    assert 'status: "done"' in prog_text
    assert 'delivery_mode: "standard"' in prog_text

    # 2. Pendings -> unified Tasks (p001->t0003, p002->t0004, p003->t0005)
    t3_dir = repo / "docs/tasks/t0003_fix_cli"
    assert (t3_dir / "task.md").is_file()
    t3_text = (t3_dir / "progress.md").read_text(encoding="utf-8")
    assert 'status: "draft"' in t3_text
    assert 'tid: "t0003"' in t3_text

    # 验证 p002 -> t0004 (parked) 保留暂搁 reason
    t4_dir = repo / "docs/tasks/t0004_wait_dep"
    assert (t4_dir / "task.md").is_file()
    t4_text = (t4_dir / "progress.md").read_text(encoding="utf-8")
    assert 'status: "parked"' in t4_text
    assert 'note: "2026-10-01 等待上游稳定"' in t4_text

    # 验证 p003 -> t0005 (done/direct) 保留闭环 note 与 handoff.json
    t5_dir = repo / "docs/tasks/t0005_closed_item"
    assert (t5_dir / "task.md").is_file()
    assert (t5_dir / "handoff.json").is_file()
    t5_text = (t5_dir / "progress.md").read_text(encoding="utf-8")
    assert 'status: "done"' in t5_text
    assert 'delivery_mode: "direct"' in t5_text
    assert "已在 t001 修复并验证通过" in t5_text
    assert "原 fix_ref: t0001" in t5_text

    # 旧 pending 目录已被严格清理
    assert not (repo / "docs/pending").exists()
    assert not (repo / "docs/archive/pending").exists()

    # 3. Spikes
    s1 = repo / "docs/spikes/s0001_kv_store"
    assert s1.is_dir()
    s1_text = (s1 / "report.md").read_text(encoding="utf-8")
    assert 'status: "completed"' in s1_text
    assert not (repo / "docs/archive/spikes").exists()

    # 4. tasks_audit.log
    audit = state_file(repo, "tasks_audit.log")
    assert audit.is_file()
    assert "finish t0001" in audit.read_text(encoding="utf-8")
    assert not (repo / "docs/archive/tasks_audit.log").exists()

    # 5. handoff.md
    assert not (repo / "docs/archive/handoff.md").exists()
    handoff_text = (repo / "docs/handoff.md").read_text(encoding="utf-8")
    assert "docs/archive/tasks/" not in handoff_text
    assert "docs/tasks/t0001_alpha" in handoff_text
    assert "docs/tasks/t0003_fix_cli/task.md" in handoff_text

    # 6. migration status 查验完全为当前布局
    assert entity_storage_migration_status(sync=sync) == []

    # 工作区清洁：.scratch/ 事务备份被忽略，本次落盘只涉及 docs/ 与 schema 标记
    status_lines = _git(repo, "status", "--porcelain", "-uall").stdout.splitlines()
    assert not any(".scratch" in line for line in status_lines)
    changed_paths = [line[3:] for line in status_lines]
    assert changed_paths
    assert all(
        path.startswith("docs/") or path == ".repo_template/entity_schema.json"
        for path in changed_paths
    ), changed_paths

    # 7. 查验依赖实现定位（方案第 257–269 行）
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: migrate entity storage")
    task_repo = RepoContext.for_root(repo)
    impl_candidates = _dependency_implementations("t0001", repo=task_repo)
    assert impl_candidates == [shas["impl_sha"]]


def test_entity_storage_migration_idempotent_zero_write(repo, capsys):
    _setup_legacy_repo(repo)
    sync = ctx.SyncContext.for_consumer(repo)

    # 第一次迁移
    exercise_migrations(argparse.Namespace(kind="entity-storage", write=True, sync=sync))
    capsys.readouterr()

    # 保持工作区干净后，第二次迁移（幂等性，零写入）
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: commit migration")
    res = exercise_migrations(argparse.Namespace(kind="entity-storage", write=True, sync=sync))
    assert res is not None
    out = capsys.readouterr().out
    assert not out.strip()


def test_entity_storage_migration_blocks_on_duplicate_tid(repo):
    _setup_legacy_repo(repo)
    dup_t1 = repo / "docs/tasks/t001_alpha"
    dup_t1.mkdir(parents=True)
    (dup_t1 / "progress.md").write_text("---\ntid: \"t001\"\nslug: \"alpha\"\nstatus: \"active\"\n---\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: add duplicate tid")
    sync = ctx.SyncContext.for_consumer(repo)

    with pytest.raises(MigrationError, match="同号多处.*t001"):
        migrate_entity_storage(sync=sync, write=False)


def test_entity_storage_migration_deduplicates_duplicate_pid(repo):
    """统一计划一次性改号消除 p 重复：两来源内容都保留、编号全局唯一、旧目录收敛。"""
    _setup_legacy_repo(repo)
    dup_p1 = repo / "docs/archive/pending/p001_duplicate.md"
    dup_p1.write_text("# p001 duplicate\n\n- 内容：重复来源\n- 处理：resolution=resolved；reason=done\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: add duplicate pid")
    sync = ctx.SyncContext.for_consumer(repo)

    reports = migrate_entity_storage(sync=sync, write=True)
    assert any("->" in r and "Finding" not in r for r in reports)

    from _id_scan import parse_entry_dir_name
    assert not (repo / "docs/pending").exists()
    assert not (repo / "docs/archive/pending").exists()
    task_dirs = sorted(
        d for d in (repo / "docs/tasks").iterdir() if d.is_dir() and parse_entry_dir_name("t", d.name) is not None
    )
    nums = [parse_entry_dir_name("t", d.name)[0] for d in task_dirs]
    assert len(nums) == len(set(nums)), [d.name for d in task_dirs]
    all_progs = "\n".join((d / "progress.md").read_text(encoding="utf-8") for d in task_dirs)
    assert "duplicate" in all_progs
    assert "fix_cli" in all_progs
    assert entity_storage_migration_status(sync=sync) == []


def test_entity_storage_migration_blocks_on_missing_closure_reason(repo):
    _setup_legacy_repo(repo)
    p3 = repo / "docs/archive/pending/p003_closed_item.md"
    p3.write_text("# p003 closed item\n\n- 处理：未开\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: tamper p003 reason")
    sync = ctx.SyncContext.for_consumer(repo)

    with pytest.raises(MigrationError, match="缺少有效闭环结论|缺少闭环依据"):
        migrate_entity_storage(sync=sync, write=False)


def test_entity_storage_migration_blocks_on_missing_resolution_no_default(repo):
    """根除默认兜底：旧 pending 若仅有 reason 而缺失 resolution，绝不自动 fallback 为 resolved，必须阻断。"""
    _setup_legacy_repo(repo)
    p3 = repo / "docs/archive/pending/p003_closed_item.md"
    p3.write_text(
        "# p003 closed item\n\n- 处理：reason=已修复并验证，但未给 resolution 字段\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: remove resolution from p003")
    sync = ctx.SyncContext.for_consumer(repo)

    with pytest.raises(MigrationError, match="缺少有效闭环结论"):
        migrate_entity_storage(sync=sync, write=False)


def test_entity_storage_migration_blocks_on_identical_audit_log_existing(repo):
    """方案契约第 253 行：新旧 audit.log 同字节也绝不擅自删除，阻断并要求人工介入。"""
    _setup_legacy_repo(repo)
    new_audit = repo / "docs/runtime/tasks_audit.log"
    old_audit = repo / "docs/archive/tasks_audit.log"
    new_audit.parent.mkdir(parents=True, exist_ok=True)
    new_audit.write_bytes(old_audit.read_bytes())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: create identical runtime audit log")
    sync = ctx.SyncContext.for_consumer(repo)

    with pytest.raises(MigrationError, match="目标占用.*禁止擅自覆盖或删除旧归档日志"):
        migrate_entity_storage(sync=sync, write=False)


def test_entity_storage_migration_blocks_on_corrupted_handoff_base_sha(repo):
    """P1 #4：已有回执损坏 base_sha 时直接阻断迁移，绝不以同步前 HEAD 冒充 legacy_impl_sha。"""
    _setup_legacy_repo(repo)
    t1_handoff = repo / "docs/archive/tasks/t001_alpha/handoff.json"
    data = json.loads(t1_handoff.read_text(encoding="utf-8"))
    data["base_sha"] = "0" * 40
    t1_handoff.write_bytes(json.dumps(data).encode("utf-8"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "tamper t001 handoff base_sha")
    sync = ctx.SyncContext.for_consumer(repo)

    before = _docs_snapshot(repo)
    with pytest.raises(MigrationError, match=r"base_sha 无法解析有效 commit"):
        migrate_entity_storage(sync=sync, write=True)

    assert _docs_snapshot(repo) == before
    assert t1_handoff.is_file()
    assert not (repo / "docs/tasks/t0001_alpha").exists()


def test_resolve_legacy_impl_sha_accepts_main_intervening_parent(repo):
    """#111：历史实现提交 parent 为记录 base 的后继（已合主干）时仍能唯一解析。"""
    from template_sync.entity_storage_migration import _resolve_legacy_impl_sha

    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    guide = repo / "docs" / "guide.md"
    guide.write_text("# guide\n\nmain advances\n", encoding="utf-8")
    _git(repo, "add", "docs/guide.md")
    _git(repo, "commit", "-m", "docs: intervening main commit")
    b_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    handoff_path = repo / "docs/archive/tasks/t001_alpha/handoff.json"
    handoff_path.parent.mkdir(parents=True)
    handoff = {"tid": "t001", "status": "done", "base_sha": base_sha}
    handoff_path.write_text(json.dumps(handoff, indent=2) + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "feat(t001): implement alpha on advanced main")
    impl_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert _git(repo, "rev-parse", f"{impl_sha}^1").stdout.strip() == b_sha

    result = _resolve_legacy_impl_sha(
        repo, "t001_alpha", handoff_path, handoff, source_label="test legacy"
    )
    assert result == impl_sha


def test_entity_storage_migration_blocks_on_spike_missing_findings_ref(repo):
    """严格校验 spike 报告必须包含有效 findings 关联（如 dNNN 引用）。"""
    _setup_legacy_repo(repo)
    s1_rep = repo / "docs/archive/spikes/s001_kv_store/report.md"
    s1_rep.write_text(
        "# Spike s001: kv_store\n\n## 结论\n采纳 SQLite方案。\n\n## 采纳决定\n直接进入后续任务。\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "remove findings ref from s001 report")
    sync = ctx.SyncContext.for_consumer(repo)

    with pytest.raises(MigrationError, match="缺少有效 findings 关联"):
        migrate_entity_storage(sync=sync, write=False)


def test_entity_storage_migration_blocks_on_pending_status_conflict(repo):
    """目录来源与 Front Matter 状态一致性检查：归档待办声明为 todo 时直接阻断。"""
    _setup_legacy_repo(repo)
    p3 = repo / "docs/archive/pending/p003_closed_item.md"
    p3.write_text(
        "---\npid: \"p003\"\nslug: \"closed_item\"\nstatus: \"todo\"\n---\n# p003\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "tamper p003 status to todo in archive")
    sync = ctx.SyncContext.for_consumer(repo)

    with pytest.raises(MigrationError, match="状态与所在目录矛盾"):
        migrate_entity_storage(sync=sync, write=False)


def test_entity_storage_migration_blocks_on_spike_status_conflict(repo):
    """目录来源与 Front Matter 状态一致性检查：归档 spike 声明为 active 时直接阻断。"""
    _setup_legacy_repo(repo)
    s1_rep = repo / "docs/archive/spikes/s001_kv_store/report.md"
    s1_rep.write_text(
        "---\nsid: \"s001\"\nslug: \"kv_store\"\nstatus: \"active\"\n---\n# Spike s001\n\n## 结论\n采纳方案 d001。\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "tamper s001 status to active in archive")
    sync = ctx.SyncContext.for_consumer(repo)

    with pytest.raises(MigrationError, match="状态与目录矛盾"):
        migrate_entity_storage(sync=sync, write=False)


def test_entity_storage_migration_status_reports_flat_active_spike_without_front_matter(repo):
    """R04：扁平布局的 active spike 完全没有 Front Matter 时，status 必须报待迁移。"""
    schema = repo / ".repo_template/entity_schema.json"
    schema.parent.mkdir(parents=True)
    schema.write_text(entity_schema_text(), encoding="utf-8")

    (repo / "docs/pending").rmdir()
    report = repo / "docs/spikes/s0001_network/report.md"
    report.parent.mkdir(parents=True)
    report.write_text("# Spike s0001\n\n调研网络驱动。\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: flat active spike without front matter")
    sync = ctx.SyncContext.for_consumer(repo)

    problems = entity_storage_migration_status(sync=sync)
    assert any(
        "docs/spikes/s0001_network/report.md" in item and "front matter" in item.lower()
        for item in problems
    ), problems




def test_entity_storage_migration_blocks_and_rolls_back_on_non_empty_dir_clean(repo, monkeypatch):
    """严格清理空目录：若清理非空直接阻断报错并触发事务完整回滚。"""
    _setup_legacy_repo(repo)
    sync = ctx.SyncContext.for_consumer(repo)

    # 预检合法通过；在搬移阶段向 docs/archive/tasks 留下残留文件触发清理空目录报错
    real_replace = sys.modules["template_sync.entity_storage_migration"].os.replace

    def replace_with_residual(src, dst):
        res = real_replace(src, dst)
        if Path(src).parent.name == "tasks" and Path(src).parent.parent.name == "archive":
            residual = repo / "docs/archive/tasks/residual_unknown.txt"
            residual.write_text("should block clean", encoding="utf-8")
        return res

    monkeypatch.setattr("template_sync.entity_storage_migration.os.replace", replace_with_residual)

    with pytest.raises(MigrationError, match="清理旧目录失败.*仍包含非空残留文件"):
        exercise_migrations(argparse.Namespace(sync=sync, kind="entity-storage", write=True))

    # 回滚后验证现场恢复：t001 仍在旧归档目录中
    assert (repo / "docs/archive/tasks/t001_alpha").is_dir()
    assert not (repo / "docs/tasks/t0001_alpha").exists()


def test_entity_storage_migration_rollback_on_failure(repo, monkeypatch):
    _setup_legacy_repo(repo)
    sync = ctx.SyncContext.for_consumer(repo)
    before = _docs_snapshot(repo)

    real_atomic_write = sys.modules["template_sync.entity_storage_migration"].atomic_write_text
    calls = {"count": 0}

    def flaky_write(path, text):
        calls["count"] += 1
        if calls["count"] >= 3:
            raise OSError("simulated disk error during migration")
        return real_atomic_write(path, text)

    monkeypatch.setattr("template_sync.entity_storage_migration.atomic_write_text", flaky_write)

    with pytest.raises(OSError, match="simulated disk error"):
        exercise_migrations(argparse.Namespace(sync=sync, kind="entity-storage", write=True))

    # 回滚后对 docs/ 全树整体比对：t001/p001~p003/s001/audit.log/handoff/目标目录
    # 全部纳入，杜绝只核对部分文件而漏掉残留。
    assert _docs_snapshot(repo) == before






def test_entity_storage_migration_blocks_on_nonexistent_finding_ref(repo):
    """Spike 证据真实性：校验 Spike 正文中的 dNNN 引用时，引用的 finding 文件必须真实存在。"""
    _setup_legacy_repo(repo)
    s1_rep = repo / "docs/archive/spikes/s001_kv_store/report.md"
    s1_rep.write_text(
        "# Spike s001: kv_store\n\n## 结论\n采纳 SQLite方案。\n\n## 关联 findings\n- `d999`\n\n## 采纳决定\n直接进入后续任务。\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "reference nonexistent finding d999")
    sync = ctx.SyncContext.for_consumer(repo)

    with pytest.raises(MigrationError, match="引用的 finding d999 在 docs/findings/ 中不存在真实文件"):
        migrate_entity_storage(sync=sync, write=False)


def test_validate_spike_findings_ref_accepts_cjk_adjacent(tmp_path):
    """汉字紧邻 dNNN（无空格）也应被识别为 finding 引用，不误判缺少关联。"""
    (tmp_path / "docs/findings").mkdir(parents=True)
    (tmp_path / "docs/findings/d001_fact.md").write_text("# d001\n", encoding="utf-8")
    _validate_spike_closed_evidence(
        "## 结论\n已核实，参考d001。\n", "docs/spikes/s001_x/report.md", tmp_path, set()
    )


def test_tid_path_upgrade_protects_zero_placeholder():
    """审阅 #3：branch/base_branch 保护 t000_ 占位并升 t001_；worktree 升级真实 ../repo_t001 与 /abs/repo_t001 并保护 _t000。"""
    raw = (
        '{"event": "start", "tid": "t001", "branch": "t001_foo", "base_branch": "t000_base", "worktree": "../myrepo_t001"}\n'
        '{"event": "start", "tid": "t002", "branch": "t000_x", "worktree": "/abs/path/myrepo_t002"}\n'
        '{"event": "start", "tid": "t000", "branch": "t000_tpl", "worktree": "../myrepo_t000"}\n'
    )
    out = _upgrade_ledger_text(raw)
    rows = [json.loads(line) for line in out.splitlines() if line.strip()]
    assert rows[0]["tid"] == "t0001"
    assert rows[0]["branch"] == "t0001_foo"
    assert rows[0]["base_branch"] == "t000_base"
    assert rows[0]["worktree"] == "../myrepo_t0001"
    assert rows[1]["branch"] == "t000_x"
    assert rows[1]["worktree"] == "/abs/path/myrepo_t0002"
    assert rows[2]["branch"] == "t000_tpl"
    assert rows[2]["worktree"] == "../myrepo_t000"


def test_entity_storage_migration_preserves_superseded_spike_metadata(repo):
    """Spike 状态保真：迁移归档 spike 时，若原 report 声明为 status: superseded，保留其原有替代关系。"""
    _setup_legacy_repo(repo)
    s1_rep = repo / "docs/archive/spikes/s001_kv_store/report.md"
    s1_rep.write_text(
        "---\n"
        "sid: \"s001\"\n"
        "slug: \"kv_store\"\n"
        "status: \"superseded\"\n"
        "superseded_by: \"s002\"\n"
        "reason: \"方案被 s002 替代\"\n"
        "---\n"
        "# Spike s001\n\n"
        "## 背景\n旧方案。\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "mark s001 as superseded")
    sync = ctx.SyncContext.for_consumer(repo)

    migrate_entity_storage(sync=sync, write=True)

    target_rep = repo / "docs/spikes/s0001_kv_store/report.md"
    assert target_rep.is_file()
    text = target_rep.read_text(encoding="utf-8")
    assert 'status: "superseded"' in text
    assert 'superseded_by: "s0002"' in text
    assert 'reason: "方案被 s002 替代"' in text


def test_entity_storage_migration_preserves_pending_body_indentation(repo):
    """Pending 排版保真：正文中的缩进排版（代码块、列表缩进等）严格保留，不被无脑 strip 破坏。"""
    _setup_legacy_repo(repo)
    p1 = repo / "docs/pending/todo/p001_fix_cli.md"
    indented_body = (
        "# p001 fix cli\n\n"
        "- 现象：\n"
        "    - 第一层缩进\n"
        "        - 第二层缩进\n\n"
        "```python\n"
        "def foo():\n"
        "    return 42\n"
        "```\n"
    )
    p1.write_text(indented_body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add indented pending")
    sync = ctx.SyncContext.for_consumer(repo)

    migrate_entity_storage(sync=sync, write=True)

    target_task = repo / "docs/tasks/t0003_fix_cli/task.md"
    assert target_task.is_file()
    text = target_task.read_text(encoding="utf-8")
    assert "    - 第一层缩进\n        - 第二层缩进" in text
    assert "def foo():\n    return 42" in text


def test_entity_storage_migration_upgrades_ac_ids_in_pending_converted_spec(repo):
    """Pending 转 task 时三位 AC 编号必须升四位，否则迁移后永远无法收敛。

    回归：转换写入发生在 task 升级之后，曾用 pending 原始正文覆盖已改写的 task.md，
    使 fresh 计划持续报告 needs_write，entity-created-at 迁移因此拒绝执行。
    """
    _setup_legacy_repo(repo)
    p1 = repo / "docs/pending/todo/p001_fix_cli.md"
    p1.write_text(
        "# p001 fix cli\n\n- [ ] AC-001 修复 cli 退出码\n\n## 背景\n\n- 内容：修复 cli\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: pending with 3-digit AC")
    sync = ctx.SyncContext.for_consumer(repo)

    migrate_entity_storage(sync=sync, write=True)

    target = repo / "docs/tasks/t0003_fix_cli/task.md"
    text = target.read_text(encoding="utf-8")
    assert "AC-0001" in text
    assert "AC-001 " not in text
    assert entity_storage_migration_status(sync=sync) == []


def test_entity_storage_migration_cleans_template_gitkeep(repo):
    """P1-7：模板自带 .gitkeep 占位文件不得阻断清理，也不得残留。"""
    _setup_legacy_repo(repo)
    for rel in (
        "docs/archive/tasks", "docs/archive/pending", "docs/archive/spikes",
        "docs/pending/todo", "docs/pending/parked",
    ):
        directory = repo / rel
        if directory.is_dir():
            (directory / ".gitkeep").write_text("", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: add template gitkeep placeholders")
    sync = ctx.SyncContext.for_consumer(repo)

    assert migrate_entity_storage(sync=sync, write=True)
    assert not (repo / "docs/archive/tasks").exists()
    assert not (repo / "docs/pending/todo").exists()
    assert not (repo / "docs/pending/parked").exists()
    assert not (repo / "docs/archive/pending").exists()
    assert not (repo / "docs/archive/spikes").exists()
    assert entity_storage_migration_status(sync=sync) == []


def test_entity_storage_migration_escapes_superseded_reason(repo):
    """DS L292：superseded reason 含引号/反斜杠时写出合法 YAML，往返不丢字符。"""
    _setup_legacy_repo(repo)
    tricky = '方案含 "双引号" 与 \\ 反斜杠'
    escaped = tricky.replace("\\", "\\\\").replace('"', '\\"')
    s1_rep = repo / "docs/archive/spikes/s001_kv_store/report.md"
    s1_rep.write_text(
        "---\n"
        'sid: "s001"\n'
        'slug: "kv_store"\n'
        'status: "superseded"\n'
        'superseded_by: "s002"\n'
        f'reason: "{escaped}"\n'
        "---\n"
        "# Spike s001\n\n## 背景\n旧方案，关联 d001。\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: tricky superseded reason")
    sync = ctx.SyncContext.for_consumer(repo)

    migrate_entity_storage(sync=sync, write=True)

    target = repo / "docs/spikes/s0001_kv_store/report.md"
    text = target.read_text(encoding="utf-8")
    fm, _ = parse_front_matter_text(text, source="report.md")
    assert fm["reason"] == tricky
    validate_spike_metadata(fm, expected_sid="s0001", expected_slug="kv_store")


def test_entity_storage_migration_blocks_unknown_spike_front_matter_field(repo):
    """DS L239：归档 spike 的未知字段由统一校验阻断，不再白名单重建静默丢弃。"""
    _setup_legacy_repo(repo)
    s1_rep = repo / "docs/archive/spikes/s001_kv_store/report.md"
    s1_rep.write_text(
        "---\n"
        'sid: "s001"\n'
        'slug: "kv_store"\n'
        'status: "completed"\n'
        'custom_field: "leak"\n'
        "---\n"
        "# Spike s001\n\n## 结论\n采纳 d001。\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: unknown spike field")
    sync = ctx.SyncContext.for_consumer(repo)

    with pytest.raises(MigrationError, match="Front Matter 非法"):
        migrate_entity_storage(sync=sync, write=True)


def test_entity_storage_migration_preserves_pending_fix_ref(repo):
    """DS L240：正文同时含 reason= 与 fix_ref= 时，fix_ref 不再静默丢失。"""
    _setup_legacy_repo(repo)
    p3 = repo / "docs/archive/pending/p003_closed_item.md"
    p3.write_text(
        "# p003\n\n- 处理：resolution=resolved；reason=已修复并验证；fix_ref=t042\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: closed pending with fix_ref")
    sync = ctx.SyncContext.for_consumer(repo)

    migrate_entity_storage(sync=sync, write=True)

    target_dir = repo / "docs/tasks/t0005_closed_item"
    fm, _ = parse_front_matter_text((target_dir / "progress.md").read_text(encoding="utf-8"), source="p003")
    assert fm["status"] == "done"
    assert fm["delivery_mode"] == "direct"
    assert "t0042" in fm["note"]
    assert "已修复并验证" in fm["note"]
    assert (target_dir / "handoff.json").is_file()


def test_entity_storage_migration_blocks_unknown_pending_front_matter_field(repo):
    """DS L240：旧 pending 的未知 Front Matter 字段阻断，而非白名单重建丢弃。"""
    _setup_legacy_repo(repo)
    p1 = repo / "docs/pending/todo/p001_fix_cli.md"
    p1.write_text(
        "---\n"
        'pid: "p001"\n'
        'slug: "fix_cli"\n'
        'status: "todo"\n'
        'custom: "leak"\n'
        "---\n# p001\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: unknown pending field")
    sync = ctx.SyncContext.for_consumer(repo)

    with pytest.raises(MigrationError, match="未知 Front Matter 字段"):
        migrate_entity_storage(sync=sync, write=True)


def test_entity_storage_migration_wraps_invalid_pending_status_as_migration_error(repo):
    """DS L237：扁平 pending 非法 status 由 build_migration_plan 包装为 MigrationError，不留 traceback。"""
    _setup_legacy_repo(repo)
    bad = repo / "docs/pending/p009_bad.md"
    bad.write_text(
        "---\n"
        'pid: "p009"\n'
        'slug: "bad"\n'
        'status: "nonsense"\n'
        "---\n# p009\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: invalid pending status")
    sync = ctx.SyncContext.for_consumer(repo)

    with pytest.raises(MigrationError, match="非法 Front Matter"):
        migrate_entity_storage(sync=sync, write=True)


def test_entity_storage_migration_removes_stale_derived_index(repo):
    """DS L231：已跟踪的陈旧 tasks_index.json 由迁移显式删除/报告。"""
    _setup_legacy_repo(repo)
    for rel in ("docs/tasks_index.json", "docs/archive/tasks_index.json"):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[]\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: stale derived index")
    sync = ctx.SyncContext.for_consumer(repo)

    assert any("tasks_index" in item for item in entity_storage_migration_status(sync=sync))
    migrate_entity_storage(sync=sync, write=True)
    assert not (repo / "docs/tasks_index.json").exists()
    assert not (repo / "docs/archive/tasks_index.json").exists()
    assert entity_storage_migration_status(sync=sync) == []


def test_entity_storage_migration_rejects_symlink_entity(repo, tmp_path):
    """P1-10：实体目录为软链时拒绝迁移，绝不沿软链写/删仓外文件。"""
    _setup_legacy_repo(repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = repo / "docs/spikes/s002_network"
    shutil.rmtree(link)
    link.symlink_to(outside, target_is_directory=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: symlink spike entity")
    sync = ctx.SyncContext.for_consumer(repo)

    with pytest.raises(MigrationError, match="软链"):
        migrate_entity_storage(sync=sync, write=True)


def test_entity_storage_migration_fails_closed_on_worktree_query_error(repo, monkeypatch):
    """DS L242：git worktree 查询失败即抛 MigrationError，不再 fail-open 放行。"""
    _setup_legacy_repo(repo)
    sync = ctx.SyncContext.for_consumer(repo)
    mod = sys.modules["template_sync.entity_storage_migration"]
    real_git = mod._git

    def flaky_git(root, *args):
        if args and args[0] == "worktree":
            return subprocess.CompletedProcess([], 1, "", "simulated worktree failure")
        return real_git(root, *args)

    monkeypatch.setattr(mod, "_git", flaky_git)
    with pytest.raises(MigrationError, match="无法查询 git worktree"):
        migrate_entity_storage(sync=sync, write=True)


@pytest.mark.parametrize(
    "rel,kind,expected_msg",
    [
        ("docs/archive/tasks/t10000_overflow", "task", "超出 v3 四位上限 9999"),
        ("docs/archive/spikes/s10000_overflow", "spike", "超出 v3 四位上限 9999"),
        ("docs/pending/todo/p10000_overflow.md", "pending", "超出 v3 四位上限 9999"),
        ("docs/archive/tasks/t0000_zero", "task", "不得为全零占位"),
        ("docs/pending/todo/p00001_badpad.md", "pending", "位数/零填充非法"),
    ],
)
def test_entity_storage_blocks_overflow_zero_and_bad_padding_without_deletion(
    repo, rel, kind, expected_msg
):
    """P1 #1：存量超五位/全零/非法位数实体绝不得被当成杂项静默删除，须在写入前阻断。"""
    target = repo / rel
    if kind == "task":
        target.mkdir(parents=True)
        (target / "task.md").write_text("# overflow task\n", encoding="utf-8")
        (target / "progress.md").write_text(
            '---\ntid: "t10000"\nslug: "overflow"\nstatus: "done"\n---\n# Task\n',
            encoding="utf-8",
        )
    elif kind == "spike":
        target.mkdir(parents=True)
        (target / "report.md").write_text(
            "# Spike\n\n## 结论\n测试\n\n## 关联 findings\n- d001\n", encoding="utf-8"
        )
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# p10000 overflow\n\n- 处理：未开\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"add invalid {rel}")
    sync = ctx.SyncContext.for_consumer(repo)
    before = _docs_snapshot(repo)

    with pytest.raises(MigrationError, match=expected_msg) as exc_info:
        exercise_migrations(argparse.Namespace(sync=sync, kind="entity-storage", write=True))
    assert rel in str(exc_info.value)
    assert _docs_snapshot(repo) == before
    assert target.exists()


def test_entity_storage_blocks_edited_archived_handoff_never_fabricates_head(repo):
    """P1 #4：归档后补改过 handoff.json 使原 blob 无法定位唯一实现提交时阻断，绝不冒充 pre_sync_head。"""
    _setup_legacy_repo(repo)
    t1_handoff = repo / "docs/archive/tasks/t001_alpha/handoff.json"
    data = json.loads(t1_handoff.read_text(encoding="utf-8"))
    data["tests"] = "archive-edited summary later"
    t1_handoff.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: edit archived t001 handoff later")
    sync = ctx.SyncContext.for_consumer(repo)
    before = _docs_snapshot(repo)

    with pytest.raises(MigrationError, match="拒绝用同步前 HEAD 冒充实现锚点"):
        migrate_entity_storage(sync=sync, write=True)
    assert _docs_snapshot(repo) == before


def test_entity_storage_blocks_ambiguous_multi_candidate_handoff(repo):
    """P1 #4：同一 base_sha 下分叉出两个同内容 handoff 提交（多候选）时阻断，不猜补锚点。"""
    shas = _setup_legacy_repo(repo)
    base_sha = shas["base_sha"]
    raw_handoff = (repo / "docs/archive/tasks/t001_alpha/handoff.json").read_bytes()
    # 创建并合并第二条从同 base_sha 出发且含同 blob handoff 的提交到 HEAD 历史，造成同 base/oid 多候选
    _git(repo, "checkout", "-b", "alt_impl", base_sha)
    t1 = repo / "docs/archive/tasks/t001_alpha"
    t1.mkdir(parents=True, exist_ok=True)
    (t1 / "task.md").write_text("# t001 alt\n", encoding="utf-8")
    (t1 / "progress.md").write_text("---\ntid: t001\n---\n", encoding="utf-8")
    (t1 / "handoff.json").write_bytes(raw_handoff)
    (repo / "alt_only.txt").write_text("alt\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "alt single-parent candidate")
    alt_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "-X", "ours", "-m", "merge alt into history", alt_sha)

    sync = ctx.SyncContext.for_consumer(repo)
    with pytest.raises(MigrationError, match="历史实现提交不唯一"):
        migrate_entity_storage(sync=sync, write=True)


def test_entity_storage_reports_bare_ids_on_duplicate_free_migration(repo):
    """P2 #6 & P2 #10：无重复消号时普通补零与 Pending 并轨后的裸号仍列报复核，并保留合法出处注记。"""
    _setup_legacy_repo(repo)
    notes = repo / "docs/notes.md"
    notes.write_text("# 说明\n\n普通引用 t001、s001、d001、p001。\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add bare id prose references")
    sync = ctx.SyncContext.for_consumer(repo)

    reports = migrate_entity_storage(sync=sync, write=True)
    note_reports = [r for r in reports if "docs/notes.md:3" in r]
    joined = "\n".join(note_reports)
    for token in ("t001", "s001", "d001", "p001"):
        assert token in joined and "确定映射" in joined, (token, note_reports)
    assert not any("- 迁移来源：原" in r for r in reports)
    prog_pending = (repo / "docs/tasks/t0003_fix_cli/progress.md").read_text(encoding="utf-8")
    assert "task.py specs --json" in prog_pending
    assert "task.py specs list" not in prog_pending
    assert entity_storage_migration_status(sync=sync) == []


def test_entity_storage_upgrades_dropped_task_derived_worktree(repo):
    """审阅 #3：带 ../<repo>_tNNN 的历史 dropped 任务迁移后 worktree 正确升为 ../<repo>_t0NNN 且不被清空。"""
    shas = _setup_legacy_repo(repo)
    dropped_dir = repo / "docs/archive/tasks/t009_dropped_wt"
    dropped_dir.mkdir(parents=True)
    (dropped_dir / "task.md").write_text("# Task spec\n\n## 背景\n已放弃任务。\n", encoding="utf-8")
    (dropped_dir / "progress.md").write_text(
        "---\n"
        'tid: "t009"\n'
        'slug: "dropped_wt"\n'
        'title: "dropped with worktree"\n'
        'status: "dropped"\n'
        'resolution: "rejected"\n'
        'branch: "t009_dropped_wt"\n'
        f'worktree: "../{repo.name}_t009"\n'
        'review_level: "full"\n'
        f'diff_anchor: "{shas["base_sha"]}"\n'
        f'spec_source_sha: "{shas["base_sha"]}"\n'
        'note: "需求变更取消"\n'
        "---\n\n# Task 进展\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add dropped task with 3-digit derived worktree")

    sync = ctx.SyncContext.for_consumer(repo)
    migrate_entity_storage(sync=sync, write=True)
    fm, _ = parse_front_matter_text(
        (repo / "docs/tasks/t0009_dropped_wt/progress.md").read_text(encoding="utf-8"),
        source="t0009",
    )
    assert fm["branch"] == "t0009_dropped_wt"
    assert fm["worktree"] == f"../{repo.name}_t0009"


def test_spike_body_relocates_extensionless_dir_before_id_upgrade_and_preserves_words(repo):
    """审阅 #5：spike 正文先精确路径重定位再四位化，无扩展名归档目录不遗留死链，普通词元 t100ms/d128bit 原样保留。"""
    _setup_legacy_repo(repo)
    s1_rep = repo / "docs/archive/spikes/s001_kv_store/report.md"
    s1_rep.write_text(
        "---\n"
        'sid: "s001"\n'
        'slug: "kv_store"\n'
        'status: "completed"\n'
        "---\n"
        "# Spike s001\n\n"
        "## 结论\n"
        "参考 docs/archive/tasks/t001_alpha 目录，延迟 t100ms、总线 d128bit，"
        "实际关联 d001 与 t001。\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "update spike with extensionless dir and technical tokens")

    sync = ctx.SyncContext.for_consumer(repo)
    migrate_entity_storage(sync=sync, write=True)
    migrated = (repo / "docs/spikes/s0001_kv_store/report.md").read_text(encoding="utf-8")
    assert "docs/tasks/t0001_alpha" in migrated
    assert "docs/archive/tasks/t0001_alpha" not in migrated
    assert "docs/archive/tasks/t001_alpha" not in migrated
    assert "t100ms" in migrated and "t0100ms" not in migrated
    assert "d128bit" in migrated and "d0128bit" not in migrated
    assert "实际关联 d0001 与 t0001。" in migrated


def test_entity_storage_rejects_malformed_handoff_json(repo):
    """审阅 #8：合法 JSON 但缺 tid/status 或非对象的损坏 handoff.json 必须抛 MigrationError，不静默放行。"""
    _setup_legacy_repo(repo)
    h_path = repo / "docs/archive/tasks/t001_alpha/handoff.json"
    h_path.write_text('{"only": "broken"}\n', encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "corrupt handoff missing tid and status")

    sync = ctx.SyncContext.for_consumer(repo)
    with pytest.raises(MigrationError, match="结构损坏"):
        migrate_entity_storage(sync=sync, write=True)


def test_entity_storage_preserves_legacy_standard_handoff_missing_spec_source_sha(repo):
    """审阅 #8：早期标准回执含 attempt/execution_id/branch/review_scope 但缺 spec_source_sha 时仍判 standard 并补齐。"""
    _setup_legacy_repo(repo)
    t5_base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    # 构造无 spec_source_sha 的旧版标准 handoff 任务，以当前 HEAD 为 base_sha 单父提交入库
    t5_dir = repo / "docs/archive/tasks/t005_early_std"
    t5_dir.mkdir(parents=True)
    (t5_dir / "task.md").write_text("# Task spec\n\n## 背景\n早期标准任务。\n", encoding="utf-8")
    (t5_dir / "progress.md").write_text(
        "---\n"
        'tid: "t005"\n'
        'slug: "early_std"\n'
        'title: "Early standard"\n'
        'status: "done"\n'
        'branch: "t005_early_std"\n'
        'review_level: "full"\n'
        f'diff_anchor: "{t5_base}"\n'
        "---\n\n# Task 进展\n",
        encoding="utf-8",
    )
    early_handoff = {
        "tid": "t005",
        "status": "done",
        "attempt": 1,
        "execution_id": "exec-early-5",
        "branch": "t005_early_std",
        "base_sha": t5_base,
        "review_scope": "scope-early-5",
        "tests": "pytest ok",
        "blackbox": "cli ok",
        "review": "PASS",
        "pending": [],
        "findings": [],
    }
    (t5_dir / "handoff.json").write_text(json.dumps(early_handoff, indent=2) + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "feat: early standard task without spec_source_sha")

    sync = ctx.SyncContext.for_consumer(repo)
    migrate_entity_storage(sync=sync, write=True)
    upgraded_h = json.loads((repo / "docs/tasks/t0005_early_std/handoff.json").read_text(encoding="utf-8"))
    assert upgraded_h["delivery_mode"] == "standard"
    assert upgraded_h["attempt"] == 1
    assert upgraded_h["execution_id"] == "exec-early-5"
    assert upgraded_h["branch"] == "t0005_early_std"
    assert upgraded_h["spec_source_sha"] == t5_base
    fm5, _ = parse_front_matter_text(
        (repo / "docs/tasks/t0005_early_std/progress.md").read_text(encoding="utf-8"),
        source="t0005",
    )
    assert fm5["delivery_mode"] == "standard"


def test_rewrite_progress_body_only_upgrades_fix_ref_in_review_disposition_table(tmp_path):
    """审阅 #8：处置表 fix_ref 仅在 ## Review 处置内按表头定位且正确处理 `a|b` 与 \\|，不误改其它章节表格。"""
    from template_sync.entity_storage_migration import _rewrite_progress_body_text

    body = (
        "# Task 进展\n\n"
        "## 实施笔记\n\n"
        "|c1|c2|c3|c4|c5|\n"
        "|---|---|---|---|---|\n"
        "|a|b|c|d|p001 / t002|\n\n"
        "## Review 处置\n\n"
        "### Round 1\n\n"
        "|finding_id|severity|status|rationale|fix_ref|\n"
        "|---|---|---|---|---|\n"
        "|t001_code_f001|important|遗留|含 `a|b` 与转义 \\| 说明|p001|\n"
        "|t001_test_f002|minor|遗留|普通说明|t002|\n"
    )
    rewritten = _rewrite_progress_body_text(
        body,
        p_to_t={"p001": "t0010", "p0001": "t0010"},
        doc_rel="docs/tasks/t001_demo/progress.md",
        final_doc_rel="docs/tasks/t0001_demo/progress.md",
        path_mappings=[],
        consumer=tmp_path,
    )
    # 实施笔记里的普通表格第 5 列保持原样
    assert "|a|b|c|d|p001 / t002|" in rewritten
    # Review 处置表正确升级 finding_id 与 fix_ref，同时保留行内代码与转义竖线
    assert "|t0001_code_f0001|important|遗留|含 `a|b` 与转义 \\| 说明|t0010|" in rewritten
    assert "|t0001_test_f0002|minor|遗留|普通说明|t0002|" in rewritten
