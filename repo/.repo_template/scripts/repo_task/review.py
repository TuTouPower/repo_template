"""Shared review evidence parser for the worktree checker and committed handoff gate."""

import re
from pathlib import Path

from . import context as ctx
from .context import FenceState, PROGRESS_FILE, TaskDataError
from .documents import (
    _INDENTED_CODE_RE,
    extract_ac_statuses,
    extract_h2_section_lines,
    parse_front_matter as _parse_front_matter,
)

VERDICT_RE = re.compile(r"^verdict:\s*(PASS|FAIL)\s*$", re.MULTILINE)
# 行首容忍照抄环节常见的轻量 markdown 修饰（反引号 / 加粗 / 列表前缀），
# 避免 reviewer 误带修饰导致行首锚定失败而误报 missing/stale。
REVIEW_SCOPE_RE = re.compile(
    r"^[ \t]*(?:`+\s*|\*+[ \t]*|[*-][ \t]+)*reviewed_scope\s*:\s*([0-9a-f]{16})",
    re.MULTILINE,
)
# 宽容解析仍失败但文本提及 reviewed_scope → 判定格式错误（format_error），区分于缺失。
REVIEW_SCOPE_HINT_RE = re.compile(r"reviewed_scope", re.IGNORECASE)
ROUND_HEADER_RE = re.compile(r"^##\s+Round\s+([0-9]+)(?:\s|$)", re.MULTILINE)
# progress.md 处置表的轮次小节标题：H2 小节已被 extract_h2_lines 截断，实际是 H3 起。
ROUND_SECTION_HEADING_RE = re.compile(r"^#{2,6}[ \t]+Round[ \t]+([0-9]+)\b")
H2_RE = re.compile(r"^##[ \t]+(.+?)[ \t]*$")
FINDING_RE = re.compile(
    rf"^(t(?:0000|{ctx.CANONICAL_4DIGIT_RE}))_(?:code|test|gen)_f(?:0000|{ctx.CANONICAL_4DIGIT_RE})$"
)
# AC 复验行（J2/J3）：`- AC-NNNN：TICK-VALID|TICK-VOID，re_verified|trust_prior。<证据>`。
# 冒号、逗号接受全角与半角；允许 AC 编号与标签带反引号 / 加粗修饰；证据文字不解析。
_AC_MARK = r"[`*]*"
AC_ROW_RE = re.compile(
    rf"^[ \t]*[-*][ \t]+{_AC_MARK}(AC-{ctx.CANONICAL_4DIGIT_RE})(?![0-9]){_AC_MARK}[ \t]*[：:][ \t]*{_AC_MARK}"
    rf"(TICK-VALID|TICK-VOID){_AC_MARK}[ \t]*[，,][ \t]*{_AC_MARK}(re_verified|trust_prior){_AC_MARK}"
    r"(?=$|[\s。.；;：:，,])",
    re.IGNORECASE,
)
# 小节内以 AC 编号起头却不符合 AC_ROW_RE 的列表行（含 AC-0000 或三位 AC-001）→ 格式无法解析。
AC_ROW_CANDIDATE_RE = re.compile(rf"^[ \t]*[-*][ \t]+{_AC_MARK}AC-[0-9]+", re.IGNORECASE)
MD_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*$")
AC_SECTION_TITLE_RE = re.compile(r"^[`*]*AC[ \t]*复验方式")
STATUSES = ("已修", "遗留", "撤回")
VALID_REVIEW_LEVELS = {"full", "single"}


class ReviewDataError(ValueError):
    """review/task 文档结构不合法。"""


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def visible_markdown_lines(text: str) -> list[str]:
    """移除 fenced code、缩进代码块与 blockquote，保留可参与结构解析的正文行。

    围栏规则统一委托 ctx.FenceState（与 documents/render_review_prompts 同源）。
    缩进代码块按 CommonMark 块边界判定：行首 4 空格/制表符**且处于块起始**
    （文档首行、前一行空行，或引用块边界）才算代码块，其中的 AC/verdict/scope
    示例不得被采信。紧跟列表项/段落的缩进行是续行而非代码块——md_kx 会把列表
    续行缩进 4 空格，一律丢弃会把格式化后的 `reviewed_scope:` 误判为缺失
    （Issue #105）。
    """
    lines = []
    fence = FenceState()
    at_block_start = True
    for line in text.splitlines():
        if fence.feed(line):
            # 闭合围栏结束 fenced code 块，后续缩进行重新按块起始判定。
            if fence.marker is None:
                at_block_start = True
            continue
        indented = _INDENTED_CODE_RE.match(line) is not None
        quoted = line.lstrip().startswith(">")
        if indented and at_block_start:
            # 真正的缩进代码块（前置空行 / 块起始 / 引用块边界）整行丢弃。
            continue
        if quoted:
            # 引用块结束即回到块起始，后续缩进行按块边界处理。
            at_block_start = True
            continue
        lines.append(line)
        at_block_start = not line.strip()
    return lines


