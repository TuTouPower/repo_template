#!/usr/bin/env python3
"""md_format.py - 模板仓/消费仓统一的 Markdown 格式化入口（md_kx 包装）。

选文件、黑名单、缺二进制在仓库内解决，不依赖 md_kx 的 exclude（该能力由 md_kx
自身工具环境决定）。风格只读 `.md_kx.toml`，本脚本不重复传 `--table-mode`。

用法：
  python3 .repo_template/scripts/md_format.py PATH...      # 点名路径（须在仓库内）
  python3 .repo_template/scripts/md_format.py --changed    # 相对 HEAD 的改动 + staged + 未跟踪 .md
  python3 .repo_template/scripts/md_format.py --all        # 全部已跟踪非黑名单 .md
  python3 .repo_template/scripts/md_format.py --check      # 只检查不写入，格式漂移非 0

库函数 format_paths() 与 CLI 统一在缺二进制或执行失败时抛出 MdFormatError（硬失败，无静默降级）。
"""

from _runtime import require_python, run

require_python()

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

from repo_persistence.context import FenceState, RepoContext
from repo_persistence.markdown import DocumentWriteError, atomic_write_text
from repo_persistence.git_runner import controlled_git_env

# 黑名单：不格式化的已跟踪历史证据目录与草稿目录（方案 B）。判定按路径段 casefold 比较，
# macOS/NTFS 大小写不敏感文件系统上 Docs/ARCHIVE 等变体不得绕过。
BLACKLIST_PREFIXES = (
    "docs/archive/",
    ".scratch/",
    "factory_docs/archive/",
    "factory_docs/reviews/",
    "factory_docs/reflections/",
    "factory_docs/audits/",
)


class MdFormatError(Exception):
    """格式化失败。"""


_BQ_PREFIX_RE = re.compile(r"^[ \t]*(?:>[ \t]?)+")
_SEP_CELL_RE = re.compile(r"^:?-{1,}:?$")
_WS_RUN_RE = re.compile(r"\s+")


def _strip_blockquote(line: str) -> tuple[int, str]:
    """剥离行首可选引用前缀 `>`，返回 (引用层级深度, 剩余正文)。"""
    match = _BQ_PREFIX_RE.match(line)
    if not match:
        return 0, line
    prefix = match.group(0)
    return prefix.count(">"), line[len(prefix):]


def _is_table_separator(line: str) -> bool:
    """判定是否为 GFM 表格分隔线（支持单列、对称/非对称首尾 `|` 与引用块内表格）。"""
    _depth, rest = _strip_blockquote(line)
    core = rest.strip()
    if "|" not in core:
        return False
    if core.startswith("|"):
        core = core[1:]
    if core.endswith("|"):
        core = core[:-1]
    cells = core.split("|")
    return bool(cells) and all(_SEP_CELL_RE.fullmatch(cell.strip()) for cell in cells)


def _is_table_candidate_line(line: str, *, expected_depth: int | None = None) -> bool:
    depth, rest = _strip_blockquote(line)
    if expected_depth is not None and depth != expected_depth:
        return False
    return "|" in rest.strip()


def _code_mask_with_blockquotes(lines: list[str]) -> list[bool]:
    """统一解析顶层与引用块 `>` 内部的围栏代码块，避免引用块内 Markdown 代码示例被误判为表格（#22）。"""
    fences_by_depth: dict[int, FenceState] = {}
    in_code: list[bool] = []
    for line in lines:
        depth, rest = _strip_blockquote(line)
        # 引用深度回退时关闭更深层级的围栏上下文
        for deeper in [d for d in fences_by_depth if d > depth]:
            del fences_by_depth[deeper]
        state = fences_by_depth.setdefault(depth, FenceState())
        inside_here = state.feed(rest)
        inside_outer = any(
            fences_by_depth[d].marker is not None for d in fences_by_depth if d < depth
        )
        in_code.append(inside_here or inside_outer)
    return in_code


def _table_groups(lines: list[str]) -> list[list[int]]:
    """识别非围栏代码块内的所有 Markdown 表格，按表格分组返回行索引列表。"""
    in_code = _code_mask_with_blockquotes(lines)
    groups: list[list[int]] = []
    i = 0
    total = len(lines)
    while i < total:
        if not in_code[i] and i + 1 < total and not in_code[i + 1]:
            depth_i, _ = _strip_blockquote(lines[i])
            depth_next, _ = _strip_blockquote(lines[i + 1])
            if (
                depth_i == depth_next
                and _is_table_candidate_line(lines[i], expected_depth=depth_i)
                and _is_table_separator(lines[i + 1])
            ):
                group = [i, i + 1]
                j = i + 2
                while (
                    j < total
                    and not in_code[j]
                    and _is_table_candidate_line(lines[j], expected_depth=depth_i)
                ):
                    group.append(j)
                    j += 1
                groups.append(group)
                i = j
                continue
        i += 1
    return groups


