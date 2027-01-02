"""Canonical documents implementation for the task toolchain."""

import os
import re
import secrets
import tempfile
from pathlib import Path

from repo_domain.errors import DocumentWriteError

import repo_persistence.context as ctx


def _quote(value: str) -> str:
    """YAML 双引号标量：转义反斜杠、双引号与换行符。"""
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'

def _unquote(value: str) -> str:
    """还原 _quote 的转义；未加引号的值原样返回。"""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("\"", "'"):
        inner = value[1:-1]
        if value[0] == "'":
            return inner
        out, i = [], 0
        while i < len(inner):
            if inner[i] == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt == "n":
                    out.append("\n")
                elif nxt == "r":
                    out.append("\r")
                elif nxt == "t":
                    out.append("\t")
                elif nxt == "\\":
                    out.append("\\")
                elif nxt == '"':
                    out.append('"')
                else:
                    out.append(nxt)
                i += 2
            else:
                out.append(inner[i])
                i += 1
        return "".join(out)
    return value

def _clean_line(line: str) -> str:
    return line[:-1] if line.endswith("\r") else line


def parse_front_matter_text(text: str, *, source: str) -> tuple[dict, str]:
    """从文本返回 (front matter dict, 正文)。

    格式漂移 fail-closed：首尾围栏必须是独占一行的 ``---``；区内非空、非注释行
    必须含冒号；重复键报错。错误均带 ``文件:行号``，避免依赖边等字段静默丢失。
    """
    lines = text.split("\n")
    if not lines or _clean_line(lines[0]) != "---":
        raise ctx.TaskDataError(
            f"{source}:1: 必须以独占一行的 YAML front matter (---) 开头"
        )
    end = None
    for index in range(1, len(lines)):
        line = _clean_line(lines[index])
        if line == "---":
            end = index
            break
        if line.startswith("---"):
            raise ctx.TaskDataError(
                f"{source}:{index + 1}: front matter 结束围栏必须是独占一行的 ---"
                f"（当前 {line!r}）"
            )
    if end is None:
        raise ctx.TaskDataError(f"{source}: front matter 未闭合（缺结束的 ---）")

    fm = {}
    first_seen: dict[str, int] = {}
    for index in range(1, end):
        raw = _clean_line(lines[index])
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ctx.TaskDataError(
                f"{source}:{index + 1}: 无法解析 front matter 行（缺冒号）：{line!r}"
            )
        key, _, val = line.partition(":")
        key = key.strip()
        if not key:
            raise ctx.TaskDataError(f"{source}:{index + 1}: front matter 键为空")
        if key in fm:
            raise ctx.TaskDataError(
                f"{source}:{index + 1}: front matter 重复键 {key!r}"
                f"（首次见第 {first_seen[key]} 行）"
            )
        val = val.strip()
        # 未加引号的值剥掉行内注释（# 前须有空格），防照搬文档示例后值被污染
        if val and val[0] not in ("\"", "'"):
            val = val.split(" #", 1)[0].rstrip()
        fm[key] = _unquote(val)
        first_seen[key] = index + 1
    body = "\n".join(lines[end + 1:]).lstrip("\n")
    return fm, body

def parse_front_matter(
    path: Path, *, repo: ctx.RepoContext | None = None,
) -> tuple[dict, str]:
    """返回 (front matter dict, 正文)。缺失或不合法抛 ctx.TaskDataError。

    本模块是唯一真相源；render_review_prompts.py / repo_services.review_service 直接
    委托本实现，各自只在 CLI 边界转换错误语义。
    """
    source = repo.rel(path) if repo is not None else path.as_posix()
    return parse_front_matter_text(path.read_text(encoding="utf-8"), source=source)

def dump_front_matter(fm: dict) -> str:
    """所有值一律双引号包裹并转义，避免特殊字符破坏 YAML。"""
    keys = list(ctx.FRONT_MATTER_KEYS) + [k for k in fm if k not in ctx.FRONT_MATTER_KEYS]
    lines = ["---"]
    lines += [f"{key}: {_quote(fm[key])}" for key in keys if key in fm]
    lines.append("---")
    return "\n".join(lines) + "\n"

