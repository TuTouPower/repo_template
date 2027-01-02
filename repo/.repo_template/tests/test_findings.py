"""findings.py 条目 front matter 契约：did/slug/created_at 落盘。"""

import json
import sys
from functools import partial
from pathlib import Path

import pytest

from git_env_support import git_run as _git
from git_env_support import init_repo

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import findings as findings_mod
from repo_persistence.context import CREATED_AT_RE, RepoContext
from repo_persistence.markdown import parse_front_matter
from repo_domain.entity import schema_document

pytestmark = pytest.mark.contract


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    r = init_repo(tmp_path / "repo")
    (r / ".repo_template").mkdir(exist_ok=True)
    (r / ".repo_template/entity_schema.json").write_text(
        json.dumps(schema_document(), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (r / "docs" / "findings").mkdir(parents=True)
    _git(r, "add", "-A")
    _git(r, "commit", "-m", "init")
    monkeypatch.setattr(
        findings_mod, "main", partial(findings_mod.main, repo=RepoContext.for_root(r))
    )
    return r


def test_new_writes_identity_and_created_at(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    findings_mod.main(["new", "--slug", "uv_lock"])
    assert capsys.readouterr().out.strip() == "docs/findings/d0001_uv_lock.md"

    path = repo / "docs/findings/d0001_uv_lock.md"
    fm, body = parse_front_matter(path)
    assert fm["did"] == "d0001"
    assert fm["slug"] == "uv_lock"
    assert CREATED_AT_RE.fullmatch(fm["created_at"])
    assert fm["created_at"].endswith("+08:00")
    assert "created_at_source" not in fm
    assert body.startswith("# d0001 ")