def _table_line_indices(lines: list[str]) -> set[int]:
    """识别非围栏代码块内的 Markdown 表格行索引集合。"""
    return {idx for group in _table_groups(lines) for idx in group}


def _find_exact_closing_ticks(line: str, start: int, tick_len: int) -> int:
    """按 CommonMark 规则查找恰好连续 `tick_len` 个反引号的闭合位置（不匹配更长反引号串）。"""
    n = len(line)
    pos = start
    while pos < n:
        if line[pos] != "`":
            pos += 1
            continue
        run_start = pos
        while pos < n and line[pos] == "`":
            pos += 1
        if pos - run_start == tick_len:
            return run_start
    return -1


def _escape_inline_code_pipes_in_line(line: str) -> str:
    """将 Markdown 表格行内反引号代码跨度中的未转义竖线 `|` 转义为 `\\|`，防 md_kx 误拆列丢内容。

    严格遵循 CommonMark 反引号词法：
    - 代码跨度外，奇数个前导反斜杠转义紧邻反引号（不开启代码跨度）；
    - 开启长度为 k 的反引号串，只与恰好长度为 k 的闭合反引号串配对；
    - 未闭合的反引号串按字面保留，继续扫描后续内容。
    """
    out: list[str] = []
    i = 0
    n = len(line)
    bs_run = 0
    while i < n:
        ch = line[i]
        if ch == "\\":
            bs_run += 1
            out.append(ch)
            i += 1
            continue
        if ch != "`":
            bs_run = 0
            out.append(ch)
            i += 1
            continue
        if bs_run % 2 == 1:
            # 转义反引号：不开启代码跨度
            bs_run = 0
            out.append(ch)
            i += 1
            continue
        bs_run = 0
        tick_start = i
        while i < n and line[i] == "`":
            i += 1
        tick_len = i - tick_start
        delim = "`" * tick_len
        close_idx = _find_exact_closing_ticks(line, i, tick_len)
        if close_idx == -1:
            out.append(delim)
            continue
        code_body = line[i:close_idx]
        escaped_chars: list[str] = []
        inner_bs = 0
        for inner_ch in code_body:
            if inner_ch == "\\":
                inner_bs += 1
                escaped_chars.append(inner_ch)
            elif inner_ch == "|":
                if inner_bs % 2 == 0:
                    escaped_chars.append("\\|")
                else:
                    escaped_chars.append("|")
                inner_bs = 0
            else:
                inner_bs = 0
                escaped_chars.append(inner_ch)
        out.append(delim)
        out.append("".join(escaped_chars))
        out.append(delim)
        i = close_idx + tick_len
    return "".join(out)


def _split_table_row_cells(line: str) -> list[str]:
    """将归一化后的表格行按未转义 `|` 拆分为结构化单元格列表（保留空单元格与字面 `|`）。"""
    _depth, rest = _strip_blockquote(line)
    normalized = _escape_inline_code_pipes_in_line(rest.strip())
    parts: list[str] = []
    buf: list[str] = []
    bs_run = 0
    for ch in normalized:
        if ch == "\\":
            bs_run += 1
            buf.append(ch)
        elif ch == "|":
            if bs_run % 2 == 0:
                parts.append("".join(buf))
                buf = []
            else:
                # 还原转义管道 `\|` 为字面 `|`（去除该次转义反斜杠）
                buf.pop()
                buf.append("|")
            bs_run = 0
        else:
            bs_run = 0
            buf.append(ch)
    parts.append("".join(buf))
    if parts and parts[0].strip() == "":
        parts = parts[1:]
    if parts and parts[-1].strip() == "":
        parts = parts[:-1]
    return [_WS_RUN_RE.sub(" ", cell.strip()) for cell in parts]


def _extract_table_structure(lines: list[str]) -> list[list[list[str]]]:
    """提取全文表格的结构化网格：tables -> rows（不含分隔线）-> cells。"""
    tables: list[list[list[str]]] = []
    for group in _table_groups(lines):
        rows: list[list[str]] = []
        for idx in group:
            if _is_table_separator(lines[idx]):
                continue
            rows.append(_split_table_row_cells(lines[idx]))
        tables.append(rows)
    return tables