def _reject_symlink_write_target(path: Path, *, caller: str) -> None:
    """拒绝经软链写入：目标自身是软链，或任一现存父目录是软链（会逸出预期落点）。

    绝对路径跳过根下一级系统链接（如 macOS 的 /var、/tmp），其余层级全查；
    相对路径全查。父链不存在的层级不可能是软链，由后续 mkdir 创建。
    """
    if path.is_symlink():
        raise DocumentWriteError(f"{caller} does not support writing to symlink: {path}")
    for parent in path.parents:
        if parent.is_symlink() and not (
            path.is_absolute() and len(parent.parts) <= 2
        ):
            raise DocumentWriteError(
                f"{caller} does not support writing through parent symlink: {parent} (target {path})"
            )


def _create_temporary_file(path: Path, *, encoding: str = "utf-8"):
    prefix = f".{path.name}."
    suffix = ".tmp"
    for _ in range(100):
        candidate = path.parent / f"{prefix}{secrets.token_hex(8)}{suffix}"
        try:
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
            f = open(fd, mode="w", encoding=encoding, newline="\n")
            return f, candidate
        except FileExistsError:
            continue
    raise OSError(f"Failed to create unique temporary file for {path}")


def atomic_write_text(path: Path | str, content: str, *, encoding: str = "utf-8") -> None:
    """tmp 文件 + fsync + os.replace 原子写，保证两级语义。

    - 防半写：进程中断、并发写、读者不会看到截断或混合内容。
    - 不保证掉电后 rename 已持久：未 fsync 父目录，ext4 等文件系统在掉电后
      可能回退为旧版本或丢失新建文件。需要该保证时由调用方另行处理。

    使用同目录唯一临时文件，防止并发写入相互覆盖；保留已有目标权限或应用系统 umask，
    写完后 os.replace 原子替换。不支持向软链路径写入。
    """
    path = Path(path)
    _reject_symlink_write_target(path, caller="atomic_write_text")

    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = (path.stat().st_mode & 0o7777) if path.exists() else None

    temporary_file, temporary = _create_temporary_file(path, encoding=encoding)
    try:
        with temporary_file:
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        if existing_mode is not None:
            try:
                os.chmod(temporary, existing_mode)
            except OSError:
                pass
        os.replace(temporary, path)
    except BaseException as write_error:
        try:
            temporary.unlink(missing_ok=True)
        except OSError as cleanup_error:
            error = DocumentWriteError(
                f"写入失败（{write_error}）且临时文件清理失败：{temporary}；请人工删除后重试"
            )
            error.leftover = str(temporary)
            raise error from cleanup_error
        raise


def write_front_matter(path: Path, fm: dict, body: str) -> None:
    text = dump_front_matter(fm) + "\n" + body
    atomic_write_text(path, text)

def write_front_matter_many(files: list[tuple[Path, dict, str]]) -> None:
    """批量写 front matter：先全部写唯一 .tmp，再逐个 os.replace；任一步失败回滚已替换文件。

    单个 write_front_matter 已原子，但多个文件顺序写中途崩溃仍可能只更新一部分；
    本函数在替换前快照原文件内容与权限，若中途发生异常则尽力回滚已替换文件并清理所有 .tmp（RT-008）。
    """
    staged: list[tuple[Path, Path, int | None, bytes | None]] = []
    replaced: list[tuple[Path, bytes | None, int | None]] = []

    for path, _fm, _body in files:
        _reject_symlink_write_target(Path(path), caller="write_front_matter_many")

    try:
        for path, fm, body in files:
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            existing_mode = (path.stat().st_mode & 0o7777) if path.exists() else None
            original_bytes = path.read_bytes() if path.exists() else None
            temporary_file, temporary = _create_temporary_file(path, encoding="utf-8")
            # 在写入前登记清理对象，防止写入/fsync 异常导致临时文件残留（P3）
            staged.append((path, temporary, existing_mode, original_bytes))
            with temporary_file:
                temporary_file.write(dump_front_matter(fm) + "\n" + body)
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
        for path, temporary, existing_mode, original_bytes in staged:
            if existing_mode is not None:
                try:
                    os.chmod(temporary, existing_mode)
                except OSError:
                    pass
            os.replace(temporary, path)
            replaced.append((path, original_bytes, existing_mode))
    except BaseException as write_error:
        for _, temporary, _, _ in staged:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        rollback_failures: list[tuple[Path, str]] = []
        for path, original_bytes, existing_mode in reversed(replaced):
            try:
                if original_bytes is None:
                    path.unlink(missing_ok=True)
                else:
                    temp_file, temp_path = _create_temporary_file(path, encoding="utf-8")
                    try:
                        temp_file.close()
                        temp_path.write_bytes(original_bytes)
                        if existing_mode is not None:
                            try:
                                os.chmod(temp_path, existing_mode)
                            except OSError:
                                pass
                        os.replace(temp_path, path)
                    except BaseException:
                        try:
                            temp_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise
            except OSError as rb_error:
                rollback_failures.append((path, str(rb_error)))
        if rollback_failures:
            details = "；".join(f"{p}: {err}" for p, err in rollback_failures)
            error = DocumentWriteError(
                f"批量写入失败（{write_error}），且部分文件回滚失败（以下路径可能已被部分修改，请人工核对）：{details}"
            )
            error.rollback_failures = rollback_failures
            raise error from write_error
        raise

