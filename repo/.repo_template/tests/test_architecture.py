"""Architecture guards for the template toolchain layers."""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from repo_services import architecture_guard, code_line_limit

pytestmark = pytest.mark.contract

TARGET_LAYERS = architecture_guard.TARGET_LAYERS


def _write(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_template_has_no_star_imports_or_dynamic_loading():
    assert architecture_guard.check_tree(SCRIPTS_DIR) == []


def test_dynamic_loading_guard_covers_builtins_eval_and_importlib(tmp_path):
    scripts = tmp_path / "scripts"
    _write(
        scripts / "repo_services" / "bad.py",
        "import builtins\n"
        "import importlib\n"
        "builtins.exec('x = 1')\n"
        "eval('1')\n"
        "importlib.import_module('json')\n"
        "from os import *\n",
    )
    violations = architecture_guard.check_tree(scripts)
    assert any("exec" in item for item in violations)
    assert any("eval" in item for item in violations)
    assert any("import_module" in item for item in violations)
    assert any("star import" in item for item in violations)


def test_relative_imports_resolve_against_package_init(tmp_path):
    scripts = tmp_path / "scripts"
    _write(scripts / "repo_services" / "__init__.py")
    _write(scripts / "repo_services" / "sync" / "__init__.py", "from .common import value\nfrom . import sibling\n")
    _write(scripts / "repo_services" / "sync" / "common.py", "value = 1\n")
    _write(scripts / "repo_services" / "sync" / "sibling.py", "x = 1\n")
    modules, root_scripts = architecture_guard.module_names(scripts)
    targets = architecture_guard.import_targets(
        scripts / "repo_services" / "sync" / "__init__.py",
        "repo_services.sync",
        modules=modules,
        root_scripts=root_scripts,
    )
    assert "repo_services.sync.common" in targets
    assert "repo_services.sync.sibling" in targets
    assert "repo_services.common" not in targets


def test_import_cycle_detected_through_package_init_and_relative_import(tmp_path):
    scripts = tmp_path / "scripts"
    _write(scripts / "repo_services" / "__init__.py")
    _write(scripts / "repo_services" / "sync" / "__init__.py", "from .common import value\n")
    _write(
        scripts / "repo_services" / "sync" / "common.py",
        "from .. import other\nvalue = 1\n",
    )
    _write(scripts / "repo_services" / "other.py", "from .sync import common\n")
    cycles = architecture_guard.find_import_cycles(scripts)
    assert cycles


def test_layer_direction_legacy_and_root_import_guards(tmp_path):
    scripts = tmp_path / "scripts"
    _write(scripts / "repo_cli" / "cli.py", "from repo_task import old\n")
    _write(scripts / "repo_persistence" / "p.py", "from template_sync import old\n")
    _write(scripts / "repo_domain" / "d.py", "import repo_services.svc\n")
    _write(scripts / "repo_services" / "svc.py", "import md_format\n")
    _write(scripts / "md_format.py", "def main():\n    return 0\n")
    violations = architecture_guard.check_tree(scripts)
    assert any("repo_cli" in item and "legacy repo_task" in item for item in violations)
    assert any("repo_persistence" in item and "legacy template_sync" in item for item in violations)
    assert any("repo_domain" in item and "outer layer" in item for item in violations)
    assert any("repo_services" in item and "root script md_format" in item for item in violations)


def test_target_layer_modules_import_independently():
    modules = []
    for layer in TARGET_LAYERS:
        root = SCRIPTS_DIR / layer
        if root.is_dir():
            modules.extend(
                architecture_guard.module_name(path, SCRIPTS_DIR)
                for path in architecture_guard.python_files(root)
            )
    for module in modules:
        result = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            env={"PYTHONPATH": str(SCRIPTS_DIR)},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        assert result.returncode == 0, f"{module}: {result.stderr}"


def test_legacy_packages_are_removed():
    assert not (SCRIPTS_DIR / "repo_task").exists()
    assert not (SCRIPTS_DIR / "template_sync").exists()


def test_managed_code_line_limit():
    product_root = SCRIPTS_DIR.parent.parent
    violations = code_line_limit.violations(product_root, 1000, roots=[".repo_template"])
    assert violations == []


def test_pre_commit_runs_architecture_line_limit_and_link_checks():
    hook = (SCRIPTS_DIR.parent / "hooks" / "pre-commit").read_text(encoding="utf-8")
    for token in ("architecture_guard.check_tree", "code_line_limit.violations", "link_check.broken_links"):
        assert token in hook


def test_domain_errors_are_single_source():
    from repo_domain.errors import (
        LockBusyError as DomainLockBusyError,
        SpecError as DomainSpecError,
        SpikeMetadataError as DomainSpikeMetadataError,
        SyncError as DomainSyncError,
    )
    from repo_persistence import locks
    from repo_services import specs, spikes
    from repo_services.sync import context as sync_context

    assert locks.LockBusyError is DomainLockBusyError
    assert specs.SpecError is DomainSpecError
    assert spikes.SpikeMetadataError is DomainSpikeMetadataError
    assert sync_context.SyncError is DomainSyncError
