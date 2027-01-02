"""Task creation, editing, promotion, parking, and revival services."""

import argparse

import json

import os

import re

import subprocess

import sys

from pathlib import Path

import repo_persistence.context as ctx

from repo_persistence.locks import control_locked

from repo_persistence.markdown import (
    append_contract_skeleton,
    atomic_write_text,
    draft_task_md,
    dump_front_matter,
    dump_tid_list,
    has_contract_section,
    parse_front_matter,
    parse_tid_list,
    tid_sort_key,
    validate_draft_task_documents,
    validate_task_documents,
    validate_tid_references,
    write_front_matter,
    write_front_matter_many,
)

from repo_persistence.git_runner import (
    _get_head,
    _git,
    default_branch,
    has_unmerged_commits,
    in_own_task_worktree,
    in_primary_worktree,
    in_progress_git_operations,
    is_ancestor,
    porcelain_entries,
    require_own_task_worktree,
    require_primary_or_task_worktree,
    require_primary_worktree,
    resolve_local_branch,
    worktree_paths,
)

from repo_domain.graph import dependency_cycle

from repo_persistence.task_location import append_audit, append_note, load_task, load_task_at_ref, load_task_document_at_ref, require_status

from repo_persistence.task_store import _task_branch_names, discover_effective_bundle, find_task, git_text_at_ref, scan_tasks, scan_tasks_at_ref, task_effective_state, task_schedule_references

from repo_services.worktrees import discard_worktree, remove_worktree



_IMPL_NOTE_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


def _append_impl_note_entry(body: str, entry: str) -> str:
    """在 progress.md 的 `## 实施笔记` 节内追加一条带时间戳记录，移除孤立占位行「无」。"""
    lines = body.splitlines()
    fence = ctx.FenceState()
    section_start = None
    section_end = len(lines)
    for idx, line in enumerate(lines):
        if fence.feed(line):
            continue
        match = ctx.HEADING_RE.fullmatch(line)
        if not match or len(match.group(1)) != 2:
            continue
        title = match.group(2).strip()
        if section_start is None:
            if title == "实施笔记":
                section_start = idx
        else:
            section_end = idx
            break
    stamped = f"- {ctx.now_iso()} | {entry}"
    if section_start is None:
        clean = body.rstrip()
        return (clean + "\n\n" if clean else "") + f"## 实施笔记\n\n{stamped}\n"
    head = lines[:section_start + 1]
    section = lines[section_start + 1:section_end]
    tail = lines[section_end:]
    filtered = [line for line in section if line.strip() != "无"]
    while filtered and not filtered[-1].strip():
        filtered.pop()
    if filtered and filtered[0].strip():
        filtered.insert(0, "")
    elif not filtered:
        filtered.append("")
    if filtered[-1].strip() and not _IMPL_NOTE_LIST_ITEM_RE.match(filtered[-1]):
        filtered.append("")
    filtered.append(stamped)
    new_lines = head + filtered + [""] + tail
    return "\n".join(new_lines).rstrip() + "\n"


