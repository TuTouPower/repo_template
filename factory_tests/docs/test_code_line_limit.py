"""Factory managed code line limit gate."""

import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import code_line_limit


def test_factory_managed_code_line_limit():
    assert code_line_limit.violations(
        FACTORY_ROOT, 1000, roots=["repo/.repo_template", "factory_tests"]
    ) == []
