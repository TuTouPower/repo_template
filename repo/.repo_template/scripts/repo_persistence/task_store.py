"""Task records, snapshots, and effective-state discovery."""
import copy
import json
import os
import re
import sys
from collections import Counter, OrderedDict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

import repo_persistence.context as ctx
from repo_persistence.markdown import atomic_write_text, parse_front_matter, parse_front_matter_text, parse_tid_list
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



@dataclass(frozen=True)
class CommitTaskSnapshot:
    commit_sha: str
    tasks: tuple[dict, ...]
    task_by_tid: dict[str, dict]
    document_by_tid: dict[str, tuple[dict, str]]


class CommitSnapshotCache:
    """操作内确定 commit 只读解析结果缓存。

    显式注入到调用链，不设模块级全局实例；有界 LRU 防止长操作内内存单调增长。
    repo_key 由调用方带上模板名，同一 commit 换模板名不会命中旧快照。
    """

    def __init__(self, max_entries: int = 256) -> None:
        self._max_entries = max_entries
        self._commit_cache: OrderedDict[tuple[str, str], CommitTaskSnapshot] = OrderedDict()
        self._owner_cache: OrderedDict[tuple[str, str, str], tuple[dict, dict, str]] = OrderedDict()

    @staticmethod
    def _get(store: OrderedDict, key):
        if key not in store:
            return None
        store.move_to_end(key)
        return store[key]

    def _set(self, store: OrderedDict, key, value) -> None:
        store[key] = value
        store.move_to_end(key)
        while len(store) > self._max_entries:
            store.popitem(last=False)

    def get_commit(self, repo_key: str, sha: str) -> CommitTaskSnapshot | None:
        return self._get(self._commit_cache, (repo_key, sha))

    def set_commit(self, repo_key: str, sha: str, snapshot: CommitTaskSnapshot) -> None:
        self._set(self._commit_cache, (repo_key, sha), snapshot)

    def get_owner(self, repo_key: str, sha: str, tid: str) -> tuple[dict, dict, str] | None:
        return self._get(self._owner_cache, (repo_key, sha, tid))

    def set_owner(self, repo_key: str, sha: str, tid: str, bundle: tuple[dict, dict, str]) -> None:
        self._set(self._owner_cache, (repo_key, sha, tid), bundle)

    def clear(self) -> None:
        self._commit_cache.clear()
        self._owner_cache.clear()


def _cache_key(target: Path, template_name: str) -> str:
    """缓存键含模板名，避免同一 commit 换模板名返回错误快照（DS L214）。"""
    return f"{target.resolve()}|{template_name}"


def task_schedule_references(
    target_tid: str, tasks: list[dict] | None = None, *, repo: ctx.RepoContext | None = None,
) -> list[str]:
    """返回可调度非终态 task（todo/active）中引用 target_tid 的字段，供 drop/park 拒绝悬空边。

    draft/parked 不允许持有调度边，done/dropped 历史边无脚本清理途径，均不阻断。
    """
    references = []
    if tasks is None:
        if repo is None:
            raise ValueError("task_schedule_references 需要 tasks 或 repo")
        tasks = scan_tasks(repo=repo)
    for task in tasks:
        if task["tid"] == target_tid:
            continue
        if task["status"] not in ctx.STATUS_ORDER:
            continue
        for field in ("depends_on", "conflicts_with"):
            tids = parse_tid_list(task.get(field, ""), field=f"{task['tid']}.{field}")
            if target_tid in tids:
                references.append(f"{task['tid']}.{field}")
    return references


