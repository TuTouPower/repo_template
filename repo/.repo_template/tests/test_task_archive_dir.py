"""task.py 目录扫描与原位状态一致性及 6 态生命周期契约。"""
import json
import re
import shutil
import sys
from pathlib import Path

from repo_services import execution_service as lifecycle_execution_service
from repo_services import task_query_service as lifecycle_task_query_service
from repo_services import task_service as lifecycle_task_service
from repo_services import task_state_service as lifecycle_task_state_service

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import pytest
from git_env_support import git_run as _git
from git_env_support import init_repo
from repo_persistence import context as ctx
from repo_persistence.context import RepoContext
from repo_services import worktrees as worktrees
from repo_persistence.context import TaskDataError
from repo_persistence.markdown import parse_front_matter, write_front_matter
from repo_persistence.task_store import scan_tasks
from review_support import configure_project_verification

pytestmark = pytest.mark.contract

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "docs" / "task_template"
SCHEMA_FILE = Path(__file__).resolve().parents[1] / "entity_schema.json"


@pytest.fixture
def fake_repo(tmp_path):
    """把 task.py 全局路径指向 tmp_path 下临时目录，并建空模板目录。"""
    tasks = tmp_path / "docs" / "tasks"
    template = tasks / "task_template"
    tasks.mkdir(parents=True)
    template.mkdir()
    configure_project_verification(tmp_path)
    # 模板目录必须含 progress.md，scan_tasks 跳过 task_template/
    write_front_matter(
        template / "progress.md",
        {"tid": "t0000", "slug": "example", "status": "todo"},
        "模板正文\n",
    )
    return tmp_path


@pytest.fixture
def repo_ctx(fake_repo):
    return RepoContext.for_root(fake_repo)


def _docs_snapshot(root: Path) -> set[str]:
    """docs/ 全树文件集合快照（含目录），用于验证只读命令零派生写入。"""
    docs = root / "docs"
    if not docs.is_dir():
        return set()
    return {p.relative_to(root).as_posix() for p in docs.rglob("*")}


def _make_task(tasks_dir, tid, slug, status):
    d = tasks_dir / f"{tid}_{slug}"
    d.mkdir(parents=True)
    fm = {
        "tid": tid,
        "slug": slug,
        "title": slug,
        "kind": "entry",
        "created_at": "2026-01-01T00:00:00+08:00",
        "created_at_source": "manual",
        "status": status,
        "delivery_mode": "standard" if status == "done" else "",
        "resolution": "obsolete" if status == "dropped" else "",
        "branch": f"{tid}_{slug}" if status in ("active", "done") else "",
        "worktree": f"../{tasks_dir.parents[1].name}_{tid}" if status == "active" else "",
        "review_level": "" if status in ctx.UNSCHEDULED_STATUSES else "single",
        "review_limit": 2,
        "verify_limit": 2,
        "diff_anchor": "abc1234" if status in ("active", "done") else "",
        "spec_source_sha": "def5678" if status in ("active", "done") else "",
        "depends_on": "",
        "conflicts_with": "",
        "note": "reason" if status in ("parked", "dropped") else "",
    }
    write_front_matter(
        d / "progress.md",
        fm,
        "body\n\n- specs_index: not_applicable: isolated archive lifecycle test\n",
    )
    (d / "task.md").write_text("# isolated task\n", encoding="utf-8")
    return d


def test_scan_empty(fake_repo, repo_ctx):
    assert scan_tasks(repo=repo_ctx) == []


def test_scan_finds_active_task(fake_repo, repo_ctx):
    _make_task(repo_ctx.tasks_dir, "t0001", "alpha", "active")
    rows = scan_tasks(repo=repo_ctx)
    assert len(rows) == 1
    assert rows[0]["tid"] == "t0001"
    assert rows[0]["status"] == "active"


def test_scan_finds_done_and_dropped_tasks(fake_repo, repo_ctx):
    _make_task(repo_ctx.tasks_dir, "t0002", "beta", "done")
    _make_task(repo_ctx.tasks_dir, "t0003", "gamma", "dropped")
    rows = scan_tasks(repo=repo_ctx)
    assert len(rows) == 2
    assert [(r["tid"], r["status"]) for r in rows] == [("t0002", "done"), ("t0003", "dropped")]


def test_scan_rejects_invalid_tid(fake_repo, repo_ctx):
    _make_task(repo_ctx.tasks_dir, "x99", "bad", "todo")
    with pytest.raises(TaskDataError, match="tid 非法"):
        scan_tasks(repo=repo_ctx)


