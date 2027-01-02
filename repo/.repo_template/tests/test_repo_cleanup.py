"""repo_cleanup.py 机械化清理器的真实目录测试。

在 tmp_path 构造仓库形目录树，直接调用 collect / apply_delete / classify /
main 子进程，覆盖默认类别扫描、docs/ 保护、node/scratch/artifacts/data 点名
清理、--keep 引用保护、硬保护路径永不删、scan 只读。
"""

import json
import os
from contextlib import contextmanager
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from git_env_support import get_controlled_git_env
from git_env_support import init_repo

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from repo_services import cleanup_service as rc

pytestmark = pytest.mark.contract


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """构造带各类垃圾与保护文件的目录树。"""
    repo = tmp_path / "repo"
    (repo / "src/app").mkdir(parents=True)
    (repo / "src/app/__pycache__").mkdir(parents=True)
    (repo / "src/app/__pycache__/m.pyc").write_bytes(b"x")
    (repo / "src/.pytest_cache").mkdir(parents=True)
    (repo / "src/.pytest_cache/README.md").write_text("cache\n")
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts/debug.log").write_text("log\n")
    (repo / "docs").mkdir(parents=True)
    (repo / "docs/runtime").mkdir(parents=True)
    (repo / "docs/runtime/tasks_audit.log").write_text("audit\n")
    (repo / "docs/runtime/dispatch_ledger.jsonl").write_text('{"event": "start"}\n')
    (repo / "docs/guide.log").write_text("log\n")           # docs/ 下 *.log 保护
    (repo / "docs/.DS_Store").write_bytes(b"x")             # docs/ 下 os 类可清
    (repo / ".DS_Store").write_bytes(b"x")
    (repo / "notes.txt~").write_text("swap\n")
    (repo / "AGENTS.md").write_text("agents\n")              # 硬保护
    (repo / "README.md").write_text("readme\n")              # 硬保护
    (repo / "node_modules/pkg").mkdir(parents=True)
    (repo / "node_modules/pkg/index.js").write_text("x\n")
    (repo / ".scratch/exp").mkdir(parents=True)
    (repo / ".scratch/exp/tmp.py").write_text("x\n")
    (repo / ".scratch/exp/ref.txt").write_text("x\n")
    (repo / "artifacts").mkdir(parents=True)
    (repo / "artifacts/out.bin").write_bytes(b"x")
    (repo / "data").mkdir(parents=True)
    (repo / "data/db.sqlite").write_bytes(b"x")
    init_repo(repo)
    return repo


def _collect(repo, categories, keeps=()):
    return rc.collect(repo, categories, list(keeps))


def test_scan_default_categories(tree):
    hits, skipped = _collect(tree, rc.DEFAULT_CATEGORIES)
    paths = {h["path"] for h in hits}
    # 命中：src pycache、pytest、logs(scripts)、os 两处、editor
    assert "src/app/__pycache__" in paths
    assert "src/.pytest_cache" in paths
    assert "scripts/debug.log" in paths
    assert ".DS_Store" in paths
    assert "docs/.DS_Store" in paths
    assert "notes.txt~" in paths
    # 保护：docs/ 下 *.log 不清；硬保护文件不在命中
    assert "docs/guide.log" not in paths
    assert "AGENTS.md" not in paths
    assert "README.md" not in paths
    assert "docs/runtime/tasks_audit.log" not in paths
    assert "docs/runtime/dispatch_ledger.jsonl" not in paths
    # node/artifacts/data 仍须点名；scratch 默认行为由专项测试覆盖
    assert "node_modules" not in paths


def test_pyd_native_extension_is_not_pycache(tree):
    """`.pyd` 是可导入的原生扩展，不是字节码缓存；根目录与虚拟环境路径都不得命中。

    同一用例锁定 `.pyc` / `.pyo` 的正向分类：二者是可再生字节码缓存，必须命中。
    `.pyo` 是 Python 2 遗留的优化字节码后缀，Python 3.x 已不再生成，但后缀表仍
    保留它（兼容旧产物），故须防 `classify` 退化成只认 `.pyc` 的静默回归。
    """
    assert rc.classify("ext.pyd", False) is None
    assert rc.classify("mod.pyo", False) == "pycache"
    (tree / "native.pyd").write_bytes(b"x")
    site_packages = tree / ".venv/Lib/site-packages/pkg"
    site_packages.mkdir(parents=True)
    (site_packages / "ext.pyd").write_bytes(b"x")
    (site_packages / "mod.pyc").write_bytes(b"x")
    (site_packages / "mod.pyo").write_bytes(b"x")

    hits, _ = _collect(tree, ["pycache"])
    paths = {hit["path"] for hit in hits}
    assert "native.pyd" not in paths
    assert ".venv/Lib/site-packages/pkg/ext.pyd" not in paths
    assert ".venv/Lib/site-packages/pkg/mod.pyc" in paths
    assert ".venv/Lib/site-packages/pkg/mod.pyo" in paths


