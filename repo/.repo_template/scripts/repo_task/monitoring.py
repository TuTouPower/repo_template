"""Repository observation, handoff verification, and attempt-based monitoring."""

import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Callable, Iterable, Mapping

import repo_task.context as ctx
from .handoff import validate_handoff

from .documents import (
    _extract_markdown_section,
    _visible_markdown_lines,
    extract_ac_ids,
    extract_ac_statuses,
    parse_front_matter_text,
    validate_draft_task_documents,
)
from .git_ops import (
    _git,
    _git_bytes,
    batch_cat_file,
    default_branch,
    has_unmerged_commits,
    is_ancestor,
    resolve_local_branch,
    worktree_paths,
)
from .store import _task_branch_names, git_text_at_ref, load_task_at_ref, task_record


def _ledger_tid_sort_key(tid: str):
    match = ctx.TID_RE.fullmatch(tid or "")
    return (0, int(match.group(1)), "") if match else (1, 0, tid or "")


def _hash_part(digest, label: bytes, value: bytes) -> None:
    digest.update(len(label).to_bytes(4, "big"))
    digest.update(label)
    digest.update(len(value).to_bytes(8, "big"))
    digest.update(value)


# review prompt 渲染输出文件名（按 review_level）：render_review_prompts 的输出 dict key
# 同源于此（单一真相源）。产物经 --out-dir 落 task 目录后是 untracked 文件，若不入指纹
# 排除列表会参与重算 → review-status 误判 review_scope=stale；本常量防两处漂移。
REVIEW_PROMPT_OUTPUT_FILES = {
    "full": ("code_review_prompt.md", "test_review_prompt.md"),
    "single": ("general_review_prompt.md",),
}
# task 目录级 review 流程文件（review 门禁指纹排除全量）：过程文件 + prompt 渲染产物。
REVIEW_PROCESS_FILES = (
    ctx.PROGRESS_FILE,
    "review_code.md",
    "review_test.md",
    "review_general.md",
    "handoff.json",
) + tuple(name for names in REVIEW_PROMPT_OUTPUT_FILES.values() for name in names)


TASK_CORE_ASSET_NAMES = {ctx.PROGRESS_FILE, "task.md", "handoff.json"}
_E2E_CLAIM_REF_RE = re.compile(r"\.scratch/(e2e_t\d{4})/([^\s`\"'()（）,，;；。]+)")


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


def extract_claimed_e2e_paths(blackbox_claim: str, tid: str) -> list[str]:
    """提取 `- 黑盒：` 声明中显式引用的 `.scratch/e2e_{tid}/<file>` 相对路径；跨 task 引用直接拒绝。"""
    expected_dir = f"e2e_{tid}"
    refs: list[str] = []
    for dir_token, sub_raw in _E2E_CLAIM_REF_RE.findall(blackbox_claim):
        if dir_token != expected_dir:
            raise ctx.TaskDataError(
                f"`- 黑盒：` 引用了其他任务的证据目录 `.scratch/{dir_token}/`（当前任务为 {tid}）"
            )
        cleaned = sub_raw.rstrip("/.,;:。，；：")
        if not cleaned or cleaned.endswith("/"):
            continue
        if cleaned not in refs:
            refs.append(cleaned)
    return refs


def validate_e2e_evidence_dir(repo_root: Path, tid: str, blackbox_claim: str) -> dict:
    """校验 `.scratch/e2e_{tid}/` 存在非空真实证据文件，且黑盒声明中引用的具体文件全部真实存在且非空。"""
    e2e_dir = repo_root / ".scratch" / f"e2e_{tid}"
    inventory = collect_e2e_evidence(e2e_dir, repo_root=repo_root)
    files_by_path = {item["path"]: item for item in inventory["files"]}
    if not any(item["size"] > 0 for item in inventory["files"]):
        raise ctx.TaskDataError(
            f".scratch/e2e_{tid}/ 不含任何非空证据文件；请落盘截图/日志/终端输出等真实实景验效证据"
        )
    claimed = extract_claimed_e2e_paths(blackbox_claim, tid)
    for rel in claimed:
        parts = Path(rel).parts
        if ".." in parts or rel.startswith("/"):
            raise ctx.TaskDataError(f"`- 黑盒：` 引用的证据路径非法：{rel!r}")
        matched = files_by_path.get(rel)
        if matched is None:
            # 容错：若引用的是子目录前缀（例如 .scratch/e2e_t0001/screenshots），确认该子目录下有非空文件
            sub_matches = [
                item for p, item in files_by_path.items()
                if p.startswith(rel + "/") and item["size"] > 0
            ]
            if not sub_matches:
                raise ctx.TaskDataError(
                    f"`- 黑盒：` 声明引用了 `.scratch/e2e_{tid}/{rel}`，但该证据文件不存在于 `.scratch/e2e_{tid}/`"
                )
        elif matched["size"] <= 0:
            raise ctx.TaskDataError(
                f"`- 黑盒：` 声明引用的证据文件 `.scratch/e2e_{tid}/{rel}` 为空文件（0 字节）"
            )
    return inventory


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


