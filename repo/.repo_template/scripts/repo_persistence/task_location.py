"""Task location, review templates, and loading helpers."""
import copy
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import repo_persistence.context as ctx
from repo_persistence.markdown import (
    atomic_write_text, parse_front_matter, parse_front_matter_text, parse_tid_list,
)
from repo_persistence.git_runner import (
    _HEX_OID_RE,
    _get_head_short,
    _git,
    _list_local_branches_fast,
    _read_ref_sha,
    _standard_git_dirs,
    batch_cat_file,
    default_branch,
    has_unmerged_commits,
    primary_worktree_path,
    require_primary_worktree,
    worktree_paths,
)
from repo_persistence.ledger_store import ledger_read
from repo_persistence.task_store import (
    CommitSnapshotCache, _cache_key, _load_tasks_at_commit, _resolve_commit_sha,
    find_task, git_text_at_ref, load_owner_task_at_ref, scan_tasks,
)



@dataclass(frozen=True)
class TaskLocation:
    """单 task 的权威位置与锁定事实；由 tid 唯一决定，不依赖 cwd 或全仓扫描。

    worktree_root 为 None 表示无登记 worktree（主仓副本是滞后快照）。
    spec_source_sha 取自权威工作区的 progress.md，供规则/spec 基线锁定。
    """

    tid: str
    status: str
    spec_source_sha: str
    repo: ctx.RepoContext
    task_dir: Path
    worktree_root: Path | None


def _read_task_front_matter(path: Path) -> dict:
    """严格读取目标 progress.md；损坏即 fail-closed，定位到具体路径。"""
    try:
        text = path.read_text(encoding="utf-8", errors="strict")
    except (UnicodeDecodeError, OSError) as error:
        raise ctx.TaskDataError(f"{path} 读取失败：{error}") from error
    fm, _ = parse_front_matter_text(text, source=str(path))
    return fm


def _latest_start_event(tid: str, *, repo: ctx.RepoContext) -> dict | None:
    for event in reversed(ledger_read(tid=tid, repo=repo)):
        if event.get("event") == "start" and event.get("tid") == tid:
            return event
    return None


def _main_copy_location(tid: str, *, primary: ctx.RepoContext) -> TaskLocation:
    """无 start 登记时回退主仓副本：那是滞后快照，状态准入由用途层决定。"""
    directories = sorted(
        d for d in primary.tasks_dir.glob(f"{tid}_*")
        if d.is_dir() and (d / ctx.PROGRESS_FILE).is_file()
    )
    if not directories:
        raise ctx.TaskNotFoundError(f"{tid} 不存在于 {primary.rel(primary.tasks_dir)}")
    if len(directories) > 1:
        names = ", ".join(d.name for d in directories)
        raise ctx.TaskDataError(f"{tid} 对应多个 task 目录：{names}")
    main_dir = directories[0]
    main_fm = _read_task_front_matter(main_dir / ctx.PROGRESS_FILE)
    if main_fm.get("tid") != tid:
        raise ctx.TaskDataError(
            f"{main_dir.name} 的 {ctx.PROGRESS_FILE} tid={main_fm.get('tid')!r}，与 {tid} 不一致"
        )
    return TaskLocation(
        tid=tid,
        status=str(main_fm.get("status", "")),
        spec_source_sha=str(main_fm.get("spec_source_sha", "") or ""),
        repo=primary,
        task_dir=main_dir.resolve(),
        worktree_root=None,
    )