def test_apply_deletes_only_listed(tree):
    hits, _ = _collect(tree, ["pycache", "pytest", "logs", "os", "editor"])
    deleted = rc.apply_delete(tree, hits)
    assert "src/app/__pycache__" in deleted
    assert not (tree / "src/app/__pycache__").exists()
    assert (tree / "docs/guide.log").exists()
    assert (tree / "AGENTS.md").exists()
    assert "src/app/__pycache__" in deleted


def test_named_categories_clear_contents_keep_dir(tree):
    hits, _ = _collect(tree, ["node", "scratch", "artifacts", "data"])
    paths = {h["path"] for h in hits}
    assert "node_modules" in paths                       # 目录整体命中
    assert ".scratch/exp/tmp.py" in paths
    assert ".scratch/exp/ref.txt" in paths
    assert "artifacts/out.bin" in paths
    assert "data/db.sqlite" in paths
    # bulk 目录本身不在命中（清内容保留目录）
    assert ".scratch" not in paths
    assert "artifacts" not in paths
    assert "data" not in paths
    rc.apply_delete(tree, hits)
    assert not (tree / "node_modules").exists()
    assert not (tree / ".scratch/exp").exists()
    assert (tree / ".scratch").is_dir()           # 目录保留
    assert (tree / "artifacts").is_dir()
    assert (tree / "data").is_dir()


def test_keep_protects_scratch_reference(tree):
    hits, skipped = _collect(tree, ["scratch"], keeps=[".scratch/exp/ref.txt"])
    paths = {h["path"] for h in hits}
    assert ".scratch/exp/tmp.py" in paths
    assert ".scratch/exp/ref.txt" not in paths
    assert ".scratch/exp" not in paths
    assert ".scratch/exp/ref.txt" in skipped
    deleted = rc.apply_delete(tree, hits, [".scratch/exp/ref.txt"])
    assert ".scratch/exp/tmp.py" in deleted
    assert not (tree / ".scratch/exp/tmp.py").exists()
    assert (tree / ".scratch/exp/ref.txt").is_file()
    assert (tree / ".scratch/exp").is_dir()


def test_keep_protects_file_level_hit_outside_bulk(tree):
    """普通 os.walk 分支的文件级命中（logs 类）也须被 --keep 排除。"""
    for keep in ("scripts/debug.log", "*.log", "scripts"):
        hits, skipped = _collect(tree, ["logs"], keeps=[keep])
        assert "scripts/debug.log" not in {h["path"] for h in hits}, keep
        assert "scripts/debug.log" in skipped, keep


def test_apply_delete_rechecks_keep_as_second_line_of_defense(tree):
    """apply 独立重查 keep：调用方传入未经 collect 过滤的 hits 也不误删。"""
    hits, _ = _collect(tree, ["logs"])
    assert "scripts/debug.log" in {h["path"] for h in hits}
    deleted = rc.apply_delete(tree, hits, ["scripts/debug.log"])
    assert "scripts/debug.log" not in deleted
    assert (tree / "scripts/debug.log").is_file()


def test_apply_unlinks_symlink_dir(tree):
    link = tree / "src" / "__pycache__"
    link.symlink_to(tree / "src" / "app" / "__pycache__")
    hits, _ = _collect(tree, ["pycache"])
    assert any(h["path"] == "src/__pycache__" and h["kind"] == "dir" for h in hits)
    rc.apply_delete(tree, hits)
    assert not link.exists()
    assert not link.is_symlink()


def test_default_categories_do_not_enter_unnamed_dirs(tmp_path):
    """默认类别不得命中未点名目录树（artifacts/data/node_modules）内文件。

    原「默认不进入 .scratch」断言按 L68 删除；scratch 默认清理由
    test_default_scratch_is_default_cleaned 覆盖。
    """
    repo = tmp_path / "repo"
    (repo / "artifacts/out/__pycache__").mkdir(parents=True)
    (repo / "artifacts/out/__pycache__/m.pyc").write_bytes(b"x")
    (repo / "artifacts/run.log").write_text("log\n")
    (repo / "data/cache").mkdir(parents=True)
    (repo / "data/cache/.DS_Store").write_bytes(b"x")
    (repo / "node_modules/pkg").mkdir(parents=True)
    (repo / "node_modules/pkg/.DS_Store").write_bytes(b"x")

    hits, _ = rc.collect(repo, rc.DEFAULT_CATEGORIES, [])
    assert {h["path"] for h in hits} == set()

    # 点名类别仍能整树处理（不受剪枝影响）
    hits, _ = rc.collect(repo, ["artifacts", "data", "node"], [])
    paths = {h["path"] for h in hits}
    assert "artifacts/run.log" in paths
    assert "data/cache/.DS_Store" in paths
    assert "node_modules" in paths


def test_default_scratch_is_default_cleaned(tree):
    """L68：scratch 默认清理无主内容，目录本身保留（scan 凭证后 apply）。"""
    scan_res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "scan"],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert scan_res.returncode == 0, scan_res.stderr
    r = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "apply",
         "--plan-token", _extract_plan_token(scan_res.stdout)],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert r.returncode == 0, r.stderr
    assert not (tree / ".scratch/exp/tmp.py").exists()
    assert not (tree / ".scratch/exp").exists()
    assert (tree / ".scratch").is_dir()


