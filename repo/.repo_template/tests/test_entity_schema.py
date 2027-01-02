"""实体 schema 契约：版本 4 声明正交三实体（task/spike/finding），v3 识别为待迁移，v1/v2 拒绝。"""

import json
import sys
from pathlib import Path

import pytest

TEMPLATE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TEMPLATE_DIR / "scripts"))

from repo_persistence.context import TaskDataError
from repo_persistence.schema import current_schema
from repo_domain.entity import (
    ENTITY_SPECS,
    SCHEMA_PATH,
    SCHEMA_VERSION,
    classify_schema,
    schema_document,
    validate_schema,
)

pytestmark = pytest.mark.contract


def test_shipped_schema_matches_code():
    shipped = json.loads((TEMPLATE_DIR / "entity_schema.json").read_text(encoding="utf-8"))
    assert shipped == schema_document()
    assert shipped["version"] == SCHEMA_VERSION == 4


def test_schema_declares_identity_files_for_every_entity():
    entities = schema_document()["entities"]
    assert set(entities) == {"task", "spike", "finding"}
    for spec in entities.values():
        assert spec["identity_files"]
        assert spec["metadata_file"] in spec["identity_files"] or spec["metadata_file"] == "{entry}.md"
    assert entities["task"]["metadata_file"] == "progress.md"
    assert "handoff.json" not in entities["task"]["identity_files"]


def test_legacy_v3_schema_is_migratable_not_current():
    assert classify_schema({"version": 3, "entities": ENTITY_SPECS}, source="x") is False


def test_invalid_or_pre_v3_schema_rejected():
    for bad in (
        {"version": 1},
        {"version": 2},
        {"version": 3},
        {"version": 3, "entities": {}},
        {"version": 4},
        {"version": 4, "entities": {}},
        {"version": 5},
    ):
        with pytest.raises(TaskDataError):
            classify_schema(bad, source="x")
    with pytest.raises(TaskDataError):
        validate_schema({"version": 3, "entities": ENTITY_SPECS}, source="x")


def test_current_schema_reads_marker(tmp_path: Path):
    assert current_schema(tmp_path) is False
    marker = tmp_path / SCHEMA_PATH
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"version": 3, "entities": ENTITY_SPECS}), encoding="utf-8")
    assert current_schema(tmp_path) is False
    marker.write_text(json.dumps(schema_document()), encoding="utf-8")
    assert current_schema(tmp_path) is True


@pytest.mark.parametrize("version", [True, 3.0, "3", None])
def test_legacy_detection_requires_exact_int(version):
    """布尔/浮点/字符串不得被当成合法旧版标记。"""
    with pytest.raises(TaskDataError):
        classify_schema({"version": version}, source="x")
