"""render_review_prompts.py 测试。"""
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT


SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import pytest
import render_review_prompts as rrp
from render_review_prompts import (
    apply_placeholders,
    extract_section,
    parse_front_matter,
    render_review_prompts,
)
from repo_persistence.context import RepoContext

REAL_TEMPLATES_DIR = FACTORY_ROOT / "repo/.repo_template/docs" / "review_prompts"
REAL_VALIDATE_DIFF_ANCHOR = rrp.validate_diff_anchor
STUB_FINGERPRINT = "0123456789abcdef"


def _repo(root):
    """测试用 repo：显式给 primary_root，避免依赖真实 git 元数据。"""
    return RepoContext.for_root(Path(root), primary_root=Path(root))


_TEMPLATE_NAMES = ("code_prompt.md", "test_prompt.md", "general_prompt.md", "share_prompt.md")
_REAL_TEMPLATES = FACTORY_ROOT / "repo/.repo_template/docs/review_prompts"


def _templates_from_dir(directory):
    return {
        name: (Path(directory) / name).read_text(encoding="utf-8")
        for name in _TEMPLATE_NAMES
    }


_TEMPLATES = _templates_from_dir(_REAL_TEMPLATES)


@pytest.fixture(autouse=True)
def _reset_templates():
    global _TEMPLATES
    _TEMPLATES = _templates_from_dir(_REAL_TEMPLATES)


def _set_templates(directory):
    global _TEMPLATES
    _TEMPLATES = _templates_from_dir(directory)
    return _TEMPLATES


@pytest.fixture(autouse=True)
def stub_diff_anchor_validation(request, monkeypatch):
    """仅显式标记 ``stub_anchor`` 的测试跳过真实 Git 校验。

    DS L221 后空指纹在渲染阶段 fail-closed，而非 Git 夹具仓算不出真实指纹；
    这类用例只验证模板/占位符渲染，故同时 stub 固定指纹，避免误触发门禁。
    """
    if "stub_anchor" not in request.keywords:
        return
    monkeypatch.setattr(rrp, "validate_diff_anchor", lambda anchor, **_kwargs: anchor)
    monkeypatch.setattr(rrp, "contract_drift_notice", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(
        rrp, "review_scope_fingerprint", lambda *_args, **_kwargs: STUB_FINGERPRINT
    )


# --- parse_front_matter ---

def test_parse_front_matter_reads_keys(tmp_path):
    p = tmp_path / "task.md"
    p.write_text(
        '---\ntid: t0001\nslug: foo\ndiff_anchor: "abc1234"\n---\nbody\n',
        encoding="utf-8",
    )
    fm = parse_front_matter(p)
    assert fm["tid"] == "t0001"
    assert fm["slug"] == "foo"
    assert fm["diff_anchor"] == "abc1234"


def test_parse_front_matter_strips_quotes(tmp_path):
    p = tmp_path / "task.md"
    p.write_text(
        '---\ntitle: "含空格 的 标题"\n---\nx\n',
        encoding="utf-8",
    )
    fm = parse_front_matter(p)
    assert fm["title"] == "含空格 的 标题"


# --- extract_section ---

def test_extract_section_returns_body_until_next_h2():
    text = "前文\n## 契约区\n内容A\n\n更多\n## 上下文区\n其它\n"
    out = extract_section(text, "## 契约区")
    assert "内容A" in out
    assert "更多" in out
    assert "其它" not in out


def test_extract_section_missing_returns_empty():
    assert extract_section("## 别的\n内容\n", "## 契约区") == ""


def test_extract_section_last_to_end():
    text = "## 契约区\n仅此一节\n内容\n"
    out = extract_section(text, "## 契约区")
    assert "仅此一节" in out
    assert "内容" in out


def test_extract_section_requires_exact_h2():
    text = (
        "正文引用 `## 契约区`\n"
        "## 契约区补充\n错误\n"
        "### 契约区\n仍错误\n"
        "## 契约区\n正确\n"
    )
    assert extract_section(text, "## 契约区") == "正确"


def test_extract_section_ignores_fenced_heading():
    text = (
        "```markdown\n## 契约区\n伪内容\n```\n"
        "## 契约区\n真实内容\n## 上下文区\n其它\n"
    )
    assert extract_section(text, "## 契约区") == "真实内容"


def test_extract_section_ignores_shorter_fence_inside_block():
    text = (
        "````markdown\n## 契约区\n伪内容\n```\n"
        "仍是伪内容\n````\n"
        "## 契约区\n真实内容\n"
    )
    assert extract_section(text, "## 契约区") == "真实内容"


def test_extract_section_info_string_fence_is_content_not_close():
    """DS L223：带 info string 的同宽围栏行是内容，不提前闭合外层代码块。"""
    text = (
        "````markdown\n## 契约区\n伪内容\n"
        "````md\n仍是伪内容\n````\n"
        "## 契约区\n真实内容\n"
    )
    assert extract_section(text, "## 契约区") == "真实内容"


# --- DS L221：空指纹显式失败，不注入 reviewed_scope 空值 ---

def test_review_scope_fingerprint_rejects_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(rrp, "monitoring_scope_fingerprint", lambda *_a, **_k: "")
    with pytest.raises(SystemExit, match="指纹无法计算"):
        rrp.review_scope_fingerprint("abc", "t0001_foo", repo=_repo(tmp_path))


def test_render_fails_closed_when_scope_fingerprint_is_empty(tmp_path, monkeypatch):
    _set_templates(_make_prompts_dir(tmp_path))
    monkeypatch.setattr(rrp, "validate_diff_anchor", lambda anchor, **_kwargs: anchor)
    monkeypatch.setattr(rrp, "contract_drift_notice", lambda *_a, **_k: "")
    monkeypatch.setattr(rrp, "monitoring_scope_fingerprint", lambda *_a, **_k: "")
    task_dir = _make_task_dir(tmp_path)
    with pytest.raises(SystemExit, match="指纹无法计算"):
        render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)