def resolve_task_location(tid: str, *, repo: ctx.RepoContext) -> TaskLocation:
    """单 task 定位：身份来自 start 时的 ledger 登记，用 Git 验证现场仍成立。

    ledger 的 start 事件是 start 创建 worktree 时原子写入的权威登记，含
    branch / worktree / spec_source_sha。不再用分支前缀、路径约定或内容相似度
    重新发现身份；登记与现场任一不符即硬失败并输出差异，交 recovery 处理。
    """
    if not ctx.TID_RE.fullmatch(tid):
        raise ctx.TaskDataError(f"tid 非法：{tid!r}")
    primary = repo.primary_context
    start = _latest_start_event(tid, repo=primary)
    if start is None:
        return _main_copy_location(tid, primary=primary)

    branch = str(start.get("branch") or "")
    worktree_rel = str(start.get("worktree") or "")
    locked_sha = str(start.get("spec_source_sha") or "")
    if not branch or not worktree_rel or not locked_sha:
        raise ctx.TaskDataError(f"{tid} 的 start 登记缺 branch/worktree/spec_source_sha：{start}")

    expected = (primary.primary_root / worktree_rel).resolve()
    if expected == primary.root.resolve():
        raise ctx.TaskDataError(
            f"{tid} 登记的 worktree 路径与主工作区相同：{expected}；拒绝把主工作区当任务 worktree"
        )

    registered = worktree_paths(repo=primary)
    actual_branch = registered.get(str(expected))
    if actual_branch != branch:
        branches_at = {p: b for p, b in registered.items() if b == branch}
        raise ctx.TaskDataError(
            f"{tid} 登记 branch={branch!r} worktree={expected}，"
            f"但 Git 登记该路径分支={actual_branch!r}、该分支路径={branches_at}"
        )

    task_rel = f"docs/tasks/{branch}"
    progress = expected / task_rel / ctx.PROGRESS_FILE
    if not progress.is_file():
        raise ctx.TaskDataError(f"{tid} 登记 worktree {expected} 缺 {task_rel}/{ctx.PROGRESS_FILE}")
    fm = _read_task_front_matter(progress)
    if fm.get("tid") != tid:
        raise ctx.TaskDataError(
            f"{branch!r} 的 {ctx.PROGRESS_FILE} tid={fm.get('tid')!r}，与 {tid} 不一致"
        )
    fm_sha = str(fm.get("spec_source_sha") or "")
    if fm_sha != locked_sha:
        raise ctx.TaskDataError(
            f"{tid} spec_source_sha 与 start 登记不一致："
            f"ledger={locked_sha[:12]} progress={fm_sha[:12]}"
        )

    return TaskLocation(
        tid=tid,
        status=str(fm.get("status", "")),
        spec_source_sha=locked_sha,
        repo=ctx.RepoContext.for_root(expected),
        task_dir=(expected / task_rel).resolve(),
        worktree_root=expected,
    )


_REVIEW_TEMPLATE_DIR = ".repo_template/docs/review_prompts"


_REVIEW_TEMPLATE_FILES = (
    "code_prompt.md", "test_prompt.md", "general_prompt.md", "share_prompt.md",
)


def load_review_templates(spec_source_sha: str, *, repo: ctx.RepoContext) -> dict[str, str]:
    """从 task 锁定的来源 commit 读取 review 提示词模板，规则与 spec 基线同源。

    与 cwd、入口脚本位置、主仓当前模板内容无关；缺失或损坏 fail-closed。
    """
    if not spec_source_sha:
        raise ctx.TaskDataError("review 模板读取失败：缺 spec_source_sha")
    r = _git(
        ["ls-tree", "-r", "-z", "--end-of-options", spec_source_sha, "--", _REVIEW_TEMPLATE_DIR],
        repo=repo,
    )
    if r.returncode != 0:
        raise ctx.TaskDataError(
            f"无法读取 {spec_source_sha[:12]}:{_REVIEW_TEMPLATE_DIR}：{r.stderr.strip()}"
        )
    blobs: dict[str, str] = {}
    for item in r.stdout.split("\0"):
        if not item:
            continue
        meta, path = item.split("\t", 1)
        parts = meta.split()
        if len(parts) >= 3 and parts[1] == "blob":
            blobs[path] = parts[2]
    contents: dict[str, str] = {}
    wanted: list[tuple[str, str]] = []
    for name in _REVIEW_TEMPLATE_FILES:
        rel = f"{_REVIEW_TEMPLATE_DIR}/{name}"
        oid = blobs.get(rel)
        if not oid:
            raise ctx.TaskDataError(f"{spec_source_sha[:12]}:{rel} 不存在")
        wanted.append((name, oid))
    fetched = batch_cat_file([oid for _, oid in wanted], repo=repo)
    for name, oid in wanted:
        raw = fetched.get(oid)
        rel = f"{_REVIEW_TEMPLATE_DIR}/{name}"
        if raw is None:
            raise ctx.TaskDataError(f"{spec_source_sha[:12]}:{rel} 无法读取")
        try:
            contents[name] = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as error:
            raise ctx.TaskDataError(
                f"{spec_source_sha[:12]}:{rel} UTF-8 解码失败：{error}"
            ) from error
    return contents


def load_task(
    tid: str, *, repo: ctx.RepoContext,
) -> tuple[dict, Path, dict, str]:
    """返回 (索引记录, progress.md 路径, front matter, 正文)。"""
    task = find_task(tid, scan_tasks(repo=repo))
    if not task:
        sys.exit(
            f"{tid} 不存在于当前工作区（{repo.rel(repo.root) or repo.name}）。"
            "进行中 task 的文档随其 worktree，请在对应 worktree 内执行"
        )
    path = repo.root / task["dir"] / ctx.PROGRESS_FILE
    fm, body = parse_front_matter(path)
    return task, path, fm, body


