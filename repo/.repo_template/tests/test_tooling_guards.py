"""工具链横切守卫契约测试：DS L221 / L261 / L286 回归。

- git_env_support：宿主 GIT_* 透传、注入式全局配置（gpgsign/hooksPath）必须被隔离；
- render_review_prompts.resolve_out_dir：仓库外、非权威目录与 docs/tasks/ 下拒绝；

"""

import os
import sys
from pathlib import Path

import pytest

from repo_services.integration import verify as integration_verify
from repo_services.monitoring import artifact_checks as monitoring_artifact_checks

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import git_env_support
import render_review_prompts as rrp
from git_env_support import get_controlled_git_env, git_run, init_repo
from repo_persistence.context import RepoContext
from repo_persistence import review_document as review

pytestmark = pytest.mark.contract


# --- DS L286：受控 git 环境隔离语义 ---

def test_controlled_env_drops_host_git_passthrough(monkeypatch):
    monkeypatch.setenv("GIT_DIR", "/tmp/evil.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/tmp/evil")
    monkeypatch.setenv("GIT_INDEX_FILE", "/tmp/evil-index")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/tmp/evil-hooks")
    env = get_controlled_git_env()
    assert "GIT_DIR" not in env
    assert "GIT_WORK_TREE" not in env
    assert "GIT_INDEX_FILE" not in env
    assert "GIT_CONFIG_COUNT" not in env
    assert not any(
        key.startswith("GIT_CONFIG_KEY_") or key.startswith("GIT_CONFIG_VALUE_")
        for key in env
    )
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_git_run_ignores_host_git_dir_redirect(tmp_path, monkeypatch):
    """宿主 GIT_DIR 指向不存在的仓库时，helper 调用仍在目标仓执行。"""
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nonexistent.git"))
    repo = init_repo(tmp_path / "repo")
    (repo / "a.md").write_text("x\n", encoding="utf-8")
    git_run(repo, "add", "-A")
    git_run(repo, "commit", "-m", "init")
    assert git_run(repo, "rev-parse", "--show-toplevel").stdout.strip() == str(repo)


def test_git_run_ignores_injected_gpgsign_config(tmp_path, monkeypatch):
    """经 GIT_CONFIG_* 注入的 commit.gpgsign=true 必须被屏蔽，否则提交因无密钥失败。"""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    repo = init_repo(tmp_path / "repo")
    (repo / "a.md").write_text("x\n", encoding="utf-8")
    git_run(repo, "add", "-A")
    git_run(repo, "commit", "-m", "init")  # 隔离失效时此处因 gpg 签名失败
    assert git_run(repo, "log", "--format=%s").stdout.strip() == "init"


def test_init_repo_leaves_no_host_template_hooks(tmp_path):
    """空 template 初始化：宿主模板钩子进不了测试仓（hooks 目录缺席或仅剩 sample）。"""
    repo = init_repo(tmp_path / "repo")
    hooks = repo / ".git" / "hooks"
    leftovers = list(hooks.iterdir()) if hooks.is_dir() else []
    assert all(p.name.endswith(".sample") for p in leftovers)
    assert git_run(repo, "config", "--local", "--get", "commit.gpgsign").stdout.strip() == "false"


# --- DS L221：--out-dir 不得落在 docs/tasks/ 下 ---

