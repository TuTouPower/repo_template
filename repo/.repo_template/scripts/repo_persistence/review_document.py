"""Canonical Markdown parser for review reports and task dispositions."""

import re
from pathlib import Path

from repo_domain.entity import CANONICAL_4DIGIT_RE, TID_RE
from repo_domain.errors import ReviewDataError
from repo_domain.review import (
    ACReviewRow,
    Disposition,
    FINDING_RE,
    Finding,
    ReviewReport,
    ReviewRound,
    SEVERITIES,
    STATUSES,
    check_ac_review as check_ac_report,
)

from repo_persistence.context import TaskDataError
from repo_persistence.markdown import (
    _visible_markdown_lines,
    extract_h2_section_lines,
    parse_front_matter as _parse_front_matter,
)

VERDICT_RE = re.compile(r"^verdict:\s*(PASS|FAIL)\s*$", re.MULTILINE)
REVIEW_SCOPE_RE = re.compile(r"^reviewed_scope\s*:\s*([0-9a-f]{16})\s*$", re.MULTILINE)
REVIEW_SCOPE_HINT_RE = re.compile(r"reviewed_scope", re.IGNORECASE)
ROUND_HEADER_RE = re.compile(r"^##\s+Round\s+([0-9]+)(?:\s|$)", re.MULTILINE)
ROUND_HEADING_RE = re.compile(r"^##\s+Round\s+([0-9]+)(?:\s|$)")
ROUND_SECTION_HEADING_RE = re.compile(r"^#{2,6}[ \t]+Round[ \t]+([0-9]+)\b")
FINDING_LIKE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(t[0-9]+_[A-Za-z0-9_]+_f[0-9]+)(?![0-9])"
)
FINDING_HEADING_RE = re.compile(
    r"^###[ \t]+(t[0-9]+_(?:code|test|gen)_f[0-9]+)[ \t]+-[ \t]+(.+?)[ \t]*$"
)
SEVERITY_LINE_RE = re.compile(r"^[ \t]*-[ \t]+严重度[ \t]*[：:][ \t]*(.*?)[ \t]*$")
_AC_MARK = r"[`*]*"
AC_ROW_RE = re.compile(
    rf"^[ \t]*[-*][ \t]+{_AC_MARK}(AC-{CANONICAL_4DIGIT_RE})(?![0-9]){_AC_MARK}[ \t]*[：:][ \t]*{_AC_MARK}"
    rf"(TICK-VALID|TICK-VOID){_AC_MARK}[ \t]*[，,][ \t]*{_AC_MARK}(re_verified|trust_prior){_AC_MARK}"
    r"(?=$|[\s。.；;：:，,])",
    re.IGNORECASE,
)
AC_ROW_CANDIDATE_RE = re.compile(rf"^[ \t]*[-*][ \t]+{_AC_MARK}AC-[0-9]+", re.IGNORECASE)
MD_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*$")
AC_SECTION_TITLE_RE = re.compile(r"^[`*]*AC[ \t]*复验方式")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def visible_markdown_lines(text: str) -> list[str]:
    """Review evidence view: exclude fenced, indented code and blockquotes."""
    return _visible_markdown_lines(text, strip_indented_and_quoted=True)


def extract_verdicts(path: Path) -> list[str]:
    text = "\n".join(visible_markdown_lines(read(path)))
    return VERDICT_RE.findall(text)


def last_round_lines(path: Path) -> list[str]:
    lines = visible_markdown_lines(read(path))
    start = 0
    for index, line in enumerate(lines):
        if ROUND_HEADER_RE.match(line):
            start = index
    return lines[start:]


def last_round_text(path: Path) -> str:
    return "\n".join(last_round_lines(path))


def parse_front_matter(path: Path) -> dict:
    try:
        fm, _ = _parse_front_matter(path)
    except (OSError, TaskDataError) as error:
        raise ReviewDataError(f"{path}: {error}") from error
    return fm


def regression_rounds(*paths: Path) -> int:
    best = 0
    max_header = 0
    for path in paths:
        verdicts = extract_verdicts(path)
        best = max(best, sum(1 for verdict in verdicts[:-1] if verdict == "FAIL"))
        text = "\n".join(visible_markdown_lines(read(path)))
        headers = [int(number) for number in ROUND_HEADER_RE.findall(text)]
        if headers:
            max_header = max(max_header, max(headers))
    return max(best + 1, max_header, 1)


def extract_h2_lines(text: str, heading: str) -> list[str]:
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


