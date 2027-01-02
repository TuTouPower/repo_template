"""repo_services.plan.compute_batch_plan 行为级回归（批计划算法唯一权威）。"""

import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import repo_persistence.context as ctx  # noqa: E402
from repo_services.plan import (  # noqa: E402
    compute_batch_plan,
    compute_queue_topology,
    compute_serial_plan,
    format_plan_text,
    group_queue,
)

pytestmark = pytest.mark.contract


def node(tid, category, title=None):
    return {
        "id": tid,
        "title": title or tid,
        "category": category,
        "status": "active" if category == "active" else "todo",
        "depends_on": [],
        "conflicts_with": [],
    }


def dep(src, dst):
    return {"type": "dep", "from": src, "to": dst}


def conflict(a, b):
    return {"type": "conflict", "from": a, "to": b}


def plan_of(nodes, edges):
    plan = compute_batch_plan({"nodes": nodes, "edges": edges})
    return {
        "chains": [c["taskIds"] for c in plan["chains"]],
        "unassigned": sorted(plan["unassigned"]),
        "deferred": sorted(d["taskId"] for d in plan["deferred"]),
    }


def test_greedy_deferral_keeps_conflict_free_candidates():
    """P3-1：冲突 1-2、1-3、2-4、3-5 时 1/4/5 可并行，不得只推荐 4/5。"""
    nodes = [node(f"t{i:04d}", "runnable") for i in range(1, 6)]
    edges = [
        conflict("t0001", "t0002"),
        conflict("t0001", "t0003"),
        conflict("t0002", "t0004"),
        conflict("t0003", "t0005"),
    ]
    result = plan_of(nodes, edges)
    heads = [chain[0] for chain in result["chains"]]
    assert "t0001" in heads, result
    assert sorted(heads) == ["t0001", "t0004", "t0005"]
    assert result["deferred"] == ["t0002", "t0003"]


def test_blocked_conflict_not_chain_head():
    assert plan_of(
        [
            node("t0001", "blocked_deps"),
            node("t0002", "blocked_conflict"),
            node("t0003", "todo"),
        ],
        [dep("t0003", "t0001"), conflict("t0001", "t0002")],
    ) == {"chains": [], "unassigned": ["t0001", "t0002", "t0003"], "deferred": []}






def test_successor_conflicting_with_active_not_in_chain():
    assert plan_of(
        [
            node("t0001", "runnable"),
            node("t0002", "todo"),
            node("t0003", "active"),
        ],
        [dep("t0001", "t0002"), conflict("t0002", "t0003")],
    ) == {"chains": [["t0001"], ["t0003"]], "unassigned": ["t0002"], "deferred": []}


def test_in_chain_conflict_serialized():
    assert plan_of(
        [node("t0001", "runnable"), node("t0002", "todo")],
        [dep("t0001", "t0002"), conflict("t0001", "t0002")],
    ) == {"chains": [["t0001", "t0002"]], "unassigned": [], "deferred": []}


def test_successor_conflicting_other_head_not_in_chain():
    assert plan_of(
        [
            node("t0001", "runnable"),
            node("t0002", "todo"),
            node("t0003", "runnable"),
        ],
        [dep("t0001", "t0002"), conflict("t0002", "t0003")],
    ) == {"chains": [["t0001"], ["t0003"]], "unassigned": ["t0002"], "deferred": []}


def test_healthy_dependency_chain_full():
    assert plan_of(
        [
            node("t0001", "runnable"),
            node("t0002", "blocked_deps"),
            node("t0003", "blocked_deps"),
        ],
        [dep("t0001", "t0002"), dep("t0002", "t0003")],
    ) == {"chains": [["t0001", "t0002", "t0003"]], "unassigned": [], "deferred": []}


