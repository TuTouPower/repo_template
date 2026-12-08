"""本波并发链规划：确定性、只读、不落盘。

算法权威在本模块 compute_batch_plan（CLI plan 与 view --serve 看板共用）。
链首 = active/runnable（runnable = compute_schedule 的 selected），冲突裁决
最大化并行链数，向下游延伸直至汇流点或冲突边界。状态变化后重新调用即得下一批。
看板 JS 只做展示，不复刻本算法。

串行队列（plan --serial）另按队列内关系分链：group_queue / compute_queue_topology
是 base 选择的唯一权威，plan 输出与 goal-check 共用。
"""

import json
import sys
from typing import Any, Callable

import repo_task.context as ctx

from .documents import tid_sort_key_or_zero
from .git_ops import default_branch as resolve_default_branch
from .scheduling import compute_schedule

CHAIN_COLORS = [
    "#0284C7", "#7C3AED", "#D97706", "#059669", "#DB2777",
    "#4F46E5", "#0D9488", "#EA580C", "#65A30D", "#9333EA",
]
CHAIN_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
UNFINISHED = frozenset({
    "active", "runnable", "blocked_deps", "blocked_conflict", "todo",
})
CATEGORIES = (
    "active",
    "runnable",
    "blocked_deps",
    "blocked_conflict",
    "todo",
    "draft",
    "parked",
    "done",
    "dropped",
)


def is_unfinished(category: str | None) -> bool:
    return category in UNFINISHED


def chain_name(index: int) -> str:
    if index < len(CHAIN_LETTERS):
        return f"链 {CHAIN_LETTERS[index]}"
    return f"链 {index + 1}"


def chain_letter(name: str) -> str:
    return str(name).replace("链 ", "", 1)


