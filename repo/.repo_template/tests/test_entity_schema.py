"""实体 schema 契约：版本 3 声明正交三实体（task/spike/finding），旧版 v1/v2 识别为待迁移。"""

import json
import sys
from pathlib import Path

import pytest

TEMPLATE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TEMPLATE_DIR / "scripts"))

from repo_task.entity_schema import (
    SCHEMA_PATH,
    SCHEMA_VERSION,
    V2_ENTITY_SPECS,
    classify_schema,
    current_schema,
    schema_document,
    validate_schema,
)
from repo_task.context import TaskDataError

pytestmark = pytest.mark.contract


def test_shipped_schema_matches_code():
    shipped = json.loads((TEMPLATE_DIR / "entity_schema.json").read_text(encoding="utf-8"))
    assert shipped == schema_document()
    assert shipped["version"] == SCHEMA_VERSION == 3


def test_schema_declares_identity_files_for_every_entity():
    entities = schema_document()["entities"]
    assert set(entities) == {"task", "spike", "finding"}
    for spec in entities.values():
        assert spec["identity_files"]
        assert spec["metadata_file"] in spec["identity_files"] or spec["metadata_file"] == "{entry}.md"
    assert entities["task"]["metadata_file"] == "progress.md"
    assert "handoff.json" not in entities["task"]["identity_files"]


@pytest.mark.parametrize(
    "legacy_data",
    [
        {"version": 1},
        {"version": 2, "entities": V2_ENTITY_SPECS},
    ],
)
def test_legacy_v1_and_v2_schema_are_not_current(legacy_data):
    assert classify_schema(legacy_data, source="x") is False


def test_invalid_schema_rejected():
    with pytest.raises(TaskDataError):
        classify_schema({"version": 2}, source="x")
    with pytest.raises(TaskDataError):
        classify_schema({"version": 3}, source="x")
    with pytest.raises(TaskDataError):
        classify_schema({"version": 3, "entities": {}}, source="x")
    with pytest.raises(TaskDataError):
        classify_schema({"version": 4}, source="x")
    with pytest.raises(TaskDataError):
        validate_schema({"version": 1}, source="x")


def test_current_schema_reads_marker(tmp_path: Path):
    assert current_schema(tmp_path) is False
    marker = tmp_path / SCHEMA_PATH
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"version": 1}), encoding="utf-8")
    assert current_schema(tmp_path) is False
    marker.write_text(json.dumps({"version": 2, "entities": V2_ENTITY_SPECS}), encoding="utf-8")
    assert current_schema(tmp_path) is False
    marker.write_text(json.dumps(schema_document()), encoding="utf-8")
    assert current_schema(tmp_path) is True


@pytest.mark.parametrize("version", [True, 1.0, "1", None])
def test_legacy_detection_requires_exact_int(version):
    """布尔/浮点/字符串不得被当成合法旧版标记。"""
    with pytest.raises(TaskDataError):
        classify_schema({"version": version}, source="x")