def tid_sort_key(tid: str) -> int:
    match = ctx.TID_RE.fullmatch(tid)
    if not match:
        raise ctx.TaskDataError(f"tid 非法：{tid!r}")
    return int(match.group(1))

def tid_sort_key_or_zero(tid: str) -> int:
    """排序键；非规范 tid 排 0，避免 tid_sort_key raise（plan 容错用）。"""
    return tid_sort_key(tid) if ctx.TID_RE.fullmatch(tid) else 0

def parse_tid_list(value: str, *, field: str, allow_empty: bool = True) -> list[str]:
    """解析 front matter/严格 CLI 使用的逗号分隔规范 tid。"""
    if value == "" and allow_empty:
        return []
    items = [item.strip() for item in value.split(",")]
    if not items or any(not item for item in items):
        raise ctx.TaskDataError(f"{field} 格式非法：{value!r}（须为逗号分隔 tid）")
    invalid = [item for item in items if not ctx.TID_RE.fullmatch(item)]
    if invalid:
        raise ctx.TaskDataError(f"{field} 含非法 tid：{', '.join(invalid)}")
    return sorted(set(items), key=tid_sort_key)

def dump_tid_list(tids) -> str:
    return ",".join(sorted(set(tids), key=tid_sort_key))

def validate_tid_references(
    tids: list[str],
    *,
    field: str,
    owner_tid: str,
    tasks_by_tid: dict[str, dict],
) -> None:
    if owner_tid in tids:
        raise ctx.TaskDataError(f"{field} 不可引用自身 {owner_tid}")
    missing = [tid for tid in tids if tid not in tasks_by_tid]
    if missing:
        raise ctx.TaskDataError(f"{field} 引用不存在 task：{', '.join(missing)}")

def parse_unverified_contracts(spec_text: str) -> dict[str, list[str]]:
    """分类「未知契约清单」直接列表项中的未核实标记。"""
    entries = []
    collecting = False
    fence_marker = None

    for line in spec_text.splitlines():
        if fence_marker is not None:
            fence = ctx.FENCE_CLOSE_RE.match(line)
            if (
                fence
                and fence.group(1)[0] == fence_marker[0]
                and len(fence.group(1)) >= fence_marker[1]
            ):
                fence_marker = None
            continue

        fence = ctx.FENCE_RE.match(line)
        if fence:
            fence_marker = (fence.group(1)[0], len(fence.group(1)))
            continue

        heading = ctx.H3_RE.fullmatch(line)
        if heading:
            if collecting:
                break
            collecting = heading.group(1).strip() == ctx.UNKNOWN_CONTRACT_HEADING
            continue

        if collecting:
            item = ctx.LIST_ITEM_RE.match(line)
            if item:
                entries.append(item.group(1).strip())

    classified = {"blocking": [], "spike": [], "ambiguous": []}
    for entry in entries:
        kinds = {marker.group(1) for marker in ctx.UNVERIFIED_RE.finditer(entry)}
        if "BLOCKING" in kinds:
            classified["blocking"].append(entry)
        if "SPIKE" in kinds:
            classified["spike"].append(entry)
        if None in kinds:
            classified["ambiguous"].append(entry)
    return classified

