"""Artifact evidence, review scope prerequisites, and core-asset checks."""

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



def _hash_part(digest, label: bytes, value: bytes) -> None:
    digest.update(len(label).to_bytes(4, "big"))
    digest.update(label)
    digest.update(len(value).to_bytes(8, "big"))
    digest.update(value)


REVIEW_PROMPT_OUTPUT_FILES = {
    "full": ("code_review_prompt.md", "test_review_prompt.md"),
    "single": ("general_review_prompt.md",),
}


REVIEW_PROCESS_FILES = (
    ctx.PROGRESS_FILE,
    "review_code.md",
    "review_test.md",
    "review_general.md",
    "handoff.json",
) + tuple(name for names in REVIEW_PROMPT_OUTPUT_FILES.values() for name in names)


TASK_CORE_ASSET_NAMES = {ctx.PROGRESS_FILE, "task.md", "handoff.json"}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collect_e2e_evidence(e2e_dir: Path, *, repo_root: Path) -> dict:
    """扫描 `.scratch/e2e_{tid}/` 真实文件并计算稳定 SHA-256 清单与汇总摘要（拒绝任何软链）。"""
    scratch_parent = e2e_dir.parent
    if scratch_parent.is_symlink():
        raise ctx.TaskDataError(f"{scratch_parent.name} 不能是软链目录")
    if e2e_dir.is_symlink() or not e2e_dir.is_dir():
        rel_display = e2e_dir.relative_to(repo_root).as_posix() if e2e_dir.is_relative_to(repo_root) else str(e2e_dir)
        raise ctx.TaskDataError(f"E2E 证据目录不存在或为软链：{rel_display.rstrip('/')}/")
    files: list[dict] = []
    for entry in sorted(e2e_dir.rglob("*"), key=lambda p: p.relative_to(e2e_dir).as_posix()):
        if entry.is_symlink():
            rel_display = entry.relative_to(repo_root).as_posix() if entry.is_relative_to(repo_root) else str(entry)
            raise ctx.TaskDataError(f"E2E 证据目录禁止符号链接：{rel_display}")
        if entry.is_file():
            files.append({
                "path": entry.relative_to(e2e_dir).as_posix(),
                "size": entry.stat().st_size,
                "sha256": _sha256_file(entry),
            })
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "files": files,
        "digest": hashlib.sha256(canonical).hexdigest()[:16],
    }


def evidence_snapshot(root: Path, tid: str, paths: Iterable[str], *, attempt: int | None = None) -> dict[str, str]:
    """精确核对工作区或指定轮次归档，返回声明文件的 SHA-256。"""
    directory = root / ".scratch" / f"e2e_{tid}"
    if attempt is not None:
        if directory.parent.is_symlink():
            raise ctx.TaskDataError(".scratch 不能是软链目录")
        directory /= f"attempt_{attempt}"
    try:
        inventory = collect_e2e_evidence(directory, repo_root=root)
    except OSError as error:
        raise ctx.TaskDataError(f"读取证据目录失败：{error}") from error
    files = {item["path"]: item for item in inventory["files"]}
    result = {}
    for path in paths:
        item = files.get(path)
        if item is None or not item["size"]:
            reason = "不存在" if item is None else "为空文件（0 字节）"
            raise ctx.TaskDataError(f"证据文件 {directory.relative_to(root)}/{path} {reason}")
        result[path] = item["sha256"]
    return result


def is_task_core_asset_name(filename: str) -> bool:
    """判定文件名是否属于 task 受保护核心资产（单一真相源）。"""
    return (
        filename in TASK_CORE_ASSET_NAMES
        or (filename.startswith("review_") and filename.endswith(".md"))
    )


