"""_id_scan 统一发布原语与统一扫描口径的回归测试。

覆盖：可预测临时路径 symlink 覆写（P0-3）、fsync/软链/异常包装发布原语（L251）、
旧布局目录阻断（L250）、kind=dir 嵌套口径（L252）、旧总账 heading 级别（L254）、
规范 padding（L258）、真实迁移命令提示（P1-11）。
"""

import re
import subprocess
import sys
from pathlib import Path

import pytest

FACTORY_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = FACTORY_DIR.parent / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(FACTORY_DIR))

from repo_persistence.id_scan import (  # noqa: E402
    IdScanError,
    allocate,
    allocate_dir,
    canonical_entry_id,
    parse_entry_dir_name,
    parse_entry_file_name,
    scan_max_id,
)
from git_repo_support import get_controlled_git_env  # noqa: E402
from git_repo_support import entity_schema_text

SPIKE_DIRS = ("docs/spikes",)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
        env=get_controlled_git_env(),
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "docs/findings").mkdir(parents=True)
    (repo / "docs/findings/.gitkeep").write_text("", encoding="utf-8")
    (repo / ".repo_template").mkdir(exist_ok=True)
    (repo / ".repo_template/entity_schema.json").write_text(entity_schema_text())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def _commit_entry(repo: Path, rel: str, text: str = "# entry\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if rel in {"docs/pending.md", "docs/findings.md"}:
        (repo / ".repo_template/entity_schema.json").unlink(missing_ok=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"add {rel}")


# ---------------------------------------------------------------------------
# P0-3 / L251：统一发布原语
# ---------------------------------------------------------------------------


def test_allocate_does_not_follow_predictable_tmp_symlink(tmp_path: Path):
    """旧实现写固定 .tmp_d0001_evil.md 会跟随软链覆写仓外文件；新实现用唯一命名。"""
    repo = _init_repo(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("CRITICAL OUTSIDE DATA\n", encoding="utf-8")
    tmp_link = repo / "docs/findings/.tmp_d0001_evil.md"
    tmp_link.symlink_to(outside)

    path = allocate(
        repo, prefix="d", target_dir=repo / "docs/findings",
        slug="evil", body="# {id} evil\n",
    )

    assert path == repo / "docs/findings/d0001_evil.md"
    assert path.is_file()
    assert outside.read_text(encoding="utf-8") == "CRITICAL OUTSIDE DATA\n"
    assert tmp_link.is_symlink()
    assert list((repo / "docs/findings").glob(".tmp_*")) == [tmp_link]


def test_allocate_rejects_symlinked_target_dir(tmp_path: Path):
    repo = _init_repo(tmp_path)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (repo / "docs/findings/.gitkeep").unlink()
    (repo / "docs/findings").rmdir()
    (repo / "docs/findings").symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(IdScanError, match="软链"):
        allocate(
            repo, prefix="d", target_dir=repo / "docs/findings",
            slug="evil", body="# {id} evil\n",
        )
    assert list(outside_dir.iterdir()) == []


def test_publish_staged_file_rejects_symlinked_target(tmp_path: Path):
    """发布前显式拒绝目标软链，不得 os.replace 到软链上覆写仓外文件。"""
    from repo_persistence import id_scan

    parent = tmp_path / "staging_area"
    parent.mkdir()
    staging = parent / "staging.md"
    staging.write_text("# content\n", encoding="utf-8")
    outside = tmp_path / "outside_victim.md"
    outside.write_text("CRITICAL OUTSIDE DATA\n", encoding="utf-8")
    target = parent / "d0001_evil.md"
    target.symlink_to(outside)

    with pytest.raises(IdScanError, match="软链|已存在"):
        id_scan._publish_staged_file(staging, target)
    assert outside.read_text(encoding="utf-8") == "CRITICAL OUTSIDE DATA\n"
    assert staging.is_file()


def test_allocate_dir_rejects_symlinked_target_dir(tmp_path: Path):
    repo = _init_repo(tmp_path)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (repo / "docs/spikes").symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(IdScanError, match="软链"):
        allocate_dir(
            repo, prefix="s", target_dir=repo / "docs/spikes",
            slug="evil", files={"report.md": "# {id}\n"},
        )
    assert list(outside_dir.iterdir()) == []


def test_allocate_dir_does_not_follow_predictable_tmp_symlink(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "docs/spikes").mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("CRITICAL OUTSIDE DATA\n", encoding="utf-8")
    tmp_link = repo / "docs/spikes/.tmp_s0001_evil"
    tmp_link.symlink_to(outside)

    path = allocate_dir(
        repo, prefix="s", target_dir=repo / "docs/spikes",
        slug="evil", files={"report.md": "# {id}\n"},
    )

    assert path == repo / "docs/spikes/s0001_evil"
    assert (path / "report.md").is_file()
    assert outside.read_text(encoding="utf-8") == "CRITICAL OUTSIDE DATA\n"
    assert tmp_link.is_symlink()


def test_publish_io_error_is_wrapped_as_id_scan_error(tmp_path: Path):
    """formatter 抛底层 OSError 时统一包装为 IdScanError，且清理临时文件。"""
    repo = _init_repo(tmp_path)
    target = repo / "docs/findings"

    def formatter(_path):
        raise IsADirectoryError("simulated directory where file expected")

    with pytest.raises(IdScanError, match="I/O 失败"):
        allocate(
            repo, prefix="d", target_dir=target,
            slug="atomic", body="# {id}\n", formatter=formatter,
        )
    assert not list(target.glob(".tmp_*"))
    assert not (target / "d0001_atomic.md").exists()


def test_publish_business_exception_propagates_unchanged(tmp_path: Path):
    """formatter 的业务异常不属于 I/O 失败，须原样传播以便调用方分类处理。"""
    repo = _init_repo(tmp_path)

    def explode(_path):
        raise ValueError("formatter failed")

    with pytest.raises(ValueError, match="formatter failed"):
        allocate(
            repo, prefix="d", target_dir=repo / "docs/findings",
            slug="flaky", body="# {id}\n", formatter=explode,
        )
    assert not list((repo / "docs/findings").glob(".tmp_*"))


# ---------------------------------------------------------------------------
# L250：旧布局目录与旧总账阻断
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "legacy_rel",
    [
        "docs/findings/nested/d0001_old.md",
        "docs/findings/archive/d0002_old.md",
    ],
)
def test_legacy_layout_dir_blocks_allocation_and_hints_real_command(
    tmp_path: Path, legacy_rel: str
):
    repo = _init_repo(tmp_path)
    _commit_entry(repo, legacy_rel)

    with pytest.raises(IdScanError) as exc:
        allocate(
            repo, prefix="d", target_dir=repo / "docs/findings",
            slug="next", body="# {id}\n",
        )
    assert "apply" in str(exc.value)
    assert "内置迁移" in str(exc.value)


def test_legacy_layout_dir_in_other_branch_blocks_allocation(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "legacy")
    _commit_entry(repo, "docs/findings/nested/d0001_old.md")
    _git(repo, "checkout", "main")

    with pytest.raises(IdScanError, match="嵌套条目|legacy"):
        allocate(
            repo, prefix="d", target_dir=repo / "docs/findings",
            slug="next", body="# {id}\n",
        )


def test_legacy_ledger_hints_real_sync_command(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _commit_entry(repo, "docs/findings.md", text="# 发现\n\n### d047 old\n")

    with pytest.raises(IdScanError) as exc:
        allocate(
            repo, prefix="d", target_dir=repo / "docs/findings",
            slug="next", body="# {id}\n",
        )
    assert "repo_sync.py apply" in str(exc.value)


# ---------------------------------------------------------------------------
# L252 / L254 / L258：统一扫描口径
# ---------------------------------------------------------------------------


def test_branch_dir_scan_ignores_nested_spike_dirs(tmp_path: Path):
    repo = _init_repo(tmp_path)
    _commit_entry(repo, "docs/spikes/misc/s0005_fixture/report.md", text="# s0005\n")
    assert scan_max_id(repo, "s") == 0

    _commit_entry(repo, "docs/spikes/s0007_real/report.md", text="# s0007\n")
    assert scan_max_id(repo, "s") == 7


def test_worktree_and_branch_dir_scan_agree_on_nesting(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "docs/spikes/misc/s0005_fixture").mkdir(parents=True)
    (repo / "docs/spikes/misc/s0005_fixture/report.md").write_text("# s0005\n", encoding="utf-8")
    assert scan_max_id(repo, "s") == 0


def test_canonical_padding_helpers():
    assert canonical_entry_id("d", 1) == "d0001"
    assert canonical_entry_id("d", 1024) == "d1024"
    assert parse_entry_file_name("d", "d0001_demo.md") == (1, "demo")
    assert parse_entry_file_name("d", "d1024_big.md") == (1024, "big")
    assert parse_entry_file_name("d", "d001_short.md") is None
    assert parse_entry_file_name("d", "d0000_placeholder.md") is None
    assert parse_entry_file_name("d", "d00001_five.md") is None
    assert parse_entry_dir_name("s", "s0001_uv_lock") == (1, "uv_lock")
    assert parse_entry_dir_name("s", "s001_short") is None
    assert parse_entry_dir_name("s", "s0000_placeholder") is None


@pytest.mark.parametrize(
    "bad_rel",
    [
        "docs/findings/d001_three.md",
        "docs/findings/d0000_zero.md",
        "docs/findings/d00001_five.md",
    ],
)
def test_non_canonical_padding_is_ignored_by_scan(tmp_path: Path, bad_rel: str):
    repo = _init_repo(tmp_path)
    _commit_entry(repo, bad_rel)
    with pytest.raises(IdScanError, match="非规范实体编号格式"):
        scan_max_id(repo, "d")


def test_publish_dir_atomic_and_rejects_invalid_inputs(tmp_path: Path):
    """共享 publish_dir 支持字节附加文件、校验文本非空并在异常/非法参数时零副作用。"""
    from repo_persistence.id_scan import publish_dir

    repo = _init_repo(tmp_path)
    target_dir = repo / "docs/tasks"

    with pytest.raises(IdScanError, match="目录名非法"):
        publish_dir(repo, target_dir=target_dir, entry_name=".tmp_hidden", files={"a.md": "ok"})
    with pytest.raises(IdScanError, match="目录名非法"):
        publish_dir(repo, target_dir=target_dir, entry_name="../escape", files={"a.md": "ok"})
    with pytest.raises(IdScanError, match="不能为空"):
        publish_dir(repo, target_dir=target_dir, entry_name="t0001_empty", files={})
    with pytest.raises(IdScanError, match="内容为空"):
        publish_dir(repo, target_dir=target_dir, entry_name="t0001_blank", files={"task.md": "   \n"})
    assert not (target_dir / "t0001_blank").exists()
    assert not list(target_dir.glob(".tmp_*")) if target_dir.exists() else True

    published = publish_dir(
        repo,
        target_dir=target_dir,
        entry_name="t0001_demo",
        files={"task.md": "# demo\n", "assets/empty.keep": b""},
    )
    assert published == target_dir / "t0001_demo"
    assert (published / "task.md").read_text(encoding="utf-8") == "# demo\n"
    assert (published / "assets/empty.keep").read_bytes() == b""
    assert not list(target_dir.glob(".tmp_*"))