def load_task_at_ref(
    tid: str, ref: str, *, root: Path | None = None,
    repo: ctx.RepoContext,
    cache: CommitSnapshotCache | None = None,
) -> tuple[dict, dict, str]:
    """返回指定 ref 中的 (索引记录, front matter, 正文)。"""
    target = root or repo.root
    commit_sha: str | None = None
    if cache is not None and ref and _HEX_OID_RE.fullmatch(ref):
        repo_key = _cache_key(target, repo.template_dir.name)
        if cache.get_commit(repo_key, ref) is not None:
            commit_sha = ref
    if commit_sha is None:
        commit_sha = _resolve_commit_sha(ref, label=f"ref {ref!r}", root=root, repo=repo)
    snapshot = _load_tasks_at_commit(
        commit_sha,
        ref_label=ref,
        root=root,
        repo=repo,
        cache=cache,
    )
    task = snapshot.task_by_tid.get(tid)
    if not task:
        raise ctx.TaskNotFoundError(f"{tid} 不存在于 ref {ref!r}")
    fm, body = snapshot.document_by_tid[tid]
    return copy.deepcopy(task), copy.deepcopy(fm), body


def _resolve_primary_commit(
    root: Path | None = None, *, repo: ctx.RepoContext,
) -> tuple[str, str]:
    primary = default_branch(root=root, repo=repo)
    sha = _resolve_commit_sha(
        f"refs/heads/{primary}", label=f"主干分支 {primary!r}", root=root, repo=repo
    )
    return primary, sha


def load_task_document_at_ref(
    tid: str, ref_sha: str, *, root: Path | None = None,
    repo: ctx.RepoContext,
    cache: CommitSnapshotCache | None = None,
) -> tuple[dict, dict, str]:
    """读取固定提交下指定条目的状态和正文。"""
    target = root or repo.root
    repo_key = _cache_key(target, repo.template_dir.name)
    cache_store = cache if cache is not None else CommitSnapshotCache()

    snap = cache_store.get_commit(repo_key, ref_sha)
    if snap is not None:
        task = snap.task_by_tid.get(tid)
        if task is not None and tid in snap.document_by_tid:
            fm, body = snap.document_by_tid[tid]
            return copy.deepcopy(task), copy.deepcopy(fm), body
        raise ctx.TaskNotFoundError(f"{ref_sha}: 缺自身 task {tid}")

    owner_bundle = cache_store.get_owner(repo_key, ref_sha, tid)
    if owner_bundle is not None:
        record, fm, body = owner_bundle
        return copy.deepcopy(record), copy.deepcopy(fm), body

    record = load_owner_task_at_ref(tid, ref_sha, root=root, repo=repo, cache=cache_store)
    owner_bundle = cache_store.get_owner(repo_key, ref_sha, tid)
    if owner_bundle is not None:
        r, f, b = owner_bundle
        return copy.deepcopy(r), copy.deepcopy(f), b

    path = f"{record['dir']}/{ctx.PROGRESS_FILE}"
    fm, body = parse_front_matter_text(
        git_text_at_ref(ref_sha, path, root=root, repo=repo),
        source=f"{ref_sha}:{path}",
    )
    cache_store.set_owner(repo_key, ref_sha, tid, (record, fm, body))
    return record, fm, body


def load_task_todo_baseline(
    tid: str, *, root: Path | None = None,
    repo: ctx.RepoContext,
) -> tuple[dict, dict, str, str]:
    """解析 task 启动时的初始 todo 定义 (task, fm, body, source_commit_sha)。

    Issue #90：主干 default_branch 是所有 todo task 创建与调度维护的唯一权威。
    只从主干 todo 单源读取并锁定主干 commit SHA；
    缺失、状态不符和数据损坏明确报错，不回退到代码 anchor。
    """
    primary_branch, primary_sha = _resolve_primary_commit(root=root, repo=repo)
    task, fm, body = load_task_document_at_ref(tid, primary_sha, root=root, repo=repo)
    if fm.get("status") != "todo":
        raise ctx.TaskDataError(
            f"{tid} 在主干 {primary_branch!r} ({primary_sha[:12]}) 中 "
            f"status={fm.get('status')!r} 非 todo"
        )
    return task, fm, body, primary_sha


