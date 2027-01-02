"""Structural contracts for skills, orchestration docs, and local/ignored assets."""

import json
import re
import subprocess
import tempfile
from pathlib import Path

from factory_paths import FACTORY_ROOT

PRODUCT = FACTORY_ROOT / "repo"
SKILLS = PRODUCT / ".repo_template" / "skills"
DOCS = PRODUCT / ".repo_template" / "docs"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _front_matter(path: Path) -> dict[str, str]:
    lines = _text(path).splitlines()
    assert lines and lines[0] == "---"
    result = {}
    for line in lines[1:]:
        if line == "---":
            break
        if ":" in line:
            key, value = line.split(":", 1)
            result[key.strip()] = value.strip()
    return result


def _agents_row(prefix: str) -> str:
    return next(line for line in _text(PRODUCT / "AGENTS.md").splitlines() if line.startswith(prefix))


def test_skill_files_have_consistent_front_matter_and_registry():
    registry = json.loads(_text(SKILLS / "registry.json"))
    skills = registry["skills"]
    assert set(skills) == {
        "repo-template-sync", "repo-template-sync-core", "task-analyze",
        "task-auto-run", "task-draft-create", "task-draft-run", "task-integrate",
        "task-todo-create", "task-todo-run", "task-work", "template-issue-report",
    }
    for name, entry in skills.items():
        path = SKILLS / name / "SKILL.md"
        assert path.is_file(), name
        fm = _front_matter(path)
        assert fm.get("name") == name
        assert fm.get("description")
        if entry["role"] == "internal":
            assert fm.get("user-invocable") == "false"
        if not entry["model_invocable"]:
            assert fm.get("disable-model-invocation") == "true"
        else:
            assert "disable-model-invocation" not in fm


def test_skills_declare_required_structural_layers():
    for name in ("task-auto-run", "task-draft-create", "task-draft-run",
                 "task-integrate", "task-todo-create", "task-todo-run",
                 "task-work", "task-analyze", "template-issue-report"):
        text = _text(SKILLS / name / "SKILL.md")
        assert any(line.startswith("## ") for line in text.splitlines()), name
    for name in ("task-draft-run", "task-integrate", "task-todo-run", "task-work"):
        assert "recovery" in _text(SKILLS / name / "SKILL.md"), name


def test_orchestration_commands_and_flags_stay_structural():
    todo_run = _text(SKILLS / "task-todo-run" / "SKILL.md")
    for token in ("run-begin", "--owner-id", "run-close", "--result", "recovery"):
        assert token in todo_run, token

    work = _text(SKILLS / "task-work" / "SKILL.md")
    for token in ("task.py finish", "--message-file", "handoff.json", "review_scope", "AC-NNNN"):
        assert token in work, token
    assert "ac_evidence" not in work

    integrate = _text(SKILLS / "task-integrate" / "SKILL.md")
    assert "task.py integrate {tid}" in integrate
    assert "--attempt" not in integrate and "--execution-id" not in integrate

    draft_run = _text(SKILLS / "task-draft-run" / "SKILL.md")
    assert "finish --direct" in draft_run

    todo_create = _text(SKILLS / "task-todo-create" / "SKILL.md")
    for token in ("task.py preflight", "--depends-on", "--conflicts-with", "task-analyze"):
        assert token in todo_create, token

    analyze = _text(SKILLS / "task-analyze" / "SKILL.md")
    for token in (
        "task.py list --json", "task.py preflight <tid> --creation",
        "task.py plan", "md_format.py", "--depends-remove", "--conflicts-remove",
        "revive", "promote", "park", "drop",
    ):
        assert token in analyze, token
    assert "md_format.py --changed" not in analyze


