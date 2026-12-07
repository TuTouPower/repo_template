"""test_id_scan.py - _id_scan.py 跨分支/跨 worktree 四位编号扫描、互斥分配与 findings/spikes CLI。"""

from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path
import re
import subprocess
import sys

from factory_paths import FACTORY_ROOT
import pytest

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from _id_scan import IdScanError, allocate, allocate_dir, scan_max_id
import findings as findings_mod
from git_repo_support import entity_schema_text, get_controlled_git_env
from repo_task.context import RepoContext
import spikes as spikes_mod

FINDING_DIRS = ("docs/findings",)
SPIKE_DIRS = ("docs/spikes",)


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        env=get_controlled_git_env(),
    )


def _init_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "docs" / "findings").mkdir(parents=True)
    (repo / "docs" / "findings" / ".gitkeep").write_text("", encoding="utf-8")
    (repo / ".repo_template").mkdir(exist_ok=True)
    (repo / ".repo_template/entity_schema.json").write_text(entity_schema_text(), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def _commit_entry(repo, rel, text="# entry\n", msg="add entry"):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if rel in {"docs/pending.md", "docs/findings.md"}:
        (repo / ".repo_template/entity_schema.json").unlink(missing_ok=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)


def _bind(monkeypatch, repo):
    for module in (findings_mod, spikes_mod):
        monkeypatch.setattr(module, "main", partial(module.main, repo=RepoContext.for_root(repo)))


def _migrate_ledger(repo, *, write=False):
    from md_format import MdFormatError
    from template_sync.context import SyncContext, SyncError
    from template_sync.entity_storage_migration import migrate_entity_storage

    sync = SyncContext.for_consumer(repo)
    try:
        reports = migrate_entity_storage(sync, write=write)
        if not write:
            print("dry-run: " + "; ".join(reports), file=sys.stderr)
        return reports
    except (SyncError, IdScanError, MdFormatError, ValueError) as error:
        raise SystemExit(str(error)) from error


# ---------- 四位编号扫描（findings / spikes / tasks） ----------


def test_empty_history_starts_at_zero(tmp_path):
    repo = _init_repo(tmp_path)
    assert scan_max_id(repo, "d") == 0


def test_entries_drive_max(tmp_path):
    repo = _init_repo(tmp_path)
    _commit_entry(repo, "docs/findings/d0007_bug.md")
    _commit_entry(repo, "docs/findings/d0002_debt.md")
    assert scan_max_id(repo, "d") == 7


def test_non_entry_filenames_and_three_digit_ignored(tmp_path):
    repo = _init_repo(tmp_path)
    _commit_entry(repo, "docs/findings/README.md")
    _commit_entry(repo, "docs/findings/notes.md")
    _commit_entry(repo, "docs/findings/d0013_ok.md")
    assert scan_max_id(repo, "d") == 13

    for bad in (
        "docs/findings/d01_short.md",
        "docs/findings/d001_three.md",
        "docs/findings/d0000_placeholder.md",
        "docs/findings/d0012_Upper.md",
    ):
        sub = tmp_path / bad.split("/")[-1].removesuffix(".md")
        sub.mkdir()
        bad_repo = _init_repo(sub)
        _commit_entry(bad_repo, bad)
        with pytest.raises(IdScanError, match="非规范实体编号格式"):
            scan_max_id(bad_repo, "d")


def test_ids_use_four_digits_up_to_9999(tmp_path):
    repo = _init_repo(tmp_path)
    _commit_entry(repo, "docs/findings/d1024_big.md")
    assert scan_max_id(repo, "d") == 1024


def test_other_branch_bigger_id_is_picked_up(tmp_path):
    repo = _init_repo(tmp_path)
    _commit_entry(repo, "docs/findings/d0003_main.md")
    _git(repo, "checkout", "-b", "feature")
    _commit_entry(repo, "docs/findings/d0005_feature.md")
    _git(repo, "checkout", "main")
    assert scan_max_id(repo, "d") == 5


def test_worktree_uncommitted_entry_picked_up(tmp_path):
    repo = _init_repo(tmp_path)
    _commit_entry(repo, "docs/findings/d0003_main.md")
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "--detach", str(worktree))
    (worktree / "docs/findings/d0009_wip.md").write_text("x\n", encoding="utf-8")
    assert scan_max_id(repo, "d") == 9