def chain_of_map(chains: list[dict]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for chain in chains:
        for tid in chain["taskIds"]:
            mapping[tid] = chain["id"]
    return mapping


def chain_text(chain: dict) -> str:
    return f"{chain_letter(chain['name'])}: {' '.join(chain['taskIds'])}"


def _task_run_line(task_ids: list[str]) -> str:
    return "/task-todo-run " + " -> ".join(task_ids)


def _chain_head_kind(data: dict, head_tid: str) -> str:
    """链首语义：active=接续运行中；runnable=新启动。"""
    for node in data.get("nodes") or []:
        if node["id"] == head_tid:
            if node.get("category") == "active":
                return "continue"
            return "start"
    return "start"


def classify_node(
    tid: str,
    tasks: dict,
    schedule: dict,
    *,
    waiting_tids: set[str] | None = None,
    blocked_tids: set[str] | None = None,
) -> str:
    """节点分类：与 view_server 看板同源。"""
    task = tasks.get(tid)
    if not task:
        return "todo"
    status = task["status"]
    if status in ctx.UNSCHEDULED_STATUSES:
        return status
    if status == "active":
        return "active"
    if status in ctx.TERMINAL_STATUSES:
        return "done" if status == "done" else "dropped"
    if tid in schedule["selected"]:
        return "runnable"
    if waiting_tids is None:
        waiting_tids = {row[1] for row in schedule["waiting_deps"]}
    if tid in waiting_tids:
        return "blocked_deps"
    if blocked_tids is None:
        blocked_tids = {row[0] for row in schedule["blocked_conflicts"]}
    if tid in blocked_tids:
        return "blocked_conflict"
    return "todo"


def build_board_model(schedule: dict | None = None, *, repo) -> dict:
    """调度图 → 看板/plan 共用模型（nodes + edges + summary）。"""
    schedule = schedule if schedule is not None else compute_schedule(repo=repo)
    tasks = schedule["tasks"]
    waiting_tids = {row[1] for row in schedule["waiting_deps"]}
    blocked_tids = {row[0] for row in schedule["blocked_conflicts"]}
    nodes = []
    for tid, task in tasks.items():
        nodes.append({
            "id": tid,
            "title": task.get("title") or tid,
            "kind": task.get("kind") or ctx.DEFAULT_TASK_KIND,
            "status": task["status"],
            "delivery_mode": task.get("delivery_mode") or "",
            "resolution": task.get("resolution") or "",
            "category": classify_node(
                tid, tasks, schedule,
                waiting_tids=waiting_tids, blocked_tids=blocked_tids,
            ),
            "depends_on": [
                item.strip()
                for item in str(task.get("depends_on", "")).split(",")
                if item.strip()
            ],
            "conflicts_with": [
                item.strip()
                for item in str(task.get("conflicts_with", "")).split(",")
                if item.strip()
            ],
        })
    edges: list[dict] = []
    seen: set = set()
    id_set = {node["id"] for node in nodes}
    for node in nodes:
        for dep in node["depends_on"]:
            key = ("dep", dep, node["id"])
            if key not in seen and dep in id_set:
                edges.append({"type": "dep", "from": dep, "to": node["id"]})
                seen.add(key)
        for peer in node["conflicts_with"]:
            key = ("conflict", tuple(sorted([node["id"], peer])))
            if key not in seen and peer in id_set:
                edges.append({"type": "conflict", "from": node["id"], "to": peer})
                seen.add(key)
    summary = {category: 0 for category in CATEGORIES}
    for node in nodes:
        summary[node["category"]] += 1
    return {
        "project": repo.name,
        "nodes": nodes,
        "edges": edges,
        "summary": summary,
    }


def compute_crossings(chains: list[dict], data: dict) -> list[dict]:
    chain_of = chain_of_map(chains)
    cat_of = {node["id"]: node["category"] for node in data["nodes"]}
    crossings = []
    for edge in data["edges"]:
        if edge.get("type") != "dep":
            continue
        to_id = edge["to"]
        to_cat = cat_of.get(to_id)
        if not to_cat or not is_unfinished(to_cat):
            continue
        from_chain = chain_of.get(edge["from"])
        if not from_chain:
            continue
        to_chain = chain_of.get(to_id)
        if to_chain == from_chain:
            continue
        crossings.append({
            "chainId": to_chain or "future",
            "nodeId": to_id,
            "dependsOnChainId": from_chain,
            "dependsOnNodeId": edge["from"],
        })
    crossings.sort(
        key=lambda item: (
            tid_sort_key_or_zero(item["dependsOnNodeId"]),
            tid_sort_key_or_zero(item["nodeId"]),
        )
    )
    return crossings


def _build_subgraph(data: dict) -> dict:
    id_set: set[str] = set()
    cat_of: dict[str, str] = {}
    for node in data["nodes"]:
        if is_unfinished(node["category"]):
            id_set.add(node["id"])
            cat_of[node["id"]] = node["category"]
    ids = sorted(id_set, key=tid_sort_key_or_zero)

    upstream: dict[str, list[str]] = {tid: [] for tid in ids}
    downstream: dict[str, list[str]] = {tid: [] for tid in ids}
    indegree: dict[str, int] = {tid: 0 for tid in ids}
    conflict_of: dict[str, list[str]] = {tid: [] for tid in ids}

    for edge in data["edges"]:
        if edge.get("type") == "dep":
            src, dst = edge["from"], edge["to"]
            if src not in id_set or dst not in id_set:
                continue
            downstream[src].append(dst)
            upstream[dst].append(src)
            indegree[dst] = indegree.get(dst, 0) + 1
        else:
            a, b = edge["from"], edge["to"]
            if a in id_set and b in id_set:
                if b not in conflict_of[a]:
                    conflict_of[a].append(b)
                if a not in conflict_of[b]:
                    conflict_of[b].append(a)

    for tid in ids:
        downstream[tid].sort(key=tid_sort_key_or_zero)
    return {
        "ids": ids,
        "id_set": id_set,
        "cat_of": cat_of,
        "upstream": upstream,
        "downstream": downstream,
        "indegree": indegree,
        "conflict_of": conflict_of,
    }


def chain_stop_info(chain: dict, plan: dict, data: dict) -> str:
    """链停止原因（人类可读）。"""
    task_ids = chain.get("taskIds") or []
    if not task_ids:
        return ""
    tail = task_ids[-1]
    cat_of = {node["id"]: node["category"] for node in data["nodes"]}
    chain_set = set(task_ids)
    chain_of = chain_of_map(plan["chains"])
    name_of = {c["id"]: c["name"] for c in plan["chains"]}
    deferred_set = {item["taskId"] for item in plan.get("deferred") or []}

    upstream: dict[str, list[str]] = {}
    for edge in data["edges"]:
        if edge.get("type") != "dep":
            continue
        upstream.setdefault(edge["to"], []).append(edge["from"])

    successors = [
        edge["to"]
        for edge in data["edges"]
        if edge.get("type") == "dep"
        and edge["from"] == tail
        and is_unfinished(cat_of.get(edge["to"]))
    ]
    if not successors:
        return "已到 DAG 末端"

    parts: list[str] = []
    for successor in successors:
        if successor in chain_set:
            continue
        if successor in deferred_set:
            parts.append(f"后继 {successor} 本轮冲突暂缓")
        elif successor in chain_of:
            parts.append(f"后继 {successor} 属于{name_of.get(chain_of[successor])}")
        else:
            others = [
                parent
                for parent in upstream.get(successor, [])
                if is_unfinished(cat_of.get(parent)) and parent not in chain_set
            ]
            if others:
                desc = "、".join(
                    f"{name_of[chain_of[parent]]}的 {parent}"
                    if parent in chain_of
                    else parent
                    for parent in others
                )
                parts.append(f"停在汇合点 {successor}(还需 {desc})")
            else:
                parts.append(f"{successor} 下批可跑")
    return ";".join(parts)


def compute_batch_plan(data: dict) -> dict:
    """计算当下可执行批次。

    返回 {chains, unassigned, deferred, crossings}；每条 chain 含 stop_reason。
    """
    sub = _build_subgraph(data)

    candidates = [
        tid for tid in sub["ids"]
        if sub["indegree"].get(tid, 0) == 0
        and sub["cat_of"].get(tid) in ("active", "runnable")
    ]
    active_heads = [tid for tid in candidates if sub["cat_of"].get(tid) == "active"]
    active_set = set(active_heads)
    rest = [tid for tid in candidates if tid not in active_set]

    deferred_list: list[dict] = []
    for tid in rest:
        partners = sorted(
            (peer for peer in sub["conflict_of"].get(tid, []) if peer in active_set),
            key=tid_sort_key_or_zero,
        )
        if partners:
            deferred_list.append({"taskId": tid, "partners": partners})
    deferred_set = {item["taskId"] for item in deferred_list}
    rest = [tid for tid in rest if tid not in deferred_set]

    while True:
        remaining = [tid for tid in rest if tid not in deferred_set]
        degree: dict[str, int] = {}
        max_deg = 0
        for tid in remaining:
            deg = sum(
                1 for peer in sub["conflict_of"].get(tid, []) if peer in remaining
            )
            degree[tid] = deg
            if deg > max_deg:
                max_deg = deg
        if max_deg == 0:
            break
        victims = sorted(
            (tid for tid in remaining if degree.get(tid, 0) == max_deg),
            key=tid_sort_key_or_zero,
        )
        victim = victims[0]
        partners = sorted(
            (peer for peer in sub["conflict_of"].get(victim, []) if peer in remaining),
            key=tid_sort_key_or_zero,
        )
        deferred_list.append({"taskId": victim, "partners": partners})
        deferred_set.add(victim)

    winners = [tid for tid in rest if tid not in deferred_set]
    # 贪心按最大冲突度剔除可能多剔除：与最终选中集（及 active）无冲突的候选
    # 应补回，避免无故暂缓本可并行的任务。
    winners_set = set(winners)
    restored: list[str] = []
    for tid in sorted(deferred_set, key=tid_sort_key_or_zero):
        peers = sub["conflict_of"].get(tid, [])
        if any(peer in winners_set or peer in active_set for peer in peers):
            continue
        winners.append(tid)
        winners_set.add(tid)
        restored.append(tid)
    restored_set = set(restored)
    deferred_set.difference_update(restored_set)
    deferred_list = [item for item in deferred_list if item["taskId"] not in restored_set]
    heads = sorted(active_heads + winners, key=tid_sort_key_or_zero)
    head_set = set(heads)
    assigned: set[str] = set()
    chains: list[dict] = []

    for head in heads:
        if head in assigned:
            continue
        task_ids = [head]
        chain_set = {head}
        assigned.add(head)

        while True:
            tail = task_ids[-1]
            is_crossing = any(
                y in sub["id_set"]
                and y not in chain_set
                and any(parent not in chain_set for parent in sub["upstream"].get(y, []))
                for y in sub["downstream"].get(tail, [])
            )
            if is_crossing:
                break
            cands = []
            for tid in sub["downstream"].get(tail, []):
                if tid in assigned:
                    continue
                if not all(parent in chain_set for parent in sub["upstream"].get(tid, [])):
                    continue
                conflicts = sub["conflict_of"].get(tid, [])
                blocked = False
                for peer in conflicts:
                    if peer in chain_set:
                        continue
                    if sub["cat_of"].get(peer) == "active":
                        blocked = True
                        break
                    if peer in assigned or peer in head_set:
                        blocked = True
                        break
                if blocked:
                    continue
                cands.append(tid)
            if not cands:
                break
            cands.sort(key=tid_sort_key_or_zero)
            nxt = cands[0]
            task_ids.append(nxt)
            chain_set.add(nxt)
            assigned.add(nxt)

        idx = len(chains)
        chains.append({
            "id": f"c{idx + 1}",
            "name": chain_name(idx),
            "color": CHAIN_COLORS[idx % len(CHAIN_COLORS)],
            "taskIds": task_ids,
            "head_kind": _chain_head_kind(data, head),
        })

    unassigned = [
        tid for tid in sub["ids"]
        if tid not in assigned and tid not in deferred_set
    ]
    head_set = set(heads)
    deferred = []
    for item in deferred_list:
        blocked_by = [
            peer for peer in item["partners"]
            if peer in head_set or peer in active_set
        ]
        shown = blocked_by if blocked_by else list(item["partners"])
        deferred.append({
            "taskId": item["taskId"],
            "blockedBy": shown,
            "reason": (
                f"与 {'、'.join(shown)} 冲突,本轮暂缓(优先让可并行的链最多)"
            ),
        })
    deferred.sort(key=lambda item: tid_sort_key_or_zero(item["taskId"]))

    plan = {
        "chains": chains,
        "unassigned": unassigned,
        "deferred": deferred,
        "crossings": compute_crossings(chains, data),
    }
    for chain in chains:
        chain["stop_reason"] = chain_stop_info(chain, plan, data)
    return plan


def group_queue(queue: list[str], edges: list[dict]) -> list[list[str]]:
    """队列内无向关系图的连通分量，每个分量即一条链。

    成员 A、B 间存在 depends_on（任一方向）或 conflicts_with（任一方声明）即连边，
    只看队列内成员，队列外的间接关联不连边。分量按首个成员的队列位置排序，
    分量内保持队列顺序。queue 内 tid 须唯一。
    """
    position = {tid: index for index, tid in enumerate(queue)}
    parent = {tid: tid for tid in queue}

    def find(tid: str) -> str:
        while parent[tid] != tid:
            parent[tid] = parent[parent[tid]]
            tid = parent[tid]
        return tid

    for edge in edges:
        left, right = edge["from"], edge["to"]
        if left in position and right in position:
            parent[find(left)] = find(right)
    groups: dict[str, list[str]] = {}
    for tid in queue:
        groups.setdefault(find(tid), []).append(tid)
    return list(groups.values())


def compute_queue_topology(
    queue: list[str],
    edges: list[dict],
    *,
    default_branch: str,
    branch_of: Callable[[str], str],
) -> dict:
    """按分链结果为每个成员选 base：链首用默认分支，其后用同链紧邻前一成员的分支。

    返回 {members, queue_chains}：members 按队列顺序给出 taskId / chain（1 起的分量编号）
    / base{tid, branch}；queue_chains 给出各链成员与链尾（合并阶段 integrate 的参数）。
    队列中依赖排在依赖者之后时拒绝。
    """
    position = {tid: index for index, tid in enumerate(queue)}
    for edge in edges:
        if edge.get("type") != "dep":
            continue
        src, dst = edge["from"], edge["to"]
        if src in position and dst in position and position[src] > position[dst]:
            raise ctx.TaskDataError(
                f"invalid_queue: 依赖 {src} 必须排在依赖者 {dst} 之前"
            )
    chains = group_queue(queue, edges)
    chain_no = {tid: no for no, task_ids in enumerate(chains, 1) for tid in task_ids}
    previous: dict[int, str] = {}
    members = []
    for tid in queue:
        no = chain_no[tid]
        base_tid = previous.get(no)
        members.append({
            "taskId": tid,
            "chain": no,
            "base": {
                "tid": base_tid,
                "branch": branch_of(base_tid) if base_tid else default_branch,
            },
        })
        previous[no] = tid
    return {
        "members": members,
        "queue_chains": [
            {"chain": no, "taskIds": task_ids, "tail": task_ids[-1]}
            for no, task_ids in enumerate(chains, 1)
        ],
    }


def compute_serial_plan(data: dict, queue: list[str] | None = None) -> dict:
    """全部未完成已排程/运行中 task 排成单链（依赖序 + 冲突对序号小者先）。

    给出 queue 时保持其顺序（显式 tid 队列），只校验成员均为可排队的未完成 task。
    """
    unfinished = [
        node for node in data["nodes"] if is_unfinished(node["category"])
    ]
    # 可进串行队列：active 或未完成 todo 类
    eligible = []
    for node in unfinished:
        cat = node["category"]
        if cat == "active":
            eligible.append(node["id"])
        elif cat in {"runnable", "blocked_deps", "blocked_conflict", "todo"}:
            eligible.append(node["id"])
    eligible_set = set(eligible)

    deps: dict[str, set[str]] = {tid: set() for tid in eligible}
    for edge in data["edges"]:
        if edge.get("type") != "dep":
            continue
        src, dst = edge["from"], edge["to"]
        if src in eligible_set and dst in eligible_set:
            deps[dst].add(src)

    # 串行已经满足冲突互斥；冲突提示不能添加反向硬依赖而制造环。

    ordered: list[str] = []
    if queue is not None:
        seen: set[str] = set()
        for tid in queue:
            if tid in seen:
                raise ctx.TaskDataError(f"invalid_queue: 队列重复 tid：{tid}")
            seen.add(tid)
            if tid not in eligible_set:
                raise ctx.TaskDataError(
                    f"invalid_queue: {tid} 不在可排队的未完成 task 中（不存在，或已 done/dropped）"
                )
        ordered = list(queue)
        remaining: set[str] = set()
    else:
        remaining = set(eligible)
    while remaining:
        ready = sorted(
            (
                tid for tid in remaining
                if all(dep not in remaining for dep in deps.get(tid, ()))
            ),
            key=tid_sort_key_or_zero,
        )
        if not ready:
            raise ctx.TaskDataError("invalid_graph: 串行队列存在依赖环")
        pick = ready[0]
        ordered.append(pick)
        remaining.remove(pick)

    chains = []
    if ordered:
        head_kind = _chain_head_kind(data, ordered[0])
        chains.append({
            "id": "c1",
            "name": chain_name(0),
            "color": CHAIN_COLORS[0],
            "taskIds": ordered,
            "stop_reason": "全串行一条链",
            "head_kind": head_kind,
        })
    return {
        "chains": chains,
        "unassigned": [],
        "deferred": [],
        "crossings": [],
        "mode": "serial",
    }


def _title_map(data: dict) -> dict[str, str]:
    return {
        node["id"]: (node.get("title") or node["id"])
        for node in data["nodes"]
    }


def _unlock_rows(plan: dict, data: dict) -> list[dict]:
    """汇流/未来节点的解锁提示。"""
    titles = _title_map(data)
    cat_of = {node["id"]: node["category"] for node in data["nodes"]}
    chain_of = chain_of_map(plan["chains"])
    name_of = {c["id"]: c["name"] for c in plan["chains"]}

    upstream: dict[str, list[str]] = {}
    for edge in data["edges"]:
        if edge.get("type") != "dep":
            continue
        if not is_unfinished(cat_of.get(edge["to"])):
            continue
        upstream.setdefault(edge["to"], []).append(edge["from"])

    # 未进本波且有未完成前置的节点
    assigned = {tid for chain in plan["chains"] for tid in chain["taskIds"]}
    deferred_set = {item["taskId"] for item in plan.get("deferred") or []}
    targets = set(plan.get("unassigned") or [])
    for crossing in plan.get("crossings") or []:
        targets.add(crossing["nodeId"])

    rows = []
    for tid in sorted(targets, key=tid_sort_key_or_zero):
        if tid in assigned or tid in deferred_set:
            continue
        parents = [
            parent for parent in upstream.get(tid, [])
            if is_unfinished(cat_of.get(parent))
        ]
        if not parents:
            continue
        parents = sorted(parents, key=tid_sort_key_or_zero)
        parent_desc = []
        for parent in parents:
            if parent in chain_of:
                parent_desc.append(f"{name_of[chain_of[parent]]} 的 {parent}")
            else:
                parent_desc.append(parent)
        multi_chain = len({
            chain_of[parent] for parent in parents if parent in chain_of
        }) >= 2
        rows.append({
            "taskId": tid,
            "title": titles.get(tid, tid),
            "requires": parents,
            "requires_desc": parent_desc,
            "join": multi_chain or len(parents) >= 2,
        })
    return rows


def build_execution_plan(*, mode: str = "batch", queue: list[str] | None = None, repo) -> dict:
    """从当前仓库状态构建完整执行计划。

    mode=serial 时附 members / queue_chains（按队列内关系分链并给出各成员 base）；
    queue 为用户显式给定的 tid 顺序，仅 serial 可用。
    """
    if queue is not None and mode != "serial":
        raise ctx.TaskDataError("invalid_queue: 显式 tid 队列须配合 --serial")
    schedule = compute_schedule(repo=repo)
    data = build_board_model(schedule, repo=repo)
    if mode == "serial":
        plan = compute_serial_plan(data, queue=queue)
        slug_of = {tid: task["slug"] for tid, task in schedule["tasks"].items()}
        ordered = [tid for chain in plan["chains"] for tid in chain["taskIds"]]
        plan.update(compute_queue_topology(
            ordered,
            data["edges"],
            default_branch=resolve_default_branch(repo=repo),
            branch_of=lambda tid: f"{tid}_{slug_of[tid]}",
        ))
    else:
        plan = compute_batch_plan(data)
        plan["mode"] = "batch"
    plan["titles"] = _title_map(data)
    plan["unlocks"] = _unlock_rows(plan, data)
    plan["project"] = data.get("project", "")
    # 供看板直接注入
    plan["nodes"] = data["nodes"]
    plan["edges"] = data["edges"]
    plan["summary"] = data["summary"]
    return plan


def format_plan_text(plan: dict, *, copy_only: bool = False) -> str:
    """人类可读 plan 输出。

    active 链首语义：输出仍含 `/task-todo-run`（task-todo-run 可接续已有 worktree）；
    非 copy 模式标注「接续」；copy 模式在链行尾注释 `# 接续`。
    """
    titles = plan.get("titles") or {}
    chains = plan.get("chains") or []
    mode = plan.get("mode") or "batch"

    if copy_only:
        if not chains:
            return ""
        lines = []
        for chain in chains:
            line = _task_run_line(chain["taskIds"])
            if chain.get("head_kind") == "continue":
                line += "  # 接续 active"
            lines.append(line)
        return "\n".join(lines) + "\n"

    lines: list[str] = []
    member_of = {row["taskId"]: row for row in plan.get("members") or []}
    if mode == "serial":
        lines.append("== 全串行队列（按队列内关系分链）==")
        lines.append("（base 即 run-begin --base：链内以紧邻前一成员分支为 base，链首用默认分支。）")
    else:
        lines.append("== 本波可并发 ==")
        lines.append("（链首 active = 接续运行中；runnable = 新启动。task-todo-run 均可粘贴。）")

    if not chains:
        lines.append("（无可推荐链）")
    else:
        for chain in chains:
            cmd = _task_run_line(chain["taskIds"])
            head_title = titles.get(chain["taskIds"][0], "")
            kind_tag = "  [接续]" if chain.get("head_kind") == "continue" else ""
            subtitle = f"  · {head_title}" if head_title else ""
            label = "队列" if mode == "serial" else chain["name"]
            lines.append(f"{label}  {cmd}{kind_tag}{subtitle}")
            for tid in chain["taskIds"]:
                row = member_of.get(tid)
                topo = (
                    f"  [链{row['chain']} base={row['base']['branch']}]" if row else ""
                )
                lines.append(f"  {tid}  {titles.get(tid, tid)}{topo}")
            stop = chain.get("stop_reason") or ""
            if stop and mode != "serial":
                lines.append(f"  停因：{stop}")
            lines.append("")

    queue_chains = plan.get("queue_chains") or []
    if queue_chains:
        lines.append("== 待合分支（merge 须用户单独授权）==")
        for item in queue_chains:
            if len(item["taskIds"]) == 1:
                lines.append(f"  链{item['chain']}: integrate {item['tail']}")
            else:
                lines.append(
                    f"  链{item['chain']}: integrate {item['tail']}"
                    f"  ({' -> '.join(item['taskIds'])})"
                )
        lines.append("")

    deferred = plan.get("deferred") or []
    if deferred:
        lines.append("== 暂缓（冲突）==")
        for item in deferred:
            tid = item["taskId"]
            lines.append(
                f"  {tid}  {titles.get(tid, tid)}  — {item.get('reason', '')}"
            )
        lines.append("")

    unlocks = plan.get("unlocks") or []
    if unlocks and mode != "serial":
        lines.append("== 下一解锁 ==")
        for row in unlocks:
            req = " + ".join(row.get("requires_desc") or row["requires"])
            tag = "（汇流）" if row.get("join") else ""
            lines.append(
                f"  {req} 全部完成 → {row['taskId']} 可开{tag}"
                f"  {row.get('title', '')}"
            )
            if row.get("join"):
                lines.append(
                    "    注：分叉汇流时 run-begin 须 --base 指向最后完成的前置分支；"
                    "其余前置宜先 integrate 合主干"
                )
        lines.append("")

    unassigned = plan.get("unassigned") or []
    if unassigned and mode != "serial":
        lines.append("== 未进本波 ==")
        for tid in unassigned:
            lines.append(f"  {tid}  {titles.get(tid, tid)}")
        lines.append("")

    if mode == "batch":
        lines.append("状态变化后重跑 task.py plan 得下一批；看板：task.py view --serve")
    return "\n".join(lines).rstrip() + "\n"


def cmd_plan(args: Any) -> None:
    repo = args.repo
    mode = "serial" if getattr(args, "serial", False) else "batch"
    queue = list(getattr(args, "tids", None) or []) or None
    try:
        plan = build_execution_plan(mode=mode, queue=queue, repo=repo)
    except ctx.TaskDataError as error:
        message = str(error)
        if not message.startswith(("invalid_graph:", "invalid_done:", "invalid_queue:")):
            message = f"invalid_graph: {message}"
        sys.exit(f"plan=FAIL：{message}")

    if getattr(args, "json", False):
        # JSON 不嵌完整 nodes/edges 过大时仍有用；保留 plan 核心字段
        payload = {
            "mode": plan.get("mode"),
            "chains": plan.get("chains"),
            "deferred": plan.get("deferred"),
            "unassigned": plan.get("unassigned"),
            "crossings": plan.get("crossings"),
            "unlocks": plan.get("unlocks"),
            "titles": plan.get("titles"),
            "summary": plan.get("summary"),
            "project": plan.get("project"),
        }
        for key in ("members", "queue_chains"):
            if key in plan:
                payload[key] = plan[key]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    print(format_plan_text(plan, copy_only=bool(getattr(args, "copy", False))), end="")