def test_scan_rejects_dirname_mismatch(fake_repo, repo_ctx):
    d = repo_ctx.tasks_dir / "t0003_wrong"
    d.mkdir()
    write_front_matter(
        d / "progress.md",
        {"tid": "t0003", "slug": "right", "status": "todo"},
        "x\n",
    )
    with pytest.raises(TaskDataError, match="目录名与 front matter 不符"):
        scan_tasks(repo=repo_ctx)


def test_scan_rejects_invalid_status(fake_repo, repo_ctx):
    _make_task(repo_ctx.tasks_dir, "t0004", "gamma", "weird")
    with pytest.raises(TaskDataError, match="status 非法"):
        scan_tasks(repo=repo_ctx)


def test_scan_all_valid_statuses_in_tasks_dir(fake_repo, repo_ctx):
    _make_task(repo_ctx.tasks_dir, "t0001", "a", "draft")
    _make_task(repo_ctx.tasks_dir, "t0002", "b", "parked")
    _make_task(repo_ctx.tasks_dir, "t0003", "c", "todo")
    _make_task(repo_ctx.tasks_dir, "t0004", "d", "active")
    _make_task(repo_ctx.tasks_dir, "t0005", "e", "done")
    _make_task(repo_ctx.tasks_dir, "t0006", "f", "dropped")
    rows = scan_tasks(repo=repo_ctx)
    assert [(r["tid"], r["status"]) for r in rows] == [
        ("t0001", "draft"),
        ("t0002", "parked"),
        ("t0003", "todo"),
        ("t0004", "active"),
        ("t0005", "done"),
        ("t0006", "dropped"),
    ]


def test_scan_accepts_done_in_tasks_dir(fake_repo, repo_ctx):
    _make_task(repo_ctx.tasks_dir, "t0007", "zeta", "done")
    rows = scan_tasks(repo=repo_ctx)
    assert [(row["tid"], row["status"], row["dir"]) for row in rows] == [
        ("t0007", "done", "docs/tasks/t0007_zeta")
    ]


def test_scan_accepts_dropped_in_tasks_dir(fake_repo, repo_ctx):
    _make_task(repo_ctx.tasks_dir, "t0008", "eta", "dropped")
    rows = scan_tasks(repo=repo_ctx)
    assert [(row["tid"], row["status"], row["dir"]) for row in rows] == [
        ("t0008", "dropped", "docs/tasks/t0008_eta")
    ]


def test_scan_detects_dup_tid(fake_repo, repo_ctx):
    _make_task(repo_ctx.tasks_dir, "t0006", "eps", "todo")
    d = repo_ctx.tasks_dir / "t0006_dup"
    d.mkdir()
    write_front_matter(
        d / "progress.md",
        {
            "tid": "t0006", "slug": "dup", "title": "dup", "kind": "entry",
            "status": "done", "delivery_mode": "standard", "review_level": "single",
            "branch": "t0006_dup", "diff_anchor": "abc1234", "spec_source_sha": "def5678",
        },
        "x\n",
    )
    with pytest.raises(TaskDataError, match="重复 tid"):
        scan_tasks(repo=repo_ctx)


def test_scan_orders_by_tid_numerically(fake_repo, repo_ctx):
    _make_task(repo_ctx.tasks_dir, "t0010", "ten", "todo")
    _make_task(repo_ctx.tasks_dir, "t0002", "two", "todo")
    _make_task(repo_ctx.tasks_dir, "t0100", "hundred", "todo")
    rows = scan_tasks(repo=repo_ctx)
    tids = [r["tid"] for r in rows]
    assert tids == ["t0002", "t0010", "t0100"]


def test_unlink_managed_links_only_removes_script_links(fake_repo, repo_ctx):
    source = fake_repo / ".env"
    source.write_text("secret", encoding="utf-8")
    worktree = fake_repo / "worktree"
    worktree.mkdir()

    assert worktrees.link_local_files(worktree, repo=repo_ctx) == [".env"]
    managed = worktree / ".env"
    assert worktrees.is_managed_link(worktree, managed, repo=repo_ctx)

    nested = worktree / "config"
    nested.mkdir()
    other = fake_repo / "other.env"
    other.write_text("other", encoding="utf-8")
    unmanaged = nested / ".env"
    unmanaged.symlink_to(other)
    assert not worktrees.is_managed_link(worktree, unmanaged, repo=repo_ctx)

    worktrees.unlink_managed_links(worktree, repo=repo_ctx)
    assert not managed.is_symlink()
    assert unmanaged.is_symlink()


