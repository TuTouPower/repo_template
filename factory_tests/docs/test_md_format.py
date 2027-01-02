"""md_format.py 包装脚本测试。用 tmp_path 下真实 git 仓库验证选文件、黑名单、缺二进制、格式漂移。"""

import shutil
import stat
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT
from types import SimpleNamespace

import pytest

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from git_repo_support import get_controlled_git_env
from repo_persistence import markdown_format as mdf


from repo_persistence.context import RepoContext

def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=True,
        env=get_controlled_git_env(),
    )


def _fake_md_kx(tmp_path):
    """造一个假的 md_kx 可执行：把表分隔行归一（幂等），模拟 check/format 行为。"""
    script = (
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        "path = Path(sys.argv[-1])\n"
        "text = path.read_text(encoding='utf-8')\n"
        "out = text.replace('|------|------|', '|---|---|')\n"
        "if '--check' in sys.argv:\n"
        "    sys.exit(0 if out == text else 1)\n"
        "path.write_text(out, encoding='utf-8')\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "md_kx"
    exe.write_text(script, encoding="utf-8")
    exe.chmod(0o755)
    return exe


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-b", "main")
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    (r / "a.md").write_text("|x|y|\n|------|------|\n|1|2|\n", encoding="utf-8")
    (r / "docs" / "archive").mkdir(parents=True)
    (r / "docs" / "archive" / "keep.md").write_text("archived\n", encoding="utf-8")
    _git(r, "add", "-A")
    _git(r, "commit", "-m", "init")
    return r


def test_md_format_entrypoint_is_executable_and_directly_launchable():
    script = SCRIPTS_DIR / "md_format.py"
    assert stat.S_IMODE(script.stat().st_mode) == 0o755

    result = subprocess.run(
        [str(script), "--help"],
        cwd=FACTORY_ROOT / "repo",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, result.stderr


def test_collect_all_excludes_blacklist(repo):
    rels = mdf.collect_all(repo=RepoContext.for_root(repo))
    assert "a.md" in rels
    assert not any("docs/archive/" in rel for rel in rels)


def test_collect_changed_includes_untracked(repo):
    (repo / "b.md").write_text("new\n", encoding="utf-8")
    rels = mdf.collect_changed(repo=RepoContext.for_root(repo))
    assert "b.md" in rels


def test_format_rejects_blacklist(repo):
    with pytest.raises(mdf.MdFormatError, match="黑名单"):
        mdf.format_paths(["docs/archive/keep.md"], repo=RepoContext.for_root(repo))


@pytest.mark.parametrize(
    "bypass",
    [
        "./docs/archive/keep.md",
        "docs/./archive/keep.md",
        "docs/archive/../archive/keep.md",
        "docs/pending/../archive/keep.md",
        "factory_docs/reviews/r1.md",
        "factory_docs/reflections/f1.md",
        "factory_docs/audits/a1.md",
        "Factory_Docs/REVIEWS/r1.md",
    ],
)
def test_format_rejects_blacklist_prefix_bypass(repo, bypass):
    """先 resolve 再判定黑名单：./、../、大小写变体与工厂历史证据目录均不得绕过（DS L255）。"""
    with pytest.raises(mdf.MdFormatError, match="黑名单"):
        mdf.format_paths([bypass], repo=RepoContext.for_root(repo))


def test_collect_all_excludes_factory_evidence_dirs(repo):
    for sub in ("archive", "reviews", "reflections", "audits"):
        target = repo / "factory_docs" / sub / "note.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("historical\n", encoding="utf-8")
    (repo / "factory_docs" / "README.md").write_text("# factory\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add factory docs")
    rels = mdf.collect_all(repo=RepoContext.for_root(repo))
    assert "factory_docs/README.md" in rels
    assert not any(
        rel.startswith(("factory_docs/archive/", "factory_docs/reviews/", "factory_docs/reflections/", "factory_docs/audits/"))
        for rel in rels
    )


def test_format_rejects_absolute_blacklist_path(repo):
    absolute = (repo / "docs/archive/keep.md").as_posix()
    with pytest.raises(mdf.MdFormatError, match="黑名单"):
        mdf.format_paths([absolute], repo=RepoContext.for_root(repo))


def test_main_rejects_blacklist_prefix_bypass(repo, capsys):
    with pytest.raises(SystemExit) as exc:
        mdf.main(["./docs/archive/keep.md"], repo=RepoContext.for_root(repo))
    assert exc.value.code == 1
    assert "黑名单" in capsys.readouterr().err


def test_main_rejects_explicit_blacklist_path(repo, capsys):
    """CLI 显式点名黑名单路径必须报错，不得静默 exit 0（Issue #76）。"""
    with pytest.raises(SystemExit) as exc:
        mdf.main(["docs/archive/keep.md"], repo=RepoContext.for_root(repo))
    assert exc.value.code == 1
    assert "黑名单" in capsys.readouterr().err


def test_format_missing_binary(repo, monkeypatch):
    monkeypatch.setattr(mdf, "find_md_kx", lambda: None)
    with pytest.raises(mdf.MdFormatError, match="找不到 md_kx"):
        mdf.format_paths(["a.md"], repo=RepoContext.for_root(repo))


def test_format_changes_file(repo, tmp_path, monkeypatch):
    exe = _fake_md_kx(tmp_path)
    monkeypatch.setattr(mdf, "find_md_kx", lambda: str(exe))
    changed = mdf.format_paths(["a.md"], repo=RepoContext.for_root(repo))
    assert changed == ["a.md"]
    assert "|---|---|" in (repo / "a.md").read_text(encoding="utf-8")


def test_format_failure_rolls_back_already_formatted(repo, tmp_path, monkeypatch):
    """中途失败：已格式化文件回滚，不留「已格式化未暂存」状态。"""
    bin_dir = tmp_path / "bin_fail"
    bin_dir.mkdir()
    exe = bin_dir / "md_kx"
    exe.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        "path = Path(sys.argv[-1])\n"
        "if path.name == 'b.md':\n"
        "    sys.exit(2)\n"
        "text = path.read_text(encoding='utf-8')\n"
        "path.write_text(text.replace('|------|------|', '|---|---|'), encoding='utf-8')\n"
    )
    exe.chmod(0o755)
    monkeypatch.setattr(mdf, "find_md_kx", lambda: str(exe))
    (repo / "b.md").write_text("|x|y|\n|------|------|\n|1|2|\n", encoding="utf-8")
    before = (repo / "a.md").read_bytes()

    with pytest.raises(mdf.MdFormatError, match="回滚"):
        mdf.format_paths(["a.md", "b.md"], repo=RepoContext.for_root(repo))
    assert (repo / "a.md").read_bytes() == before


def test_check_detects_drift(repo, tmp_path, monkeypatch):
    exe = _fake_md_kx(tmp_path)
    monkeypatch.setattr(mdf, "find_md_kx", lambda: str(exe))
    drift = mdf.format_paths(["a.md"], check=True, repo=RepoContext.for_root(repo))
    assert drift == ["a.md"]  # 未格式化，漂移
    # 格式化后无漂移
    mdf.format_paths(["a.md"], repo=RepoContext.for_root(repo))
    drift = mdf.format_paths(["a.md"], check=True, repo=RepoContext.for_root(repo))
    assert drift == []


def test_main_check_all_exits_nonzero_on_drift(repo, tmp_path, monkeypatch, capsys):
    exe = _fake_md_kx(tmp_path)
    monkeypatch.setattr(mdf, "find_md_kx", lambda: str(exe))
    with pytest.raises(SystemExit) as exc:
        mdf.main(["--check"], repo=RepoContext.for_root(repo))
    assert exc.value.code == 1
    assert "格式漂移" in capsys.readouterr().err


def test_format_rejects_paths_outside_repo(repo):
    """验证 format_paths 明确拒绝仓库外的路径（Issue #17）。"""
    with pytest.raises(mdf.MdFormatError, match="越过仓库边界"):
        mdf.format_paths(["../outside.md"], repo=RepoContext.for_root(repo))


def test_format_timeout_rolls_back_already_formatted(repo, tmp_path, monkeypatch):
    """验证批量格式化中途发生超时时完整回滚已格式化的文件快照（Issue #19）。"""
    exe = _fake_md_kx(tmp_path)
    monkeypatch.setattr(mdf, "find_md_kx", lambda: str(exe))
    (repo / "b.md").write_text("|x|y|\n|------|------|\n|1|2|\n", encoding="utf-8")
    before_a = (repo / "a.md").read_bytes()

    real_run = subprocess.run
    def flaky_run(cmd, *args, **kwargs):
        if str(repo / "b.md") in cmd:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(mdf, "subprocess", SimpleNamespace(**{**vars(subprocess), "run": flaky_run}))

    with pytest.raises(mdf.MdFormatError, match="已回滚"):
        mdf.format_paths(["a.md", "b.md"], repo=RepoContext.for_root(repo))
    assert (repo / "a.md").read_bytes() == before_a


def test_format_reports_all_restore_failures(repo, tmp_path, monkeypatch):
    """部分恢复失败时 MdFormatError 须列出未恢复路径，不得声称已回滚（DS L256）。"""
    bin_dir = tmp_path / "bin_fail_restore"
    bin_dir.mkdir()
    exe = bin_dir / "md_kx"
    exe.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        "path = Path(sys.argv[-1])\n"
        "if path.name == 'b.md':\n"
        "    sys.exit(2)\n"
        "text = path.read_text(encoding='utf-8')\n"
        "path.write_text(text.replace('|------|------|', '|---|---|'), encoding='utf-8')\n"
    )
    exe.chmod(0o755)
    monkeypatch.setattr(mdf, "find_md_kx", lambda: str(exe))
    (repo / "b.md").write_text("|x|y|\n|------|------|\n|1|2|\n", encoding="utf-8")

    real_atomic = mdf.atomic_write_text

    def flaky_atomic(path, content, **kwargs):
        if Path(path).name == "a.md":
            raise OSError("simulated restore failure")
        return real_atomic(path, content, **kwargs)

    monkeypatch.setattr(mdf, "atomic_write_text", flaky_atomic)

    with pytest.raises(mdf.MdFormatError) as exc:
        mdf.format_paths(["a.md", "b.md"], repo=RepoContext.for_root(repo))
    message = str(exc.value)
    assert "未恢复" in message
    assert "a.md" in message
    assert "simulated restore failure" in message
    assert "已回滚本次已格式化" not in message


