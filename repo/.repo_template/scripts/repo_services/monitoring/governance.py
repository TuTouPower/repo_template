"""Repository governance dirty paths and handoff construction."""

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
    _SUMMARY_LINES, _hash_part, _required_git_bytes, evidence_snapshot,
)
from repo_services.monitoring.review_scope import _verification_fields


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


HANDOFF_PLACEHOLDERS = ("待执行时填写",)


_EMPTY_BLACKBOX_CLAIMS = frozenset({
    "通过", "已通过", "已验证", "验证完成", "验证通过", "功能正常", "已测", "正常",
    "pass", "ok", "done",
    "同上", "同测试", "见单测", "单测通过", "单元测试通过",
    "无", "无黑盒", "不适用", "n/a", "none",
})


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
    from repo_persistence.markdown import parse_front_matter
    from repo_persistence.task_store import task_effective_state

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


def read_verification_summary(note_body: str, *, root: Path, tid: str) -> dict:
    """生成两种交付通道共用的验证摘要与证据快照。"""
    summary, paths = _verification_fields(note_body)
    for key, label in _SUMMARY_LINES:
        if key not in summary:
            raise ctx.TaskDataError(f"{ctx.PROGRESS_FILE}「收尾报告 / 验收与验证」缺 `- {label}：` 行")
        value = summary[key]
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
                "须写明真实运行载体、端到端操作与观测结果，证据另列于 `- 证据：`（纯文档任务写「无运行时变更（纯文档）」）"
            )
    if paths:
        summary["evidence"] = evidence_snapshot(root, tid, paths)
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
    spec_source_sha: str, review_scope: str, summary: dict, root: Path,
    owner_dir_name: str | None = None,
    extra_follow_ups: Iterable[str] = (),
) -> dict:
    """由 execution context、暂存区与 progress.md 机器生成标准通道 handoff.json；不手写。"""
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
    *, tid: str, base_sha: str, summary: dict, root: Path,
    owner_dir_name: str | None = None,
) -> dict:
    """由主仓直修交付快照、暂存区与 progress.md 机器生成 direct 通道 handoff.json。"""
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
