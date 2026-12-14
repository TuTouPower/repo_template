"""开发铁律整合回归：唯一实体路径表、统一编号锁与扫描不变量。"""

import inspect
import os
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT

SCRIPTS = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS))
from git_repo_support import entity_schema_text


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
    for d in ("docs/findings", "docs/spikes", "docs/tasks"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / ".gitignore").write_text(".scratch/\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "init")
    return root


def test_dead_allocation_helpers_removed() -> None:
    import _id_scan

    for dead in (
        "scan_occupied_max_id", "_numbers_from_branch",
        "_numbers_from_index", "_effective_history_dirs",
    ):
        assert not hasattr(_id_scan, dead), f"dead helper still present: {dead}"
    assert "extra_specs" not in inspect.signature(_id_scan.scan_occupied_max_ids).parameters
    assert list(inspect.signature(_id_scan.scan_max_id).parameters) == ["repo_root", "prefix"]


def test_scan_max_id_prefix_lookup_is_equivalent(tmp_path: Path) -> None:
    from _id_scan import scan_max_id

    root = _init_consumer(tmp_path)
    (root / "docs/findings/d0001_a.md").write_text(
        "# d0001 a\n\n- 结论：fact\n- 证据：data\n- 影响：无\n- 现状：有效\n",
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "one finding")

    assert scan_max_id(root, "d") == 1
    assert scan_max_id(root, "s") == 0
    assert scan_max_id(root, "t") == 0


def test_task_add_uses_unified_id_lock() -> None:
    from repo_task import lifecycle

    src = inspect.getsource(lifecycle.cmd_add)
    assert "id_lock" in src, "task.py add must use id_lock (scrubs GIT_* redirects)"
    assert "git_common_lock" not in src


def test_single_entity_description_is_only_path_source() -> None:
    import _id_scan

    assert hasattr(_id_scan, "ENTITIES"), "missing single entity table"
    assert not hasattr(_id_scan, "HISTORY_SCAN_DIRS"), "history dirs must come from ENTITIES"
    for prefix, spec in _id_scan.ENTITIES.items():
        assert spec.prefix == prefix
        assert spec.current_dir in spec.history_dirs
    assert _id_scan.ENTRY_KINDS == tuple(
        (p, s.current_dir, s.kind) for p, s in _id_scan.ENTITIES.items()
    )
    assert "dirs" not in inspect.signature(_id_scan.allocate).parameters
    assert "dirs" not in inspect.signature(_id_scan.allocate_dir).parameters