def test_managed_env_link_stays_identifiable_after_source_removed(fake_repo, repo_ctx):
    source = fake_repo / ".env"
    source.write_text("secret", encoding="utf-8")
    worktree = fake_repo / "worktree"
    worktree.mkdir()
    worktrees.link_local_files(worktree, repo=repo_ctx)
    source.unlink()

    link = worktree / ".env"
    assert worktrees.is_managed_link(worktree, link, repo=repo_ctx)
    worktrees.unlink_managed_links(worktree, repo=repo_ctx)
    assert not link.is_symlink()


def test_link_local_files_does_not_query_git_worktrees(fake_repo, repo_ctx, monkeypatch):
    """链接本地配置不依赖 git worktree 发现：临时目录落在 git 仓库内也必须判绿。"""
    def forbidden():
        raise AssertionError("link_local_files 不应查询 git worktree 登记表")

    monkeypatch.setattr(worktrees, "worktree_paths", forbidden)
    source = fake_repo / ".env"
    source.write_text("secret", encoding="utf-8")
    worktree = fake_repo / "worktree"
    worktree.mkdir()
    assert worktrees.link_local_files(worktree, repo=repo_ctx) == [".env"]


def test_link_local_files_skips_sources_inside_target_worktree(fake_repo, repo_ctx):
    """目标 worktree 落在主仓内时，其内部的 .env 不得被当成主仓源链入。"""
    source = fake_repo / ".env"
    source.write_text("secret", encoding="utf-8")
    worktree = fake_repo / "worktree"
    worktree.mkdir()
    nested = worktree / "nested"
    nested.mkdir()
    (nested / ".env").write_text("nested", encoding="utf-8")

    assert worktrees.link_local_files(worktree, repo=repo_ctx) == [".env"]
    assert not (worktree / "nested" / ".env").is_symlink()


def test_close_task_in_place_drop(fake_repo, repo_ctx, monkeypatch):
    """drop 原位写 status: dropped 与 resolution，目录保留在 docs/tasks/{tid}_{slug}。"""
    import argparse

    d = _make_task(repo_ctx.tasks_dir, "t0001", "alpha", "active")
    write_front_matter(
        d / "progress.md",
        {
            "tid": "t0001", "slug": "alpha", "title": "alpha", "kind": "entry",
            "status": "active", "review_level": "single",
            "branch": "t0001_alpha", "diff_anchor": "abc1234", "spec_source_sha": "def5678",
            "worktree": f"../{fake_repo.name}_t0001", "note": "original note",
        },
        "body\n",
    )
    monkeypatch.setattr(lifecycle_execution_service, "require_own_task_worktree", lambda fm, **kwargs: None)
    monkeypatch.setattr(lifecycle_execution_service, "in_own_task_worktree", lambda fm, **kwargs: False)
    monkeypatch.setattr(lifecycle_execution_service, "remove_worktree", lambda wt, **kw: (True, ""))

    lifecycle_execution_service._close_task(
        argparse.Namespace(tid="t0001", resolution="obsolete"),
        "dropped",
        "dropped: reason",
        repo=repo_ctx,
        resolution="obsolete",
    )
    fm, _ = parse_front_matter(d / "progress.md", repo=repo_ctx)
    assert fm["status"] == "dropped"
    assert fm["resolution"] == "obsolete"
    assert "dropped: reason" in fm["note"]
    assert d.is_dir()
    rows = scan_tasks(repo=repo_ctx)
    assert len(rows) == 1
    assert rows[0]["status"] == "dropped"
    assert rows[0]["dir"] == "docs/tasks/t0001_alpha"


def test_list_is_readonly_and_never_writes_index(tmp_path, capsys):
    """A14：task 文件是唯一权威；list 只读，不生成任何派生索引文件（DS L294）。"""
    import argparse

    repo, rctx = _init_lifecycle_git_repo(tmp_path)
    _make_task(rctx.tasks_dir, "t0001", "alpha", "todo")
    before = _docs_snapshot(repo)
    lifecycle_task_query_service.cmd_list(argparse.Namespace(status=None, ref=None, json=False, repo=rctx))
    capsys.readouterr()
    assert _docs_snapshot(repo) == before
    assert not (repo / "docs" / "tasks_index.json").exists()
    assert not (repo / "docs/archive/tasks_index.json").exists()