def _normalize_table_inline_pipes(text: str) -> str:
    lines = text.splitlines(keepends=True)
    raw_lines = [ln.rstrip("\r\n") for ln in lines]
    table_idxs = _table_line_indices(raw_lines)
    if not table_idxs:
        return text
    changed = False
    for idx in table_idxs:
        raw = raw_lines[idx]
        if "`" not in raw or "|" not in raw:
            continue
        ending = lines[idx][len(raw):]
        fixed = _escape_inline_code_pipes_in_line(raw)
        if fixed != raw:
            lines[idx] = fixed + ending
            changed = True
    return "".join(lines) if changed else text


def _decode_link_destination(destination: str) -> str:
    """解码内联链接目标中的百分号编码；非法编码保持原样。"""
    try:
        return unquote(destination, encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        return destination


def _find_code_span_end(cell: str, start: int, tick_len: int) -> int:
    """在单元格内查找与起始反引号串等长的闭合位置，找不到返回 -1。"""
    pos = start
    n = len(cell)
    while pos < n:
        if cell[pos] != "`":
            pos += 1
            continue
        run_start = pos
        while pos < n and cell[pos] == "`":
            pos += 1
        if pos - run_start == tick_len:
            return run_start
    return -1


def _parse_inline_link_destination(cell: str, open_paren: int) -> tuple[int, int, int] | None:
    """解析 `(` 后的内联链接目标，返回 (目标起, 目标止, 链接闭合 `)` 下标)；非法返回 None。"""
    n = len(cell)
    pos = open_paren + 1
    while pos < n and cell[pos] in " \t":
        pos += 1
    if pos >= n:
        return None
    if cell[pos] == "<":
        dest_start = pos + 1
        pos = dest_start
        while pos < n and cell[pos] != ">":
            if cell[pos] == "\\" and pos + 1 < n:
                pos += 2
                continue
            if cell[pos] == "\n":
                return None
            pos += 1
        if pos >= n:
            return None
        dest_end = pos
        pos += 1
    else:
        dest_start = pos
        depth = 0
        while pos < n:
            ch = cell[pos]
            if ch == "\\" and pos + 1 < n:
                pos += 2
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    break
                depth -= 1
            elif ch in " \t" and depth == 0:
                break
            pos += 1
        dest_end = pos
    # 跳过目标后的空白，确认直到闭合 `)` 之间只有可选的链接标题
    while pos < n and cell[pos] in " \t":
        pos += 1
    quote: str | None = None
    while pos < n:
        ch = cell[pos]
        if ch == "\\" and pos + 1 < n:
            pos += 2
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            pos += 1
            continue
        if ch in "\"'":
            quote = ch
            pos += 1
            continue
        if ch == "(":
            depth = 1
            pos += 1
            while pos < n and depth:
                if cell[pos] == "\\" and pos + 1 < n:
                    pos += 2
                    continue
                if cell[pos] == "(":
                    depth += 1
                elif cell[pos] == ")":
                    depth -= 1
                pos += 1
            continue
        if ch == ")":
            return dest_start, dest_end, pos
        pos += 1
    return None


def _normalize_link_destinations(cell: str) -> str:
    """仅解码单元格内联链接目标中的等价百分号编码，用于无损比较，不改写写入内容。"""
    out: list[str] = []
    i = 0
    n = len(cell)
    while i < n:
        ch = cell[i]
        if ch == "\\" and i + 1 < n:
            out.append(cell[i:i + 2])
            i += 2
            continue
        if ch == "`":
            tick_start = i
            while i < n and cell[i] == "`":
                i += 1
            tick_len = i - tick_start
            close_idx = _find_code_span_end(cell, i, tick_len)
            if close_idx == -1:
                out.append(cell[tick_start:i])
                continue
            end = close_idx + tick_len
            out.append(cell[tick_start:end])
            i = end
            continue
        if ch == "]" and i + 1 < n and cell[i + 1] == "(":
            parsed = _parse_inline_link_destination(cell, i + 1)
            if parsed is None:
                out.append(ch)
                i += 1
                continue
            dest_start, dest_end, close_paren = parsed
            destination = cell[dest_start:dest_end]
            out.append(cell[i:dest_start])
            out.append(_decode_link_destination(destination))
            out.append(cell[dest_end:close_paren + 1])
            i = close_paren + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _normalize_tables_for_compare(tables: list[list[list[str]]]) -> list[list[list[str]]]:
    return [
        [[_normalize_link_destinations(cell) for cell in row] for row in table]
        for table in tables
    ]


def _assert_table_lossless(before_text: str, after_text: str, *, label: str) -> None:
    """按表格/行/单元格粒度校验格式化前后内容无损（保留空单元格边界与字面 `|`）。

    比较时忽略链接目标中等价 URL 百分号编码差异（如中文锚点被 md_kx 编码）。
    """
    before_tables = _extract_table_structure(before_text.splitlines())
    if not before_tables:
        return
    after_tables = _extract_table_structure(after_text.splitlines())
    before_cmp = _normalize_tables_for_compare(before_tables)
    after_cmp = _normalize_tables_for_compare(after_tables)
    if before_cmp != after_cmp:
        detail = (
            f"表格数变化（原 {len(before_cmp)} → 现 {len(after_cmp)}）"
            if len(before_cmp) != len(after_cmp)
            else "单元格结构或内容不一致"
        )
        for t_idx, (bt, at) in enumerate(zip(before_cmp, after_cmp), 1):
            if bt == at:
                continue
            if len(bt) != len(at):
                detail = f"第 {t_idx} 个表格行数变化（原 {len(bt)} → 现 {len(at)}）"
                break
            raw_before = before_tables[t_idx - 1]
            raw_after = after_tables[t_idx - 1]
            for r_idx, (br, ar) in enumerate(zip(bt, at), 1):
                if br != ar:
                    detail = (
                        f"第 {t_idx} 个表格第 {r_idx} 行受损"
                        f"（原 {raw_before[r_idx - 1]!r} → 现 {raw_after[r_idx - 1]!r}）"
                    )
                    break
            break
        raise MdFormatError(
            f"md_kx 格式化导致 {label} 表格内容受损（{detail}）；已拒绝写入"
        )


def find_md_kx() -> str | None:
    """找 PATH 上的 md_kx。CLI 找不到时硬失败由调用方处理。"""
    return shutil.which("md_kx")


def _rel(path: Path, *, repo: RepoContext) -> str:
    return path.relative_to(repo.root).as_posix()


def _canonical_rel(rel: str, *, repo: RepoContext) -> str:
    """把任意输入路径 resolve 成仓库根相对路径；越界或解析失败直接拒绝。

    黑名单判定必须基于规范相对路径：`./docs/archive/x.md`、
    `docs/pending/../archive/x.md` 与绝对路径都不得绕过 archive 黑名单。
    """
    root = repo.root.resolve()
    try:
        absolute = (root / rel).resolve()
    except OSError as e:
        raise MdFormatError(f"无法解析路径 {rel}：{e}") from e
    if not absolute.is_relative_to(root):
        raise MdFormatError(f"路径 {rel} 越过仓库边界，拒绝格式化")
    return absolute.relative_to(root).as_posix()


def _is_blacklisted(rel: str, *, repo: RepoContext) -> bool:
    canon = _canonical_rel(rel, repo=repo)
    folded = "/".join(segment.casefold() for segment in canon.split("/")) + "/"
    return any(folded.startswith(prefix) for prefix in BLACKLIST_PREFIXES)


def _is_staging_tmp(rel: str) -> bool:
    """_id_scan 崩溃残留的 .tmp_* staging 永不纳入格式化集合。"""
    return any(part.startswith(".tmp_") for part in Path(rel).parts)


def _git(*args: str, repo: RepoContext) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(repo.root), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30,
            env=controlled_git_env(),
        )
    except subprocess.TimeoutExpired as error:
        raise MdFormatError(f"git {' '.join(args)} 超时（30s）") from error
    except FileNotFoundError as error:
        raise MdFormatError("git 不可用") from error
    except OSError as error:
        raise MdFormatError(f"git 执行失败（{' '.join(args)}）：{error}") from error


