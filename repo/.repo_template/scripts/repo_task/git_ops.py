"""Canonical git_ops implementation for the task toolchain."""

import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import repo_task.context as ctx

# 宿主 GIT_* 透传会把 git 重定向到错误仓库或注入任意配置（hook/IDE 环境）：生产入口统一剥离。
GIT_REDIRECT_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_CEILING_DIRECTORIES",
)


def is_git_redirect_var(key: str, *, preserve_index: bool = False) -> bool:
    """判定环境变量是否属于需剥离的宿主 Git 仓库重定向或动态配置变量。"""
    if preserve_index and key == "GIT_INDEX_FILE":
        return False
    return (
        key in GIT_REDIRECT_VARS
        or key.startswith("GIT_CONFIG_KEY_")
        or key.startswith("GIT_CONFIG_VALUE_")
    )


def controlled_git_env(*, preserve_index: bool = False) -> dict[str, str]:
    """返回剥离仓库重定向变量并禁用交互提示后的 git 子进程环境（单一真相源）。

    普通 CLI 清除 GIT_INDEX_FILE 以防宿主注入；hook 由 Git 设置该变量指向
    `git commit --only` 的临时 index，传入 preserve_index=True 保留以校验实际提交树。
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if not is_git_redirect_var(key, preserve_index=preserve_index)
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


IN_PROGRESS_GIT_STATE_MARKERS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-merge",
    "rebase-apply",
    "BISECT_LOG",
)


_HEX_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_FAST_GIT_BLOCK_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
)


def _standard_git_dirs(target: Path) -> tuple[Path, Path] | None:
    """标准非裸非 reftable 仓库返回 (private_dir, common_dir)；任一异常回退 None。"""
    if any(k in os.environ for k in _FAST_GIT_BLOCK_ENV):
        return None
    private = ctx._fast_git_private_dir(target)
    if private is None:
        return None
    try:
        cd_file = private / "commondir"
        if cd_file.is_file():
            raw = cd_file.read_text(encoding="utf-8", errors="strict").strip()
            if not raw or "\n" in raw:
                return None
            common = Path(raw)
            common = common.resolve() if common.is_absolute() else (private / common).resolve()
        else:
            common = private
        if (
            common.name != ".git"
            or not (common / "HEAD").is_file()
            or not (common / "config").is_file()
            or (common / "reftable").exists()
        ):
            return None
        cfg_text = (common / "config").read_text(encoding="utf-8", errors="strict")
        section = ""
        for raw_line in cfg_text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip().lower()
                continue
            if section == "core" and "=" in line:
                key, val = (p.strip().lower() for p in line.split("=", 1))
                if key == "bare" and val not in ("false", "0", "no", "off"):
                    return None
                if key == "worktree" and val:
                    return None
    except (OSError, UnicodeError):
        return None
    return private, common


def _read_head_ref_or_sha(git_dir: Path) -> tuple[str | None, str | None]:
    """读取 HEAD 文件，返回 (symbolic_ref, detached_sha)。"""
    try:
        raw = (git_dir / "HEAD").read_text(encoding="utf-8", errors="strict").strip()
    except (OSError, UnicodeError):
        return None, None
    if raw.startswith("ref:"):
        target = raw[4:].strip()
        return (target if target else None), None
    if _HEX_OID_RE.fullmatch(raw):
        return None, raw
    return None, None


def _read_ref_sha(common_dir: Path, ref_name: str, _depth: int = 0) -> str | None:
    """按 loose ref → packed-refs 顺序解析引用 SHA；不存在返回 None。"""
    if _depth > 5 or not ref_name or ".." in Path(ref_name).parts:
        return None
    loose = common_dir / ref_name
    try:
        if loose.is_file():
            raw = loose.read_text(encoding="utf-8", errors="strict").strip()
            if raw.startswith("ref:"):
                return _read_ref_sha(common_dir, raw[4:].strip(), _depth + 1)
            return raw if _HEX_OID_RE.fullmatch(raw) else None
    except (OSError, UnicodeError):
        return None
    packed = common_dir / "packed-refs"
    try:
        if packed.is_file():
            suffix = " " + ref_name
            for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line or line[0] in ("#", "^"):
                    continue
                if line.endswith(suffix):
                    sha = line[: -len(suffix)]
                    if _HEX_OID_RE.fullmatch(sha):
                        return sha
    except OSError:
        return None
    return None


def _list_local_branches_fast(common_dir: Path) -> list[str] | None:
    """纯 Python 枚举 refs/heads 与 packed-refs 下的本地分支短名（升序去重）。"""
    branches: set[str] = set()
    heads_dir = common_dir / "refs" / "heads"
    try:
        if heads_dir.is_dir():
            for entry in heads_dir.rglob("*"):
                if entry.is_file():
                    branches.add(entry.relative_to(heads_dir).as_posix())
        packed = common_dir / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line or line[0] in ("#", "^"):
                    continue
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[1].startswith("refs/heads/"):
                    branches.add(parts[1][len("refs/heads/"):])
    except OSError:
        return None
    return sorted(branches)


def _local_init_default_branch(common_dir: Path) -> tuple[bool, str | None]:
    """解析本地 .git/config 中的 init.defaultBranch。

    返回 (usable, value)：含 include/includeIf 时 usable=False（回退 git config）；
    否则 usable=True，value 为字符串（含显式空串 ""）或 None（本地未配置）。
    """
    try:
        cfg_text = (common_dir / "config").read_text(encoding="utf-8", errors="strict")
    except (OSError, UnicodeError):
        return False, None
    section = ""
    found: str | None = None
    for raw_line in cfg_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            header = line[1:-1].strip().lower()
            if header == "include" or header.startswith(("include ", "includeif ")):
                return False, None
            section = header
            continue
        if section == "init" and "=" in line:
            key, val = line.split("=", 1)
            if key.strip().lower() == "defaultbranch":
                cleaned = val.strip()
                if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] == '"':
                    cleaned = cleaned[1:-1]
                found = cleaned
    return True, found


def in_progress_git_operations(
    *, root: Path | None = None, repo: ctx.RepoContext | None = None,
) -> list[str]:
    """返回当前 Git 工作区尚未结束的 merge/cherry-pick/revert/rebase/bisect 标记列表。"""
    if root is None and repo is None:
        raise ctx.TaskDataError("git 调用必须显式提供 repo 或 root")
    target = root or repo.root
    try:
        git_dir = ctx.require_git_private_dir(target)
    except ctx.TaskDataError as error:
        raise ctx.TaskDataError("无法解析 git 目录，无法判断 Git 进行中状态") from error
    return [name for name in IN_PROGRESS_GIT_STATE_MARKERS if (git_dir / name).exists()]


def _git(
    args: list, *, repo: ctx.RepoContext | None = None, root: Path | None = None,
    timeout: int = 60,
) -> subprocess.CompletedProcess:
    if root is None and repo is None:
        raise ctx.TaskDataError("git 调用必须显式提供 repo 或 root")
    target = root or repo.root
    try:
        return subprocess.run(
            ["git", "-C", str(target), *args],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        # TimeoutExpired 非 OSError，CLI 捕不到会裸 traceback；统一包装（F22）
        raise ctx.TaskDataError(f"git {' '.join(args)} 超时（{timeout}s）") from error


def _git_bytes(
    args: list[str], *, input: bytes | None = None, repo: ctx.RepoContext | None = None, root: Path | None = None,
    timeout: int = 60,
) -> subprocess.CompletedProcess:
    """Run Git without text decoding for binary-safe snapshots and diffs."""
    if root is None and repo is None:
        raise ctx.TaskDataError("git 调用必须显式提供 repo 或 root")
    target = root or repo.root
    try:
        return subprocess.run(
            ["git", "-C", str(target), *args],
            input=input,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise ctx.TaskDataError(f"git {' '.join(args)} 超时（{timeout}s）") from error


def _parse_cat_file_batch_output(
    stdout: bytes, expected_oids: Sequence[str]
) -> dict[str, bytes | None]:
    results: dict[str, bytes | None] = {}
    pos = 0
    total_len = len(stdout)
    num_expected = len(expected_oids)

    for idx, expected_oid in enumerate(expected_oids):
        if pos >= total_len:
            raise ctx.TaskDataError(
                f"git cat-file --batch 输出截断：预期 {num_expected} 项，第 {idx + 1} 项处 EOF"
            )
        newline_idx = stdout.find(b"\n", pos)
        if newline_idx == -1:
            raise ctx.TaskDataError(
                f"git cat-file --batch 输出截断：第 {idx + 1} 项头部缺少换行符"
            )
        header = stdout[pos:newline_idx]
        pos = newline_idx + 1

        if header.endswith(b" missing"):
            results[expected_oid] = None
            continue

        parts = header.split()
        if len(parts) != 3:
            raise ctx.TaskDataError(
                f"git cat-file --batch 头部格式非法：{header.decode('utf-8', errors='replace')!r}"
            )
        _sha_bytes, _type_bytes, size_bytes = parts
        try:
            size = int(size_bytes)
            if size < 0:
                raise ValueError
        except ValueError:
            raise ctx.TaskDataError(
                f"git cat-file --batch 头部 size 非法：{header.decode('utf-8', errors='replace')!r}"
            )

        if pos + size > total_len:
            raise ctx.TaskDataError(
                f"git cat-file --batch 输出截断：预期内容 {size} 字节，剩余 {total_len - pos} 字节"
            )
        content = stdout[pos : pos + size]
        pos += size

        if pos >= total_len or stdout[pos : pos + 1] != b"\n":
            raise ctx.TaskDataError(
                "git cat-file --batch 输出截断或格式错误：内容末尾缺少换行符"
            )
        pos += 1

        results[expected_oid] = content

    if pos < total_len:
        raise ctx.TaskDataError(
            f"git cat-file --batch 产生多余未解析数据：剩余 {total_len - pos} 字节"
        )

    return results


def batch_cat_file(
    oids: Sequence[str],
    *,
    root: Path | None = None,
    repo: ctx.RepoContext | None = None,
    timeout: int = 60,
    batch_size: int = 1000,
) -> dict[str, bytes | None]:
    """基于 git cat-file --batch 的单次非交互式批量 blob 读取。

    使用 subprocess.run(..., input=..., capture_output=True, timeout=...) 执行，
    由内部 communicate 处理，不可交互挂起。
    严格按照 git cat-file --batch 协议解析（<oid> <type> <size>\\n<content>\\n 与 <oid> missing\\n），
    处理 size 校验与截断检查。
    """
    if root is None and repo is None:
        raise ctx.TaskDataError("git 调用必须显式提供 repo 或 root")
    oid_list = list(oids)
    if not oid_list:
        return {}

    for oid in oid_list:
        if "\n" in oid or "\r" in oid:
            raise ctx.TaskDataError(f"非法对象 ID：{oid!r}")

    unique_oids = list(dict.fromkeys(oid_list))
    parsed_all: dict[str, bytes | None] = {}

    for i in range(0, len(unique_oids), batch_size):
        chunk = unique_oids[i : i + batch_size]
        input_bytes = b"".join(
            (oid.encode("utf-8") if isinstance(oid, str) else oid).rstrip(b"\r\n") + b"\n"
            for oid in chunk
        )
        r = _git_bytes(
            ["cat-file", "--batch"],
            input=input_bytes,
            root=root,
            repo=repo,
            timeout=timeout,
        )
        if r.returncode != 0:
            raise ctx.TaskDataError(
                f"git cat-file --batch 失败：{r.stderr.decode('utf-8', errors='replace').strip()}"
            )
        parsed = _parse_cat_file_batch_output(r.stdout, chunk)
        parsed_all.update(parsed)

    return {oid: parsed_all[oid] for oid in oid_list}


def default_branch(
    root: Path | None = None, *, repo: ctx.RepoContext | None = None,
) -> str:
    """主干分支名：origin/HEAD → init.defaultBranch → 探测 main/master →
    当前未出生 HEAD（非 task 分支）→ 本地唯一非 task 分支。

    全部来源落空时抛 TaskDataError，不兜底返回 main。当前 HEAD 探测兼容
    尚未产生首个 commit 的 init 仓库（refs/heads/main 还不存在）。
    """
    if root is None and repo is None:
        raise ctx.TaskDataError("git 调用必须显式提供 repo 或 root")
    root = root or repo.root
    dirs = _standard_git_dirs(root)
    if dirs is not None:
        private_dir, common_dir = dirs
        origin_head = common_dir / "refs" / "remotes" / "origin" / "HEAD"
        if origin_head.is_file():
            try:
                raw = origin_head.read_text(encoding="utf-8", errors="strict").strip()
                if raw.startswith("ref: refs/remotes/origin/"):
                    return raw[len("ref: refs/remotes/origin/"):]
            except (OSError, UnicodeError):
                pass
            r = _git(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], root=root)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip().removeprefix("origin/")
        usable, local_cfg = _local_init_default_branch(common_dir)
        cfg_val: str | None = None
        if usable and local_cfg is not None:
            cfg_val = local_cfg
        elif usable and os.environ.get("GIT_CONFIG_NOSYSTEM") == "1" and os.environ.get("GIT_CONFIG_GLOBAL") in (os.devnull, ""):
            cfg_val = ""
        else:
            r = _git(["config", "--get", "init.defaultBranch"], root=root)
            if r.returncode == 0 and r.stdout.strip():
                cfg_val = r.stdout.strip()
        if cfg_val:
            if _read_ref_sha(common_dir, f"refs/heads/{cfg_val}") is not None:
                return cfg_val
        for name in ("main", "master"):
            if _read_ref_sha(common_dir, f"refs/heads/{name}") is not None:
                return name
        head_ref, head_sha = _read_head_ref_or_sha(private_dir)
        unborn = head_sha is None and (head_ref is None or _read_ref_sha(common_dir, head_ref) is None)
        if unborn and head_ref and head_ref.startswith("refs/heads/"):
            name = head_ref[len("refs/heads/"):]
            if name and not ctx.TASK_BRANCH_RE.fullmatch(name):
                return name
        fast_branches = _list_local_branches_fast(common_dir)
        if fast_branches is not None:
            non_task = [b for b in fast_branches if not ctx.TASK_BRANCH_RE.fullmatch(b)]
            if len(non_task) == 1:
                return non_task[0]
            raise ctx.TaskDataError(
                "无法确定主干分支；已尝试来源：origin/HEAD、init.defaultBranch（且本地分支存在）、"
                "本地 main/master、当前未出生 HEAD（非 task 分支）、本地唯一非 task 分支。"
                "请运行 `git remote set-head origin --auto` 或 "
                "`git config init.defaultBranch <name>` 后重试"
            )
    r = _git(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], root=root)
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip().removeprefix("origin/")
    r = _git(["config", "--get", "init.defaultBranch"], root=root)
    if r.returncode == 0 and r.stdout.strip():
        name = r.stdout.strip()
        if _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{name}"], root=root).returncode == 0:
            return name
    for name in ("main", "master"):
        if _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{name}"], root=root).returncode == 0:
            return name
    unborn = _git(["rev-parse", "--verify", "--quiet", "HEAD"], root=root).returncode != 0
    if unborn:
        r = _git(["symbolic-ref", "--quiet", "--short", "HEAD"], root=root)
        if r.returncode == 0 and r.stdout.strip():
            name = r.stdout.strip()
            if not ctx.TASK_BRANCH_RE.fullmatch(name):
                return name
    branches = _git(["for-each-ref", "--format=%(refname:short)", "refs/heads"], root=root)
    if branches.returncode == 0:
        non_task = [
            b.strip() for b in branches.stdout.splitlines()
            if b.strip() and not ctx.TASK_BRANCH_RE.fullmatch(b.strip())
        ]
        if len(non_task) == 1:
            return non_task[0]
    raise ctx.TaskDataError(
        "无法确定主干分支；已尝试来源：origin/HEAD、init.defaultBranch（且本地分支存在）、"
        "本地 main/master、当前未出生 HEAD（非 task 分支）、本地唯一非 task 分支。"
        "请运行 `git remote set-head origin --auto` 或 "
        "`git config init.defaultBranch <name>` 后重试"
    )

def resolve_local_branch(
    name: str, *, repo: ctx.RepoContext,
) -> tuple[str, str]:
    """校验本地分支并返回 (分支名, 完整 HEAD SHA)。"""
    if not name or name.startswith("-"):
        raise ctx.TaskDataError(f"本地分支名非法：{name!r}")
    ref = f"refs/heads/{name}"
    dirs = _standard_git_dirs(repo.root)
    if dirs is not None:
        sha = _read_ref_sha(dirs[1], ref)
        if sha is not None:
            return name, sha
    r = _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], repo=repo)
    if r.returncode != 0 or not r.stdout.strip():
        if _git(["show-ref", "--verify", "--quiet", ref], repo=repo).returncode != 0:
            raise ctx.TaskDataError(f"本地分支不存在：{name!r}")
        raise ctx.TaskDataError(f"无法解析本地分支 {name!r} 的 HEAD")
    return name, r.stdout.strip()

def _get_head_short(*, repo: ctx.RepoContext) -> str:
    r = _git(["rev-parse", "--short", "HEAD"], repo=repo)
    return (r.stdout.strip() or "unknown") if r.returncode == 0 else "unknown"

def _get_head(*, repo: ctx.RepoContext) -> str:
    """全量 hash：存 diff_anchor 用（短 hash 长历史下有歧义风险）；展示场景用 _get_head_short。"""
    dirs = _standard_git_dirs(repo.root)
    if dirs is not None:
        head_ref, head_sha = _read_head_ref_or_sha(dirs[0])
        if head_sha is not None:
            return head_sha
        if head_ref is not None:
            resolved = _read_ref_sha(dirs[1], head_ref)
            if resolved is not None:
                return resolved
    r = _git(["rev-parse", "HEAD"], repo=repo)
    return (r.stdout.strip() or "unknown") if r.returncode == 0 else "unknown"

def has_unmerged_commits(branch: str, *, repo: ctx.RepoContext) -> bool:
    """branch 上是否有未合并进主干的 commit；不可判定时保守返回 True。"""
    if not branch:
        return False
    base = default_branch(repo=repo)
    dirs = _standard_git_dirs(repo.root)
    if dirs is not None:
        base_sha = _read_ref_sha(dirs[1], f"refs/heads/{base}")
        if base_sha is None:
            print(f"WARNING: 主干分支 '{base}' 不存在，无法判断是否已合并；按「有未合并 commit」处理", file=sys.stderr)
            return True
        branch_sha = _read_ref_sha(dirs[1], f"refs/heads/{branch}")
        if branch_sha is None:
            return False
        if branch_sha == base_sha:
            return False
    else:
        if _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{base}"], repo=repo).returncode != 0:
            print(f"WARNING: 主干分支 '{base}' 不存在，无法判断是否已合并；按「有未合并 commit」处理", file=sys.stderr)
            return True
        if _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo=repo).returncode != 0:
            return False
    r = _git(["rev-list", "--count", f"{base}..{branch}"], repo=repo)
    if r.returncode != 0:
        print(f"WARNING: 无法比对 {branch} 与 {base}；按「有未合并 commit」处理", file=sys.stderr)
        return True
    try:
        return int(r.stdout.strip()) > 0
    except ValueError:
        return True

def tracked_anywhere(rel_path: str, *, repo: ctx.RepoContext) -> bool:
    """路径是否在**任意分支**被跟踪（不只当前签出的索引）。"""
    if _git(["ls-files", "--error-unmatch", rel_path], repo=repo).returncode == 0:
        return True
    r = _git(["rev-list", "--all", "--max-count=1", "--", rel_path], repo=repo)
    return r.returncode == 0 and bool(r.stdout.strip())

def _porcelain_paths(stdout: str, *, include_rename_sources: bool = True) -> list[str]:
    """解析 `git status --porcelain -z` 输出的路径列表。

    当 include_rename_sources=True 时，包含重命名/复制的来源路径与目标路径两端（Issue #90）。
    """
    out, fields, i = [], stdout.split("\0"), 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if not entry:
            continue
        code, path = entry[:2], entry[3:]
        if code[0] in ("R", "C"):  # 重命名/复制：下一字段是来源路径
            source_path = fields[i]
            i += 1
            if include_rename_sources and source_path:
                out.append(source_path)
        out.append(path)
    return out

def porcelain_entries(
    root: Path | None = None,
    *,
    include_rename_sources: bool = True,
    repo: ctx.RepoContext,
) -> list[str]:
    """`git status --porcelain -z` 的路径列表，避免引号与转义带来的解析错误。

    git 失败时抛 TaskDataError（fail-closed）：调用方把空集合理解为「干净」，
    若静默降级会在 merge/rewind 时带着未提交改动继续。
    """
    r = _git(["status", "--porcelain", "-z", "-uall"], root=root, repo=repo)
    if r.returncode != 0:
        raise ctx.TaskDataError(f"git status --porcelain 失败：{r.stderr.strip()}")
    return _porcelain_paths(r.stdout, include_rename_sources=include_rename_sources)

def tracked_dirty_entries(
    root: Path | None = None,
    *,
    include_rename_sources: bool = True,
    repo: ctx.RepoContext,
) -> list[str]:
    """只含已跟踪文件的未提交改动；未跟踪文件不影响 merge 结果，不计入。"""
    r = _git(["status", "--porcelain", "-z", "--untracked-files=no"], root=root, repo=repo)
    if r.returncode != 0:
        raise ctx.TaskDataError(
            f"git status --porcelain (tracked) 失败：{r.stderr.strip()}"
        )
    return _porcelain_paths(r.stdout, include_rename_sources=include_rename_sources)

def _worktree_paths_fast(common_dir: Path) -> dict[str, str] | None:
    """读取主仓 HEAD 与 .git/worktrees/*/gitdir+HEAD；任一异常回退 None。"""
    main_ref, main_sha = _read_head_ref_or_sha(common_dir)
    if main_ref is None and main_sha is None:
        return None
    main_branch = main_ref[len("refs/heads/"):] if main_ref and main_ref.startswith("refs/heads/") else ""
    result: dict[str, str] = {str(common_dir.parent.resolve()): main_branch}
    wt_dir = common_dir / "worktrees"
    if not wt_dir.is_dir():
        return result
    try:
        entries = sorted(wt_dir.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.is_dir():
            continue
        gitdir_file = entry / "gitdir"
        head_file = entry / "HEAD"
        if not gitdir_file.is_file() or not head_file.is_file():
            return None
        try:
            raw_gitdir = gitdir_file.read_text(encoding="utf-8", errors="strict").strip()
        except (OSError, UnicodeError):
            return None
        if not raw_gitdir or "\n" in raw_gitdir:
            return None
        wt_git = Path(raw_gitdir)
        wt_git = wt_git.resolve() if wt_git.is_absolute() else (entry / wt_git).resolve()
        if wt_git.name != ".git":
            return None
        wt_ref, wt_sha = _read_head_ref_or_sha(entry)
        if wt_ref is None and wt_sha is None:
            return None
        wt_branch = wt_ref[len("refs/heads/"):] if wt_ref and wt_ref.startswith("refs/heads/") else ""
        result[str(wt_git.parent.resolve())] = wt_branch
    return result


def worktree_paths(*, repo: ctx.RepoContext) -> dict[str, str]:
    """`git worktree list --porcelain` → {绝对路径: 分支名}。

    键统一为 Path.resolve() 后的字符串，与所有调用方 str(path) 比较对齐。
    git 输出正斜杠路径，Path.resolve() 在 Windows 给反斜杠——规范化消除差异。
    git 失败时抛 TaskDataError（fail-closed）：空 dict 会让 discard/remove_worktree
    误报「已清理」。
    """
    dirs = _standard_git_dirs(repo.root)
    if dirs is not None:
        fast = _worktree_paths_fast(dirs[1])
        if fast is not None:
            return fast
    result, current = {}, None
    r = _git(["worktree", "list", "--porcelain"], repo=repo)
    if r.returncode != 0:
        raise ctx.TaskDataError(f"git worktree list 失败：{r.stderr.strip()}")
    for line in r.stdout.splitlines():
        if line.startswith("worktree "):
            raw = line[len("worktree "):].strip()
            current = str(Path(raw).resolve()) if raw else None
            if current:
                result[current] = ""
        elif line.startswith("branch ") and current:
            result[current] = line[len("branch "):].strip().removeprefix("refs/heads/")
    return result

def primary_worktree_path(*, repo: ctx.RepoContext) -> Path:
    """返回 Git 登记的主工作区；worktree list 第一项始终是主工作区。"""
    paths = worktree_paths(repo=repo)
    if not paths:
        sys.exit("无法读取 git worktree 列表")
    return Path(next(iter(paths))).resolve()

def in_primary_worktree(*, repo: ctx.RepoContext) -> bool:
    return repo.root.resolve() == primary_worktree_path(repo=repo)

def current_branch(*, repo: ctx.RepoContext) -> str:
    dirs = _standard_git_dirs(repo.root)
    if dirs is not None:
        head_ref, head_sha = _read_head_ref_or_sha(dirs[0])
        if head_ref and head_ref.startswith("refs/heads/"):
            return head_ref[len("refs/heads/"):]
        if head_sha is not None:
            return "HEAD"
    r = _git(["rev-parse", "--abbrev-ref", "HEAD"], repo=repo)
    return r.stdout.strip() if r.returncode == 0 else ""

def require_primary_worktree(*, repo: ctx.RepoContext) -> None:
    if not in_primary_worktree(repo=repo):
        sys.exit("此命令只能在主工作区执行；请 cd 回主仓")
    base = default_branch(repo=repo)
    branch = current_branch(repo=repo)
    if branch != base:
        sys.exit(f"此命令只能在主干 {base!r} 执行（当前 {branch!r}）")

def require_primary_or_task_worktree(*, repo: ctx.RepoContext) -> None:
    """允许主仓默认分支或已登记的 task worktree（供 add --draft 旁支建单）。"""
    if in_primary_worktree(repo=repo):
        require_primary_worktree(repo=repo)
        return
    branch = current_branch(repo=repo)
    registered = worktree_paths(repo=repo).get(str(repo.root.resolve()))
    match = re.match(rf"^(t{ctx.CANONICAL_4DIGIT_RE})_", branch or "")
    if (
        registered
        and registered == branch
        and match
        and repo.root.resolve() == (repo.primary_root / repo.worktree_rel(match.group(1))).resolve()
    ):
        return
    require_primary_worktree(repo=repo)

def task_worktree_path(fm: dict, *, repo: ctx.RepoContext) -> Path:
    return (repo.primary_root / repo.effective_worktree(fm)).resolve()

def in_own_task_worktree(fm: dict, *, repo: ctx.RepoContext) -> bool:
    expected = task_worktree_path(fm, repo=repo)
    return (
        repo.root.resolve() == expected
        and str(expected) in worktree_paths(repo=repo)
        and current_branch(repo=repo) == fm.get("branch", "")
    )

def require_own_task_worktree(fm: dict, *, repo: ctx.RepoContext) -> None:
    if not in_own_task_worktree(fm, repo=repo):
        sys.exit(
            f"{fm['tid']} 必须在自身 worktree {repo.effective_worktree(fm)} 的分支 "
            f"{fm.get('branch')!r} 执行"
        )


def is_ancestor(
    maybe_ancestor: str, descendant: str, *, repo: ctx.RepoContext,
) -> bool:
    """严格判定 maybe_ancestor 是否为 descendant 的祖先（0->True, 1->False, 其余->TaskDataError）。"""
    if maybe_ancestor and _HEX_OID_RE.fullmatch(maybe_ancestor):
        if maybe_ancestor == descendant:
            return True
        if descendant == "HEAD" and _get_head(repo=repo) == maybe_ancestor:
            return True
    result = _git(["merge-base", "--is-ancestor", maybe_ancestor, descendant], repo=repo)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    error = result.stderr.strip() or f"退出码 {result.returncode}"
    raise ctx.TaskDataError(f"git merge-base 失败：{error}")