def unverified_contract_gate(
    spec_text: str,
    *,
    require_verified: bool = False,
    creation: bool = False,
) -> tuple[list[str], list[str]]:
    """返回未知契约的 (阻塞项, 警告项)。"""
    contracts = parse_unverified_contracts(spec_text)
    problems, warnings = [], []

    if contracts["ambiguous"]:
        problems.append(
            f"未知契约清单有 {len(contracts['ambiguous'])} 项裸 UNVERIFIED；"
            "须明确改为 UNVERIFIED-BLOCKING 或 UNVERIFIED-SPIKE"
        )
    if contracts["blocking"]:
        (warnings if creation and not require_verified else problems).append(
            f"未知契约清单有 {len(contracts['blocking'])} 项 UNVERIFIED-BLOCKING；"
            "须由用户或外部环境核实并改写结论"
        )
    if contracts["spike"]:
        message = (
            f"未知契约清单有 {len(contracts['spike'])} 项 UNVERIFIED-SPIKE；"
            "须完成实验并替换为验证结论"
        )
        if require_verified:
            problems.append(message)
        else:
            warnings.append(f"{message}；当前只能先完成实验并回填结论")

    return problems, warnings

def _visible_markdown_numbered_lines(text: str) -> list[tuple[int, str]]:
    """返回 (行号, 行) 序列，剔除 fenced code 内的行（规则委托 ctx.FenceState）。"""
    lines = []
    fence = ctx.FenceState()
    for number, line in enumerate(text.splitlines(), 1):
        if not fence.feed(line):
            lines.append((number, line))
    return lines


_INDENTED_CODE_RE = re.compile(r"^(?: {4}|\t)")


def _visible_markdown_lines(text: str, *, strip_indented_and_quoted: bool = False) -> list[str]:
    """返回 fenced code 外的 Markdown 行。

    strip_indented_and_quoted=True 时额外跳过块起始的缩进代码与引用块，
    供 review 证据解析使用；默认仅剔除 fenced code。
    """
    if not strip_indented_and_quoted:
        return [line for _, line in _visible_markdown_numbered_lines(text)]
    lines: list[str] = []
    fence = ctx.FenceState()
    at_block_start = True
    for line in text.splitlines():
        if fence.feed(line):
            if fence.marker is None:
                at_block_start = True
            continue
        indented = _INDENTED_CODE_RE.match(line) is not None
        quoted = line.lstrip().startswith(">")
        if indented and at_block_start:
            continue
        if quoted:
            at_block_start = True
            continue
        lines.append(line)
        at_block_start = not line.strip()
    return lines

def _strip_inline_code(text: str) -> str:
    """剥除 inline code 片段（一对反引号包裹的内容）。

    占位符扫描专用：真实 spec 里的 API 契约 `{ code:"未登录" }`、JSX
    `{author.name + " 头像"}` 常包在 inline code 内，剥除后不再误判为模板占位符。
    """
    return ctx.INLINE_CODE_RE.sub("", text)

def _markdown_headings(text: str) -> list[tuple[int, str]]:
    headings = []
    for line in _visible_markdown_lines(text):
        match = ctx.HEADING_RE.fullmatch(line)
        if match:
            headings.append((len(match.group(1)), match.group(2).strip()))
    return headings

def _missing_heading_sequence(
    text: str,
    required: tuple[tuple[int, str], ...],
) -> list[str]:
    """返回缺失、错层级或乱序的必需标题。"""
    headings = _markdown_headings(text)
    position = 0
    missing = []
    for expected in required:
        try:
            position = headings.index(expected, position) + 1
        except ValueError:
            missing.append(f"{'#' * expected[0]} {expected[1]}")
    return missing


PROJECT_HANDOFF_PATH = "docs/handoff.md"
TASK_SPEC_GLOB = "docs/tasks/*/task.md"


def is_managed_markdown(path: str) -> bool:
    parts = path.split("/")
    return path == PROJECT_HANDOFF_PATH or (
        len(parts) == 4 and parts[:2] == ["docs", "tasks"]
        and ctx.TASK_BRANCH_RE.fullmatch(parts[2]) is not None and parts[-1] == "task.md"
    )