def _read_validated_task_template(repo: ctx.RepoContext) -> tuple[str, dict, str, dict[str, bytes]]:
    """只读校验 task_template（拒软链、校验结构与 front matter 契约）并收集附加普通文件。"""
    if repo.template_dir.is_symlink():
        sys.exit(f"模板目录不能是软链：{repo.rel(repo.template_dir)}")
    if not repo.template_dir.is_dir():
        sys.exit(f"缺模板目录 {repo.rel(repo.template_dir)}")
    template_task = repo.template_dir / "task.md"
    template_note = repo.template_dir / ctx.PROGRESS_FILE
    if template_task.is_symlink() or template_note.is_symlink():
        sys.exit(f"模板文件不能是软链：{repo.rel(repo.template_dir)}")
    if not template_task.is_file() or not template_note.is_file():
        sys.exit(f"模板目录 {repo.rel(repo.template_dir)} 缺 task.md 或 {ctx.PROGRESS_FILE}")

    template_task_text = template_task.read_text(encoding="utf-8")
    template_fm, template_note_body = parse_front_matter(template_note, repo=repo)
    template_problems, _ = validate_task_documents(
        template_task_text,
        template_note_body,
        allow_template_placeholders=True,
        repo=repo,
    )
    if template_problems:
        sys.exit("模板结构校验失败：" + "；".join(template_problems))
    stale_fields = sorted(set(template_fm) - set(ctx.FRONT_MATTER_KEYS))
    if stale_fields:
        sys.exit(
            f"模板 front matter 含当前契约外字段：{', '.join(stale_fields)}；"
            "请先更新 .repo_template/docs/task_template/，旧字段只能经显式迁移处理"
        )

    extra_files: dict[str, bytes] = {}
    for root_dir, dir_names, file_names in os.walk(repo.template_dir, followlinks=False):
        current = Path(root_dir)
        for dname in dir_names:
            dpath = current / dname
            if dpath.is_symlink():
                sys.exit(f"模板目录内禁止软链：{repo.rel(dpath)}")
        for fname in file_names:
            fpath = current / fname
            if fpath.is_symlink():
                sys.exit(f"模板目录内禁止软链：{repo.rel(fpath)}")
            rel = fpath.relative_to(repo.template_dir).as_posix()
            if rel not in ("task.md", ctx.PROGRESS_FILE):
                extra_files[rel] = fpath.read_bytes()
    return template_task_text, template_fm, template_note_body, extra_files