def task_record(fm: dict, *, directory: str, source: str) -> dict:
    """校验 task front matter 与目录身份，返回统一状态记录。"""
    tid = fm.get("tid", "")
    match = ctx.TID_RE.fullmatch(tid)
    if not match:
        raise ctx.TaskDataError(
            f"{source}: front matter tid 非法（须四位 t0001~t9999，收到 {tid!r}）"
        )
    created_at = fm.get("created_at")
    if created_at:
        try:
            ctx.validate_created_at(str(created_at))
        except ValueError as error:
            raise ctx.TaskDataError(f"{source}: {error}") from error
    if not ctx.SLUG_RE.fullmatch(str(fm.get("slug", "") or "")):
        raise ctx.TaskDataError(
            f"{source}: slug 非法（须匹配 {ctx.SLUG_RE.pattern}，收到 {fm.get('slug', '')!r}）"
        )
    expected = f"{tid}_{fm.get('slug', '')}"
    if Path(directory).name != expected:
        raise ctx.TaskDataError(f"{directory}: 目录名与 front matter 不符（应为 {expected}）")
    kind = fm.get("kind", "")
    if kind not in ctx.TASK_KINDS:
        raise ctx.TaskDataError(
            f"{source}: kind 非法（{kind!r}；期望 {ctx.TASK_KINDS}）"
        )
    status = fm.get("status", "")
    if status not in ctx.VALID_STATUSES:
        raise ctx.TaskDataError(f"{source}: status 非法（{status!r}）")
    delivery_mode = fm.get("delivery_mode", "")
    if status == "done":
        if delivery_mode not in ("standard", "direct"):
            raise ctx.TaskDataError(
                f"{source}: status=done 时 delivery_mode 非法（{delivery_mode!r}；须为 'standard' 或 'direct'）"
            )
    elif delivery_mode != "":
        raise ctx.TaskDataError(
            f"{source}: status={status} 时 delivery_mode 必须为空（收到 {delivery_mode!r}）"
        )
    resolution = fm.get("resolution", "")
    if status == "dropped":
        if resolution not in ctx.VALID_DROP_RESOLUTIONS:
            raise ctx.TaskDataError(
                f"{source}: status=dropped 时 resolution 非法（{resolution!r}；期望 {ctx.VALID_DROP_RESOLUTIONS}）"
            )
    elif resolution != "":
        raise ctx.TaskDataError(
            f"{source}: status={status} 时 resolution 必须为空（收到 {resolution!r}）"
        )
    note = fm.get("note", "")
    if status in ("parked", "dropped") and not str(note).strip():
        raise ctx.TaskDataError(f"{source}: status={status} 时 note（理由）不能为空")
    review_level = fm.get("review_level", "")
    branch = str(fm.get("branch", "") or "")
    worktree = str(fm.get("worktree", "") or "")
    diff_anchor = str(fm.get("diff_anchor", "") or "")
    spec_source_sha = str(fm.get("spec_source_sha", "") or "")
    own_branch = f"{tid}_{fm.get('slug', '')}"

    def require_derived_worktree(value: str, *, allow_empty: bool = False) -> None:
        # worktree 恒为同级派生目录 ../<主仓名>_<tid>；仓名不可知，只验单层形态与归属后缀。
        if not value:
            if not allow_empty:
                raise ctx.TaskDataError(f"{source}: status={status} 时 worktree 必须为派生路径")
            return
        parsed = PurePosixPath(value)
        if (
            "\\" in value or parsed.is_absolute() or len(parsed.parts) != 2
            or parsed.parts[0] != ".." or not parsed.parts[1].endswith(f"_{tid}")
            or parsed.parts[1] in (".", "..")
        ):
            raise ctx.TaskDataError(
                f"{source}: status={status} 时 worktree 非法（须为 ../<repo>_{tid} 派生路径，收到 {value!r}）"
            )

    if status in ("draft", "parked") or (status == "done" and delivery_mode == "direct"):
        for empty_field in ("branch", "worktree", "diff_anchor", "spec_source_sha", "review_level"):
            if fm.get(empty_field, "") != "":
                raise ctx.TaskDataError(
                    f"{source}: status={status}（{delivery_mode or 'unscheduled'}）时 {empty_field} 必须为空"
                )
        if status in ("draft", "parked"):
            for sched_field in ("depends_on", "conflicts_with"):
                if fm.get(sched_field, "") != "":
                    raise ctx.TaskDataError(
                        f"{source}: status={status} 时 {sched_field} 必须为空"
                    )
    elif status == "todo":
        if review_level not in ctx.REVIEW_LEVELS:
            raise ctx.TaskDataError(
                f"{source}: status={status} 时 review_level 非法（{review_level!r}）"
            )
        for empty_field in ("branch", "worktree", "diff_anchor", "spec_source_sha"):
            if fm.get(empty_field, "") != "":
                raise ctx.TaskDataError(
                    f"{source}: status=todo 时 {empty_field} 必须为空"
                )
    elif status == "active":
        if review_level not in ctx.REVIEW_LEVELS:
            raise ctx.TaskDataError(
                f"{source}: status={status} 时 review_level 非法（{review_level!r}）"
            )
        if branch != own_branch:
            raise ctx.TaskDataError(
                f"{source}: status=active 时 branch 必须为自身分支 {own_branch!r}（收到 {branch!r}）"
            )
        require_derived_worktree(worktree)
        if not diff_anchor:
            raise ctx.TaskDataError(f"{source}: status=active 时 diff_anchor 不能为空")
        if not spec_source_sha:
            raise ctx.TaskDataError(f"{source}: status=active 时 spec_source_sha 不能为空")
    elif status == "done" and delivery_mode == "standard":
        if review_level not in ctx.REVIEW_LEVELS:
            raise ctx.TaskDataError(
                f"{source}: status={status} 时 review_level 非法（{review_level!r}）"
            )
        if branch != own_branch:
            raise ctx.TaskDataError(
                f"{source}: status={status} 时 branch 必须为自身分支 {own_branch!r}（收到 {branch!r}）"
            )
        if worktree != "":
            raise ctx.TaskDataError(
                f"{source}: status=done 时 worktree 必须为空（收到 {worktree!r}）"
            )
        if not diff_anchor:
            raise ctx.TaskDataError(f"{source}: status=done 时 diff_anchor 不能为空")
        if not spec_source_sha:
            raise ctx.TaskDataError(f"{source}: status=done 时 spec_source_sha 不能为空")
    elif status == "dropped":
        if review_level not in ("",) + tuple(ctx.REVIEW_LEVELS):
            raise ctx.TaskDataError(
                f"{source}: status={status} 时 review_level 非法（{review_level!r}）"
            )
        if branch or worktree or diff_anchor or spec_source_sha:
            # 已启动形态：调度字段须完整且归属自身；未启动形态四字段须同时为空（上行已保证）。
            if branch != own_branch:
                raise ctx.TaskDataError(
                    f"{source}: status=dropped 时 branch 必须为空或自身分支 {own_branch!r}（收到 {branch!r}）"
                )
            if not diff_anchor or not spec_source_sha:
                raise ctx.TaskDataError(
                    f"{source}: status=dropped 时 diff_anchor/spec_source_sha 须与 branch 同时存在"
                )
            if review_level not in ctx.REVIEW_LEVELS:
                raise ctx.TaskDataError(
                    f"{source}: status=dropped 时 review_level 非法（{review_level!r}）"
                )
            require_derived_worktree(worktree, allow_empty=True)
    spec_raw = str(fm.get("spec", "") or "").strip()
    if spec_raw:
        spec_tokens = [token.strip() for token in spec_raw.split(",") if token.strip()]
        if len(spec_tokens) != len(set(spec_tokens)):
            raise ctx.TaskDataError(f"{source}: spec 存在重复 slug（{spec_raw!r}）")
        for slug_token in spec_tokens:
            if not ctx.SLUG_RE.fullmatch(slug_token):
                raise ctx.TaskDataError(
                    f"{source}: spec slug 非法（须匹配 {ctx.SLUG_RE.pattern}，收到 {slug_token!r}）"
                )
    record = {k: fm.get(k, "") for k in ctx.FRONT_MATTER_KEYS}
    record["dir"] = directory
    return record