def test_restore_snapshots_reports_missing_file(tmp_path):
    """Issue #110：格式化期间文件被删除时回滚必须显式失败，不得静默跳过。"""
    restored, failures = mdf._restore_snapshots({tmp_path / "gone.md": b"orig\n"})
    assert restored == 0
    assert len(failures) == 1
    assert "缺失" in failures[0][1]


def test_restore_snapshots_refuses_symlink_target(tmp_path):
    """Issue #110：快照路径被替换为软链时回滚拒绝跟随，仓外目标内容不变。"""
    outside = tmp_path / "outside.md"
    outside.write_text("outside\n", encoding="utf-8")
    link = tmp_path / "link.md"
    link.symlink_to(outside)
    restored, failures = mdf._restore_snapshots({link: b"orig\n"})
    assert restored == 0
    assert len(failures) == 1
    assert outside.read_text(encoding="utf-8") == "outside\n"


def test_restore_snapshots_catches_document_write_error_and_continues(tmp_path):
    """审阅 #6：父目录变为软链触发 DocumentWriteError 时记入 failures 且继续恢复其余快照。"""
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    (real_dir / "bad.md").write_text("mutated\n", encoding="utf-8")
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    bad_path = link_dir / "bad.md"

    good_path = tmp_path / "good.md"
    good_path.write_text("mutated\n", encoding="utf-8")

    restored, failures = mdf._restore_snapshots({bad_path: b"orig-bad\n", good_path: b"orig-good\n"})
    assert restored == 1
    assert len(failures) == 1
    assert failures[0][0] == bad_path
    assert "symlink" in failures[0][1]
    assert good_path.read_text(encoding="utf-8") == "orig-good\n"
    assert (real_dir / "bad.md").read_text(encoding="utf-8") == "mutated\n"