# --- apply_placeholders ---

def test_apply_placeholders_substitutes_all_keys():
    template = "{tid} {slug} {spec_path} {task_dir_rel} {task_dir} {repo_root} {diff_anchor} {review_level} {contract_section} {context_section}"
    values = {
        "tid": "t0001", "slug": "foo", "spec_path": "s.md",
        "task_dir_rel": "d", "task_dir": "/abs/d", "repo_root": "/abs",
        "diff_anchor": "abc",
        "review_level": "full", "contract_section": "C", "context_section": "X",
    }
    assert apply_placeholders(template, values) == "t0001 foo s.md d /abs/d /abs abc full C X"


def test_apply_placeholders_leaves_unknown_braces():
    out = apply_placeholders("{tid} {unknown}", {"tid": "t0001"})
    assert "t0001" in out
    assert "{unknown}" in out


# --- render_review_prompts ---

def _make_prompts_dir(tmp_path):
    d = tmp_path / "prompts"
    d.mkdir()
    (d / "code_prompt.md").write_text(
        "[code]\ntid={tid}\ncontract={contract_section}\ncontext={context_section}\n",
        encoding="utf-8",
    )
    (d / "test_prompt.md").write_text(
        "[test]\ntid={tid}\ncontract={contract_section}\ncontext={context_section}\n",
        encoding="utf-8",
    )
    (d / "general_prompt.md").write_text(
        "[general]\ntid={tid}\ncontract={contract_section}\n",
        encoding="utf-8",
    )
    (d / "share_prompt.md").write_text("[share]\n", encoding="utf-8")
    return d


def _make_task_dir(tmp_path, level="full", contract="### 验收标准\n\n- [x] AC-0001：AC1", context="策略"):
    task_dir = tmp_path / "t0001_foo"
    task_dir.mkdir()
    (task_dir / "progress.md").write_text(
        f'---\ntid: t0001\nslug: foo\nstatus: todo\ndiff_anchor: "abc1234"\nspec_source_sha: "abc1234"\nreview_level: "{level}"\n---\nbody\n',
        encoding="utf-8",
    )
    (task_dir / "task.md").write_text(
        f"# Spec\n\n## 契约区\n\n{contract}\n\n## 上下文区\n\n{context}\n",
        encoding="utf-8",
    )
    return task_dir


@pytest.mark.stub_anchor
def test_render_full_returns_two_prompts(tmp_path, monkeypatch):
    _set_templates(_make_prompts_dir(tmp_path))
    task_dir = _make_task_dir(tmp_path)
    out = render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)
    assert set(out.keys()) == {"code_review_prompt.md", "test_review_prompt.md"}
    for content in out.values():
        assert "t0001" in content
        assert "AC1" in content
        assert "策略" in content


@pytest.mark.stub_anchor
def test_render_single_returns_one_prompt(tmp_path, monkeypatch):
    _set_templates(_make_prompts_dir(tmp_path))
    task_dir = _make_task_dir(tmp_path, level="single")
    out = render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)
    assert list(out.keys()) == ["general_review_prompt.md"]
    assert "t0001" in out["general_review_prompt.md"]


def test_render_rejects_invalid_review_level(tmp_path, monkeypatch):
    _set_templates(_make_prompts_dir(tmp_path))
    task_dir = _make_task_dir(tmp_path, level="singel")
    with pytest.raises(SystemExit, match="review_level"):
        render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)