def _corrupt_task_record(directory: str, error: Exception) -> dict:
    tid, _, slug = Path(directory).name.partition("_")
    return {
        "tid": tid, "slug": slug, "dir": directory, "title": f"({ctx.PROGRESS_FILE} 损坏)",
        "status": "corrupt", "note": f"{directory} 数据损坏：{error}",
    }


def _validate_task_records(tasks: list[dict], *, report_corrupt: bool = False) -> list[dict]:
    dup = {tid for tid, n in Counter(t["tid"] for t in tasks).items() if n > 1}
    if dup:
        if not report_corrupt:
            raise ctx.TaskDataError(f"重复 tid：{sorted(dup)}")
        paths_by_tid = {tid: [] for tid in dup}
        for task in tasks:
            if task["tid"] in dup:
                paths_by_tid[task["tid"]].append(task["dir"])
        tasks = [task for task in tasks if task["tid"] not in dup]
        tasks.extend(
            _corrupt_task_record(paths[0], ctx.TaskDataError(f"重复 tid {tid}：{', '.join(paths)}"))
            for tid, paths in paths_by_tid.items()
        )
    tasks.sort(key=lambda t: int(ctx.TID_RE.match(t["tid"]).group(1)))
    return tasks


def _include_task_directory(
    name: str,
    template_name: str,
    excluded_tids: Collection[str],
    *,
    report_corrupt: bool,
    ignore_staging: bool = False,
) -> bool:
    if ignore_staging and name.startswith(".tmp_"):
        return False
    return (
        name != template_name and name.partition("_")[0] not in excluded_tids
        and (not report_corrupt or ctx.TASK_BRANCH_RE.fullmatch(name) is not None)
    )


