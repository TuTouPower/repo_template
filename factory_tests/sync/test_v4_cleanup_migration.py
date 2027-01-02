"""v4-cleanup 迁移专项测试：v3 -> v4 升级、退役控制面清理、.claude/skills 清理、spec 反向回填与 pre-v3 拒绝。"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from factory_paths import FACTORY_ROOT
from git_repo_support import state_file

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from repo_persistence.markdown import parse_front_matter
from repo_domain.entity import ENTITY_SPECS, SCHEMA_VERSION
from repo_services.specs import load_specs
from repo_services.sync import context as ctx
from repo_services.sync.v4_cleanup_migration import migrate_v4, v4_migration_status


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    )


def _v3_consumer(tmp_path: Path) -> Path:
    root = tmp_path / "consumer"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "t@e.c")
    _git(root, "config", "user.name", "T")
    (root / ".repo_template/skills/task-work").mkdir(parents=True)
    (root / ".repo_template/skills/task-work/SKILL.md").write_text("---\nname: task-work\n---\n", encoding="utf-8")
    (root / ".repo_template/entity_schema.json").write_text(
        json.dumps({"version": 3, "entities": ENTITY_SPECS}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    # 托管 .claude/skills 软链 + 用户自定义非托管文件
    (root / ".claude/skills").mkdir(parents=True)
    (root / ".claude/skills/task-work").symlink_to("../../.repo_template/skills/task-work")
    (root / ".claude/skills/custom.txt").write_text("user kept\n", encoding="utf-8")

    # 存量 specs（含 tasks 列表）与存量 tasks（无 spec 字段）
    (root / "docs/specs").mkdir(parents=True)
    (root / "docs/specs/auth.md").write_text(
        "---\nslug: auth\nstatus: active\ntasks: [t0001, baseline]\n---\n\n# Auth\n",
        encoding="utf-8",
    )
    (root / "docs/specs/billing.md").write_text(
        "---\nslug: billing\nstatus: active\ntasks: [t0001]\n---\n\n# Billing\n",
        encoding="utf-8",
    )
    for tid, slug in (("t0001", "login"), ("t0002", "other")):
        d = root / f"docs/tasks/{tid}_{slug}"
        d.mkdir(parents=True)
        (d / "task.md").write_text("# Task spec\n\n## 背景\n\nok\n", encoding="utf-8")
        (d / "progress.md").write_text(
            f'---\ntid: "{tid}"\nslug: "{slug}"\ntitle: "{slug}"\nkind: "entry"\n'
            f'created_at: "2026-01-01T00:00:00+08:00"\nstatus: "todo"\ndelivery_mode: ""\n'
            f'resolution: ""\nbranch: ""\nworktree: ""\nreview_level: "full"\n'
            f'review_limit: 5\nverify_limit: 5\ndiff_anchor: ""\nspec_source_sha: ""\n'
            f'depends_on: ""\nconflicts_with: ""\nnote: ""\n---\n\n# Task 进展\n',
            encoding="utf-8",
        )

    # 控制面垃圾：goal_queue.json、ledger.jsonl.bak.*、ledger.jsonl 含缺 event 的坏行
    state_file(root, "goal_queue.json").write_text('{"version": 2, "queue": ["t0001"]}\n', encoding="utf-8")
    state_file(root, "ledger.jsonl.bak.20261201").write_text("backup\n", encoding="utf-8")
    state_file(root, "ledger.jsonl").write_text(
        '{"tid":"t0001","event":"start"}\n'
        '{"tid":"t0001","broken_without_event":true}\n'
        '{"tid":"t0001","event":"attempt_reserved","attempt":1,"execution_id":"e1"}\n',
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "v3 baseline")
    return root


def test_v4_cleanup_upgrades_v3_consumer_and_converges(tmp_path: Path) -> None:
    root = _v3_consumer(tmp_path)
    sync = ctx.SyncContext.for_consumer(root)

    pending = v4_migration_status(sync)
    assert any("entity_schema" in item for item in pending)
    assert any("goal_queue.json" in item for item in pending)
    assert any("ledger 备份" in item for item in pending)
    assert any(".claude/skills" in item for item in pending)
    assert any("specs" in item for item in pending)

    # dry-run 不写盘
    migrate_v4(sync, write=False)
    assert json.loads((root / ".repo_template/entity_schema.json").read_text())["version"] == 3
    assert state_file(root, "goal_queue.json").exists()

    # write=True 全量升级
    reports = migrate_v4(sync, write=True)
    assert reports
    assert json.loads((root / ".repo_template/entity_schema.json").read_text())["version"] == SCHEMA_VERSION == 4
    assert not state_file(root, "goal_queue.json").exists()
    assert not state_file(root, "ledger.jsonl.bak.20261201").exists()

    ledger_lines = [
        json.loads(ln)
        for ln in state_file(root, "ledger.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(ledger_lines) == 2
    assert all("event" in ev for ev in ledger_lines)

    # 托管软链被清，非托管文件保留
    assert not (root / ".claude/skills/task-work").exists()
    assert (root / ".claude/skills/custom.txt").read_text(encoding="utf-8") == "user kept\n"

    # specs 降为 2 键，tasks 反向回填至 progress.md spec
    specs = {s["slug"]: s for s in load_specs(root)}
    assert set(specs) == {"auth", "billing"}
    for p in (root / "docs/specs").glob("*.md"):
        assert "tasks:" not in p.read_text(encoding="utf-8")

    fm1, _ = parse_front_matter(root / "docs/tasks/t0001_login/progress.md")
    fm2, _ = parse_front_matter(root / "docs/tasks/t0002_other/progress.md")
    assert fm1["spec"] == "auth,billing"
    assert fm2["spec"] == ""

    # 再次扫描收敛为空
    assert v4_migration_status(sync) == []
    assert migrate_v4(sync, write=True) == []


@pytest.mark.parametrize("legacy_schema", [None, {"version": 1}, {"version": 2}])
def test_v4_cleanup_rejects_pre_v3_consumers(tmp_path: Path, legacy_schema) -> None:
    root = tmp_path / "old"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "t@e.c")
    _git(root, "config", "user.name", "T")
    if legacy_schema is not None:
        (root / ".repo_template").mkdir(parents=True)
        (root / ".repo_template/entity_schema.json").write_text(json.dumps(legacy_schema), encoding="utf-8")
    (root / "README.md").write_text("# old\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "old")

    sync = ctx.SyncContext.for_consumer(root)
    with pytest.raises(ctx.SyncError, match="v3|不支持的实体 schema"):
        migrate_v4(sync, write=True)


def test_v4_cleanup_failure_rollback_restores_ledger_backups(tmp_path: Path, monkeypatch) -> None:
    """P1 #2：ledger.jsonl.bak.* 纳入事务状态快照，后续阶段失败回滚后字节无损恢复。"""
    import argparse
    from git_repo_support import install_fake_md_kx
    from review_support import configure_project_verification
    from repo_services.sync.apply import cmd_apply

    src = tmp_path / "src"
    (src / ".repo_template/scripts").mkdir(parents=True)
    (src / ".repo_template/scripts/task.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (src / ".repo_template/skills/task-work").mkdir(parents=True)
    (src / ".repo_template/skills/task-work/SKILL.md").write_text("---\nname: task-work\n---\n", encoding="utf-8")
    (src / ".repo_template/skills/registry.json").write_text(
        json.dumps({"skills": {"task-work": {"role": "internal", "model_invocable": False}}, "calls": []}),
        encoding="utf-8",
    )
    (src / ".gitignore").write_text("# repo-template:begin\n.scratch/\n# repo-template:end\n", encoding="utf-8")
    (src / "AGENTS.md").write_text("P\n\n<!-- repo-template:begin -->\nT\n<!-- repo-template:end -->\n", encoding="utf-8")
    _git(src, "init", "-b", "main")
    _git(src, "config", "user.email", "t@e.c")
    _git(src, "config", "user.name", "T")
    _git(src, "add", "-A")
    _git(src, "commit", "-m", "src")

    root = _v3_consumer(tmp_path)
    configure_project_verification(root)
    (root / ".repo_template/skills/registry.json").write_text(
        json.dumps({"skills": {"task-work": {"role": "internal", "model_invocable": False}}, "calls": []}),
        encoding="utf-8",
    )
    state_file(root, "sync_state.json").write_text(
        json.dumps({"template_source": {"kind": "path", "value": str(src)}, "last_synced_commit": None, "user_prompts": []}),
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "configure policy")

    bak = state_file(root, "ledger.jsonl.bak.20261201")
    bak_bytes = bak.read_bytes()
    install_fake_md_kx(tmp_path, monkeypatch)

    fired = {"called": False, "deleted_before_rollback": False}

    def boom(*_a, **_kw):
        fired["called"] = True
        fired["deleted_before_rollback"] = not bak.exists()
        raise OSError("injected post-migration failure")

    monkeypatch.setattr("repo_services.sync.apply.validate_sync_result", boom)
    sync = ctx.SyncContext.for_consumer(root)
    assert cmd_apply(argparse.Namespace(sync=sync, skip_tests=True, decisions={})) == 1
    assert fired["called"] is True
    assert fired["deleted_before_rollback"] is True
    assert bak.is_file() and bak.read_bytes() == bak_bytes


def test_preflight_blocks_unmerged_task_branch_without_worktree(tmp_path: Path, monkeypatch) -> None:
    """P1 #3 / #67：无 worktree 但存在未合入 task 分支时，sync_preflight 与 cmd_apply 均须阻断且零写入。"""
    import argparse
    from git_repo_support import install_fake_md_kx
    from review_support import configure_project_verification
    from repo_services.sync.apply import cmd_apply
    from repo_services.sync.preflight import build_sync_plan

    root = _v3_consumer(tmp_path)
    configure_project_verification(root)
    state_file(root, "sync_state.json").write_text(
        json.dumps({"template_source": {"kind": "path", "value": str(FACTORY_ROOT / "repo")}, "last_synced_commit": None, "user_prompts": []}),
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "configure policy")

    # 建一条待合的 task 分支（无 worktree），并打同名 tag 覆盖 #12
    _git(root, "checkout", "-b", "t0009_awaiting_merge")
    (root / "pending_feature.txt").write_text("awaiting merge\n", encoding="utf-8")
    _git(root, "add", "pending_feature.txt")
    _git(root, "commit", "-m", "done task awaiting integrate")
    _git(root, "tag", "t0009_awaiting_merge")
    _git(root, "checkout", "main")

    sync = ctx.SyncContext.for_consumer(root)
    result = build_sync_plan(FACTORY_ROOT / "repo", sync)
    assert result.error is not None
    assert "t0009_awaiting_merge" in result.error

    # #67：cmd_apply 真实入口也必须阻断且工作区保持零写入
    install_fake_md_kx(tmp_path, monkeypatch)
    assert cmd_apply(argparse.Namespace(sync=sync, skip_tests=True, decisions={}, allow_dirty_source=True)) == 1
    assert _git(root, "status", "--porcelain").stdout.strip() == ""

    # 合入后不再阻断该分支
    _git(root, "merge", "--no-ff", "t0009_awaiting_merge", "-m", "merge t0009")
    result_after = build_sync_plan(FACTORY_ROOT / "repo", sync)
    assert not result_after.error or "t0009_awaiting_merge" not in result_after.error


@pytest.mark.parametrize("bad_tasks,keyword", [
    ("[t0099]", "不存在的 task"),
    ("[bad_token]", "非法项"),
    ("[t0001, t0001]", "重复项"),
])
def test_v4_cleanup_rejects_dangling_or_invalid_spec_tasks_without_mutating(
    tmp_path: Path, bad_tasks: str, keyword: str,
) -> None:
    """P2 #6：旧 spec tasks 含悬空或非法条目时 fail-closed 拒绝，不静默丢弃关联。"""
    root = _v3_consumer(tmp_path)
    spec = root / "docs/specs/auth.md"
    raw = f"---\nslug: auth\nstatus: active\ntasks: {bad_tasks}\n---\n\n# Auth\n"
    spec.write_text(raw, encoding="utf-8")
    _git(root, "add", "docs/specs/auth.md")
    _git(root, "commit", "-m", "bad spec tasks")

    sync = ctx.SyncContext.for_consumer(root)
    with pytest.raises(ctx.SyncError, match=keyword):
        migrate_v4(sync, write=True)
    assert spec.read_text(encoding="utf-8") == raw


def test_v4_cleanup_security_and_migration_edge_cases(tmp_path: Path) -> None:
    """#9/#10/#11/#13/#14/#15/#18/#19/#20/#21/#22/#23/#25/#26/#32 全面回归。"""
    from repo_persistence import id_scan
    from repo_persistence.transaction_store import SYNC_TRANSACTION_DIR, state_transaction
    from repo_services.sync.preflight import build_sync_plan
    from repo_services.sync.reviews_migration import migrate_reviews, reviews_migration_status
    from repo_services.sync.v4_cleanup_migration import (
        _malformed_ledger_lines,
        _managed_claude_links,
        unmerged_task_branches,
        validate_current_entities,
    )

    # #10：repo/.gitignore 保留 .commandcode/
    assert ".commandcode/" in (FACTORY_ROOT / "repo/.gitignore").read_text(encoding="utf-8").splitlines()

    # #15/#21：_malformed_ledger_lines 保留 U+2028，对非对象或空 event fail-closed
    ledger_ok = tmp_path / "l_ok.jsonl"
    ledger_ok.write_text(
        json.dumps({"event": "reserve", "note": "a\u2028b"}, ensure_ascii=False) + "\n"
        + json.dumps({"note": "legacy missing event"}) + "\n",
        encoding="utf-8",
    )
    kept, dropped = _malformed_ledger_lines(ledger_ok)
    assert len(kept) == 1 and dropped == 1 and "\u2028" in kept[0]

    for bad_line in ("[]\n", '{"event": ""}\n', '{"event": null}\n'):
        bad_p = tmp_path / "l_bad.jsonl"
        bad_p.write_text(bad_line, encoding="utf-8")
        with pytest.raises(ctx.SyncError):
            _malformed_ledger_lines(bad_p)

    # #9：.claude/skills 为软链时拒绝跟随清理
    root = _v3_consumer(tmp_path)
    outside_dir = tmp_path / "outside_claude"
    outside_dir.mkdir()
    outside_link = outside_dir / "task-work"
    outside_link.symlink_to(root / ".repo_template/skills/task-work")
    import shutil
    shutil.rmtree(root / ".claude/skills")
    (root / ".claude/skills").symlink_to(outside_dir)
    sync = ctx.SyncContext.for_consumer(root)
    with pytest.raises(ctx.SyncError, match="软链"):
        _managed_claude_links(sync)
    (root / ".claude/skills").unlink()
    (root / ".claude/skills").mkdir()

    # #23 + #32：v3 task.md `- 关联 spec：docs/specs/extra_spec.md` 迁移入 progress.md，旧模板文案同步升级
    (root / "docs/specs/extra_spec.md").write_text(
        "---\nslug: extra_spec\nstatus: active\n---\n\n# Extra\n", encoding="utf-8"
    )
    (root / "docs/tasks/t0001_login/task.md").write_text(
        "# Task spec\n\n## 上下文区\n\n- 关联 spec：docs/specs/extra_spec.md\n", encoding="utf-8"
    )
    prog = root / "docs/tasks/t0001_login/progress.md"
    prog.write_text(
        prog.read_text(encoding="utf-8")
        + "\n### 长期文档闭环\n\n"
        + "在 active spec 的 front matter `tasks` 清单中登记当前 tid（`task.py specs --json`）；"
        + "无长期 spec 变更时写 `- specs_index: not_applicable: 具体原因`。"
        + "正式 spike 须有 report、现存 finding、采纳结论、后续 tid 或无需后续理由；finish 会检查这些引用。\n",
        encoding="utf-8",
    )

    # #11：模拟活动事务中突然新增未登记 .bak 文件 -> TOCTOU 阻断
    txn = state_transaction(root, SYNC_TRANSACTION_DIR)
    txn.begin([".repo_template/entity_schema.json"], state_paths=["goal_queue.json", "ledger.jsonl"])
    new_bak = state_file(root, "ledger.jsonl.bak.late")
    new_bak.write_text("late\n", encoding="utf-8")
    with pytest.raises(ctx.SyncError, match="TOCTOU"):
        migrate_v4(sync, write=True)
    assert new_bak.exists()
    new_bak.unlink()
    txn.rollback(automatic=True)

    # 正常执行迁移
    migrate_v4(sync, write=True)
    fm_after, body_after = parse_front_matter(prog)
    assert "auth" in fm_after["spec"] and "extra_spec" in fm_after["spec"]
    assert "front matter `spec` 字段填写" in body_after
    assert "front matter `tasks` 清单" not in body_after

    # #22：docs/archive/reviews/.gitkeep 退役清理
    arch_rev = root / "docs/archive/reviews"
    arch_rev.mkdir(parents=True)
    (arch_rev / ".gitkeep").write_text("", encoding="utf-8")
    assert any(".gitkeep" in item for item in reviews_migration_status(sync))
    migrate_reviews(sync, write=True)
    assert not arch_rev.exists()

    # #14：含历史 v1/v2 分支的 v4 仓不得阻断 id_scan.scan_max_id
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "v4 upgraded")
    _git(root, "checkout", "-b", "legacy_v2_branch")
    (root / ".repo_template/entity_schema.json").write_text(
        json.dumps({"version": 2, "entities": {}}, indent=2) + "\n", encoding="utf-8"
    )
    _git(root, "add", ".repo_template/entity_schema.json")
    _git(root, "commit", "-m", "legacy v2 schema")
    _git(root, "checkout", "main")
    assert id_scan.scan_max_id(root, "t") >= 1

    # #13：检出到 task 分支时，unmerged_task_branches 仍以默认分支 main 为比较基准并检出该分支
    _git(root, "checkout", "-b", "t0012_on_head")
    (root / "x.txt").write_text("x\n", encoding="utf-8")
    _git(root, "add", "x.txt")
    _git(root, "commit", "-m", "wip task")
    assert "t0012_on_head" in unmerged_task_branches(sync)
    _git(root, "checkout", "main")
    _git(root, "branch", "-D", "t0012_on_head")

    # #18/#19/#20/#25/#26：校验 finding 元数据、spike slug、软链 progress.md、非终态引用 retired spec
    (root / "docs/findings").mkdir(exist_ok=True)
    bad_finding = root / "docs/findings/d0001_mismatch.md"
    bad_finding.write_text("---\ndid: d0001\nslug: wrong\ncreated_at: 2026-01-01T00:00:00+08:00\n---\n# d0001\n", encoding="utf-8")
    with pytest.raises(ctx.SyncError, match="slug"):
        validate_current_entities(sync)
    bad_finding.unlink()

    bad_spike = root / "docs/spikes/s0001_expected"
    bad_spike.mkdir(parents=True)
    (bad_spike / "report.md").write_text(
        "---\nsid: s0001\nslug: different\nstatus: active\ncreated_at: 2026-01-01T00:00:00+08:00\n---\n# s0001\n",
        encoding="utf-8",
    )
    with pytest.raises(Exception, match="slug"):
        validate_current_entities(sync)
    shutil.rmtree(bad_spike)

    # #25/#26：非终态引用 retired spec 阻断；终态 done 引用 retired spec 放行
    (root / "docs/specs/billing.md").write_text(
        "---\nslug: billing\nstatus: retired\n---\n\n# Billing\n", encoding="utf-8"
    )
    with pytest.raises(ctx.SyncError, match="已退役 spec"):
        validate_current_entities(sync)
    from repo_persistence.markdown import write_front_matter
    fm_done, body_done = parse_front_matter(prog)
    fm_done["status"] = "done"
    fm_done["delivery_mode"] = "direct"
    fm_done["review_level"] = ""
    write_front_matter(prog, fm_done, body_done)
    validate_current_entities(sync)

    # #17：sync plan 在 v4 仓只读阶段即拦损坏 finding
    bad_finding.write_text("# missing front matter\n", encoding="utf-8")
    pf = build_sync_plan(FACTORY_ROOT / "repo", sync)
    assert pf.error is not None and "finding" in pf.error
    bad_finding.unlink()

    # R2 #18：已是 v4 仓后用户通过 edit 清空 spec，后续同步不得再从旧 task.md 写回关联
    fm_clear, body_clear = parse_front_matter(prog)
    fm_clear["spec"] = ""
    write_front_matter(prog, fm_clear, body_clear)
    assert v4_migration_status(sync) == []
    migrate_v4(sync, write=True)
    assert parse_front_matter(prog)[0]["spec"] == ""