def test_default_categories_skip_nested_unnamed_dirs(tmp_path):
    """嵌套 node_modules/.git/artifacts/data/.scratch 也不得被默认类别遍历（Issue #71）。"""
    repo = tmp_path / "repo"
    for rel in (
        "src/node_modules/pkg/x.pyc",
        "src/node_modules/pkg/debug.log",
        "src/artifacts/run.log",
        "src/data/.DS_Store",
        "src/.scratch/note.log",
        "src/nested/.git/hooks/pre-commit.log",
    ):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")

    hits, _ = rc.collect(repo, rc.DEFAULT_CATEGORIES, [])
    assert {h["path"] for h in hits} == set()

    hits, _ = rc.collect(repo, ["node"], [])
    assert "src/node_modules" in {h["path"] for h in hits}


def test_private_local_dir_is_never_collected_or_deleted(tmp_path):
    """仓库根 local/ 是用户私有目录：任何类别都不进入，伪造 hits 也不删除。"""
    repo = tmp_path / "repo"
    for rel in (
        "local/backup/run.log",
        "local/backup/.DS_Store",
        "local/backup/__pycache__/m.pyc",
        "local/node_modules/pkg/index.js",
        "src/local/debug.log",
    ):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")

    hits, _ = rc.collect(repo, list(rc.ALL_CATEGORIES), [])
    paths = {h["path"] for h in hits}
    assert not any(path == "local" or path.startswith("local/") for path in paths)
    # 只保护仓库根 local/；嵌套同名目录仍按类别处理。
    assert "src/local/debug.log" in paths

    forged = [
        {"path": "local/backup/run.log", "category": "logs", "kind": "file"},
        {"path": "local/backup", "category": "data", "kind": "dir"},
        {"path": "local", "category": "data", "kind": "dir"},
    ]
    assert rc.apply_delete(repo, forged) == []
    assert (repo / "local/backup/run.log").is_file()


def test_scratch_symlink_into_local_never_deletes_private_files(tmp_path):
    """P1-1：.scratch 软链指向仓内 local/ 时，不得借 .scratch 路径删除私有文件。"""
    repo = tmp_path / "repo"
    (repo / "local").mkdir(parents=True)
    private = repo / "local" / "private.txt"
    private.write_text("private\n", encoding="utf-8")
    (repo / ".scratch").symlink_to("local", target_is_directory=True)

    hits, _ = rc.collect(repo, ["scratch"], [])
    assert not any(h["path"].startswith(".scratch/") for h in hits)

    # 纵深防线：即便伪造 hits，apply 也不得经软链删除 local/ 内容。
    deleted = rc.apply_delete(
        repo,
        [{"path": ".scratch/private.txt", "category": "scratch", "kind": "file"}],
        [],
    )
    assert private.is_file()
    assert ".scratch/private.txt" not in deleted


def test_cli_scan_is_read_only(tree):
    before = {str(p) for p in tree.rglob("*")}
    r = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "scan"],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert r.returncode == 0, r.stderr
    assert "repo-cleanup 预览" in r.stdout
    assert "src/app/__pycache__" in r.stdout
    assert "合计：" in r.stdout
    after = {str(p) for p in tree.rglob("*")}
    lock = str(tree / ".git" / "repo_template_control.lock")
    assert before == after - {lock}


def test_cli_apply_default(tree):
    scan_res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "scan"],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert scan_res.returncode == 0, scan_res.stderr
    r = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "apply",
         "--plan-token", _extract_plan_token(scan_res.stdout)],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert r.returncode == 0, r.stderr
    assert "模式：apply" in r.stdout
    assert not (tree / "src/app/__pycache__").exists()
    assert (tree / "docs/guide.log").exists()


def test_cli_apply_without_plan_token_is_rejected(tree):
    """Issue #110：未持 scan 凭证的 apply 必须零删除拒绝。"""
    r = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "apply"],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert r.returncode != 0
    assert "确认凭证不匹配" in r.stderr
    assert (tree / "src/app/__pycache__").is_dir()
    assert (tree / "scripts/debug.log").is_file()
    assert (tree / ".scratch/exp/tmp.py").is_file()