def _allowed_new_draft_task_dirs(
    before_entries: Mapping[str, tuple[str, str]],
    after_entries: Mapping[str, tuple[str, str]],
    owner_names: Iterable[str],
    *,
    blob_reader: Callable[[str, str], str] | None = None,
) -> set[str]:
    """白名单判定：允许 worktree 纯新增且合法的 draft 旁支 task 目录。"""
    if blob_reader is None:
        return set()
    owners = set(owner_names)
    legal_modes = ("100644", "100755")
    touched_dirs: set[str] = set()
    for path in before_entries.keys() | after_entries.keys():
        parts = path.split("/")
        if len(parts) < 3 or parts[0] != "docs" or parts[1] != "tasks":
            continue
        name = parts[2]
        if name == "task_template" or name in owners:
            continue
        if before_entries.get(path) != after_entries.get(path):
            touched_dirs.add(name)

    allowed: set[str] = set()
    for name in sorted(touched_dirs):
        if not ctx.TASK_BRANCH_RE.fullmatch(name):
            continue
        prefix = f"docs/tasks/{name}/"
        if any(path.startswith(prefix) for path in before_entries):
            continue
        dir_after = {
            path: entry for path, entry in after_entries.items()
            if path.startswith(prefix)
        }
        spec_path = f"{prefix}task.md"
        prog_path = f"{prefix}{ctx.PROGRESS_FILE}"
        if set(dir_after.keys()) != {spec_path, prog_path}:
            continue
        if any(mode not in legal_modes for mode, _oid in dir_after.values()):
            continue
        try:
            spec_text = blob_reader(spec_path, dir_after[spec_path][1])
            prog_text = blob_reader(prog_path, dir_after[prog_path][1])
            fm, body = parse_front_matter_text(prog_text, source=prog_path)
            record = task_record(fm, directory=f"docs/tasks/{name}", source=prog_path)
        except (ctx.TaskDataError, OSError, UnicodeError):
            continue
        if record.get("status") != "draft":
            continue
        problems, _warnings = validate_draft_task_documents(spec_text, body)
        if problems:
            continue
        allowed.add(name)
    return allowed


def validate_task_core_asset_changes(
    before_entries: Mapping[str, tuple[str, str]],
    after_entries: Mapping[str, tuple[str, str]],
    owner_names: Iterable[str],
    *,
    blob_reader: Callable[[str, str], str] | None = None,
) -> None:
    """共享核心资产所有权校验（lifecycle 与 integration 共用）。

    输入：完整的路径与条目字典/映射 path -> (mode, oid)（未被 review 规则过滤）；
    owner_names 为当前授权修改的 task 规范目录名集合（如 {"t0001_foo"}）。
    核心资产定义：任何 task 目录（docs/tasks/{tid}_{slug}/）下的 progress.md、
    task.md、handoff.json、review_*.md（含子目录下同名文件）。
    目录识别与 scan_tasks 对齐：docs/tasks/ 下任意一级子目录（模板目录除外）都是
    task 目录，不依赖目录名正则，避免非常规目录名绕过保护。
    白名单：纯粹新增（before 中无任何文件）、仅含常规文件 task.md + progress.md、
    且经 blob_reader 校验为合法 draft 态的新 tNNNN_{slug} 目录放行；其余任何
    非 owner 核心资产变更或非法模式引入一律抛出 TaskDataError 阻断。
    """
    allowed_drafts = _allowed_new_draft_task_dirs(
        before_entries, after_entries, owner_names, blob_reader=blob_reader
    )
    owners = set(owner_names) | allowed_drafts
    all_paths = set(before_entries.keys()) | set(after_entries.keys())
    legal_modes = ("100644", "100755")

    for path in sorted(all_paths):
        parts = path.split("/")
        if len(parts) < 3 or parts[0] != "docs" or parts[1] != "tasks":
            continue
        task_dir_name = parts[2]
        if task_dir_name == "task_template":
            continue
        if task_dir_name in owners:
            continue

        b_entry = before_entries.get(path)
        a_entry = after_entries.get(path)
        if b_entry == a_entry:
            continue

        # 仅在「新引入」非法模式时拒绝：before 已是合法/不存在，after 才出现非法模式。
        # 历史存量 symlink/gitlink 只要未被本次改动触碰，就不应阻断不相关 task。
        if a_entry is not None and a_entry[0] not in legal_modes:
            raise ctx.TaskDataError(
                f"非 owner task 目录含不支持的文件模式：执行者 {sorted(owners)} 引入非法模式 mode={a_entry[0]} 于 {path}"
            )

        filename = parts[-1]
        if not is_task_core_asset_name(filename):
            continue

        if b_entry is None:
            change_type = "added"
        elif a_entry is None:
            change_type = "deleted"
        elif b_entry[0] != a_entry[0] and b_entry[1] != a_entry[1]:
            change_type = "content_and_mode_changed"
        elif b_entry[0] != a_entry[0]:
            change_type = "mode_changed"
        else:
            change_type = "modified"
        raise ctx.TaskDataError(
            f"禁止修改其他 task 核心资产：执行者 {sorted(owners)} 试图修改 task {task_dir_name} 的核心资产 {path}（变更类型：{change_type}）"
        )


