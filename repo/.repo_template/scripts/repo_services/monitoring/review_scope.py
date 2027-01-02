"""Review scope fingerprint computation."""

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
    REVIEW_PROCESS_FILES, _SUMMARY_LINES, _allowed_new_draft_task_dirs, _batch_hash_regular_files, _hash_part, _required_git_bytes, evidence_snapshot,
)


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
    cached_data = _required_git_bytes(["ls-files", "--cached", "-z"], root)
    others_data = _required_git_bytes(["ls-files", "--others", "--exclude-standard", "-z"], root)

    cached = {os.fsdecode(raw) for raw in cached_data.split(b"\0") if raw}
    others = {os.fsdecode(raw) for raw in others_data.split(b"\0") if raw}

    untracked_symlinks = [p for p in others if (root / p).is_symlink()]
    if untracked_symlinks:
        from repo_services.worktrees import find_unignored_env_symlinks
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
    for physical in sorted(cached | others):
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
            # 对 review 范围内全部常规文件按实际磁盘内容批量哈希，不复用 index OID，
            # 防止 assume-unchanged / skip-worktree 等索引标记让工作区修改绕过 review 指纹。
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


def _verification_fields(note_body: str) -> tuple[dict[str, str], list[str]]:
    """评审可读取未完成的摘要，finish 另行检查必填项。"""
    report = _extract_markdown_section(note_body, 2, "收尾报告")
    section = _extract_markdown_section(report, 3, "验收与验证") if report is not None else None
    if section is None:
        return {}, []
    lines = _visible_markdown_lines(section)
    fields = {}
    for key, label in _SUMMARY_LINES:
        pattern = re.compile(rf"^ {{0,3}}-[ \t]+{label}[ \t]*[:：][ \t]*(.*?)[ \t]*$")
        values = [match[1] for match in map(pattern.match, lines) if match]
        if len(values) > 1:
            raise ctx.TaskDataError(f"验收与验证重复字段：{label}")
        if values:
            fields[key] = values[0]

    paths = []
    seen = False
    for index, line in enumerate(lines):
        if not re.match(r"^ {0,3}-\s+证据\s*[:：]", line):
            continue
        if seen or not re.fullmatch(r"- 证据[:：]\s*", line):
            raise ctx.TaskDataError("证据字段须独占一行且只能出现一次")
        seen = True
        for row in lines[index + 1:]:
            if not row.strip():
                continue
            if row.startswith("- ") and not row.startswith("- `"):
                break
            match = re.fullmatch(r"    - `([^`]+)` *", row)
            if not match:
                raise ctx.TaskDataError(f"证据须逐行填写，如 '    - `run.log`'：{row!r}")
            path = match[1]
            validate_evidence_path(path)
            if path in paths:
                raise ctx.TaskDataError(f"重复证据路径：{path!r}")
            paths.append(path)
    return fields, paths


def review_scope_fingerprint(
    diff_anchor: str, rel_task_dir: str, *, repo_root: Path | None = None,
    ref: str | None = None, repo: ctx.RepoContext | None = None,
    before_entries: Mapping[str, tuple[str, str]] | None = None,
    after_entries: Mapping[str, tuple[str, str]] | None = None,
    progress_text: str | None = None,
    evidence: dict[str, str] | None = None,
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
        fields, paths = {}, []
        text = progress_text
        if text is None:
            if ref:
                result = _git(["show", f"{ref}:{task_path}"], root=root)
                if result.returncode == 0:
                    text = result.stdout
            elif (root / task_path).exists():
                text = (root / task_path).read_text(encoding="utf-8")
        if text is not None:
            from repo_services.specs import parse_spec_slug_list

            fm, note_body = parse_front_matter_text(text, source=task_path)
            review_level = fm.get("review_level", "full")
            if review_level not in ctx.REVIEW_LEVELS:
                raise ctx.TaskDataError(f"review_level 非法：{review_level!r}")
            spec_slugs = parse_spec_slug_list(fm.get("spec", ""), source=task_path)
            canonical_spec = ",".join(sorted(spec_slugs))
            recorded_anchor = str(fm.get("diff_anchor", "") or "").strip()
            fields, paths = _verification_fields(note_body)
        if evidence is None and paths:
            if ref:
                raw = git_text_at_ref(ref, f"docs/tasks/{task_name}/handoff.json", root=root, repo=repo)
                receipt = json.loads(raw)
                validate_handoff(receipt, source=task_name)
                evidence = receipt.get("evidence", {})
            else:
                evidence = evidence_snapshot(root, task_name.split("_", 1)[0], paths)
        if set(paths) != set(evidence or {}):
            raise ctx.TaskDataError("证据列表与 handoff 摘要不一致")
        for path in paths:
            _hash_part(digest, b"evidence_path", path.encode())
            _hash_part(digest, b"evidence_sha256", evidence[path].encode())
        _hash_part(digest, b"recorded_diff_anchor", recorded_anchor.encode())
        _hash_part(digest, b"review_level", review_level.encode())
        _hash_part(digest, b"spec", canonical_spec.encode())
        _hash_part(digest, b"verification_tests", fields.get("tests", "").encode())
        _hash_part(digest, b"verification_blackbox", fields.get("blackbox", "").encode())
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
