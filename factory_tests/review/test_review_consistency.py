"""2026-11-09 合并审阅回归：入口一致性、迁移模型与事务恢复。"""
import json
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT

import pytest

from git_repo_support import get_controlled_git_env, git_run
from git_repo_support import entity_schema_text
from git_repo_support import state_file
from repo_services import commit_txn as commit_txn
from repo_services import statusline as statusline
from repo_services import review_service as crs
from repo_persistence.context import RepoContext, TaskDataError
from repo_services.monitoring.artifact_checks import git_tree_entries, git_worktree_entries, validate_task_core_asset_changes
from repo_services.monitoring.review_scope import review_scope_fingerprint
from review_support import ac_review_section
from task_flow_support import run_task_cli

from repo_services.integration import start as integration_start


SCRIPTS = FACTORY_ROOT / "repo/.repo_template/scripts"


@pytest.fixture
def consumer(tmp_path, monkeypatch):
    import os
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    for key, value in get_controlled_git_env().items():
        if key.startswith("GIT_"):
            monkeypatch.setenv(key, value)
    root = tmp_path / "consumer"
    root.mkdir()
    git_run(root, "init", "-b", "main")
    git_run(root, "config", "user.name", "review")
    git_run(root, "config", "user.email", "review@example.com")
    (root / ".gitignore").write_text(".scratch/\n")
    (root / ".repo_template").mkdir()
    (root / ".repo_template/entity_schema.json").write_text(entity_schema_text())
    git_run(root, "add", "-A")
    git_run(root, "commit", "-m", "initial")
    return root


def _begin(root):
    task = root / "docs/tasks/t0001_alpha"
    task.mkdir(parents=True)
    (task / "progress.md").write_text("active\n")
    git_run(root, "add", "-A")
    git_run(root, "commit", "-m", "active task")
    head = git_run(root, "rev-parse", "HEAD").stdout.strip()
    return commit_txn.begin(root, tid="t0001", attempt=1, execution_id="exec-1", branch="main",
                            diff_anchor=head, review_scope="0" * 16,
                            task_rel="docs/tasks/t0001_alpha", message_file=".scratch/message.txt")


def test_own_partial_finish_write_is_recoverable(consumer, monkeypatch):
    txn = _begin(consumer)
    commit_txn.write_file(consumer, txn, "progress.md", "done\n")
    original_write = commit_txn.atomic_write_text

    def fail_handoff(path, text):
        if Path(path).name == "handoff.json":
            raise OSError("handoff write failed")
        original_write(path, text)

    monkeypatch.setattr(commit_txn, "atomic_write_text", fail_handoff)
    with pytest.raises(OSError):
        commit_txn.write_file(consumer, txn, "handoff.json", "{}\n")
    persisted = commit_txn.load(consumer)
    assert commit_txn.judge(consumer, persisted)[0] == "rollback_safe"
    assert commit_txn.rollback(consumer, persisted) == []
    assert (consumer / txn["task_rel"] / "progress.md").read_text() == "active\n"
    assert not (consumer / txn["task_rel"] / "handoff.json").exists()


@pytest.mark.parametrize("phase", ["prepared", "writing", "staging"])
def test_external_commit_before_commit_phase_is_not_claimed(consumer, phase):
    txn = _begin(consumer)
    commit_txn.mark_phase(consumer, txn, phase)
    (consumer / "external.txt").write_text("external work\n")
    git_run(consumer, "add", "external.txt")
    git_run(consumer, "commit", "-m", "external")
    assert commit_txn.judge(consumer, txn)[0] == "unknown"
    assert commit_txn.load(consumer) is not None
    with pytest.raises(TaskDataError):
        commit_txn.rollback(consumer, txn)