def managed_markdown_issue(path: str, content: bytes) -> str | None:
    """校验受管 Markdown 的基础内容，供提交门禁与健康检查共用。"""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return f"{path} 不是有效的 UTF-8 文档"
    if path == PROJECT_HANDOFF_PATH:
        return None if text.strip() else f"{path} 内容为空"
    missing = _missing_heading_sequence(text, ctx.DRAFT_SPEC_REQUIRED_HEADINGS)
    if missing:
        return f"{path} 缺必需标题、标题层级错误或顺序错误：" + "、".join(missing)
    return None


def _extract_markdown_section(text: str, level: int, title: str) -> str | None:
    """提取指定标题到下一个同级或更高层级标题之间的正文（fence 规则委托 ctx.FenceState）。"""
    lines = text.splitlines()
    start = None
    fence = ctx.FenceState()
    for index, line in enumerate(lines):
        if fence.feed(line):
            continue
        heading = ctx.HEADING_RE.fullmatch(line)
        if not heading:
            continue
        heading_level = len(heading.group(1))
        heading_title = heading.group(2).strip()
        if start is None:
            if heading_level == level and heading_title == title:
                start = index + 1
        elif heading_level <= level:
            return "\n".join(lines[start:index])
    if start is None:
        return None
    return "\n".join(lines[start:])

AC_ID_RE = re.compile(rf"AC-{ctx.CANONICAL_4DIGIT_RE}(?![0-9])")
H2_HEADING_RE = re.compile(r"^##[ \t]+(.+?)[ \t]*$")

def extract_h2_section_lines(
    text: str,
    heading: str,
    *,
    keep_code_and_quotes: bool = True,
) -> list[str]:
    """提取精确二级小节（`## ...`）正文行，围栏规则统一委托 ctx.FenceState。

    keep_code_and_quotes=True（提示词渲染用）：仅忽略围栏内伪 H2，保留围栏、缩进代码与引用正文；
    keep_code_and_quotes=False（审阅证据解析用）：跳过围栏代码、块起始的缩进代码与引用块；
    紧跟列表项/段落的缩进行是续行，不按代码块丢弃（与 review_document.visible_markdown_lines 同口径）。
    """
    wanted = heading.removeprefix("## ").strip()
    section: list[str] = []
    collecting = False
    fence = ctx.FenceState()
    at_block_start = True
    for line in text.splitlines():
        if fence.feed(line):
            if fence.marker is None and not keep_code_and_quotes:
                at_block_start = True
            if collecting and keep_code_and_quotes:
                section.append(line)
            continue
        if not keep_code_and_quotes:
            indented = _INDENTED_CODE_RE.match(line) is not None
            quoted = line.lstrip().startswith(">")
            if indented and at_block_start:
                continue
            if quoted:
                at_block_start = True
                continue
            at_block_start = not line.strip()
        match = H2_HEADING_RE.fullmatch(line)
        if match:
            if collecting:
                break
            collecting = match.group(1).strip() == wanted
            if not keep_code_and_quotes:
                at_block_start = True
            continue
        if collecting:
            section.append(line)
    return section


def _strip_code_blocks(text: str) -> str:
    """去除围栏代码块（规则委托 ctx.FenceState，闭栏须为裸围栏）与缩进代码块，
    用于 AC/验收标准提取。

    fenced 示例早有跳过先例（Issue #31）；缩进代码块同理：示例里的
    `- [x] AC-0001` 不得被算作真实勾选。段落续行误伤属保守取舍：
    真实 AC 条目一律顶格（0 缩进），模板从不缩进 AC 行。
    """
    lines = []
    fence = ctx.FenceState()
    for line in text.splitlines():
        if fence.feed(line):
            continue
        if _INDENTED_CODE_RE.match(line):
            continue
        lines.append(line)
    return "\n".join(lines)


def extract_ac_ids(spec_text: str) -> list[str]:
    """从 spec 验收标准节提取 AC-NNNN 编号，按出现顺序去重。跳过代码块示例（Issue #31）。"""
    acceptance = _extract_markdown_section(spec_text, 3, "验收标准")
    if not acceptance:
        return []
    cleaned = _strip_code_blocks(acceptance)
    seen: list[str] = []
    for line in cleaned.splitlines():
        for match in AC_ID_RE.findall(line):
            if match not in seen:
                seen.append(match)
    return seen


