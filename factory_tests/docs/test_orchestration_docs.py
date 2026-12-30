"""C/J1/A3：skill 与文档与新编排接口一致（run-begin / run-close / finish / 身份默认解析）。"""

import json
import subprocess
import tempfile
from pathlib import Path

from factory_paths import FACTORY_ROOT

PRODUCT = FACTORY_ROOT / "repo"
SKILLS = PRODUCT / ".repo_template" / "skills"
DOCS = PRODUCT / ".repo_template" / "docs"


def _text(path):
    return path.read_text(encoding="utf-8")


def test_task_todo_run_main_path_uses_run_begin_and_run_close_only():
    skill = _text(SKILLS / "task-todo-run" / "SKILL.md")
    assert "run-begin {tid} --owner-id {owner_id}" in skill
    assert "run-close {tid} --owner-id {owner_id} --result done" in skill
    assert "--result blocked" in skill and "--result failed" in skill
    assert "--executor" not in skill
    # 原语子命令统一收进 recovery 命名空间，不再作为日常主路径逐步调用清单
    assert "attempt reserve --executor" not in skill
    assert "recovery.md" in skill and "只在故障与异常中断恢复时使用" in skill


def test_task_work_finishes_with_message_file_and_never_hand_writes_handoff():
    skill = _text(SKILLS / "task-work" / "SKILL.md")
    assert "task.py finish {tid} --owner-id {owner_id} --message-file {path}" in skill
    assert "ac_evidence" not in skill
    assert "不再包含" not in skill
    assert "不手写" in skill
    assert "`- 测试：`、`- 黑盒：`、`- 证据：`、`- review：`" in skill
    assert ".scratch/e2e_{tid}/" in skill


def test_task_work_review_section_withdraws_all_ac_ticks_after_fail():
    skill = _text(SKILLS / "task-work" / "SKILL.md")
    assert "review 判 FAIL 且随后要修改交付内容时，先把 `task.md` 全部 `AC-NNNN` 撤回为 `- [ ]`" in skill
    assert "修复并重跑靶向测试与实景黑盒，逐条重新打勾" in skill
    assert "只补报告或处置表、不改交付内容的 INCOMPLETE 不撤回" in skill
    assert "PASS + minor 收敛铁律" in skill


def test_task_integrate_does_not_require_explicit_identity():
    skill = _text(SKILLS / "task-integrate" / "SKILL.md")
    assert "task.py integrate {tid}" in skill
    assert "--attempt" not in skill and "--execution-id" not in skill


def test_docs_describe_primitives_as_recovery_interface_and_finish_rollback():
    recovery = _text(DOCS / "recovery.md")
    assert "全部底层恢复原语已统一收敛到 `task.py recovery`" in recovery
    assert "finish 回滚语义" in recovery
    assert "finish_interrupted" in recovery
    usage = _text(DOCS / "usage.md")
    assert "run-begin" in usage and "run-close" in usage
    assert "机器生成" in usage and "不手写" in usage
    architecture = _text(DOCS / "architecture.md")
    assert "run-begin(start → reserve → claim)" in architecture
    assert "task.py recovery" in architecture


def test_agents_md_states_handoff_is_generated_by_finish():
    agents = _text(PRODUCT / "AGENTS.md")
    assert "执行回执由 `finish` / `finish --direct` 生成，不手写" in agents
    assert "执行回执由实施侧在 `finish` 前写入" not in agents


def _agents_row(prefix):
    agents = _text(PRODUCT / "AGENTS.md")
    return next(line for line in agents.splitlines() if line.startswith(prefix))


