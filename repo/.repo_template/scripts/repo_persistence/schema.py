"""Entity schema marker persistence."""

import json
from pathlib import Path

from repo_domain.entity import SCHEMA_PATH, classify_schema
from repo_domain.errors import TaskDataError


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