def test_table_inline_code_pipe_is_auto_escaped_losslessly_and_idempotent(tmp_path):
    """审计回归（2026-12-10）：表格单元格内联代码中的裸 `|` 自动转义且无损幂等，不触发静默截断。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".md_kx.toml").write_text('table_mode = "compact"\n', encoding="utf-8")
    md = repo / "table.md"
    original = (
        "# Table Pipe Test\n\n"
        "| 文件 | 符号 | 说明 |\n"
        "| --- | --- | --- |\n"
        "| `src/a.ts` | `foo | bar` / `a \\| b` | 应保留全部内容 |\n"
        "| `src/b.ts` | `` `x | y` `` | 双反引号同样保留 |\n"
    )
    md.write_text(original, encoding="utf-8")

    mdf.format_file(md)
    formatted = md.read_text(encoding="utf-8")
    assert "应保留全部内容" in formatted
    assert "双反引号同样保留" in formatted
    assert r"`foo \| bar`" in formatted
    assert r"`a \| b`" in formatted
    assert r"`x \| y`" in formatted

    # 第二次格式化完全幂等
    mdf.format_file(md)
    assert md.read_text(encoding="utf-8") == formatted


def test_assert_table_lossless_accepts_equivalent_percent_encoded_link_target():
    before = "| 名称 | 链接 |\n| --- | --- |\n| 示例 | [说明](#说明) |\n"
    encoded = "| 名称 | 链接 |\n| --- | --- |\n| 示例 | [说明](#%E8%AF%B4%E6%98%8E) |\n"
    mdf._assert_table_lossless(before, encoded, label="link.md")
    mdf._assert_table_lossless(encoded, before, label="link.md")


def test_assert_table_lossless_rejects_real_link_target_or_text_change():
    before = "| 名称 | 链接 |\n| --- | --- |\n| 示例 | [说明](#说明) |\n"
    changed_target = "| 名称 | 链接 |\n| --- | --- |\n| 示例 | [说明](#其他) |\n"
    with pytest.raises(mdf.MdFormatError, match="受损"):
        mdf._assert_table_lossless(before, changed_target, label="target.md")

    changed_text = "| 名称 | 链接 |\n| --- | --- |\n| 示例 | [解释](#说明) |\n"
    with pytest.raises(mdf.MdFormatError, match="受损"):
        mdf._assert_table_lossless(before, changed_text, label="text.md")

    lost_link = "| 名称 | 链接 |\n| --- | --- |\n| 示例 | 说明 |\n"
    with pytest.raises(mdf.MdFormatError, match="受损"):
        mdf._assert_table_lossless(before, lost_link, label="lost.md")


def test_format_table_chinese_anchor_link_percent_encoding_is_lossless(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".md_kx.toml").write_text(
        'number = true\ntable_mode = "compact"\nindent_width = 4\n',
        encoding="utf-8",
    )
    docs = repo / "docs"
    docs.mkdir()
    md = docs / "example.md"
    md.write_text(
        "# 示例\n\n## 说明\n\n|名称|链接|\n|---|---|\n|示例|[说明](#说明)|\n",
        encoding="utf-8",
    )

    changed = mdf.format_paths(["docs/example.md"], repo=RepoContext.for_root(repo))
    assert changed == ["docs/example.md"]
    formatted = md.read_text(encoding="utf-8")
    assert "[说明](#%E8%AF%B4%E6%98%8E)" in formatted

    mdf.format_file(md)
    assert md.read_text(encoding="utf-8") == formatted


def test_assert_table_lossless_fails_closed_when_tokens_truncated():
    before = "| a | b | c |\n| --- | --- | --- |\n| x | `foo | bar` | 重要尾列 |\n"
    truncated = "| a | b | c |\n| --- | --- | --- |\n| x | `foo |\n"
    with pytest.raises(mdf.MdFormatError, match="受损|缺失词元"):
        mdf._assert_table_lossless(before, truncated, label="table.md")


def test_single_column_table_pipe_escape_and_unicode_symbol_lossless_guard(tmp_path):
    """P2 #7：单列表格识别与自动转义 + 纯符号/日文假名截断守卫。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".md_kx.toml").write_text('table_mode = "compact"\n', encoding="utf-8")
    md = repo / "one_col.md"
    md.write_text(
        "# One Col\n\n"
        "| 表达式 |\n"
        "| --- |\n"
        "| `alpha | beta` |\n"
        "| テスト -> !== |\n",
        encoding="utf-8",
    )
    mdf.format_file(md)
    out = md.read_text(encoding="utf-8")
    assert r"`alpha \| beta`" in out
    assert "テスト -> !==" in out

    # 幂等
    mdf.format_file(md)
    assert md.read_text(encoding="utf-8") == out

    # 纯符号尾列与日文假名截断必须被 _assert_table_lossless 检出
    before_sym = "| col | tail |\n| --- | --- |\n| a | -> !== |\n"
    trunc_sym = "| col | tail |\n| --- | --- |\n| a | |\n"
    with pytest.raises(mdf.MdFormatError, match="受损|缺失词元"):
        mdf._assert_table_lossless(before_sym, trunc_sym, label="sym.md")

    before_jp = "| col | tail |\n| --- | --- |\n| a | テスト |\n"
    trunc_jp = "| col | tail |\n| --- | --- |\n| a | |\n"
    with pytest.raises(mdf.MdFormatError, match="受损|缺失词元"):
        mdf._assert_table_lossless(before_jp, trunc_jp, label="jp.md")