def test_join_point_stops_parallel_chains():
    """两条链在汇流点前停；汇流点进 unassigned，重算后可成新链首。"""
    nodes = [
        node("t0023", "runnable", title="a1"),
        node("t0024", "blocked_deps", title="a2"),
        node("t0025", "runnable", title="b1"),
        node("t0026", "blocked_deps", title="b2"),
        node("t0028", "blocked_deps", title="join"),
    ]
    edges = [
        dep("t0023", "t0024"),
        dep("t0025", "t0026"),
        dep("t0024", "t0028"),
        dep("t0026", "t0028"),
    ]
    first = plan_of(nodes, edges)
    assert first["chains"] == [["t0023", "t0024"], ["t0025", "t0026"]]
    assert "t0028" in first["unassigned"]

    # 模拟链 A/B 完成：t0024/t0026 变 done 后不在未完成子图；t0028 变 runnable
    after = plan_of(
        [node("t0028", "runnable", title="join")],
        [],
    )
    assert after["chains"] == [["t0028"]]


def test_format_includes_titles_and_copy_mode():
    data = {
        "nodes": [
            node("t0001", "runnable", title="扣减 owner"),
            node("t0002", "blocked_deps", title="复用 owner"),
        ],
        "edges": [dep("t0001", "t0002")],
    }
    plan = compute_batch_plan(data)
    plan["titles"] = {"t0001": "扣减 owner", "t0002": "复用 owner"}
    plan["mode"] = "batch"
    plan["unlocks"] = []
    text = format_plan_text(plan)
    assert "扣减 owner" in text
    assert "/task-todo-run t0001 -> t0002" in text
    assert plan["chains"][0].get("head_kind") == "start"
    copy = format_plan_text(plan, copy_only=True)
    assert copy.strip() == "/task-todo-run t0001 -> t0002"
    assert "扣减" not in copy


def test_serial_orders_by_deps_and_conflict_tid():
    data = {
        "nodes": [
            node("t0001", "runnable", title="a"),
            node("t0002", "runnable", title="b"),
            node("t0003", "blocked_deps", title="c"),
        ],
        "edges": [dep("t0001", "t0003"), conflict("t0001", "t0002")],
    }
    plan = compute_serial_plan(data)
    assert plan["chains"][0]["taskIds"] == ["t0001", "t0002", "t0003"]


def test_active_head_kind_continue_and_copy_annotation():
    data = {
        "nodes": [
            node("t0001", "active", title="进行中"),
            node("t0002", "blocked_deps", title="后继"),
        ],
        "edges": [dep("t0001", "t0002")],
    }
    plan = compute_batch_plan(data)
    assert plan["chains"][0]["taskIds"] == ["t0001", "t0002"]
    assert plan["chains"][0]["head_kind"] == "continue"
    plan["titles"] = {"t0001": "进行中", "t0002": "后继"}
    plan["mode"] = "batch"
    plan["unlocks"] = []
    text = format_plan_text(plan)
    assert "[接续]" in text
    copy = format_plan_text(plan, copy_only=True)
    assert "/task-todo-run t0001 -> t0002" in copy
    assert "接续 active" in copy


def test_unlock_rows_and_stop_reason_for_join():
    from repo_services.plan import _unlock_rows

    nodes = [
        node("t0023", "runnable", title="a1"),
        node("t0024", "blocked_deps", title="a2"),
        node("t0025", "runnable", title="b1"),
        node("t0026", "blocked_deps", title="b2"),
        node("t0028", "blocked_deps", title="join"),
    ]
    edges = [
        dep("t0023", "t0024"),
        dep("t0025", "t0026"),
        dep("t0024", "t0028"),
        dep("t0026", "t0028"),
    ]
    data = {"nodes": nodes, "edges": edges}
    plan = compute_batch_plan(data)
    assert "汇合点 t0028" in (plan["chains"][0].get("stop_reason") or "")
    assert "汇合点 t0028" in (plan["chains"][1].get("stop_reason") or "")
    unlocks = _unlock_rows(plan, data)
    by_id = {row["taskId"]: row for row in unlocks}
    assert "t0028" in by_id
    assert set(by_id["t0028"]["requires"]) == {"t0024", "t0026"}
    assert by_id["t0028"]["join"] is True
    assert any("链" in d for d in by_id["t0028"]["requires_desc"])
    plan["titles"] = {n["id"]: n["title"] for n in nodes}
    plan["unlocks"] = unlocks
    plan["mode"] = "batch"
    text = format_plan_text(plan)
    assert "全部完成 → t0028 可开（汇流）" in text
    assert "integrate" in text
    assert "integrate-chain" not in text


