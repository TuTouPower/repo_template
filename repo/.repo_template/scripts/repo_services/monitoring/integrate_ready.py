"""Integration-ready verification gate."""

import hashlib

import json

import os

import re

import stat

import tempfile

from pathlib import Path

from typing import Callable, Iterable, Mapping

import repo_persistence.context as ctx

from repo_domain.handoff import validate_evidence_path, validate_handoff

from repo_persistence.markdown import (
    _extract_markdown_section,
    _visible_markdown_lines,
    extract_ac_ids,
    extract_ac_statuses,
    parse_front_matter_text,
    validate_draft_task_documents,
)

from repo_persistence.git_runner import (
    _git,
    _git_bytes,
    batch_cat_file,
    default_branch,
    has_unmerged_commits,
    is_ancestor,
    resolve_local_branch,
    worktree_paths,
)

from repo_persistence.task_location import load_task_at_ref

from repo_persistence.task_store import _task_branch_names, git_text_at_ref, task_record

from repo_services.monitoring.artifact_checks import (
    _allowed_new_draft_task_dirs, collect_e2e_evidence, evidence_snapshot, git_tree_entries,
    is_task_core_asset_name, validate_legacy_disposition_refs, validate_task_core_asset_changes,
)
from repo_services.monitoring.review_scope import resolve_implementation_commit, review_scope_fingerprint


def _collect_task_progress_oids(
    entries: Mapping[str, tuple[str, str]], template_name: str
) -> list[tuple[str, str, str | None]]:
    """从完整 tree entries 中定位全部 docs/tasks/<dir>/progress.md 的 (dir_rel, progress_rel, oid)。"""
    discovered: set[str] = set()
    for path in entries:
        if path.startswith("docs/tasks/"):
            rest = path[len("docs/tasks/"):]
            if "/" in rest:
                name = rest.split("/", 1)[0]
                if name != template_name:
                    discovered.add(name)
    needed: list[tuple[str, str, str | None]] = []
    for name in sorted(discovered):
        directory = f"docs/tasks/{name}"
        progress_path = f"{directory}/{ctx.PROGRESS_FILE}"
        entry = entries.get(progress_path)
        oid = entry[1] if (entry is not None and entry[0] != "160000") else None
        needed.append((directory, progress_path, oid))
    return needed


def _parse_tasks_from_blobs(
    needed_notes: list[tuple[str, str, str | None]],
    blob_map: Mapping[str, bytes | None],
    *,
    display_ref: str,
) -> tuple[dict[str, dict], dict[str, tuple[dict, str]]]:
    """用已批量读取的 blob_map 解析并校验全部 task，保持与 load_task_at_ref 完全一致的校验语义。"""
    from repo_persistence.task_store import _validate_task_records

    documents: list[tuple[dict, dict, str]] = []
    for directory, progress_path, oid in needed_notes:
        source = f"{display_ref}:{progress_path}"
        raw_content = blob_map.get(oid) if oid is not None else None
        if raw_content is None:
            raise ctx.TaskDataError(f"{display_ref}:{directory}: 缺 {ctx.PROGRESS_FILE}")
        try:
            text = raw_content.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ctx.TaskDataError(f"{source}: 不是有效的 UTF-8 文档") from error
        fm, body = parse_front_matter_text(text, source=source)
        record = task_record(fm, directory=directory, source=source)
        documents.append((record, fm, body))
    tasks = _validate_task_records([task for task, _, _ in documents])
    return (
        {task["tid"]: task for task in tasks},
        {task["tid"]: (fm, body) for task, fm, body in documents},
    )