def test_list_json_exports_to_stdout_without_writing(tmp_path, capsys):
    """A14：机器可读导出只到 stdout，不落盘（DS L294）。"""
    import argparse

    repo, rctx = _init_lifecycle_git_repo(tmp_path)
    _make_task(rctx.tasks_dir, "t0001", "alpha", "todo")
    before = _docs_snapshot(repo)
    lifecycle_task_query_service.cmd_list(argparse.Namespace(status=None, ref=None, json=True, repo=rctx))
    payload = json.loads(capsys.readouterr().out)
    assert [task["tid"] for task in payload["tasks"]] == ["t0001"]
    assert _docs_snapshot(repo) == before
    assert not (repo / "docs" / "tasks_index.json").exists()
    assert not (repo / "docs/archive/tasks_index.json").exists()


def test_close_task_in_place_done(fake_repo, repo_ctx, monkeypatch):
    """done 原位写 status: done 与 delivery_mode，目录保留在 docs/tasks/{tid}_{slug}。"""
    import argparse

    d = _make_task(repo_ctx.tasks_dir, "t0001", "alpha", "active")
    write_front_matter(
        d / "progress.md",
        {
            "tid": "t0001", "slug": "alpha", "title": "alpha", "kind": "entry",
            "status": "active", "review_level": "single",
            "branch": "t0001_alpha", "diff_anchor": "abc1234", "spec_source_sha": "def5678",
            "worktree": f"../{fake_repo.name}_t0001", "note": "base note",
        },
        "body\n",
    )
    monkeypatch.setattr(lifecycle_execution_service, "require_own_task_worktree", lambda fm, **kwargs: None)
    monkeypatch.setattr(lifecycle_execution_service, "in_own_task_worktree", lambda fm, **kwargs: True)
    monkeypatch.setattr(lifecycle_execution_service, "check_done_ready", lambda tid, d, repo=None: None)

    lifecycle_execution_service._close_task(argparse.Namespace(tid="t0001"), "done", None, repo=repo_ctx)

    fm, _ = parse_front_matter(d / "progress.md", repo=repo_ctx)
    assert fm["status"] == "done"
    assert fm["delivery_mode"] == "standard"
    assert d.is_dir()
    rows = scan_tasks(repo=repo_ctx)
    assert len(rows) == 1
    assert rows[0]["status"] == "done"
    assert rows[0]["dir"] == "docs/tasks/t0001_alpha"


def _init_lifecycle_git_repo(tmp_path: Path) -> tuple[Path, RepoContext]:
    repo = init_repo(tmp_path / "git_repo")
    tpl_dst = repo / ".repo_template" / "docs" / "task_template"
    shutil.copytree(TEMPLATE_DIR, tpl_dst)
    shutil.copy2(SCHEMA_FILE, repo / ".repo_template" / "entity_schema.json")
    scripts_src = Path(__file__).resolve().parents[1] / "scripts"
    scripts_dst = repo / ".repo_template" / "scripts"
    scripts_dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(scripts_src / "md_format.py", scripts_dst / "md_format.py")
    shutil.copy2(scripts_src / "_runtime.py", scripts_dst / "_runtime.py")
    shutil.copy2(Path(__file__).resolve().parents[2] / ".md_kx.toml", repo / ".md_kx.toml")
    configure_project_verification(repo)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: init repo")
    return repo, RepoContext.for_root(repo)