def test_serial_copy_single_line():
    data = {
        "nodes": [
            node("t0001", "runnable", title="a"),
            node("t0002", "blocked_deps", title="b"),
        ],
        "edges": [dep("t0001", "t0002")],
    }
    plan = compute_serial_plan(data)
    plan["titles"] = {"t0001": "a", "t0002": "b"}
    copy = format_plan_text(plan, copy_only=True)
    assert copy.strip() == "/task-todo-run t0001 -> t0002"


def test_serial_conflict_sort_tolerates_non_tid_keys():
    """冲突边排序统一走 _tid_key，非规范 id 不 raise。"""
    data = {
        "nodes": [
            {**node("t0001", "runnable"), "id": "t0001"},
            {
                "id": "weird",
                "title": "w",
                "category": "runnable",
                "status": "todo",
                "depends_on": [],
                "conflicts_with": [],
            },
        ],
        "edges": [conflict("t0001", "weird")],
    }
    plan = compute_serial_plan(data)
    assert set(plan["chains"][0]["taskIds"]) == {"t0001", "weird"}


def test_plan_dependency_with_reverse_conflict_satisfies_hard_dependency():
    """验证较小编号 task 硬依赖较大会话且登记反向冲突时，硬依赖始终在前（Issue #33）。"""
    # t0001 depends on t0002, t0001 conflicts with t0002
    data = {
        "nodes": [
            node("t0001", "blocked_deps", title="dependent"),
            node("t0002", "runnable", title="dependency"),
        ],
        "edges": [
            dep("t0002", "t0001"),
            conflict("t0001", "t0002"),
        ],
    }
    plan = compute_serial_plan(data)
    tasks = plan["chains"][0]["taskIds"]
    assert tasks.index("t0002") < tasks.index("t0001")



# --- E1：队列按关系分链，每链内以紧邻前一成员为 base --------------------------


def topology(queue, edges):
    return compute_queue_topology(
        queue,
        edges,
        default_branch="main",
        branch_of=lambda tid: f"{tid}_slug",
    )


def bases_of(result):
    return {
        row["taskId"]: (row["chain"], row["base"]["tid"], row["base"]["branch"])
        for row in result["members"]
    }


def test_unrelated_members_each_start_from_default_branch():
    result = topology(["t0001", "t0002", "t0003"], [])
    assert bases_of(result) == {
        "t0001": (1, None, "main"),
        "t0002": (2, None, "main"),
        "t0003": (3, None, "main"),
    }
    assert [c["taskIds"] for c in result["queue_chains"]] == [["t0001"], ["t0002"], ["t0003"]]
    assert [c["tail"] for c in result["queue_chains"]] == ["t0001", "t0002", "t0003"]


def test_depends_on_puts_members_in_one_chain_with_previous_as_base():
    result = topology(["t0001", "t0002", "t0003"], [dep("t0001", "t0002"), dep("t0002", "t0003")])
    assert bases_of(result) == {
        "t0001": (1, None, "main"),
        "t0002": (1, "t0001", "t0001_slug"),
        "t0003": (1, "t0002", "t0002_slug"),
    }
    assert result["queue_chains"] == [
        {"chain": 1, "taskIds": ["t0001", "t0002", "t0003"], "tail": "t0003"},
    ]