def _scan_tasks_in_directory(
    tasks_dir: Path,
    *,
    template_name: str = "task_template",
    overrides: dict[Path, str] | None = None,
    excluded_tids: Collection[str] = (),
    report_corrupt: bool = False,
) -> list[dict]:
    tasks = []
    if not tasks_dir.is_dir():
        return []
    for directory in sorted(tasks_dir.iterdir()):
        if not _include_task_directory(
            directory.name,
            template_name,
            excluded_tids,
            report_corrupt=report_corrupt,
            ignore_staging=True,
        ):
            continue
        if not directory.is_dir():
            continue
        note_md = directory / ctx.PROGRESS_FILE
        rel = f"docs/tasks/{directory.name}"
        try:
            if overrides and note_md in overrides:
                raw_text = overrides[note_md]
            else:
                if not note_md.is_file():
                    raise ctx.TaskDataError(f"{note_md.parent}: 缺 {ctx.PROGRESS_FILE}")
                raw_text = note_md.read_text(encoding="utf-8")
            fm, _ = parse_front_matter_text(raw_text, source=str(note_md))
            task = task_record(fm, directory=rel, source=str(note_md))
        except (ctx.TaskDataError, OSError, UnicodeError) as error:
            if not report_corrupt:
                raise
            task = _corrupt_task_record(rel, ctx.TaskDataError(f"{note_md}: {error}"))
        tasks.append(task)
    return _validate_task_records(tasks, report_corrupt=report_corrupt)


def scan_tasks(
    *,
    repo: ctx.RepoContext,
    overrides: dict[Path, str] | None = None,
) -> list[dict]:
    """扫描当前工作区 task，按 tid 升序返回状态记录。"""
    return _scan_tasks_in_directory(
        repo.tasks_dir, template_name=repo.template_dir.name, overrides=overrides,
    )


def scan_tasks_in_worktree(
    root: Path, *, template_name: str = "task_template",
    excluded_tids: Collection[str] = (), report_corrupt: bool = False,
) -> list[dict]:
    """扫描另一登记 worktree 的 task 状态，不修改 task.py 全局路径。"""
    return _scan_tasks_in_directory(
        root / "docs" / "tasks", template_name=template_name,
        excluded_tids=excluded_tids, report_corrupt=report_corrupt,
    )


def git_text_at_ref(
    ref: str, path: str, *, root: Path | None = None,
    repo: ctx.RepoContext,
) -> str:
    r = _git(["show", f"{ref}:{path}"], root=root, repo=repo)
    if r.returncode != 0:
        raise ctx.TaskDataError(f"{ref}:{path} 不存在或无法读取")
    return r.stdout


def _load_tasks_at_commit(
    commit_sha: str,
    *,
    ref_label: str | None = None,
    root: Path | None = None,
    repo: ctx.RepoContext | None = None,
    template_name: str | None = None,
    cache: CommitSnapshotCache | None = None,
) -> CommitTaskSnapshot:
    target = root or (repo.root if repo is not None else None)
    if target is None:
        raise ctx.TaskDataError("读取 commit tasks 需要显式 repo 或 root")
    if template_name is None:
        if repo is None:
            raise ctx.TaskDataError("扫描 ref 需要显式 repo 或 template_name")
        template_name = repo.template_dir.name
    repo_key = _cache_key(target, template_name)
    cache_store = cache if cache is not None else CommitSnapshotCache()

    cached = cache_store.get_commit(repo_key, commit_sha)
    if cached is not None:
        return cached

    documents = _read_task_documents_at_commit(
        commit_sha, display_ref=ref_label or commit_sha, root=root, repo=repo,
        template_name=template_name,
    )
    tasks = _validate_task_records([task for task, _, _ in documents])
    snapshot = CommitTaskSnapshot(
        commit_sha=commit_sha,
        tasks=tuple(tasks),
        task_by_tid={task["tid"]: task for task in tasks},
        document_by_tid={task["tid"]: (fm, body) for task, fm, body in documents},
    )
    cache_store.set_commit(repo_key, commit_sha, snapshot)
    return snapshot