def resolve_implementation_commit(ref: str, base_sha: str, *, repo) -> tuple[str, str]:
    """解析唯一实现 commit 及其有效基点 (impl_sha, effective_base)。

    正常形状 effective_base == 记录 base_sha。执行期主干新增提交并已合入主干时
    （finish 后把实现提交 rebase/cherry-pick 到新主干），first parent 可为
    记录 base_sha 的后继基点：此时要求记录 base_sha 为 effective_base 的祖先，
    且 effective_base 已在默认主干历史中——base..effective 的提交全部已合主干，
    实现提交仍是分支上唯一的未合入提交；分支私有额外提交不在主干历史中，拒绝。
    """
    shape = "执行分支必须恰好一个实现 commit"
    resolved = []
    for name, value in (("ref", ref), ("base", base_sha)):
        result = _git(["rev-parse", "--verify", "--quiet", f"{value}^{{commit}}"], repo=repo)
        if result.returncode != 0 or not result.stdout.strip():
            raise ctx.TaskDataError(f"{name} {value!r} 无法解析为 commit")
        resolved.append(result.stdout.strip())
    tip, base = resolved
    parents_result = _git(["rev-parse", f"{tip}^@"], repo=repo)
    if parents_result.returncode != 0:
        raise ctx.TaskDataError(f"{shape}：无法读取 {tip[:12]} 的 parent：{parents_result.stderr.strip()}")
    parents = [line.strip() for line in parents_result.stdout.splitlines() if line.strip()]
    if len(parents) != 1:
        raise ctx.TaskDataError(
            f"{shape}：{tip[:12]} 必须是单 parent 实现 commit（有 {len(parents)} 个 parent）"
        )
    effective_base = parents[0]
    if effective_base == base:
        return tip, effective_base
    count_result = _git(["rev-list", "--count", f"{base}..{tip}"], repo=repo)
    count = count_result.stdout.strip() if count_result.returncode == 0 else "?"
    if not is_ancestor(base, effective_base, repo=repo):
        raise ctx.TaskDataError(
            f"{shape}：{base[:12]}..{tip[:12]} 有 {count} 个 commit"
            f"且 first parent {effective_base[:12]} 不在记录 base_sha 之后"
        )
    try:
        main_branch = default_branch(repo=repo)
    except ctx.TaskDataError as error:
        raise ctx.TaskDataError(
            f"{shape}：{base[:12]}..{tip[:12]} 有 {count} 个 commit；"
            f"first parent 已前移但无法确定主干以核验多出提交已合入：{error}"
        ) from error
    main_result = _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{main_branch}^{{commit}}"], repo=repo)
    if main_result.returncode != 0 or not main_result.stdout.strip():
        raise ctx.TaskDataError(
            f"{shape}：{base[:12]}..{tip[:12]} 有 {count} 个 commit；主干 {main_branch!r} tip 无法解析"
        )
    main_sha = main_result.stdout.strip()
    if not is_ancestor(effective_base, main_sha, repo=repo):
        raise ctx.TaskDataError(
            f"{shape}：{base[:12]}..{tip[:12]} 有 {count} 个 commit；"
            f"多出提交未合入主干 {main_branch!r}（first parent {effective_base[:12]} 不在主干历史中）"
        )
    return tip, effective_base


# 仓库级 review 门禁指纹排除（非 task 目录路径）。
SCOPE_FINGERPRINT_EXCLUDES = (
    ":(exclude)docs/findings",
    ":(exclude)docs/archive",
    ":(exclude)docs/spikes",
    ":(exclude).scratch",
)


_SCOPE_EXCLUDED_PREFIXES = tuple(
    item.removeprefix(":(exclude)") for item in SCOPE_FINGERPRINT_EXCLUDES
)