@control_locked
def cmd_add(args):
    repo = args.repo
    is_draft = bool(getattr(args, "draft", False))
    if is_draft:
        require_primary_or_task_worktree(repo=repo)
    else:
        require_primary_worktree(repo=repo)
    if not ctx.SLUG_RE.match(args.slug):
        sys.exit(f"slug 须匹配 {ctx.SLUG_RE.pattern}（收到 {args.slug!r}）")
    if not args.title.strip():
        sys.exit("title 不能为空")
    kind = getattr(args, "kind", None) or ctx.DEFAULT_TASK_KIND
    if kind not in ctx.TASK_KINDS:
        sys.exit(f"kind 非法：{kind!r}（可选 {ctx.TASK_KINDS}）")
    explicit_level = getattr(args, "review_level", None)
    if is_draft and explicit_level is not None:
        sys.exit("draft task 不得设置 --review-level（请在 promote 升级为 todo 时指定）")
    review_level = "" if is_draft else (explicit_level or ctx.DEFAULT_REVIEW_LEVEL)
    if not is_draft and review_level not in ctx.REVIEW_LEVELS:
        sys.exit(f"review_level 非法：{review_level!r}（可选 {ctx.REVIEW_LEVELS}）")

    template_task_text, template_fm, template_note_body, extra_files = _read_validated_task_template(repo)

    # 取号 + 原子发布持统一 ID 锁（剥离宿主 GIT_* 重定向），与三类取号互斥（RT-009）
    try:
        from _id_scan import (
            IdScanError,
            canonical_entry_id,
            id_lock,
            publish_dir,
            require_current_schema,
            scan_max_id,
        )
    except ImportError:
        scripts_dir = str(Path(__file__).resolve().parent.parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from _id_scan import (
            IdScanError,
            canonical_entry_id,
            id_lock,
            publish_dir,
            require_current_schema,
            scan_max_id,
        )
    with id_lock(repo.root):
        try:
            require_current_schema(repo.root)
        except IdScanError as error:
            sys.exit(str(error))
        tasks = scan_tasks(repo=repo)
        for t in tasks:
            if t["slug"] == args.slug:
                sys.exit(f"slug 已存在：{args.slug}（{t['tid']}）")
        local_max = max((int(ctx.TID_RE.match(t["tid"]).group(1)) for t in tasks), default=0)
        try:
            global_max = scan_max_id(repo.root, "t")
            tid = canonical_entry_id("t", max(local_max, global_max) + 1)
        except IdScanError as error:
            sys.exit(str(error))
        raw_spec = (getattr(args, "spec", "") or "").strip()
        if raw_spec:
            from repo_services.specs import SpecError, validate_task_spec_refs
            try:
                spec_slugs = validate_task_spec_refs(repo.root, {"spec": raw_spec}, source="--spec")
            except SpecError as error:
                sys.exit(str(error))
            raw_spec = ",".join(spec_slugs)
        entry_name = f"{tid}_{args.slug}"
        task_dir = repo.tasks_dir / entry_name
        if task_dir.is_symlink() or task_dir.exists():
            sys.exit(f"{repo.rel(task_dir)} 已存在；请提示用户处理")
        status = "draft" if is_draft else "todo"
        fm = dict(template_fm)
        fm.update({
            "tid": tid,
            "slug": args.slug,
            "title": args.title.strip(),
            "kind": kind,
            "created_at": ctx.now_iso(),
            "status": status,
            "delivery_mode": "",
            "resolution": "",
            "branch": "",
            "worktree": "",
            "review_level": review_level,
            "diff_anchor": "",
            "spec_source_sha": "",
            "depends_on": "",
            "conflicts_with": "",
            "spec": raw_spec,
            "note": args.note or "",
        })
        files: dict[str, str | bytes] = dict(extra_files)
        files["task.md"] = draft_task_md(kind) if is_draft else template_task_text
        files[ctx.PROGRESS_FILE] = dump_front_matter(fm) + "\n" + template_note_body
        try:
            publish_dir(
                repo.root,
                target_dir=repo.tasks_dir,
                entry_name=entry_name,
                files=files,
            )
        except IdScanError as error:
            sys.exit(str(error))
    level_desc = f" review_level={fm['review_level']}" if not is_draft else ""
    print(f"added {tid} '{fm['title']}' status={status} kind={kind}{level_desc}")
    print(f"工作区：{repo.rel(task_dir)}（{'草稿' if is_draft else '正式契约'} task.md / {ctx.PROGRESS_FILE}）")


@control_locked
def cmd_promote(args):
    repo = args.repo
    require_primary_worktree(repo=repo)
    if not ctx.TID_RE.fullmatch(args.tid):
        sys.exit(f"tid 非法：{args.tid!r}")
    task, path, fm, body = load_task(args.tid, repo=repo)
    require_status(fm, "draft")
    covered = task_effective_state(args.tid, fm, repo=repo)
    if covered:
        sys.exit(f"{args.tid} {covered}；main 副本状态冲突，拒绝 promote")
    spec_path = path.parent / "task.md"
    if not spec_path.is_file():
        sys.exit(f"promote=FAIL：{repo.rel(spec_path)} 缺失")
    spec_text = spec_path.read_text(encoding="utf-8")

    if getattr(args, "scaffold", False):
        if getattr(args, "review_level", None) is not None:
            sys.exit("--scaffold 只追加契约骨架，保持 status=draft；请勿同时传 --review-level")
        try:
            updated = append_contract_skeleton(spec_text, repo=repo)
        except ctx.TaskDataError as error:
            sys.exit(f"promote=FAIL：{error}")
        atomic_write_text(spec_path, updated)
        print(
            f"{args.tid} scaffolded contract skeleton in {repo.rel(spec_path)} (status=draft); "
            f"填写完整后运行 task.py promote {args.tid}"
        )
        return

    review_level = getattr(args, "review_level", None) or ctx.DEFAULT_REVIEW_LEVEL
    if review_level not in ctx.REVIEW_LEVELS:
        sys.exit(f"review_level 非法：{review_level!r}")
    problems, warnings = validate_task_documents(
        spec_text, body, creation=True, repo=repo
    )
    if problems:
        hint = (
            "" if has_contract_section(spec_text)
            else f"（尚未生成契约骨架时先运行 task.py promote {args.tid} --scaffold）"
        )
        sys.exit(f"promote=FAIL：{args.tid} 未满足 todo 契约门禁{hint}：" + "；".join(problems))
    fm["status"] = "todo"
    fm["review_level"] = review_level
    body = _append_impl_note_entry(body, f"promoted: draft -> todo (review_level={review_level})")
    write_front_matter(path, fm, body)
    for item in warnings:
        print(f"  WARN : {item}", file=sys.stderr)
    print(f"{args.tid} status=todo (promoted from draft; review_level={review_level})")


@control_locked
def cmd_park(args):
    repo = args.repo
    require_primary_worktree(repo=repo)
    if not ctx.TID_RE.fullmatch(args.tid):
        sys.exit(f"tid 非法：{args.tid!r}")
    reason = (args.reason or "").strip()
    if not reason:
        sys.exit("park 必须提供非空 --reason")
    _task, path, fm, body = load_task(args.tid, repo=repo)
    require_status(fm, "draft")
    covered = task_effective_state(args.tid, fm, repo=repo)
    if covered:
        sys.exit(f"{args.tid} {covered}；main 副本已滞后，拒绝 park")
    fm["status"] = "parked"
    fm["note"] = reason
    body = _append_impl_note_entry(body, f"parked: {reason}")
    write_front_matter(path, fm, body)
    print(f"{args.tid} status=parked reason={reason!r}")


@control_locked
def cmd_revive(args):
    repo = args.repo
    require_primary_worktree(repo=repo)
    if not ctx.TID_RE.fullmatch(args.tid):
        sys.exit(f"tid 非法：{args.tid!r}")
    _task, path, fm, body = load_task(args.tid, repo=repo)
    require_status(fm, "parked")
    covered = task_effective_state(args.tid, fm, repo=repo)
    if covered:
        sys.exit(f"{args.tid} {covered}；main 副本已滞后，拒绝 revive")
    new_note = (getattr(args, "note", None) or "").strip()
    fm["status"] = "draft"
    fm["note"] = new_note
    detail = f"revived: parked -> draft" + (f"; note={new_note}" if new_note else "")
    body = _append_impl_note_entry(body, detail)
    write_front_matter(path, fm, body)
    print(f"{args.tid} status=draft (revived from parked)")


@control_locked
def cmd_edit(args):
    repo = args.repo
    raw_tids = list(getattr(args, "tids", None) or [])
    if not raw_tids and getattr(args, "tid", None):
        raw_tids = [args.tid]
    if not raw_tids:
        sys.exit("缺少 tid")
    for tid in raw_tids:
        if not ctx.TID_RE.fullmatch(tid):
            sys.exit(f"tid 非法：{tid!r}")
    if len(raw_tids) != len(set(raw_tids)):
        sys.exit("批量 edit 存在重复 tid")
    edit_fields = (
        "title", "spec", "note", "note_append", "review_level",
        "review_limit", "verify_limit",
        "depends_on", "depends_append", "depends_remove",
        "conflicts_with", "conflicts_append", "conflicts_remove",
    )
    values = {name: getattr(args, name, None) for name in edit_fields}
    values["reason"] = getattr(args, "reason", None)
    if all(values[name] is None for name in edit_fields):
        sys.exit(
            "没有要改的字段；传 --title / --spec / --note / --note-append / --review-level / "
            "--review-limit / --verify-limit / --depends-* / --conflicts-*"
        )
    if values["note"] is not None and values["note_append"] is not None:
        sys.exit("--note 与 --note-append 互斥")
    dependency_actions = [
        values["depends_on"], values["depends_append"], values["depends_remove"]
    ]
    conflict_actions = [
        values["conflicts_with"], values["conflicts_append"], values["conflicts_remove"]
    ]
    if sum(value is not None for value in dependency_actions) > 1:
        sys.exit("--depends-on / --depends-append / --depends-remove 互斥")
    if sum(value is not None for value in conflict_actions) > 1:
        sys.exit("--conflicts-with / --conflicts-append / --conflicts-remove 互斥")

    def _validate_spec_edit(raw_val: str) -> str:
        from repo_services.specs import SpecError, validate_task_spec_refs
        stripped = raw_val.strip()
        if not stripped:
            return ""
        try:
            slugs = validate_task_spec_refs(repo.root, {"spec": stripped}, source="--spec")
        except SpecError as error:
            sys.exit(str(error))
        return ",".join(slugs)

    def _apply_budget_limits(fm: dict, body: str, *, reason: str) -> tuple[str, list[str]]:
        from repo_domain.review import review_limits
        limits = review_limits(fm)
        limit_changes: list[str] = []
        for field, arg_name in (("review_limit", "review_limit"), ("verify_limit", "verify_limit")):
            val = values[arg_name]
            if val is None:
                continue
            if val <= limits[field]:
                sys.exit(f"{fm['tid']} {field} 必须大于当前上限 {limits[field]}；不重置历史轮次")
            limit_changes.append(f"{field}: {limits[field]}->{val}")
            limits[field] = val
            fm[field] = str(val)
        append_note(fm, f"budget: {', '.join(limit_changes)}; {reason}")
        body = _append_impl_note_entry(body, f"budget: {', '.join(limit_changes)}; {reason}")
        return body, limit_changes

    if len(raw_tids) > 1:
        non_budget = [
            name for name in edit_fields
            if name not in ("review_limit", "verify_limit") and values[name] is not None
        ]
        if non_budget:
            sys.exit(
                f"批量 edit 多 tid 仅支持 --review-limit / --verify-limit（禁止混用 {', '.join(non_budget)}）"
            )
        reason = (values["reason"] or "").strip()
        if not reason:
            sys.exit("批量调增轮次上限必须提供非空 --reason")
        require_primary_worktree(repo=repo)
        planned: list[tuple[Path, dict, str, list[str]]] = []
        for tid in raw_tids:
            _task, path, fm, body = load_task(tid, repo=repo)
            if fm["status"] != "todo":
                sys.exit(
                    f"批量 edit 仅允许操作主仓 todo 任务（{tid} 当前 status={fm['status']!r}）"
                )
            covered = task_effective_state(tid, fm, repo=repo)
            if covered:
                sys.exit(f"{tid} 在 main 中为 todo，但{covered}；拒绝操作过期状态")
            new_body, limit_changes = _apply_budget_limits(fm, body, reason=reason)
            planned.append((path, fm, new_body, limit_changes))
        write_front_matter_many([(p, f, b) for p, f, b, _ in planned])
        for _p, fm, _b, limit_changes in planned:
            print(f"{fm['tid']} updated: {', '.join(limit_changes)}")
        return

    tid = raw_tids[0]
    args.tid = tid
    task, path, fm, body = load_task(tid, repo=repo)
    status = fm["status"]
    if status in ctx.TERMINAL_STATUSES:
        sys.exit(f"{tid} 已是终态（{status}），不可编辑")

    if status == "active":
        require_own_task_worktree(fm, repo=repo)
        forbidden = [
            name for name in (
                "title", "note", "note_append",
                "depends_on", "depends_append", "depends_remove",
                "conflicts_with", "conflicts_append", "conflicts_remove",
            )
            if values[name] is not None
        ]
        if forbidden:
            sys.exit(
                f"{tid} status=active 只允许在自身 worktree 调整 --spec / --review-level full 或 "
                f"--review-limit / --verify-limit（禁止 {', '.join(forbidden)}）"
            )
        need_reason = (
            values["review_level"] is not None
            or values["review_limit"] is not None
            or values["verify_limit"] is not None
        )
        reason = (values["reason"] or "").strip()
        if need_reason and not reason:
            sys.exit("active 状态调整 review_level 或轮次上限必须提供非空 --reason")
        changed = []
        if values["spec"] is not None:
            fm["spec"] = _validate_spec_edit(values["spec"])
            changed.append(f"spec={fm['spec']!r}")
        if values["review_level"] is not None:
            if values["review_level"] != "full" or fm.get("review_level") != "single":
                sys.exit("active 状态仅允许 review_level 从 single 单调升级为 full；不支持降级或重复升级")
            fm["review_level"] = "full"
            append_note(fm, f"review single -> full: {reason}")
            body = _append_impl_note_entry(body, f"review single -> full: {reason}")
            changed.append("review_level=full")
        if values["review_limit"] is not None or values["verify_limit"] is not None:
            body, limit_changes = _apply_budget_limits(fm, body, reason=reason)
            changed.extend(limit_changes)
        write_front_matter(path, fm, body)
        print(f"{tid} updated: {', '.join(changed)}")
        return

    require_primary_worktree(repo=repo)
    if status in ctx.UNSCHEDULED_STATUSES:
        forbidden = [
            name for name in (
                "review_level", "review_limit", "verify_limit",
                "depends_on", "depends_append", "depends_remove",
                "conflicts_with", "conflicts_append", "conflicts_remove",
            )
            if values[name] is not None
        ]
        if forbidden:
            sys.exit(
                f"{tid} status={status}（未晋升 todo），仅允许修改 --title / --spec / --note / --note-append"
            )
        covered = task_effective_state(tid, fm, repo=repo)
        if covered:
            sys.exit(
                f"{tid} 在 main 中为 {status}，但{covered}；"
                "main 副本已滞后，edit 拒绝操作过期状态"
            )
        changed = []
        if values["title"] is not None:
            title = values["title"].strip()
            if not title:
                sys.exit("title 不能为空")
            fm["title"] = title
            changed.append(f"title={title!r}")
        if values["spec"] is not None:
            fm["spec"] = _validate_spec_edit(values["spec"])
            changed.append(f"spec={fm['spec']!r}")
        if values["note"] is not None:
            if status == "parked" and not values["note"].strip():
                sys.exit("status=parked 时 note（暂搁理由）不能为空")
            fm["note"] = values["note"]
            changed.append(f"note={values['note']!r}")
        if values["note_append"] is not None:
            if not values["note_append"].strip():
                sys.exit("--note-append 不能为空")
            append_note(fm, values["note_append"])
            changed.append(f"note+={values['note_append']!r}")
        write_front_matter(path, fm, body)
        print(f"{tid} updated: {', '.join(changed)}")
        return

    if status != "todo":
        sys.exit(f"{tid} status={status} 不可通过 edit 修改")
    if values["review_limit"] is not None or values["verify_limit"] is not None:
        if not (values["reason"] or "").strip():
            sys.exit("调增 review_limit / verify_limit 必须提供非空 --reason")

    covered = task_effective_state(tid, fm, repo=repo)
    if covered:
        sys.exit(
            f"{tid} 在 main 中为 todo，但{covered}；"
            "main 副本已滞后，edit 拒绝操作过期状态"
        )

    tasks = scan_tasks(repo=repo)
    tasks_by_tid = {item["tid"]: item for item in tasks}
    changed = []
    peer_conflict_update = None
    if values["title"] is not None:
        title = values["title"].strip()
        if not title:
            sys.exit("title 不能为空")
        fm["title"] = title
        changed.append(f"title={title!r}")
    if values["spec"] is not None:
        fm["spec"] = _validate_spec_edit(values["spec"])
        changed.append(f"spec={fm['spec']!r}")
    if values["note"] is not None:
        fm["note"] = values["note"]
        changed.append(f"note={values['note']!r}")
    if values["note_append"] is not None:
        if not values["note_append"].strip():
            sys.exit("--note-append 不能为空")
        append_note(fm, values["note_append"])
        changed.append(f"note+={values['note_append']!r}")
    if values["review_level"] is not None:
        fm["review_level"] = values["review_level"]
        changed.append(f"review_level={values['review_level']}")
    if values["review_limit"] is not None or values["verify_limit"] is not None:
        body, limit_changes = _apply_budget_limits(fm, body, reason=(values["reason"] or "").strip())
        changed.extend(limit_changes)

    if any(value is not None for value in dependency_actions):
        current_dependencies = parse_tid_list(
            fm.get("depends_on", ""), field=f"{args.tid}.depends_on"
        )
        dependencies = list(current_dependencies)
        if values["depends_on"] is not None:
            dependencies = parse_tid_list(values["depends_on"], field="--depends-on")
        elif values["depends_append"] is not None:
            append_tid = parse_tid_list(
                values["depends_append"], field="--depends-append", allow_empty=False
            )
            if len(append_tid) != 1:
                sys.exit("--depends-append 只接受一个 tid")
            dependencies = sorted(set(dependencies + append_tid), key=tid_sort_key)
        elif values["depends_remove"] is not None:
            remove_tid = parse_tid_list(
                values["depends_remove"], field="--depends-remove", allow_empty=False
            )
            if len(remove_tid) != 1:
                sys.exit("--depends-remove 只接受一个 tid")
            if remove_tid[0] not in dependencies:
                sys.exit(f"{args.tid}.depends_on 不含 {remove_tid[0]}")
            dependencies.remove(remove_tid[0])
        validate_tid_references(
            dependencies,
            field="depends_on",
            owner_tid=args.tid,
            tasks_by_tid=tasks_by_tid,
        )
        bad_deps = [
            tid for tid in dependencies
            if tasks_by_tid[tid]["status"] == "dropped"
            or tasks_by_tid[tid]["status"] in ctx.UNSCHEDULED_STATUSES
        ]
        if bad_deps:
            sys.exit(f"depends_on 不可引用 dropped / draft / parked task：{', '.join(bad_deps)}")
        candidate_dependencies = {
            candidate["tid"]: parse_tid_list(
                candidate.get("depends_on", ""),
                field=f"{candidate['tid']}.depends_on",
            )
            for candidate in tasks
            if candidate["status"] not in (*ctx.TERMINAL_STATUSES, *ctx.UNSCHEDULED_STATUSES)
        }
        candidate_dependencies[args.tid] = list(dependencies)
        cycle = dependency_cycle(candidate_dependencies)
        if cycle:
            sys.exit(f"depends_on 变更会形成依赖环：{' -> '.join(cycle)}")
        fm["depends_on"] = dump_tid_list(dependencies)
        changed.append(f"depends_on={fm['depends_on']!r}")

    if any(value is not None for value in conflict_actions):
        current_conflicts = parse_tid_list(
            fm.get("conflicts_with", ""), field=f"{args.tid}.conflicts_with"
        )
        conflicts = list(current_conflicts)
        if values["conflicts_with"] is not None:
            conflicts = parse_tid_list(values["conflicts_with"], field="--conflicts-with")
        elif values["conflicts_append"] is not None:
            append_tid = parse_tid_list(
                values["conflicts_append"], field="--conflicts-append", allow_empty=False
            )
            if len(append_tid) != 1:
                sys.exit("--conflicts-append 只接受一个 tid")
            conflicts = sorted(set(conflicts + append_tid), key=tid_sort_key)
        elif values["conflicts_remove"] is not None:
            remove_tid = parse_tid_list(
                values["conflicts_remove"], field="--conflicts-remove", allow_empty=False
            )
            if len(remove_tid) != 1:
                sys.exit("--conflicts-remove 只接受一个 tid")
            peer_tid = remove_tid[0]
            _peer_task, peer_path, peer_fm, peer_body = load_task(peer_tid, repo=repo)
            peer_conflicts = parse_tid_list(
                peer_fm.get("conflicts_with", ""), field=f"{peer_tid}.conflicts_with"
            )
            local_declares = peer_tid in conflicts
            peer_declares = args.tid in peer_conflicts
            if not local_declares and not peer_declares:
                sys.exit(f"{args.tid} 与 {peer_tid} 不存在有效 conflicts_with 关系")
            if local_declares:
                conflicts.remove(peer_tid)
            if peer_declares:
                if peer_fm["status"] != "todo" or task_effective_state(peer_tid, peer_fm, repo=repo):
                    sys.exit(
                        f"{peer_tid} 仍声明与 {args.tid} 冲突，但其状态不可安全编辑；"
                        "请先处理该 task 后再移除关系"
                    )
                peer_conflicts.remove(args.tid)
                peer_fm["conflicts_with"] = dump_tid_list(peer_conflicts)
                peer_conflict_update = (peer_path, peer_fm, peer_body)
        validate_tid_references(
            conflicts,
            field="conflicts_with",
            owner_tid=args.tid,
            tasks_by_tid=tasks_by_tid,
        )
        bad_conflicts = [
            tid for tid in conflicts
            if tasks_by_tid[tid]["status"] == "dropped"
            or tasks_by_tid[tid]["status"] in ctx.UNSCHEDULED_STATUSES
        ]
        if bad_conflicts:
            sys.exit(f"conflicts_with 不可引用 dropped / draft / parked task：{', '.join(bad_conflicts)}")

        fm["conflicts_with"] = dump_tid_list(conflicts)
        changed.append(f"conflicts_with={fm['conflicts_with']!r}")

    if peer_conflict_update is not None:
        write_front_matter_many([peer_conflict_update, (path, fm, body)])
    else:
        write_front_matter(path, fm, body)
    print(f"{args.tid} updated: {', '.join(changed)}")