def test_cell_level_lossless_guard_catches_lost_pipe_and_column_shift():
    # #51：丢失单元格内字面 \| 必须被检出
    before_pipe = "| a | b |\n| --- | --- |\n| `foo \\| bar` | ok |\n"
    lost_pipe = "| a | b |\n| --- | --- |\n| `foo  bar` | ok |\n"
    with pytest.raises(mdf.MdFormatError, match="受损"):
        mdf._assert_table_lossless(before_pipe, lost_pipe, label="pipe.md")

    # #52：空单元格错列 |a||b| vs |a|b|| 必须被检出
    before_shift = "| c1 | c2 | c3 |\n| --- | --- | --- |\n| a | | b |\n"
    shifted = "| c1 | c2 | c3 |\n| --- | --- | --- |\n| a | b | |\n"
    with pytest.raises(mdf.MdFormatError, match="受损"):
        mdf._assert_table_lossless(before_shift, shifted, label="shift.md")


def test_commonmark_backtick_escaping_exact_run_length_and_asymmetric_blockquote_tables():
    # #53：转义反引号不开启代码跨度，不破坏列分隔符 |
    escaped_tick = r"| \`foo | `a | b` |"
    fixed_tick = mdf._escape_inline_code_pipes_in_line(escaped_tick)
    assert fixed_tick == r"| \`foo | `a \| b` |"

    # #54：精确匹配等长反引号（双反引号内含单反引号）
    nested_ticks = "| ``x `y | z` w`` | tail |"
    fixed_nested = mdf._escape_inline_code_pipes_in_line(nested_ticks)
    assert fixed_nested == r"| ``x `y \| z` w`` | tail |"

    # #55：非对称首尾管道 & 引用块内表格
    asym = "h1 | h2\n---|---|\n`a | b` | c\n"
    assert r"`a \| b`" in mdf._normalize_table_inline_pipes(asym)

    bq = "> | h1 | h2 |\n> | --- | --- |\n> | `x | y` | z |\n"
    assert r"`x \| y`" in mdf._normalize_table_inline_pipes(bq)

    # R2 #22：引用块内的围栏代码块示例不得被误判为真实表格改写
    bq_fenced = (
        "> ```markdown\n"
        "> | h1 | h2 |\n"
        "> | --- | --- |\n"
        "> | `x | y` | z |\n"
        "> ```\n"
    )
    assert mdf._normalize_table_inline_pipes(bq_fenced) == bq_fenced