def test_apply_delete_rejects_out_of_bounds_paths(tmp_path):
    """Issue #110：伪造越界候选（../、绝对路径、根路径本身、软链父链逸出）一律不删。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("victim\n", encoding="utf-8")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "escaped.log"
    outside_file.write_text("escaped\n", encoding="utf-8")
    (repo / "linkdir").symlink_to(outside_dir, target_is_directory=True)

    forged = [
        {"path": "../victim.txt", "category": "logs", "kind": "file"},
        {"path": str(victim), "category": "logs", "kind": "file"},
        {"path": ".", "category": "logs", "kind": "dir"},
        {"path": "linkdir/escaped.log", "category": "logs", "kind": "file"},
    ]
    assert rc.apply_delete(repo, forged) == []
    assert victim.is_file()
    assert outside_file.is_file()
    assert repo.is_dir()


def test_cli_unknown_category_rejected(tree):
    r = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "scan", "bogus"],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert r.returncode != 0
    assert "未知类别" in r.stderr


def test_repo_cleanup_git_timeout(monkeypatch):
    """验证 repo_root 获取仓库顶层超时时抛出 CleanupError 并包含时限信息（Issue #66）。"""
    from repo_services import cleanup_service as rc

    def mock_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=30)

    monkeypatch.setattr(rc, "subprocess", SimpleNamespace(**{**vars(subprocess), "run": mock_run}))
    with pytest.raises(rc.CleanupError, match="超时（30s）"):
        rc.repo_root()


def test_cleanup_does_not_follow_directory_symlink_outside_repo(tmp_path):
    """验证中间目录软链绝不跟随进入仓库外，且 apply 仅删除软链本身不损毁外部文件（Issue #55）。"""
    from repo_services import cleanup_service as rc

    # 1. 仓库外的独立哨兵目录
    sentinel = tmp_path / "sentinel"
    sentinel.mkdir()
    sentinel_file = sentinel / "sentinel_data.txt"
    sentinel_file.write_text("critical outside data\n", encoding="utf-8")

    # 2. 仓库内的点名 bulk 目录包含指向哨兵的软链
    repo = tmp_path / "repo"
    scratch = repo / ".scratch"
    scratch.mkdir(parents=True)
    link = scratch / "external_link"
    link.symlink_to(sentinel)

    # 3. collect 扫描
    hits, skipped = rc.collect(repo, ["scratch"], [])
    hit_paths = {h["path"] for h in hits}
    # 候选只能是 external_link 本身，绝不能进入外部扫描出 sentinel_data.txt
    assert ".scratch/external_link" in hit_paths
    assert not any("sentinel_data" in p for p in hit_paths)

    # 4. apply 删除
    deleted = rc.apply_delete(repo, hits)
    assert ".scratch/external_link" in deleted
    assert not link.exists()
    assert not link.is_symlink()

    # 外部目标必须完好保留
    assert sentinel.is_dir()
    assert sentinel_file.is_file()
    assert sentinel_file.read_text(encoding="utf-8") == "critical outside data\n"


# 原 test_cli_apply_expected_count_blocks_on_change 已随 Issue #102（#38/#83）整体移除：
# 仅核对数量的 --expected-count 无法防御同数替换，现已彻底废除并升级为绑定分类、keep 与
# 全部候选路径/内容摘要的 --plan-token（Issue #110 起 apply 必须持凭证，免凭证直接 apply 已废除）。


def _extract_plan_token(scan_stdout: str) -> str:
    for line in scan_stdout.splitlines():
        if line.startswith("确认凭证："):
            return line.split("：", 1)[1].strip()
    raise AssertionError(f"scan 输出缺少确认凭证行：\n{scan_stdout}")


def test_cli_scan_outputs_plan_token_and_apply_accepts_matching_token(tree):
    scan_res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "scan"],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert scan_res.returncode == 0, scan_res.stderr
    token = _extract_plan_token(scan_res.stdout)
    assert len(token) == 64

    apply_res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "apply", "--plan-token", token],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert apply_res.returncode == 0, apply_res.stderr
    assert not (tree / "src/app/__pycache__").exists()
    assert not (tree / "scripts/debug.log").exists()
    assert (tree / "docs/guide.log").exists()


def test_cli_apply_plan_token_blocks_same_count_file_swap(tmp_path):
    """Issue #102 (#38/#83)：同数替换（a.log 消失、unapproved_b.log 新进，总数仍为 1）必须拦截且零删除。"""
    repo = init_repo(tmp_path / "repo")
    (repo / "a.log").write_text("approved\n", encoding="utf-8")

    scan_res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "scan", "logs"],
        cwd=repo, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert scan_res.returncode == 0, scan_res.stderr
    token = _extract_plan_token(scan_res.stdout)

    (repo / "a.log").unlink()
    (repo / "unapproved_b.log").write_text("must_survive\n", encoding="utf-8")

    apply_res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "apply", "logs", "--plan-token", token],
        cwd=repo, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert apply_res.returncode != 0
    assert "确认凭证不匹配" in apply_res.stderr
    assert (repo / "unapproved_b.log").is_file()