@pytest.mark.stub_anchor
def test_render_rejects_spec_outside_repository(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "private.md"
    outside.write_text("## 契约区\nsecret\n", encoding="utf-8")
    _set_templates(_make_prompts_dir(repo))
    task_dir = _make_task_dir(repo)
    (task_dir / "progress.md").write_text(
        "---\ntid: t0001\nslug: foo\ndiff_anchor: abc\nspec_source_sha: abc\n"
        "spec_path: ../private.md\n---\nbody\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="inside repository"):
        render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)


@pytest.mark.stub_anchor
def test_render_rejects_external_spec_symlink(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "private.md"
    outside.write_text("## 契约区\nsecret\n", encoding="utf-8")
    _set_templates(_make_prompts_dir(repo))
    task_dir = _make_task_dir(repo)
    (repo / "linked_spec.md").symlink_to(outside)
    (task_dir / "progress.md").write_text(
        "---\ntid: t0001\nslug: foo\ndiff_anchor: abc\nspec_source_sha: abc\n"
        "spec_path: linked_spec.md\n---\nbody\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="inside repository"):
        render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)


@pytest.mark.stub_anchor
def test_render_rejects_backslash_spec_path(tmp_path, monkeypatch):
    _set_templates(_make_prompts_dir(tmp_path))
    task_dir = _make_task_dir(tmp_path)
    (task_dir / "progress.md").write_text(
        "---\ntid: t0001\nslug: foo\ndiff_anchor: abc\nspec_source_sha: abc\n"
        "spec_path: docs\\spec.md\n---\nbody\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="POSIX"):
        render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)


@pytest.mark.stub_anchor
def test_render_missing_contract_section_errors(tmp_path, monkeypatch):
    _set_templates(_make_prompts_dir(tmp_path))
    task_dir = tmp_path / "t0001_foo"
    task_dir.mkdir()
    (task_dir / "progress.md").write_text(
        '---\ntid: t0001\nslug: foo\ndiff_anchor: "abc"\nspec_source_sha: "abc"\n---\nx\n',
        encoding="utf-8",
    )
    (task_dir / "task.md").write_text("# Spec\n无契约区\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="契约区"):
        render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)


def test_render_missing_diff_anchor_errors(tmp_path, monkeypatch):
    _set_templates(_make_prompts_dir(tmp_path))
    task_dir = tmp_path / "t0001_foo"
    task_dir.mkdir()
    (task_dir / "progress.md").write_text(
        '---\ntid: t0001\nslug: foo\ndiff_anchor: ""\nspec_source_sha: "abc"\n---\nx\n',
        encoding="utf-8",
    )
    (task_dir / "task.md").write_text("# Spec\n## 契约区\nAC\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="diff_anchor"):
        render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)


def test_render_missing_spec_source_sha_errors(tmp_path, monkeypatch):
    _set_templates(_make_prompts_dir(tmp_path))
    task_dir = tmp_path / "t0001_foo"
    task_dir.mkdir()
    (task_dir / "progress.md").write_text(
        '---\ntid: t0001\nslug: foo\ndiff_anchor: "abc"\nspec_source_sha: ""\n---\nx\n',
        encoding="utf-8",
    )
    (task_dir / "task.md").write_text("# Spec\n## 契约区\nAC\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="spec_source_sha"):
        render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)


@pytest.mark.stub_anchor
def test_render_includes_share_section(tmp_path, monkeypatch):
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "code_prompt.md").write_text("CODE {tid}\n", encoding="utf-8")
    (prompts / "test_prompt.md").write_text("TEST {tid}\n", encoding="utf-8")
    (prompts / "general_prompt.md").write_text("GEN {tid}\n", encoding="utf-8")
    (prompts / "share_prompt.md").write_text("SHARED\n", encoding="utf-8")
    _set_templates(prompts)
    task_dir = _make_task_dir(tmp_path)
    out = render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)
    # share 内容附加在每路 prompt 末尾
    assert "SHARED" in out["code_review_prompt.md"]
    assert "SHARED" in out["test_review_prompt.md"]


# --- contract drift notice（真实 git 仓库） ---

def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=True
    )


def _init_repo_with_task(tmp_path, monkeypatch, contract="### 验收标准\n\n- [x] AC-0001：AC1"):
    """真实 git 仓库：prompts 模板 + t0001_foo task（spec 已提交），返回 task_dir。"""
    _set_templates(_make_prompts_dir(tmp_path))
    task_dir = _make_task_dir(tmp_path, contract=contract)
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "test")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "init")
    anchor = _git(tmp_path, "rev-parse", "--short", "HEAD").stdout.strip()
    full_sha = _git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    (task_dir / "progress.md").write_text(
        f'---\ntid: t0001\nslug: foo\nstatus: active\ndiff_anchor: "{anchor}"\nspec_source_sha: "{full_sha}"\nreview_level: "full"\n---\nbody\n',
        encoding="utf-8",
    )
    return task_dir