def extract_ac_statuses(spec_text: str) -> list[tuple[str, bool]]:
    """从 task.md(spec) 验收标准节提取 (AC-NNNN, is_checked) 列表。

    跳过代码块示例（Issue #31）。按行扫描 `- [ ]` 或 `- [x]` / `- [X]`。
    """
    acceptance = _extract_markdown_section(spec_text, 3, "验收标准")
    if not acceptance:
        return []
    cleaned = _strip_code_blocks(acceptance)
    results: list[tuple[str, bool]] = []
    seen: set[str] = set()
    for line in cleaned.splitlines():
        match = re.match(
            rf"^\s*-\s*\[([ xX])\]\s*(?:\[deploy\]\s*)?(AC-{ctx.CANONICAL_4DIGIT_RE})(?![0-9])",
            line,
        )
        if match:
            box = match.group(1)
            ac_id = match.group(2)
            if ac_id not in seen:
                seen.add(ac_id)
                results.append((ac_id, box in ("x", "X")))
    return results


def _extract_guide_blocks(text: str) -> list[str]:
    """提取 spec 中所有 `<!-- 规范（门禁必留，不得删除） -->...<!-- /规范 -->` 块。

    返回按出现顺序排列的块列表，每块含标记行与正文（行级 strip，跳过空行）。
    规范块是门禁必留的就近规范，agent 只能替换块外占位符。
    空行由格式器（prettier 等）控制，属格式噪音，不参与逐字比对。
    """
    blocks = []
    current = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == ctx.SPEC_GUIDE_OPEN:
            current = [stripped]
        elif current is not None:
            if stripped == ctx.SPEC_GUIDE_CLOSE:
                current.append(stripped)
                blocks.append("\n".join(current))
                current = None
            elif stripped:
                current.append(stripped)
    return blocks


_TEMPLATE_EXAMPLE_ROW_RE = re.compile(r"^\|[ \t]*t0000_code_f0000[ \t]*\|")


def draft_task_md(kind: str) -> str:
    """生成轻量草稿态 task.md（仅含 # Task spec + ## 背景，严格为正式契约的前缀）。"""
    if kind == "bug":
        return (
            "# Task spec\n\n"
            "## 背景\n\n"
            "- 现象：{发生什么预期外行为}\n"
            "- 影响：{受影响的功能和范围；含已确认同类位点并集}\n"
            "- 根因：{可验证机制与分类；已确认同类位点清单或「已扫无同类」}\n"
            "- 测试缺口：{现有测试为何漏过、应补哪层验证；须覆盖各已确认位点}\n"
            "- 线索：{`.scratch/` 最小复现路径；无则写「无」}\n"
        )
    if kind == "entry":
        return (
            "# Task spec\n\n"
            "## 背景\n\n"
            "- 来源：{用户提出 / t0000 遗留 / 技术债自查}\n"
            "- 内容：{要做什么、为什么值得做、当前背景}\n"
        )
    raise ctx.TaskDataError(f"未知 task kind：{kind!r}（期望 {ctx.TASK_KINDS}）")


def has_contract_section(spec_text: str) -> bool:
    """判断 task.md 是否已包含正式 ## 契约区 标题（围栏外）。"""
    return (2, "契约区") in _markdown_headings(spec_text)


def append_contract_skeleton(spec_text: str, *, repo: ctx.RepoContext) -> str:
    """原位保留草稿 task.md 全部 ## 背景，追加标准 ## 契约区 与 ## 上下文区骨架。"""
    if has_contract_section(spec_text):
        raise ctx.TaskDataError("task.md 已包含「## 契约区」，无需重复追加骨架")
    missing_draft = _missing_heading_sequence(spec_text, ctx.DRAFT_SPEC_REQUIRED_HEADINGS)
    if missing_draft:
        raise ctx.TaskDataError(
            "task.md 缺草稿必需标题，无法追加契约骨架：" + "、".join(missing_draft)
        )
    template_path = repo.template_dir / "task.md"
    if not template_path.is_file():
        raise ctx.TaskDataError(f"缺 task 模板：{repo.rel(template_path)}")
    template_lines = template_path.read_text(encoding="utf-8").splitlines()
    contract_idx = None
    fence = ctx.FenceState()
    for idx, line in enumerate(template_lines):
        if fence.feed(line):
            continue
        heading = ctx.HEADING_RE.fullmatch(line)
        if heading and len(heading.group(1)) == 2 and heading.group(2).strip() == "契约区":
            contract_idx = idx
            break
    if contract_idx is None:
        raise ctx.TaskDataError(f"task 模板 {repo.rel(template_path)} 缺「## 契约区」")
    skeleton = "\n".join(template_lines[contract_idx:]).strip()
    return spec_text.rstrip() + "\n\n" + skeleton + "\n"


