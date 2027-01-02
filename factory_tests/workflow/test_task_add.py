"""task.py add 模板复制校验 流程用例。

从 test_task_start_flow 拆分；fixture 与 helper 仍由 test_task_start_flow 提供。"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT
from types import SimpleNamespace

import pytest

from repo_persistence import task_store as store_task_store


SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
TASK_TEMPLATE_DIR = SCRIPTS_DIR.parent / "docs" / "task_template"
sys.path.insert(0, str(SCRIPTS_DIR))

from review_support import ensure_review_evidence, configure_project_verification, valid_spec
from task_flow_support import mark_done, finish_cli, prepare_finish

from repo_persistence import context as ctx
from repo_services import attempts as attempts
from repo_services import control as control
from repo_services.monitoring.review_scope import review_scope_fingerprint
from repo_persistence.markdown import parse_front_matter, write_front_matter


from test_task_start_flow import (
    _check_ac, _finish_commit_cleanup, _git, _handoff, _identity_args, _ledger,
    _reserve, _rewind, _set_spec, _start, _task_cli, _terminal, _valid_spec,
    _valid_task_body, _worktree_path, _write_handoff, _write_worktree_include,
    git_repo,
)


def test_add_copies_validated_template(git_repo):
    result = _task_cli(
        git_repo,
        "add",
        "--title",
        "delta",
        "--slug",
        "delta",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    task_dir = git_repo / "docs/tasks/t0004_delta"
    assert task_dir.is_dir()
    fm, body = parse_front_matter(task_dir / "progress.md")
    assert ctx.CREATED_AT_RE.fullmatch(fm["created_at"])
    assert fm["created_at"].endswith("+08:00")
    assert "created_at_source" not in fm
    assert "## 实施笔记\n\n" in body
    assert "\n无\n\n## Review 处置" in body

def test_created_at_survives_staging_and_edit(git_repo):
    result = _task_cli(git_repo, "add", "--title", "eps", "--slug", "eps")
    assert result.returncode == 0, result.stdout + result.stderr
    progress = git_repo / "docs/tasks/t0004_eps/progress.md"
    created_at, _ = parse_front_matter(progress)

    (progress.parent / "review_general.md").write_text("verdict: PASS\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    staged, _ = parse_front_matter(progress)
    assert staged["created_at"] == created_at["created_at"]

    _git(git_repo, "commit", "-m", "stage review file")
    committed, _ = parse_front_matter(progress)
    assert committed["created_at"] == created_at["created_at"]

    edit = _task_cli(git_repo, "edit", "t0004", "--note", "created_at 不变")
    assert edit.returncode == 0, edit.stdout + edit.stderr
    edited, _ = parse_front_matter(progress)
    assert edited["created_at"] == created_at["created_at"]


def test_add_rejects_invalid_template_before_copy(git_repo):
    template_task = git_repo / ".repo_template/docs/task_template/progress.md"
    template_task.write_text(
        template_task.read_text(encoding="utf-8").replace(
            "\n无\n\n## Review 处置",
            "\n## Review 处置",
            1,
        ),
        encoding="utf-8",
    )

    result = _task_cli(
        git_repo,
        "add",
        "--title",
        "delta",
        "--slug",
        "delta",
    )

    assert result.returncode != 0
    assert "模板结构校验失败" in result.stderr
    assert not (git_repo / "docs/tasks/t0004_delta").exists()

def test_add_rejects_template_with_stale_front_matter_field_before_copy(git_repo):
    """A13：模板含当前契约外字段（如已删除的 schedule_status）时在建目录前失败，不静默清除。"""
    template_task = git_repo / ".repo_template/docs/task_template/progress.md"
    template_task.write_text(
        template_task.read_text(encoding="utf-8").replace(
            'conflicts_with: ""\n', 'conflicts_with: ""\nschedule_status: scheduled\n', 1
        ),
        encoding="utf-8",
    )

    result = _task_cli(git_repo, "add", "--title", "delta", "--slug", "delta")

    assert result.returncode != 0
    assert "当前契约外字段" in result.stderr
    assert "schedule_status" in result.stderr
    assert not (git_repo / "docs/tasks/t0004_delta").exists()


def test_add_requires_current_entity_schema(git_repo):
    schema = git_repo / ".repo_template/entity_schema.json"
    schema.write_text('{"version": 1}\n', encoding="utf-8")
    result = _task_cli(git_repo, "add", "--title", "eps", "--slug", "eps")
    assert result.returncode != 0
    assert "实体 schema" in result.stderr
    assert not (git_repo / "docs/tasks/t0004_eps").exists()


def test_add_concurrent_readers_never_observe_unfilled_or_partial_dir(git_repo):
    """并发扫描与轮询期间，目标目录一旦出现即已填妥全字段且无中间态。"""
    import threading

    repo_ctx = ctx.RepoContext.for_root(git_repo)
    tasks_dir = git_repo / "docs/tasks"
    cases = [
        ("t0004", "concurrent_draft", ["--draft", "--kind", "bug"], "draft", "bug"),
        ("t0005", "concurrent_todo", ["--kind", "entry"], "todo", "entry"),
    ]
    for tid, slug, extra_args, expected_status, expected_kind in cases:
        target_dir = tasks_dir / f"{tid}_{slug}"
        progress_path = target_dir / "progress.md"
        task_path = target_dir / "task.md"
        anomalies: list[str] = []
        stop = threading.Event()

        def poll_direct():
            while not stop.is_set():
                if target_dir.exists():
                    if not progress_path.is_file() or not task_path.is_file():
                        anomalies.append(f"{tid}: dir exists without task.md/progress.md")
                        continue
                    try:
                        fm, _ = parse_front_matter(progress_path)
                    except Exception as error:
                        anomalies.append(f"{tid}: parse error {error}")
                        continue
                    if fm.get("tid") != tid:
                        anomalies.append(f"{tid}: bad tid {fm.get('tid')!r}")
                    if fm.get("slug") != slug:
                        anomalies.append(f"{tid}: bad slug {fm.get('slug')!r}")
                    if fm.get("kind") != expected_kind:
                        anomalies.append(f"{tid}: bad kind {fm.get('kind')!r}")
                    if fm.get("status") != expected_status:
                        anomalies.append(f"{tid}: bad status {fm.get('status')!r}")
                    if not ctx.CREATED_AT_RE.fullmatch(str(fm.get("created_at", ""))):
                        anomalies.append(f"{tid}: missing/invalid created_at {fm.get('created_at')!r}")

        def poll_scan():
            while not stop.is_set():
                try:
                    store_task_store.scan_tasks(repo=repo_ctx)
                except Exception as error:
                    anomalies.append(f"{tid}: scan_tasks error {error}")

        t1 = threading.Thread(target=poll_direct, daemon=True)
        t2 = threading.Thread(target=poll_scan, daemon=True)
        t1.start()
        t2.start()
        try:
            res = _task_cli(
                git_repo,
                "add",
                "--slug",
                slug,
                "--title",
                f"并发测试 {slug}",
                *extra_args,
            )
            assert res.returncode == 0, res.stdout + res.stderr
        finally:
            stop.set()
            t1.join(timeout=5)
            t2.join(timeout=5)

        assert anomalies == []
        assert not list(tasks_dir.glob(".tmp_*"))


def test_add_publish_failure_leaves_no_target_or_staging_leftover(git_repo, monkeypatch):
    """发布失败时目标目录从未出现、清理暂存目录且不占用编号。"""
    from repo_persistence import id_scan

    real_replace = os.replace

    def fail_replace(src, dst, *args, **kwargs):
        if Path(dst).name == "t0004_fail_case":
            raise OSError("simulated replace failure")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(id_scan.os, "replace", fail_replace)
    res = _task_cli(git_repo, "add", "--title", "失败", "--slug", "fail_case", "--draft")
    assert res.returncode != 0
    assert "I/O 失败" in res.stderr
    assert not (git_repo / "docs/tasks/t0004_fail_case").exists()
    assert not list((git_repo / "docs/tasks").glob(".tmp_*"))

    monkeypatch.setattr(id_scan.os, "replace", real_replace)
    retry = _task_cli(git_repo, "add", "--title", "重试成功", "--slug", "fail_case", "--draft")
    assert retry.returncode == 0, retry.stdout + retry.stderr
    assert (git_repo / "docs/tasks/t0004_fail_case/progress.md").is_file()


def test_add_rejects_symlinks_and_preserves_extra_template_files(git_repo, tmp_path):
    """拒绝模板/目标/暂存软链，不破坏外部目标，同时保留模板附带普通文件。"""
    outside = tmp_path / "outside_victim.txt"
    outside.write_text("KEEP_INTACT\n", encoding="utf-8")

    # 1. 预置可预测 .tmp_* 软链不阻碍合法 add 且不被跟随/删除
    tmp_link = git_repo / "docs/tasks/.tmp_t0004_safe_extra"
    tmp_link.symlink_to(outside)

    # 2. 模板目录附带额外普通文件应随 task 原子发布
    extra_dir = git_repo / ".repo_template/docs/task_template/notes"
    extra_dir.mkdir(parents=True)
    (extra_dir / "checklist.txt").write_text("extra item\n", encoding="utf-8")

    res = _task_cli(git_repo, "add", "--title", "附加文件", "--slug", "safe_extra")
    assert res.returncode == 0, res.stdout + res.stderr
    assert (git_repo / "docs/tasks/t0004_safe_extra/notes/checklist.txt").read_text(encoding="utf-8") == "extra item\n"
    assert outside.read_text(encoding="utf-8") == "KEEP_INTACT\n"
    assert tmp_link.is_symlink()

    # 3. 目标路径预置软链拒绝覆盖
    target_link = git_repo / "docs/tasks/t0005_evil_target"
    target_link.symlink_to(outside)
    blocked_target = _task_cli(git_repo, "add", "--title", "目标软链", "--slug", "evil_target")
    assert blocked_target.returncode != 0
    assert outside.read_text(encoding="utf-8") == "KEEP_INTACT\n"

    # 4. 模板目录内含软链拒绝创建
    (extra_dir / "bad_link.md").symlink_to(outside)
    blocked_tpl = _task_cli(git_repo, "add", "--title", "模板软链", "--slug", "tpl_link")
    assert blocked_tpl.returncode != 0
    assert "软链" in blocked_tpl.stderr
    assert not (git_repo / "docs/tasks/t0005_tpl_link").exists()