def test_validate_diff_anchor_returns_full_commit(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "test")
    (tmp_path / "x").write_text("x", encoding="utf-8")
    _git(tmp_path, "add", "x")
    _git(tmp_path, "commit", "-m", "init")
    short = _git(tmp_path, "rev-parse", "--short", "HEAD").stdout.strip()
    full = _git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    assert REAL_VALIDATE_DIFF_ANCHOR(short, repo=_repo(tmp_path)) == full


def test_validate_diff_anchor_rejects_unknown_revision(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-b", "main")
    with pytest.raises(SystemExit, match="invalid diff_anchor"):
        REAL_VALIDATE_DIFF_ANCHOR("definitely-not-a-ref", repo=_repo(tmp_path))


def test_drift_notice_appended_when_contract_changed(tmp_path, monkeypatch):
    task_dir = _init_repo_with_task(tmp_path, monkeypatch)
    (task_dir / "task.md").write_text(
        "# Spec\n\n## 契约区\n\n### 验收标准\n\n- [x] AC-0001：AC1 改宽\n\n## 上下文区\n\n策略\n",
        encoding="utf-8",
    )
    out = render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)
    for content in out.values():
        assert "契约区 drift 警告" in content
        assert "AC1 改宽" in content
        assert "\n-- [x] AC-0001：AC1\n" in content  # unified diff 的删除行


def test_no_drift_notice_when_only_context_changed(tmp_path, monkeypatch):
    task_dir = _init_repo_with_task(tmp_path, monkeypatch)
    (task_dir / "task.md").write_text(
        "# Spec\n\n## 契约区\n\n### 验收标准\n\n- [x] AC-0001：AC1\n\n## 上下文区\n\n策略 v2\n",
        encoding="utf-8",
    )
    out = render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)
    for content in out.values():
        assert "drift" not in content


def test_no_drift_notice_when_only_ac_checkbox_checked(tmp_path, monkeypatch):
    task_dir = _init_repo_with_task(
        tmp_path, monkeypatch, contract="### 验收标准\n\n- [ ] AC-0001：可独立验证行为"
    )
    (task_dir / "task.md").write_text(
        "# Spec\n\n## 契约区\n\n### 验收标准\n\n- [x] AC-0001：可独立验证行为\n\n## 上下文区\n\n策略\n",
        encoding="utf-8",
    )
    out = render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)
    for content in out.values():
        assert "契约区 drift 警告" not in content


# 原 test_drift_check_skipped_outside_git_repo 固化了已废弃的「基线读取失败仍返回空字符串并成功渲染」降级契约；
# 按 A04 整体替换为基线读取失败阻断、非 main 主干、正文伪造 status: todo 与无历史契约小节测试。


def test_drift_check_fails_closed_outside_git_repo_or_on_git_error(tmp_path, monkeypatch):
    _set_templates(_make_prompts_dir(tmp_path))
    task_dir = _make_task_dir(tmp_path)
    monkeypatch.setattr(rrp, "validate_diff_anchor", lambda anchor, **_kwargs: anchor)
    with pytest.raises(SystemExit, match="契约区 drift 基线读取失败"):
        render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)