def test_draft_park_revive_promote_drop_and_rewind_lifecycle(tmp_path, capsys):
    import argparse

    repo, rctx = _init_lifecycle_git_repo(tmp_path)

    # 1. add --draft --kind bug -> draft
    lifecycle_task_service.cmd_add(argparse.Namespace(
        title="修复空指针", slug="fix_npe", draft=True, kind="bug",
        note="initial bug note", review_level=None, repo=rctx,
    ))
    capsys.readouterr()
    t1_dir = repo / "docs/tasks/t0001_fix_npe"
    fm1, body1 = parse_front_matter(t1_dir / "progress.md", repo=rctx)
    assert fm1["status"] == "draft"
    assert fm1["kind"] == "bug"
    assert "## 问题 / 需求契约" not in (t1_dir / "task.md").read_text(encoding="utf-8")

    # 2. park & revive
    lifecycle_task_service.cmd_park(argparse.Namespace(tid="t0001", reason="wait upstream", repo=rctx))
    fm1, body1 = parse_front_matter(t1_dir / "progress.md", repo=rctx)
    assert fm1["status"] == "parked"
    assert fm1["note"] == "wait upstream"
    assert "parked: wait upstream" in body1

    lifecycle_task_service.cmd_revive(argparse.Namespace(tid="t0001", note="ready again", repo=rctx))
    fm1, _ = parse_front_matter(t1_dir / "progress.md", repo=rctx)
    assert fm1["status"] == "draft"
    assert fm1["note"] == "ready again"

    # 3. promote --scaffold keeps draft; filling contract then promote -> todo
    lifecycle_task_service.cmd_promote(argparse.Namespace(tid="t0001", scaffold=True, review_level=None, repo=rctx))
    fm1, _ = parse_front_matter(t1_dir / "progress.md", repo=rctx)
    assert fm1["status"] == "draft"
    spec_text = (t1_dir / "task.md").read_text(encoding="utf-8")
    assert "## 契约区" in spec_text
    assert "## 上下文区" in spec_text

    # 在脚手架产物上原位填实契约（保留 # Task spec 与 3 个固定规范块），再正式 promote
    filled_spec = (
        spec_text.replace("- 关联 spec：{spec 路径；无关联写“无”}", "- 关联 spec：无")
        .replace("- 来源：{来源 tid / finding_id；无外部来源写「无」}", "- 来源：无")
        .replace("AC-0000：", "AC-0001：")
        .replace("- AC-0000：{不可测原因与替代验证方式}", "全部 AC 可自动测试")
    )
    filled_spec = re.sub(r"\{[^{}\n]+\}", "已确认行为", filled_spec)
    (t1_dir / "task.md").write_text(filled_spec, encoding="utf-8")
    _, b1 = parse_front_matter(t1_dir / "progress.md", repo=rctx)
    write_front_matter(
        t1_dir / "progress.md",
        fm1,
        b1.rstrip() + "\n\n- specs_index: not_applicable: isolated lifecycle contract test\n",
    )
    lifecycle_task_service.cmd_promote(argparse.Namespace(tid="t0001", scaffold=False, review_level="full", repo=rctx))
    fm1, _ = parse_front_matter(t1_dir / "progress.md", repo=rctx)
    assert fm1["status"] == "todo"
    assert fm1["review_level"] == "full"

    # 4. drop --resolution & rewind -> draft / todo
    lifecycle_task_state_service.cmd_drop(argparse.Namespace(
        tid="t0001", resolution="duplicate", reason="dup with existing fix", repo=rctx,
    ))
    fm1, _ = parse_front_matter(t1_dir / "progress.md", repo=rctx)
    assert fm1["status"] == "dropped"
    assert fm1["resolution"] == "duplicate"

    lifecycle_task_state_service.cmd_rewind(argparse.Namespace(tid="t0001", to="draft", yes=True, reason="reopen as draft", repo=rctx))
    fm1, _ = parse_front_matter(t1_dir / "progress.md", repo=rctx)
    assert fm1["status"] == "draft"
    assert fm1["resolution"] == ""

    lifecycle_task_state_service.cmd_drop(argparse.Namespace(tid="t0001", resolution="obsolete", reason="obsolete again", repo=rctx))
    lifecycle_task_state_service.cmd_rewind(argparse.Namespace(tid="t0001", to="todo", yes=True, reason="reopen as todo", repo=rctx))
    fm1, _ = parse_front_matter(t1_dir / "progress.md", repo=rctx)
    assert fm1["status"] == "todo"
    assert fm1["resolution"] == ""