def _review_scope_path(path: str, task_name: str) -> str | None:
    # 当前 task 目录在执行分支内始终位于 docs/tasks/（原位保留；integrate 的 merge
    # commit 只把状态更新为 done/dropped/integrated，不做物理归档）：过程文件排除，spec/附件保留。
    prefix = f"docs/tasks/{task_name}/"
    if path.startswith(prefix):
        return None if path[len(prefix):] in REVIEW_PROCESS_FILES else path
    if any(path == item or path.startswith(item + "/") for item in _SCOPE_EXCLUDED_PREFIXES):
        return None
    return path


def _filter_review_entries(
    entries: Mapping[str, tuple[str, str]], task_name: str
) -> dict[str, tuple[str, str]]:
    filtered: dict[str, tuple[str, str]] = {}
    for raw_path, value in entries.items():
        scoped = _review_scope_path(raw_path, task_name)
        if scoped is not None:
            filtered[scoped] = value
    return filtered


def _review_tree(root: Path, ref: str, task_name: str) -> dict[str, tuple[str, str]]:
    data = _required_git_bytes(["ls-tree", "-r", "-z", ref], root)
    tree = {}
    for entry in data.split(b"\0"):
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        mode, _, oid = metadata.decode("ascii").split()
        path = _review_scope_path(os.fsdecode(raw_path), task_name)
        if path is not None:
            tree[path] = (mode, oid)
    return tree


_REVIEW_MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 MB 单文件上限（Issue #50）


def _review_worktree(root: Path, task_name: str) -> dict[str, tuple[str, str]]:
    cached_out = _required_git_bytes(["ls-files", "--stage", "-z"], root)
    cached_entries: dict[str, tuple[str, str]] = {}
    unmerged: set[str] = set()
    for item in cached_out.split(b"\0"):
        if not item:
            continue
        meta, raw_p = item.split(b"\t", 1)
        mode, oid, stage = meta.decode("ascii").split()
        rel = os.fsdecode(raw_p)
        cached_entries[rel] = (mode, oid)
        if stage != "0":
            unmerged.add(rel)

    dirty_out = _required_git_bytes(
        ["ls-files", "-m", "-d", "-o", "--exclude-standard", "-z"], root
    )
    dirty_and_others = {os.fsdecode(raw) for raw in dirty_out.split(b"\0") if raw}
    others = dirty_and_others - set(cached_entries)
    dirty_tracked = (dirty_and_others & set(cached_entries)) | unmerged
    rehash_all = any(Path(p).name == ".gitattributes" for p in dirty_and_others)

    untracked_symlinks = [p for p in others if (root / p).is_symlink()]
    if untracked_symlinks:
        from .worktrees import find_unignored_env_symlinks
        env_symlinks = find_unignored_env_symlinks(root, untracked_symlinks)
        if env_symlinks:
            first_path = next(iter(env_symlinks))
            matched_rule = env_symlinks[first_path]
            raise ctx.TaskDataError(
                f"review scope 检测到未被忽略的环境软链：{first_path}（命中规则 {matched_rule}，"
                f"因以 '/' 结尾仅忽略真实目录，未忽略同名软链）。"
                f"若为本地环境资产，请在 .gitignore 或 info/exclude 补充精准规则（如 /{first_path}），"
                f"或在主仓 .worktreeinclude 中声明；若为代码交付物，请执行 git add 暂存该软链。"
            )

    algorithm: str | None = None
    tree: dict[str, tuple[str, str]] = {}
    to_hash: list[tuple[str, str, str]] = []
    for physical in sorted(set(cached_entries) | others):
        path = _review_scope_path(physical, task_name)
        if path is None:
            continue
        source = root / physical
        try:
            st = source.lstat()
            mode = st.st_mode
        except FileNotFoundError:
            continue  # tracked deletion
        if stat.S_ISLNK(mode):
            cached_item = cached_entries.get(physical)
            if (
                not rehash_all
                and cached_item is not None
                and cached_item[0] == "120000"
                and physical not in dirty_tracked
            ):
                tree[path] = cached_item
            else:
                if algorithm is None:
                    algorithm = _required_git_bytes(["rev-parse", "--show-object-format"], root).decode().strip()
                content = os.fsencode(os.readlink(source))
                blob = f"blob {len(content)}\0".encode() + content
                tree[path] = ("120000", hashlib.new(algorithm, blob).hexdigest())
        elif stat.S_ISREG(mode):
            git_mode = "100755" if mode & 0o111 else "100644"
            size = st.st_size
            if size > _REVIEW_MAX_FILE_SIZE:
                raise ctx.TaskDataError(
                    f"review scope 文件过大（{physical} 达到 {size // (1024 * 1024)}MB，上限 50MB）；"
                    "请将其放入 .gitignore 或划入排除目录"
                )
            cached_item = cached_entries.get(physical)
            if (
                not rehash_all
                and cached_item is not None
                and cached_item[0] in ("100644", "100755")
                and physical not in dirty_tracked
            ):
                tree[path] = (git_mode, cached_item[1])
            else:
                to_hash.append((path, physical, git_mode))
        elif stat.S_ISDIR(mode):
            # Gitlinks are opaque dependencies. Bind their checked-out commit.
            git_mode = "160000"
            oid = _required_git_bytes(["rev-parse", "HEAD"], source).decode().strip()
            tree[path] = (git_mode, oid)
        else:
            raise ctx.TaskDataError(f"review scope 不支持文件类型：{physical}")

    if to_hash:
        hashed = _batch_hash_regular_files(root, [physical for _, physical, _ in to_hash])
        for path, physical, git_mode in to_hash:
            tree[path] = (git_mode, hashed[physical])
    return tree


