"""Review severity/disposition state matrix for the canonical review gate."""

from pathlib import Path

import pytest

from repo_services.review_service import evaluate_review

pytestmark = pytest.mark.contract

SCOPE = "abcdef0123456789"
TASK_TEXT = (
    "# Task spec\n\n## 契约区\n\n### 验收标准\n\n"
    "- [x] AC-0001：可验证行为\n"
)
AC_SECTION = (
    "### AC 复验方式\n\n"
    "- AC-0001：TICK-VALID，re_verified。测试通过。\n"
)
DISPOSITION_HEADER = (
    "| finding_id | severity | status | rationale | fix_ref |\n"
    "|---|---|---|---|---|\n"
)


def _legacy_progress(rows: str = "", extra: str = "") -> str:
    return "---\ntid: t0001\nreview_level: single\n---\n## Review 处置\n\n" + rows + extra


def _make_task(
    tmp_path: Path,
    report: str,
    *,
    disposition_row: str = "",
    disposition_extra: str = "",
):
    task_dir = tmp_path / "docs/tasks/t0001_x"
    task_dir.mkdir(parents=True)
    (task_dir / "task.md").write_text(TASK_TEXT, encoding="utf-8")
    (task_dir / "progress.md").write_text(
        _legacy_progress(
            DISPOSITION_HEADER + disposition_row if disposition_row else "",
            disposition_extra,
        ),
        encoding="utf-8",
    )
    (task_dir / "review_general.md").write_text(report, encoding="utf-8")
    return task_dir


def _report(findings: str = "", verdict: str = "PASS", round_text: str = "") -> str:
    return (
        f"{round_text}reviewed_scope: {SCOPE}\n\n"
        f"{AC_SECTION}\n"
        f"{findings}"
        f"verdict: {verdict}\n"
    )


def _eval(task_dir: Path) -> dict:
    return evaluate_review(
        task_dir,
        {"tid": "t0001", "review_level": "single"},
        SCOPE,
    )


def _finding(severity: str, fid: str = "t0001_gen_f0001") -> str:
    return f"## Findings\n\n### {fid} - 标题\n\n- 严重度：{severity}\n\n"


@pytest.mark.parametrize(
    "severity,status,expected",
    [
        ("critical", "遗留", "FAIL"),
        ("important", "遗留", "FAIL"),
        ("minor", "遗留", "PASS"),
        ("critical", "撤回", "PASS"),
        ("important", "撤回", "PASS"),
        ("critical", "已修", "PASS"),
    ],
)
def test_effective_disposition_controls_blocking_verdict(tmp_path, severity, status, expected):
    row = f"| t0001_gen_f0001 | {severity} | {status} | 说明 | t0002 |\n"
    task_dir = _make_task(tmp_path, _report(_finding(severity)), disposition_row=row)
    result = _eval(task_dir)
    assert result["overall"] == expected
    if expected == "FAIL":
        assert result["general_verdict"] == "FAIL"
        assert result["blocking_findings"] == "t0001_gen_f0001"
        assert result["next_action"] == "fix_or_block"
    else:
        assert result["general_verdict"] == "PASS"
        assert "blocking_findings" not in result


def test_missing_disposition_is_incomplete_even_for_critical_finding(tmp_path):
    task_dir = _make_task(tmp_path, _report(_finding("critical")))
    result = _eval(task_dir)
    assert result["overall"] == "INCOMPLETE"
    assert result["missing_disposition"] == "t0001_gen_f0001"
    assert result["next_action"] == "complete_disposition"


def test_later_round_cannot_hide_unresolved_blocking_finding(tmp_path):
    round_1 = (
        "## Round 1\nreviewed_scope: " + SCOPE + "\n\n"
        + _finding("critical")
        + "verdict: FAIL\n\n"
    )
    round_2 = (
        "## Round 2\nreviewed_scope: " + SCOPE + "\n\n"
        + AC_SECTION + "\nverdict: PASS\n"
    )
    row = "| t0001_gen_f0001 | critical | 遗留 | 未修 | t0002 |\n"
    task_dir = _make_task(tmp_path, round_1 + round_2, disposition_row=row)
    result = _eval(task_dir)
    assert result["overall"] == "FAIL"
    assert result["blocking_findings"] == "t0001_gen_f0001"
    assert result["general_verdict"] == "FAIL"