def verify_integrate_ready(
    tid: str,
    attempt: int,
    execution_id: str,
    *, repo,
) -> tuple[str, str, str]:
    """Verify one execution commit and exact handoff provenance.

    返回 (verdict, kind, detail)。kind 是机器可判的失败类别，调用方（recovery、
    finish-unwind）按 kind 分流，不得匹配 detail 自然语言：
    ready（通过）、incomplete（条件未齐）、identity（参数非法）、branch（分支异常）、
    handoff（执行回执异常）、spec（验收标准异常）、provenance（血缘异常）、
    review_scope_mismatch（提交内容偏离 review 内容）、review_gate（review 门禁失败）。
    集成前校验收敛于此单一入口：review scope、实现血缘、核心资产守卫
    一次判定；失败均返回机器可判 kind，绝不静默放行。
    """
    if (
        not isinstance(attempt, int)
        or isinstance(attempt, bool)
        or attempt <= 0
        or not isinstance(execution_id, str)
        or not execution_id
    ):
        return "contract", "identity", "verify 必须提供正整数 attempt 与非空 execution_id"
    branches = _task_branch_names(tid, repo=repo)
    if not branches:
        return "incomplete", "incomplete", "无本地 task 分支"
    if len(branches) > 1:
        return "contract", "branch", f"存在多个分支：{', '.join(branches)}"
    branch = branches[0]
    try:
        _, tip = resolve_local_branch(branch, repo=repo)
    except ctx.TaskDataError:
        return "contract", "branch", f"分支 {branch!r} tip 无法解析 commit"
    try:
        after_entries = git_tree_entries(tip, repo=repo)
    except ctx.TaskDataError as error:
        return "incomplete", "incomplete", str(error)

    template_name = repo.template_dir.name
    needed_notes = _collect_task_progress_oids(after_entries, template_name)
    oid_list: list[str] = [oid for _, _, oid in needed_notes if oid is not None]

    schema_rel = ".repo_template/entity_schema.json"
    schema_entry = after_entries.get(schema_rel)
    if schema_entry is not None and schema_entry[0] != "160000":
        oid_list.append(schema_entry[1])

    # 预收集目标 task 目录下所有需要的文件 OID，单次 batch_cat_file 一次性取齐。
    target_dir_prefix = f"docs/tasks/{tid}_"
    review_files = (ctx.PROGRESS_FILE, "task.md", "review_code.md", "review_test.md", "review_general.md")
    extra_names = ("handoff.json",) + review_files
    for path, (mode, oid) in after_entries.items():
        if path.startswith(target_dir_prefix) and mode != "160000":
            tail = path[len(target_dir_prefix):]
            if "/" in tail and tail.split("/", 1)[1] in extra_names:
                oid_list.append(oid)

    try:
        blob_map = batch_cat_file(oid_list, repo=repo) if oid_list else {}
        task_by_tid, doc_by_tid = _parse_tasks_from_blobs(
            needed_notes, blob_map, display_ref=branch
        )
        task = task_by_tid.get(tid)
        if task is None:
            raise ctx.TaskNotFoundError(f"{branch}: 找不到 {tid}")
        fm, _ = doc_by_tid[tid]
    except ctx.TaskDataError as error:
        return "incomplete", "incomplete", str(error)

    try:
        from _id_scan import IdScanError, schema_text_is_current, validate_snapshot_ids
        if schema_entry is None or schema_entry[0] == "160000":
            return "contract", "provenance", "执行分支未完成当前实体 schema 切换，禁止合入"
        raw_schema = blob_map.get(schema_entry[1])
        if raw_schema is None or not schema_text_is_current(
            raw_schema.decode("utf-8", errors="replace"), source=f"{branch}:{schema_rel}"
        ):
            return "contract", "provenance", "执行分支未完成当前实体 schema 切换，禁止合入"
        validate_snapshot_ids(repo.root, branch, tree_entries=after_entries)
    except IdScanError as error:
        return "contract", "provenance", str(error)

    status = fm.get("status")
    if status not in ctx.TERMINAL_STATUSES:
        return "incomplete", "incomplete", f"分支 {branch!r} tip status={status!r} 非终态"

    def _read_after_blob(rel_path: str) -> str | None:
        entry = after_entries.get(rel_path)
        if entry is None or entry[0] == "160000":
            return None
        raw = blob_map.get(entry[1])
        if raw is None:
            return None
        return raw.decode("utf-8", errors="replace")

    handoff_path = f"{task['dir']}/handoff.json"
    handoff_text = _read_after_blob(handoff_path)
    if handoff_text is None:
        return "contract", "handoff", f"分支 {branch!r} tip 缺 {handoff_path}"
    try:
        handoff = json.loads(handoff_text)
    except json.JSONDecodeError:
        return "contract", "handoff", f"分支 {branch!r} tip {handoff_path} 无法解析"
    try:
        validate_handoff(handoff, source=handoff_path)
    except ctx.TaskDataError as error:
        return "contract", "handoff", str(error)

    spec_path = f"{task['dir']}/task.md"
    spec_text = _read_after_blob(spec_path)
    if spec_text is None:
        return "contract", "spec", f"分支 {branch!r} tip 缺 {spec_path}"
    ac_statuses = extract_ac_statuses(spec_text)
    if not ac_statuses:
        return "contract", "spec", f"{spec_path} 验收标准未定义任何 AC"
    uncompleted = [ac_id for ac_id, checked in ac_statuses if not checked]
    if uncompleted:
        return "contract", "spec", f"{spec_path} 存在未完成 AC（未打勾）：{', '.join(uncompleted)}"

    expected_values = {
        "tid": tid,
        "attempt": attempt,
        "execution_id": execution_id,
        "status": status,
        "delivery_mode": "standard",
        "branch": branch,
    }
    for key, expected in expected_values.items():
        if handoff.get(key) != expected:
            return "contract", "handoff", f"{handoff_path} {key}={handoff.get(key)!r} 与当前 {expected!r} 不符"

    # 先读取 tip 的 parents：绝大多数正常分支满足 parents == [handoff["base_sha"]]，
    # 一次 rev-parse 即可同时确认 base 有效且为唯一实现 commit 的父提交。
    parents_res = _git(["rev-parse", f"{tip}^@"], repo=repo)
    tip_parents = (
        [line.strip() for line in parents_res.stdout.splitlines() if line.strip()]
        if parents_res.returncode == 0
        else None
    )
    direct_parent_match = (
        tip_parents is not None
        and len(tip_parents) == 1
        and tip_parents[0] == handoff["base_sha"]
    )
    if direct_parent_match:
        base = tip_parents[0]
    else:
        base_result = _git(["rev-parse", f"{handoff['base_sha']}^{{commit}}"], repo=repo)
        if base_result.returncode != 0:
            return "contract", "handoff", f"{handoff_path} base_sha 无法解析 commit"
        base = base_result.stdout.strip()

    diff_anchor = fm.get("diff_anchor")
    if not isinstance(diff_anchor, str) or not diff_anchor:
        return "contract", "provenance", f"分支 {branch!r} task diff_anchor 缺失或非法"
    spec_source_sha = fm.get("spec_source_sha")
    if not isinstance(spec_source_sha, str) or not spec_source_sha:
        return "contract", "provenance", f"分支 {branch!r} task spec_source_sha 缺失或非法"
    if handoff.get("spec_source_sha") != spec_source_sha:
        return "contract", "provenance", (
            f"{handoff_path} spec_source_sha={handoff.get('spec_source_sha')!r} "
            f"与 task spec_source_sha={spec_source_sha!r} 不一致"
        )

    shape = "执行分支必须恰好一个实现 commit"
    before_entries: dict[str, tuple[str, str]] | None = None
    if spec_source_sha == base:
        source_sha = base
        try:
            before_entries = git_tree_entries(base, repo=repo)
            base_notes = _collect_task_progress_oids(before_entries, template_name)
            base_oids = [oid for _, _, oid in base_notes if oid is not None]
            base_blobs = batch_cat_file(base_oids, repo=repo) if base_oids else {}
            _, base_docs = _parse_tasks_from_blobs(base_notes, base_blobs, display_ref=source_sha)
            if tid not in base_docs:
                raise ctx.TaskNotFoundError(f"{source_sha}: 找不到 {tid}")
            source_fm, _ = base_docs[tid]
        except ctx.TaskDataError as error:
            return "contract", "provenance", f"spec_source_sha {source_sha[:12]} 处 task 无法读取或损坏：{error}"
    else:
        source_result = _git(["rev-parse", f"{spec_source_sha}^{{commit}}"], repo=repo)
        if source_result.returncode != 0:
            return "contract", "provenance", f"{handoff_path} spec_source_sha 无法解析 commit"
        source_sha = source_result.stdout.strip()
        try:
            _, source_fm, _ = load_task_at_ref(tid, source_sha, repo=repo)
        except ctx.TaskDataError as error:
            return "contract", "provenance", f"spec_source_sha {source_sha[:12]} 处 task 无法读取或损坏：{error}"

    if source_fm.get("status") != "todo":
        return "contract", "provenance", (
            f"spec_source_sha {source_sha[:12]} 处 task status={source_fm.get('status')!r} 非 todo"
        )
    base_level = source_fm.get("review_level")
    if base_level not in ctx.REVIEW_LEVELS:
        return "contract", "provenance", f"spec_source_sha {source_sha[:12]} 处 review_level 非法：{base_level!r}"
    tip_level = fm.get("review_level", "full")
    if tip_level not in ctx.REVIEW_LEVELS:
        return "contract", "provenance", f"分支 {branch!r} tip review_level 非法：{tip_level!r}"
    if tip_level != base_level and not (base_level == "single" and tip_level == "full"):
        return "contract", "provenance", (
            f"分支 {branch!r} review_level 被降级：{base_level} -> {tip_level}；"
            "review_level 只能保持不变或 single -> full"
        )

    if direct_parent_match:
        impl_sha, effective_base = tip, base
    else:
        try:
            impl_sha, effective_base = resolve_implementation_commit(tip, base, repo=repo)
        except ctx.TaskDataError as error:
            return "contract", "provenance", (
                f"{handoff_path} base_sha={handoff['base_sha']!r} 与分支 {branch!r} tip 不符：{error}；{shape}"
            )

    try:
        if before_entries is None or effective_base != base:
            before_entries = git_tree_entries(effective_base, repo=repo)
        validate_task_core_asset_changes(
            before_entries,
            after_entries,
            {Path(task["dir"]).name},
            blob_reader=lambda path, _oid: git_text_at_ref(impl_sha, path, repo=repo),
        )
    except ctx.TaskDataError as error:
        return "contract", "provenance", f"实现提交篡改其他 task 核心资产：{error}"
    if handoff["base_sha"] != base or diff_anchor != base:
        return "contract", "provenance", (
            f"{handoff_path} base_sha={handoff['base_sha']!r}、task diff_anchor="
            f"{diff_anchor!r} 与记录 base_sha {base!r} 不一致；{shape}"
        )

    review_texts: dict[str, str] = {}
    for name in review_files:
        text = _read_after_blob(f"{task['dir']}/{name}")
        if text is not None:
            review_texts[name] = text
    try:
        scope = review_scope_fingerprint(
            effective_base,
            task["dir"],
            ref=tip,
            repo=repo,
            before_entries=before_entries,
            after_entries=after_entries,
            progress_text=review_texts.get(ctx.PROGRESS_FILE),
            evidence=handoff.get("evidence", {}),
        )
    except ctx.TaskDataError as error:
        return "contract", "provenance", (
            f"无法计算分支 {branch!r} tip 的 review scope：{error}；{shape}"
        )
    if handoff["review_scope"] != scope:
        return "contract", "review_scope_mismatch", (
            f"{handoff_path} review_scope={handoff['review_scope']!r} 与分支 {branch!r} tip "
            f"重算的 {scope!r} 不一致；提交内容偏离 review 内容，不能 amend——"
            f"无后继分支且 report 未 done 时用 `task.py recovery unwind {tid}` 撤销实现 commit 回到 active 重做"
        )
    # 顺序约定：review_scope 优先于 finish_tree_mismatch 判定，确保钩子改写交付内容
    # 始终归类为 review_scope_mismatch（必须 unwind），仅过程文件漂移才归类为 finish_tree_mismatch。
    worktree = (repo.primary_root / repo.worktree_rel(tid)).resolve()
    registered = worktree_paths(repo=repo).get(str(worktree)) == branch
    if expected := handoff.get("evidence"):
        try:
            actual = evidence_snapshot(
                worktree if registered else repo.primary_root, tid, expected,
                attempt=None if registered else attempt,
            )
        except ctx.TaskDataError as error:
            return "contract", "evidence", str(error)
        if actual != expected:
            changed = [path for path in expected if actual[path] != expected[path]]
            return "contract", "evidence", f"{tid} 实景证据 SHA-256 与评审回执不一致：{changed}"
    if registered:
        from repo_services.commit_txn import load as load_finish_txn, verify_committed_tree
        try:
            transaction = load_finish_txn(worktree)
            if transaction is not None:
                if any(transaction[key] != value for key, value in (("tid", tid), ("attempt", attempt), ("execution_id", execution_id))):
                    raise ctx.TaskDataError("遗留 finish 事务身份不匹配")
                verify_committed_tree(worktree, transaction)
        except ctx.TaskDataError as error:
            return "contract", "finish_tree_mismatch", str(error)
    if status == "done":
        from repo_domain.errors import ReviewDataError
        from repo_persistence.review_document import legacy_follow_up_refs
        from repo_services.review_service import evaluate_review
        from repo_persistence.task_store import scan_tasks, scan_tasks_at_ref
        try:
            with tempfile.TemporaryDirectory(prefix="repo-task-review-") as tmp:
                target = Path(tmp)
                for name in review_files:
                    text = review_texts.get(name)
                    if text is None:
                        if name in (ctx.PROGRESS_FILE, "task.md"):
                            raise ctx.TaskDataError(f"{branch}:{task['dir']}/{name} 不存在或无法读取")
                        continue
                    (target / name).write_text(text, encoding="utf-8")
                result = evaluate_review(target, fm, scope)
                if result["overall"] == "PASS":
                    legacy_refs = legacy_follow_up_refs(target / ctx.PROGRESS_FILE)
                    allowed_drafts = _allowed_new_draft_task_dirs(
                        before_entries,
                        after_entries,
                        {Path(task["dir"]).name},
                        blob_reader=lambda path, _oid: git_text_at_ref(impl_sha, path, repo=repo),
                    )
                    allowed_draft_tids = {name.split("_", 1)[0] for name in allowed_drafts}
                    if legacy_refs:
                        base_tasks = {t["tid"]: t for t in scan_tasks_at_ref(effective_base, repo=repo)}
                        primary_tasks = {
                            t["tid"]: t
                            for t in scan_tasks(repo=repo.primary_context)
                        }
                        validated_legacy = validate_legacy_disposition_refs(
                            tid,
                            legacy_refs,
                            allowed_new_draft_tids=allowed_draft_tids,
                            existing_tasks={**base_tasks, **primary_tasks},
                            allow_existing_done=True,
                        )
                    else:
                        validated_legacy = []
                    expected_follow_ups = sorted(
                        allowed_draft_tids | set(validated_legacy),
                        key=lambda item: int(item[1:]),
                    )
            if result["overall"] != "PASS":
                return "contract", "review_gate", (
                    f"review gate：overall={result['overall']} "
                    f"review_scope={result['review_scope']} "
                    f"missing_disposition={result['missing_disposition']} "
                    f"ac_review={result['ac_review']} "
                    f"ac_review_detail={result['ac_review_detail']}；"
                    "最终提交须有同内容的 PASS 证据"
                )
            if handoff["follow_up_tasks"] != expected_follow_ups:
                return "contract", "handoff", (
                    f"{handoff_path} follow_up_tasks={handoff['follow_up_tasks']!r} "
                    f"与交付新增草稿及遗留引用 {expected_follow_ups!r} 不符"
                )
        except (ctx.TaskDataError, ReviewDataError, OSError) as error:
            return "contract", "review_gate", f"review gate：{error}"
    detail = "分支 tip terminal + exact handoff + 恰好一个实现 commit + review_scope 一致"
    if not has_unmerged_commits(branch, repo=repo):
        detail += "（已合入）"
    return "ready", "ready", detail