def extract_verdicts(path: Path) -> list[str]:
    """全文 verdict 序列（供回归轮次统计）；门禁判定另见 last_round_text。"""
    text = "\n".join(visible_markdown_lines(read(path)))
    return VERDICT_RE.findall(text)


def last_round_lines(path: Path) -> list[str]:
    """最后一个 `## Round N` 之后的可见正文行（含该标题行）；无 Round 标题则全文。

    verdict / scope / AC 三类证据必须来自同一完整轮次，避免新一轮只写了
    scope 与 AC、未写 verdict 时继承上一轮 PASS。
    """
    lines = visible_markdown_lines(read(path))
    start = 0
    for index, line in enumerate(lines):
        if ROUND_HEADER_RE.match(line):
            start = index
    return lines[start:]


def last_round_text(path: Path) -> str:
    return "\n".join(last_round_lines(path))


def parse_front_matter(path: Path) -> dict:
    """front matter 解析统一委托 repo_task.documents；缺失或非法抛出 ReviewDataError（A05）。"""
    try:
        fm, _ = _parse_front_matter(path)
    except (OSError, TaskDataError) as error:
        raise ReviewDataError(f"{path}: {error}") from error
    return fm


def regression_rounds(*paths: Path) -> int:
    """回归轮次 = 任一报告中「FAIL 且其后还有 verdict」的最大计数 + 1。

    兼顾 reviewer 报告被重建的场景：若 verdict 序列无法判定（如只有本轮），
    回退到 `## Round N` 标题的最大编号。
    """
    best = 0
    max_header = 0
    for path in paths:
        verdicts = extract_verdicts(path)
        best = max(best, sum(1 for v in verdicts[:-1] if v == "FAIL"))
        text = "\n".join(visible_markdown_lines(read(path)))
        headers = [int(n) for n in ROUND_HEADER_RE.findall(text)]
        if headers:
            max_header = max(max_header, max(headers))
    return max(best + 1, max_header, 1)


def extract_h2_lines(text: str, heading: str) -> list[str]:
    """返回精确 H2 小节正文，忽略 fenced code、缩进代码与引用块。"""
    return extract_h2_section_lines(text, heading, keep_code_and_quotes=False)


def table_cells(line: str) -> list[str] | None:
    stripped = line.strip()
    if not stripped.startswith("|") or not stripped.endswith("|"):
        return None

    cells = []
    cell = []
    code_fence = ""
    index = 1
    while index < len(stripped) - 1:
        char = stripped[index]
        if char == "\\" and index + 1 < len(stripped) - 1:
            cell.append(stripped[index + 1])
            index += 2
            continue
        if char == "`":
            end = index
            while end < len(stripped) and stripped[end] == "`":
                end += 1
            marker = stripped[index:end]
            if not code_fence:
                code_fence = marker
            elif marker == code_fence:
                code_fence = ""
            cell.append(marker)
            index = end
            continue
        if char == "|" and not code_fence:
            cells.append("".join(cell).strip())
            cell = []
        else:
            cell.append(char)
        index += 1
    cells.append("".join(cell).strip())
    return cells


