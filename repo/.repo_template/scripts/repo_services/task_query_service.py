"""Task read-only list and show services."""


import json




import sys

from pathlib import Path

import repo_persistence.context as ctx


from repo_persistence.markdown import parse_front_matter, tid_sort_key

from repo_persistence.git_runner import in_primary_worktree, resolve_local_branch


from repo_persistence.task_location import load_task, load_task_document_at_ref

from repo_persistence.task_store import discover_effective_bundle, find_task, scan_tasks, scan_tasks_at_ref




def cmd_list(args):
    repo = args.repo
    raw_status = getattr(args, "status", None)
    if isinstance(raw_status, str):
        status_filters = [raw_status]
    else:
        status_filters = list(raw_status or [])
    for st in status_filters:
        if st not in ctx.LIST_STATUSES:
            sys.exit(f"status {st!r} 非法；可选 {ctx.LIST_STATUSES}")
    ref_arg = getattr(args, "ref", None)
    if ref_arg:
        ref_name, ref_sha = resolve_local_branch(ref_arg, repo=repo)
        tasks = scan_tasks_at_ref(ref_sha, repo=repo)
        for task in tasks:
            task.update(source="branch", read_at=ref_name)
        source = f"ref={ref_name}@{ref_sha[:12]}"
    elif in_primary_worktree(repo=repo):
        tasks_map, sources = discover_effective_bundle(allow_corrupt=True, repo=repo)
        tasks = [tasks_map[tid] for tid in sorted(tasks_map, key=tid_sort_key)]
        for task in tasks:
            info = sources[task["tid"]]
            task.update(source=info["source"], read_at=info["read_at"])
        source = ""
    else:
        tasks = sorted(scan_tasks(repo=repo), key=lambda t: tid_sort_key(t["tid"]))
        for task in tasks:
            task.update(source="worktree", read_at=str(repo.root))
        source = "worktree"
    rows = [t for t in tasks if not status_filters or t["status"] in status_filters]
    if getattr(args, "json", False):
        print(json.dumps({"source": source or "effective", "tasks": rows}, ensure_ascii=False, indent=2))
        return
    if not rows:
        print(f"(no tasks) {source}" if source else "(no tasks)")
        return
    if source:
        print(f"source: {source}")
    print("| tid    | kind  | status   | mode/res  | lvl    | title                          | source | read_at | note |")
    print("|--------|-------|----------|-----------|--------|--------------------------------|--------|---------|------|")
    for t in rows:
        kind_col = "-" if t.get("status") == "corrupt" and not t.get("kind") else (t.get("kind") or "entry")
        mode_res = t.get("delivery_mode") or t.get("resolution") or ""
        read_at = (t["read_at"] or "-").replace("|", "\\|")
        note = (t.get("note") or "").replace("|", "\\|")
        print(
            f"| {t['tid']:<6} | {kind_col:<5} | {t['status']:<8} | "
            f"{mode_res:<9} | {(t.get('review_level') or ''):<6} | "
            f"{t['title'][:30]:<30} | {t['source']:<6} | {read_at} | {note} |"
        )


def cmd_show(args):
    repo = args.repo
    ref_arg = args.ref
    task = None
    read_at = None
    if not ref_arg and in_primary_worktree(repo=repo):
        task = find_task(args.tid, scan_tasks(repo=repo))
        if task is None:
            tasks, sources = discover_effective_bundle(allow_corrupt=True, repo=repo)
            task = tasks.get(args.tid)
            if task is not None:
                if task["status"] == "corrupt":
                    raise ctx.TaskDataError(task["note"])
                info = sources[args.tid]
                read_at = info["read_at"]
                if info["source"] == "branch":
                    ref_arg = read_at
    if ref_arg:
        ref_name, ref_sha = resolve_local_branch(ref_arg, repo=repo)
        task, fm, _ = load_task_document_at_ref(args.tid, ref_sha, repo=repo)
        fields = dict(fm)
        fields["source_ref"] = f"{ref_name}@{ref_sha[:12]}"
        fields["dir"] = task["dir"]
        fields["progress_md"] = f"{ref_name}:{task['dir']}/{ctx.PROGRESS_FILE}"
        fields["task_md"] = f"{ref_name}:{task['dir']}/task.md"
    else:
        if task is None:
            task, path, fm, _ = load_task(args.tid, repo=repo)
        else:
            root = Path(read_at) if read_at else repo.root
            path = root / task["dir"] / ctx.PROGRESS_FILE
            fm, _ = parse_front_matter(path)
        fields = dict(fm)
        if read_at:
            fields["read_at"] = read_at
        fields["dir"] = task["dir"]
        fields["progress_md"] = repo.rel(path)
        task_md = path.parent / "task.md"
        fields["task_md"] = (
            repo.rel(task_md) if task_md.is_file() else f"{repo.rel(task_md)}（缺失）"
        )
    width = max(len(k) for k in fields)
    for k, v in fields.items():
        print(f"{k.ljust(width)}: {v}")
