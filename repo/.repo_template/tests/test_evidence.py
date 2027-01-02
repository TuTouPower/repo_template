"""黑盒证据声明、文件与评审指纹契约。"""
import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from repo_persistence.context import TaskDataError
from repo_services.monitoring.governance import read_verification_summary
from repo_services.monitoring.review_scope import review_scope_fingerprint

pytestmark = pytest.mark.contract


def _report(rows: str) -> str:
    return (
        "## 收尾报告\n\n### 验收与验证\n\n- 测试：pytest 通过\n"
        "- 黑盒：CLI 实测导入、导出成功。\n"
        f"- 证据：\n{rows}\n- review：PASS\n"
    )


def test_exact_evidence_paths_and_review_scope(tmp_path: Path):
    directory = tmp_path / ".scratch/e2e_t0001"
    (directory / "截图").mkdir(parents=True)
    paths = ["a.log", "截图/导出、详情 1,2.png"]
    rows = "\n".join(f"    - `{path}`" for path in paths)
    for path in paths:
        (directory / path).write_bytes(b"ok")
    result = read_verification_summary(_report(rows), root=tmp_path, tid="t0001")
    assert result["evidence"] == dict.fromkeys(paths, hashlib.sha256(b"ok").hexdigest())

    def scope(items):
        return review_scope_fingerprint(
            "HEAD", "docs/tasks/t0001_alpha", repo_root=tmp_path,
            before_entries={}, after_entries={}, progress_text="---\ntid: t0001\n---\n" + _report(items),
        )

    original = scope(rows)
    (directory / "extra.log").write_bytes(b"ok")
    assert original == scope(rows)
    assert original != scope(rows.replace("a.log", "extra.log"))
    (directory / paths[1]).write_bytes(b"")
    with pytest.raises(TaskDataError, match="为空文件"):
        scope(rows)
    (directory / paths[1]).unlink()
    with pytest.raises(TaskDataError, match="导出、详情") as error:
        scope(rows)
    assert "a.log" not in str(error.value)
    (directory / paths[1]).symlink_to(directory / paths[0])
    with pytest.raises(TaskDataError, match="符号链接"):
        scope(rows)


@pytest.mark.parametrize("rows", [
    "    - `/abs`", "    - `../other`", "    - `.scratch/e2e_t0002/a.log`",
    "    - `a.log`\n    - `a.log`", "    - `a.log`、`b.log`", "    - a.log",
    "- 证据：", "    - `a.log`\n- `other.log`", "    - `sub/`", "    - `sub`",
])
def test_invalid_evidence_rejected(tmp_path: Path, rows: str):
    directory = tmp_path / ".scratch/e2e_t0001/sub"
    directory.mkdir(parents=True)
    (directory / "a.log").write_bytes(b"ok")
    with pytest.raises(TaskDataError, match="证据"):
        read_verification_summary(_report(rows), root=tmp_path, tid="t0001")