def collect_all(*, repo: RepoContext) -> list[str]:
    """全部已跟踪非黑名单 .md。"""
    result = _git("ls-files", "-z", "--", "*.md", repo=repo)
    if result.returncode != 0:
        raise MdFormatError(f"git ls-files 失败：{result.stderr.strip()}")
    return [
        rel for rel in result.stdout.split("\0")
        if rel and not _is_staging_tmp(rel) and not _is_blacklisted(rel, repo=repo)
    ]


def collect_changed(*, repo: RepoContext) -> list[str]:
    """相对 HEAD 的已跟踪改动 + staged + 未跟踪 .md（扣黑名单与 .scratch/）。"""
    rels: set[str] = set()
    result = _git("diff", "--name-only", "-z", "HEAD", "--", "*.md", repo=repo)
    if result.returncode != 0:
        raise MdFormatError(f"git diff 失败：{result.stderr.strip()}")
    rels.update(rel for rel in result.stdout.split("\0") if rel)
    result = _git("diff", "--cached", "--name-only", "-z", "--", "*.md", repo=repo)
    if result.returncode != 0:
        raise MdFormatError(f"git diff --cached 失败：{result.stderr.strip()}")
    rels.update(rel for rel in result.stdout.split("\0") if rel)
    result = _git("ls-files", "--others", "--exclude-standard", "-z", "--", "*.md", repo=repo)
    if result.returncode != 0:
        raise MdFormatError(f"git ls-files --others 失败：{result.stderr.strip()}")
    rels.update(rel for rel in result.stdout.split("\0") if rel)
    return [rel for rel in sorted(rels) if not _is_staging_tmp(rel) and not _is_blacklisted(rel, repo=repo)]


