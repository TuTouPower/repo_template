"""迁移后合法日常编辑不重建遗留物；reviews 动态保留策略单独验证。"""

import argparse
import json
import sys
from pathlib import Path

import pytest

from factory_paths import FACTORY_ROOT

SCRIPTS = FACTORY_ROOT / "repo/.repo_template/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from git_repo_support import install_fake_md_kx, state_file
from repo_task.entity_schema import ENTITY_SPECS
from template_sync import context as ctx
from migration_support import exercise_migrations, findings
from test_migration_interfaces import _retired_guard
from test_repo_sync import env


@pytest.mark.parametrize("kind", ["v4-cleanup", "retired-hooks"])
def test_migrated_layout_stays_current_after_daily_edit(env, tmp_path, monkeypatch, kind):
    root, sync = env["consumer"], env["sync"]
    install_fake_md_kx(tmp_path, monkeypatch)
    if kind == "v4-cleanup":
        (root / ".repo_template/entity_schema.json").write_text(
            json.dumps({"version": 3, "entities": ENTITY_SPECS}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        state_file(root, "goal_queue.json").write_text('{"version": 2, "queue": []}\n', encoding="utf-8")
    else:
        _retired_guard(root)

    assert findings(kind, sync, src=env["src"])
    assert exercise_migrations(argparse.Namespace(sync=sync, kind=kind, write=True)) is not None
    assert findings(kind, sync, src=env["src"]) == []

    if kind == "v4-cleanup":
        (root / "docs/specs").mkdir(parents=True, exist_ok=True)
        (root / "docs/specs/feature.md").write_text(
            "---\nslug: feature\nstatus: active\n---\n\n# Feature\n\n日常修订。\n",
            encoding="utf-8",
        )
    else:
        path = root / ".claude/settings.json"
        path.write_text('{"permissions": {"allow": ["Bash(pytest *)"]}}\n', encoding="utf-8")
    assert findings(kind, sync, src=env["src"]) == []