def git_tree_entries(
    ref_or_tree: str, *, root: Path | None = None, repo: ctx.RepoContext | None = None,
) -> dict[str, tuple[str, str]]:
    """读取指定 commit / tree 的完整 entries：path -> (mode, oid)。"""
    r = _git(["ls-tree", "-r", "-z", "--end-of-options", ref_or_tree], root=root, repo=repo)
    if r.returncode != 0:
        raise ctx.TaskDataError(f"无法读取 tree {ref_or_tree!r}：{r.stderr.strip()}")
    entries: dict[str, tuple[str, str]] = {}
    for item in r.stdout.split("\0"):
        if not item:
            continue
        meta, path = item.split("\t", 1)
        parts = meta.split()
        if len(parts) >= 3:
            entries[path] = (parts[0], parts[2])
    return entries


def _batch_hash_regular_files(root: Path, paths: list[str]) -> dict[str, str]:
    """批量调用 git hash-object 计算普通文件 blob OID（保留 .gitattributes 过滤语义）。"""
    if not paths:
        return {}
    result: dict[str, str] = {}
    idx = 0
    total = len(paths)
    while idx < total:
        chunk: list[str] = []
        chars = 0
        while idx < total and len(chunk) < 200:
            item = paths[idx]
            if chunk and chars + len(item) + 1 > 16000:
                break
            chunk.append(item)
            chars += len(item) + 1
            idx += 1
        out = _required_git_bytes(["hash-object", "--", *chunk], root)
        oids = [line.decode("ascii").strip() for line in out.splitlines() if line.strip()]
        if len(oids) != len(chunk):
            raise ctx.TaskDataError(
                f"git hash-object 输出条目数异常：期望 {len(chunk)}，实际 {len(oids)}"
            )
        for path, oid in zip(chunk, oids):
            result[path] = oid
    return result


