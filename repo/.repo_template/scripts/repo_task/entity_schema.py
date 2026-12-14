"""当前实体协议边界（version 4）；仅兼容识别 v3 待升版，拒绝更早期旧结构。

schema 是消费方读取实体身份与创建时间的机器契约：
- `identity_files`：定义实体身份的文件（相对条目根）；其余附属文件不参与身份判断。
- `metadata_file`：承载 front matter（含 `created_at`）的文件。
- `{entry}`：规范条目名（`dNNNN_slug` / `sNNNN_slug` 等索引前缀加 slug）。
"""
import copy
import json
from pathlib import Path

from .context import TaskDataError

SCHEMA_PATH = ".repo_template/entity_schema.json"
SCHEMA_VERSION = 4
V3_SCHEMA_VERSION = 3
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


def schema_document() -> dict:
    """当前 schema 的权威文档；迁移与测试共用，避免结构漂移。"""
    return {"version": SCHEMA_VERSION, "entities": copy.deepcopy(ENTITY_SPECS)}


def _validate_entities_mapping(entities, *, source: str) -> None:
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


def classify_schema(data, *, source: str) -> bool:
    """返回是否当前版本（v4）；可升级的 v3 返回 False；v1/v2 或非法结构抛 TaskDataError。"""
    if not isinstance(data, dict) or set(data) != {"version", "entities"}:
        raise TaskDataError(f"不支持的实体 schema：{source} = {data!r}")
    version = data["version"]
    if type(version) is int and version == V3_SCHEMA_VERSION:
        _validate_entities_mapping(data["entities"], source=source)
        return False
    if type(version) is not int or version != SCHEMA_VERSION:
        raise TaskDataError(
            f"不支持的实体 schema 版本：{source} = {version!r}"
            f"（当前 {SCHEMA_VERSION}，仅支持从 v{V3_SCHEMA_VERSION} 升级）"
        )
    _validate_entities_mapping(data["entities"], source=source)
    return True


def is_current_schema(data, *, source: str) -> bool:
    """只读历史分支判定：当前 v4（结构合法）返回 True；已知历史 v1/v2/v3 返回 False；未来版本或损坏结构抛 TaskDataError。"""
    if not isinstance(data, dict) or "version" not in data:
        raise TaskDataError(f"不支持的实体 schema：{source} = {data!r}")
    version = data["version"]
    if type(version) is not int:
        raise TaskDataError(f"实体 schema version 必须为整数：{source} = {version!r}")
    if version == SCHEMA_VERSION:
        return classify_schema(data, source=source)
    if 1 <= version < SCHEMA_VERSION:
        return False
    raise TaskDataError(
        f"不支持的实体 schema 版本：{source} = {version!r}（当前最高支持 v{SCHEMA_VERSION}）"
    )


def validate_schema(data, *, source: str) -> None:
    """要求当前 schema；v3 给出同步升级指引。"""
    if not classify_schema(data, source=source):
        raise TaskDataError(
            f"旧版实体 schema 待迁移：{source}；"
            "先从固定来源运行 repo_sync.py apply 完成 v4 升级"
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
