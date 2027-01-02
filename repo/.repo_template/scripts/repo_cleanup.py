#!/usr/bin/env python3
"""repo_cleanup.py — 内部清理工具（无公开 skill）；先 scan 获取 --plan-token，确认后 apply --plan-token。

删除仓库内明确无用的文件系统垃圾（缓存、OS/编辑器垃圾、点名的运行产物）。
扫描、类别匹配、保护名单过滤、dry-run 预览与 apply 删除全部由本脚本执行；
agent 只保留裁定语义：人工额外保留路径（--keep 传入）、审批 commit 门禁、
「需用户决定」项汇报；有主草稿由脚本机械保护。

类别：
  默认（scan/apply 未点名类别时）：pycache / pytest / logs / os / editor / scratch
  点名才清：node / artifacts / data
  scratch / artifacts / data 清目录内容、保留目录本身；
  默认扫描不进入未点名的 node_modules 与 artifacts/data 目录树。
  scratch 默认清理；非终态 task（draft/parked/todo/active）引用与未发布 issue 报告
  按最后修改时间保留 3 天，无主内容直接清理。

保护（永不删）：.git/、AGENTS.md、README.md、.gitignore；
仓库根 local/ 整树（用户私有本地文件，任何类别都不进入）；
docs/ 下仅 os/editor 类放行；src/tests/schemas/
config/scripts/.agents/.claude 下的类别命中垃圾可清（文件本身不因「目录」被误删）。

用法：
  repo_cleanup.py scan [CATEGORIES...] [--keep REL...]                      # 只列，输出确认凭证
  repo_cleanup.py apply [CATEGORIES...] [--keep REL...] [--plan-token TOK]  # 删除列表内路径

默认不 commit；本脚本不写 git index / 不 commit。
"""

from _runtime import require_python, run

require_python()

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from repo_persistence.context import PROGRESS_FILE, RepoContext, TASK_BRANCH_RE, TERMINAL_STATUSES, TaskDataError
from repo_persistence.markdown import parse_front_matter_text
from repo_persistence.git_runner import (
    controlled_git_env,
    current_branch,
    default_branch,
    in_primary_worktree,
    primary_worktree_path,
    worktree_paths,
)
from repo_persistence.git_runner import _git as run_repo_git
from repo_persistence.locks import CONTROL_LOCK_NAME, LockBusyError, git_common_lock
from repo_persistence.task_store import _unmerged_task_branches, discover_effective_bundle, git_text_at_ref, scan_tasks, scan_tasks_at_ref, scan_tasks_in_worktree

DEFAULT_CATEGORIES = ("pycache", "pytest", "logs", "os", "editor", "scratch")
NAMED_CATEGORIES = ("node", "artifacts", "data")
ALL_CATEGORIES = DEFAULT_CATEGORIES + NAMED_CATEGORIES
BULK_CATEGORY_DIRS = {"scratch": ".scratch", "artifacts": "artifacts", "data": "data"}
# 有主草稿的最后修改保留期；已合入/结案任务的 E2E 证据归档默认保留 7 天。
OWNED_GRACE_SECONDS = 3 * 86400
E2E_ARCHIVE_GRACE_SECONDS = 7 * 86400
_E2E_SCRATCH_DIR_RE = re.compile(r"^e2e_(t\d{4})$")
ISSUE_DIR = ".scratch/repo_template_issues"
ISSUE_URL_RE = re.compile(r"^https://github\.com/[^/\s]+/[^/\s]+/issues/[1-9][0-9]*$")
_REPORT_RE = re.compile(r"^(\d{8}-\d{6})(\.issue)?\.md$")
# docs/ 下只允许清 OS/编辑器垃圾文件名；其余类别在 docs/ 下全部拒绝。
DOCS_ONLY_CATEGORIES = {"os", "editor"}
HARD_PROTECTED = {
    ".git",
    "AGENTS.md",
    "README.md",
    ".gitignore",
}
# 仓库根下整树保护的目录：用户私有本地文件，scan 不进入、apply 不删除。
PROTECTED_ROOT_DIRS = ("local",)


class CleanupError(Exception):
    pass


def repo_root(timeout: int = 30) -> Path:
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
            env=controlled_git_env(),
        )
    except subprocess.TimeoutExpired as err:
        raise CleanupError(f"git rev-parse 超时（{timeout}s）") from err
    except FileNotFoundError as err:
        raise CleanupError("git 不可用") from err
    except OSError as err:
        raise CleanupError(f"git 执行失败：{err}") from err
    if r.returncode != 0:
        raise CleanupError(f"不在 git 仓库：{r.stderr.strip()}")
    return Path(r.stdout.strip())