def test_missing_severity_marks_review_format_invalid(tmp_path):
    report = _report("## Findings\n\n### t0001_gen_f0001 - 标题\n\n- 锚点：x\n\n")
    task_dir = _make_task(
        tmp_path,
        report,
        disposition_row="| t0001_gen_f0001 | minor | 已修 | x | t0002 |\n",
    )
    result = _eval(task_dir)
    assert result["overall"] == "INCOMPLETE"
    assert result["review_format"] == "invalid"
    assert "缺合法严重度行" in result["review_format_detail"]
    assert result["next_action"] == "rerender_review"


def test_report_and_disposition_severity_mismatch_is_invalid(tmp_path):
    task_dir = _make_task(
        tmp_path,
        _report(_finding("critical")),
        disposition_row="| t0001_gen_f0001 | minor | 已修 | x | t0002 |\n",
    )
    result = _eval(task_dir)
    assert result["overall"] == "INCOMPLETE"
    assert result["review_format"] == "invalid"
    assert "严重度不一致" in result["review_format_detail"]


def test_reported_table_finding_fails_closed_as_incomplete(tmp_path):
    report = _report(
        "## Findings\n\n| finding_id | severity |\n|---|---|\n"
        "| t0001_gen_f0001 | critical |\n\n"
    )
    task_dir = _make_task(tmp_path, report)
    result = _eval(task_dir)
    assert result["overall"] == "INCOMPLETE"
    assert result["review_format"] == "invalid"
    assert "禁止表格" in result["review_format_detail"]
    assert result["next_action"] == "rerender_review"


@pytest.mark.parametrize("finding_block,detail", [
    ("#### t0001_gen_f0001 - 标题\n\n- 严重度：critical\n\n", "标题层级非法"),
    ("### t0001_gen_f0001\n\n- 严重度：critical\n\n", "标题格式非法"),
    ("### t0001_general_f0001 - 标题\n\n- 严重度：critical\n\n", "标题格式非法"),
    ("### t0001_gen_f0001 - 标题\n\n- 严重度：critical\n- 严重度：minor\n\n", "严重度行必须唯一"),
    ("### t0001_gen_f0001 - 标题\n\n- 锚点：x\n- 严重度：critical\n\n", "必须紧跟标题"),
])
def test_malformed_finding_forms_fail_closed(tmp_path, finding_block, detail):
    report = _report("## Findings\n\n" + finding_block)
    task_dir = _make_task(tmp_path, report)
    result = _eval(task_dir)
    assert result["overall"] == "INCOMPLETE"
    assert result["review_format"] == "invalid"
    assert detail in result["review_format_detail"]
    assert result["next_action"] == "rerender_review"


def test_duplicate_finding_id_across_rounds_cannot_downgrade_blocker(tmp_path):
    round_1 = (
        "## Round 1\nreviewed_scope: " + SCOPE + "\n\n"
        + _finding("critical")
        + "verdict: FAIL\n\n"
    )
    round_2 = (
        "## Round 2\nreviewed_scope: " + SCOPE + "\n\n"
        + AC_SECTION + "\n## Findings\n\n"
        + "### t0001_gen_f0001 - 复核\n\n- 严重度：minor\n\n"
        + "verdict: PASS\n"
    )
    row = "| t0001_gen_f0001 | minor | 遗留 | x | t0002 |\n"
    task_dir = _make_task(tmp_path, round_1 + round_2, disposition_row=row)
    result = _eval(task_dir)
    assert result["overall"] == "FAIL"
    assert result["review_format"] == "invalid"
    assert "重复" in result["review_format_detail"]
    assert result["blocking_findings"] == "t0001_gen_f0001"


def test_canonical_finding_outside_findings_section_is_invalid(tmp_path):
    report = _report(
        "## 结论\n\n### t0001_gen_f0001 - 标题\n\n- 严重度：critical\n\n", verdict="PASS"
    )
    task_dir = _make_task(tmp_path, report)
    result = _eval(task_dir)
    assert result["overall"] == "INCOMPLETE"
    assert result["review_format"] == "invalid"
    assert "## Findings" in result["review_format_detail"]