def _extract_verification_claims(note_body: str) -> tuple[str, str]:
    """从 progress.md「收尾报告 / 验收与验证」提取 (- 测试：, - 黑盒：) 文本供 review scope 绑定。

    缺节或缺行时返回空串，确保模板未填/精简 progress.md 不影响基础指纹计算；
    一旦写入有效验证声明并在 review PASS 后篡改，指纹必然变化。
    """
    report = _extract_markdown_section(note_body, 2, "收尾报告")
    section = _extract_markdown_section(report, 3, "验收与验证") if report is not None else None
    if section is None:
        return "", ""
    lines = _visible_markdown_lines(section)
    found: dict[str, str] = {}
    for key, label in (("tests", "测试"), ("blackbox", "黑盒")):
        pattern = re.compile(rf"^ {{0,3}}-[ \t]+{label}[ \t]*[:：][ \t]*(.*?)[ \t]*$")
        values = [match.group(1) for match in map(pattern.match, lines) if match]
        found[key] = values[0] if values else ""
    return found["tests"], found["blackbox"]


def review_scope_fingerprint(
    diff_anchor: str, rel_task_dir: str, *, repo_root: Path | None = None,
    ref: str | None = None, repo: ctx.RepoContext | None = None,
    before_entries: Mapping[str, tuple[str, str]] | None = None,
    after_entries: Mapping[str, tuple[str, str]] | None = None,
    progress_text: str | None = None,
) -> str:
    """Hash the delivered content delta, independent of staging/commit.

    ref=None reads the complete worktree (including untracked outputs); ref reads
    only immutable committed blobs. A deleted file, mode or symlink change is part
    of the scope. Process files are excluded, never the current task's spec.
    Old diff-serialization fingerprints deliberately require a fresh review.
    读取或校验失败一律显式抛 TaskDataError，绝不返回空串让调用方静默降级。
    """
    root = (
        (repo.root if repo else None)
        or (Path(repo_root) if repo_root else None)
        or Path.cwd()
    ).resolve()
    task_name = Path(rel_task_dir).name
    try:
        before = (
            _filter_review_entries(before_entries, task_name)
            if before_entries is not None
            else _review_tree(root, diff_anchor, task_name)
        )
        if after_entries is not None:
            after = _filter_review_entries(after_entries, task_name)
        else:
            after = _review_tree(root, ref, task_name) if ref else _review_worktree(root, task_name)
        def _scope_blob_reader(path: str, _oid: str) -> str:
            if ref:
                return git_text_at_ref(ref, path, root=root, repo=repo)
            return (root / path).read_text(encoding="utf-8")
        allowed_drafts = _allowed_new_draft_task_dirs(
            before, after, {task_name}, blob_reader=_scope_blob_reader
        )
        excluded_prefixes = tuple(f"docs/tasks/{name}/" for name in allowed_drafts)
        digest = hashlib.sha256(b"repo-task-review-scope-v3\0")
        task_path = f"docs/tasks/{task_name}/{ctx.PROGRESS_FILE}"
        review_level = "full"
        canonical_spec = ""
        recorded_anchor = ""
        tests_claim = ""
        blackbox_claim = ""
        text = progress_text
        if text is None:
            if ref:
                result = _git(["show", f"{ref}:{task_path}"], root=root)
                if result.returncode == 0:
                    text = result.stdout
            elif (root / task_path).exists():
                text = (root / task_path).read_text(encoding="utf-8")
        if text is not None:
            from .specs import parse_spec_slug_list

            fm, note_body = parse_front_matter_text(text, source=task_path)
            review_level = fm.get("review_level", "full")
            if review_level not in ctx.REVIEW_LEVELS:
                raise ctx.TaskDataError(f"review_level 非法：{review_level!r}")
            spec_slugs = parse_spec_slug_list(fm.get("spec", ""), source=task_path)
            canonical_spec = ",".join(sorted(spec_slugs))
            recorded_anchor = str(fm.get("diff_anchor", "") or "").strip()
            tests_claim, blackbox_claim = _extract_verification_claims(note_body)
        _hash_part(digest, b"recorded_diff_anchor", recorded_anchor.encode())
        _hash_part(digest, b"review_level", review_level.encode())
        _hash_part(digest, b"spec", canonical_spec.encode())
        _hash_part(digest, b"verification_tests", tests_claim.encode())
        _hash_part(digest, b"verification_blackbox", blackbox_claim.encode())
        for path in sorted(before.keys() | after.keys()):
            if excluded_prefixes and path.startswith(excluded_prefixes):
                continue
            if before.get(path) == after.get(path):
                continue
            _hash_part(digest, b"path", os.fsencode(path))
            for label, tree in ((b"before", before), (b"after", after)):
                value = " ".join(tree[path]).encode() if path in tree else b"deleted"
                _hash_part(digest, label, value)
        return digest.hexdigest()[:16]
    except (OSError, ValueError) as error:
        raise ctx.TaskDataError(f"无法计算 review scope 指纹：{error}") from error