def resolve_baseline_spec_text(
    tid: str, spec_rel: str, spec_source_sha: str, *, repo: ctx.RepoContext,
) -> tuple[str, str]:
    """解析 spec 的契约基线文本与来源 commit SHA，供 render_review_prompts 与监控共用（A04/C90）。

    Issue #90：读取启动时锁定的固定来源 commit SHA (spec_source_sha)；
    验证该位置的初始 todo 状态；缺失、空值、非 todo、Git 故障或数据损坏明确报错，
    不回退到 diff_anchor 猜测。仓库身份必须由调用方显式传入，不读 CWD。
    """
    if not spec_source_sha or not isinstance(spec_source_sha, str):
        raise ctx.TaskDataError(f"spec_source_sha 缺失或为空（got {spec_source_sha!r}）")
    source_sha = _resolve_commit_sha(spec_source_sha, label="spec_source_sha", repo=repo)
    progress_path = f"{Path(spec_rel).parent.as_posix()}/{ctx.PROGRESS_FILE}"

    r = _git(
        ["ls-tree", "-z", "--end-of-options", source_sha, "--", progress_path, spec_rel],
        repo=repo,
    )
    if r.returncode != 0:
        raise ctx.TaskDataError(f"无法读取 {source_sha}:{progress_path}：{r.stderr.strip()}")

    blobs: dict[str, str] = {}
    for item in r.stdout.split("\0"):
        if not item:
            continue
        meta, p = item.split("\t", 1)
        parts = meta.split()
        if len(parts) >= 3 and parts[1] == "blob":
            blobs[p] = parts[2]

    if progress_path not in blobs:
        raise ctx.TaskNotFoundError(f"{source_sha[:12]}:{progress_path} 不存在或无法读取")

    needed_oids = [blobs[progress_path]]
    if spec_rel in blobs:
        needed_oids.append(blobs[spec_rel])

    cat_map = batch_cat_file(needed_oids, repo=repo)
    prog_bytes = cat_map.get(blobs[progress_path])
    if prog_bytes is None:
        raise ctx.TaskNotFoundError(f"{source_sha[:12]}:{progress_path} 不存在或无法读取")

    try:
        source_text = prog_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ctx.TaskDataError(f"{source_sha}:{progress_path}: 不是有效的 UTF-8 文档") from error
    source_fm, _ = parse_front_matter_text(source_text, source=f"{source_sha}:{progress_path}")
    if source_fm.get("status") != "todo":
        raise ctx.TaskDataError(
            f"spec_source_sha {source_sha[:12]} 处 {tid} status={source_fm.get('status')!r} 非 todo"
        )

    if spec_rel not in blobs:
        raise ctx.TaskNotFoundError(f"{source_sha[:12]}:{spec_rel} 不存在或无法读取")
    spec_bytes = cat_map.get(blobs[spec_rel])
    if spec_bytes is None:
        raise ctx.TaskNotFoundError(f"{source_sha[:12]}:{spec_rel} 不存在或无法读取")

    try:
        spec_text = spec_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ctx.TaskDataError(f"{source_sha}:{spec_rel}: 不是有效的 UTF-8 文档") from error
    return spec_text, source_sha


def require_status(fm: dict, *allowed: str) -> None:
    if fm["status"] not in allowed:
        sys.exit(f"{fm['tid']} status={fm['status']}，需要 {allowed}")


def append_note(fm: dict, text: str) -> None:
    fm["note"] = f"{fm['note']}; {text}" if fm.get("note") else text


def append_audit(action: str, *, tid: str, fr: str, to: str, reason: str,
                 slug: str = "", title: str = "",
                 repo: ctx.RepoContext) -> None:
    """append 一行审计。字段内的 `|` 与换行会被替换，保证行格式可 grep。"""
    def clean(value: str) -> str:
        return re.sub(r"\s+", " ", str(value).replace("|", "/")).strip()

    repo.audit_path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(ctx.TZ_CN).isoformat(timespec="seconds")
    parts = [ts, action, f"tid={tid}", f"from={fr}", f"to={to}", f"head={_get_head_short(repo=repo)}"]
    if slug:
        parts.append(f"slug={clean(slug)}")
    if title:
        parts.append(f"title={clean(title)}")
    parts.append(f"reason={clean(reason)}")
    try:
        with repo.audit_path.open("a", encoding="utf-8") as f:
            f.write(" | ".join(parts) + "\n")
    except OSError as error:
        # fail-closed：审计失败抛 TaskDataError，调用方据此决定回滚/中止，
        # 避免「状态已迁移、审计缺失、不可重试」（F15）
        raise ctx.TaskDataError(
            f"审计写入失败（{action} tid={tid}）：{error}"
        ) from error