def test_task_dirs_stay_in_tasks_and_agents_has_no_archive_exception():
    """D1：task 终生固定在 docs/tasks/ 原位；archive 行不再有 task 归档表述。"""
    assert "唯一窄例外" not in _agents_row("|`docs/archive/`|")
    tasks_row = _agents_row("|`docs/tasks/tNNNN_{slug}/`|")
    assert "原位表达" in tasks_row and "不迁入 `archive/`" in tasks_row
    assert "docs/archive/tasks" not in tasks_row
    assert "`finish`/`drop` 由脚本移入" not in tasks_row
    agents = _text(PRODUCT / "AGENTS.md")
    assert "## 目录与读写规则" in agents and "## 开发原则" in agents
    assert "每个标准通道 task 恰好一个实现 commit" in agents
    assert "归档移动在集成时进入同一个 merge commit" not in agents
    assert not (PRODUCT / "docs/pending").exists()
    for retired in (
        "task-schedule", "task-combine", "pending-fix", "pending-record",
        "pending-to-task", "bug-to-pending",
        "task-draft", "task-bug", "task-fix", "task-create", "task-run",
    ):
        assert not (SKILLS / retired).exists()
    for active_skill in (
        "task-analyze", "task-draft-create", "task-draft-run",
        "task-todo-create", "task-todo-run", "task-auto-run",
    ):
        assert (SKILLS / active_skill / "SKILL.md").is_file()


def test_task_auto_run_and_invocation_tiering_contract():
    """L90：task-auto-run 全仓三段编排与 model_invocable 分层契约。"""
    registry = json.loads(_text(SKILLS / "registry.json"))
    skills = registry["skills"]
    locked_public = {
        name for name, entry in skills.items()
        if entry["role"] == "public" and not entry["model_invocable"]
    }
    auto_public = {
        name for name, entry in skills.items()
        if entry["role"] == "public" and entry["model_invocable"]
    }
    internal = {name for name, entry in skills.items() if entry["role"] == "internal"}
    assert locked_public == {"task-auto-run", "task-draft-run", "task-todo-run"}
    assert auto_public == {
        "task-analyze", "task-draft-create", "task-todo-create", "task-integrate",
        "repo-cleanup", "repo-template-sync", "template-issue-report",
    }
    assert internal == {"task-work", "repo-template-sync-core"}

    auto_skill = _text(SKILLS / "task-auto-run" / "SKILL.md")
    for required in (
        "Step 0", "Phase 1", "Phase 2", "Phase 3",
        "task-draft-create", "task-draft-run", "task-todo-create", "task-todo-run",
        "analysis-only", "未提交合法治理资产",
        "严禁无参调用 `task.py plan --serial --json`",
        "task.py park <tid> --reason",
        "不越边直接读取 `task-integrate`",
    ):
        assert required in auto_skill

    draft_create = _text(SKILLS / "task-draft-create" / "SKILL.md")
    assert "analysis-only" in draft_create and "同类位点" in draft_create

    draft_run = _text(SKILLS / "task-draft-run" / "SKILL.md")
    assert "finish --direct" in draft_run and "spec" in draft_run

    issue_skill = _text(SKILLS / "template-issue-report" / "SKILL.md")
    assert "明确发布授权" in issue_skill and "禁止未经确认直接外发" in issue_skill


