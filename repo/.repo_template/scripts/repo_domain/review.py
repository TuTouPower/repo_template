"""Pure review evidence domain model and evaluator."""

from dataclasses import dataclass
from typing import Mapping

from repo_domain.entity import CANONICAL_4DIGIT_RE
from repo_domain.errors import ReviewDataError
import re

VALID_REVIEW_LEVELS = {"full", "single"}
STATUSES = ("已修", "遗留", "撤回")
SEVERITIES = ("critical", "important", "minor")
BLOCKING_SEVERITIES = frozenset({"critical", "important"})
FINDING_RE = re.compile(
    rf"^(t(?:0000|{CANONICAL_4DIGIT_RE}))_(?:code|test|gen)_f(?:0000|{CANONICAL_4DIGIT_RE})$"
)


@dataclass(frozen=True)
class Finding:
    finding_id: str
    severity: str
    title: str = ""


@dataclass(frozen=True)
class ACReviewRow:
    ac_id: str
    tick: str
    mode: str


@dataclass(frozen=True)
class ReviewRound:
    number: int | None
    verdict: str | None
    scope: str | None
    scope_hint: bool
    ac_found: bool
    ac_rows: tuple[ACReviewRow, ...]
    ac_bad_rows: tuple[str, ...]


@dataclass(frozen=True)
class ReviewReport:
    axis: str
    file_name: str
    rounds: tuple[ReviewRound, ...]
    findings: tuple[Finding, ...]
    verdicts: tuple[str, ...]
    max_round_header: int
    format_issues: tuple[str, ...] = ()

    @property
    def last_round(self) -> ReviewRound | None:
        return self.rounds[-1] if self.rounds else None

    def finding_map(self) -> dict[str, Finding]:
        return {finding.finding_id: finding for finding in self.findings}


@dataclass(frozen=True)
class Disposition:
    finding_id: str
    status: str
    fix_ref: str = ""
    severity: str | None = None


def review_limits(fm: dict) -> dict[str, int]:
    limits = {}
    for name in ("review_limit", "verify_limit"):
        value = str(fm.get(name, "5"))
        if not re.fullmatch(r"[1-9][0-9]*", value):
            raise ReviewDataError(f"{name} 必须是正整数，收到 {value!r}")
        limits[name] = int(value)
    return limits


def check_ac_review(report: ReviewReport, expected: dict[str, bool] | None) -> tuple[str, list[str]]:
    last = report.last_round
    found = bool(last.ac_found) if last else False
    rows = [(row.ac_id, row.tick, row.mode) for row in (last.ac_rows if last else ())]
    bad = list(last.ac_bad_rows) if last else []
    name = report.file_name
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


def _regression_rounds(reports: tuple[ReviewReport, ...]) -> int:
    best = 0
    max_header = 0
    for report in reports:
        verdicts = report.verdicts
        best = max(best, sum(1 for verdict in verdicts[:-1] if verdict == "FAIL"))
        max_header = max(max_header, report.max_round_header)
    return max(best + 1, max_header, 1)


def evaluate_review(
    *,
    tid: str,
    level: str,
    current_scope: str | None,
    expected_ac: dict[str, bool] | None,
    reports: Mapping[str, ReviewReport | None],
    dispositions: Mapping[str, Disposition],
) -> dict:
    """Evaluate parsed review reports and dispositions without any IO."""
    if level not in VALID_REVIEW_LEVELS:
        raise ReviewDataError(f"review_level 非法：{level!r}")
    names = ("general",) if level == "single" else ("code", "test")
    result: dict = {"review_level": level}
    parsed_reports = tuple(reports.get(name) for name in names if reports.get(name) is not None)

    findings_by_report: dict[str, dict[str, Finding]] = {}
    format_issues: list[str] = []
    for name in names:
        report = reports.get(name)
        if report is None:
            findings_by_report[name] = {}
            continue
        findings_by_report[name] = report.finding_map()
        format_issues.extend(report.format_issues)

    findings: dict[str, Finding] = {}
    for name in names:
        for finding_id, finding in findings_by_report[name].items():
            findings[finding_id] = finding

    mismatch_issues = []
    for finding_id, finding in findings.items():
        disposition = dispositions.get(finding_id)
        if disposition and disposition.severity and finding.severity and disposition.severity != finding.severity:
            mismatch_issues.append(
                f"{finding_id} 严重度不一致：报告={finding.severity}，处置表={disposition.severity}"
            )
    format_issues.extend(mismatch_issues)

    blocking: set[str] = set()
    for finding_id, finding in findings.items():
        disposition = dispositions.get(finding_id)
        if disposition is None or disposition.status != "遗留":
            continue
        severities = {severity for severity in (finding.severity, disposition.severity) if severity}
        if severities & BLOCKING_SEVERITIES:
            blocking.add(finding_id)

    verdicts: list[str] = []
    for name in names:
        report = reports.get(name)
        last = report.last_round if report else None
        verdict = (last.verdict if last else None) or "MISSING"
        if verdict == "PASS" and blocking & set(findings_by_report.get(name, {})):
            verdict = "FAIL"
        verdicts.append(verdict)
        result[f"{name}_verdict"] = verdict

    ac_states, ac_issues, effective = [], [], []
    for name, report, verdict in zip(names, (reports.get(name) for name in names), verdicts):
        if verdict == "MISSING":
            effective.append(verdict)
            continue
        state, issues = check_ac_review(report, expected_ac) if report else ("incomplete", [])
        ac_states.append(state)
        ac_issues.extend(issues)
        effective.append("FAIL" if state == "void" else verdict)
    ac_state = (
        "" if not ac_states else
        "void" if "void" in ac_states else
        "incomplete" if "incomplete" in ac_states else
        "no_spec" if expected_ac is None else "ok"
    )
    overall = (
        "INCOMPLETE" if "MISSING" in effective else
        "FAIL" if "FAIL" in effective else
        "PASS"
    )
    reported = set(findings)
    disposed = set(dispositions)
    missing = sorted(reported - disposed)
    scopes = []
    for name in names:
        report = reports.get(name)
        last = report.last_round if report else None
        scopes.append((last.scope if last else None, bool(last.scope_hint) if last else False))
    if any(scope is None and hint for scope, hint in scopes):
        scope_status = "format_error"
    elif current_scope is None or any(scope is None for scope, _ in scopes):
        scope_status = "missing"
    elif any(scope != current_scope for scope, _ in scopes):
        scope_status = "stale"
    else:
        scope_status = "ok"
    if overall == "PASS" and (
        missing or scope_status != "ok" or ac_state == "incomplete" or format_issues
    ):
        overall = "INCOMPLETE"
    result.update(
        overall=overall,
        review_scope=scope_status,
        ac_review=ac_state,
        ac_review_detail="; ".join(ac_issues),
        missing_disposition=",".join(missing),
        round=_regression_rounds(parsed_reports),
        review_format="invalid" if format_issues else "ok",
    )
    if format_issues:
        result["review_format_detail"] = "; ".join(format_issues)
    if blocking:
        result["blocking_findings"] = ",".join(sorted(blocking))
    if overall == "INCOMPLETE":
        result["next_action"] = (
            "collect_reports" if "MISSING" in verdicts else
            "rerender_review" if scope_status != "ok" or format_issues else
            "complete_ac_review" if ac_state == "incomplete" else
            "complete_disposition"
        )
    else:
        result["next_action"] = "finalize" if overall == "PASS" else "fix_or_block"
    return result
