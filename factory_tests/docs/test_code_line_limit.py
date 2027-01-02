"""Factory managed code line limit gate."""

import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT
from git_repo_support import get_controlled_git_env

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import code_line_limit


def test_factory_managed_code_line_limit():
    assert code_line_limit.violations(
        FACTORY_ROOT, 1000, roots=["repo/.repo_template", "factory_tests"]
    ) == []


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True)
    subprocess.run(
        ["git", "-C", str(path), "init", "-q", "-b", "main"],
        check=True, env=get_controlled_git_env(),
    )


def test_suffixless_hook_is_checked_under_factory_prefix(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    hook = repo / "repo/.repo_template/hooks/pre-commit"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh\nexit 0\nexit 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "-A"], check=True, env=get_controlled_git_env(),
    )
    found = code_line_limit.violations(repo, 1, roots=["repo/.repo_template"])
    assert [path for _, path in found] == ["repo/.repo_template/hooks/pre-commit"]


def test_untracked_new_file_is_checked(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / ".repo_template/scripts").mkdir(parents=True)
    (repo / ".repo_template/scripts/new_file.py").write_text("x = 1\n" * 5, encoding="utf-8")
    found = code_line_limit.violations(repo, 2, roots=[".repo_template"])
    assert [path for _, path in found] == [".repo_template/scripts/new_file.py"]