def git_worktree_entries(
    root: Path, *, repo: ctx.RepoContext | None = None,
) -> dict[str, tuple[str, str]]:
    """读取 worktree 当前真实物理/暂存文件的完整 entries：path -> (mode, oid)。
    未经过 review scope 过滤，反映交付候选真实内容。
    """
    cached_out = _required_git_bytes(["ls-files", "--stage", "-z"], root)
    entries: dict[str, tuple[str, str]] = {}
    unmerged: set[str] = set()
    gitlinks: set[str] = set()
    for item in cached_out.split(b"\0"):
        if not item:
            continue
        meta, raw_p = item.split(b"\t", 1)
        mode, oid, stage = meta.decode("ascii").split()
        rel = os.fsdecode(raw_p)
        entries[rel] = (mode, oid)
        if stage != "0":
            unmerged.add(rel)
        if mode == "160000":
            gitlinks.add(rel)

    dirty_out = _required_git_bytes(
        ["ls-files", "-m", "-d", "-o", "--exclude-standard", "-z"], root
    )
    dirty_paths = {os.fsdecode(p) for p in dirty_out.split(b"\0") if p}
    rehash_all = any(Path(p).name == ".gitattributes" for p in dirty_paths)
    to_inspect = (set(entries) | dirty_paths) if rehash_all else (dirty_paths | unmerged | gitlinks)

    algorithm: str | None = None
    to_hash: list[tuple[str, str]] = []
    for p in sorted(to_inspect):
        source = root / p
        try:
            st = source.lstat()
            mode = st.st_mode
        except FileNotFoundError:
            entries.pop(p, None)
            continue
        if stat.S_ISLNK(mode):
            if algorithm is None:
                algorithm = _required_git_bytes(["rev-parse", "--show-object-format"], root).decode().strip()
            content = os.fsencode(os.readlink(source))
            blob = f"blob {len(content)}\0".encode() + content
            entries[p] = ("120000", hashlib.new(algorithm, blob).hexdigest())
        elif stat.S_ISREG(mode):
            git_mode = "100755" if mode & 0o111 else "100644"
            to_hash.append((p, git_mode))
        elif stat.S_ISDIR(mode):
            git_mode = "160000"
            try:
                oid = _required_git_bytes(["rev-parse", "HEAD"], source).decode().strip()
            except Exception as error:
                if isinstance(error, ctx.TaskDataError):
                    raise
                raise ctx.TaskDataError(f"解析 gitlink {p} HEAD 失败：{error}") from error
            entries[p] = (git_mode, oid)
        else:
            raise ctx.TaskDataError(f"不支持的文件类型：{p}")

    if to_hash:
        hashed = _batch_hash_regular_files(root, [p for p, _ in to_hash])
        for p, git_mode in to_hash:
            entries[p] = (git_mode, hashed[p])
    return entries


def git_index_entries(root: Path) -> dict[str, tuple[str, str]]:
    """读取当前 Git index 已暂存条目：path -> (mode, oid)。"""
    cached_out = _required_git_bytes(["ls-files", "--stage", "-z"], root)
    entries: dict[str, tuple[str, str]] = {}
    for item in cached_out.split(b"\0"):
        if not item:
            continue
        meta, raw_p = item.split(b"\t", 1)
        mode, oid, _stage = meta.decode("ascii").split()
        entries[os.fsdecode(raw_p)] = (mode, oid)
    return entries


allowed_new_draft_task_dirs = _allowed_new_draft_task_dirs


def validate_legacy_disposition_refs(
    owner_tid: str,
    legacy_refs: Mapping[str, str],
    *,
    allowed_new_draft_tids: set[str],
    existing_tasks: Mapping[str, dict],
    allow_existing_done: bool = False,
) -> list[str]:
    """校验最后一轮 status=遗留 的 fix_ref 目标合法性，返回去重排序后的 tid 列表。"""
    validated: set[str] = set()
    for fid, target_tid in sorted(legacy_refs.items()):
        if target_tid == owner_tid:
            raise ctx.TaskDataError(
                f"遗留项 {fid} 的 fix_ref={target_tid} 不能指向当前 task 自身"
            )
        if target_tid in allowed_new_draft_tids:
            validated.add(target_tid)
            continue
        target = existing_tasks.get(target_tid)
        if target is None:
            raise ctx.TaskDataError(
                f"遗留项 {fid} 引用的 fix_ref={target_tid} 不存在，或新增草稿未进入交付暂存"
            )
        target_status = target.get("status")
        if (
            target_status == "corrupt"
            or target_status == "dropped"
            or (not allow_existing_done and target_status in ctx.TERMINAL_STATUSES)
        ):
            raise ctx.TaskDataError(
                f"遗留项 {fid} 引用的 fix_ref={target_tid} 状态为 {target_status!r}，不能作为遗留跟踪目标"
            )
        validated.add(target_tid)
    return sorted(validated, key=lambda item: int(item[1:]))


def _required_git_bytes(args: list[str], root: Path) -> bytes:
    result = _git_bytes(args, root=root)
    if result.returncode != 0:
        error = result.stderr.decode("utf-8", errors="replace").strip()
        raise ctx.TaskDataError(f"无法计算仓库状态指纹：git {' '.join(args)}：{error}")
    return result.stdout


_SUMMARY_LINES = (("tests", "测试"), ("blackbox", "黑盒"), ("review", "review"))