def test_duplicate_within_source_fails(tmp_path):
    repo = _init_repo(tmp_path)
    _commit_entry(repo, "docs/findings/d0010_open.md")
    _commit_entry(repo, "docs/findings/d0010_closed.md")
    with pytest.raises(IdScanError, match="d0010"):
        scan_max_id(repo, "d")


def test_duplicate_across_sources_not_reported(tmp_path):
    repo = _init_repo(tmp_path)
    _commit_entry(repo, "docs/findings/d0010_main.md")
    _git(repo, "checkout", "-b", "feature")
    _git(repo, "rm", "-q", "docs/findings/d0010_main.md")
    _commit_entry(repo, "docs/findings/d0010_feature.md")
    _git(repo, "checkout", "main")
    assert scan_max_id(repo, "d") == 10


def test_git_failure_wrapped(tmp_path):
    not_a_repo = tmp_path / "norepo"
    not_a_repo.mkdir()
    with pytest.raises(IdScanError):
        scan_max_id(not_a_repo, "d")


# ---------- 互斥分配 ----------


def test_allocate_creates_file_and_returns_path(tmp_path):
    repo = _init_repo(tmp_path)
    path = allocate(
        repo,
        prefix="d",
        target_dir=repo / "docs/findings",
        slug="new_item",
        body="# {id} demo\n",
    )
    assert path == repo / "docs/findings/d0001_new_item.md"
    assert path.is_file()
    assert path.read_text(encoding="utf-8") == "# d0001 demo\n"


def test_allocate_increments_sequentially(tmp_path):
    repo = _init_repo(tmp_path)
    f1 = allocate(
        repo,
        prefix="d",
        target_dir=repo / "docs/findings",
        slug="first",
        body="# {id}\n",
    )
    f2 = allocate(
        repo,
        prefix="d",
        target_dir=repo / "docs/findings",
        slug="second",
        body="# {id}\n",
    )
    assert f1.name == "d0001_first.md"
    assert f2.name == "d0002_second.md"


def test_allocate_rejects_bad_slug(tmp_path):
    repo = _init_repo(tmp_path)
    for bad in ("Upper", "has space", "dash-separated", "d0001-prefix", ""):
        with pytest.raises(IdScanError):
            allocate(
                repo,
                prefix="d",
                target_dir=repo / "docs/findings",
                slug=bad,
                body="# {id}\n",
            )


def test_allocate_rejects_retired_p_prefix(tmp_path):
    repo = _init_repo(tmp_path)
    with pytest.raises((IdScanError, ValueError)):
        allocate(
            repo,
            prefix="p",
            target_dir=repo / "docs/findings",
            slug="bad",
            body="# {id}\n",
        )


# ---------- findings / spikes CLI ----------