def is_separator_row(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def _parse_disposition_entries(task_md: Path) -> dict[str, tuple[str, str]]:
    """扫描 Review 处置表，返回 {finding_id: (最后一轮 status, fix_ref)}。结构错误直接拒绝。

    文档模型是多轮账本：`## Review 处置` 下每个 `### Round N` 各写一张表，同一
    finding 可在后续轮再次记账（复核仍存在 / 已修 / 撤回），以最后一轮状态为准。
    唯一性只在单轮内成立；跨轮重复是正常历史记录，不是数据损坏。
    """
    dispositions: dict[str, tuple[str, str]] = {}
    fm = parse_front_matter(task_md)
    task_tid = fm.get("tid", "")
    if not ctx.TID_RE.fullmatch(task_tid):
        raise ReviewDataError(f"{task_md}: missing or invalid front matter tid")

    lines = extract_h2_lines(read(task_md), "## Review 处置")
    round_seen: set[str] = set()
    last_round: int | None = None
    index = 0
    while index < len(lines):
        round_heading = ROUND_SECTION_HEADING_RE.match(lines[index])
        if round_heading:
            number = int(round_heading.group(1))
            if last_round is not None and number <= last_round:
                raise ReviewDataError(
                    f"Review 处置轮次须严格递增：Round {number} 出现在 Round {last_round} 之后。"
                    "重复或倒序轮次会让同一 finding 的最终状态无法判定"
                )
            last_round = number
            round_seen = set()
            index += 1
            continue
        header = table_cells(lines[index])
        if not header or "finding_id" not in header or "status" not in header:
            index += 1
            continue
        if index + 1 >= len(lines):
            raise ReviewDataError("Review 处置表缺 separator row")
        separator = table_cells(lines[index + 1])
        if not separator or len(separator) != len(header) or not is_separator_row(separator):
            raise ReviewDataError("Review 处置表 separator row 非法")

        finding_col = header.index("finding_id")
        status_col = header.index("status")
        fix_col = header.index("fix_ref") if "fix_ref" in header else None
        index += 2
        while index < len(lines):
            cells = table_cells(lines[index])
            if cells is None:
                break
            if len(cells) != len(header):
                raise ReviewDataError("Review 处置表数据列数与表头不一致")
            finding_id = cells[finding_col]
            status = cells[status_col]
            match = FINDING_RE.fullmatch(finding_id)
            if not match:
                raise ReviewDataError(
                    f"finding_id 非法：{finding_id!r}。"
                    f"格式：full 级 {task_tid}_code_fNNNN / {task_tid}_test_fNNNN，"
                    f"single 级 {task_tid}_gen_fNNNN（不是 _general_，编号 0001~9999）；参考 .repo_template/docs/usage.md"
                )
            if finding_id.startswith("t0000_"):
                index += 1
                continue
            if finding_id.endswith("_f0000"):
                raise ReviewDataError(f"finding_id 不得使用占位编号 f0000：{finding_id!r}")
            if match.group(1) != task_tid:
                raise ReviewDataError(
                    f"finding_id {finding_id!r} 不属于 task {task_tid}"
                )
            if finding_id in round_seen:
                raise ReviewDataError(
                    f"同一轮处置表内 finding_id 重复：{finding_id}。"
                    "同一 finding 可在后续轮的表里再次记账，但一张表内只写一行"
                )
            if status not in STATUSES:
                raise ReviewDataError(f"status 非法：{status!r}")
            fix_value = ""
            if status == "遗留":
                if fix_col is None:
                    raise ReviewDataError(
                        f"status=遗留 的 {finding_id} 需要 fix_ref 列；处置表缺该列"
                    )
                fix_value = cells[fix_col].strip()
                if not ctx.TID_RE.fullmatch(fix_value):
                    raise ReviewDataError(
                        f"status=遗留 的 {finding_id} fix_ref 非法：{fix_value!r}"
                        "（须为四位 follow-up tid，如 t0001）"
                    )
            round_seen.add(finding_id)
            dispositions[finding_id] = (status, fix_value)
            index += 1
    return dispositions


def _parse_dispositions(task_md: Path) -> dict[str, str]:
    """返回 {finding_id: 最后一轮 status}。"""
    return {fid: status for fid, (status, _fix) in _parse_disposition_entries(task_md).items()}


def legacy_follow_up_refs(task_md: Path) -> dict[str, str]:
    """返回最后一轮 status=遗留 的 {finding_id: fix_ref tid}。"""
    return {
        fid: fix_ref
        for fid, (status, fix_ref) in _parse_disposition_entries(task_md).items()
        if status == "遗留"
    }


def disposition_stats(task_md: Path) -> dict[str, int]:
    """按每个 finding 最后一轮的处置状态计数。"""
    stats = dict.fromkeys(STATUSES, 0)
    for status in _parse_dispositions(task_md).values():
        stats[status] += 1
    return stats


def disposed_findings(task_md: Path) -> set[str]:
    return set(_parse_dispositions(task_md))


def reported_findings(task_tid: str, *paths: Path) -> set[str]:
    """从 review 报告提取本 task 的结构化 finding（表行或标题行精确匹配当前 tid）。

    取「行首即 finding_id」的表行，以及 prompt 模板输出格式的
    `### {tid}_{code|test|gen}_fNNNN - 标题` 标题行；不扫描正文中段/代码块/
    其它 task 引用——否则引用历史 finding（如 t0099_code_f0001）会被误要求处置，
    而处置表又拒绝非当前 tid，造成无法闭环。
    """
    findings = set()
    escaped = re.escape(task_tid)
    num_pat = ctx.CANONICAL_4DIGIT_RE
    patterns = (
        re.compile(rf"^\|?\s*({escaped}_(?:code|test|gen)_f{num_pat})(?=$|[\s|])"),
        re.compile(rf"^#{{1,6}}[ \t]+({escaped}_(?:code|test|gen)_f{num_pat})(?=$|[\s|:：-])"),
    )
    candidate_patterns = (
        re.compile(rf"^\|?\s*({escaped}_(?:code|test|gen)_f[0-9]+)(?=$|[\s|])"),
        re.compile(rf"^#{{1,6}}[ \t]+({escaped}_(?:code|test|gen)_f[0-9]+)(?=$|[\s|:：-])"),
    )
    for path in paths:
        for line in visible_markdown_lines(read(path)):
            stripped = line.strip()
            matched_valid = False
            for pattern in patterns:
                match = pattern.search(stripped)
                if match:
                    matched_valid = True
                    if not match.group(1).startswith("t0000_"):
                        findings.add(match.group(1))
                    break
            if not matched_valid:
                for cand_pattern in candidate_patterns:
                    cand = cand_pattern.search(stripped)
                    if cand:
                        cid = cand.group(1)
                        if cid.startswith("t0000_"):
                            break
                        raise ReviewDataError(
                            f"{path}: review 报告含非法 finding 编号 {cid!r}（须四位 f0001~f9999，禁止占位 f0000 或三位/五位）"
                        )
    return findings


def reviewed_scope(path: Path) -> str | None:
    """最后一轮可见正文的最后一条 `reviewed_scope:` 指纹。

    只在可见行上扫描（与 verdict/文档校验一致）；fenced 示例里的 scope 不算声明。
    """
    scopes = REVIEW_SCOPE_RE.findall(last_round_text(path))
    return scopes[-1] if scopes else None


def reviewed_scope_hint(path: Path) -> bool:
    """最后一轮提及 reviewed_scope 但宽容正则提取不到 → 写了但格式错。"""
    return REVIEW_SCOPE_HINT_RE.search(last_round_text(path)) is not None



def parse_ac_review(path: Path) -> tuple[bool, list[tuple[str, str, str]], list[str]]:
    """解析报告**最后一轮**（最后一个 `## Round N` 之后，无则全文）的「AC 复验方式」小节。

    返回 (是否找到小节, [(AC-NNNN, TICK-VALID|TICK-VOID, re_verified|trust_prior)], 无法解析的候选行)。
    只扫可见行：fenced 示例与引用块不计入。小节为标题以「AC 复验方式」起头的 H2–H6，
    止于下一个同级或更高级标题；`## Round N` 同样截断小节。
    """
    lines = last_round_lines(path)
    found = False
    rows: list[tuple[str, str, str]] = []
    bad: list[str] = []
    depth = 0
    for line in lines:
        heading = MD_HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            if depth and level <= depth:
                depth = 0
            if level >= 2 and AC_SECTION_TITLE_RE.match(heading.group(2)):
                depth, found = level, True
            continue
        if not depth:
            continue
        match = AC_ROW_RE.match(line)
        if match:
            rows.append((match.group(1).upper(), match.group(2).upper(), match.group(3).lower()))
        elif AC_ROW_CANDIDATE_RE.match(line):
            bad.append(line.strip()[:60])
    return found, rows, bad


def check_ac_review(path: Path, expected: dict[str, bool] | None) -> tuple[str, list[str]]:
    """核对单份报告的 AC 复验行；返回 (void|incomplete|ok, 问题清单)。

    expected 为 task.md 的 {AC 编号: 是否已打勾}；None 表示拿不到 task.md，
    只能核对报告自身（有小节、有行、无重复、无无法解析行、无 TICK-VOID）。
    任一 TICK-VOID → void（等同该报告 FAIL）；其余结构问题 → incomplete。
    """
    name = path.name
    found, rows, bad = parse_ac_review(path)
    ids = [row[0] for row in rows]
    voided = sorted({row[0] for row in rows if row[1] == "TICK-VOID"})
    issues = []
    if not found:
        issues.append(f"{name} 最后一轮缺「AC 复验方式」小节（须逐条列出全部 AC）")
    issues.extend(f"{name} 无法解析的 AC 行：{line}" for line in bad)
    duplicated = sorted({ac_id for ac_id in ids if ids.count(ac_id) > 1})
    if duplicated:
        issues.append(f"{name} AC 行重复：{','.join(duplicated)}")
    if expected is None:
        if found and not rows and not bad:
            issues.append(f"{name} 「AC 复验方式」小节没有 AC 行")
    elif found:
        missing = sorted(set(expected) - set(ids))
        extra = sorted(set(ids) - set(expected))
        unticked = sorted(
            ac_id for ac_id, ticked in expected.items()
            if not ticked and ac_id in ids and ac_id not in voided
        )
        if missing:
            issues.append(f"{name} 缺 AC 行：{','.join(missing)}")
        if extra:
            issues.append(f"{name} 多出 task.md 没有的 AC：{','.join(extra)}")
        if unticked:
            issues.append(f"{name} task.md 未打勾的 AC 须标 TICK-VOID：{','.join(unticked)}")
    if voided:
        return "void", [f"{name} TICK-VOID：{','.join(voided)}"] + issues
    return ("incomplete" if issues else "ok"), issues


def review_limits(fm: dict) -> dict[str, int]:
    limits = {}
    for name in ("review_limit", "verify_limit"):
        value = str(fm.get(name, "5"))
        if not re.fullmatch(r"[1-9][0-9]*", value):
            raise TaskDataError(f"{name} 必须是正整数，收到 {value!r}")
        limits[name] = int(value)
    return limits


def evaluate_review(
    task_dir: Path, fm: dict, current_scope: str | None, spec_text: str | None = None
) -> dict:
    """Return all business/evidence states; this function never writes or runs Git.

    spec_text 缺省读 task_dir/task.md，用于核对报告 AC 行与 task.md 的 AC 编号和打勾状态。
    两者都拿不到时 ac_review=no_spec：不比对 AC 集合，但 TICK-VOID、缺小节与格式错误仍拦截。
    """
    level = fm.get("review_level") or "full"
    if level not in VALID_REVIEW_LEVELS:
        raise ReviewDataError(f"review_level 非法：{level!r}")
    names = ("general",) if level == "single" else ("code", "test")
    reports = tuple(task_dir / f"review_{name}.md" for name in names)
    result = {"review_level": level}
    verdicts = []
    for name, report in zip(names, reports):
        # 只采信最后一轮的 verdict：新一轮未写 verdict 时不得继承上一轮 PASS。
        values = VERDICT_RE.findall(last_round_text(report))
        verdict = values[-1] if values else "MISSING"
        verdicts.append(verdict)
        result[f"{name}_verdict"] = verdict
    if spec_text is None and (task_dir / "task.md").is_file():
        spec_text = read(task_dir / "task.md")
    expected = None if spec_text is None else dict(extract_ac_statuses(spec_text))
    ac_states, ac_issues, effective = [], [], []
    for report, verdict in zip(reports, verdicts):
        if verdict == "MISSING":
            effective.append(verdict)
            continue
        state, issues = check_ac_review(report, expected)
        ac_states.append(state)
        ac_issues.extend(issues)
        # TICK-VOID 等同该报告 FAIL：reviewer 写了 PASS 也不能放行。
        effective.append("FAIL" if state == "void" else verdict)
    ac_state = ("" if not ac_states else
                "void" if "void" in ac_states else
                "incomplete" if "incomplete" in ac_states else
                "no_spec" if expected is None else "ok")
    overall = ("INCOMPLETE" if "MISSING" in effective else
               "FAIL" if "FAIL" in effective else "PASS")
    disposed = disposed_findings(task_dir / PROGRESS_FILE)
    reported = reported_findings(fm.get("tid", ""), *reports)
    missing = sorted(reported - disposed)
    scopes = [reviewed_scope(report) for report in reports]
    if any(scope is None and reviewed_scope_hint(report) for scope, report in zip(scopes, reports)):
        scope_status = "format_error"
    elif current_scope is None or any(scope is None for scope in scopes):
        scope_status = "missing"
    elif any(scope != current_scope for scope in scopes):
        scope_status = "stale"
    else:
        scope_status = "ok"
    if overall == "PASS" and (
        missing or scope_status != "ok" or ac_state == "incomplete"
    ):
        overall = "INCOMPLETE"
    result.update(
        overall=overall, review_scope=scope_status, ac_review=ac_state,
        ac_review_detail="; ".join(ac_issues),
        missing_disposition=",".join(missing), round=regression_rounds(*reports),
    )
    # Evidence repair does not itself spend a business regression round.
    if overall == "INCOMPLETE":
        result["next_action"] = (
            "collect_reports" if "MISSING" in verdicts else
            "rerender_review" if scope_status != "ok" else
            "complete_ac_review" if ac_state == "incomplete" else "complete_disposition"
        )
    else:
        result["next_action"] = "finalize" if overall == "PASS" else "fix_or_block"
    return result