def classify(name: str, is_dir: bool) -> str | None:
    if is_dir:
        if name == "__pycache__":
            return "pycache"
        if name == ".pytest_cache":
            return "pytest"
        if name == "node_modules":
            return "node"
        return None
    # 只认可再生字节码缓存；.pyd 是 Windows 原生扩展模块（等价 DLL），删除会破坏可导入模块。
    if name.endswith((".pyc", ".pyo")):
        return "pycache"
    if name.endswith(".log"):
        return "logs"
    if name in (".DS_Store", "Thumbs.db", "desktop.ini"):
        return "os"
    if name.endswith(("~", ".swp", ".swo")):
        return "editor"
    return None


def _is_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in "*?[")


def _kept(rel: str, keeps: list[str]) -> bool:
    """rel 命中 keep（精确 / glob / 前缀），或是具体 keep 路径的祖先目录。"""
    for k in keeps:
        k = k.strip()
        if not k:
            continue
        k_norm = k.rstrip("/")
        if fnmatch.fnmatch(rel, k) or fnmatch.fnmatch(rel, k_norm):
            return True
        if rel.startswith(k_norm + "/"):
            return True
        if not _is_glob(k_norm) and k_norm.startswith(rel + "/"):
            return True
    return False


def _dir_holds_keep(rel: str, refs: list[str]) -> bool:
    prefix = rel.rstrip("/") + "/"
    return any(ref.rstrip("/").startswith(prefix) for ref in refs if ref.strip())


def _is_protected(rel: str) -> bool:
    return rel in HARD_PROTECTED or any(
        rel == root or rel.startswith(root + "/") for root in PROTECTED_ROOT_DIRS
    )


def _prune(names: list[str], excluded: set[str]) -> list[str]:
    """按目录 basename 剪枝，使保护在任意深度生效（Issue #71）。"""
    return [name for name in names if name not in excluded]


@dataclass
class ScanResult:
    hits: list[dict]
    skipped: list[str]
    protected: list[dict]
    scratch_note: str | None = None


def _rel(repo: Path, path: Path) -> str:
    return os.path.relpath(path, repo).replace(os.sep, "/")


def _max_mtime(path: Path) -> float:
    """路径自身及全部子项的最大 lstat 修改时间；不跟随软链。"""
    try:
        newest = path.lstat().st_mtime
    except OSError:
        return 0.0
    if path.is_symlink() or not path.is_dir():
        return newest
    for root, dirs, files in os.walk(path, followlinks=False):
        for name in (*dirs, *files):
            try:
                newest = max(newest, (Path(root) / name).lstat().st_mtime)
            except OSError:
                continue
    return newest