def test_worktree_core_asset_hash_uses_git_eol_normalization(consumer):
    task = consumer / "docs/tasks/t0002_other"
    task.mkdir(parents=True)
    path = task / "task.md"
    path.write_bytes(b"first\nsecond\n")
    git_run(consumer, "add", "-A")
    git_run(consumer, "commit", "-m", "other task")
    git_run(consumer, "config", "core.autocrlf", "true")
    path.write_bytes(b"first\r\nsecond\r\n")
    repo = RepoContext.for_root(consumer)
    before = git_tree_entries("HEAD", repo=repo)
    after = git_worktree_entries(consumer, repo=repo)
    validate_task_core_asset_changes(before, after, {"t0001_alpha"})
    assert review_scope_fingerprint("HEAD", "docs/tasks/t0001_alpha", repo=repo) == review_scope_fingerprint("HEAD", "docs/tasks/t0001_alpha", ref="HEAD", repo=repo)


def test_statusline_host_session_is_distinct_from_execution_owner(tmp_path):
    project = tmp_path / "project"
    worktree = tmp_path / "project_t0001"
    worktree.mkdir()
    ledger = state_file(project, "ledger.jsonl")
    events = [
        {"tid": "t0001", "event": "start", "worktree": "../project_t0001"},
        {"tid": "t0001", "event": "attempt_reserved", "attempt": 1, "execution_id": "exec-1"},
        {"tid": "t0001", "event": "execution_claimed", "attempt": 1, "execution_id": "exec-1", "owner_id": "worker-owner"},
    ]
    ledger.write_text("".join(json.dumps(event) + "\n" for event in events))
    assert statusline.bind(str(project), "host-session", "t0001", 1, "exec-1", owner_id="worker-owner")
    assert statusline.current_worktree(str(project), "host-session") == str(worktree)
    assert statusline.current_worktree(str(project), "worker-owner") == ""


def test_native_merge_hook_rejects_source_without_current_protocol(consumer):
    git_run(consumer, "checkout", "-b", "historical")
    (consumer / ".repo_template/entity_schema.json").unlink()
    (consumer / "historical.txt").write_text("historical branch\n")
    git_run(consumer, "add", "-A")
    git_run(consumer, "commit", "-m", "historical protocol")
    git_run(consumer, "checkout", "main")
    (consumer / "current.txt").write_text("current branch\n")
    git_run(consumer, "add", "current.txt")
    git_run(consumer, "commit", "-m", "current protocol")
    before = git_run(consumer, "rev-parse", "HEAD").stdout
    git_run(consumer, "config", "core.hooksPath", str(SCRIPTS.parent / "hooks"))
    result = git_run(consumer, "merge", "--no-ff", "historical", check=False)
    assert result.returncode != 0
    assert "未完成实体协议切换" in result.stderr
    assert git_run(consumer, "rev-parse", "HEAD").stdout == before


def test_final_snapshot_rejects_duplicate_entry_ids(consumer):
    from repo_persistence.id_scan import IdScanError, validate_snapshot_ids
    entries = consumer / "docs/findings"
    entries.mkdir(parents=True)
    (entries / "d0001_first.md").write_text("first\n")
    (entries / "d0001_second.md").write_text("second\n")
    git_run(consumer, "add", "-A")
    with pytest.raises(IdScanError, match="编号重复"):
        validate_snapshot_ids(consumer)


def test_dependency_git_failure_preserves_cause(consumer, monkeypatch):
    import subprocess
    from repo_persistence.markdown import dump_front_matter
    task = consumer / "docs/tasks/t0001_alpha"
    task.mkdir(parents=True)
    base = git_run(consumer, "rev-parse", "HEAD").stdout.strip()
    (task / "progress.md").write_text(dump_front_matter({
        "tid": "t0001", "slug": "alpha", "title": "alpha", "kind": "entry",
        "status": "done", "delivery_mode": "standard", "review_level": "single",
        "branch": "t0001_alpha", "diff_anchor": base, "spec_source_sha": base,
    }))
    receipt = {
        "tid": "t0001", "attempt": 1, "execution_id": "exec-1", "status": "done",
        "delivery_mode": "standard", "branch": "t0001_alpha",
        "base_sha": base, "spec_source_sha": base, "tests": "passed", "blackbox": "passed", "review": "passed",
        "review_scope": "0" * 16, "follow_up_tasks": [], "findings": [],
    }
    (task / "handoff.json").write_text(json.dumps(receipt))
    git_run(consumer, "add", "-A")
    git_run(consumer, "commit", "-m", "done dependency")
    original = integration_start.run_git

    def fail_log(args, **kwargs):
        if args[0] == "log":
            return subprocess.CompletedProcess(args, 128, "", "object database unavailable")
        return original(args, **kwargs)

    monkeypatch.setattr(integration_start, "run_git", fail_log)
    with pytest.raises(TaskDataError, match="object database unavailable"):
        integration_start._dependency_implementations("t0001", repo=RepoContext.for_root(consumer))