@pytest.mark.parametrize("primary_branch", ["master", "trunk"])
def test_drift_baseline_uses_non_main_default_branch_and_rejects_body_spoofing(
    tmp_path, monkeypatch, primary_branch
):
    """A04：master/自定义主干下旧链分叉且 anchor 缺 task 时，从真实主干 todo 读取基线；
    正文伪造 `status: todo` 不得欺骗解析器；损坏 front matter 直接阻断。
    """
    _set_templates(_make_prompts_dir(tmp_path))
    _git(tmp_path, "init", "-b", primary_branch)
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "test")
    _git(tmp_path, "config", "init.defaultBranch", primary_branch)
    (tmp_path / "base.txt").write_text("m0\n", encoding="utf-8")
    _git(tmp_path, "add", "base.txt")
    _git(tmp_path, "commit", "-m", "m0")

    # 从 m0 分叉出链尾分支 t0001_chain（其中不含 t0002_new）
    _git(tmp_path, "checkout", "-b", "t0001_chain")
    (tmp_path / "chain.txt").write_text("c1\n", encoding="utf-8")
    _git(tmp_path, "add", "chain.txt")
    _git(tmp_path, "commit", "-m", "chain commit")
    chain_anchor = _git(tmp_path, "rev-parse", "HEAD").stdout.strip()

    # 回到非 main 主干创建 t0002_new（status: todo）
    _git(tmp_path, "checkout", primary_branch)
    task_dir = tmp_path / "docs/tasks/t0002_new"
    task_dir.mkdir(parents=True)
    (task_dir / "progress.md").write_text(
        "---\ntid: t0002\nslug: new\ntitle: new\nstatus: todo\nbranch: \"\"\n"
        "worktree: \"\"\nreview_level: single\ndiff_anchor: \"\"\n"
        "depends_on: t0001\nconflicts_with: \"\"\nnote: \"\"\n---\nbody\n",
        encoding="utf-8",
    )
    (task_dir / "task.md").write_text(
        "# Spec\n\n## 契约区\n\n### 验收标准\n\n- [ ] AC-0001：初始契约\n\n## 上下文区\n\n策略\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "add t0002 on primary")
    primary_source_sha = _git(tmp_path, "rev-parse", primary_branch).stdout.strip()

    # 模拟在链尾 worktree 中激活 t0002_new（diff_anchor = chain_anchor，spec_source_sha = primary_source_sha）
    (task_dir / "progress.md").write_text(
        f"---\ntid: t0002\nslug: new\ntitle: new\nstatus: active\nbranch: t0002_new\n"
        f"worktree: ../wt\nreview_level: single\ndiff_anchor: {chain_anchor}\n"
        f"spec_source_sha: {primary_source_sha}\n"
        "depends_on: t0001\nconflicts_with: \"\"\nnote: \"\"\n---\nbody\n",
        encoding="utf-8",
    )
    # 契约未改（仅勾选 AC）时无 drift
    (task_dir / "task.md").write_text(
        "# Spec\n\n## 契约区\n\n### 验收标准\n\n- [x] AC-0001：初始契约\n\n## 上下文区\n\n策略\n",
        encoding="utf-8",
    )
    out = render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)
    assert "契约区 drift 警告" not in out["general_review_prompt.md"]

    # 实施期篡改契约文本时，相对非 main 主干基线检出 drift
    (task_dir / "task.md").write_text(
        "# Spec\n\n## 契约区\n\n### 验收标准\n\n- [x] AC-0001：被篡改契约\n\n## 上下文区\n\n策略\n",
        encoding="utf-8",
    )
    out_drifted = render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)
    assert "契约区 drift 警告" in out_drifted["general_review_prompt.md"]
    assert "被篡改契约" in out_drifted["general_review_prompt.md"]

    # 正文伪造 `status: todo` 而 front matter 为 status: done 时，不得当作 todo 基线换源
    (task_dir / "progress.md").write_text(
        "---\ntid: t0002\nslug: new\ntitle: new\nstatus: done\ndelivery_mode: standard\nbranch: \"\"\n"
        "worktree: \"\"\nreview_level: single\ndiff_anchor: \"\"\n"
        "depends_on: t0001\nconflicts_with: \"\"\nnote: \"\"\n---\nstatus: todo\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", str(task_dir / "progress.md"))
    _git(tmp_path, "commit", "-m", "mark done with spoofed body")
    spoofed_sha = _git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    (task_dir / "progress.md").write_text(
        f"---\ntid: t0002\nslug: new\ntitle: new\nstatus: active\nbranch: t0002_new\n"
        f"worktree: ../wt\nreview_level: single\ndiff_anchor: {chain_anchor}\n"
        f"spec_source_sha: {spoofed_sha}\n"
        "depends_on: t0001\nconflicts_with: \"\"\nnote: \"\"\n---\nbody\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="契约区 drift 基线读取失败"):
        render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)


def test_parse_front_matter_strips_inline_comment(tmp_path):
    p = tmp_path / "task.md"
    p.write_text(
        '---\ndiff_anchor: abc1234  # start 写入\n---\nx\n',
        encoding="utf-8",
    )
    assert parse_front_matter(p)["diff_anchor"] == "abc1234"


# --- 真实模板锁（防落点回退为相对路径 / 假防线复活） ---

def _render_real_templates(tmp_path, monkeypatch, level="full"):
    """真实 prompt 模板渲染：task_dir 必须展开为绝对路径、repo_root 阻断校验就位。"""
    _set_templates(REAL_TEMPLATES_DIR)
    task_dir = _make_task_dir(tmp_path, level=level)
    return render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES), str(tmp_path.resolve())