def test_finish_direct_commits_draft_on_default_branch(tmp_path):
    import argparse

    repo, rctx = _init_lifecycle_git_repo(tmp_path)
    lifecycle_task_service.cmd_add(argparse.Namespace(
        title="直修常量", slug="direct_const", draft=True, kind="bug",
        note="", review_level=None, repo=rctx,
    ))
    task_dir = repo / "docs/tasks/t0001_direct_const"
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: record draft t0001")

    # 在主仓默认分支原位填实草稿 task.md、修改实现并更新 progress.md
    from repo_persistence import markdown_format as md_format

    draft_spec = (task_dir / "task.md").read_text(encoding="utf-8")
    (task_dir / "task.md").write_text(re.sub(r"\{[^{}\n]+\}", "已确认", draft_spec), encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    fm, body = parse_front_matter(task_dir / "progress.md", repo=rctx)
    body = (
        body.replace("- 结果：全部满足 / 未满足", "- 结果：全部满足")
        .replace("- 测试：待执行时填写", "- 测试：pytest -q -> 1 passed")
        .replace("- 黑盒：待执行时填写", "- 黑盒：python3 -c 'import app; assert app.VALUE == 2'")
        .replace("- review：待执行时填写", "- review：直修豁免")
        .replace("- 待执行时填写；遗留只写引用，不复制正文", "- 将 VALUE 更新为 2。")
        .rstrip()
        + "\n\n- specs_index: not_applicable: direct fix trivial constant\n"
    )
    write_front_matter(task_dir / "progress.md", fm, body)
    md_format.format_paths(
        ["docs/tasks/t0001_direct_const/task.md", "docs/tasks/t0001_direct_const/progress.md"],
        repo=rctx, check=False,
    )

    msg = tmp_path / "commit_msg.txt"
    msg.write_text("fix(app): bump VALUE to 2 (t0001)\n", encoding="utf-8")
    lifecycle_execution_service.cmd_finish(argparse.Namespace(
        tid="t0001", direct=True, owner_id=None, message_file=str(msg), repo=rctx,
    ))

    fm_done, _ = parse_front_matter(task_dir / "progress.md", repo=rctx)
    assert fm_done["status"] == "done"
    assert fm_done["delivery_mode"] == "direct"
    handoff = json.loads((task_dir / "handoff.json").read_text(encoding="utf-8"))
    assert handoff["tid"] == "t0001"
    assert handoff["delivery_mode"] == "direct"
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""


def test_scan_ignores_staging_tmp_directories(fake_repo, repo_ctx):
    """崩溃残留或进行中的 .tmp_* staging 目录不污染 scan_tasks，非法名称仍被拒绝。"""
    _make_task(repo_ctx.tasks_dir, "t0001", "alpha", "todo")
    stale_staging = repo_ctx.tasks_dir / ".tmp_t0002_beta_deadbeef"
    stale_staging.mkdir()
    (stale_staging / "task.md").write_text("# incomplete\n", encoding="utf-8")

    rows = scan_tasks(repo=repo_ctx)
    assert [row["tid"] for row in rows] == ["t0001"]

    bad_dir = repo_ctx.tasks_dir / "x99_bad"
    bad_dir.mkdir()
    with pytest.raises(TaskDataError, match="缺 progress.md"):
        scan_tasks(repo=repo_ctx)


def test_add_publishes_task_atomically_without_partial_window(tmp_path, monkeypatch, capsys):
    """cmd_add 发布瞬间前目标路径不存在、scan_tasks 不受 staging 影响；发布后即完整就绪。"""
    import argparse
    import os
    from repo_persistence import id_scan

    repo, rctx = _init_lifecycle_git_repo(tmp_path)
    (repo / "docs/tasks/.tmp_t0001_crashed_00001111").mkdir(parents=True)
    target = repo / "docs/tasks/t0001_atomic_demo"
    snapshots: list[tuple[bool, list[str], str]] = []
    real_replace = os.replace

    def spy_replace(src, dst, *args, **kwargs):
        if Path(dst) == target:
            src_fm, _ = parse_front_matter(Path(src) / "progress.md")
            snapshots.append((
                target.exists(),
                [row["tid"] for row in scan_tasks(repo=rctx)],
                src_fm["created_at"],
            ))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(id_scan.os, "replace", spy_replace)
    lifecycle_task_service.cmd_add(argparse.Namespace(
        title="原子创建", slug="atomic_demo", draft=True, kind="bug",
        note="", review_level=None, repo=rctx,
    ))
    capsys.readouterr()

    assert len(snapshots) == 1
    existed_before_replace, seen_tids_before_replace, staged_created_at = snapshots[0]
    assert existed_before_replace is False
    assert seen_tids_before_replace == []
    assert ctx.CREATED_AT_RE.fullmatch(staged_created_at)
    assert not list((repo / "docs/tasks").glob(".tmp_*"))
    fm, _ = parse_front_matter(target / "progress.md", repo=rctx)
    assert fm["tid"] == "t0001"
    assert fm["status"] == "draft"
    assert fm["kind"] == "bug"
    assert fm["created_at"] == staged_created_at