# --- Issue #82 / A12：task.py review-status 真实指纹接线与单入口 ---

_REVIEW_STATUS_SPEC = "# task\n\n## 契约区\n\n### 验收标准\n\n- [x] AC-0001：甲\n"


def test_main_real_fingerprint_pass_then_stale(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    git_run(repo, "init", "-b", "main")
    git_run(repo, "config", "user.email", "t@t")
    git_run(repo, "config", "user.name", "t")
    task_dir = repo / "docs/tasks/t0001_alpha"
    task_dir.mkdir(parents=True)
    (task_dir / "task.md").write_text(_REVIEW_STATUS_SPEC, encoding="utf-8")
    git_run(repo, "add", "-A")
    git_run(repo, "commit", "-m", "base")
    anchor = git_run(repo, "rev-parse", "HEAD").stdout.strip()
    (task_dir / "progress.md").write_text(
        "---\ntid: t0001\nreview_level: single\ndiff_anchor: "
        + anchor + "\n---\n## Review 处置\n",
        encoding="utf-8",
    )
    repo_ctx = RepoContext.for_root(repo)
    scope = crs.current_scope_fingerprint(task_dir, anchor, repo=repo_ctx)
    assert scope
    (task_dir / "review_general.md").write_text(
        f"verdict: PASS\n\nreviewed_scope: {scope}\n\n{ac_review_section(_REVIEW_STATUS_SPEC)}",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["task.py", "--task-dir", str(task_dir)])
    crs.main()
    out = capsys.readouterr().out
    assert "overall=PASS" in out
    assert "review_scope=ok" in out
    assert "ac_review=ok" in out

    (task_dir / "task.md").write_text(_REVIEW_STATUS_SPEC + "\n# changed\n", encoding="utf-8")
    crs.main()
    out = capsys.readouterr().out
    assert "overall=INCOMPLETE" in out
    assert "review_scope=stale" in out


def test_task_cli_review_status_is_single_entry_without_legacy_param(git_repo):
    """A12：review 状态门禁只经 task.py review-status 暴露，旧脚本与 --max-review-round 清零。"""
    assert not (SCRIPTS / "check_review_status.py").exists()

    help_result = subprocess.run(
        [sys.executable, str(SCRIPTS / "task.py"), "review-status", "--help"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert help_result.returncode == 0, help_result.stderr
    assert "--task-dir" in help_result.stdout
    assert "--max-review-round" not in help_result.stdout

    task_dir = git_repo / "docs/tasks/t0001_alpha"
    (task_dir / "task.md").write_text(_REVIEW_STATUS_SPEC, encoding="utf-8")
    git_run(git_repo, "add", "-A")
    git_run(git_repo, "commit", "-m", "base")
    anchor = git_run(git_repo, "rev-parse", "HEAD").stdout.strip()
    (task_dir / "progress.md").write_text(
        "---\ntid: t0001\nreview_level: single\nreview_limit: 8\nverify_limit: 7\n"
        "diff_anchor: " + anchor + "\n---\n## Review 处置\n",
        encoding="utf-8",
    )
    scope = crs.monitoring_scope_fingerprint(
        anchor, "docs/tasks/t0001_alpha", repo_root=git_repo
    )
    (task_dir / "review_general.md").write_text(
        f"verdict: PASS\n\nreviewed_scope: {scope}\n\n{ac_review_section(_REVIEW_STATUS_SPEC)}",
        encoding="utf-8",
    )

    result = run_task_cli(git_repo, "review-status", "--task-dir", "docs/tasks/t0001_alpha")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "max_review_round=8" in result.stdout
    assert "max_verify_round=7" in result.stdout
    assert "overall=PASS" in result.stdout