def test_cli_apply_plan_token_blocks_in_place_content_or_dir_change(tree):
    """scan 后若候选文件内容被改写或目录内新增文件，--plan-token 必须拦截且零删除。"""
    scan_res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "scan", "logs", "pycache"],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert scan_res.returncode == 0, scan_res.stderr
    token = _extract_plan_token(scan_res.stdout)

    # 同字节长度篡改内容并还原 mtime，仍须由内容摘要检出
    log_file = tree / "scripts/debug.log"
    stat_before = log_file.stat()
    log_file.write_text("NEW\n", encoding="utf-8")
    os.utime(log_file, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))

    apply_res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "apply", "logs", "pycache", "--plan-token", token],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert apply_res.returncode != 0
    assert "确认凭证不匹配" in apply_res.stderr
    assert log_file.read_text(encoding="utf-8") == "NEW\n"
    assert (tree / "src/app/__pycache__").is_dir()

    # 恢复文件后在候选目录内新增子文件，同样必须拦截
    log_file.write_text("log\n", encoding="utf-8")
    os.utime(log_file, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
    (tree / "src/app/__pycache__/extra.pyc").write_bytes(b"new")

    apply_res2 = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "apply", "logs", "pycache", "--plan-token", token],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert apply_res2.returncode != 0
    assert "确认凭证不匹配" in apply_res2.stderr
    assert (tree / "src/app/__pycache__/extra.pyc").is_file()


def test_cli_apply_plan_token_blocks_parameter_mismatch_and_rejects_expected_count(tree):
    """scan 与 apply 的类别/--keep 不一致时凭证不匹配；已废除的 --expected-count 参数必须报错拒绝。"""
    scan_res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "scan", "logs"],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    token = _extract_plan_token(scan_res.stdout)

    mismatch = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "apply", "logs", "--keep", "other", "--plan-token", token],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert mismatch.returncode != 0
    assert "确认凭证不匹配" in mismatch.stderr
    assert (tree / "scripts/debug.log").is_file()

    legacy = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "repo_cleanup.py"), "apply", "--expected-count", "1"],
        cwd=tree, capture_output=True, text=True, encoding="utf-8",
        env=get_controlled_git_env(),
    )
    assert legacy.returncode != 0
    assert (tree / "src/app/__pycache__").is_dir()



def _old(path):
    old = time.time() - 4 * 86400
    path.touch()
    os.utime(path, (old, old), follow_symlinks=False)


def _task_ref(repo, tid, slug, status, body, *, kind="entry", delivery_mode="", resolution="", note=""):
    tdir = repo / "docs/tasks" / f"{tid}_{slug}"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "task.md").write_text(f"# Task spec\n\n## 背景\n\n{body}\n", encoding="utf-8")
    # 按六态合法形态生成调度字段（started 状态须带自身分支与双锚点）。
    started = status == "active" or (status == "done" and delivery_mode == "standard")
    branch_val = f"{tid}_{slug}" if started else ""
    worktree_val = f"../{Path(repo).name}_{tid}" if status == "active" else ""
    anchor_val = "abc1234" if started else ""
    spec_val = "def5678" if started else ""
    (tdir / "progress.md").write_text(
        "---\n"
        f'tid: "{tid}"\n'
        f'slug: "{slug}"\n'
        f'title: "{slug}"\n'
        f'kind: "{kind}"\n'
        'created_at: ""\n'
        'created_at_source: ""\n'
        f'status: "{status}"\n'
        f'delivery_mode: "{delivery_mode}"\n'
        f'resolution: "{resolution}"\n'
        f'branch: "{branch_val}"\n'
        f'worktree: "{worktree_val}"\n'
        f'review_level: "{"full" if status in ("todo", "active") or delivery_mode == "standard" else ""}"\n'
        'review_limit: "5"\n'
        'verify_limit: "5"\n'
        f'diff_anchor: "{anchor_val}"\n'
        f'spec_source_sha: "{spec_val}"\n'
        'depends_on: ""\n'
        'conflicts_with: ""\n'
        f'note: "{note}"\n'
        "---\n\n# Task 进展\n",
        encoding="utf-8",
    )
    return tdir


def _issue(repo, stamp, issue_url=""):
    directory = repo / ".scratch/repo_template_issues"
    directory.mkdir(parents=True, exist_ok=True)
    full = directory / f"{stamp}.md"
    copy = directory / f"{stamp}.issue.md"
    front = f"---\nissue: {issue_url}\n---\n\n" if issue_url else "---\nissue: \n---\n\n"
    full.write_text(front + "# report\n", encoding="utf-8")
    copy.write_text(front + "# copy\n", encoding="utf-8")
    return full, copy


@pytest.mark.parametrize("status", ["draft", "parked", "todo", "active"])
def test_non_terminal_task_reference_protects_recent_scratch(tmp_path, status):
    repo = tmp_path / "repo"
    target = repo / ".scratch/repro_t0001"
    target.mkdir(parents=True)
    (target / "out.txt").write_text("draft\n", encoding="utf-8")
    _task_ref(
        repo, "t0001", "fix", status, "- 线索：`.scratch/repro_t0001`",
        note=("暂搁原因" if status == "parked" else ""),
    )
    init_repo(repo)

    result = rc.scan_repository(repo, list(rc.DEFAULT_CATEGORIES), [])
    assert any(item["path"] == ".scratch/repro_t0001" for item in result.protected)
    assert not any(h["path"].startswith(".scratch/repro_t0001") for h in result.hits)
    keeps = [item["path"] for item in result.protected]
    rc.apply_delete(repo, result.hits, keeps)
    assert (target / "out.txt").is_file()