def _progress_lines_for_placeholder_scan(task_body: str) -> list[str]:
    """过滤 progress.md 中模板自带的 t0000_code_f0000 示例表行后再扫占位符。"""
    lines = []
    for line in _visible_markdown_lines(task_body):
        if _TEMPLATE_EXAMPLE_ROW_RE.match(line.strip()):
            continue
        lines.append(line)
    return lines


def _check_progress_structure(
    task_body: str,
    *,
    allow_template_placeholders: bool,
    problems: list[str],
) -> None:
    missing_task_headings = _missing_heading_sequence(task_body, ctx.PROGRESS_REQUIRED_HEADINGS)
    if missing_task_headings:
        problems.append(
            f"{ctx.PROGRESS_FILE} 缺必需标题、标题层级错误或顺序错误："
            + "、".join(missing_task_headings)
        )

    visible_task_lines = {line.strip() for line in _visible_markdown_lines(task_body)}
    missing_guidance = [
        line for line in ctx.IMPLEMENTATION_NOTE_GUIDANCE if line not in visible_task_lines
    ]
    if missing_guidance:
        problems.append(f"{ctx.PROGRESS_FILE} 实施笔记缺当前模板固定说明；先运行 repo-template-sync 强制迁移")

    notes = _extract_markdown_section(task_body, 2, "实施笔记")
    if notes is not None:
        payload_lines = [
            line.strip()
            for line in _visible_markdown_lines(notes)
            if line.strip() and line.strip() not in ctx.IMPLEMENTATION_NOTE_GUIDANCE
        ]
        if not payload_lines:
            problems.append(f"{ctx.PROGRESS_FILE} 实施笔记为空；无事项时写「无」")

    if not allow_template_placeholders:
        scan_text = _strip_inline_code("\n".join(_progress_lines_for_placeholder_scan(task_body)))
        placeholders = ctx.TEMPLATE_PLACEHOLDER_RE.findall(scan_text)
        if placeholders:
            problems.append(
                f"{ctx.PROGRESS_FILE} 残留 {len(placeholders)} 个模板占位符："
                + "、".join(sorted(set(placeholders))[:3])
            )
        id_placeholders = ctx.PLACEHOLDER_ID_RE.findall(scan_text)
        if id_placeholders:
            problems.append(
                f"{ctx.PROGRESS_FILE} 残留模板占位编号 0000："
                + "、".join(sorted(set(id_placeholders))[:3])
            )


def validate_draft_task_documents(
    spec_text: str,
    task_body: str,
    *,
    allow_template_placeholders: bool = False,
) -> tuple[list[str], list[str]]:
    """校验草稿/直修态 task 文档（# Task spec + 非空 ## 背景 + progress.md 骨架）。"""
    problems: list[str] = []
    warnings: list[str] = []

    missing_headings = _missing_heading_sequence(spec_text, ctx.DRAFT_SPEC_REQUIRED_HEADINGS)
    if missing_headings:
        problems.append(
            "task.md 缺草稿必需标题、标题层级错误或顺序错误：" + "、".join(missing_headings)
        )
    bg = _extract_markdown_section(spec_text, 2, "背景")
    if bg is not None and not [line.strip() for line in _visible_markdown_lines(bg) if line.strip()]:
        problems.append("task.md「## 背景」内容为空")

    if not allow_template_placeholders:
        visible_spec = _strip_inline_code("\n".join(_visible_markdown_lines(spec_text)))
        placeholders = ctx.TEMPLATE_PLACEHOLDER_RE.findall(visible_spec)
        if placeholders:
            problems.append(
                f"task.md 残留 {len(placeholders)} 个模板占位符："
                + "、".join(sorted(set(placeholders))[:3])
            )
        id_placeholders = ctx.PLACEHOLDER_ID_RE.findall(visible_spec)
        if id_placeholders:
            problems.append(
                "task.md 残留模板占位编号 0000："
                + "、".join(sorted(set(id_placeholders))[:3])
            )

    _check_progress_structure(
        task_body,
        allow_template_placeholders=allow_template_placeholders,
        problems=problems,
    )
    return problems, warnings