def test_v3_task_md_spec_extraction_ignores_code_blocks_and_other_sections(tmp_path: Path) -> None:
    """R2 #19：v3 迁移提取 task.md `- 关联 spec：` 只读 `## 上下文区` 可见正文，忽略围栏代码块与其他章节示例。"""
    root = _v3_consumer(tmp_path)
    (root / "docs/tasks/t0002_other/task.md").write_text(
        "# Task spec\n\n"
        "## 背景\n\n"
        "- 关联 spec：docs/specs/nonexistent_in_bg.md\n\n"
        "## 上下文区\n\n"
        "```markdown\n"
        "- 关联 spec：docs/specs/nonexistent_in_code.md\n"
        "```\n\n"
        "> - 关联 spec：docs/specs/nonexistent_in_quote.md\n\n"
        "- 关联 spec：docs/specs/auth.md\n",
        encoding="utf-8",
    )
    sync = ctx.SyncContext.for_consumer(root)
    migrate_v4(sync, write=True)
    fm2, _ = parse_front_matter(root / "docs/tasks/t0002_other/progress.md")
    assert fm2["spec"] == "auth"


def test_validate_current_entities_ignores_staging_tmp_in_tasks(tmp_path: Path) -> None:
    """validate_current_entities 忽略 docs/tasks/.tmp_* staging 目录，仍拒绝 .tmp_* 软链。"""
    from repo_services.sync.v4_cleanup_migration import validate_current_entities

    root = _v3_consumer(tmp_path)
    sync = ctx.SyncContext.for_consumer(root)
    migrate_v4(sync, write=True)

    staging = root / "docs/tasks/.tmp_t0003_staged_deadbeef"
    staging.mkdir()
    (staging / "task.md").symlink_to(root / "docs/specs/auth.md")
    validate_current_entities(sync)

    (root / "docs/tasks/.tmp_link_dir").symlink_to(staging)
    with pytest.raises(ctx.SyncError, match="软链"):
        validate_current_entities(sync)

