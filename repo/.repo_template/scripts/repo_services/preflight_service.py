"""Task preflight validation services."""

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
        from repo_services.specs import SpecError, validate_task_spec_refs, validate_task_spec_refs_at_ref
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

    from repo_persistence.policy import load_policy, parse_policy, ValidationError
    try:
        if source_ref:
            parse_policy(git_text_at_ref(ref_sha, "docs/blueprint/testing.md", repo=repo))
        else:
            load_policy(repo.root)
    except (ValidationError, ctx.TaskDataError) as error:
        (warnings if creation else problems).append(str(error))

    if not source_ref and fm["status"] == "active":
        from repo_services.attempts import current_attempt_record
        from repo_persistence.ledger_store import ledger_read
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
    from repo_persistence.markdown import extract_ac_statuses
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
    from repo_services.finalization import check_finalization
    try:
        from repo_persistence.policy import load_policy
        load_policy(repo.root)
        check_finalization(repo.root, tid, task_dir)
    except ValueError as error:
        sys.exit(f"finish=FAIL：{error}")