def test_format_file_and_format_paths_rollback_on_unicode_error(repo, tmp_path, monkeypatch):
    # #56/#57：md_kx 写出非法 UTF-8 字节时，format_file 与 format_paths 均须回滚原内容并抛 MdFormatError
    bin_dir = tmp_path / "bin_bad_utf8"
    bin_dir.mkdir()
    exe = bin_dir / "md_kx"
    exe.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        "Path(sys.argv[-1]).write_bytes(b'\\xff\\xfeinvalid')\n",
        encoding="utf-8",
    )
    exe.chmod(0o755)
    monkeypatch.setattr(mdf, "find_md_kx", lambda: str(exe))

    p = repo / "u.md"
    orig = "# Title\n\n| a |\n| --- |\n| b |\n"
    p.write_text(orig, encoding="utf-8")
    with pytest.raises(mdf.MdFormatError):
        mdf.format_file(p)
    assert p.read_text(encoding="utf-8") == orig

    with pytest.raises(mdf.MdFormatError):
        mdf.format_paths(["u.md"], repo=RepoContext.for_root(repo))
    assert p.read_text(encoding="utf-8") == orig


def test_collect_changed_excludes_directory_staging_tmp(repo):
    """目录型 staging（如 docs/tasks/.tmp_*/progress.md）不得纳入待格式化集合。"""
    task_tmp = repo / "docs/tasks/.tmp_t0001_demo_abcd1234/progress.md"
    spike_tmp = repo / "docs/spikes/.tmp_s0001_demo_abcd1234/report.md"
    task_tmp.parent.mkdir(parents=True)
    spike_tmp.parent.mkdir(parents=True)
    task_tmp.write_text("|a|b|\n|------|------|\n|1|2|\n", encoding="utf-8")
    spike_tmp.write_text("|a|b|\n|------|------|\n|1|2|\n", encoding="utf-8")

    changed = mdf.collect_changed(repo=RepoContext.for_root(repo))
    assert not any(".tmp_" in rel for rel in changed)



