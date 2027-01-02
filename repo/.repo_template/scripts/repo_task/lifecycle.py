"""Canonical lifecycle implementation for the task toolchain."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import repo_task.context as ctx

from .locks import control_locked

from .documents import (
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
from .git_ops import (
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
from .scheduling import _dependency_cycle
from .store import (
    _task_branch_names,
    append_audit,
    append_note,
    discover_effective_bundle,
    find_task,
    git_text_at_ref,
    load_task,
    load_task_at_ref,
    load_task_document_at_ref,
    require_status,
    scan_tasks,
    scan_tasks_at_ref,
    task_effective_state,
    task_schedule_references,
)
from .worktrees import discard_worktree, remove_worktree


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
            from .specs import SpecError, validate_task_spec_refs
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
        from .specs import SpecError, validate_task_spec_refs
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
        cycle = _dependency_cycle(candidate_dependencies)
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

_TESTING_PENDING_RE = re.compile(
    r"^[\s`*_/、。:：-]*(待填|待补|未填|占位|todo|tbd)[\s`*_/、。:：-]*$", re.IGNORECASE
)


def _testing_line_has_content(line: str, placeholders: tuple[str, ...]) -> bool:
    """正文行剥去门禁占位符字面后是否仍承载内容。

    覆盖章节体内占位符回显（`{full_gate_cmd}` 待填）不算已配置；对其他占位符的
    有效引用（如「见 {live_verify_guide}」）算已配置。
    """
    body = re.sub(r"\{(" + "|".join(placeholders) + r")\}", "", line).strip()
    if not body:
        return False
    return not _TESTING_PENDING_RE.fullmatch(body)


def _missing_testing_sections(text: str) -> list[str]:
    """检查 v4 门禁章节是否已配置（章节体存在非占位内容）。

    章节名是 preflight 与 skill 的机械锚点。用 HEADING_RE 识别标题行（同级及
    更高层标题结束当前章节，章节内 ### 小节仍属章节），用 FENCE_RE/
    FENCE_CLOSE_RE 跳过 fenced code——fence 内的 `#` 注释行不是标题，fence
    本身计作已配置。正文行剥去占位符字面后无剩余内容（或仅为待填标记）的
    章节视为未配置；正文写「无」按 task-work / task-integrate 的门禁
    语义裁定，此处视为已配置。
    """
    sections = ("full_gate_cmd", "live_verify_guide")
    found = {name: False for name in sections}
    current = None
    current_level = 0
    fence_marker = None
    for line in text.splitlines():
        if fence_marker is not None:
            fence = ctx.FENCE_CLOSE_RE.match(line)
            if (
                fence
                and fence.group(1)[0] == fence_marker[0]
                and len(fence.group(1)) >= fence_marker[1]
            ):
                fence_marker = None
                if current:
                    found[current] = True
            continue
        fence = ctx.FENCE_RE.match(line)
        if fence:
            if current:
                found[current] = True
            fence_marker = (fence.group(1)[0], len(fence.group(1)))
            continue
        heading = ctx.HEADING_RE.fullmatch(line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2).strip().strip("`").lower()
            if current and level > current_level:
                found[current] = True
                continue
            current = title if title in found else None
            current_level = level if current else 0
            continue
        if current and line.strip() and _testing_line_has_content(line, sections):
            found[current] = True
    return [f"{{{name}}}" for name in sections if not found[name]]


def cmd_preflight(args):
    repo = args.repo
    ref_arg = args.ref
    source_ref = ""
    if ref_arg:
        source_ref, ref_sha = resolve_local_branch(ref_arg, repo=repo)
        task, fm, task_body = load_task_at_ref(args.tid, ref_sha, repo=repo)
        task_dir = None
    else:
        task, _, fm, task_body = load_task(args.tid, repo=repo)
        task_dir = repo.root / task["dir"]
    problems, warnings = [], []

    # 1. 状态
    creation = getattr(args, "creation", False)
    if fm["status"] in ctx.UNSCHEDULED_STATUSES:
        print(f"# preflight {args.tid}")
        print(
            f"  FAIL : status={fm['status']}（未晋升 todo 的草稿/暂搁任务）；"
            f"若须完整契约正式实施请先走 task-todo-create（promote {args.tid}）补契约，"
            f"若为低风险直修候选请走 /task-draft-run {args.tid}（finish --direct）"
        )
        print("\npreflight=FAIL（1 项）；修复后重跑")
        sys.exit(1)
    if creation and (fm["status"] != "todo" or args.require_verified):
        sys.exit("--creation 仅用于 todo，且不能与 --require-verified 同用")
    allow_todo = args.allow_todo or creation
    if fm["status"] in ctx.TERMINAL_STATUSES:
        problems.append(f"status={fm['status']}，已是终态不可执行")
    elif fm["status"] == "todo" and not allow_todo:
        msg = "status=todo，须先 run-begin"
        if source_ref:
            covered = task_effective_state(args.tid, fm, repo=repo)
            if covered:
                msg += (
                    f"（快照滞后：{covered}；"
                    "--ref 仅读取 Git 提交快照，请在 task worktree 内部直接运行 preflight）"
                )
            else:
                msg += f"（ref 快照 {source_ref} 中仍为 todo；--ref 仅读取 Git 提交快照）"
        problems.append(msg)
    elif fm["status"] not in ("active", "todo"):
        problems.append(f"status={fm['status']}，不可执行")

    # 2. task 需求规格完整与未知契约
    task_doc_rel = f"{task['dir']}/task.md"
    if source_ref:
        try:
            text = git_text_at_ref(ref_sha, task_doc_rel, repo=repo)
        except ctx.TaskDataError:
            text = ""
            problems.append("缺 task.md")
    else:
        task_doc = task_dir / "task.md"
        if not task_doc.is_file():
            text = ""
            problems.append("缺 task.md")
        else:
            text = task_doc.read_text(encoding="utf-8")
    if text:
        document_problems, document_warnings = validate_task_documents(
            text,
            task_body,
            repo=repo,
            require_verified=args.require_verified,
            creation=creation,
        )
        problems.extend(document_problems)
        warnings.extend(document_warnings)

    # 3. review 必要字段
    if fm["status"] == "active" and not fm.get("diff_anchor"):
        problems.append("diff_anchor 为空；review 无法渲染，请 rewind 后重走 run-begin")
    if fm["status"] == "active" and not fm.get("spec_source_sha"):
        problems.append("spec_source_sha 为空；初始规格来源丢失，请 rewind 后重走 run-begin")
    if fm.get("review_level") not in ctx.REVIEW_LEVELS:
        problems.append(f"review_level={fm.get('review_level')!r} 非法，须为 {ctx.REVIEW_LEVELS}")

    # 3b. 关联 spec 引用有效性（todo / active 必须指向现存 active spec，工作区与 --ref 同口径）
    if str(fm.get("spec", "") or "").strip():
        from .specs import SpecError, validate_task_spec_refs, validate_task_spec_refs_at_ref
        try:
            if source_ref:
                validate_task_spec_refs_at_ref(
                    ref_sha,
                    fm,
                    source=f"{source_ref}:{task['dir']}/{ctx.PROGRESS_FILE}",
                    require_active=True,
                    repo=repo,
                )
            else:
                validate_task_spec_refs(
                    repo.root,
                    fm,
                    source=f"{task['dir']}/{ctx.PROGRESS_FILE}",
                    require_active=True,
                )
        except SpecError as error:
            problems.append(str(error))

    # 4. 工作区一致性
    if source_ref:
        warnings.append(f"ref 快照 {source_ref}：未检查 task worktree 与当前脏改动")
    else:
        if fm["status"] == "todo":
            covered = task_effective_state(args.tid, fm, repo=repo)
            if covered:
                warnings.append(
                    f"main 中为 todo，但{covered}；"
                    "main 副本滞后，不能据此重复 start"
                )
        if fm["status"] == "active" and not in_own_task_worktree(fm, repo=repo):
            problems.append(
                f"当前不在 task worktree {repo.effective_worktree(fm)} 的分支 {fm['branch']!r}"
            )

        dirty = porcelain_entries(repo=repo)
        if fm["status"] == "todo":
            uncommitted = [
                p for p in dirty
                if not p.startswith(task["dir"])
                and not p.startswith(".scratch/")
            ]
            if uncommitted:
                warnings.append(
                    f"工作区有 {len(uncommitted)} 项未提交改动：{', '.join(uncommitted[:5])}；建议清理或提交后再 start"
                )
        elif fm["status"] == "active":
            cross_task = [
                p for p in dirty
                if p.startswith("docs/tasks/")
                and not p.startswith(task["dir"])
            ]
            if cross_task:
                warnings.append(
                    f"工作区混入其他 task 目录改动：{', '.join(cross_task[:5])}"
                )

    # 5. testing.md 占位符 warn（不阻塞）
    testing_md = repo.root / "docs" / "blueprint" / "testing.md"
    if testing_md.is_file():
        testing_text = testing_md.read_text(encoding="utf-8")
        missing = _missing_testing_sections(testing_text)
        if missing:
            warnings.append(
                f"testing.md 仍有未填占位符 {' / '.join(missing)}；"
                "门禁命令未定义，task-work 的前置、测试、黑盒与合并后验证无机械锚点。"
                "项目复制后须在 testing.md 填写实际命令"
            )

    from .validation import load_policy, parse_policy, ValidationError
    try:
        if source_ref:
            parse_policy(git_text_at_ref(ref_sha, "docs/blueprint/testing.md", repo=repo))
        else:
            load_policy(repo.root)
    except (ValidationError, ctx.TaskDataError) as error:
        (warnings if creation else problems).append(str(error))

    if not source_ref and fm["status"] == "active":
        from .attempts import current_attempt_record
        from .ledger import ledger_read
        record = current_attempt_record(
            args.tid,
            ledger_read(repo.ledger_path, repo=repo),
        )
        if record and record["state"] == "running":
            owner = record.get("owner_id")
            if not owner or owner != getattr(args, "owner_id", None):
                problems.append("执行权未领取或 owner_id 不匹配；--owner-id 须与 run-begin 领取的 owner_id 一致（未 claim 的现场先按 recovery 补 claim）")

    print(f"# preflight {args.tid}")
    if source_ref:
        print(f"  source_ref: {source_ref}")
    for line in warnings:
        print(f"  WARN : {line}")
    for line in problems:
        print(f"  FAIL : {line}")
    if problems:
        print(f"\npreflight=FAIL（{len(problems)} 项）；修复后重跑")
        sys.exit(1)
    print(f"\npreflight=PASS{f'（{len(warnings)} 条警告）' if warnings else ''}")

def _require_acs_checked(task_md_path: Path, *, repo) -> None:
    if not task_md_path.is_file():
        return
    from .documents import extract_ac_statuses
    ac_statuses = extract_ac_statuses(task_md_path.read_text(encoding="utf-8"))
    if not ac_statuses:
        sys.exit(f"finish=FAIL：{repo.rel(task_md_path)} 验收标准未定义任何 AC")
    uncompleted = [ac_id for ac_id, checked in ac_statuses if not checked]
    if uncompleted:
        sys.exit(
            f"finish=FAIL：{repo.rel(task_md_path)} 存在未完成 AC（未打勾）：{', '.join(uncompleted)}"
        )


def _check_done_ready(tid: str, task_dir: Path, *, repo) -> None:
    """done 的写前检查：AC 全勾、finalization 闭环。"""
    _require_acs_checked(task_dir / "task.md", repo=repo)
    from .finalization import check_finalization
    try:
        from .validation import load_policy
        load_policy(repo.root)
        check_finalization(repo.root, tid, task_dir)
    except ValueError as error:
        sys.exit(f"finish=FAIL：{error}")


def _closed_task_front_matter(
    fm: dict, status: str, note: str | None, *, worktree_cleared: bool, repo,
    delivery_mode: str = "", resolution: str = "",
) -> dict:
    """done / dropped 收尾共用的 front matter 变更，finish 与 _close_task 共用。

    finish 在自己的 worktree 内提交，只需清空 worktree 归属；_close_task
    视 worktree 是否真实移除决定是否留 note。
    """
    closed = dict(fm)
    closed["status"] = status
    if status == "done":
        closed["delivery_mode"] = delivery_mode or "standard"
        closed["resolution"] = ""
    elif status == "dropped":
        closed["delivery_mode"] = ""
        closed["resolution"] = resolution
    if note:
        append_note(closed, note)
    if worktree_cleared:
        closed["worktree"] = ""
    else:
        append_note(closed, f"worktree 未移除：{repo.effective_worktree(closed)}")
    return closed


def _close_task(
    args, status: str, note: str | None, *, repo,
    resolution: str = "", impl_note: str | None = None,
) -> None:
    """done / dropped 收尾：原位写 front matter，所有 task 终生存储于 docs/tasks/。"""
    task, path, fm, body = load_task(args.tid, repo=repo)
    if status == "done":
        require_status(fm, "active")
        require_own_task_worktree(fm, repo=repo)
        _check_done_ready(args.tid, path.parent, repo=repo)
    elif fm["status"] in ctx.TERMINAL_STATUSES:
        sys.exit(f"{args.tid} 已是 {fm['status']}")
    elif fm["status"] == "active":
        require_own_task_worktree(fm, repo=repo)
    else:
        require_primary_worktree(repo=repo)
        if status == "dropped":
            covered = task_effective_state(args.tid, fm, repo=repo)
            if covered:
                sys.exit(
                    f"{args.tid} 在主干中为 {fm['status']}，但{covered}；"
                    "主干副本已滞后。请到对应 worktree 执行 drop，或先合并该 task 分支"
                )

    in_own_worktree = in_own_task_worktree(fm, repo=repo)
    if in_own_worktree:
        removed, wt_msg = False, (
            f"worktree {fm['worktree']} 待主仓 run-close 清理"
        )
    else:
        removed, wt_msg = remove_worktree(
            repo.effective_worktree(fm), expected_branch=fm.get("branch"), repo=repo,
            tid=args.tid,
        )

    fm = _closed_task_front_matter(
        fm, status, note, worktree_cleared=in_own_worktree or removed, repo=repo,
        resolution=resolution,
    )
    if impl_note:
        body = _append_impl_note_entry(body, impl_note)
    write_front_matter(path, fm, body)
    print(f"{args.tid} status={status}; 目录留在 {task['dir']}; {wt_msg}")
    if not removed and not in_own_worktree:
        print("WARNING: worktree 未移除，已记入 note；请手动清理", file=sys.stderr)

def _unstaged_outside(task_dirs: tuple[str, ...], *, repo) -> list[str]:
    """task 目录之外未暂存或未跟踪的非忽略路径；git 失败时 fail-closed。"""
    result = _git(["status", "--porcelain", "-z", "--untracked-files=all"], repo=repo)
    if result.returncode != 0:
        raise ctx.TaskDataError(f"git status 失败：{result.stderr.strip()}")
    fields, index, found = result.stdout.split("\0"), 0, set()
    while index < len(fields):
        entry = fields[index]
        index += 1
        if not entry:
            continue
        code, path = entry[:2], entry[3:]
        if code[0] in ("R", "C"):
            index += 1
        if any(path == item or path.startswith(item + "/") for item in task_dirs):
            continue
        if code == "??" or code[1] != " ":
            found.add(path)
    return sorted(found)


def _load_md_format():
    try:
        import md_format
    except ImportError:
        return None
    return md_format


def _markdown_paths_to_check(md_format, task_dir: Path, *, repo) -> list[str]:
    result = _git(["diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR", "--", "*.md"], repo=repo)
    if result.returncode != 0:
        sys.exit(f"finish=FAIL：无法列出已暂存 .md：{result.stderr.strip()}；零写入退出")
    rels = {
        path for path in result.stdout.split("\0")
        if path and not path.startswith(md_format.BLACKLIST_PREFIXES)
    }
    for path in task_dir.rglob("*.md"):
        rel = path.relative_to(repo.root).as_posix()
        if not rel.startswith(md_format.BLACKLIST_PREFIXES):
            rels.add(rel)
    return sorted(rels)


def _check_markdown_format(task_dir: Path, *, repo) -> None:
    md_format = _load_md_format()
    if md_format is None:
        sys.exit("finish=FAIL：缺 md_format.py，无法执行 Markdown 格式检查；零写入退出")
    rels = _markdown_paths_to_check(md_format, task_dir, repo=repo)
    if not rels:
        return
    try:
        drifted = md_format.format_paths(rels, repo=repo, check=True)
    except md_format.MdFormatError as error:
        sys.exit(f"finish=FAIL：Markdown 格式检查失败：{error}；零写入退出")
    if drifted:
        sys.exit(
            "finish=FAIL：Markdown 格式漂移："
            + ", ".join(drifted)
            + "。先运行 `python3 .repo_template/scripts/md_format.py --changed`；"
            "交付内容变化须重新 review。零写入退出"
        )


def _verify_post_commit_scope(
    review_scope: str, diff_anchor: str, task_rel: str, tid: str, *, repo,
    before_entries=None,
    ref: str = "HEAD",
) -> None:
    """提交后统一核对 review scope 重算（正常路径与所有 committed 分支共用，P1-2）。

    指纹重算失败同样 fail-closed：不回滚已产生的实现 commit，按 recovery 继续收尾。
    """
    from .monitoring import review_scope_fingerprint

    try:
        actual_scope = review_scope_fingerprint(
            diff_anchor, task_rel, ref=ref, repo=repo, before_entries=before_entries,
        )
    except ctx.TaskDataError as error:
        sys.exit(
            f"finish=FAIL：提交后 review 指纹重算失败（{error}）；HEAD 已前移不回滚，"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}`："
            "判为 review_mismatch 后用 recovery unwind 撤销实现 commit"
        )
    if actual_scope != review_scope:
        sys.exit(
            f"finish=FAIL：提交内容与 review 内容不一致（review_scope={review_scope!r}，"
            f"HEAD 重算={actual_scope!r}）；HEAD 已前移不回滚，"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}`："
            "判为 review_mismatch 后用 recovery unwind 撤销实现 commit"
        )


def _read_and_validate_message_file(message_file: str, task_dir: Path) -> Path:
    """校验 --message-file 不位于 task 目录、不是软链且非空（L210 安全边界）。"""
    raw_message = Path(os.path.abspath(os.path.expanduser(message_file)))
    task_dir_abs = Path(os.path.abspath(task_dir))
    if raw_message == task_dir_abs or task_dir_abs in raw_message.parents:
        sys.exit(
            f"finish=FAIL：--message-file {message_file} 位于当前 task 目录内，"
            "会被一并提交；移到仓外或 .scratch/。零写入退出"
        )
    if raw_message.is_symlink():
        sys.exit(
            f"finish=FAIL：--message-file {message_file} 是软链，拒绝；"
            "改用仓外真实文件。零写入退出"
        )
    message_path = raw_message.resolve()
    task_dir_resolved = task_dir_abs.resolve()
    if message_path == task_dir_resolved or task_dir_resolved in message_path.parents:
        sys.exit(
            f"finish=FAIL：--message-file {message_file} 解析后仍位于当前 task 目录内，"
            "会被一并提交；移到仓外或 .scratch/。零写入退出"
        )
    try:
        message = message_path.read_text(encoding="utf-8")
    except OSError as error:
        sys.exit(f"finish=FAIL：无法读取 --message-file {message_file}（{error}）")
    if not message.strip():
        sys.exit(f"finish=FAIL：--message-file {message_file} 为空；写入实现 commit message")
    return message_path


def _ensure_clean_delivery_staging(task_rel: str, *, repo) -> None:
    """除当前 task 目录外，所有交付文件必须已 git add 暂存且无未跟踪环境软链。"""
    loose = _unstaged_outside((task_rel,), repo=repo)
    if not loose:
        return
    from .worktrees import find_unignored_env_symlinks
    env_symlinks = find_unignored_env_symlinks(repo.root, loose)
    if env_symlinks:
        details = "\n".join(
            f"- {path}：命中规则 {rule}（因尾斜杠 '/' 仅忽略真实目录，未忽略同名软链）"
            for path, rule in env_symlinks.items()
        )
        sys.exit(
            f"finish=FAIL：检测到未被忽略的环境软链：\n{details}\n"
            "处理方式：\n"
            "1. 若为本地环境资产：在 .gitignore 或 info/exclude 中补充不带尾斜杠的精准规则（如 "
            + ", ".join(f"/{p}" for p in env_symlinks)
            + "），或在主仓 .worktreeinclude 中声明；\n"
            "2. 若为代码交付物：请执行 git add 暂存该软链。\n"
            "零写入退出"
        )
    shown = ", ".join(loose[:8]) + (f" 等共 {len(loose)} 项" if len(loose) > 8 else "")
    sys.exit(
        f"finish=FAIL：存在未暂存或未跟踪的非忽略文件：{shown}。"
        "交付文件先 `git add` 暂存（`git add -N` 不算暂存）；临时文件删除或移入 .scratch/；"
        "message file 放在仓外或 .scratch/。零写入退出"
    )


_PURE_DOC_EXTENSIONS = frozenset({".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc"})
_PURE_DOC_EXACT_NAMES = frozenset({".gitkeep", "LICENSE", "COPYING", "README", "CHANGELOG"})


def _is_doc_only_delivery_path(rel_path: str) -> bool:
    """严格按文档后缀/精确文件名判定纯文档，不放行 docs/ 内脚本、配置或 README_*.py 等代码文件。"""
    p = Path(rel_path)
    return p.suffix.lower() in _PURE_DOC_EXTENSIONS or p.name in _PURE_DOC_EXACT_NAMES


def _validate_live_e2e_evidence(
    tid: str, task_rel: str, summary: dict, policy: dict[str, str], *, repo
) -> None:
    """配置了 live_verify_guide 且含非文档交付时，要求实景声明与非空证据清单。"""
    if not policy.get("live_verify_guide"):
        return
    staged_res = _git(["diff", "--cached", "--name-only", "-z", "HEAD", "--"], repo=repo)
    if staged_res.returncode != 0:
        sys.exit(f"finish=FAIL：无法检查已暂存交付路径：{staged_res.stderr.strip()}；零写入退出")
    owner_prefix = task_rel.rstrip("/") + "/"
    delivered = [
        p for p in staged_res.stdout.split("\0")
        if p and p != task_rel and not p.startswith(owner_prefix)
    ]
    non_doc = [p for p in delivered if not _is_doc_only_delivery_path(p)]
    if not non_doc:
        return
    blackbox_claim = summary["blackbox"]
    if "纯文档" in blackbox_claim or "无运行时变更" in blackbox_claim:
        sys.exit(
            f"finish=FAIL：本次交付包含非文档变更（{', '.join(non_doc[:5])}），"
            f"但 `- 黑盒：` 仍声明为纯文档/无运行时变更（{blackbox_claim!r}）；"
            f"请按 docs/blueprint/testing.md 的 live_verify_guide 执行端到端实景验效并将证据落盘至 .scratch/e2e_{tid}/。零写入退出"
        )
    if not summary.get("evidence"):
        sys.exit(f"finish=FAIL：请在 `- 证据：` 下逐行列出 .scratch/e2e_{tid}/ 内的相对文件路径；零写入退出")


def _finish_prechecks(args) -> dict:
    """finish 的全部前置检查；任何一项失败都在写入前 sys.exit，零写入。"""
    repo = args.repo
    from .attempts import current_attempt_record, resolve_identity
    from .ledger import ledger_read
    from .monitoring import (
        allowed_new_draft_task_dirs,
        build_handoff,
        git_index_entries,
        read_verification_summary,
        review_scope_fingerprint,
        validate_legacy_disposition_refs,
    )
    from repo_domain.errors import ReviewDataError
    from repo_persistence.review_document import legacy_follow_up_refs
    from repo_services.review_service import evaluate_review
    from .store import scan_tasks, scan_tasks_at_ref
    from .validation import ValidationError, load_policy

    tid = args.tid
    task, path, fm, body = load_task(tid, repo=repo)
    require_status(fm, "active")
    require_own_task_worktree(fm, repo=repo)
    task_dir = path.parent
    message_path = _read_and_validate_message_file(args.message_file, task_dir)

    in_progress = in_progress_git_operations(root=repo.root, repo=repo)
    if in_progress:
        sys.exit(
            f"finish=FAIL：当前存在未完成的 Git 操作（{', '.join(in_progress)}）；"
            "先完成或中止该操作后再 finish。零写入退出"
        )

    # 1. 严格 preflight（等价 preflight --require-verified --owner-id）
    try:
        cmd_preflight(argparse.Namespace(
            tid=tid, allow_todo=False, creation=False, ref=None,
            require_verified=True, owner_id=args.owner_id, repo=repo,
        ))
    except SystemExit as stop:
        if stop.code not in (0, None):
            sys.exit("finish=FAIL：严格 preflight 未通过（见上）；零写入退出")
        raise

    # 2. AC 全部打勾 + finalization 闭环
    _check_done_ready(tid, task_dir, repo=repo)

    # 3. 核心资产所有权校验：diff_anchor 与本次完整交付候选；owner 只能是当前 tid 目录（放行纯新增合法 draft 旁支）
    from .monitoring import git_tree_entries, git_worktree_entries, validate_task_core_asset_changes
    before_entries = git_tree_entries(fm["diff_anchor"], repo=repo)
    after_entries = git_worktree_entries(repo.root, repo=repo)
    try:
        validate_task_core_asset_changes(
            before_entries,
            after_entries,
            {task_dir.name},
            blob_reader=lambda rel, _oid: (repo.root / rel).read_text(encoding="utf-8"),
        )
    except ctx.TaskDataError as error:
        sys.exit(f"finish=FAIL：{error}；零写入退出")

    # 4. Markdown 零写入格式检查（含已暂存 .md 与当前 task 目录）
    _check_markdown_format(task_dir, repo=repo)

    # 5. 除 finish 自身改动的 task 目录外，交付文件须已暂存且无未跟踪文件
    _ensure_clean_delivery_staging(task["dir"], repo=repo)
    head = _get_head(repo=repo)
    if head != fm.get("diff_anchor"):
        sys.exit(
            f"finish=FAIL：HEAD {head[:12]} 不是 diff_anchor {str(fm.get('diff_anchor'))[:12]}；"
            "finish 之前不得创建中间 commit，实现 commit 由 finish 提交。零写入退出"
        )
    if not fm.get("spec_source_sha"):
        sys.exit("finish=FAIL：spec_source_sha 缺失或为空；零写入退出")

    # 5b. 提前校验验证摘要与实景 E2E 证据（确保空值/占位错误优先于 stale 指纹提示）
    try:
        policy = load_policy(repo.root)
        summary = read_verification_summary(body, root=repo.root, tid=tid)
    except (ValidationError, ctx.TaskDataError) as error:
        sys.exit(f"finish=FAIL：{error}；零写入退出")
    _validate_live_e2e_evidence(tid, task["dir"], summary, policy, repo=repo)

    # 6. review 门禁
    scope = review_scope_fingerprint(
        fm.get("diff_anchor", ""), task["dir"], repo=repo, before_entries=before_entries,
        evidence=summary.get("evidence", {}),
    )
    try:
        review = evaluate_review(task_dir, fm, scope or None)
    except (ReviewDataError, ctx.TaskDataError) as error:
        sys.exit(f"finish=FAIL：review 门禁无法评估：{error}")
    if review["overall"] != "PASS":
        sys.exit(
            f"finish=FAIL：review 门禁未通过 overall={review['overall']} "
            f"review_scope={review['review_scope']} "
            f"missing_disposition={review['missing_disposition'] or '-'} "
            f"ac_review={review['ac_review']} "
            f"ac_review_detail={review['ac_review_detail']} "
            f"next_action={review['next_action']}；零写入退出"
        )

    # 7. 身份与执行权：execution_context 与主仓 ledger 一致，且 owner 持有 running attempt
    try:
        attempt, execution_id = resolve_identity(tid, repo=repo)
        ledger = repo.ledger_path
        record = current_attempt_record(tid, ledger_read(ledger, tid=tid, repo=repo))
    except ctx.TaskDataError as error:
        sys.exit(f"finish=FAIL：{error}；零写入退出")
    if record["state"] != "running" or record.get("owner_id") != args.owner_id:
        sys.exit(
            f"finish=FAIL：attempt={attempt} state={record['state']!r} "
            f"owner_id={record.get('owner_id')!r}，与 --owner-id 不符；零写入退出"
        )

    # 8. 校验最后一轮遗留 fix_ref 并机器生成 handoff.json（progress.md 验证摘要为空或仍是占位时拒绝）
    try:
        legacy_refs = legacy_follow_up_refs(path)
        if legacy_refs:
            staged_entries = git_index_entries(repo.root)
            allowed_drafts = allowed_new_draft_task_dirs(
                before_entries,
                staged_entries,
                {task_dir.name},
                blob_reader=lambda rel, _oid: (repo.root / rel).read_text(encoding="utf-8"),
            )
            base_tasks = {t["tid"]: t for t in scan_tasks_at_ref(head, repo=repo)}
            primary_tasks = {
                t["tid"]: t for t in scan_tasks(repo=repo.primary_context)
            }
            validated_legacy = validate_legacy_disposition_refs(
                tid,
                legacy_refs,
                allowed_new_draft_tids={name.split("_", 1)[0] for name in allowed_drafts},
                existing_tasks={**base_tasks, **primary_tasks},
                allow_existing_done=False,
            )
        else:
            validated_legacy = []
        handoff = build_handoff(
            tid=tid, attempt=attempt, execution_id=execution_id, branch=fm["branch"],
            base_sha=head, spec_source_sha=fm["spec_source_sha"],
            review_scope=scope, summary=summary, root=repo.root,
            owner_dir_name=task_dir.name,
            extra_follow_ups=validated_legacy,
        )
    except (ReviewDataError, ctx.TaskDataError) as error:
        sys.exit(f"finish=FAIL：{error}；零写入退出")
    return {
        "args": args, "message_path": message_path, "note_path": path, "task_dir": task_dir,
        "task_rel": task["dir"], "handoff": handoff, "diff_anchor": head,
        "review_scope": scope, "before_entries": before_entries,
    }


def _accept_finish_txn(
    worktree: Path,
    transaction: dict,
    *,
    accept_tree_drift: bool = False,
    drift_reason: str = "",
    repo=None,
    before_entries=None,
    _verified_commit_sha: str | None = None,
) -> tuple[str, list[str]]:
    """所有 committed 收尾共享验证顺序；任一验证失败都保留 journal 和快照。"""
    from .commit_txn import finalize, verify_committed_tree

    worktree_resolved = worktree.resolve()
    worktree_repo = (
        repo
        if repo is not None and repo.root.resolve() == worktree_resolved
        else ctx.RepoContext.for_root(worktree)
    )
    if transaction.get("delivery_mode", "standard") == "standard":
        _verify_post_commit_scope(
            transaction["review_scope"], transaction["diff_anchor"], transaction["task_rel"], transaction["tid"],
            repo=worktree_repo,
            before_entries=before_entries,
            ref=_verified_commit_sha or "HEAD",
        )
    commit_sha, drifted = verify_committed_tree(
        worktree,
        transaction,
        accept_tree_drift=accept_tree_drift,
        _verified_commit_sha=_verified_commit_sha,
    )
    if accept_tree_drift and drifted:
        clean_reason = drift_reason.strip()
        if not clean_reason:
            raise ctx.TaskDataError("--accept-tree-drift 必须提供非空 --reason 说明人工核验依据")
        shown = ",".join(drifted[:10]) + (f"(+{len(drifted) - 10})" if len(drifted) > 10 else "")
        append_audit(
            "finish_txn_accept_drift",
            tid=transaction["tid"],
            fr=transaction["expected_tree"][:12],
            to=commit_sha[:12],
            reason=f"mode={transaction['delivery_mode']} paths={shown} | {clean_reason}",
            repo=repo or worktree_repo,
        )
    finalize(worktree)
    return commit_sha, drifted


def _settle_finish_txn_failure(worktree: Path, txn: dict, tid: str, reason: str) -> None:
    """依据 Git 实际状态决定恢复或保留现场；禁止在结果未知时自动回滚。"""
    from .commit_txn import judge, mark_phase, rollback

    verdict, detail = judge(worktree, txn)
    if verdict == "committed":
        # committed 退出前统一完成验证并清理已完成事务，
        # 避免 journal 残留形成 recovery/run-close 互锁（P1-2）。
        mark_phase(worktree, txn, "committed")
        try:
            _accept_finish_txn(worktree, txn)
        except ctx.TaskDataError as error:
            sys.exit(
                f"finish=FAIL：{reason}\n提交已产生（{detail}）；"
                f"提交事务清理失败（{error}），不回滚，"
                f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 核对并继续收尾；"
                f"收尾完成后用 recovery txn-clear {tid} 清理"
            )
        sys.exit(
            f"finish=FAIL：{reason}\n提交已产生（{detail}）；不回滚，"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 核对并继续收尾"
        )
    if verdict == "unknown":
        sys.exit(
            f"finish=FAIL：{reason}\n提交结果未知（{detail}）；已保留 journal 与现场，"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 判定，禁止盲目重试"
        )
    try:
        problems = rollback(worktree, txn)
    except ctx.TaskDataError as error:
        sys.exit(
            f"finish=FAIL：{reason}\n回滚被拒绝（{error}）；已保留 journal 与现场，"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 判定，禁止盲目重试"
        )
    if problems:
        sys.exit(
            f"finish=FAIL：{reason}\n回滚未完成：{'；'.join(problems)}。"
            f"现场不一致，运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 判定，"
            "勿重复 finish"
        )
    sys.exit(f"finish=FAIL：{reason}\nfinish 自身写入已全部回滚（progress.md、handoff.json、暂存）")


def _settle_stale_finish_txn(tid: str, *, repo) -> None:
    """start/finish 前置：处理遗留提交事务，幂等判定并恢复或阻断（A01）。"""
    from .commit_txn import judge, load, rollback
    from .git_ops import worktree_paths

    worktree = repo.root.resolve()
    if str(worktree) not in worktree_paths(repo=repo):
        return
    try:
        existing = load(worktree)
    except ctx.TaskDataError as error:
        sys.exit(f"finish=FAIL：{error}；运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}`")
    if existing is None:
        return
    if existing.get("tid") != tid:
        sys.exit(
            f"finish=FAIL：当前 worktree 存在 {existing.get('tid')} 的提交事务残留；"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {existing.get('tid')}`"
        )
    verdict, detail = judge(worktree, existing)
    if verdict == "committed":
        # committed 统一完成 scope 重算，再给出收尾/清理出口（P1-2）。
        _accept_finish_txn(worktree, existing)
        sys.exit(
            f"finish=FAIL：上次提交已产生并验证、事务已清理（{detail}）；不重复提交，"
            f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 继续收尾"
        )
    if verdict == "rollback_safe":
        problems = rollback(worktree, existing)
        if problems:
            sys.exit(
                f"finish=FAIL：恢复上次提交事务失败：{'；'.join(problems)}；"
                f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}`"
            )
        print("提示：已幂等回滚上次中断的提交事务，继续本次 finish", file=sys.stderr)
        return
    sys.exit(
        f"finish=FAIL：上次提交事务结果未知（{detail}）；保留现场，"
        f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 判定，禁止盲目重试"
    )


@control_locked
def _finish_direct_locked(args) -> None:
    """主仓 main 直修收尾：draft -> done[delivery_mode=direct] + 持久事务单次 commit；失败按事务语义恢复。"""
    from .commit_txn import (
        begin, find_committed_sha, judge, mark_phase, stage, write_file, run_git_commit,
        txn_lock_path,
    )
    from .finalization import check_finalization
    from .locks import file_lock
    from .monitoring import (
        build_direct_handoff,
        git_tree_entries,
        git_worktree_entries,
        validate_task_core_asset_changes,
    )
    from .validation import ValidationError, load_policy

    repo = args.repo
    tid = args.tid
    if not ctx.TID_RE.fullmatch(tid):
        sys.exit(f"finish=FAIL：tid 非法：{tid!r}（须四位 t0001~t9999）；零写入退出")
    if getattr(args, "owner_id", None):
        sys.exit("finish=FAIL：--direct 主仓直修不使用 --owner-id；零写入退出")
    require_primary_worktree(repo=repo)
    expected_default = default_branch(repo=repo)
    current_branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], repo=repo)
    if current_branch.returncode != 0 or current_branch.stdout.strip() != expected_default:
        sys.exit(
            f"finish=FAIL：--direct 只能在主仓默认分支 {expected_default!r} 执行"
            f"（当前 {current_branch.stdout.strip()!r}）；零写入退出"
        )

    primary = repo.primary_root.resolve()
    with file_lock(txn_lock_path(primary)):
        _settle_stale_finish_txn(tid, repo=repo)
        in_progress = in_progress_git_operations(root=primary, repo=repo)
        if in_progress:
            sys.exit(
                f"finish=FAIL：当前存在未完成的 Git 操作（{', '.join(in_progress)}）；"
                "先完成或中止该操作后再 finish --direct。零写入退出"
            )

        task, path, fm, body = load_task(tid, repo=repo)
        require_status(fm, "draft")
        covered = task_effective_state(tid, fm, repo=repo)
        if covered:
            sys.exit(f"finish=FAIL：{tid} {covered}；main 副本状态冲突，零写入退出")
        if _task_branch_names(tid, repo=repo):
            sys.exit(f"finish=FAIL：{tid} 存在同名本地分支；--direct 仅用于无分支草稿直修，零写入退出")
        wt_rel = repo.worktree_rel(tid)
        wt_abs = (repo.primary_root / wt_rel).resolve()
        if str(wt_abs) in worktree_paths(repo=repo) or wt_abs.exists():
            sys.exit(f"finish=FAIL：{tid} 存在 worktree {wt_rel}；零写入退出")

        task_dir = path.parent
        if (task_dir / "handoff.json").exists() or (task_dir / "handoff.json").is_symlink():
            sys.exit(f"finish=FAIL：{repo.rel(task_dir / 'handoff.json')} 已存在；零写入退出")
        message_path = _read_and_validate_message_file(args.message_file, task_dir)
        spec_path = task_dir / "task.md"
        if not spec_path.is_file():
            sys.exit(f"finish=FAIL：缺 {repo.rel(spec_path)}；零写入退出")
        spec_text = spec_path.read_text(encoding="utf-8")
        if has_contract_section(spec_text):
            sys.exit(
                f"finish=FAIL：{tid} 的 task.md 已包含 ## 契约区，不能走 --direct 直修；"
                f"请走 promote {tid} + /task-todo-run 标准通道。零写入退出"
            )
        draft_problems, _ = validate_draft_task_documents(spec_text, body)
        if draft_problems:
            sys.exit("finish=FAIL：" + "；".join(draft_problems) + "；零写入退出")
        try:
            policy = load_policy(repo.root)
            check_finalization(repo.root, tid, task_dir)
        except (ValidationError, ValueError) as error:
            sys.exit(f"finish=FAIL：{error}；零写入退出")

        before_entries = git_tree_entries("HEAD", repo=repo)
        after_entries = git_worktree_entries(repo.root, repo=repo)
        try:
            validate_task_core_asset_changes(
                before_entries,
                after_entries,
                {task_dir.name},
                blob_reader=lambda rel, _oid: (repo.root / rel).read_text(encoding="utf-8"),
            )
        except ctx.TaskDataError as error:
            sys.exit(f"finish=FAIL：{error}；零写入退出")

        _check_markdown_format(task_dir, repo=repo)
        _ensure_clean_delivery_staging(task["dir"], repo=repo)

        head = _get_head(repo=repo)
        from .monitoring import read_verification_summary
        try:
            summary = read_verification_summary(body, root=repo.root, tid=tid)
        except ctx.TaskDataError as error:
            sys.exit(f"finish=FAIL：{error}；零写入退出")
        _validate_live_e2e_evidence(tid, task["dir"], summary, policy, repo=repo)
        try:
            handoff = build_direct_handoff(
                tid=tid, base_sha=head, summary=summary, root=repo.root,
                owner_dir_name=task_dir.name,
            )
        except ctx.TaskDataError as error:
            sys.exit(f"finish=FAIL：{error}；零写入退出")

        txn = begin(
            primary, tid=tid, attempt=0, execution_id="",
            branch=expected_default, diff_anchor=head, review_scope="",
            task_rel=task["dir"], message_file=str(message_path),
            delivery_mode="direct",
        )
        try:
            new_fm = _closed_task_front_matter(
                fm, "done", None, worktree_cleared=True, repo=repo,
                delivery_mode="direct",
            )
            new_body = _append_impl_note_entry(
                body, f"finished: draft -> done (delivery_mode=direct; base={head[:12]})"
            )
            write_file(primary, txn, ctx.PROGRESS_FILE, dump_front_matter(new_fm) + "\n" + new_body)
            write_file(
                primary, txn, "handoff.json",
                json.dumps(handoff, ensure_ascii=False, indent=2) + "\n",
            )
            stage(primary, txn)
            committed = run_git_commit(primary, str(message_path))
        except (SystemExit, OSError, ctx.TaskDataError, subprocess.SubprocessError) as error:
            detail = error.code if isinstance(error, SystemExit) else error
            _settle_finish_txn_failure(primary, txn, tid, str(detail))
        if committed.returncode != 0:
            detail = (committed.stderr.strip() or committed.stdout.strip())[-1500:]
            _settle_finish_txn_failure(
                primary, txn, tid,
                f"git commit 失败（pre-commit / commit-msg hook 拒绝或其它原因）：\n{detail}",
            )
        verdict, detail = judge(primary, txn)
        if verdict != "committed":
            sys.exit(
                f"finish=FAIL：提交无法认领（{detail}）；保留 journal 与快照，"
                f"运行 `python3 .repo_template/scripts/task.py recovery inspect {tid}` 核查"
            )
        mark_phase(primary, txn, "committed")
        try:
            _accept_finish_txn(primary, txn, repo=repo)
        except ctx.TaskDataError as error:
            hint = (
                ""
                if "recovery txn-clear" in str(error)
                else f"；运行 `python3 .repo_template/scripts/task.py recovery txn-clear {tid}`"
            )
            sys.exit(f"finish=FAIL：直修提交已验证，事务清理失败（{error}）{hint}")
        print(f"finish=OK {tid} mode=direct commit={_get_head(repo=repo)}")


def cmd_finish(args):
    """done 原子收尾：标准 worktree 提交事务，或 --direct 主仓草稿直修单提交。"""
    if getattr(args, "direct", False):
        _finish_direct_locked(args)
        return
    if not (getattr(args, "owner_id", None) or "").strip():
        sys.exit("finish=FAIL：标准通道 finish 必须传 --owner-id（主仓直修请传 --direct）")
    _finish_standard_locked(args)


@control_locked
def _finish_standard_locked(args) -> None:
    """标准通道收尾与其它控制面写命令同域互斥（控制锁外层、txn 锁内层，与 direct 同序）。"""
    from .commit_txn import (
        begin, find_committed_sha, judge, mark_phase, stage, write_file, run_git_commit,
        txn_lock_path,
    )
    from .locks import file_lock

    repo = args.repo
    tid = args.tid
    if not ctx.TID_RE.fullmatch(tid):
        sys.exit(f"finish=FAIL：tid 非法：{tid!r}（须四位 t0001~t9999）；零写入退出")
    worktree = repo.root.resolve()
    # settle → precheck → begin → commit → finalize 全程互斥，消除 TOCTOU（DS L209）。
    with file_lock(txn_lock_path(worktree)):
        # 遗留提交事务必须先于任何前置检查处理：现场可能处于半写状态。
        _settle_stale_finish_txn(tid, repo=repo)
        plan = _finish_prechecks(args)
        message_path = plan["message_path"]

        attempt, execution_id = plan["handoff"]["attempt"], plan["handoff"]["execution_id"]
        txn = begin(
            worktree, tid=tid, attempt=attempt, execution_id=execution_id,
            branch=plan["handoff"]["branch"], diff_anchor=plan["diff_anchor"],
            review_scope=plan["review_scope"], task_rel=plan["task_rel"],
            message_file=str(message_path),
            delivery_mode="standard",
        )

        try:
            fm, body = parse_front_matter(plan["note_path"])
            fm = _closed_task_front_matter(
                fm, "done", None, worktree_cleared=True, repo=repo,
                delivery_mode="standard",
            )
            write_file(worktree, txn, ctx.PROGRESS_FILE, dump_front_matter(fm) + "\n" + body)
            write_file(
                worktree, txn, "handoff.json",
                json.dumps(plan["handoff"], ensure_ascii=False, indent=2) + "\n",
            )
            stage(worktree, txn)
            committed = run_git_commit(worktree, str(message_path))
        except (SystemExit, OSError, ctx.TaskDataError, subprocess.SubprocessError) as error:
            detail = error.code if isinstance(error, SystemExit) else error
            _settle_finish_txn_failure(worktree, txn, tid, str(detail))
        if committed.returncode != 0:
            detail = (committed.stderr.strip() or committed.stdout.strip())[-1500:]
            _settle_finish_txn_failure(
                worktree, txn, tid,
                f"git commit 失败（pre-commit / commit-msg hook 拒绝或其它原因）：\n{detail}",
            )
        committed_sha, detail = find_committed_sha(worktree, txn)
        if committed_sha is None:
            _, jdetail = judge(worktree, txn)
            sys.exit(f"finish=FAIL：提交无法认领（{detail or jdetail}）；保留 journal 与快照，按 recovery inspect {tid} 核查")
        mark_phase(worktree, txn, "committed")
        try:
            _accept_finish_txn(
                worktree,
                txn,
                repo=repo,
                before_entries=plan["before_entries"],
                _verified_commit_sha=committed_sha,
            )
        except ctx.TaskDataError as error:
            hint = (
                ""
                if "recovery txn-clear" in str(error)
                else f"；运行 `python3 .repo_template/scripts/task.py recovery txn-clear {tid}`"
            )
            sys.exit(f"finish=FAIL：实现提交已验证，事务清理失败（{error}）{hint}")
        print(f"finish=OK {tid} commit={committed_sha}")

@control_locked
def cmd_drop(args):
    repo = args.repo
    if not ctx.TID_RE.fullmatch(args.tid):
        sys.exit(f"tid 非法：{args.tid!r}")
    resolution = getattr(args, "resolution", None)
    if resolution not in ctx.VALID_DROP_RESOLUTIONS:
        sys.exit(f"drop --resolution 非法：{resolution!r}（须为 {ctx.VALID_DROP_RESOLUTIONS}）")
    reason = (args.reason or "").strip()
    if not reason:
        sys.exit("drop 必须提供非空 --reason")
    references = task_schedule_references(args.tid, repo=repo)
    if references:
        sys.exit(
            f"{args.tid} 仍被调度图引用：{', '.join(references)}；"
            "先用 task.py edit 清理依赖/冲突引用后再 drop"
        )
    _close_task(
        args,
        "dropped",
        f"dropped({resolution}): {reason}",
        repo=repo,
        resolution=resolution,
        impl_note=f"dropped ({resolution}): {reason}",
    )

@control_locked
def cmd_rewind(args):
    from .attempts import current_attempt_record, overlapping_attempts, rewind_attempt
    from .control import _resolve_session_id, _unbind_statusline
    from .ledger import ledger_read

    repo = args.repo
    if not ctx.TID_RE.fullmatch(args.tid):
        sys.exit(f"tid 非法：{args.tid!r}")
    reason = (args.reason or "").strip()
    if not reason:
        sys.exit("rewind 必须提供非空 --reason")
    task, path, fm, body = load_task(args.tid, repo=repo)
    primary_fm = dict(fm)
    primary_body = body
    worktree_rel = repo.effective_worktree(fm)
    worktree = (repo.root / worktree_rel).resolve()

    # 新 run-begin 不回写 main；从主仓 rewind 时读取登记 worktree 中的 active/dropped 状态。
    from_worktree = False
    if fm["status"] == "todo" and str(worktree) in worktree_paths(repo=repo):
        worktree_note = worktree / task["dir"] / ctx.PROGRESS_FILE
        if worktree_note.is_file():
            worktree_fm, worktree_body = parse_front_matter(worktree_note)
            if worktree_fm.get("status") in ("active", "dropped"):
                fm = worktree_fm
                body = worktree_body
                from_worktree = True

    effective = fm["status"]
    recorded = primary_fm["status"]
    if effective in ("draft", "parked"):
        sys.exit(f"{args.tid} 已是 {effective}，无可撤回")

    if effective == "todo":
        require_primary_worktree(repo=repo)
        requested_to = getattr(args, "to", None)
        if requested_to is not None and requested_to != "todo":
            sys.exit(f"{args.tid} 当前已是 todo，账本补闭合仅支持目标 todo；收到 --to {requested_to!r}")
        events = ledger_read(tid=args.tid, repo=repo)
        current_record = current_attempt_record(args.tid, events)
        if current_record is None or current_record["state"] == "rewound":
            sys.exit(f"{args.tid} 已是 {effective}，无可撤回")
        if overlapping_attempts(args.tid, events):
            sys.exit(
                f"rewind 拒绝：{args.tid} 存在 overlapping attempt；"
                f"请先运行 `python3 .repo_template/scripts/task.py recovery inspect {args.tid}` 核查"
            )
        report = current_record.get("report") or {}
        if (
            current_record["state"] == "integrated"
            or current_record.get("terminal_status") == "completed"
            or report.get("status") == "done"
        ):
            sys.exit(
                f"rewind 拒绝：{args.tid} 当前 attempt={current_record['attempt']} 已完成或已集成，禁止 rewind"
            )
        residual_branches = _task_branch_names(args.tid, repo=repo)
        if residual_branches:
            sys.exit(
                f"rewind 拒绝：{args.tid} 仍存在本地分支 {', '.join(residual_branches)}；"
                "请先核查该分支是否含需保留提交并手动处理后再补闭合账本"
            )
        if os.path.lexists(repo.primary_root / worktree_rel) or str(worktree) in worktree_paths(repo=repo):
            sys.exit(
                f"rewind 拒绝：{args.tid} 仍存在 worktree 路径 {worktree_rel}；"
                f"请先运行 `python3 .repo_template/scripts/task.py recovery inspect {args.tid}` 核查"
            )
        if not args.yes:
            print(
                f"WARNING: {args.tid} 主仓已为 todo 且无 worktree/分支，但账本留有未撤回 "
                f"attempt #{current_record['attempt']}（state={current_record['state']}）；"
                "继续将把该 attempt 记账为 rewound（后续 run-begin 将分配新 attempt）。继续？(y/N)",
                file=sys.stderr,
            )
            try:
                answer = input()
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                sys.exit("rewind aborted by user")
        rewind_attempt(
            args.tid,
            from_status="todo",
            to_status="todo",
            reason=reason,
            branch_retained=False,
            repo=repo,
        )
        session_id = _resolve_session_id(None)
        if session_id:
            _unbind_statusline(repo, current_record.get("owner_id", ""), args.tid, session_id)
        try:
            append_audit(
                "rewind",
                tid=args.tid,
                fr=f"ledger:{current_record['state']}",
                to="todo",
                reason=reason,
                repo=repo,
            )
        except ctx.TaskDataError as error:
            sys.exit(
                f"rewind 账本已闭合（attempt #{current_record['attempt']} -> rewound），"
                f"但审计写入失败（{error}）；请人工补记审计"
            )
        print(
            f"{args.tid} status=todo (rewound ledger attempt #{current_record['attempt']} -> rewound)"
        )
        return

    targets = ctx.REWIND_TARGETS.get(effective)
    if targets is None:
        sys.exit(
            f"{args.tid} status={effective}；rewind 只处理 {tuple(ctx.REWIND_TARGETS)}。"
            "done 不可 rewind；review 失效的修复见 recovery"
            "（amend 补审进同一实现 commit），禁止 rewind/reserve 新 attempt。"
        )
    requested_to = getattr(args, "to", None)
    if requested_to is not None and requested_to not in targets:
        sys.exit(f"{args.tid} status={effective} 只能 rewind 到 {targets}；收到 --to {requested_to!r}")

    require_primary_worktree(repo=repo)

    # 删 worktree/分支前先校验账本完整性与可撤回门禁（fail-closed）
    events = ledger_read(tid=args.tid, repo=repo)
    if overlapping_attempts(args.tid, events):
        sys.exit(
            f"rewind 拒绝：{args.tid} 存在 overlapping attempt；"
            f"请先运行 `python3 .repo_template/scripts/task.py recovery inspect {args.tid}` 核查"
        )
    current_record = current_attempt_record(args.tid, events)
    if current_record is not None:
        if current_record["state"] == "integrated":
            sys.exit(f"rewind 拒绝：{args.tid} 当前 attempt={current_record['attempt']} 已 integrated，禁止 rewind")
        report = current_record.get("report") or {}
        if current_record.get("terminal_status") == "completed" or report.get("status") == "done":
            sys.exit(
                f"rewind 拒绝：{args.tid} 当前 attempt={current_record['attempt']} 已完成（completed/done），禁止 rewind；"
                "未合入主干的修复请走 recovery reopen"
            )

    has_wt_or_branch = (
        effective == "active"
        or from_worktree
        or bool(fm.get("branch"))
        or bool(fm.get("worktree"))
        or (bool(worktree_rel) and str(worktree) in worktree_paths(repo=repo))
    )

    spec_path = path.parent / "task.md"
    spec_text_primary = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
    if effective == "active":
        target = "todo"
    else:
        # dropped：根据目标契约完整性差异化判定 draft / todo
        contract_ok = False
        contract_problems: list[str] = []
        if has_contract_section(spec_text_primary):
            contract_problems, _ = validate_task_documents(
                spec_text_primary, primary_body if from_worktree else body,
                creation=True, repo=repo,
            )
            contract_ok = not contract_problems
        if requested_to is None:
            target = "todo" if contract_ok else "draft"
        else:
            target = requested_to
            if target == "todo" and not contract_ok:
                detail = (
                    "；".join(contract_problems) if contract_problems
                    else "task.md 缺 ## 契约区，仅含草稿结构"
                )
                sys.exit(
                    f"rewind=FAIL：{args.tid} 不具备完整合法契约，只能 rewind 到 draft（原因：{detail}）"
                )

    wt_msg = ""
    retained_note = ""
    ledger_closed = False
    if has_wt_or_branch:
        branch = fm.get("branch", "")
        registered_branch = worktree_paths(repo=repo).get(str(worktree))
        if str(worktree) in worktree_paths(repo=repo):
            if branch and registered_branch and registered_branch != branch:
                sys.exit(
                    f"{worktree_rel} 登记分支为 {registered_branch!r}，"
                    f"与 {args.tid} front matter 分支 {branch!r} 不符；"
                    "拒绝强制移除其他分支的 worktree"
                )
        dirty = porcelain_entries(worktree, repo=repo) if worktree.is_dir() else []
        anchor = fm.get("diff_anchor", "")
        own_commits = False
        if branch and anchor:
            r = _git(["rev-list", "--count", f"{anchor}..{branch}"], repo=repo)
            own_commits = r.returncode != 0 or r.stdout.strip() != "0"
        if (dirty or own_commits) and not args.yes:
            details = []
            if dirty:
                details.append(f"worktree 有 {len(dirty)} 项未提交改动")
            if own_commits:
                details.append(f"分支 {branch!r} 有当前 task commit")
            print(
                f"WARNING: {'；'.join(details)}；rewind 会丢弃 worktree 改动并使未合并分支游离。\n"
                f"分支 {branch!r} 将保留。恢复方式：\n"
                f"  - 继续用旧分支：git worktree add {worktree_rel} {branch}\n"
                f"  - 或删除后重来：git branch -D {branch}\n"
                "继续？(y/N)",
                file=sys.stderr,
            )
            try:
                answer = input()
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                sys.exit("rewind aborted by user")
        removed, wt_msg = discard_worktree(worktree_rel, repo=repo, tid=args.tid)
        if not removed:
            sys.exit(f"{wt_msg}\nrewind 中止：worktree 未清理时不能回到 {target}")
        branch_match = ctx.TASK_BRANCH_RE.fullmatch(branch) if branch else None
        branch_ours = bool(branch_match and branch_match.group(1) == args.tid)
        if branch and not own_commits and branch_ours:
            result = _git(["branch", "-D", branch], repo=repo)
            if result.returncode != 0:
                print(
                    f"WARNING: 删除分支 {branch!r} 失败（{result.stderr.strip()}）；"
                    f"请手动执行 git branch -D {branch}", file=sys.stderr
                )
        elif branch:
            retained_note = (
                f"分支 {branch!r} 不属于 {args.tid}，已保留待人工处理"
                if not branch_ours
                else f"分支 {branch!r} 含未合并提交，已保留待人工处理"
            )
            print(
                f"WARNING: {retained_note}；重新 run-begin 前需人工决定复用或删除"
                f"（git branch -D {branch}）",
                file=sys.stderr,
            )
        if current_record is not None and current_record["state"] != "rewound":
            rewind_attempt(
                args.tid,
                from_status=effective,
                to_status=target,
                reason=reason,
                branch_retained=bool(retained_note),
                repo=repo,
            )
            ledger_closed = True
            session_id = _resolve_session_id(None)
            if session_id:
                _unbind_statusline(repo, current_record.get("owner_id", ""), args.tid, session_id)
        fm = primary_fm
        body = primary_body

    fm["branch"] = ""
    fm["worktree"] = ""
    fm["diff_anchor"] = ""
    fm["spec_source_sha"] = ""
    fm["delivery_mode"] = ""
    fm["resolution"] = ""
    if target == "draft":
        fm["review_level"] = ""
        fm["depends_on"] = ""
        fm["conflicts_with"] = ""
    elif not fm.get("review_level"):
        fm["review_level"] = ctx.DEFAULT_REVIEW_LEVEL

    fm["status"] = target
    if effective == recorded:
        transition = f"{effective} -> {target}"
    else:
        transition = (
            f"effective={effective} -> {target}（main 记录为 {recorded}）"
        )
    note_suffix = f"；{retained_note}" if retained_note else ""
    append_note(fm, f"rewound: {transition}; {reason}{note_suffix}")
    body = _append_impl_note_entry(body, f"rewound: {transition}; {reason}{note_suffix}")
    try:
        append_audit("rewind", tid=args.tid, fr=effective, to=target, reason=reason, repo=repo)
    except ctx.TaskDataError as error:
        append_note(fm, f"rewind audit failed: {error}")
        if recorded == target:
            state_hint = f"main 记录已是 {recorded}，重试会以「已是 {target}」退出"
        else:
            state_hint = f"{ctx.PROGRESS_FILE} 仍为 {effective}"
        try:
            write_front_matter(path, fm, body)
        except (OSError, ctx.TaskDataError) as write_error:
            sys.exit(
                f"rewind 审计写入失败（{error}）；{state_hint}；"
                f"结果写回 {ctx.PROGRESS_FILE} 也失败（{write_error}）。"
                "worktree/分支可能已清理，请人工核查后补记审计与状态"
            )
        sys.exit(
            f"rewind 审计写入失败（{error}）；{state_hint}；"
            f"已把 rewind 结果与审计失败写入 {ctx.PROGRESS_FILE} 供追溯，"
            "本次不会自动补审计，请人工补记"
        )
    try:
        write_front_matter(path, fm, body)
    except (OSError, ctx.TaskDataError) as error:
        append_audit(
            "rewind_failed", tid=args.tid, fr=target, to=effective,
            reason=f"write_front_matter failed: {error}", repo=repo,
        )
        sys.exit(
            f"rewind 状态写入失败（{error}）；权威状态仍处 {effective}，审计已记录失败标记，请排查原因后重试"
        )
    if not ledger_closed and current_record is not None and current_record["state"] != "rewound":
        rewind_attempt(
            args.tid,
            from_status=effective,
            to_status=target,
            reason=reason,
            branch_retained=bool(retained_note),
            repo=repo,
        )
        session_id = _resolve_session_id(None)
        if session_id:
            _unbind_statusline(repo, current_record.get("owner_id", ""), args.tid, session_id)
    print(
        f"{args.tid} status={target} (rewound from {effective})"
        f"{'; ' + wt_msg if wt_msg else ''}"
        f"{'; ' + retained_note if retained_note else ''}"
    )

@control_locked
def cmd_finish_unwind(args):
    repo = args.repo
    """撤销与 review 内容不一致的实现 commit：分支退回实现基点，progress 还原 active。

    只处理 recovery `review_mismatch` 现场：attempt 为 running、恰好一个实现 commit、
    tip 重算指纹与 handoff.review_scope 不一致、无后继分支、report 未写入 done、
    worktree 干净。撤销后重新 review 再 finish；禁止用 rewind/amend 处理此类现场。
    """
    from .attempts import current_attempt_record, resolve_identity
    from .ledger import ledger_read
    from .monitoring import resolve_implementation_commit, verify_integrate_ready
    from .store import discover_effective_tasks
    require_primary_worktree(repo=repo)
    tid = args.tid
    try:
        attempt, execution_id = resolve_identity(tid, args.attempt, args.execution_id, repo=repo)
    except ctx.TaskDataError as error:
        sys.exit(str(error))
    record = current_attempt_record(tid, ledger_read(repo=repo))
    if record is None:
        sys.exit(f"{tid} 无 attempt 记录；按 recovery 判定处理，不撤销")
    report = (record.get("report") or {})
    if report.get("status") == "done":
        sys.exit(f"{tid} report 已写入 done；实现 commit 不可撤销，停止并人工核查")
    # 正常主路径下 run-close 门禁失败不写 terminal；terminal 已关闭又无 report 只会来自
    # 手工 attempt terminal，撤销后 task 回 active 将无路可走，此处直接拒绝。
    if record["state"] != "running":
        sys.exit(f"{tid} attempt state={record['state']!r}；recovery unwind 只处理 running 现场，停止并人工核查")
    effective = discover_effective_tasks(repo=repo).get(tid)
    if effective is None:
        sys.exit(f"{tid} 不存在")
    branch = effective.get("branch") or f"{tid}_{effective['slug']}"
    worktree = (repo.root / repo.worktree_rel(tid)).resolve()
    from .commit_txn import (load as load_finish_txn, judge as judge_finish_txn,
                             finalize as finalize_finish_txn, txn_lock_path)
    from .locks import file_lock
    with file_lock(txn_lock_path(worktree)):
        registered = worktree_paths(repo=repo).get(str(worktree))
        if registered is None:
            sys.exit(f"{tid} 无登记 worktree；按 recovery 判定处理，不撤销")
        if registered != branch:
            sys.exit(f"{tid} 登记分支 {registered!r} 与 task ownership {branch!r} 不符；停止并报告")
        transaction = load_finish_txn(worktree)
        if transaction is not None and judge_finish_txn(worktree, transaction)[0] != "committed":
            sys.exit("recovery unwind 拒绝：遗留事务无法认领，保留 journal 与快照")
        task_dir = worktree / effective["dir"]
        try:
            wt_fm, wt_body = parse_front_matter(task_dir / ctx.PROGRESS_FILE)
        except (OSError, ctx.TaskDataError) as error:
            sys.exit(f"{tid} worktree 进展无法解析（{error}）；停止并人工核查")
        if wt_fm.get("status") != "done":
            sys.exit(f"{tid} worktree 进展 status={wt_fm.get('status')!r}；只有 done 且提交偏离时可撤销")
        diff_anchor = wt_fm.get("diff_anchor") or ""
        head = _git(["rev-parse", "HEAD"], root=worktree)
        if head.returncode != 0:
            sys.exit(f"{tid} worktree HEAD 无法解析：{head.stderr.strip()}")
        tip_sha = head.stdout.strip()
        if tip_sha == diff_anchor:
            sys.exit(f"{tid} 分支 tip 已在 diff_anchor，无实现 commit 可撤销；按 recovery 判定处理")
        try:
            _, effective_base = resolve_implementation_commit(tip_sha, diff_anchor, repo=repo)
        except ctx.TaskDataError as error:
            sys.exit(f"{tid} 分支形状不符（{error}）；只有恰好一个实现 commit 时可撤销")
        try:
            _, committed_fm, _ = load_task_at_ref(tid, tip_sha, repo=repo)
            committed = json.loads(git_text_at_ref(tip_sha, f"{effective['dir']}/handoff.json", repo=repo))
            handoff = json.loads((task_dir / "handoff.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError, TypeError, ctx.TaskDataError) as error:
            sys.exit(f"{tid} tip 执行回执无法核验（{error}）；停止并人工核查")
        expected = {"tid": tid, "branch": branch, "status": "done",
                    "attempt": attempt, "execution_id": execution_id, "base_sha": diff_anchor}
        if (
            any(handoff.get(key) != value for key, value in expected.items())
            or committed != handoff or committed_fm.get("status") != "done"
        ):
            sys.exit(f"{tid} tip 未包含当前 handoff；现场与 ledger 不一致，停止并人工核查")
        verdict, kind, detail = verify_integrate_ready(tid, attempt, execution_id, repo=repo)
        if verdict == "ready":
            sys.exit(f"{tid} 门禁已通过，无需撤销；按正常流程 run-close")
        if kind not in {"review_scope_mismatch", "finish_tree_mismatch"}:
            sys.exit(f"{tid} 当前失败不是内容不一致（{detail}）；按 recovery 判定处理，不撤销")
        listing = _git(["branch", "--format=%(refname:short)"], repo=repo)
        if listing.returncode != 0:
            sys.exit(f"无法列出分支：{listing.stderr.strip()}")
        for other in [name.strip() for name in listing.stdout.splitlines() if name.strip()]:
            if other == branch:
                continue
            if is_ancestor(tip_sha, other, repo=repo):
                sys.exit(f"已有后继分支 {other!r} 包含当前 tip；撤销会使其悬空，停止并报告")
        dirty = porcelain_entries(worktree, repo=repo)
        if dirty:
            sys.exit(f"worktree 有 {len(dirty)} 项未提交改动：{', '.join(dirty[:5])}；先恢复干净再撤销")
        reset = _git(["reset", "--soft", effective_base], root=worktree)
        if reset.returncode != 0:
            sys.exit(f"{tid} git reset --soft 失败（{reset.stderr.strip()}）；分支未动，人工核查后重试")
        wt_fm = dict(wt_fm)
        wt_fm["status"] = "active"
        # 实现基点已前移（多出提交已合主干）时同步 diff_anchor，保证重做 finish 的
        # HEAD==diff_anchor 与新 handoff.base_sha 以有效基点为准；正常形状下相等。
        wt_fm["diff_anchor"] = effective_base
        # _close_task 在 done 写入时清空了 worktree 归属并写入 delivery_mode；
        # 撤销后必须恢复 worktree 归属并清空 delivery_mode，否则 active 状态校验或 finish 拒绝。
        wt_fm["worktree"] = repo.worktree_rel(tid)
        wt_fm["delivery_mode"] = ""
        append_note(wt_fm, f"recovery-unwind: 撤销与 review 不一致的实现 commit {tip_sha[:12]}，回到 active 重做（{args.reason}）")
        wt_body = _append_impl_note_entry(
            wt_body, f"recovery-unwind: 撤销实现 commit {tip_sha[:12]} 回到 active（{args.reason}）"
        )
        try:
            write_front_matter(task_dir / ctx.PROGRESS_FILE, wt_fm, wt_body)
        except (OSError, ctx.TaskDataError) as error:
            sys.exit(
                f"{tid} 分支已退回 {effective_base[:12]}，但 {ctx.PROGRESS_FILE} 写回 active 失败（{error}）；"
                "手动把 status 改回 active 后重新 review 再 finish"
            )
        try:
            append_audit("finish_unwind", tid=tid, fr="done", to="active", reason=args.reason, repo=repo)
        except ctx.TaskDataError as error:
            sys.exit(
                f"{tid} 已撤销且进展已回 active，仅审计缺失（{error}）；"
                "人工补记审计后重新 review 再 finish"
            )
        if transaction is not None:
            finalize_finish_txn(worktree)
        print(
            f"{tid} 已撤销实现 commit {tip_sha[:12]}：分支退回 {effective_base[:12]}，进展回到 active。"
            "旧 handoff.json 仍暂存于 worktree，finish 会重新生成，无需手动处理。"
            "后续：重新 review（报告须对应当前内容），再跑 finish；禁止 amend 旧 commit。"
        )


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


@control_locked
def cmd_rebase(args):
    """活跃 worktree 原生重定基：将未 finish 的 active worktree 安全前移至目标基线并更新 diff_anchor。"""
    from .attempts import attempt_for_identity, resolve_identity
    from .integration import _dependency_implementations
    from .ledger import ledger_read

    repo = args.repo
    tid = args.tid
    owner_id = (getattr(args, "owner_id", "") or "").strip()
    if not ctx.TID_RE.fullmatch(tid):
        sys.exit(f"rebase=FAIL：tid 非法：{tid!r}")
    if not owner_id:
        sys.exit("rebase=FAIL：必须提供非空 --owner-id")

    task, path, fm, body = load_task(tid, repo=repo)
    require_status(fm, "active")
    require_own_task_worktree(fm, repo=repo)

    try:
        attempt, execution_id = resolve_identity(tid, repo=repo)
        record = attempt_for_identity(tid, attempt, execution_id, ledger_read(tid=tid, repo=repo))
    except ctx.TaskDataError as error:
        sys.exit(f"rebase=FAIL：{error}")
    if record.get("state") != "running":
        sys.exit(
            f"rebase=FAIL：attempt={attempt} 当前 state={record.get('state')!r}（须为 running）；"
            "已阻断/失败或已终态的 attempt 请先走 recovery resume 恢复后再 rebase"
        )
    if record.get("owner_id") != owner_id:
        sys.exit(
            f"rebase=FAIL：owner_id 与 ledger claim 不一致（claim={record.get('owner_id')!r}）"
        )

    in_progress = in_progress_git_operations(root=repo.root, repo=repo)
    if in_progress:
        sys.exit(f"rebase=FAIL：存在未完成的 Git 操作（{', '.join(in_progress)}）")

    old_anchor = str(fm.get("diff_anchor") or "").strip()
    head = _get_head(repo=repo)
    if not old_anchor or head != old_anchor:
        sys.exit(
            f"rebase=FAIL：当前 HEAD={head[:12]} 不等于 diff_anchor={old_anchor[:12]}；"
            "仅未提交实现 commit 的 active worktree 可 rebase（已提交请用 recovery unwind）"
        )

    explicit_onto = getattr(args, "onto", None)
    if explicit_onto:
        onto_ref = explicit_onto
        rev_spec = f"{onto_ref}^{{commit}}"
    else:
        onto_ref = default_branch(repo=repo)
        rev_spec = f"refs/heads/{onto_ref}^{{commit}}"
    resolved = _git(["rev-parse", "--verify", "--end-of-options", rev_spec], repo=repo)
    if resolved.returncode != 0:
        sys.exit(f"rebase=FAIL：无法解析目标基线 {onto_ref!r}：{resolved.stderr.strip()}")
    target_sha = resolved.stdout.strip()
    if target_sha == old_anchor:
        print(f"rebase=OK {tid} diff_anchor={target_sha[:12]}（已在目标基线，无变更）")
        return

    # 校验所有 depends_on 锚定实现 SHA 均在目标基线祖先链中
    depends_on = parse_tid_list(fm.get("depends_on", ""), field=f"{tid}.depends_on")
    for dep in depends_on:
        dep_shas = _dependency_implementations(dep, repo=repo)
        if not dep_shas:
            sys.exit(f"rebase=FAIL：依赖 {dep} 尚无有效 done 实现提交")
        if not any(
            _git(["merge-base", "--is-ancestor", sha, target_sha], repo=repo).returncode == 0
            for sha in dep_shas
        ):
            sys.exit(
                f"rebase=FAIL：目标基线 {onto_ref}（{target_sha[:12]}）未包含前置依赖 {dep} 的实现提交"
            )

    # 校验目标基线必须是当前 diff_anchor 的后继提交（禁止倒退或切向无关历史）
    if _git(["merge-base", "--is-ancestor", old_anchor, target_sha], repo=repo).returncode != 0:
        sys.exit(
            f"rebase=FAIL：目标基线 {onto_ref}（{target_sha[:12]}）不是当前 diff_anchor（{old_anchor[:12]}）的后继提交；"
            "rebase 仅允许沿基线单调前移，禁止倒退或切到无关分支"
        )

    # 独立快照隔离保存 index + working tree（不碰全局共享 refs/stash；先摘除 intent-to-add 避免 stash create 失败）
    snapshot_ref = f"refs/repo-task-rebase/{tid}"
    existing_snap = _git(["show-ref", "--verify", "--quiet", snapshot_ref], repo=repo)
    if existing_snap.returncode == 0:
        sys.exit(
            f"rebase=FAIL：检测到上次未清理的 rebase 快照 {snapshot_ref}；"
            "请先核对工作区状态并人工恢复后再删除该引用"
        )

    porcelain = _git(["status", "--porcelain", "-z", "--untracked-files=all"], repo=repo)
    if porcelain.returncode != 0:
        sys.exit(f"rebase=FAIL：无法读取工作区状态：{porcelain.stderr.strip()}")
    old_tree_res = _git(["ls-tree", "-r", "-z", "--name-only", old_anchor], repo=repo)
    if old_tree_res.returncode != 0:
        sys.exit(f"rebase=FAIL：无法读取旧基线文件树：{old_tree_res.stderr.strip()}")
    old_anchor_paths = {p for p in old_tree_res.stdout.split("\0") if p}

    ita_paths: list[str] = []
    untracked_paths: list[str] = []
    check_shadow_candidates: set[str] = set()
    raw_entries = porcelain.stdout.split("\0")
    idx = 0
    while idx < len(raw_entries):
        entry = raw_entries[idx]
        idx += 1
        if not entry:
            continue
        code = entry[:2]
        rel_path = entry[3:]
        orig_path = ""
        if code[0] in ("R", "C") or code[1] in ("R", "C"):
            if idx < len(raw_entries):
                orig_path = raw_entries[idx]
                idx += 1
        if "U" in code:
            sys.exit(f"rebase=FAIL：工作区存在未合并冲突条目：{rel_path}")
        if code == " A":
            ita_paths.append(rel_path)
        elif code == "??":
            untracked_paths.append(rel_path)
        if code[0] in ("D", "T") or code[1] in ("D", "T"):
            check_shadow_candidates.add(rel_path)
        if orig_path and (code[0] == "R" or code[1] == "R"):
            check_shadow_candidates.add(orig_path)

    shadowed_paths: set[str] = set()
    for cand in sorted(check_shadow_candidates):
        disk_path = repo.root / cand
        if disk_path.exists() or disk_path.is_symlink():
            shadowed_paths.add(cand)
    # 检查所有未跟踪路径是否遮挡旧基线将被 reset --hard 重新物化的任意路径（含文件/目录互换）
    for u_path in untracked_paths:
        if u_path in old_anchor_paths:
            shadowed_paths.add(u_path)
            continue
        parts = u_path.split("/")
        for depth in range(1, len(parts)):
            ancestor = "/".join(parts[:depth])
            if ancestor in old_anchor_paths:
                shadowed_paths.add(ancestor)
                break

    if shadowed_paths:
        shown = ", ".join(sorted(shadowed_paths)[:5])
        sys.exit(
            "rebase=FAIL：检测到被删除/重命名/类型变更的旧基线路径在工作区存在同名未跟踪文件或目录"
            f"（{shown}）；为防止 git reset --hard 覆盖或删除未跟踪内容，请先移走工作区同名路径后再 rebase"
        )

    literal_ita = [f":(literal){p}" for p in ita_paths]
    ita_unstaged = False
    snapshot_pinned = False
    hard_reset_done = False
    moved_head = False
    stash_sha = ""

    def _rollback_and_exit(reason_msg: str) -> None:
        if hard_reset_done or moved_head:
            if stash_sha:
                reset_back = _git(["reset", "--hard", old_anchor], repo=repo)
                if reset_back.returncode != 0:
                    sys.exit(
                        f"{reason_msg}\n"
                        f"严重告警：自动回滚至 {old_anchor[:12]} 失败（{reset_back.stderr.strip()}）；"
                        f"已保留隔离快照 {snapshot_ref}（{stash_sha}），请手工运行：\n"
                        f"  git reset --hard {old_anchor} && git stash apply --index {stash_sha}"
                    )
                apply_back = _git(["stash", "apply", "--index", stash_sha], repo=repo)
                if apply_back.returncode != 0:
                    sys.exit(
                        f"{reason_msg}\n"
                        f"严重告警：恢复原工作区与暂存区快照失败（{(apply_back.stdout + apply_back.stderr).strip()}）；"
                        f"已保留隔离快照 {snapshot_ref}（{stash_sha}），绝未删除，请手工恢复：\n"
                        f"  git stash apply --index {stash_sha}"
                    )
                if ita_unstaged:
                    re_ita = _git(["add", "-N", "--", *literal_ita], repo=repo)
                    if re_ita.returncode != 0:
                        sys.exit(
                            f"{reason_msg}\n"
                            f"严重告警：恢复 intent-to-add 路径失败（{re_ita.stderr.strip()}）；"
                            f"已保留快照 {snapshot_ref}（{stash_sha}）"
                        )
                if snapshot_pinned:
                    _git(["update-ref", "-d", snapshot_ref], repo=repo)
            else:
                reset_back = _git(["reset", "--merge", old_anchor], repo=repo)
                if reset_back.returncode != 0:
                    sys.exit(
                        f"{reason_msg}\n"
                        f"严重告警：回退基线至 {old_anchor[:12]} 失败（{reset_back.stderr.strip()}）"
                    )
                if ita_unstaged:
                    _git(["add", "-N", "--", *literal_ita], repo=repo)
        else:
            if snapshot_pinned:
                _git(["update-ref", "-d", snapshot_ref], repo=repo)
            if ita_unstaged:
                _git(["add", "-N", "--", *literal_ita], repo=repo)
        sys.exit(reason_msg)

    try:
        if literal_ita:
            unstage_ita = _git(["reset", "--", *literal_ita], repo=repo)
            if unstage_ita.returncode != 0:
                sys.exit(f"rebase=FAIL：临时摘除 intent-to-add 路径失败：{unstage_ita.stderr.strip()}")
            ita_unstaged = True

        tracked_dirty = (
            _git(["diff", "--quiet", "HEAD"], repo=repo).returncode != 0
            or _git(["diff", "--cached", "--quiet"], repo=repo).returncode != 0
        )
        if tracked_dirty:
            create_res = _git(["stash", "create", f"repo_task_rebase_{tid}"], repo=repo)
            stash_sha = create_res.stdout.strip()
            if create_res.returncode != 0 or not stash_sha:
                _rollback_and_exit(
                    f"rebase=FAIL：无法创建隔离工作区快照（git stash create 失败）：{create_res.stderr.strip()}"
                )
            pin_res = _git(["update-ref", snapshot_ref, stash_sha], repo=repo)
            if pin_res.returncode != 0:
                _rollback_and_exit(
                    f"rebase=FAIL：锁定隔离快照 {snapshot_ref} 失败：{pin_res.stderr.strip()}"
                )
            snapshot_pinned = True
            clean_res = _git(["reset", "--hard", old_anchor], repo=repo)
            if clean_res.returncode != 0:
                sys.exit(
                    f"rebase=FAIL：清理已追踪改动准备重定基失败（快照已安全保留于 {snapshot_ref}={stash_sha}）："
                    f"{clean_res.stderr.strip()}"
                )
            hard_reset_done = True

        move_res = _git(["reset", "--merge", target_sha], repo=repo)
        if move_res.returncode != 0:
            _rollback_and_exit(
                f"rebase=FAIL：基线前移至 {target_sha[:12]} 失败（可能与未跟踪文件冲突），已恢复原现场："
                f"{move_res.stderr.strip()}"
            )
        moved_head = True

        if stash_sha:
            apply_res = _git(["stash", "apply", "--index", stash_sha], repo=repo)
            if apply_res.returncode != 0:
                _rollback_and_exit(
                    f"rebase=FAIL：工作区或暂存区改动与目标基线 {onto_ref}（{target_sha[:12]}）冲突，已恢复原现场：\n"
                    f"{(apply_res.stdout + apply_res.stderr).strip()[:1200]}"
                )

        # 重新读取 progress.md（防止基线侧携带新内容或状态差异），原子写回 active 与新 diff_anchor
        # 注意：intent-to-add 路径延迟至元数据与审计写入成功后再重放，防止中途失败回滚时 reset --hard 误删新文件
        latest_fm, latest_body = parse_front_matter(path, repo=repo)
        latest_fm.update({
            "status": "active",
            "branch": fm["branch"],
            "worktree": fm["worktree"],
            "review_level": fm["review_level"],
            "review_limit": fm.get("review_limit", "5"),
            "verify_limit": fm.get("verify_limit", "5"),
            "diff_anchor": target_sha,
            "spec_source_sha": fm["spec_source_sha"],
        })
        note_entry = f"rebased diff_anchor: {old_anchor[:12]} -> {target_sha[:12]} (onto={onto_ref})"
        latest_body = _append_impl_note_entry(latest_body, note_entry)
        write_front_matter(path, latest_fm, latest_body)
        append_audit(
            "rebase",
            tid=tid,
            fr=old_anchor[:12],
            to=target_sha[:12],
            reason=f"onto={onto_ref}",
            repo=repo,
        )

        if literal_ita:
            re_ita_ok = _git(["add", "-N", "--", *literal_ita], repo=repo)
            if re_ita_ok.returncode != 0:
                _rollback_and_exit(
                    f"rebase=FAIL：重放 intent-to-add 路径失败，已恢复原现场：{re_ita_ok.stderr.strip()}"
                )
    except SystemExit:
        raise
    except BaseException as exc:
        _rollback_and_exit(f"rebase=FAIL：重定基过程中发生异常（{type(exc).__name__}: {exc}），已尝试回滚至原现场")

    if snapshot_pinned:
        _git(["update-ref", "-d", snapshot_ref], repo=repo)
    print(f"rebase=OK {tid} diff_anchor={old_anchor[:12]}->{target_sha[:12]} onto={onto_ref}")