def test_task_reference_expires_after_three_days(tmp_path):
    repo = tmp_path / "repo"
    target = repo / ".scratch/repro_t0001"
    target.mkdir(parents=True)
    (target / "out.txt").write_text("draft\n", encoding="utf-8")
    _task_ref(repo, "t0001", "fix", "draft", "- 线索：`.scratch/repro_t0001`")
    init_repo(repo)
    _old(target)
    _old(target / "out.txt")

    result = rc.scan_repository(repo, list(rc.DEFAULT_CATEGORIES), [])
    hits = {h["path"]: h for h in result.hits}
    assert "超期" in hits[".scratch/repro_t0001/out.txt"]["reason"]
    rc.apply_delete(repo, result.hits, [])
    assert not target.exists()


@pytest.mark.parametrize("status,kwargs", [
    ("done", {"delivery_mode": "direct"}),
    ("dropped", {"resolution": "obsolete", "note": "已废弃"}),
])
def test_terminal_task_reference_no_longer_protects(tmp_path, status, kwargs):
    repo = tmp_path / "repo"
    target = repo / ".scratch/repro_t0001"
    target.mkdir(parents=True)
    (target / "out.txt").write_text("draft\n", encoding="utf-8")
    _task_ref(
        repo, "t0001", "fix", status, "- 线索：`.scratch/repro_t0001`",
        **kwargs,
    )
    init_repo(repo)

    result = rc.scan_repository(repo, list(rc.DEFAULT_CATEGORIES), [])
    assert not result.protected
    rc.apply_delete(repo, result.hits, [])
    assert not target.exists()


def test_dir_mtime_old_but_inner_file_new_stays_protected(tmp_path):
    repo = tmp_path / "repo"
    target = repo / ".scratch/repro_t0001"
    target.mkdir(parents=True)
    inner = target / "out.txt"
    inner.write_text("draft\n", encoding="utf-8")
    _task_ref(repo, "t0001", "fix", "draft", "- 线索：`.scratch/repro_t0001`")
    init_repo(repo)
    _old(target)
    os.utime(inner, None)

    result = rc.scan_repository(repo, list(rc.DEFAULT_CATEGORIES), [])
    assert any(item["path"] == ".scratch/repro_t0001" for item in result.protected)