def test_docs_have_structural_anchors_and_no_legacy_package_paths():
    required = {
        "architecture.md": ("## 执行拓扑与六态分离", "## 合并", "## 写域", "## 实体协议"),
        "recovery.md": ("## recovery 命名空间与恢复指令", "## finish 回滚语义", "## review 门禁失败后的修复"),
        "usage.md": ("## 工具链路径与写权", "## skill 调用", "## 支持边界"),
        "sync.md": ("## AGENTS.md 同步分区协议", "## apply 内置迁移", "## 旧布局 state 迁移"),
    }
    for filename, headings in required.items():
        text = _text(DOCS / filename)
        for heading in headings:
            assert heading in text, (filename, heading)

    legacy = re.compile(r"\b(repo_task|template_sync)\b")
    paths = [PRODUCT / "AGENTS.md", PRODUCT / "README.md", *DOCS.glob("*.md"), *SKILLS.glob("*/SKILL.md")]
    for path in paths:
        text = _text(path)
        assert legacy.search(text) is None, str(path)
        assert "`repo-cleanup`" not in text, str(path)


def test_task_work_review_section_withdraws_all_ac_ticks_after_fail():
    skill = _text(SKILLS / "task-work" / "SKILL.md")
    assert "先把 `task.md` 全部 `AC-NNNN` 撤回为 `- [ ]`" in skill
    assert "执行端靶向测试与实景黑盒" in skill or "重跑靶向测试与实景黑盒，逐条重新打勾" in skill
    assert "不改交付内容的 INCOMPLETE 不撤回" in skill
    assert "PASS + minor 收敛铁律" in skill


def test_evidence_commit_is_removed_from_distributed_docs():
    paths = [PRODUCT / "AGENTS.md", *DOCS.glob("*.md"), *SKILLS.glob("*/SKILL.md")]
    assert [str(path) for path in paths if "证据 commit" in _text(path)] == []


def test_agents_md_sections_and_rows_are_structural():
    agents = _text(PRODUCT / "AGENTS.md")
    assert "## 目录与读写规则" in agents and "## 开发原则" in agents
    tasks_row = _agents_row("|`docs/tasks/tNNNN_{slug}/`|")
    assert "原位" in tasks_row and "archive/" in tasks_row
    assert "docs/archive/tasks" not in tasks_row
    assert "不入库" in _agents_row("|`local/`|")
    assert ".worktreeinclude" in _agents_row("|`local/`|")
    assert (PRODUCT / "local/.gitkeep").is_file()
    assert not (PRODUCT / "docs/pending").exists()


def test_recovery_is_the_only_amend_runbook_section():
    paths = [PRODUCT / "AGENTS.md", *DOCS.glob("*.md"), *SKILLS.glob("*/SKILL.md")]
    assert [str(path) for path in paths if "amend" in _text(path)] == [str(DOCS / "recovery.md")]
    recovery = _text(DOCS / "recovery.md")
    head, rest = recovery.split("## review 门禁失败后的修复", 1)
    section, tail = rest.split("\n## ", 1)
    assert "amend" not in head and "amend" not in tail
    assert "amend" in section and "handoff.json" in section and "后继分支" in section


def test_local_dir_is_present_but_contents_ignored():
    assert (PRODUCT / "local/.gitkeep").is_file()
    with tempfile.TemporaryDirectory(prefix="local_ignore_") as directory:
        root = Path(directory)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / ".gitignore").write_text(_text(PRODUCT / ".gitignore"), encoding="utf-8")
        (root / "local").mkdir()
        (root / "local/.gitkeep").write_bytes((PRODUCT / "local/.gitkeep").read_bytes())
        (root / "local/notes.txt").write_text("private\n", encoding="utf-8")

        def ignored(rel: str) -> bool:
            return subprocess.run(
                ["git", "-C", str(root), "-c", "core.excludesFile=/dev/null",
                 "check-ignore", "--no-index", "-q", "--", rel],
                capture_output=True, text=True,
            ).returncode == 0

        assert not ignored("local/.gitkeep")
        assert ignored("local/notes.txt")
