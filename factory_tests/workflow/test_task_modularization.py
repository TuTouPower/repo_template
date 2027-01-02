"""Layered package layout, direct CLI, and repository fingerprints."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT

import pytest

from repo_services.monitoring import governance as monitoring_governance

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from git_repo_support import get_controlled_git_env
import task
from repo_services import attempts as attempts
from repo_services import scheduling as scheduling


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        env=get_controlled_git_env(),
    )


def _fingerprint_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    (repo / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def test_task_cli_entrypoint_is_clean_without_facade_reexports():
    """task.py 仅作为命令行入口：CLI 可用，且不转导出内部实现。"""
    result = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "task.py"), "--help"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    for attr in (
        "compute_schedule", "repository_fingerprint", "project_attempts",
        "current_attempt_record", "in_flight_attempts", "append_integrated_batch",
        "atomic_write_text", "_atomic_write_text",
    ):
        assert not hasattr(task, attr)


def test_direct_cli_from_external_cwd_and_copied_toolchain(tmp_path):
    external = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "task.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert external.returncode == 0, external.stderr
    expected_commands = (
        "add", "edit", "promote", "park", "revive", "drop", "rewind",
        "preflight", "run-begin", "rebase", "review-status", "finish", "run-close",
        "integrate", "list", "show", "plan", "view", "specs", "recovery",
    )
    for cmd in expected_commands:
        assert cmd in external.stdout
    for retired_mod in ("graph.py", "pending.py", "goal.py", "view_server.py"):
        assert not (SCRIPTS_DIR / retired_mod).exists()
    assert not (SCRIPTS_DIR / "repo_task").exists()
    assert not (SCRIPTS_DIR / "template_sync").exists()
    for layer in ("repo_domain", "repo_persistence", "repo_services", "repo_cli"):
        assert (SCRIPTS_DIR / layer).is_dir()
    for retired_cmd in (
        "merge-todo", "purge", "cleanup-worktree", "integrate-chain",
        "finish-unwind", "finish-txn-clear", "review-upgrade",
        "budget-raise", "goal-check", "goal",
    ):
        assert retired_cmd not in external.stdout

    recovery_help = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "task.py"), "recovery", "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert recovery_help.returncode == 0, recovery_help.stderr
    for sub in ("inspect", "resume", "unwind", "reopen", "txn-clear", "ledger-import", "ledger-tail"):
        assert sub in recovery_help.stdout

    for command in (("recovery", "resume"), ("recovery", "unwind"), ("recovery", "reopen"), ("integrate",)):
        command_help = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "task.py"), *command, "--help"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert command_help.returncode == 0, command_help.stderr
        assert "--attempt" in command_help.stdout
        assert "--execution-id" in command_help.stdout
    assert "--chain" not in command_help.stdout

    copied = tmp_path / "copied" / "scripts" / "repo_template"
    copied.mkdir(parents=True)
    shutil.copy2(SCRIPTS_DIR / "task.py", copied / "task.py")
    shutil.copy2(SCRIPTS_DIR / "_runtime.py", copied / "_runtime.py")
    shutil.copy2(SCRIPTS_DIR / "_id_scan.py", copied / "_id_scan.py")
    for layer in ("repo_domain", "repo_persistence", "repo_services", "repo_cli"):
        shutil.copytree(SCRIPTS_DIR / layer, copied / layer, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    result = subprocess.run(
        [sys.executable, str(copied / "task.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, result.stderr
    assert "recovery" in result.stdout and "integrate" in result.stdout


def test_submodules_do_not_import_facade():
    """导入子模块不得把 task 门面拉进 sys.modules（动态导入也能捕获）。"""
    code = (
        "import sys; sys.path.insert(0, %r); "
        "import repo_services.task_service; "
        "assert 'task' not in sys.modules, sorted(sys.modules)"
    ) % str(SCRIPTS_DIR)
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_fingerprint_tracks_head_staged_unstaged_delete_binary_and_mode(tmp_path):
    repo = _fingerprint_repo(tmp_path)
    tracked = repo / "tracked.txt"
    clean = monitoring_governance.repository_fingerprint(repo)["fingerprint"]

    os.utime(tracked, None)
    assert monitoring_governance.repository_fingerprint(repo)["fingerprint"] == clean
    ignored = repo / "ignored" / "cache.bin"
    ignored.parent.mkdir()
    ignored.write_bytes(b"ignored\x00bytes")
    assert monitoring_governance.repository_fingerprint(repo)["fingerprint"] == clean

    tracked.write_text("unstaged\n", encoding="utf-8")
    unstaged = monitoring_governance.repository_fingerprint(repo)["fingerprint"]
    assert unstaged != clean
    _git(repo, "add", "tracked.txt")
    staged = monitoring_governance.repository_fingerprint(repo)["fingerprint"]
    assert staged != clean and staged != unstaged

    _git(repo, "reset", "--hard", "HEAD")
    tracked.unlink()
    assert monitoring_governance.repository_fingerprint(repo)["fingerprint"] != clean
    _git(repo, "reset", "--hard", "HEAD")

    binary = repo / "binary.dat"
    binary.write_bytes(b"\x00\xffone")
    binary_one = monitoring_governance.repository_fingerprint(repo)["fingerprint"]
    binary.write_bytes(b"\x00\xfftwo")
    binary_two = monitoring_governance.repository_fingerprint(repo)["fingerprint"]
    assert binary_one != clean and binary_two != binary_one
    binary.chmod(0o755)
    assert monitoring_governance.repository_fingerprint(repo)["fingerprint"] != binary_two

    _git(repo, "add", "binary.dat")
    _git(repo, "commit", "-m", "binary")
    assert monitoring_governance.repository_fingerprint(repo)["fingerprint"] != clean


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="platform lacks symlink support")
def test_fingerprint_symlink_hashes_target_not_target_contents(tmp_path):
    repo = _fingerprint_repo(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("one", encoding="utf-8")
    link = repo / "link"
    link.symlink_to(outside)

    first = monitoring_governance.repository_fingerprint(repo)["fingerprint"]
    outside.write_text("two", encoding="utf-8")
    assert monitoring_governance.repository_fingerprint(repo)["fingerprint"] == first

    other = tmp_path / "other.txt"
    other.write_text("two", encoding="utf-8")
    link.unlink()
    link.symlink_to(other)
    assert monitoring_governance.repository_fingerprint(repo)["fingerprint"] != first