def test_corrupt_task_skips_scratch(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".scratch/exp").mkdir(parents=True)
    (repo / ".scratch/exp/tmp.txt").write_text("x\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "scripts/debug.log").write_text("log\n", encoding="utf-8")
    tdir = _task_ref(repo, "t0001", "fix", "draft", "- 线索：`.scratch/exp`")
    (tdir / "progress.md").write_text(
        '---\ntid: "t0001"\n---\n# broken\n', encoding="utf-8"
    )
    init_repo(repo)

    result = rc.scan_repository(repo, list(rc.DEFAULT_CATEGORIES), [])
    assert result.scratch_note and "任务目录损坏" in result.scratch_note
    assert not any(h["path"].startswith(".scratch/") for h in result.hits)
    assert "scripts/debug.log" in {h["path"] for h in result.hits}


def test_unpublished_issue_pair_is_protected_when_recent(tmp_path):
    repo = tmp_path / "repo"
    full, copy = _issue(repo, "20261110-101500")
    init_repo(repo)

    result = rc.scan_repository(repo, list(rc.DEFAULT_CATEGORIES), [])
    protected = {item["path"] for item in result.protected}
    assert {".scratch/repo_template_issues/20261110-101500.md",
            ".scratch/repo_template_issues/20261110-101500.issue.md"} <= protected
    rc.apply_delete(repo, result.hits, [item["path"] for item in result.protected])
    assert full.is_file() and copy.is_file()


def test_unpublished_issue_pair_expires_after_three_days(tmp_path):
    repo = tmp_path / "repo"
    full, copy = _issue(repo, "20261110-101500")
    init_repo(repo)
    _old(full)
    _old(copy)

    result = rc.scan_repository(repo, list(rc.DEFAULT_CATEGORIES), [])
    hits = {h["path"]: h for h in result.hits}
    assert "超期" in hits[".scratch/repo_template_issues/20261110-101500.md"]["reason"]
    rc.apply_delete(repo, result.hits, [])
    assert not full.exists() and not copy.exists()


def test_published_issue_pair_is_unowned_and_cleaned(tmp_path):
    repo = tmp_path / "repo"
    full, copy = _issue(repo, "20261110-101500", "https://github.com/o/r/issues/12")
    init_repo(repo)

    result = rc.scan_repository(repo, list(rc.DEFAULT_CATEGORIES), [])
    hits = {h["path"]: h for h in result.hits}
    assert "已发布 issue" in hits[".scratch/repo_template_issues/20261110-101500.md"]["reason"]
    rc.apply_delete(repo, result.hits, [])
    assert not full.exists() and not copy.exists()


def test_orphan_issue_copy_is_unowned_and_cleaned(tmp_path):
    repo = tmp_path / "repo"
    directory = repo / ".scratch/repo_template_issues"
    directory.mkdir(parents=True)
    copy = directory / "20261110-101500.issue.md"
    copy.write_text("body\n", encoding="utf-8")
    init_repo(repo)

    result = rc.scan_repository(repo, list(rc.DEFAULT_CATEGORIES), [])
    hits = {h["path"]: h for h in result.hits}
    assert "仅 .issue.md" in hits[".scratch/repo_template_issues/20261110-101500.issue.md"]["reason"]
    rc.apply_delete(repo, result.hits, [])
    assert not copy.exists()


def test_corrupt_issue_front_matter_is_treated_as_unpublished(tmp_path):
    repo = tmp_path / "repo"
    directory = repo / ".scratch/repo_template_issues"
    directory.mkdir(parents=True)
    full = directory / "20261110-101500.md"
    full.write_text("---\nissue: [\n---\n# broken\n", encoding="utf-8")
    init_repo(repo)

    result = rc.scan_repository(repo, list(rc.DEFAULT_CATEGORIES), [])
    assert any(item["path"] == ".scratch/repo_template_issues/20261110-101500.md"
               for item in result.protected)


@pytest.mark.parametrize(
    "error",
    [OSError("busy"), rc.TaskDataError("git 公共目录损坏")],
)
def test_lock_errors_become_cleanup_errors(tmp_path, monkeypatch, error):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(rc, "repo_root", lambda: repo)

    @contextmanager
    def boom(*args, **kwargs):
        raise error
        yield

    monkeypatch.setattr(rc, "git_common_lock", boom)
    with pytest.raises(SystemExit) as exc:
        rc.main(["scan"])
    assert "repo_cleanup:" in str(exc.value)
    assert "无法获取控制面锁" in str(exc.value)


def test_special_file_identity_never_opens_fifo(tmp_path: Path):
    """FIFO/socket 等特殊文件只记录元数据，不 open，避免扫描阻塞。"""
    directory = tmp_path / "bulk"
    directory.mkdir()
    fifo = directory / "pipe"
    os.mkfifo(fifo)
    identity = rc._entry_identity(directory, include_bytes=True)
    children = identity[2]
    assert any(child[0] == "pipe" and child[1] == "special" for child in children)


def test_node_plan_token_covers_file_contents(tmp_path: Path):
    """点名的 node 目录也必须绑定内容，不能只靠大小/mtime 复用旧凭证。"""
    repo = init_repo(tmp_path / "repo")
    index = repo / "node_modules/pkg/index.js"
    index.parent.mkdir(parents=True)
    index.write_text("aaaa\n", encoding="utf-8")
    st = index.stat()
    result = SimpleNamespace(
        hits=[{"path": "node_modules", "category": "node", "kind": "dir"}],
        scratch_note=None,
    )
    before = rc.compute_plan_token(repo, ["node"], [], result)

    index.write_text("bbbb\n", encoding="utf-8")
    os.utime(index, ns=(st.st_atime_ns, st.st_mtime_ns))
    after = rc.compute_plan_token(repo, ["node"], [], result)
    assert before != after


def _git_cmd(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True,
        encoding="utf-8", env=get_controlled_git_env(),
    )
    assert res.returncode == 0, res.stderr
    return res.stdout


def test_active_worktree_and_unmerged_branch_followup_draft_protects_scratch(tmp_path: Path):
    """P2 #5：主仓、活跃 worktree 与未合入分支均保护旁支新建 draft 的 .scratch/ 引用，且不复活主干已终态旧快照。"""
    repo = init_repo(tmp_path / "repo")
    _task_ref(repo, "t0001", "alpha", "todo", "主任务 alpha")
    _task_ref(repo, "t0002", "beta", "todo", "旧草稿引用 .scratch/stale_t2.py")
    _git_cmd(repo, "add", "docs")
    _git_cmd(repo, "commit", "-m", "seed t0001 and t0002")

    wt = tmp_path / "repo.worktrees/t0001_alpha"
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git_cmd(repo, "worktree", "add", "-b", "t0001_alpha", str(wt))

    # worktree 内 t0001 active + 新建纯旁支 draft t0004 引用 .scratch/followup_repro.py
    t1_prog = wt / "docs/tasks/t0001_alpha/progress.md"
    t1_prog.write_text(
        t1_prog.read_text(encoding="utf-8")
        .replace('status: "todo"', 'status: "active"')
        .replace('branch: ""', 'branch: "t0001_alpha"')
        .replace('worktree: ""', f'worktree: "../{repo.name}_t0001"')
        .replace('diff_anchor: ""', 'diff_anchor: "abc1234"')
        .replace('spec_source_sha: ""', 'spec_source_sha: "def5678"'),
        encoding="utf-8",
    )
    _task_ref(wt, "t0004", "followup", "draft", "复现脚本：.scratch/followup_repro.py")

    # 主干上 t0002 已完成（不能被未合并分支/worktree 的旧 todo 快照复活保护）
    _task_ref(repo, "t0002", "beta", "done", "旧草稿引用 .scratch/stale_t2.py", delivery_mode="standard")
    _git_cmd(repo, "add", "docs/tasks/t0002_beta")
    _git_cmd(repo, "commit", "-m", "mark t0002 done on main")

    for base_dir in (repo, wt):
        (base_dir / ".scratch").mkdir(exist_ok=True)
        (base_dir / ".scratch/followup_repro.py").write_text("repro\n", encoding="utf-8")
    (repo / ".scratch/stale_t2.py").write_text("stale\n", encoding="utf-8")
    (repo / ".scratch/unowned.py").write_text("unowned\n", encoding="utf-8")
    (wt / ".scratch/wt_unowned.py").write_text("wt unowned\n", encoding="utf-8")

    # 1. 主仓默认分支扫描：保护 worktree 中纯新增 t0004 引用的主仓 .scratch/followup_repro.py
    refs_main = rc.open_scratch_references(rc.RepoContext.for_root(repo))
    assert refs_main == {".scratch/followup_repro.py": "t0004"}
    scan_main = rc.scan_repository(repo, ["scratch"], [])
    assert scan_main.scratch_note is None
    assert {item["path"]: item["reason"] for item in scan_main.protected}[".scratch/followup_repro.py"].startswith("主人 t0004")
    main_hit_paths = {hit["path"] for hit in scan_main.hits}
    assert {".scratch/stale_t2.py", ".scratch/unowned.py"} <= main_hit_paths

    # 2. 在登记 worktree 内扫描：同样识别并保护 t0004 引用的 .scratch/followup_repro.py
    refs_wt = rc.open_scratch_references(rc.RepoContext.for_root(wt))
    assert refs_wt == {".scratch/followup_repro.py": "t0004"}
    scan_wt = rc.scan_repository(wt, ["scratch"], [])
    assert scan_wt.scratch_note is None
    assert any(
        item["path"] == ".scratch/followup_repro.py" and "主人 t0004" in item["reason"]
        for item in scan_wt.protected
    )
    assert any(hit["path"] == ".scratch/wt_unowned.py" for hit in scan_wt.hits)

    # 3. 模拟 run-close 移除 worktree、仅剩未合入分支 t0001_alpha 时，主仓扫描仍保护 t0004 引用
    _task_ref(wt, "t0001", "alpha", "done", "主任务 alpha", delivery_mode="standard")
    _git_cmd(wt, "add", "docs/tasks")
    _git_cmd(wt, "commit", "-m", "feat(t0001): finish with followup draft")
    _git_cmd(repo, "worktree", "remove", "--force", str(wt))

    refs_branch = rc.open_scratch_references(rc.RepoContext.for_root(repo))
    assert refs_branch == {".scratch/followup_repro.py": "t0004"}
    scan_after_close = rc.scan_repository(repo, ["scratch"], [])
    assert any(
        item["path"] == ".scratch/followup_repro.py" and "主人 t0004" in item["reason"]
        for item in scan_after_close.protected
    )


def test_open_scratch_references_still_rejects_feature_branch_in_primary(tmp_path: Path):
    """主仓非默认分支（非登记 task worktree）仍拒绝扫描，防止误删 .scratch/。"""
    repo = init_repo(tmp_path / "repo")
    _task_ref(repo, "t0001", "alpha", "todo", "引用 .scratch/wip.py")
    _git_cmd(repo, "add", "docs")
    _git_cmd(repo, "commit", "-m", "seed t0001")
    (repo / ".scratch").mkdir(exist_ok=True)
    (repo / ".scratch/wip.py").write_text("wip\n", encoding="utf-8")
    _git_cmd(repo, "checkout", "-b", "feature/other")

    with pytest.raises(rc.TaskDataError, match="主仓默认分支或登记 task worktree"):
        rc.open_scratch_references(rc.RepoContext.for_root(repo))
    result = rc.scan_repository(repo, ["scratch"], [])
    assert result.scratch_note is not None
    assert not result.hits
    assert (repo / ".scratch/wip.py").exists()


def test_apply_delete_refuses_symlink_under_symlinked_protected_parent(tmp_path: Path):
    """审阅 #7：父目录经软链落入 local/ 等受保护路径时，即使目标是软链也拒绝删除。"""
    repo = init_repo(tmp_path / "repo")
    local_sub = repo / "local/sub"
    local_sub.mkdir(parents=True, exist_ok=True)
    secret = local_sub / "secret.txt"
    secret.write_text("private\n", encoding="utf-8")
    inner_sym = local_sub / "inner_sym"
    inner_sym.symlink_to(secret)

    (repo / ".scratch").mkdir(exist_ok=True)
    link_to_local = repo / ".scratch/link_to_local"
    link_to_local.symlink_to(local_sub, target_is_directory=True)

    hits = [{"path": ".scratch/link_to_local/inner_sym", "kind": "file", "category": "scratch"}]
    deleted = rc.apply_delete(repo, hits, [])
    assert deleted == []
    assert inner_sym.is_symlink()
    assert secret.read_text(encoding="utf-8") == "private\n"