def _restore_snapshots(snapshots: dict[Path, bytes]) -> tuple[int, list[tuple[Path, str]]]:
    """把快照路径恢复为原内容；返回 (实际恢复数, 恢复失败路径与原因)。

    不允许静默跳过单个恢复失败：调用方必须把全部失败路径列入 MdFormatError，
    否则「已回滚」文案会掩盖未恢复文件。
    """
    restored = 0
    failures: list[tuple[Path, str]] = []
    for path, data in snapshots.items():
        try:
            if path.is_symlink():
                failures.append((path, "路径是软链，拒绝经软链回滚"))
                continue
            if not path.is_file():
                failures.append((path, "文件缺失或已被替换为非普通文件"))
                continue
            if path.read_bytes() != data:
                atomic_write_text(path, data.decode("utf-8"))
                restored += 1
        except (OSError, UnicodeError, DocumentWriteError) as error:
            failures.append((path, str(error)))
    return restored, failures


def format_paths(rel_paths: list[str], *, repo: RepoContext, check: bool = False) -> list[str]:
    """对指定相对路径跑 md_kx；返回变更/漂移的文件列表。

    check=True 时判断漂移（md_kx --check 对漂移文件 exit 1）不写入。
    非 check 路径中途失败时回滚本次已写入的格式化，不留「已格式化未暂存」残留。
    md_kx 缺失或非漂移类失败抛 MdFormatError（CLI 语义）。
    """
    # 先统一规范相对路径（含 resolve 与越界检查），再判定黑名单：
    # ./、../、绝对路径都无法绕过 archive 黑名单。
    rels = [_canonical_rel(rel, repo=repo) for rel in rel_paths]
    # 黑名单先于缺二进制：拒绝归档路径不依赖本机是否安装 md_kx。
    for rel in rels:
        if _is_blacklisted(rel, repo=repo):
            raise MdFormatError(f"{rel} 在黑名单，拒绝格式化")
    executable = find_md_kx()
    if not executable:
        raise MdFormatError(
            "找不到 md_kx（项目约定的 Markdown 格式化器，来源 "
            "https://github.com/TuTouPower/md_kx，PyPI 发行名 md-kx；"
            "一般已全局安装：uv tool install md-kx）；未装或不在 PATH 时用 "
            "`uv tool install md-kx` 安装，或把已装的 md_kx 加入 PATH。"
        )

    snapshots: dict[Path, bytes] = {}
    if not check:
        for rel in rels:
            path = repo.root / rel
            if path.is_file():
                try:
                    raw = path.read_bytes()
                    raw.decode("utf-8")
                except (OSError, UnicodeError) as error:
                    raise MdFormatError(f"无法以 UTF-8 读取 {rel}：{error}") from error
                snapshots[path] = raw
    changed: list[str] = []
    try:
        for rel in rels:
            path = repo.root / rel
            if not path.is_file():
                continue
            if check:
                before_text = path.read_text(encoding="utf-8")
                if _normalize_table_inline_pipes(before_text) != before_text:
                    changed.append(rel)
                    continue
                result = subprocess.run(
                    [executable, "--check", str(path)], capture_output=True,
                    text=True, encoding="utf-8", errors="replace", timeout=30,
                )
                if result.returncode == 1:
                    changed.append(rel)
                elif result.returncode != 0:
                    raise MdFormatError(
                        f"md_kx --check 失败（{rel}）：{result.stderr.strip()}"
                    )
                continue
            before = snapshots[path]
            before_text = before.decode("utf-8")
            normalized = _normalize_table_inline_pipes(before_text)
            if normalized != before_text:
                atomic_write_text(path, normalized)
            result = subprocess.run(
                [executable, str(path)], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
            )
            if result.returncode != 0:
                raise MdFormatError(f"md_kx 失败（{rel}）：{result.stderr.strip()}")
            after = path.read_bytes()
            _assert_table_lossless(before_text, after.decode("utf-8"), label=rel)
            if before != after:
                changed.append(rel)
    except (MdFormatError, OSError, UnicodeError, subprocess.SubprocessError) as error:
        restored, failures = _restore_snapshots(snapshots)
        if failures:
            details = "；".join(
                f"{_rel(path, repo=repo)}: {reason}" for path, reason in failures
            )
            raise MdFormatError(
                f"{error}；成功回滚 {restored}/{len(snapshots)} 条，未恢复：{details}"
            ) from error
        suffix = f"；已回滚本次已格式化的 {restored} 个文件" if restored else ""
        raise MdFormatError(f"{error}{suffix}") from error
    return changed