def parse_dispositions(task_md: Path) -> dict[str, Disposition]:
    dispositions: dict[str, Disposition] = {}
    fm = parse_front_matter(task_md)
    task_tid = fm.get("tid", "")
    if not TID_RE.fullmatch(task_tid):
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
        severity_col = header.index("severity") if "severity" in header else None
        index += 2
        while index < len(lines):
            cells = table_cells(lines[index])
            if cells is None:
                break
            if len(cells) != len(header):
                raise ReviewDataError("Review 处置表数据列数与表头不一致")
            finding_id = cells[finding_col]
            status = cells[status_col]
            if not FINDING_RE.fullmatch(finding_id):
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
            if finding_id.split("_", 1)[0] != task_tid:
                raise ReviewDataError(f"finding_id {finding_id!r} 不属于 task {task_tid}")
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
                if not TID_RE.fullmatch(fix_value):
                    raise ReviewDataError(
                        f"status=遗留 的 {finding_id} fix_ref 非法：{fix_value!r}"
                        "（须为四位 follow-up tid，如 t0001）"
                    )
            severity = None
            if severity_col is not None:
                raw_severity = cells[severity_col].strip()
                if raw_severity and raw_severity not in SEVERITIES:
                    raise ReviewDataError(
                        f"{finding_id} severity 非法：{raw_severity!r}（须为 critical/important/minor）"
                    )
                severity = raw_severity or None
            round_seen.add(finding_id)
            dispositions[finding_id] = Disposition(finding_id, status, fix_value, severity)
            index += 1
    return dispositions


def _parse_dispositions(task_md: Path) -> dict[str, str]:
    return {fid: item.status for fid, item in parse_dispositions(task_md).items()}


def legacy_follow_up_refs(task_md: Path) -> dict[str, str]:
    return {
        fid: item.fix_ref
        for fid, item in parse_dispositions(task_md).items()
        if item.status == "遗留"
    }


def disposition_stats(task_md: Path) -> dict[str, int]:
    stats = dict.fromkeys(STATUSES, 0)
    for item in parse_dispositions(task_md).values():
        stats[item.status] += 1
    return stats


def disposed_findings(task_md: Path) -> set[str]:
    return set(parse_dispositions(task_md))


def _parse_round(lines: list[str], number: int | None) -> ReviewRound:
    text = "\n".join(lines)
    verdicts = VERDICT_RE.findall(text)
    verdict = verdicts[-1] if verdicts else None
    scopes = REVIEW_SCOPE_RE.findall(text)
    scope = scopes[-1] if scopes else None
    scope_hint = REVIEW_SCOPE_HINT_RE.search(text) is not None
    found = False
    rows: list[ACReviewRow] = []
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
            rows.append(ACReviewRow(match.group(1).upper(), match.group(2).upper(), match.group(3).lower()))
        elif AC_ROW_CANDIDATE_RE.match(line):
            bad.append(line.strip()[:60])
    return ReviewRound(
        number=number,
        verdict=verdict,
        scope=scope,
        scope_hint=scope_hint,
        ac_found=found,
        ac_rows=tuple(rows),
        ac_bad_rows=tuple(bad),
    )