def _assert_prompt_cwd_independent_and_anchored(content, root):
    """完整提示词的取证命令必须全部 -C 锚定到目标，无 cwd 依赖。"""
    # 不得含 cwd 探针：独立 reviewer 子 agent 的 cwd 继承主仓，无法等于 worktree
    assert "落点仓库校验失败" not in content
    assert "git rev-parse --show-toplevel" not in content
    assert "cwd 落错仓库" not in content
    # 明确 cwd 与 repo_root 不同是允许的，靠显式锚定而非 cwd 校验
    assert "cwd 可能与" in content and "这不是错误" in content
    # 审阅与状态取证一律 -C '{repo_root}' 锚定；不得出现裸命令
    assert f"git -C '{root}' diff abc1234" in content
    assert f"git -C '{root}' status --short" in content
    assert "git status --short" not in content
    # 报告写入用绝对落点
    assert f"`{root}/t0001_foo/review_" in content
    # 不得依赖 cd（bash cd 不改变后续工具工作根）
    assert "随后 `cd" not in content
    # 旧假防线不得复活
    assert "所属仓库一致" not in content


@pytest.mark.stub_anchor
@pytest.mark.parametrize("level", ["full", "single"])
def test_real_templates_cwd_independent_and_anchored_git(tmp_path, monkeypatch, level):
    """full/single 共用同一套断言：无 cwd 探针，状态与 diff 命令均 -C 锚定，落点绝对。"""
    out, root = _render_real_templates(tmp_path, monkeypatch, level=level)
    assert len(out) == (2 if level == "full" else 1)
    for content in out.values():
        _assert_prompt_cwd_independent_and_anchored(content, root)


@pytest.mark.stub_anchor
def test_real_templates_output_line_absolute_and_rel(tmp_path, monkeypatch):
    """输出指令行：绝对落点 + 仓库内相对路径 task_dir_rel 一并展示。"""
    out, root = _render_real_templates(tmp_path, monkeypatch)
    assert f"输出到 `{root}/t0001_foo/review_code.md`（仓库内相对路径 `t0001_foo`）" in out["code_review_prompt.md"]
    assert f"输出到 `{root}/t0001_foo/review_test.md`（仓库内相对路径 `t0001_foo`）" in out["test_review_prompt.md"]


@pytest.mark.stub_anchor
@pytest.mark.parametrize("level", ["full", "single"])
def test_real_templates_require_tick_labels_in_every_report(tmp_path, monkeypatch, level):
    """J2：每份 reviewer 报告都被要求逐条给 TICK-VALID / TICK-VOID 判定（full 的 code 与 test 都含）。"""
    out, _ = _render_real_templates(tmp_path, monkeypatch, level=level)
    assert len(out) == (2 if level == "full" else 1)
    for content in out.values():
        assert "- AC-0001：TICK-VALID，re_verified。" in content
        assert "- AC-0002：TICK-VOID，trust_prior。" in content
        assert "- AC-NNNN：TICK-VALID，re_verified。" in content
        assert "- AC-NNNN：TICK-VOID，trust_prior。" in content
        assert "### AC 复验方式" in content
        assert "重新列出全部 AC 行" in content
        assert "coverage = re_verified / 总 AC 数" in content
        assert "trust_prior 项" in content
        # 打勾复核条目：打勾不实除 blocking finding 外，该 AC 行必须标 TICK-VOID
        assert "必须标 `TICK-VOID`" in content


@pytest.mark.stub_anchor
@pytest.mark.parametrize("level", ["full", "single"])
def test_real_templates_output_format_never_leaks_repo_root(tmp_path, monkeypatch, level):
    """Issue #89：渲染后的 `## 输出格式` 章节内不得含展开后的 repo_root 绝对路径。"""
    out, root = _render_real_templates(tmp_path, monkeypatch, level=level)
    for content in out.values():
        output_section = extract_section(content, "## 输出格式")
        assert output_section
        assert root not in output_section
        assert "- target：`git diff abc1234`" in output_section


@pytest.mark.stub_anchor
@pytest.mark.parametrize("placeholder", ["{repo_root}", "{task_dir}"])
def test_render_rejects_template_with_absolute_path_in_output_format(
    tmp_path, monkeypatch, placeholder
):
    prompts = _make_prompts_dir(tmp_path)
    (prompts / "code_prompt.md").write_text(
        f"# Code\n## 输出格式\n```markdown\n- target: {placeholder}\n```\n",
        encoding="utf-8",
    )
    _set_templates(prompts)
    task_dir = _make_task_dir(tmp_path)
    with pytest.raises(SystemExit, match="输出格式.*不得引用本机绝对路径占位符"):
        render_review_prompts(task_dir, repo=_repo(task_dir.parent), templates=_TEMPLATES)