def _required_git_bytes(args: list[str], root: Path) -> bytes:
    result = _git_bytes(args, root=root)
    if result.returncode != 0:
        error = result.stderr.decode("utf-8", errors="replace").strip()
        raise ctx.TaskDataError(f"无法计算仓库状态指纹：git {' '.join(args)}：{error}")
    return result.stdout


_FINGERPRINT_LARGE_FILE_LIMIT = 1024 * 1024  # 1 MB
_FINGERPRINT_LARGE_FILE_PREFIX = 8192  # 大文件只读前 8 KB


def repository_fingerprint(root: Path) -> dict:
    """Hash HEAD, binary diffs, and sorted non-ignored untracked entries.

    超过 1 MB 的 untracked 常规文件不全量读入，只哈希 (size, mtime_ns,
    前 8 KB 内容)，避免 observe 被大文件拖慢；静默检测对超大文件变化
    的精度随之降级（仅内容前缀变化可感知）。

    仅供观测，不是 review 证据门禁；review scope 使用
    review_scope_fingerprint 对交付文件全量哈希。
    """
    root = root.resolve()
    head = _required_git_bytes(["rev-parse", "HEAD"], root).strip()
    staged = _required_git_bytes(
        ["diff", "--binary", "--cached", "--no-ext-diff", "--full-index", "--"], root
    )
    unstaged = _required_git_bytes(
        ["diff", "--binary", "--no-ext-diff", "--full-index", "--"], root
    )
    untracked_raw = _required_git_bytes(
        ["ls-files", "--others", "--exclude-standard", "-z"], root
    )
    untracked = sorted(path for path in untracked_raw.split(b"\0") if path)
    digest = hashlib.sha256()
    _hash_part(digest, b"head", head)
    _hash_part(digest, b"staged", staged)
    _hash_part(digest, b"unstaged", unstaged)
    for raw_path in untracked:
        path = root / os.fsdecode(raw_path)
        try:
            info = path.lstat()
        except FileNotFoundError:
            raise ctx.TaskDataError(f"计算仓库状态指纹时文件消失：{os.fsdecode(raw_path)}")
        file_type = stat.S_IFMT(info.st_mode)
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            kind = b"symlink"
            content = os.fsencode(os.readlink(path))
        elif stat.S_ISREG(info.st_mode):
            kind = b"file"
            if info.st_size > _FINGERPRINT_LARGE_FILE_LIMIT:
                # 大文件：只记 size + mtime_ns + 前 8 KB，不读全量。
                with path.open("rb") as fh:
                    prefix = fh.read(_FINGERPRINT_LARGE_FILE_PREFIX)
                content = (
                    f"large:{info.st_size}:{info.st_mtime_ns}:".encode("ascii") + prefix
                )
            else:
                try:
                    content = path.read_bytes()
                except OSError:
                    # lstat 后 read 前文件被并发删除/截断：视为消失，避免裸抛（F38）
                    raise ctx.TaskDataError(
                        f"计算仓库状态指纹时文件消失：{os.fsdecode(raw_path)}"
                    ) from None
        else:
            kind = f"special:{file_type:o}".encode("ascii")
            content = b""
        _hash_part(digest, b"path", raw_path)
        _hash_part(digest, b"kind", kind)
        _hash_part(digest, b"mode", f"{mode:o}".encode("ascii"))
        _hash_part(digest, b"content", content)
    return {
        "fingerprint": digest.hexdigest(),
        "head": head.decode("ascii", errors="replace"),
        "untracked_count": len(untracked),
    }