@pytest.mark.parametrize("edge", [conflict("t0001", "t0002"), conflict("t0002", "t0001")])
def test_one_sided_conflicts_with_chains_members_in_either_direction(edge):
    result = topology(["t0001", "t0002"], [edge])
    assert bases_of(result) == {
        "t0001": (1, None, "main"),
        "t0002": (1, "t0001", "t0001_slug"),
    }


def test_member_related_to_two_earlier_members_merges_them_into_one_chain():
    """t0003 同时依赖 t0001、与 t0002 冲突：t0001/t0002 互无关系，三者仍成一条链。"""
    result = topology(
        ["t0001", "t0002", "t0003"],
        [dep("t0001", "t0003"), conflict("t0003", "t0002")],
    )
    assert bases_of(result) == {
        "t0001": (1, None, "main"),
        "t0002": (1, "t0001", "t0001_slug"),
        "t0003": (1, "t0002", "t0002_slug"),
    }


def test_interleaved_queue_splits_chains_and_keeps_queue_order_inside_each():
    result = topology(
        ["t0001", "t0002", "t0003", "t0004"],
        [dep("t0001", "t0003"), conflict("t0002", "t0004")],
    )
    assert bases_of(result) == {
        "t0001": (1, None, "main"),
        "t0002": (2, None, "main"),
        "t0003": (1, "t0001", "t0001_slug"),
        "t0004": (2, "t0002", "t0002_slug"),
    }
    assert [(c["chain"], c["taskIds"], c["tail"]) for c in result["queue_chains"]] == [
        (1, ["t0001", "t0003"], "t0003"),
        (2, ["t0002", "t0004"], "t0004"),
    ]
    assert group_queue(
        ["t0001", "t0002", "t0003", "t0004"],
        [dep("t0001", "t0003"), conflict("t0002", "t0004")],
    ) == [["t0001", "t0003"], ["t0002", "t0004"]]


def test_relations_to_members_outside_queue_do_not_link_chains():
    """只看队列内成员：经队列外 t0009 间接关联的 t0001/t0003 仍相互独立。"""
    result = topology(
        ["t0001", "t0003"],
        [dep("t0001", "t0009"), conflict("t0003", "t0009")],
    )
    assert bases_of(result) == {
        "t0001": (1, None, "main"),
        "t0003": (2, None, "main"),
    }


def test_queue_with_dependency_after_dependent_is_rejected():
    with pytest.raises(ctx.TaskDataError, match="t0002.*t0001"):
        topology(["t0001", "t0002"], [dep("t0002", "t0001")])
    # 非相邻、非首尾也一样：依赖 t0001 排在依赖者 t0003 之后
    with pytest.raises(ctx.TaskDataError, match="t0001.*t0003"):
        topology(["t0003", "t0002", "t0001"], [dep("t0001", "t0003")])


def test_explicit_queue_keeps_given_order_and_rejects_unlisted_members():
    data = {
        "nodes": [
            node("t0001", "runnable"),
            node("t0002", "runnable"),
            node("t0003", "blocked_deps"),
            node("t0004", "done"),
        ],
        "edges": [dep("t0001", "t0003")],
    }
    plan = compute_serial_plan(data, queue=["t0002", "t0001", "t0003"])
    assert plan["chains"][0]["taskIds"] == ["t0002", "t0001", "t0003"]
    with pytest.raises(ctx.TaskDataError, match="t0004"):
        compute_serial_plan(data, queue=["t0001", "t0004"])
    with pytest.raises(ctx.TaskDataError, match="t0009"):
        compute_serial_plan(data, queue=["t0009"])
    with pytest.raises(ctx.TaskDataError, match="重复"):
        compute_serial_plan(data, queue=["t0001", "t0001"])