def test_review_freeze_gate_blocks_unchecked_ac_drift_untracked_and_bad_side_draft(tmp_path, monkeypatch):
    """v4 派审前冻结门禁：未勾 AC、Markdown 漂移、未分类 ?? 文件、带占位旁支 draft 均阻断。"""
    task_dir = _init_repo_with_task(tmp_path, monkeypatch, contract="### 验收标准\n\n- [ ] AC-0001：验证行为")
    root = task_dir.parent

    # 1. 未勾选 AC 阻断
    with pytest.raises(SystemExit, match="仍有未勾选 AC"):
        render_review_prompts(task_dir, repo=_repo(root), templates=_TEMPLATES)

    # 勾选 AC 但故意制造 Markdown 漂移（标题后缺空行）-> 阻断
    (task_dir / "task.md").write_text(
        "# Spec\n## 契约区\n\n### 验收标准\n\n- [x] AC-0001：验证行为\n\n## 上下文区\n\n策略\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="Markdown 格式漂移"):
        render_review_prompts(task_dir, repo=_repo(root), templates=_TEMPLATES)

    # 消除格式漂移
    (task_dir / "task.md").write_text(
        "# Spec\n\n## 契约区\n\n### 验收标准\n\n- [x] AC-0001：验证行为\n\n## 上下文区\n\n策略\n",
        encoding="utf-8",
    )

    # 2. 未分类 ?? 交付文件阻断；git add -N 后放行
    extra = root / "new_impl.py"
    extra.write_text("X = 1\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="未分类未跟踪文件"):
        render_review_prompts(task_dir, repo=_repo(root), templates=_TEMPLATES)
    _git(root, "add", "-N", "new_impl.py")

    # 3. 旁支 draft 残留模板占位符阻断；清占位后放行
    side_dir = root / "docs/tasks/t0009_side"
    side_dir.mkdir(parents=True)
    (side_dir / "task.md").write_text("# Task spec\n\n## 背景\n\n- 来源：{待填写}\n", encoding="utf-8")
    tpl_progress = (FACTORY_ROOT / "repo/.repo_template/docs/task_template/progress.md").read_text(encoding="utf-8")
    _, tpl_body = rrp._parse_front_matter(FACTORY_ROOT / "repo/.repo_template/docs/task_template/progress.md", repo=_repo(root))
    (side_dir / "progress.md").write_text(
        '---\ntid: "t0009"\nslug: "side"\ntitle: "side"\nkind: "entry"\n'
        'created_at: "2026-01-01T00:00:00+08:00"\nstatus: "draft"\ndelivery_mode: ""\n'
        'resolution: ""\nbranch: ""\nworktree: ""\nreview_level: ""\n'
        'review_limit: 5\nverify_limit: 5\ndiff_anchor: ""\nspec_source_sha: ""\n'
        'depends_on: ""\nconflicts_with: ""\nspec: ""\nnote: ""\n---\n\n' + tpl_body.lstrip("\n"),
        encoding="utf-8",
    )
    from repo_persistence import markdown_format as md_format
    md_format.format_file(side_dir / "progress.md")
    _git(root, "add", "-N", "docs/tasks/t0009_side/task.md", "docs/tasks/t0009_side/progress.md")
    with pytest.raises(SystemExit, match="旁支草稿.*占位符"):
        render_review_prompts(task_dir, repo=_repo(root), templates=_TEMPLATES)

    (side_dir / "task.md").write_text("# Task spec\n\n## 背景\n\n- 来源：t0001\n- 内容：真实跟进事项\n", encoding="utf-8")
    out = render_review_prompts(task_dir, repo=_repo(root), templates=_TEMPLATES)
    assert out


def test_freeze_gate_rejects_zero_or_duplicate_acs_git_diff_error_existing_side_dir_and_retired_spec(
    tmp_path, monkeypatch,
):
    """#27/#38/#39/#40：0 条 AC、重复 AC、git diff 失败、改存量任务/嵌套文件、active 引用 retired spec 均拦截。"""
    root = tmp_path / "repo"
    root.mkdir()
    _set_templates(_make_prompts_dir(tmp_path))
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "test")
    (root / ".md_kx.toml").write_text('table_mode = "compact"\n', encoding="utf-8")

    task_dir = root / "docs/tasks/t0001_alpha"
    task_dir.mkdir(parents=True)
    (task_dir / "task.md").write_text(
        "# Spec\n\n## 契约区\n\n### 验收标准\n\n- [x] AC-0001：验证行为\n\n## 上下文区\n\n策略\n",
        encoding="utf-8",
    )
    (task_dir / "progress.md").write_text(
        '---\ntid: "t0001"\nslug: "alpha"\nstatus: "todo"\nreview_level: "single"\n---\nbody\n',
        encoding="utf-8",
    )
    existing_other = root / "docs/tasks/t0002_existing"
    existing_other.mkdir(parents=True)
    (existing_other / "task.md").write_text("# Task spec\n\n## 背景\n\n- 来源：main\n", encoding="utf-8")
    (existing_other / "progress.md").write_text(
        '---\ntid: "t0002"\nslug: "existing"\nstatus: "draft"\n---\nbody\n',
        encoding="utf-8",
    )
    (root / "docs/specs").mkdir(parents=True)
    (root / "docs/specs/old_spec.md").write_text(
        "---\nslug: old_spec\nstatus: retired\n---\n\n# Old\n", encoding="utf-8"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "init")
    sha = _git(root, "rev-parse", "HEAD").stdout.strip()
    (task_dir / "progress.md").write_text(
        f'---\ntid: "t0001"\nslug: "alpha"\nstatus: "active"\ndiff_anchor: "{sha}"\n'
        f'spec_source_sha: "{sha}"\nreview_level: "single"\nspec: ""\n---\nbody\n',
        encoding="utf-8",
    )

    # #38a：0 条 AC 阻断
    (task_dir / "task.md").write_text(
        "# Spec\n\n## 契约区\n\n### 验收标准\n\n无 AC\n\n## 上下文区\n\n策略\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="未定义任何合法 AC"):
        render_review_prompts(task_dir, repo=_repo(root), templates=_TEMPLATES)

    # #38b：重复 AC 阻断
    (task_dir / "task.md").write_text(
        "# Spec\n\n## 契约区\n\n### 验收标准\n\n- [x] AC-0001：行为 A\n- [x] AC-0001：行为 B\n\n## 上下文区\n\n策略\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="重复 AC"):
        render_review_prompts(task_dir, repo=_repo(root), templates=_TEMPLATES)

    # 恢复合法 AC
    (task_dir / "task.md").write_text(
        "# Spec\n\n## 契约区\n\n### 验收标准\n\n- [x] AC-0001：验证行为\n\n## 上下文区\n\n策略\n",
        encoding="utf-8",
    )

    # #40a：向基线已存在的 t0002 目录添加文件 -> 拒绝旁支豁免
    (existing_other / "extra.md").write_text("bad\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="基线 HEAD 已存在"):
        render_review_prompts(task_dir, repo=_repo(root), templates=_TEMPLATES)
    (existing_other / "extra.md").unlink()

    # #40b：纯新增旁支目录含嵌套子目录文件 -> 拒绝
    nested_side = root / "docs/tasks/t0010_nested"
    (nested_side / "sub").mkdir(parents=True)
    (nested_side / "sub/task.md").write_text("# nested\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="非草稿/嵌套/软链"):
        render_review_prompts(task_dir, repo=_repo(root), templates=_TEMPLATES)
    import shutil
    shutil.rmtree(nested_side)

    # #27：active 任务关联 retired spec 阻断；done 任务允许（供补审）
    (task_dir / "progress.md").write_text(
        f'---\ntid: "t0001"\nslug: "alpha"\nstatus: "active"\ndiff_anchor: "{sha}"\n'
        f'spec_source_sha: "{sha}"\nreview_level: "single"\nspec: "old_spec"\n---\nbody\n',
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="仅允许关联 active spec"):
        render_review_prompts(task_dir, repo=_repo(root), templates=_TEMPLATES)

    (task_dir / "progress.md").write_text(
        f'---\ntid: "t0001"\nslug: "alpha"\nstatus: "done"\ndiff_anchor: "{sha}"\n'
        f'spec_source_sha: "{sha}"\nreview_level: "single"\nspec: "old_spec"\n---\nbody\n',
        encoding="utf-8",
    )
    assert render_review_prompts(task_dir, repo=_repo(root), templates=_TEMPLATES)

    # #39：git diff 返回非零时 fail-closed
    (task_dir / "progress.md").write_text(
        f'---\ntid: "t0001"\nslug: "alpha"\nstatus: "active"\ndiff_anchor: "{sha}"\n'
        f'spec_source_sha: "{sha}"\nreview_level: "single"\nspec: ""\n---\nbody\n',
        encoding="utf-8",
    )
    real_git = rrp.run_git

    def fail_diff(args_list, **kwargs):
        if args_list[:2] == ["diff", "--name-only"]:
            return subprocess.CompletedProcess(args_list, 128, "", "simulated git diff failure")
        return real_git(args_list, **kwargs)

    monkeypatch.setattr(rrp, "run_git", fail_diff)
    with pytest.raises(SystemExit, match="git diff HEAD -- docs/tasks 失败"):
        render_review_prompts(task_dir, repo=_repo(root), templates=_TEMPLATES)