def worktree_dirty_summary(root: Path) -> str:
    result = _git_bytes(["status", "--porcelain=v1", "-z"], root=root)
    if result.returncode != 0:
        return "status-unavailable"
    staged = unstaged = untracked = 0
    fields = result.stdout.split(b"\0")
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if not entry:
            continue
        code = entry[:2]
        if code == b"??":
            untracked += 1
        else:
            if code[:1] not in (b" ", b"?"):
                staged += 1
            if code[1:2] not in (b" ", b"?"):
                unstaged += 1
        if code[:1] in (b"R", b"C"):
            index += 1
    if not any((staged, unstaged, untracked)):
        return "clean"
    return f"staged={staged} unstaged={unstaged} untracked={untracked}"


# progress.md「收尾报告 / 验收与验证」中的模板占位；handoff 的 tests/blackbox/review 不得是这些值
HANDOFF_PLACEHOLDERS = ("待执行时填写",)
_EMPTY_BLACKBOX_CLAIMS = frozenset({
    "通过", "已通过", "已验证", "验证完成", "验证通过", "功能正常", "已测", "正常",
    "pass", "ok", "done",
    "同上", "同测试", "见单测", "单测通过", "单元测试通过",
    "无", "无黑盒", "不适用", "n/a", "none",
})
_SUMMARY_LINES = (("tests", "测试"), ("blackbox", "黑盒"), ("review", "review"))
_FOLLOW_UP_PATH_RE = re.compile(
    rf"^docs/tasks/(t{ctx.CANONICAL_4DIGIT_RE})_[a-z][a-z0-9_]*/{re.escape(ctx.PROGRESS_FILE)}$"
)
_FINDING_PATH_RE = re.compile(rf"^docs/findings/(d{ctx.CANONICAL_4DIGIT_RE})_[^/]+\.md$")
_GOVERNANCE_TASK_RE = re.compile(rf"^docs/tasks/(t{ctx.CANONICAL_4DIGIT_RE}_[a-z][a-z0-9_]*)/(.+)$")
_GOVERNANCE_REVIEW_RE = re.compile(
    r"^docs/reviews/review_\d{8}[^/]*/(?:review_[^/]+\.md|adoption_decision\.md)$"
)
_GOVERNANCE_SPIKE_RE = re.compile(
    rf"^docs/spikes/(s{ctx.CANONICAL_4DIGIT_RE}_[a-z][a-z0-9_]*)/(?:report\.md|code/.+)$"
)
_GOVERNANCE_FINDING_RE = re.compile(rf"^docs/findings/d{ctx.CANONICAL_4DIGIT_RE}_[a-z][a-z0-9_]*\.md$")
_GOVERNANCE_SPEC_RE = re.compile(r"^docs/specs/[a-z][a-z0-9_]*\.md$")
_GOVERNANCE_ADR_RE = re.compile(r"^docs/blueprint/decisions/\d{8}_[a-z][a-z0-9_]*\.md$")


def _is_safe_governance_status(code: str) -> bool:
    """治理白名单只放行新增/修改（?? / A / M），拒绝删除、冲突、类型变更与重命名/复制。"""
    if code == "??":
        return True
    if len(code) != 2:
        return False
    return code[0] in (" ", "A", "M") and code[1] in (" ", "M")