def _parse_findings(lines: list[str], task_tid: str, file_name: str) -> tuple[tuple, list[str]]:
    found: dict[str, object] = {}
    order: list[str] = []
    issues: list[str] = []
    in_findings = False
    current: tuple[str, str, list[str]] | None = None

    def flush_current() -> None:
        nonlocal current
        if current is None:
            return
        finding_id, title, body = current
        current = None
        severity_lines = [line for line in body if SEVERITY_LINE_RE.match(line)]
        severity = ""
        if not severity_lines:
            issues.append(
                f"{file_name}: finding {finding_id} 缺合法严重度行"
                "（- 严重度：critical|important|minor）"
            )
        else:
            values = []
            for line in severity_lines:
                value = SEVERITY_LINE_RE.match(line).group(1).strip()
                if value in SEVERITIES:
                    values.append(value)
                else:
                    issues.append(
                        f"{file_name}: finding {finding_id} 严重度非法：{value!r}"
                        "（须为 critical/important/minor）"
                    )
            if len(severity_lines) > 1:
                issues.append(
                    f"{file_name}: finding {finding_id} 严重度行必须唯一"
                    f"（实际 {len(severity_lines)} 行）"
                )
            first_content = next((line for line in body if line.strip()), "")
            if first_content and not SEVERITY_LINE_RE.match(first_content):
                issues.append(f"{file_name}: finding {finding_id} 严重度行必须紧跟标题")
            if len(severity_lines) == 1 and len(values) == 1:
                severity = values[0]
        if finding_id in found:
            issues.append(f"{file_name}: finding_id 跨轮或同节重复：{finding_id}")
            return
        order.append(finding_id)
        found[finding_id] = Finding(finding_id, severity, title)

    for line in lines:
        heading = MD_HEADING_RE.match(line)
        if heading:
            flush_current()
            level = len(heading.group(1))
            title = heading.group(2).strip()
            if level <= 2:
                in_findings = level == 2 and title == "Findings"
                if not in_findings and FINDING_LIKE_RE.search(title):
                    issues.append(
                        f"{file_name}: finding 标题必须位于 ## Findings 小节下：{title!r}"
                    )
                continue
            if not in_findings:
                if FINDING_LIKE_RE.search(title):
                    issues.append(
                        f"{file_name}: finding 标题必须位于 ## Findings 小节下：{title!r}"
                    )
                continue
            candidate = FINDING_LIKE_RE.search(title)
            if not candidate:
                issues.append(
                    f"{file_name}: ## Findings 下只允许规范 finding 三级标题：{line.strip()!r}"
                )
                continue
            if level != 3:
                issues.append(
                    f"{file_name}: finding 标题层级非法：{line.strip()!r}（须 ###）"
                )
                continue
            match = FINDING_HEADING_RE.match(line.strip())
            if not match:
                issues.append(
                    f"{file_name}: finding 标题格式非法：{line.strip()!r}"
                    "（须 ### {tid}_{code|test|gen}_fNNNN - 标题）"
                )
                continue
            finding_id, finding_title = match.group(1), match.group(2).strip()
            if not FINDING_RE.fullmatch(finding_id) or finding_id.startswith("t0000_"):
                issues.append(
                    f"{file_name}: finding 编号非法：{finding_id!r}"
                    "（须四位 f0001~f9999；禁止占位 t0000/f0000 或三位/五位）"
                )
                continue
            if finding_id.endswith("_f0000"):
                issues.append(f"{file_name}: finding_id 不得使用占位编号 f0000：{finding_id!r}")
                continue
            if finding_id.split("_", 1)[0] != task_tid:
                continue
            current = (finding_id, finding_title, [])
            continue
        if current is not None:
            current[2].append(line)
        elif in_findings and line.lstrip().startswith("|") and FINDING_LIKE_RE.search(line):
            issues.append(
                f"{file_name}: finding 须使用 ### 标题，禁止表格或行内格式：{line.strip()[:80]!r}"
            )
    flush_current()
    return tuple(found[fid] for fid in order), issues


def parse_review_report(path: Path, task_tid: str, axis: str) -> ReviewReport:
    text = read(path)
    lines = visible_markdown_lines(text)
    header_indexes = [index for index, line in enumerate(lines) if ROUND_HEADING_RE.match(line)]
    if header_indexes:
        rounds = []
        for offset, start in enumerate(header_indexes):
            end = header_indexes[offset + 1] if offset + 1 < len(header_indexes) else len(lines)
            number = int(ROUND_HEADING_RE.match(lines[start]).group(1))
            rounds.append(_parse_round(lines[start:end], number))
    else:
        rounds = [_parse_round(lines, None)] if lines else []
    findings, issues = _parse_findings(lines, task_tid, path.name)
    verdicts = [verdict for verdict in VERDICT_RE.findall("\n".join(lines))]
    headers = [int(number) for number in ROUND_HEADER_RE.findall(text)]
    return ReviewReport(
        axis=axis,
        file_name=path.name,
        rounds=tuple(rounds),
        findings=findings,
        verdicts=tuple(verdicts),
        max_round_header=max(headers, default=0),
        format_issues=tuple(issues),
    )


def reported_findings(task_tid: str, *paths: Path) -> set[str]:
    found: set[str] = set()
    for path in paths:
        report = parse_review_report(path, task_tid, path.stem)
        if report.format_issues:
            raise ReviewDataError("; ".join(report.format_issues))
        found.update(finding.finding_id for finding in report.findings)
    return found


def reviewed_scope(path: Path) -> str | None:
    scopes = REVIEW_SCOPE_RE.findall(last_round_text(path))
    return scopes[-1] if scopes else None


def reviewed_scope_hint(path: Path) -> bool:
    return REVIEW_SCOPE_HINT_RE.search(last_round_text(path)) is not None


def parse_ac_review(path: Path) -> tuple[bool, list[tuple[str, str, str]], list[str]]:
    round_info = _parse_round(last_round_lines(path), None)
    rows = [(row.ac_id, row.tick, row.mode) for row in round_info.ac_rows]
    return round_info.ac_found, rows, list(round_info.ac_bad_rows)


def check_ac_review(path: Path, expected: dict[str, bool] | None) -> tuple[str, list[str]]:
    round_info = _parse_round(last_round_lines(path), None)
    report = ReviewReport(
        axis=path.stem,
        file_name=path.name,
        rounds=(round_info,),
        findings=(),
        verdicts=(),
        max_round_header=0,
    )
    return check_ac_report(report, expected)
