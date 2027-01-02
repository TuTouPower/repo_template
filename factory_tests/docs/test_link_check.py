"""Markdown relative link scanner tests."""

import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from repo_services.link_check import broken_links


def test_broken_links_reports_missing_target_and_skips_inline_and_fenced(tmp_path):
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / "docs/target.md").write_text("# target\n", encoding="utf-8")
    (root / "docs/guide.md").write_text(
        "[ok](target.md)\n"
        "[external](https://example.com/x)\n"
        "[anchor](#section)\n"
        "`[ignored](missing-inline.md)`\n"
        "```md\n[ignored](missing-fenced.md)\n```\n"
        "[missing](missing.md)\n",
        encoding="utf-8",
    )
    issues = broken_links(root, rels=["docs/guide.md"])
    assert issues == [("docs/guide.md", 8, "missing.md")]