def classify_governance_dirty_paths(repo: ctx.RepoContext) -> dict[str, list[str]]:
    """划分主仓未提交路径为「前置治理资产白名单（governance）」与「阻断业务脏改动（blocked）」。"""
    from .documents import parse_front_matter
    from .store import task_effective_state

    result = _git(["status", "--porcelain", "-z", "--untracked-files=all"], root=repo.root, repo=repo)
    if result.returncode != 0:
        raise ctx.TaskDataError(f"无法检查工作区状态：{result.stderr.strip()}")
    raw_entries = result.stdout.split("\0")
    path_codes: dict[str, list[str]] = {}
    idx = 0
    while idx < len(raw_entries):
        entry = raw_entries[idx]
        idx += 1
        if not entry:
            continue
        code = entry[:2]
        path = entry[3:]
        path_codes.setdefault(path, []).append(code)
        if code[0] in ("R", "C") or code[1] in ("R", "C"):
            if idx < len(raw_entries) and raw_entries[idx]:
                path_codes.setdefault(raw_entries[idx], []).append(code)
            idx += 1

    governance: list[str] = []
    blocked: list[str] = []
    task_dir_ok_cache: dict[str, bool] = {}

    def _is_pre_exec_task_dir(dir_name: str) -> bool:
        if dir_name in task_dir_ok_cache:
            return task_dir_ok_cache[dir_name]
        tdir = repo.root / "docs/tasks" / dir_name
        prog = tdir / ctx.PROGRESS_FILE
        ok = False
        if tdir.is_dir() and not tdir.is_symlink() and prog.is_file() and not prog.is_symlink():
            if not (tdir / "handoff.json").exists() and not list(tdir.glob("review_*.md")):
                try:
                    fm, _ = parse_front_matter(prog, repo=repo)
                    tid = dir_name.split("_", 1)[0]
                    if (
                        fm.get("status") in ("draft", "parked", "todo")
                        and fm.get("tid") == tid
                        and not task_effective_state(tid, fm, repo=repo)
                    ):
                        ok = True
                except ctx.TaskDataError:
                    ok = False
        task_dir_ok_cache[dir_name] = ok
        return ok

    for rel in sorted(path_codes):
        codes = path_codes[rel]
        if not all(_is_safe_governance_status(code) for code in codes):
            blocked.append(rel)
            continue
        m_task = _GOVERNANCE_TASK_RE.match(rel)
        if m_task:
            dir_name, inner = m_task.group(1), m_task.group(2)
            if inner in ("task.md", ctx.PROGRESS_FILE) and _is_pre_exec_task_dir(dir_name):
                governance.append(rel)
            else:
                blocked.append(rel)
            continue
        if (
            _GOVERNANCE_REVIEW_RE.match(rel)
            or _GOVERNANCE_SPIKE_RE.match(rel)
            or _GOVERNANCE_FINDING_RE.match(rel)
            or _GOVERNANCE_SPEC_RE.match(rel)
            or _GOVERNANCE_ADR_RE.match(rel)
            or rel == "docs/handoff.md"
        ):
            governance.append(rel)
        else:
            blocked.append(rel)
    return {"governance": governance, "blocked": blocked}


def read_verification_summary(note_body: str) -> dict[str, str]:
    """读取 progress.md「收尾报告 / 验收与验证」的测试、黑盒、review 三行；空值、占位或空泛黑盒声明拒绝。"""
    report = _extract_markdown_section(note_body, 2, "收尾报告")
    section = _extract_markdown_section(report, 3, "验收与验证") if report is not None else None
    if section is None:
        raise ctx.TaskDataError(f"{ctx.PROGRESS_FILE} 缺「收尾报告 / 验收与验证」小节，无法生成 handoff.json")
    lines = _visible_markdown_lines(section)
    summary = {}
    for key, label in _SUMMARY_LINES:
        pattern = re.compile(rf"^ {{0,3}}-[ \t]+{label}[ \t]*[:：][ \t]*(.*?)[ \t]*$")
        values = [match.group(1) for match in map(pattern.match, lines) if match]
        if not values:
            raise ctx.TaskDataError(f"{ctx.PROGRESS_FILE}「收尾报告 / 验收与验证」缺 `- {label}：` 行")
        value = values[0]
        if (
            not value
            or any(placeholder in value for placeholder in HANDOFF_PLACEHOLDERS)
            or ctx.TEMPLATE_PLACEHOLDER_RE.search(value)
        ):
            raise ctx.TaskDataError(
                f"{ctx.PROGRESS_FILE}「收尾报告 / 验收与验证」的 `- {label}：` 为空或仍是模板占位；"
                "写入实际验证结果后再 finish"
            )
        if key == "blackbox" and value.strip().lower().rstrip("。.") in _EMPTY_BLACKBOX_CLAIMS:
            raise ctx.TaskDataError(
                f"{ctx.PROGRESS_FILE}「收尾报告 / 验收与验证」的 `- 黑盒：` 过于空泛（{value!r}）；"
                "须写明真实运行载体、端到端操作与观测结果及 `.scratch/e2e_tNNNN/` 证据路径（纯文档任务写「无运行时变更（纯文档）」）"
            )
        summary[key] = value
    return summary