def _read_task_documents_at_commit(
    commit_sha: str,
    *,
    display_ref: str,
    template_name: str,
    root: Path | None = None,
    repo: ctx.RepoContext | None = None,
    excluded_tids: Collection[str] = (),
    report_corrupt: bool = False,
) -> list[tuple[dict, dict, str]]:
    """批量读取指定提交中的 task 状态，可略过不参与本次投影的 tid。"""
    r = _git(
        [
            "ls-tree", "-r", "-z", "--end-of-options", commit_sha, "--",
            "docs/tasks",
        ],
        root=root, repo=repo,
    )
    if r.returncode != 0:
        raise ctx.TaskDataError(f"无法读取 ref {display_ref!r}：{r.stderr.strip()}")

    tree_blobs: dict[str, str] = {}
    discovered_dirs: set[str] = set()

    for item in r.stdout.split("\0"):
        if not item:
            continue
        meta, path = item.split("\t", 1)
        parts = meta.split()
        if len(parts) >= 3 and parts[1] == "blob":
            tree_blobs[path] = parts[2]

        if path.startswith("docs/tasks/"):
            rest = path[len("docs/tasks/") :]
            if "/" in rest:
                name = rest.split("/", 1)[0]
                discovered_dirs.add(name)

    needed_notes: list[tuple[str, str, str | None]] = []
    for name in sorted(discovered_dirs):
        if not _include_task_directory(name, template_name, excluded_tids, report_corrupt=report_corrupt):
            continue
        directory = f"docs/tasks/{name}"
        progress_path = f"{directory}/{ctx.PROGRESS_FILE}"
        oid = tree_blobs.get(progress_path)
        needed_notes.append((directory, progress_path, oid))

    oids = [oid for _, _, oid in needed_notes if oid is not None]
    blob_map = batch_cat_file(oids, root=root, repo=repo)

    documents = []
    for directory, progress_path, oid in needed_notes:
        source = f"{display_ref}:{progress_path}"
        try:
            raw_content = blob_map.get(oid) if oid is not None else None
            if raw_content is None:
                raise ctx.TaskDataError(f"{display_ref}:{directory}: 缺 {ctx.PROGRESS_FILE}")
            try:
                text = raw_content.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ctx.TaskDataError(f"{source}: 不是有效的 UTF-8 文档") from error
            fm, body = parse_front_matter_text(text, source=source)
            record = task_record(fm, directory=directory, source=source)
        except ctx.TaskDataError as error:
            if not report_corrupt:
                raise
            record, fm, body = _corrupt_task_record(directory, error), {}, ""
        documents.append((record, fm, body))
    return documents


def scan_tasks_at_ref(
    ref: str, *, root: Path | None = None, repo: ctx.RepoContext,
    template_name: str | None = None,
    cache: CommitSnapshotCache | None = None,
) -> list[dict]:
    """扫描指定 commit/ref 中的 task，不签出、不写工作区。

    与 scan_tasks() 一致：只枚举 docs/tasks 下一级目录，
    每个目录必须存在根 progress.md；嵌套 progress.md 忽略，缺根 progress.md 报数据损坏。
    """
    commit_sha = _resolve_commit_sha(ref, label=f"ref {ref!r}", root=root, repo=repo)
    snapshot = _load_tasks_at_commit(
        commit_sha,
        ref_label=ref,
        root=root,
        repo=repo,
        template_name=template_name,
        cache=cache,
    )
    return [copy.deepcopy(t) for t in snapshot.tasks]


def find_task(tid: str, tasks: list[dict]) -> dict | None:
    for t in tasks:
        if t["tid"] == tid:
            return t
    return None


def _task_branch_names(tid: str, *, repo: ctx.RepoContext) -> list[str]:
    """本地属于该 tid 的 task 分支名列表（形如 {tid}_{slug}）。"""
    dirs = _standard_git_dirs(repo.root)
    if dirs is not None:
        fast = _list_local_branches_fast(dirs[1])
        if fast is not None:
            prefix = f"{tid}_"
            return [b for b in fast if b.startswith(prefix) and ctx.TASK_BRANCH_RE.fullmatch(b)]
    r = _git(["branch", "--format=%(refname:short)", "--list", f"{tid}_*"], repo=repo)
    if r.returncode != 0:
        return []
    return [b.strip() for b in r.stdout.splitlines() if ctx.TASK_BRANCH_RE.fullmatch(b.strip())]