def format_file(path: Path) -> None:
    """格式化单个文件（含尚未入库的临时文件）；缺失或失败抛 MdFormatError。

    用于条目创建事务：调用方在临时路径上格式化成功后才原子发布正式条目。
    生产路径不因测试环境缺依赖而降级。
    """
    executable = find_md_kx()
    if not executable:
        raise MdFormatError(
            "找不到 md_kx（项目约定的 Markdown 格式化器，来源 "
            "https://github.com/TuTouPower/md_kx，PyPI 发行名 md-kx；"
            "一般已全局安装：uv tool install md-kx）"
        )
    try:
        before_bytes = path.read_bytes()
        before_text = before_bytes.decode("utf-8")
    except (OSError, UnicodeError) as error:
        raise MdFormatError(f"无法以 UTF-8 读取 {path.name}：{error}") from error
    normalized = _normalize_table_inline_pipes(before_text)
    if normalized != before_text:
        atomic_write_text(path, normalized)
    try:
        result = subprocess.run(
            [executable, str(path)], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )
        if result.returncode != 0:
            raise MdFormatError(f"md_kx 失败（{path.name}）：{result.stderr.strip()}")
        after_text = path.read_text(encoding="utf-8")
        _assert_table_lossless(before_text, after_text, label=path.name)
    except (MdFormatError, OSError, UnicodeError, subprocess.SubprocessError) as error:
        atomic_write_text(path, before_text)
        if isinstance(error, MdFormatError):
            raise
        raise MdFormatError(f"md_kx 执行或结果校验失败（{path.name}）：{error}") from error


def main(argv: list[str] | None = None, *, repo: RepoContext | None = None) -> None:
    parser = argparse.ArgumentParser(description="md_kx 包装：Markdown 统一格式化")
    parser.add_argument("--root", type=Path, help="目标仓库根（默认脚本所在仓库）")
    parser.add_argument("paths", nargs="*", help="点名相对路径")
    parser.add_argument("--changed", action="store_true", help="相对 HEAD 的改动 + staged + 未跟踪 .md")
    parser.add_argument("--all", action="store_true", help="全部已跟踪非黑名单 .md")
    parser.add_argument("--check", action="store_true", help="只检查不写入，漂移非 0")
    args = parser.parse_args(argv)
    repo = repo if repo is not None else (RepoContext.for_root(args.root) if args.root else RepoContext.from_code_location(__file__))

    try:
        if args.changed and args.all:
            raise MdFormatError("--changed 与 --all 互斥")
        if args.paths:
            rels = args.paths
        elif args.changed:
            rels = collect_changed(repo=repo)
        elif args.all or args.check:
            # --check 独立调用隐含检查全部非黑名单 md（方案 B 用法）
            rels = collect_all(repo=repo)
        else:
            parser.print_help()
            return
        changed = format_paths(rels, check=args.check, repo=repo)
    except MdFormatError as error:
        print(f"错误: {error}", file=sys.stderr)
        sys.exit(1)

    if args.check:
        if changed:
            print(f"格式漂移：{', '.join(changed)}", file=sys.stderr)
            sys.exit(1)
        print("格式一致")
        return
    if changed:
        print("已格式化：\n" + "\n".join(changed))
    else:
        print("无改动")


if __name__ == "__main__":
    run(main)