def staged_ledger_entries(
    root: Path, *, owner_dir_name: str | None = None
) -> tuple[list[str], list[str]]:
    """暂存区相对 HEAD 新增的 follow-up draft task 与 findings 条目编号。"""
    result = _git(["diff", "--cached", "--name-status", "--no-renames", "-z", "HEAD", "--"], root=root)
    if result.returncode != 0:
        raise ctx.TaskDataError(f"无法读取暂存区相对 HEAD 的变更：{result.stderr.strip()}")
    fields = [field for field in result.stdout.split("\0") if field]
    follow_up_tasks, findings = set(), set()
    owner_prefix = f"docs/tasks/{owner_dir_name}/" if owner_dir_name else None
    for status, path in zip(fields[0::2], fields[1::2]):
        if status != "A":
            continue
        if owner_prefix and path.startswith(owner_prefix):
            continue
        for pattern, bucket in ((_FOLLOW_UP_PATH_RE, follow_up_tasks), (_FINDING_PATH_RE, findings)):
            match = pattern.match(path)
            if match:
                bucket.add(match.group(1))
    return (
        sorted(follow_up_tasks, key=lambda item: int(item[1:])),
        sorted(findings, key=lambda item: int(item[1:])),
    )


def build_handoff(
    *, tid: str, attempt: int, execution_id: str, branch: str, base_sha: str,
    spec_source_sha: str, review_scope: str, note_body: str, root: Path,
    owner_dir_name: str | None = None,
    extra_follow_ups: Iterable[str] = (),
) -> dict:
    """由 execution context、暂存区与 progress.md 机器生成标准通道 handoff.json；不手写。"""
    summary = read_verification_summary(note_body)
    follow_up_tasks, findings = staged_ledger_entries(root, owner_dir_name=owner_dir_name)
    merged_follow_ups = sorted(
        {*follow_up_tasks, *extra_follow_ups},
        key=lambda item: int(item[1:]) if ctx.TID_RE.fullmatch(item) else 0,
    )
    handoff = {
        "tid": tid,
        "attempt": attempt,
        "execution_id": execution_id,
        "status": "done",
        "delivery_mode": "standard",
        "branch": branch,
        "base_sha": base_sha,
        "spec_source_sha": spec_source_sha,
        **summary,
        "review_scope": review_scope,
        "follow_up_tasks": merged_follow_ups,
        "findings": findings,
    }
    validate_handoff(handoff, source="生成 handoff")
    return handoff


def build_direct_handoff(
    *, tid: str, base_sha: str, note_body: str, root: Path,
    owner_dir_name: str | None = None,
) -> dict:
    """由主仓直修交付快照、暂存区与 progress.md 机器生成 direct 通道 handoff.json。"""
    summary = read_verification_summary(note_body)
    follow_up_tasks, findings = staged_ledger_entries(root, owner_dir_name=owner_dir_name)
    handoff = {
        "tid": tid,
        "status": "done",
        "delivery_mode": "direct",
        "base_sha": base_sha,
        **summary,
        "follow_up_tasks": follow_up_tasks,
        "findings": findings,
    }
    validate_handoff(handoff, source="生成 direct handoff")
    return handoff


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
    from .store import _validate_task_records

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
    if worktree_paths(repo=repo).get(str(worktree)) == branch:
        from .commit_txn import load as load_finish_txn, verify_committed_tree
        try:
            transaction = load_finish_txn(worktree)
            if transaction is not None:
                if any(transaction[key] != value for key, value in (("tid", tid), ("attempt", attempt), ("execution_id", execution_id))):
                    raise ctx.TaskDataError("遗留 finish 事务身份不匹配")
                verify_committed_tree(worktree, transaction)
        except ctx.TaskDataError as error:
            return "contract", "finish_tree_mismatch", str(error)
    if status == "done":
        from .review import ReviewDataError, evaluate_review, legacy_follow_up_refs
        from .store import scan_tasks, scan_tasks_at_ref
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
