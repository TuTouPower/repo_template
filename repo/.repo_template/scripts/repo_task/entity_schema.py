"""当前实体协议边界；不包含任何旧路径或旧格式解析。

schema 是消费方读取实体身份与创建时间的机器契约：
- `identity_files`：定义实体身份的文件（相对条目根）；其余附属文件不参与身份判断。
- `metadata_file`：承载 front matter（含 `created_at`）的文件。
- `{entry}`：规范条目名（`dNNNN_slug` / `sNNNN_slug` 等索引前缀加 slug）。

版本 1 与版本 2（含独立 pending 实体）识别为待迁移旧版而非损坏。
"""
import copy
import json
from pathlib import Path

from .context import TaskDataError

SCHEMA_PATH = ".repo_template/entity_schema.json"
SCHEMA_VERSION = 3
ENTITY_SPECS = {
    "task": {
        "identity_files": ["progress.md", "task.md"],
        "metadata_file": "progress.md",
    },
    "spike": {
        "identity_files": ["report.md"],
        "metadata_file": "report.md",
    },
    "finding": {
        "identity_files": ["{entry}.md"],
        "metadata_file": "{entry}.md",
    },
}
V2_ENTITY_SPECS = {
    "task": {
        "identity_files": ["progress.md", "task.md"],
        "metadata_file": "progress.md",
    },
    "pending": {
        "identity_files": ["{entry}.md"],
        "metadata_file": "{entry}.md",
    },
    "spike": {
        "identity_files": ["report.md"],
        "metadata_file": "report.md",
    },
    "finding": {
        "identity_files": ["{entry}.md"],
        "metadata_file": "{entry}.md",
    },
}
LEGACY_SCHEMA_VERSION = 1
V2_SCHEMA_VERSION = 2


def schema_document() -> dict:
    """当前 schema 的权威文档；迁移与测试共用，避免结构漂移。"""
    return {"version": SCHEMA_VERSION, "entities": copy.deepcopy(ENTITY_SPECS)}


def classify_schema(data, *, source: str) -> bool:
    """返回是否当前版本；可识别的旧版（v1 / v2）返回 False；其余结构非法抛 TaskDataError。"""
    if (
        isinstance(data, dict)
        and set(data) == {"version"}
        and type(data["version"]) is int
        and data["version"] == LEGACY_SCHEMA_VERSION
    ):
        return False
    if not isinstance(data, dict) or set(data) != {"version", "entities"}:
        raise TaskDataError(f"不支持的实体 schema：{source} = {data!r}")
    if type(data["version"]) is int and data["version"] == V2_SCHEMA_VERSION:
        entities = data["entities"]
        if (
            isinstance(entities, dict)
            and set(entities) == set(V2_ENTITY_SPECS)
            and all(entities[name] == spec for name, spec in V2_ENTITY_SPECS.items())
        ):
            return False
        raise TaskDataError(f"不支持的旧版 v2 实体 schema 结构：{source} = {data!r}")
    if type(data["version"]) is not int or data["version"] != SCHEMA_VERSION:
        raise TaskDataError(
            f"不支持的实体 schema 版本：{source} = {data['version']!r}"
            f"（当前 {SCHEMA_VERSION}）"
        )
    entities = data["entities"]
    expected_names = set(ENTITY_SPECS)
    if not isinstance(entities, dict) or set(entities) != expected_names:
        raise TaskDataError(
            f"实体 schema 声明不完整：{source}；须恰好包含 {sorted(expected_names)}"
        )
    for name, expected in ENTITY_SPECS.items():
        if entities[name] != expected:
            raise TaskDataError(
                f"实体 schema 的 {name} 声明与当前协议不符：{source} = {entities[name]!r}"
            )
    return True


def validate_schema(data, *, source: str) -> None:
    """要求当前 schema；旧版给出迁移指引。"""
    if not classify_schema(data, source=source):
        raise TaskDataError(
            f"旧版实体 schema 待迁移：{source}；"
            "先从固定来源运行 repo_sync.py apply 完成内置迁移"
        )


def current_schema(root: Path) -> bool:
    path = root / SCHEMA_PATH
    if path.is_symlink():
        raise TaskDataError(f"实体 schema 标记不能是软链：{path}")
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise TaskDataError(f"无法读取实体 schema 标记 {path}：{error}") from error
    return classify_schema(data, source=str(path))