def test_serial_text_shows_chain_and_base_per_member_and_merge_commands():
    data = {
        "nodes": [
            node("t0001", "runnable", title="a"),
            node("t0002", "runnable", title="b"),
            node("t0003", "blocked_deps", title="c"),
        ],
        "edges": [dep("t0001", "t0003")],
    }
    plan = compute_serial_plan(data)
    plan.update(topology(plan["chains"][0]["taskIds"], data["edges"]))
    plan["titles"] = {"t0001": "a", "t0002": "b", "t0003": "c"}
    text = format_plan_text(plan)
    assert "t0001  a  [链1 base=main]" in text
    assert "t0002  b  [链2 base=main]" in text
    assert "t0003  c  [链1 base=t0001_slug]" in text
    assert "integrate t0003" in text
    assert "integrate t0002" in text
    assert "integrate-chain" not in text
    # 复制模式仍是单行队列
    assert format_plan_text(plan, copy_only=True).strip() == "/task-todo-run t0001 -> t0002 -> t0003"


def test_compute_schedule_excludes_draft_and_parked(tmp_path, monkeypatch):
    from repo_services import scheduling as scheduling
    from repo_services.plan import classify_node

    repo = ctx.RepoContext.for_root(tmp_path)
    monkeypatch.setattr(scheduling, "require_primary_worktree", lambda **kw: None)
    tasks = {
        "t0001": {"tid": "t0001", "status": "todo", "depends_on": "", "conflicts_with": ""},
        "t0002": {"tid": "t0002", "status": "draft", "depends_on": "", "conflicts_with": ""},
        "t0003": {"tid": "t0003", "status": "parked", "depends_on": "", "conflicts_with": ""},
    }
    sched = scheduling.compute_schedule(tasks, repo=repo)
    assert sched["ready"] == ["t0001"]
    assert sched["selected"] == ["t0001"]
    assert sched["waiting_deps"] == []
    assert sched["blocked_conflicts"] == []
    assert classify_node("t0002", tasks, sched) == "draft"
    assert classify_node("t0003", tasks, sched) == "parked"


@pytest.mark.parametrize(
    ("tasks", "pattern"),
    [
        (
            {"t0001": {"tid": "t0001", "status": "draft", "depends_on": "t0002", "conflicts_with": ""},
             "t0002": {"tid": "t0002", "status": "todo", "depends_on": "", "conflicts_with": ""}},
            r"invalid_graph: status=draft 的 t0001 不允许声明 depends_on 或 conflicts_with",
        ),
        (
            {"t0001": {"tid": "t0001", "status": "parked", "depends_on": "", "conflicts_with": "t0002"},
             "t0002": {"tid": "t0002", "status": "todo", "depends_on": "", "conflicts_with": ""}},
            r"invalid_graph: status=parked 的 t0001 不允许声明 depends_on 或 conflicts_with",
        ),
        (
            {"t0001": {"tid": "t0001", "status": "todo", "depends_on": "t0002", "conflicts_with": ""},
             "t0002": {"tid": "t0002", "status": "draft", "depends_on": "", "conflicts_with": ""}},
            r"invalid_graph: t0001\.depends_on 引用未排期（draft/parked）task t0002",
        ),
        (
            {"t0001": {"tid": "t0001", "status": "todo", "depends_on": "", "conflicts_with": "t0003"},
             "t0003": {"tid": "t0003", "status": "parked", "depends_on": "", "conflicts_with": ""}},
            r"invalid_graph: t0001\.conflicts_with 引用未排期（draft/parked）task t0003",
        ),
    ],
)
def test_compute_schedule_rejects_unscheduled_edges(tmp_path, monkeypatch, tasks, pattern):
    from repo_services import scheduling as scheduling

    repo = ctx.RepoContext.for_root(tmp_path)
    monkeypatch.setattr(scheduling, "require_primary_worktree", lambda **kw: None)
    with pytest.raises(ctx.TaskDataError, match=pattern):
        scheduling.compute_schedule(tasks, repo=repo)