@pytest.fixture
def fake_root(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    return root


def _repo(root):
    return RepoContext.for_root(root, primary_root=root)


def test_out_dir_inside_task_tree_rejected(fake_root):
    with pytest.raises(SystemExit, match="不得落在 docs/tasks"):
        rrp.resolve_out_dir("docs/tasks/t001_x", repo=_repo(fake_root))


def test_out_dir_tasks_root_rejected(fake_root):
    with pytest.raises(SystemExit, match="不得落在 docs/tasks"):
        rrp.resolve_out_dir("docs/tasks", repo=_repo(fake_root))


def test_out_dir_absolute_task_path_rejected(fake_root):
    with pytest.raises(SystemExit, match="不得落在 docs/tasks"):
        rrp.resolve_out_dir(str(fake_root / "docs" / "tasks" / "t001_x"), repo=_repo(fake_root))


def test_out_dir_outside_repo_rejected(fake_root, tmp_path):
    with pytest.raises(SystemExit, match="必须在仓库内"):
        rrp.resolve_out_dir(str(tmp_path / "elsewhere"), repo=_repo(fake_root))


def test_out_dir_only_authoritative_path_allowed(fake_root):
    assert rrp.resolve_out_dir(".scratch/review_prompts", repo=_repo(fake_root)) == (
        fake_root / ".scratch" / "review_prompts"
    ).resolve()
    with pytest.raises(SystemExit, match="只能是 .scratch/review_prompts"):
        rrp.resolve_out_dir("docs/reviews", repo=_repo(fake_root))


def test_git_env_support_module_is_single_source():
    """契约测试不再各自携带 git 替身：helper 必须可被统一 import。"""
    assert callable(git_env_support.git_run)
    assert callable(git_env_support.init_repo)
    assert callable(git_env_support.get_controlled_git_env)


# --- Issue #102 (#66–#70, #72)：生产工具链重复规则归一契约 ---


def test_production_controlled_git_env_single_source(monkeypatch):
    """#66/#67/#68：_id_scan / md_format / repo_cleanup 统一复用 git_ops.controlled_git_env。"""
    from repo_persistence import id_scan
    from repo_persistence import markdown_format as md_format
    from repo_services import cleanup_service as repo_cleanup
    from repo_persistence import git_runner as git_ops

    for mod in (id_scan, md_format, repo_cleanup):
        assert not hasattr(mod, "_GIT_REDIRECT_VARS"), f"{mod.__name__} 仍维护独立 _GIT_REDIRECT_VARS"
        assert getattr(mod, "controlled_git_env", None) is git_ops.controlled_git_env

    monkeypatch.setenv("GIT_DIR", "/tmp/evil.git")
    monkeypatch.setenv("GIT_INDEX_FILE", "/tmp/custom.index")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/tmp/evil")

    default_env = git_ops.controlled_git_env()
    assert "GIT_DIR" not in default_env
    assert "GIT_INDEX_FILE" not in default_env
    assert "GIT_CONFIG_KEY_0" not in default_env
    assert default_env["GIT_TERMINAL_PROMPT"] == "0"

    hook_env = git_ops.controlled_git_env(preserve_index=True)
    assert "GIT_DIR" not in hook_env
    assert hook_env["GIT_INDEX_FILE"] == "/tmp/custom.index"


def test_extract_h2_section_lines_single_source():
    """#72：review.extract_h2_lines 与 render_review_prompts.extract_section 共用 documents.extract_h2_section_lines。"""
    from repo_persistence import markdown as documents

    md = (
        "## 目标节\n"
        "普通行\n"
        "> 引用行\n"
        "    缩进代码行\n"
        "```md\n"
        "## 围栏伪标题\n"
        "围栏正文\n"
        "```\n"
        "## 下一节\n"
        "不应包含\n"
    )
    assert review.extract_h2_lines(md, "## 目标节") == ["普通行"]
    assert review.extract_h2_lines(md, "## 目标节") == documents.extract_h2_section_lines(
        md, "## 目标节", keep_code_and_quotes=False
    )
    rendered = rrp.extract_section(md, "## 目标节")
    assert rendered == "\n".join(
        documents.extract_h2_section_lines(md, "## 目标节", keep_code_and_quotes=True)
    ).strip()
    assert "> 引用行" in rendered and "## 围栏伪标题" in rendered and "不应包含" not in rendered


def test_extract_h2_section_lines_keeps_list_continuation():
    """列表续行（4 空格）不是缩进代码块，审阅证据解析应保留（Issue #105 同口径）。"""

    md = "## 目标节\n- item\n    reviewed_scope: 0123456789abcdef\n## 下一节\n"
    assert review.extract_h2_lines(md, "## 目标节") == [
        "- item",
        "    reviewed_scope: 0123456789abcdef",
    ]


def test_validate_core_assets_reuses_member_core_validator(monkeypatch):
    """#69：integration_verify._validate_core_assets 第二层直接委托 _validate_member_core_from_tips，共享核心资产文件名判定。"""

    assert callable(monitoring_artifact_checks.is_task_core_asset_name)
    assert monitoring_artifact_checks.is_task_core_asset_name("task.md")
    assert monitoring_artifact_checks.is_task_core_asset_name("review_code.md")
    assert not monitoring_artifact_checks.is_task_core_asset_name("helper.py")

    called: list[tuple] = []

    def fake_second_layer(after_entries, names, tips, *, repo):
        called.append((after_entries, list(names), dict(tips), repo))

    monkeypatch.setattr(integration_verify, "_validate_member_core_from_tips", fake_second_layer)
    repo_ctx = RepoContext.for_root(Path("/tmp"), primary_root=Path("/tmp"))
    entries = {"docs/tasks/t0001_demo/task.md": ("100644", "abc")}
    integration_verify._validate_core_assets(entries, entries, ["t0001_demo"], {"t0001_demo": "deadbeef"}, repo=repo_ctx)
    assert len(called) == 1
    assert called[0][1] == ["t0001_demo"]


def test_spikes_complete_and_supersede_share_entry_validator(tmp_path, monkeypatch):
    """#70：spikes.py 的 complete 与 supersede 统一复用 load_validated_spike（含替代目标校验）。"""
    import spikes as spikes_cli
    from repo_services import spikes as spikes_domain

    assert callable(spikes_domain.load_validated_spike)
    repo = init_repo(tmp_path / "repo")
    s1 = repo / "docs/spikes/s0001_old"
    s2 = repo / "docs/spikes/s0002_new"
    s1.mkdir(parents=True)
    s2.mkdir(parents=True)
    (s1 / "report.md").write_text('---\nsid: "s0001"\nslug: "old"\nstatus: "active"\n---\n# s0001\n', encoding="utf-8")
    (s2 / "report.md").write_text('---\nsid: "s0002"\nslug: "tampered"\nstatus: "completed"\n---\n# s0002\n', encoding="utf-8")

    with pytest.raises(SystemExit, match="替代目标元数据非法.*slug 与预期不符"):
        spikes_cli.main(["--root", str(repo), "supersede", "s0001", "--by", "s0002", "--reason", "upgrade"])


# --- Issue #105：reviewed_scope 必须是独立顶格段落，避免被格式化器缩进误判 ---

PROMPTS_DIR = TESTS_DIR.parent / "docs" / "review_prompts"


@pytest.mark.parametrize("name", ["code_prompt.md", "test_prompt.md", "general_prompt.md"])
def test_output_format_has_standalone_reviewed_scope_line(name):
    section = rrp.extract_section(
        (PROMPTS_DIR / name).read_text(encoding="utf-8"), "## 输出格式"
    )
    assert section
    assert "\n\nreviewed_scope: {review_scope_fingerprint}\n\n" in section


def test_share_prompt_requires_standalone_top_level_reviewed_scope():
    text = (PROMPTS_DIR / "share_prompt.md").read_text(encoding="utf-8")
    assert "\n\nreviewed_scope: {review_scope_fingerprint}\n\n" in text
    assert "独立成段" in text and "顶格" in text


# --- Issue #109：finish 与其它控制面写命令同域互斥；rewind 删分支前校验归属 ---

def test_finish_paths_use_control_lock_domain():
    import ast

    src = (SCRIPTS_DIR / "repo_services/execution_service.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    decorators = {
        node.name: [ast.unparse(d) for d in node.decorator_list]
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
    }
    assert "control_locked" in decorators["_finish_standard_locked"]
    assert "control_locked" in decorators["_finish_direct_locked"]

    rewind_source = (SCRIPTS_DIR / "repo_services/task_state_service.py").read_text(encoding="utf-8")
    rewind_src = rewind_source[rewind_source.index("def cmd_rewind"):rewind_source.index("def cmd_finish_unwind")]
    guard_at = rewind_src.index("TASK_BRANCH_RE.fullmatch(branch)")
    delete_at = rewind_src.index('"branch", "-D"')
    assert guard_at < delete_at