def load_owner_task_at_ref(
    tid: str, ref: str, *, root: Path | None = None,
    repo: ctx.RepoContext,
    cache: CommitSnapshotCache | None = None,
) -> dict:
    """只读 ref 中该 tid 自身的 task，避免为一条分支扫描全部 task（Issue #77）。"""
    if repo is None:
        raise ctx.TaskDataError("读取 owner task 需要显式 repo")
    target = root or repo.root
    template_name = repo.template_dir.name
    repo_key = _cache_key(target, template_name)
    cache_store = cache if cache is not None else CommitSnapshotCache()

    commit_sha = None
    if ref and not ref.startswith("-"):
        r_sha = _git(
            ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
            root=root, repo=repo,
        )
        if r_sha.returncode == 0 and r_sha.stdout.strip():
            commit_sha = r_sha.stdout.strip()

    if commit_sha is not None:
        snap = cache_store.get_commit(repo_key, commit_sha)
        if snap is not None:
            task = snap.task_by_tid.get(tid)
            if task is not None:
                return copy.deepcopy(task)
            raise ctx.TaskNotFoundError(f"{ref}: 缺自身 task {tid}")

        owner_bundle = cache_store.get_owner(repo_key, commit_sha, tid)
        if owner_bundle is not None:
            return copy.deepcopy(owner_bundle[0])

    r = _git([
        "ls-tree", "-r", "-z", "--end-of-options", ref, "--",
        "docs/tasks",
    ], root=root, repo=repo)
    if r.returncode != 0:
        raise ctx.TaskDataError(f"无法读取 ref {ref!r}：{r.stderr.strip()}")
    tree_blobs: dict[str, str] = {}
    paths: set[str] = set()
    for item in r.stdout.split("\0"):
        if not item:
            continue
        meta, p = item.split("\t", 1)
        paths.add(p)
        parts = meta.split()
        if len(parts) >= 3 and parts[1] == "blob":
            tree_blobs[p] = parts[2]

    prefix = "docs/tasks/"
    owner_dirs = {
        path[len(prefix):].split("/", 1)[0]
        for path in paths
        if path.startswith(f"{prefix}{tid}_") and "/" in path[len(prefix):]
    }
    owner_dirs.discard(template_name)
    if not owner_dirs:
        raise ctx.TaskNotFoundError(f"{ref}: 缺自身 task {tid}")
    if len(owner_dirs) > 1:
        raise ctx.TaskDataError(f"{ref}: 重复 tid {tid}：{', '.join(sorted(owner_dirs))}")
    directory = f"{prefix}{owner_dirs.pop()}"
    note_path = f"{directory}/{ctx.PROGRESS_FILE}"
    oid = tree_blobs.get(note_path)
    if oid is None:
        raise ctx.TaskDataError(f"{ref}:{directory}: 缺 {ctx.PROGRESS_FILE}")
    raw = batch_cat_file([oid], root=root, repo=repo).get(oid)
    if raw is None:
        raise ctx.TaskDataError(f"{ref}:{directory}: 缺 {ctx.PROGRESS_FILE}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ctx.TaskDataError(f"{ref}:{note_path}: 不是有效的 UTF-8 文档") from error
    fm, body = parse_front_matter_text(text, source=f"{ref}:{note_path}")
    record = task_record(fm, directory=directory, source=f"{ref}:{note_path}")
    if commit_sha is not None:
        cache_store.set_owner(repo_key, commit_sha, tid, (record, fm, body))
    return record


def task_effective_state(
    tid: str, primary_fm: dict, *, repo: ctx.RepoContext,
) -> str | None:
    """main 副本为 draft/parked/todo 时，探测其被 worktree/未合并分支覆盖的有效状态。

    返回覆盖证据描述；无覆盖返回 None。main 中 active/done/dropped 状态以自身所在
    副本为准，同样返回 None。只读，供 edit/promote/park/revive/drop/finish 在主仓拒绝操作过期副本。
    """
    primary_status = primary_fm.get("status")
    if primary_status not in ("draft", "parked", "todo"):
        return None
    wt_rel = repo.worktree_rel(tid)
    wt_path = (repo.primary_root / wt_rel).resolve()
    registered = worktree_paths(repo=repo).get(str(wt_path))
    if registered:
        task_dir = repo.tasks_dir / f"{tid}_{primary_fm.get('slug', '')}"
        wt_note = wt_path / task_dir.relative_to(repo.root) / ctx.PROGRESS_FILE
        if wt_note.is_file():
            wt_fm, _ = parse_front_matter(wt_note)
            wt_status = wt_fm.get("status", "")
            if wt_status != primary_status:
                return (
                    f"登记 worktree {wt_rel} 中 status={wt_status}"
                    f"（分支 {registered!r}）"
                )
        return f"路径 {wt_rel} 登记为分支 {registered!r} 的 worktree"
    for branch in _task_branch_names(tid, repo=repo):
        if not has_unmerged_commits(branch, repo=repo):
            continue
        try:
            ref_fm = load_owner_task_at_ref(tid, branch, repo=repo)
        except ctx.TaskDataError:
            return f"本地分支 {branch!r} 未合并默认分支"
        ref_status = ref_fm.get("status", "")
        if ref_status != primary_status:
            return f"未合并分支 {branch!r} 中 status={ref_status}"
    return None


def _unmerged_task_branches(*, repo: ctx.RepoContext) -> list[str]:
    """一次 git 调用取全部未合并 task 分支；失败时回退逐分支保守判定。"""
    branches = _local_task_branches(repo=repo)
    if not branches:
        return []
    base = default_branch(repo=repo)
    r = _git([
        "branch", "--format=%(refname:short)", "--no-merged", base,
        "--list", "t[0-9]*_*",
    ], repo=repo)
    if r.returncode != 0:
        return [branch for branch in branches if has_unmerged_commits(branch, repo=repo)]
    unmerged = {
        branch.strip()
        for branch in r.stdout.splitlines()
        if ctx.TASK_BRANCH_RE.fullmatch(branch.strip())
    }
    return [branch for branch in branches if branch in unmerged]


def _local_task_branches(*, repo: ctx.RepoContext) -> list[str]:
    dirs = _standard_git_dirs(repo.root)
    if dirs is not None:
        fast = _list_local_branches_fast(dirs[1])
        if fast is not None:
            return [b for b in fast if ctx.TASK_BRANCH_RE.fullmatch(b)]
    r = _git(["branch", "--format=%(refname:short)", "--list", "t[0-9]*_*"], repo=repo)
    if r.returncode != 0:
        return []
    return sorted(
        branch.strip()
        for branch in r.stdout.splitlines()
        if ctx.TASK_BRANCH_RE.fullmatch(branch.strip())
    )


def discover_effective_bundle(
    *, allow_corrupt: bool = False, repo: ctx.RepoContext,
) -> tuple[dict[str, dict], dict[str, dict]]:
    """一次有效状态发现，同时返回 (tasks, sources)（Issue #77, A05）。

    allow_corrupt=False（默认）时，遇到任何损坏的分支或 worktree 立即抛出 TaskDataError，
    阻断调度与写操作；allow_corrupt=True 仅供只读状态观察入口展示 corrupt 诊断记录。
    """
    tasks: dict[str, dict] = {}
    sources: dict[str, dict] = {}
    for tid, task, source, read_at in _discover_effective_entries(repo=repo):
        if not allow_corrupt and task.get("status") == "corrupt":
            raise ctx.TaskDataError(task.get("note") or f"{tid} 状态损坏（来源 {source}）")
        tasks[tid] = task
        sources[tid] = {
            "tid": tid,
            "slug": task.get("slug", ""),
            "title": task.get("title", ""),
            "kind": task.get("kind", ""),
            "status": task.get("status", ""),
            "delivery_mode": task.get("delivery_mode", ""),
            "resolution": task.get("resolution", ""),
            "note": task.get("note", ""),
            "source": source,
            "read_at": read_at,
        }
    return tasks, sources


def discover_effective_tasks(
    *, allow_corrupt: bool = False, repo: ctx.RepoContext,
) -> dict[str, dict]:
    """按 worktree → 未合并 task 分支 → main 发现每个 task 的有效状态。"""
    return discover_effective_bundle(allow_corrupt=allow_corrupt, repo=repo)[0]


def discover_effective_sources(
    *, allow_corrupt: bool = True, repo: ctx.RepoContext,
) -> dict[str, dict]:
    """每个有效 task 的状态 + 读取来源与位置。

    返回 tid -> {tid, slug, title, status, note, source, read_at}：
    - source="worktree"：read_at=worktree 绝对路径（在其中读 progress.md / 跑 show）
    - source="branch"：read_at=未合并分支 short name（用 show/list/preflight --ref）
    - source="main"：read_at=None（主干文档即权威）
    只读；供 skill 依「task 状态读取优先级」在正确位置读取 task。
    """
    return discover_effective_bundle(allow_corrupt=allow_corrupt, repo=repo)[1]


def _discover_effective_entries(*, repo: ctx.RepoContext) -> list[tuple[str, dict, str, str | None]]:
    """(tid, task, source, read_at) 列表，按 worktree → 未合并分支 → main 优先级。"""
    require_primary_worktree(repo=repo)
    effective = {task["tid"]: task for task in scan_tasks(repo=repo)}
    sources: dict[str, tuple[str, str | None]] = {
        tid: ("main", None) for tid in effective
    }
    primary_tids = set(effective)
    branch_drafts: dict[str, tuple[dict, str, str]] = {}

    for branch in _unmerged_task_branches(repo=repo):
        owner_tid = ctx.TASK_BRANCH_RE.fullmatch(branch).group(1)
        try:
            sha = _resolve_commit_sha(f"refs/heads/{branch}", label=f"分支 {branch!r}", repo=repo)
            documents = _read_task_documents_at_commit(
                sha, display_ref=branch, repo=repo, template_name=repo.template_dir.name,
                excluded_tids=primary_tids - {owner_tid}, report_corrupt=True,
            )
            branch_tasks = _validate_task_records([task for task, _, _ in documents], report_corrupt=True)
        except ctx.TaskDataError as error:
            effective[owner_tid] = {
                "tid": owner_tid,
                "slug": "",
                "title": f"(分支 {branch} {ctx.PROGRESS_FILE} 损坏)",
                "status": "corrupt",
                "note": f"未合并分支 {branch} 数据损坏：{error}",
            }
            sources[owner_tid] = ("branch", branch)
            continue
        for side_task in branch_tasks:
            if side_task["tid"] != owner_tid and side_task["status"] in {"draft", "corrupt"}:
                branch_drafts.setdefault(side_task["tid"], (side_task, "branch", branch))
        branch_task = find_task(owner_tid, branch_tasks)
        if branch_task is None:
            # 链尾从未合并分支分叉时，首次 finish 前可能还未提交自身 task。
            continue
        main_task = effective.get(owner_tid)
        # rewind 保留的分支状态过时：main 已显式回 todo 时，分支 active/dropped 不覆盖。
        # worktree 从 start 到 finish 一直存在，无登记 worktree 的 active 分支只来自 rewind；
        # dropped 分支同理来自 worktree 内 drop 后 rewind。
        if (
            main_task is not None
            and main_task["status"] in ("draft", "parked", "todo")
            and branch_task["status"] in ("active", "dropped")
        ):
            continue
        effective[owner_tid] = branch_task
        sources[owner_tid] = ("branch", branch)

    wts = worktree_paths(repo=repo)
    if not wts:
        sys.exit("无法读取 git worktree 列表")
    primary = Path(next(iter(wts))).resolve()
    worktree_drafts: dict[str, tuple[dict, str, str]] = {}
    for path_text, branch in wts.items():
        path = Path(path_text).resolve()
        if path == primary or not path.is_dir():
            continue
        match = ctx.TASK_BRANCH_RE.fullmatch(branch)
        if not match:
            continue
        owner_tid = match.group(1)
        # 单个 worktree 的 progress.md 损坏（agent 写一半崩溃）标记为显式 corrupt 状态，
        # 不伪装为正常 active，观察入口可见而调度/写操作阻断（A05）。
        try:
            tasks = scan_tasks_in_worktree(
                path, template_name=repo.template_dir.name,
                excluded_tids=primary_tids - {owner_tid}, report_corrupt=True,
            )
            task = find_task(owner_tid, tasks)
        except (OSError, ctx.TaskDataError) as error:
            effective[owner_tid] = {
                "tid": owner_tid,
                "slug": "",
                "title": f"(worktree {ctx.PROGRESS_FILE} 损坏)",
                "status": "corrupt",
                "note": f"登记 worktree {path} 的 {ctx.PROGRESS_FILE} 无法解析：{error}",
            }
            sources[owner_tid] = ("worktree", str(path))
            continue
        for side_task in tasks:
            if side_task["tid"] != owner_tid and side_task["status"] in {"draft", "corrupt"}:
                worktree_drafts.setdefault(side_task["tid"], (side_task, "worktree", str(path)))
        if task is None:
            effective[owner_tid] = {
                "tid": owner_tid,
                "slug": "",
                "title": "(worktree 缺自身 task)",
                "status": "corrupt",
                "note": f"登记 worktree {path} 缺自身 task {owner_tid}",
            }
            sources[owner_tid] = ("worktree", str(path))
            continue
        effective[owner_tid] = task
        sources[owner_tid] = ("worktree", str(path))

    # 旁支只补主仓没有的草稿；分支绑定的自身 task 仍由上面的规则决定。
    for tid, (draft, source, read_at) in (branch_drafts | worktree_drafts).items():
        if tid not in effective:
            effective[tid] = draft
            sources[tid] = (source, read_at)
    return [(tid, task, *sources[tid]) for tid, task in effective.items()]


def _resolve_commit_sha(
    ref: str, *, label: str, root: Path | None = None,
    repo: ctx.RepoContext,
) -> str:
    if not ref or ref.startswith("-"):
        raise ctx.TaskDataError(f"无法解析 {label} {ref!r} 为 commit")
    if ref.startswith("refs/heads/"):
        target = root or repo.root
        dirs = _standard_git_dirs(target)
        if dirs is not None:
            sha = _read_ref_sha(dirs[1], ref)
            if sha is not None:
                return sha
    r = _git(
        ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
        root=root, repo=repo,
    )
    if r.returncode != 0 or not r.stdout.strip():
        raise ctx.TaskDataError(f"无法解析 {label} {ref!r} 为 commit")
    return r.stdout.strip()