def test_findings_new_prints_path(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    _bind(monkeypatch, repo)
    findings_mod.main(["new", "--slug", "uv_lock_marker"])
    assert capsys.readouterr().out == "docs/findings/d0001_uv_lock_marker.md\n"


def test_findings_list_empty(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    _bind(monkeypatch, repo)
    findings_mod.main(["list"])
    assert capsys.readouterr().out == "(no findings)\n"


def test_findings_rename_command_is_removed(tmp_path, monkeypatch):
    """固定身份不变量：findings 不提供 slug 改名接口。"""
    repo = _init_repo(tmp_path)
    _bind(monkeypatch, repo)
    with pytest.raises(SystemExit):
        findings_mod.main(["rename", "d0001", "--slug", "renamed", "--write"])


def _init_spikes(repo):
    (repo / "docs/spikes").mkdir(parents=True, exist_ok=True)
    template = repo / ".repo_template/docs/spike_report_template.md"
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(
        "---\nsid: \"{id}\"\nslug: \"{slug}\"\nstatus: \"active\"\n---\n\n# Spike {id}: {title}\n",
        encoding="utf-8",
    )


def test_spikes_new_creates_dir_from_template(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    _init_spikes(repo)
    _bind(monkeypatch, repo)
    spikes_mod.main(["new", "--slug", "uv_lock"])
    out = capsys.readouterr().out.strip()
    assert out == "docs/spikes/s0001_uv_lock"
    report = repo / out / "report.md"
    assert report.is_file()
    assert "# Spike s0001" in report.read_text(encoding="utf-8")


def test_spikes_new_format_failure_publishes_no_directory(tmp_path, monkeypatch, capsys):
    """A18：目录条目在临时目录准备并格式化，失败不发布、不残留临时目录。"""
    from md_format import MdFormatError

    repo = _init_repo(tmp_path)
    _init_spikes(repo)
    _bind(monkeypatch, repo)

    def fail_format(_path):
        raise MdFormatError("simulated spike format failure")

    monkeypatch.setattr(spikes_mod, "format_file", fail_format)

    with pytest.raises(SystemExit, match="simulated spike format failure"):
        spikes_mod.main(["new", "--slug", "atomic_spike"])

    assert not (repo / "docs/spikes/s0001_atomic_spike").exists()
    assert capsys.readouterr().out == ""
    assert scan_max_id(repo, "s") == 0


def test_spikes_new_formats_report_file(tmp_path, monkeypatch):
    """验证 spikes new 传入的具体格式化目标为 report.md 文件而非目录（Issue #58）。"""
    repo = _init_repo(tmp_path)
    _init_spikes(repo)
    _bind(monkeypatch, repo)

    formatted_target = []

    def mock_format(path):
        formatted_target.append(path)

    monkeypatch.setattr(spikes_mod, "format_file", mock_format)
    spikes_mod.main(["new", "--slug", "verify_format"])

    assert len(formatted_target) == 1
    assert formatted_target[0].name == "report.md"


def test_allocate_dir_formatter_failure_cleans_up(tmp_path):
    """A18：allocate_dir 在 formatter 抛错时原子回滚临时目录。"""
    repo = _init_repo(tmp_path)
    target = repo / "docs/spikes"
    target.mkdir(parents=True)

    def explode(_path):
        raise ValueError("formatter failed")

    with pytest.raises(ValueError, match="formatter failed"):
        allocate_dir(
            repo, prefix="s", target_dir=target,
            slug="flaky", files={"report.md": "# {id}\n"},
            formatter=explode,
        )

    assert not (target / "s0001_flaky").exists()
    assert list(target.glob(".tmp_*")) == []
    assert scan_max_id(repo, "s") == 0


def test_allocate_formatter_failure_cleans_up(tmp_path):
    """A18：allocate 在 formatter 抛错时清理临时文件并不占号。"""
    repo = _init_repo(tmp_path)
    target = repo / "docs/findings"
    target.mkdir(parents=True, exist_ok=True)

    def explode(_path):
        raise ValueError("formatter failed")

    with pytest.raises(ValueError, match="formatter failed"):
        allocate(repo, prefix="d", target_dir=target, slug="flaky", body="# {id}\n", formatter=explode)

    assert not (target / "d0001_flaky.md").exists()
    assert list(target.glob(".tmp_*")) == []
    assert scan_max_id(repo, "d") == 0


def test_spikes_new_requires_template(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    _bind(monkeypatch, repo)
    with pytest.raises(SystemExit, match="缺.*模板"):
        spikes_mod.main(["new", "--slug", "uv_lock"])


def test_spikes_list_reports_state(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path)
    _init_spikes(repo)
    _bind(monkeypatch, repo)
    spikes_mod.main(["new", "--slug", "uv_lock"])
    capsys.readouterr()
    spikes_mod.main(["list"])
    out = capsys.readouterr().out
    assert "active" in out
    assert "s0001_uv_lock" in out


# ---------- A11：旧单文件总账必须显式迁移，运行期不再解析正文 ----------


def test_allocation_blocks_on_legacy_ledger_and_hints_migration(tmp_path):
    """A11：存在旧总账时拒绝分配编号；提示显式迁移，不静默跳号。"""
    repo = _init_repo(tmp_path)
    _commit_entry(
        repo,
        "docs/findings.md",
        text="# 发现总账\n\n## d047 cli 退出码\n\n- 现状：有效\n",
    )

    with pytest.raises(IdScanError, match="apply"):
        allocate(repo, prefix="d", target_dir=repo / "docs/findings",
                 slug="demo", body="# dNNNN demo\n")
    assert scan_max_id(repo, "d") == 0


def test_migrate_legacy_findings_splits_entries(tmp_path, monkeypatch):
    """A11：findings 旧总账显式迁移为四位 dNNNN_slug.md 并解锁分配。"""
    repo = _init_repo(tmp_path)
    _bind(monkeypatch, repo)
    (repo / "docs/findings.md").write_text(
        "# 发现总账\n\n## d012 uv lock 平台标记\n\n- 现状：有效\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "legacy findings")

    _migrate_ledger(repo, write=True)
    assert not (repo / "docs/findings.md").exists()
    assert (repo / "docs/findings/d0012_uv_lock.md").is_file()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "migrate legacy findings")

    findings_mod.main(["new", "--slug", "next_fact"])
    assert (repo / "docs/findings/d0013_next_fact.md").is_file()


def test_historical_branch_is_isolated_from_current_allocation(tmp_path, monkeypatch):
    """旧协议来源保留作历史；不阻断当前取号，也不能作为新协议来源。"""
    from _id_scan import branch_uses_current_schema

    repo = _init_repo(tmp_path)
    _bind(monkeypatch, repo)
    _git(repo, "checkout", "-b", "legacy")
    _commit_entry(repo, "docs/pending.md", text="# 待办\n\n### p010 旧事\n")
    _git(repo, "checkout", "main")
    findings_mod.main(["new", "--slug", "demo"])
    assert (repo / "docs/findings/d0001_demo.md").is_file()
    assert not branch_uses_current_schema(repo, "legacy")


def test_migrate_legacy_pending_converts_into_tasks(tmp_path, monkeypatch):
    """P1-11 / v3：旧 docs/pending.md 在 entity_storage 迁移中拆并入 docs/tasks/tNNNN_*。"""
    repo = _init_repo(tmp_path)
    _bind(monkeypatch, repo)
    (repo / "docs/pending.md").write_text(
        "# 待办\n\n### p047 cli 退出码（2026-07-01 发现）\n\n- 处理：未开\n",
        encoding="utf-8",
    )
    (repo / ".repo_template/entity_schema.json").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "legacy pending")

    _migrate_ledger(repo, write=True)
    assert not (repo / "docs/pending.md").exists()
    assert not (repo / "docs/pending").exists()
    assert (repo / "docs/tasks/t0001_cli/progress.md").is_file()
    assert (repo / "docs/tasks/t0001_cli/task.md").is_file()


def test_migrate_legacy_dry_run_is_read_only(tmp_path, capsys):
    repo = _init_repo(tmp_path)
    (repo / "docs/pending.md").write_text("# 待办\n\n### p001 old\n", encoding="utf-8")
    before = (repo / "docs/pending.md").read_bytes()

    _migrate_ledger(repo)

    assert "dry-run" in capsys.readouterr().err
    assert (repo / "docs/pending.md").read_bytes() == before
    assert not (repo / "docs/tasks/t0001_old").exists()


def test_migrate_legacy_deduplicates_same_number_occupied(tmp_path):
    """统一计划对同号不同 slug 一次性改号消除重复并升四位。"""
    repo = _init_repo(tmp_path)
    (repo / "docs/findings/d012_other.md").write_text("# d012 既有\n", encoding="utf-8")
    (repo / "docs/findings.md").write_text(
        "# 发现\n\n## d012 uv lock 平台标记\n\n- 现状：有效\n", encoding="utf-8"
    )

    _migrate_ledger(repo, write=True)
    assert not (repo / "docs/findings.md").exists()
    files = sorted((repo / "docs/findings").glob("d*.md"))
    from _id_scan import parse_entry_file_name

    nums = [parse_entry_file_name("d", f.name)[0] for f in files]
    assert len(nums) == len(set(nums)), [f.name for f in files]
    assert "uv lock" in "\n".join(f.read_text(encoding="utf-8") for f in files)


def test_ledger_executor_leaves_formatting_to_apply(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    (repo / "docs/findings.md").write_text("# 发现\n\n## d012 uv lock\n\n原始结论。\n")

    def fail_format(_path):
        raise AssertionError("per-migration formatting is forbidden")

    monkeypatch.setattr(__import__("md_format"), "format_file", fail_format)
    _migrate_ledger(repo, write=True)
    assert not (repo / "docs/findings.md").exists()
    assert (repo / "docs/findings/d0012_uv_lock.md").is_file()


def test_migrate_legacy_keeps_all_heading_levels(tmp_path):
    """旧总账含 # d013 / ###### d014 时不得静默丢条目（DS L254）。"""
    repo = _init_repo(tmp_path)
    (repo / "docs/findings.md").write_text(
        "# 发现\n\n# d013 first level\n\n- 现状：有效\n\n"
        "###### d014 sixth level\n\n- 现状：有效\n",
        encoding="utf-8",
    )

    _migrate_ledger(repo, write=True)
    assert (repo / "docs/findings/d0013_first_level.md").is_file()
    assert (repo / "docs/findings/d0014_sixth_level.md").is_file()
    assert not (repo / "docs/findings.md").exists()


# ---------- 分支内同号迁移残留与并发安全 ----------


def test_spike_duplicate_within_branch_fails(tmp_path):
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "feature")
    _commit_entry(repo, "docs/spikes/s0012_probe/report.md", text="# s0012\n")
    _commit_entry(repo, "docs/spikes/s0012_other/report.md", text="# s0012\n")
    _git(repo, "checkout", "main")
    with pytest.raises(IdScanError, match="s0012"):
        scan_max_id(repo, "s")


def _allocate_worker(repo_str: str, slug: str) -> str:
    """进程池 worker：跨进程调用 allocate，验证 id_lock 的互斥取号。"""
    sys.path.insert(0, str(SCRIPTS_DIR))
    from _id_scan import allocate

    repo = Path(repo_str)
    return allocate(
        repo,
        prefix="d",
        target_dir=repo / "docs/findings",
        slug=slug,
        body="# {id}\n",
    ).name


def test_concurrent_allocation_yields_unique_ids(tmp_path):
    """并发 worker 不会撞号：编号连续、文件名唯一、每个条目都落盘。"""
    repo = _init_repo(tmp_path)
    slugs = [f"worker_{index:02d}" for index in range(8)]
    with ProcessPoolExecutor(max_workers=4) as pool:
        names = list(pool.map(_allocate_worker, [str(repo)] * len(slugs), slugs))

    assert len(set(names)) == len(slugs)
    assert sorted(int(name[1:5]) for name in names) == list(range(1, len(slugs) + 1))
    for name in names:
        assert (repo / "docs/findings" / name).is_file()


def test_allocate_dir_rejects_paths_escaping_target(tmp_path):
    """files 键不得为绝对路径或含 ..，且失败时不在外部留文件（Issue #80）。"""
    repo = _init_repo(tmp_path)
    target = repo / "docs/spikes"
    target.mkdir(parents=True, exist_ok=True)
    for bad in ("../escape.txt", "/tmp/escape.txt", "a/../../escape.txt", "a\\b.txt"):
        with pytest.raises(IdScanError, match="文件名非法"):
            allocate_dir(
                repo,
                prefix="s",
                target_dir=target,
                slug="safe",
                files={bad: "x"},
            )
    assert not (repo / "docs/escape.txt").exists()
    assert not (repo.parent / "escape.txt").exists()