def test_task_analyze_planning_gate_and_any_task_update_contract():
    """task-analyze：默认不分析 parked、全任务池可更新、确认后才落盘提交。"""
    registry = json.loads(_text(SKILLS / "registry.json"))
    assert registry["skills"]["task-analyze"] == {
        "role": "public",
        "model_invocable": True,
    }
    skill = _text(SKILLS / "task-analyze" / "SKILL.md")
    for required in (
        "全部 `draft` 与 `todo`",
        "用户提示词",
        "根因",
        "需要用户提供的资源",
        "逐轮讨论",
        "必须在主仓默认分支执行",
        "只有用户明确同意后才能进入执行阶段",
        "讨论阶段不修改任何受版本控制的",
        "自动新建新需求或新 bug 的 `draft`",
        "--draft --kind entry|bug",
        "`revive`",
        "`promote`",
        "`park`",
        "`drop`",
        "`task.py edit`",
        "`task.py preflight <tid> --creation`",
        "不实施代码",
        "不修改生产代码",
        "默认不展开代码细节",
        "不涉及",
        "不内部调用其它 skill",
        "先在同一批晋升前置为 `todo`，再给下游写 `depends_on`",
        "--depends-remove",
        "--conflicts-remove",
        "禁止使用 `--changed` / `--all`",
        "写入前复核",
        "任一命令或校验失败立即停止且不提交",
        "若用户只要分析、评估或讨论",
        "暂缓",
        "排除出本轮变更",
        "产品方案",
        "技术方案",
    ):
        assert required in skill, required
    assert "默认不分析 `parked`" in skill
    assert "不直接改状态字段" in skill
    assert "任务规划 commit" in skill
    assert "不 push" in skill
    assert "md_format.py --changed" not in skill
    assert "标记待决" not in skill
    assert "补齐契约与依赖后" not in skill
    assert "补齐契约与依赖" not in skill

    todo_create = _text(SKILLS / "task-todo-create" / "SKILL.md")
    assert "唯一 todo 正式立项" not in todo_create
    assert "指定需求或草稿批次" in todo_create and "task-analyze" in todo_create
    assert "`.repo_template/docs/architecture.md`「Review 与验证」" in todo_create
    draft_create = _text(SKILLS / "task-draft-create" / "SKILL.md")
    assert "task-analyze" in draft_create and "共享规则来源" in draft_create
    architecture = _text(DOCS / "architecture.md")
    assert "创建或晋升 `todo` 时按风险确定 `review_level`" in architecture
    assert "硬前置仍为 `draft`/`parked` 时" in architecture


def test_private_local_dir_is_declared_and_ignored():
    """local/ 是用户私有不入库目录，目录随模板存在，与项目运行数据 data/ 分离。"""
    local_row = _agents_row("|`local/`|")
    assert "不入库" in local_row and "不清理" in local_row and ".worktreeinclude" in local_row
    assert "不放需长期保留的文件" in _agents_row("|`artifacts/` `data/` `.scratch/`|")
    lines = _text(PRODUCT / ".gitignore").splitlines()
    assert "/local/*" in lines and "!/local/.gitkeep" in lines


def test_local_dir_is_present_but_contents_ignored():
    """目录必须随模板存在；用户放入的内容不入库，占位文件除外。"""
    assert (PRODUCT / "local/.gitkeep").is_file()
    with tempfile.TemporaryDirectory(prefix="local_ignore_") as directory:
        root = Path(directory)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / ".gitignore").write_text(_text(PRODUCT / ".gitignore"), encoding="utf-8")
        (root / "local").mkdir()
        (root / "local/.gitkeep").write_bytes((PRODUCT / "local/.gitkeep").read_bytes())
        (root / "local/notes.txt").write_text("private\n", encoding="utf-8")

        def ignored(rel):
            return subprocess.run(
                ["git", "-C", str(root), "-c", "core.excludesFile=/dev/null",
                 "check-ignore", "--no-index", "-q", "--", rel],
                capture_output=True, text=True,
            ).returncode == 0

        assert not ignored("local/.gitkeep")
        assert ignored("local/notes.txt")


def test_evidence_commit_removed_and_amend_only_in_recovery_repair_section():
    """D01：分发文本不含证据 commit；amend 只在 recovery 的 review 修复一节。"""
    paths = [PRODUCT / "AGENTS.md", *DOCS.glob("*.md"), *SKILLS.glob("*/SKILL.md")]
    assert [str(path) for path in paths if "证据 commit" in _text(path)] == []
    assert [str(path) for path in paths if "amend" in _text(path)] == [str(DOCS / "recovery.md")]
    recovery = _text(DOCS / "recovery.md")
    head, rest = recovery.split("## review 门禁失败后的修复", 1)
    section, tail = rest.split("\n## ", 1)
    assert "amend" not in head and "amend" not in tail
    assert "amend" in section
    assert "handoff.json" in section and "后继分支" in section
    architecture = _text(DOCS / "architecture.md")
    merge_section = architecture.split("## 合并", 1)[1].split("\n## ", 1)[0]
    assert "integrate {tid}" in merge_section
    assert "原位" in architecture