def validate_task_documents(
    spec_text: str,
    task_body: str,
    *,
    require_verified: bool = False,
    allow_template_placeholders: bool = False,
    creation: bool = False,
    repo: ctx.RepoContext,
) -> tuple[list[str], list[str]]:
    """校验 task 创建骨架与未知契约门禁，返回 (阻塞项, 警告项)。"""
    problems, warnings = [], []

    missing_spec_headings = _missing_heading_sequence(spec_text, ctx.SPEC_REQUIRED_HEADINGS)
    if missing_spec_headings:
        problems.append(
            "task.md 缺必需标题、标题层级错误或顺序错误："
            + "、".join(missing_spec_headings)
        )

    # 规范块属于严格模板契约；repo-template-sync 负责先强制迁移存量 task。
    template_spec_path = (repo.template_dir / "task.md") if repo is not None else None
    if template_spec_path is not None and template_spec_path.is_file():
        template_blocks = _extract_guide_blocks(
            template_spec_path.read_text(encoding="utf-8")
        )
        if template_blocks:
            spec_blocks = set(_extract_guide_blocks(spec_text))
            missing_blocks = [item for item in template_blocks if item not in spec_blocks]
            if missing_blocks:
                problems.append(
                    f"task.md 缺或被改 {len(missing_blocks)} 个当前规范块；"
                    "先运行 repo-template-sync 强制迁移，规范块不得手改"
                )

    acceptance = _extract_markdown_section(spec_text, 3, "验收标准")
    cleaned_acceptance = _strip_code_blocks(acceptance) if acceptance else ""
    if not cleaned_acceptance or not re.search(
        r"^\s*-\s*\[[ xX]\]\s*\S", cleaned_acceptance, re.MULTILINE
    ):
        problems.append("task.md 验收标准为空")

    if cleaned_acceptance:
        ac_ids: list[str] = []
        for line in cleaned_acceptance.splitlines():
            stripped = line.strip()
            if not (stripped.startswith("- [ ]") or stripped.startswith("- [x]") or stripped.startswith("- [X]")):
                continue
            match = re.match(
                rf"^-\s*\[([ xX])\]\s*(?:\[deploy\]\s*)?(AC-{ctx.CANONICAL_4DIGIT_RE})(?![0-9])",
                stripped,
            )
            if not match:
                if allow_template_placeholders and re.match(r"^-\s*\[([ xX])\]\s*(?:\[deploy\]\s*)?AC-0000(?![0-9])", stripped):
                    continue
                problems.append(
                    "task.md 验收标准条目缺有效四位 AC 编号（格式 `- [ ] AC-0001：`，不可用 AC-0000，"
                    f"[deploy] 位于编号前）：{stripped[:60]}"
                )
                continue
            box, ac_id = match.group(1), match.group(2)
            if creation and box in ("x", "X"):
                problems.append(f"task.md AC 创建期不得提前勾选：{ac_id}")
            if ac_id in ac_ids:
                problems.append(f"task.md AC 编号重复：{ac_id}")
            ac_ids.append(ac_id)

    _check_progress_structure(
        task_body,
        allow_template_placeholders=allow_template_placeholders,
        problems=problems,
    )

    if not allow_template_placeholders:
        visible_spec = _strip_inline_code("\n".join(_visible_markdown_lines(spec_text)))
        placeholders = ctx.TEMPLATE_PLACEHOLDER_RE.findall(visible_spec)
        if placeholders:
            problems.append(
                f"task.md 残留 {len(placeholders)} 个模板占位符："
                + "、".join(sorted(set(placeholders))[:3])
            )
        id_placeholders = ctx.PLACEHOLDER_ID_RE.findall(visible_spec)
        if id_placeholders:
            problems.append(
                "task.md 残留模板占位编号 0000："
                + "、".join(sorted(set(id_placeholders))[:3])
            )

    contract_problems, contract_warnings = unverified_contract_gate(
        spec_text,
        require_verified=require_verified,
        creation=creation,
    )
    problems.extend(contract_problems)
    warnings.extend(contract_warnings)
    return problems, warnings