def _days_ago(mtime: float, now: float) -> int:
    return max(0, int((now - mtime) // 86400))


def _issue_state(path: Path) -> tuple[bool, str]:
    """本地完整版报告是否已发布；解析失败按未发布处理。"""
    try:
        fm, _ = parse_front_matter_text(path.read_text(encoding="utf-8"), source=str(path))
    except Exception:
        return False, "front matter 损坏"
    value = fm.get("issue", "")
    if isinstance(value, str) and ISSUE_URL_RE.fullmatch(value.strip()):
        return True, value.strip()
    return False, "未发布"


_SCRATCH_REF_RE = re.compile(r"\.scratch/[^\s`'\"<>()\[\]{}，。；：、！？]+")
_SCRATCH_TRAILING = ".,;:!?，。；：、！？'\"`)]}>"


def _collect_scratch_refs_from_texts(tid: str, texts: list[str], owners: dict[str, str]) -> None:
    for text in texts:
        for raw in _SCRATCH_REF_RE.findall(text):
            rel = raw.rstrip(_SCRATCH_TRAILING).rstrip("/")
            if rel and rel != ".scratch":
                owners.setdefault(rel, tid)


def _read_worktree_task_texts(root: Path, rel_dir: str) -> list[str]:
    texts: list[str] = []
    for filename in ("task.md", PROGRESS_FILE):
        candidate = root / rel_dir / filename
        if candidate.is_file() and not candidate.is_symlink():
            texts.append(candidate.read_text(encoding="utf-8"))
    return texts


def _read_ref_task_texts(ref: str, rel_dir: str, *, repo_ctx: RepoContext) -> list[str]:
    texts: list[str] = []
    for filename in ("task.md", PROGRESS_FILE):
        try:
            texts.append(git_text_at_ref(ref, f"{rel_dir}/{filename}", repo=repo_ctx))
        except TaskDataError:
            continue
    return texts


def open_scratch_references(repo_ctx: RepoContext) -> dict[str, str]:
    """扫描主仓、活跃 worktree 与未合入分支中全部非终态 task 的 .scratch/ 引用，返回 {rel_path: tid}。"""
    has_head = run_repo_git(["rev-parse", "--verify", "HEAD"], repo=repo_ctx).returncode == 0
    if not has_head:
        rows = scan_tasks(repo=repo_ctx)
        owners: dict[str, str] = {}
        for task in sorted(rows, key=lambda item: item["tid"]):
            status = task.get("status")
            if status == "corrupt":
                raise TaskDataError(f"{task['tid']} 状态损坏，无法安全核对 .scratch 引用")
            if status in TERMINAL_STATUSES:
                continue
            _collect_scratch_refs_from_texts(
                task["tid"], _read_worktree_task_texts(repo_ctx.root, task["dir"]), owners
            )
        return owners

    if in_primary_worktree(repo=repo_ctx) and current_branch(repo=repo_ctx) == default_branch(repo=repo_ctx):
        tasks, sources = discover_effective_bundle(repo=repo_ctx)
        owners = {}
        for tid in sorted(tasks):
            task = tasks[tid]
            status = task.get("status")
            if status == "corrupt":
                raise TaskDataError(f"{tid} 状态损坏，无法安全核对 .scratch 引用")
            if status in TERMINAL_STATUSES:
                continue
            source_info = sources.get(tid) or {}
            src_kind = source_info.get("source", "main")
            read_at = source_info.get("read_at", "")
            rel_dir = task["dir"]
            if src_kind == "branch" and read_at:
                texts = _read_ref_task_texts(read_at, rel_dir, repo_ctx=repo_ctx)
            else:
                base = Path(read_at) if (src_kind == "worktree" and read_at) else repo_ctx.root
                texts = _read_worktree_task_texts(base, rel_dir)
            _collect_scratch_refs_from_texts(tid, texts, owners)

        seen_tids = set(tasks)
        primary = primary_worktree_path(repo=repo_ctx)
        active_wt_branches: set[str] = set()
        for path_text, branch in worktree_paths(repo=repo_ctx).items():
            wt_path = Path(path_text).resolve()
            if wt_path == primary or not wt_path.is_dir() or not TASK_BRANCH_RE.fullmatch(branch):
                continue
            active_wt_branches.add(branch)
            for wt_task in sorted(scan_tasks_in_worktree(wt_path), key=lambda item: item["tid"]):
                tid = wt_task["tid"]
                if tid in seen_tids:
                    continue
                seen_tids.add(tid)
                status = wt_task.get("status")
                if status == "corrupt":
                    raise TaskDataError(f"{tid} 状态损坏，无法安全核对 .scratch 引用")
                if status in TERMINAL_STATUSES:
                    continue
                _collect_scratch_refs_from_texts(
                    tid, _read_worktree_task_texts(wt_path, wt_task["dir"]), owners
                )

        for branch in _unmerged_task_branches(repo=repo_ctx):
            if branch in active_wt_branches:
                continue
            for br_task in sorted(scan_tasks_at_ref(branch, repo=repo_ctx), key=lambda item: item["tid"]):
                tid = br_task["tid"]
                if tid in seen_tids:
                    continue
                seen_tids.add(tid)
                status = br_task.get("status")
                if status == "corrupt":
                    raise TaskDataError(f"{tid} 状态损坏，无法安全核对 .scratch 引用")
                if status in TERMINAL_STATUSES:
                    continue
                _collect_scratch_refs_from_texts(
                    tid, _read_ref_task_texts(branch, br_task["dir"], repo_ctx=repo_ctx), owners
                )
        return owners

    resolved_root = repo_ctx.root.resolve()
    registered_branch = worktree_paths(repo=repo_ctx).get(str(resolved_root))
    if (
        not in_primary_worktree(repo=repo_ctx)
        and registered_branch
        and TASK_BRANCH_RE.fullmatch(registered_branch)
        and current_branch(repo=repo_ctx) == registered_branch
    ):
        owner_tid = TASK_BRANCH_RE.fullmatch(registered_branch).group(1)
        primary_ctx = RepoContext.for_root(repo_ctx.primary_root)
        default_name = default_branch(repo=primary_ctx)
        primary_rows = (
            scan_tasks(repo=primary_ctx)
            if current_branch(repo=primary_ctx) == default_name
            else scan_tasks_at_ref(default_name, repo=repo_ctx)
        )
        primary_tasks = {item["tid"]: item for item in primary_rows}
        owners = {}
        for wt_task in sorted(scan_tasks_in_worktree(repo_ctx.root), key=lambda item: item["tid"]):
            tid = wt_task["tid"]
            if tid != owner_tid and tid in primary_tasks:
                p_status = primary_tasks[tid].get("status")
                if p_status == "corrupt":
                    raise TaskDataError(f"{tid} 主仓状态损坏，无法安全核对 .scratch 引用")
                if p_status in TERMINAL_STATUSES:
                    continue
            status = wt_task.get("status")
            if status == "corrupt":
                raise TaskDataError(f"{tid} 状态损坏，无法安全核对 .scratch 引用")
            if status in TERMINAL_STATUSES:
                continue
            _collect_scratch_refs_from_texts(
                tid, _read_worktree_task_texts(repo_ctx.root, wt_task["dir"]), owners
            )
        return owners

    raise TaskDataError("当前不在主仓默认分支或登记 task worktree，跳过 .scratch/ 引用扫描")


def _e2e_scratch_metadata(repo: Path) -> dict[str, dict]:
    """为 `.scratch/e2e_tNNNN/` 归档目录建立独立保留策略：未合入任务永久保护，已合入/结案保留 7 天（#12）。"""
    scratch_root = repo / ".scratch"
    if not scratch_root.is_dir() or scratch_root.is_symlink():
        return {}
    candidates: list[tuple[Path, str]] = []
    for entry in sorted(scratch_root.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            continue
        match = _E2E_SCRATCH_DIR_RE.fullmatch(entry.name)
        if match:
            candidates.append((entry, match.group(1)))
    if not candidates:
        return {}

    repo_ctx = RepoContext.for_root(repo)
    e2e_owners: dict[str, dict] = {}
    has_head = (
        (repo / ".git").exists()
        and run_repo_git(["rev-parse", "--verify", "HEAD"], repo=repo_ctx).returncode == 0
    )
    effective_tasks: dict[str, dict] = {}
    ledger_events: list[dict] = []
    if has_head and in_primary_worktree(repo=repo_ctx) and current_branch(repo=repo_ctx) == default_branch(repo=repo_ctx):
        try:
            effective_tasks, _ = discover_effective_bundle(repo=repo_ctx)
        except Exception:
            effective_tasks = {}
        try:
            from repo_persistence.ledger_store import ledger_read
            ledger_events = ledger_read(repo=repo_ctx)
        except Exception:
            ledger_events = []
    else:
        for t in scan_tasks(repo=repo_ctx):
            effective_tasks[t["tid"]] = t
        if has_head:
            try:
                from repo_persistence.ledger_store import ledger_read
                ledger_events = ledger_read(repo=repo_ctx)
            except Exception:
                ledger_events = []

    from repo_services.attempts import current_attempt_record

    for entry, tid in candidates:
        rel = _rel(repo, entry)
        mtime = _max_mtime(entry)
        task = effective_tasks.get(tid)
        record = current_attempt_record(tid, ledger_events) if ledger_events else None
        status = task.get("status") if task else None
        delivery_mode = task.get("delivery_mode") if task else ""
        # 未终态任务、或 standard done 尚未 integrated 的任务 -> 永久保护（不按 mtime 过期）
        unmerged_standard_done = (
            status == "done"
            and delivery_mode == "standard"
            and (record is None or record.get("state") != "integrated")
        )
        if status not in TERMINAL_STATUSES and status is not None:
            e2e_owners[rel] = {
                "label": f"主人 {tid}（活跃任务 E2E 证据）",
                "mtime": mtime,
                "unconditional": True,
            }
        elif unmerged_standard_done:
            e2e_owners[rel] = {
                "label": f"主人 {tid}（待合并 E2E 证据，合并前保护）",
                "mtime": mtime,
                "unconditional": True,
            }
        elif task is not None:
            e2e_owners[rel] = {
                "label": f"已结案 {tid} E2E 证据归档",
                "mtime": mtime,
                "grace_seconds": E2E_ARCHIVE_GRACE_SECONDS,
            }
    return e2e_owners


def _scratch_metadata(repo: Path) -> tuple[dict[str, dict], dict[str, str]]:
    """返回 (有主路径 → 元数据, 无主路径 → 说明)；有主路径含待判定修改时间。"""
    owners: dict[str, dict] = {}
    unowned: dict[str, str] = {}
    tasks_dir = repo / "docs" / "tasks"
    if tasks_dir.is_dir():
        references = open_scratch_references(RepoContext.for_root(repo))
        for rel, owner in references.items():
            owners[rel] = {"label": f"主人 {owner}", "mtime": _max_mtime(repo / rel)}
        for rel, meta in _e2e_scratch_metadata(repo).items():
            owners[rel] = meta
    issue_dir = repo / ISSUE_DIR
    if issue_dir.is_dir() and not issue_dir.is_symlink():
        for path in sorted(issue_dir.glob("*.md")):
            match = _REPORT_RE.match(path.name)
            if not match or match.group(2):
                continue
            issue_copy = issue_dir / f"{match.group(1)}.issue.md"
            files = [path] + ([issue_copy] if issue_copy.is_file() else [])
            published, _detail = _issue_state(path)
            if published:
                for item in files:
                    unowned[_rel(repo, item)] = "无主（已发布 issue）"
                continue
            mtime = max(_max_mtime(item) for item in files)
            for item in files:
                owners[_rel(repo, item)] = {"label": "主人 未发布 issue", "mtime": mtime}
        for path in sorted(issue_dir.glob("*.issue.md")):
            match = _REPORT_RE.match(path.name)
            if not match:
                continue
            if not (issue_dir / f"{match.group(1)}.md").is_file():
                unowned[_rel(repo, path)] = "无主（仅 .issue.md）"
    return owners, unowned


def _scratch_reason(
    repo: Path, rel: str, owners: dict[str, dict], unowned: dict[str, str], now: float
) -> tuple[bool, str]:
    matches = [
        path for path in owners
        if rel == path or rel.startswith(path.rstrip("/") + "/")
    ]
    if matches:
        owner = max(matches, key=len)
        meta = owners[owner]
        days = _days_ago(meta["mtime"], now)
        if meta.get("unconditional"):
            return True, f"{meta['label']}，最后修改 {days} 天前"
        grace = meta.get("grace_seconds", OWNED_GRACE_SECONDS)
        if now - meta["mtime"] < grace:
            return True, f"{meta['label']}，最后修改 {days} 天前"
        return False, f"{meta['label']}，最后修改 {days} 天前，超期"
    for path, reason in unowned.items():
        if rel == path or rel.startswith(path.rstrip("/") + "/"):
            return False, reason
    return False, "无主"


def _scratch_policy(
    repo: Path,
) -> tuple[dict[str, dict], dict[str, str], str | None]:
    """返回草稿归属、无主草稿与跳过原因。"""
    try:
        owners, unowned = _scratch_metadata(repo)
    except Exception as error:
        return {}, {}, f"任务目录损坏，无法确定引用：{error}"
    return owners, unowned, None


def scan_repository(repo: Path, categories: list[str], keeps: list[str]) -> ScanResult:
    """按类别、keep 规则与草稿保留期扫描删除候选，不执行删除。"""
    cats = set(categories)
    hits: list[dict] = []
    skipped: list[str] = []
    protected: list[dict] = []
    owners: dict[str, dict] = {}
    unowned: dict[str, str] = {}
    scratch_note: str | None = None
    if "scratch" in cats:
        owners, unowned, scratch_note = _scratch_policy(repo)
        if scratch_note is not None:
            cats.discard("scratch")
    now = time.time()
    protected_refs: set[str] = set()
    if "scratch" in cats:
        for rel, meta in owners.items():
            if now - meta["mtime"] < OWNED_GRACE_SECONDS:
                protected_refs.add(rel)
                protected.append({
                    "path": rel,
                    "reason": f"{meta['label']}，最后修改 {_days_ago(meta['mtime'], now)} 天前",
                })
                skipped.append(rel)
    effective_keeps = [*keeps, *sorted(protected_refs)]

    def reason_for(rel: str) -> tuple[bool, str]:
        return _scratch_reason(repo, rel, owners, unowned, now)

    bulk_roots: set[str] = set(BULK_CATEGORY_DIRS.values())
    for cat, rel_dir in BULK_CATEGORY_DIRS.items():
        if cat not in cats:
            continue
        base = repo / rel_dir
        if not base.is_dir():
            continue
        # 清理根本身为软链时不递归：无论目标在仓内还是仓外，扫描命中的
        # `.scratch/...` 路径都会经软链解析到真实目录，绕过 local/ 保护。
        if base.is_symlink():
            continue
        for root, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = [d for d in dirs if d != ".git"]
            relroot = os.path.relpath(root, repo).replace(os.sep, "/")
            kept_dirs: list[str] = []
            for d in dirs:
                full_d = Path(root) / d
                rel = f"{relroot}/{d}"
                if cat == "scratch" and rel in protected_refs:
                    if rel not in skipped:
                        skipped.append(rel)
                    continue
                if _kept(rel, effective_keeps):
                    skipped.append(rel)
                else:
                    hit = {
                        "path": rel,
                        "category": cat,
                        "kind": "dir" if full_d.is_dir() and not full_d.is_symlink() else "file",
                    }
                    if cat == "scratch":
                        hit["reason"] = reason_for(rel)[1]
                    hits.append(hit)
                kept_dirs.append(d)
            dirs[:] = kept_dirs
            for f in files:
                rel = f"{relroot}/{f}"
                if _kept(rel, effective_keeps):
                    skipped.append(rel)
                    continue
                hit = {"path": rel, "category": cat, "kind": "file"}
                if cat == "scratch":
                    is_protected, reason = reason_for(rel)
                    if is_protected:
                        skipped.append(rel)
                        continue
                    hit["reason"] = reason
                hits.append(hit)

    # 未点名类别的目录整树不进普通 walk：bulk 三类（.scratch/artifacts/data）只由
    # 点名类别整树处理；node_modules 仅在点名 node 时接受 walk 分类。
    prune = {".git", *bulk_roots}
    if "node" not in cats:
        prune.add("node_modules")

    for root, dirs, files in os.walk(repo):
        relroot = os.path.relpath(root, repo)
        relroot = "" if relroot == "." else relroot.replace(os.sep, "/")
        dirs[:] = _prune(dirs, prune)
        if not relroot:
            dirs[:] = _prune(dirs, set(PROTECTED_ROOT_DIRS))
        entries = []
        for d in dirs:
            rel = f"{relroot}/{d}" if relroot else d
            entries.append((rel, True))
        for f in files:
            rel = f"{relroot}/{f}" if relroot else f
            entries.append((rel, False))
        for rel, is_dir in entries:
            if _is_protected(rel):
                continue
            cat = classify(Path(rel).name, is_dir)
            if cat is None or cat not in cats:
                continue
            if rel.startswith("docs/") and cat not in DOCS_ONLY_CATEGORIES:
                continue
            if _kept(rel, effective_keeps):
                skipped.append(rel)
                continue
            hits.append({"path": rel, "category": cat, "kind": "dir" if is_dir else "file"})

    # glob keep 不会在 _kept 里挡住祖先目录；按已跳过路径再滤一遍，避免 rmtree 父目录。
    keep_refs = [s for s in skipped]
    for k in effective_keeps:
        k = k.strip().rstrip("/")
        if k and not _is_glob(k):
            keep_refs.append(k)
    filtered: list[dict] = []
    for h in hits:
        if h["kind"] == "dir" and _dir_holds_keep(h["path"], keep_refs):
            if h["path"] not in skipped:
                skipped.append(h["path"])
            continue
        filtered.append(h)
    hits = sorted(filtered, key=lambda h: h["path"])
    skipped = list(dict.fromkeys(skipped))
    seen: set[str] = set()
    protected = [
        item for item in protected
        if not (item["path"] in seen or seen.add(item["path"]))
    ]
    return ScanResult(hits, skipped, protected, scratch_note)


def collect(repo: Path, categories: list[str], keeps: list[str]) -> tuple[list[dict], list[str]]:
    """返回 (hits, skipped)；skipped 含用户 keep 与在用草稿保护路径。"""
    result = scan_repository(repo, categories, keeps)
    return result.hits, result.skipped


def apply_delete(repo: Path, hits: list[dict], keeps: list[str] | None = None) -> list[str]:
    keeps = keeps or []
    files = [h for h in hits if h["kind"] != "dir"]
    dirs = sorted(
        [h for h in hits if h["kind"] == "dir"],
        key=lambda h: h["path"].count("/"),
        reverse=True,
    )
    deleted = []
    repo_resolved = repo.resolve()
    for h in files + dirs:
        rel = h["path"]
        # 候选路径须为规范相对路径：绝对路径、.. 穿越、根路径本身一律拒绝删除。
        if not isinstance(rel, str) or not rel or "\\" in rel:
            continue
        parsed = PurePosixPath(rel)
        if (
            parsed.is_absolute() or not parsed.parts
            or any(part in ("", ".", "..") for part in parsed.parts)
            or parsed.as_posix() != rel
        ):
            continue
        if _is_protected(rel):
            continue
        # 二次防线：apply 独立重查 keep（文件级与目录级），防止调用方
        # 传入未经 collect 过滤的 hits（或 scan/apply 之间 keep 变化）。
        if _kept(rel, keeps):
            continue
        target = repo / rel
        # 父目录解析后的真实位置必须仍在仓内；软链本身只删链接、不跟随目标。
        try:
            parent_resolved = target.parent.resolve()
        except OSError:
            continue
        if not parent_resolved.is_relative_to(repo_resolved):
            continue
        parent_rel = parent_resolved.relative_to(repo_resolved).as_posix()
        if _is_protected(parent_rel):
            continue
        if not target.exists() and not target.is_symlink():
            continue
        if not target.is_symlink():
            # 路径中任一软链把真实目标解析到受保护根（如 local/）时，字符串形态的
            # `.scratch/...` 保护会失效；按 resolve 后的真实位置再查一次。
            try:
                resolved_rel = target.resolve().relative_to(repo_resolved).as_posix()
            except ValueError:
                continue
            if _is_protected(resolved_rel):
                continue
        if h["kind"] == "dir":
            if _dir_holds_keep(rel, keeps):
                continue
            if target.is_symlink():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
            else:
                continue
        else:
            if target.is_dir() and not target.is_symlink():
                continue
            target.unlink()
        deleted.append(rel)
    return deleted


def _table(rows: list[list[str]]) -> list[str]:
    lines = ["| " + " | ".join(rows[0]) + " |", "|" + "|".join(["------"] * len(rows[0])) + "|"]
    for row in rows[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return lines


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _entry_identity(path: Path, *, include_bytes: bool) -> list:
    """生成单个候选路径（含目录子项）的确定性身份快照，不跟随软链。"""
    try:
        st = path.lstat()
    except OSError as error:
        return ["missing", str(error)]
    if stat.S_ISLNK(st.st_mode):
        return ["symlink", os.fsdecode(os.fsencode(os.readlink(path)))]
    if stat.S_ISREG(st.st_mode):
        info: list = ["file", st.st_mode & 0o7777, st.st_size, st.st_mtime_ns]
        if include_bytes:
            info.append(_file_sha256(path))
        return info
    if stat.S_ISDIR(st.st_mode):
        children: list = []
        for walk_root, dirs, files in os.walk(path, topdown=True, followlinks=False):
            dirs.sort()
            files.sort()
            base = Path(walk_root)
            for name in (*dirs, *files):
                child = base / name
                rel_child = child.relative_to(path).as_posix()
                try:
                    cst = child.lstat()
                except OSError as error:
                    children.append([rel_child, "missing", str(error)])
                    continue
                if stat.S_ISLNK(cst.st_mode):
                    children.append([rel_child, "symlink", os.fsdecode(os.fsencode(os.readlink(child)))])
                elif stat.S_ISDIR(cst.st_mode):
                    children.append([rel_child, "dir", cst.st_mode & 0o7777])
                elif stat.S_ISREG(cst.st_mode):
                    entry: list = [rel_child, "file", cst.st_mode & 0o7777, cst.st_size, cst.st_mtime_ns]
                    if include_bytes:
                        entry.append(_file_sha256(child))
                    children.append(entry)
                else:
                    # FIFO / socket / device：只记录类型与元数据，绝不 open，避免阻塞扫描。
                    children.append([
                        rel_child, "special", cst.st_mode & 0o7777,
                        cst.st_rdev, cst.st_size, cst.st_mtime_ns,
                    ])
        return ["dir", st.st_mode & 0o7777, children]
    return ["other", st.st_mode & 0o7777, st.st_rdev]


def compute_plan_token(
    repo: Path, categories: list[str], keeps: list[str], result: ScanResult
) -> str:
    """绑定类别、--keep 与全部候选路径及文件/目录树状态的唯一确认凭证。"""
    payload = {
        "categories": sorted(set(categories)),
        "keeps": sorted({k.strip().rstrip("/") for k in keeps if k.strip()}),
        "scratch_skipped": bool(result.scratch_note),
        "hits": [
            {
                "path": hit["path"],
                "category": hit["category"],
                "kind": hit["kind"],
                "identity": _entry_identity(
                    repo / hit["path"], include_bytes=True
                ),
            }
            for hit in result.hits
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _print_scan(categories: list[str], result: ScanResult, plan_token: str) -> None:
    print("## repo-cleanup 预览（未删除）")
    print("模式：dry-run")
    print(f"类别：{', '.join(categories)}")
    if result.scratch_note:
        print(f"scratch 已跳过：{result.scratch_note}；其它类别照常处理")
    print()
    rows = [["路径", "类别", "说明"]]
    for h in result.hits:
        if h["category"] == "scratch" and h.get("reason"):
            note = h["reason"]
        else:
            note = "目录" if h["kind"] == "dir" else "文件"
            if h["category"] in BULK_CATEGORY_DIRS:
                note = "目录内容"
        rows.append([f"./{h['path']}", h["category"], note])
    if len(rows) == 1:
        print("（无命中）")
    else:
        for line in _table(rows):
            print(line)
    print()
    print(f"合计：{len(result.hits)} 项")
    print(f"确认凭证：{plan_token}")
    if result.protected:
        print("保留（在用）：")
        for item in result.protected:
            print(f"- {item['path']} — {item['reason']}")
    protected_paths = {item["path"] for item in result.protected}
    user_skipped = [path for path in result.skipped if path not in protected_paths]
    if user_skipped:
        print("跳过（--keep 引用保护）：")
        for path in user_skipped:
            print(f"- {path}")
    print(f"下一步：确认后运行 apply --plan-token {plan_token}（保持相同类别与 --keep）。")


def _print_apply(deleted: list[str], result: ScanResult) -> None:
    print("## repo-cleanup 结果")
    print("模式：apply")
    if result.scratch_note:
        print(f"scratch 已跳过：{result.scratch_note}；其它类别照常处理")
    print("已删除：")
    if not deleted:
        print("- （无）")
    for path in deleted:
        print(f"- {path}")
    if result.protected:
        print("保留（在用）：")
        for item in result.protected:
            print(f"- {item['path']} — {item['reason']}")
    protected_paths = {item["path"] for item in result.protected}
    user_skipped = [path for path in result.skipped if path not in protected_paths]
    if user_skipped:
        print("跳过（保护/不存在）：")
        for path in user_skipped:
            print(f"- {path}")


def _resolve_categories(args) -> list[str]:
    if args.categories:
        for c in args.categories:
            if c not in ALL_CATEGORIES:
                raise CleanupError(f"未知类别 {c!r}；可选 {ALL_CATEGORIES}")
        return args.categories
    return list(DEFAULT_CATEGORIES)


def _execute(args, repo: Path, categories: list[str]) -> None:
    result = scan_repository(repo, categories, args.keep)
    token = compute_plan_token(repo, categories, args.keep, result)
    if args._mode == "scan":
        _print_scan(categories, result, token)
        return
    expected_token = getattr(args, "plan_token", None)
    if not expected_token or token != expected_token.strip():
        raise CleanupError(
            "确认凭证不匹配（凭证缺失亦拒绝；apply 必须持 scan 输出的 --plan-token；"
            "scan 后候选清单、文件内容或类别/--keep 参数已变化亦然）；"
            "未删除任何文件，请重新运行 scan 确认后再执行 apply"
        )
    effective_keeps = [*args.keep, *[item["path"] for item in result.protected]]
    deleted = apply_delete(repo, result.hits, effective_keeps)
    _print_apply(deleted, result)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="内部清理机械化工具（先 scan 获取 --plan-token，再 apply）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for cmd in ("scan", "apply"):
        p = sub.add_parser(cmd, help="scan=只列不删；apply=删除列表内路径")
        p.add_argument("categories", nargs="*", metavar="CAT",
                       help=f"类别（默认 {DEFAULT_CATEGORIES}）；node/artifacts/data 须点名")
        p.add_argument("--keep", action="append", default=[], metavar="REL",
                       help="相对仓库根路径（glob 或前缀），排除不删（人工保留）")
        if cmd == "apply":
            p.add_argument("--plan-token", default=None, metavar="TOKEN",
                           help="核对 scan 输出的确认凭证；候选集合、内容或参数变化时零删除拒绝")
        p.set_defaults(_mode=cmd)
    args = parser.parse_args(argv)
    try:
        repo = repo_root()
        categories = _resolve_categories(args)
        if "scratch" in categories:
            try:
                with git_common_lock(repo, CONTROL_LOCK_NAME, blocking=False):
                    _execute(args, repo, categories)
            except LockBusyError as error:
                raise CleanupError(
                    "控制面忙：同步或 task 控制命令正在运行，稍后重试"
                ) from error
            except (TaskDataError, OSError) as error:
                raise CleanupError(f"无法获取控制面锁：{error}") from error
        else:
            _execute(args, repo, categories)
    except CleanupError as error:
        sys.exit(f"repo_cleanup: {error}")


if __name__ == "__main__":
    run(main)
