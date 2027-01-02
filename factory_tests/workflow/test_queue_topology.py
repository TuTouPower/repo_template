from factory_paths import FACTORY_ROOT
"""E1：plan --serial 按队列内关系分链，给出每个成员的 chain 与 base（real-git）。"""

import json

from test_dispatch_integration import git_repo, _git, _task_cli
from repo_persistence.markdown import parse_front_matter, write_front_matter


def _relate(repo, tid, **values):
    """改 front matter 关系字段并提交，使 start 从含关系的 HEAD 创建 worktree。"""
    path = next((repo / "docs/tasks").glob(f"{tid}_*/progress.md"))
    frontmatter, body = parse_front_matter(path)
    frontmatter.update(values)
    write_front_matter(path, frontmatter, body)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"graph: {tid}")


def _plan_json(repo, *tids):
    result = _task_cli(repo, "plan", "--serial", "--json", *tids)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _rows(plan):
    return {
        row["taskId"]: (row["chain"], row["base"]["tid"], row["base"]["branch"])
        for row in plan["members"]
    }


# --------------------------------------------------------------------------
# E1：plan --serial 的 base / chain
# --------------------------------------------------------------------------


def test_plan_serial_json_gives_chain_and_base_and_keeps_existing_fields(git_repo):
    # t0003 单向声明冲突 t0001；t0002 与二者无关
    _relate(git_repo, "t0003", conflicts_with="t0001")
    plan = _plan_json(git_repo)

    assert plan["mode"] == "serial"
    assert [chain["taskIds"] for chain in plan["chains"]] == [["t0001", "t0002", "t0003"]]
    assert {"deferred", "unassigned", "crossings", "unlocks", "titles", "summary", "project"} <= set(plan)
    assert _rows(plan) == {
        "t0001": (1, None, "main"),
        "t0002": (2, None, "main"),
        "t0003": (1, "t0001", "t0001_alpha"),
    }
    assert plan["queue_chains"] == [
        {"chain": 1, "taskIds": ["t0001", "t0003"], "tail": "t0003"},
        {"chain": 2, "taskIds": ["t0002"], "tail": "t0002"},
    ]


def test_plan_serial_depends_on_and_two_earlier_relations_form_one_chain(git_repo):
    # t0003 依赖 t0001、与 t0002 冲突：t0001/t0002 互无关系，三者仍归一条链
    _relate(git_repo, "t0003", depends_on="t0001", conflicts_with="t0002")
    plan = _plan_json(git_repo)

    assert _rows(plan) == {
        "t0001": (1, None, "main"),
        "t0002": (1, "t0001", "t0001_alpha"),
        "t0003": (1, "t0002", "t0002_beta"),
    }
    assert [chain["tail"] for chain in plan["queue_chains"]] == ["t0003"]


def test_plan_serial_explicit_queue_keeps_order_and_recomputes_groups(git_repo):
    _relate(git_repo, "t0002", conflicts_with="t0001,t0003")
    # 队列外 t0002 不连边：只剩 t0001/t0003 无关，各自从主干起步
    plan = _plan_json(git_repo, "t0003", "t0001")
    assert [chain["taskIds"] for chain in plan["chains"]] == [["t0003", "t0001"]]
    assert _rows(plan) == {
        "t0003": (1, None, "main"),
        "t0001": (2, None, "main"),
    }
    # 含 t0002 时三者经 t0002 归一条链，base 按给定顺序紧邻前一成员
    plan = _plan_json(git_repo, "t0003", "t0002", "t0001")
    assert _rows(plan) == {
        "t0003": (1, None, "main"),
        "t0002": (1, "t0003", "t0003_gamma"),
        "t0001": (1, "t0002", "t0002_beta"),
    }


def test_plan_serial_explicit_queue_rejects_bad_queues(git_repo):
    _relate(git_repo, "t0002", depends_on="t0001")
    wrong_order = _task_cli(git_repo, "plan", "--serial", "t0002", "t0001")
    assert wrong_order.returncode != 0
    assert "invalid_queue" in wrong_order.stderr
    assert "t0001" in wrong_order.stderr and "t0002" in wrong_order.stderr

    unknown = _task_cli(git_repo, "plan", "--serial", "t0001", "t0009")
    assert unknown.returncode != 0 and "t0009" in unknown.stderr

    duplicate = _task_cli(git_repo, "plan", "--serial", "t0001", "t0001")
    assert duplicate.returncode != 0 and "重复" in duplicate.stderr

    without_serial = _task_cli(git_repo, "plan", "t0001")
    assert without_serial.returncode != 0 and "--serial" in without_serial.stderr


def test_plan_serial_text_lists_members_and_merge_commands(git_repo):
    _relate(git_repo, "t0002", depends_on="t0001")
    result = _task_cli(git_repo, "plan", "--serial")
    assert result.returncode == 0, result.stderr
    assert "[链1 base=main]" in result.stdout
    assert "[链1 base=t0001_alpha]" in result.stdout
    assert "[链2 base=main]" in result.stdout
    assert "integrate t0002" in result.stdout
    assert "integrate t0003" in result.stdout


def test_plan_batch_json_does_not_gain_queue_fields(git_repo):
    result = _task_cli(git_repo, "plan", "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert "members" not in payload and "queue_chains" not in payload


# --------------------------------------------------------------------------
# 文档契约：skill / architecture 与分链规则一致
# --------------------------------------------------------------------------


def test_task_todo_run_skill_and_architecture_describe_chain_grouping():
    product = FACTORY_ROOT / "repo" / ".repo_template"
    skill = (product / "skills" / "task-todo-run" / "SKILL.md").read_text(encoding="utf-8")
    assert "plan --serial --json" in skill
    assert "--base {base.branch}" in skill
    assert "只停当前链" in skill
    assert "integrate {tid}" in skill
    assert "merge 不在启动授权内" in skill
    assert "后继 task 以刚完成的前一分支为 `--base`" not in skill

    architecture = (product / "docs" / "architecture.md").read_text(encoding="utf-8")
    assert "串成线性分支" not in architecture
    assert "连通分量分链" in architecture
    assert "后继以紧邻前一成员分支为 `--base`" in architecture
