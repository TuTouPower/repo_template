"""AC review gate contract tests."""

import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from repo_services import review_service as crs
from repo_domain.errors import ReviewDataError
from repo_persistence.review_document import AC_ROW_RE, disposition_stats, parse_front_matter
from review_support import ac_review_section

pytestmark = pytest.mark.contract

SCOPE = "abcdef0123456789"
SPEC_TICKED = (
    "# Spec\n\n## 契约区\n\n### 验收标准\n\n"
    "- [x] AC-0001：甲\n- [x] [deploy] AC-0002：乙\n"
)

# --- AC 复验门禁（J3）：最后一轮 AC 小节 × task.md 的 AC 编号与打勾状态 ---

SPEC_PARTLY_TICKED = SPEC_TICKED.replace("- [x] [deploy] AC-0002", "- [ ] [deploy] AC-0002")
ROW_1 = "- AC-0001：TICK-VALID，re_verified。重跑命令，断言真实。"
ROW_2 = "- AC-0002：TICK-VALID，trust_prior。依赖部署态证据。"


def _report(rows, verdict="PASS", round_header="## Round 1", heading="### AC 复验方式"):
    body = "\n".join(rows)
    return (
        f"{round_header}\nreviewed_scope: {SCOPE}\n\n{heading}\n\n{body}\n\n"
        f"coverage = 1 / 2\n\nverdict: {verdict}\n"
    )


def _ac_task(tmp_path, monkeypatch, reports, spec=SPEC_TICKED, level="single"):
    """reports 为单个文本（single / 两路同文）或 {code, test} 字典；spec=None 表示不写 task.md。"""
    task_dir = tmp_path / "docs/tasks/t0001_x"
    task_dir.mkdir(parents=True)
    (task_dir / "progress.md").write_text(
        f"---\ntid: t0001\nreview_level: {level}\ndiff_anchor: " + "0" * 40
        + "\n---\n## Review 处置\n",
        encoding="utf-8",
    )
    if spec is not None:
        (task_dir / "task.md").write_text(spec, encoding="utf-8")
    if level == "single":
        (task_dir / "review_general.md").write_text(reports, encoding="utf-8")
    else:
        if isinstance(reports, str):
            reports = {"code": reports, "test": reports}
        for name, text in reports.items():
            (task_dir / f"review_{name}.md").write_text(text, encoding="utf-8")
    monkeypatch.setattr(crs, "current_scope_fingerprint", lambda *args, **kwargs: SCOPE)
    return task_dir


def _check(task_dir, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["task.py", "--task-dir", str(task_dir)])
    crs.main()
    return dict(
        line.split("=", 1) for line in capsys.readouterr().out.splitlines() if "=" in line
    )


def test_ac_gate_all_tick_valid_passes(tmp_path, monkeypatch, capsys):
    task_dir = _ac_task(tmp_path, monkeypatch, _report([ROW_1, ROW_2]))
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "PASS"
    assert out["ac_review"] == "ok"
    assert out["next_action"] == "finalize"


def test_ac_gate_tick_void_fails_even_when_verdict_is_pass(tmp_path, monkeypatch, capsys):
    void = "- AC-0002：TICK-VOID，trust_prior。无部署证据。"
    task_dir = _ac_task(tmp_path, monkeypatch, _report([ROW_1, void], verdict="PASS"))
    out = _check(task_dir, monkeypatch, capsys)
    assert out["general_verdict"] == "PASS"
    assert out["overall"] == "FAIL"
    assert out["ac_review"] == "void"
    assert out["next_action"] == "fix_or_block"
    assert "AC-0002" in out["ac_review_detail"]


def test_ac_gate_tick_void_with_fail_verdict_stays_fail(tmp_path, monkeypatch, capsys):
    void = "- AC-0001：TICK-VOID，re_verified。实现缺失。"
    task_dir = _ac_task(tmp_path, monkeypatch, _report([void, ROW_2], verdict="FAIL"))
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "FAIL"
    assert out["ac_review"] == "void"


def test_ac_gate_void_wins_over_stale_scope(tmp_path, monkeypatch, capsys):
    """VOID 等同报告 FAIL：不因 scope 过期降为 INCOMPLETE（与 verdict FAIL 一致）。"""
    void = "- AC-0001：TICK-VOID，re_verified。实现缺失。"
    task_dir = _ac_task(tmp_path, monkeypatch, _report([void, ROW_2]))
    monkeypatch.setattr(crs, "current_scope_fingerprint", lambda *args, **kwargs: "0" * 16)
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "FAIL"
    assert out["review_scope"] == "stale"


@pytest.mark.parametrize("rows,needle", [
    ([ROW_1], "AC-0002"),                                              # 缺行
    ([ROW_1, ROW_2, "- AC-0009：TICK-VALID，re_verified。多出。"], "AC-0009"),  # 多出未知 AC
    ([ROW_1, ROW_1, ROW_2], "AC-0001"),                                # 重复
    ([ROW_1, "- AC-0002：已复验，通过。"], "AC-0002"),                  # 格式无法解析
    ([ROW_1, "- AC-0002：TICK-OK，re_verified。"], "AC-0002"),          # 未知标签
    ([ROW_1, "- AC-0002：TICK-VALID，guessed。"], "AC-0002"),           # 未知复验方式
    ([], "AC-0001"),                                                   # 小节空
])
def test_ac_gate_structural_defects_are_incomplete(tmp_path, monkeypatch, capsys, rows, needle):
    task_dir = _ac_task(tmp_path, monkeypatch, _report(rows))
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "INCOMPLETE"
    assert out["ac_review"] == "incomplete"
    assert out["next_action"] == "complete_ac_review"
    assert needle in out["ac_review_detail"]


def test_ac_gate_missing_section_is_incomplete(tmp_path, monkeypatch, capsys):
    task_dir = _ac_task(tmp_path, monkeypatch, f"reviewed_scope: {SCOPE}\n\nverdict: PASS\n")
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "INCOMPLETE"
    assert out["next_action"] == "complete_ac_review"
    assert "AC 复验方式" in out["ac_review_detail"]


def test_ac_gate_unticked_task_ac_cannot_pass(tmp_path, monkeypatch, capsys):
    """task.md 仍有未打勾 AC：报告写 TICK-VALID 自相矛盾，不得 PASS。"""
    task_dir = _ac_task(tmp_path, monkeypatch, _report([ROW_1, ROW_2]), spec=SPEC_PARTLY_TICKED)
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "INCOMPLETE"
    assert out["next_action"] == "complete_ac_review"
    assert "AC-0002" in out["ac_review_detail"]


def test_ac_gate_unticked_task_ac_marked_void_fails(tmp_path, monkeypatch, capsys):
    void = "- AC-0002：TICK-VOID，trust_prior。task.md 未打勾。"
    task_dir = _ac_task(tmp_path, monkeypatch, _report([ROW_1, void]), spec=SPEC_PARTLY_TICKED)
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "FAIL"
    assert out["ac_review"] == "void"


def test_ac_gate_reads_only_last_round(tmp_path, monkeypatch, capsys):
    void = "- AC-0001：TICK-VOID，re_verified。实现缺失。"
    first = _report([void, ROW_2], verdict="FAIL")
    second = _report([ROW_1, ROW_2], round_header="## Round 2 (2026-11-03T10:00:00+08:00)")
    task_dir = _ac_task(tmp_path, monkeypatch, first + "\n" + second)
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "PASS"
    assert out["ac_review"] == "ok"


def test_ac_gate_last_round_must_relist_all_acs(tmp_path, monkeypatch, capsys):
    """Round 1 完整合格也不能代替 Round 2：最后一轮无 AC 小节 → INCOMPLETE。"""
    first = _report([ROW_1, ROW_2])
    second = "## Round 2 (2026-11-03T10:00:00+08:00)\nreviewed_scope: " + SCOPE + "\n\nverdict: PASS\n"
    task_dir = _ac_task(tmp_path, monkeypatch, first + "\n" + second)
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "INCOMPLETE"
    assert out["next_action"] == "complete_ac_review"


def test_verdict_cannot_be_inherited_from_previous_round(tmp_path, monkeypatch, capsys):
    """P1-3：最后一轮未写 verdict 时，不得继承上一轮 PASS 放行。"""
    first = _report([ROW_1, ROW_2], verdict="PASS")
    second = (
        "## Round 2 (2026-11-03T10:00:00+08:00)\n"
        f"reviewed_scope: {SCOPE}\n\n"
        "### AC 复验方式\n\n" + "\n".join([ROW_1, ROW_2]) + "\n\n"
        "coverage = 1 / 2\n"
    )
    task_dir = _ac_task(tmp_path, monkeypatch, first + "\n" + second)
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] != "PASS"
    assert out["general_verdict"] == "MISSING"


def test_ac_gate_last_round_void_overrides_earlier_valid(tmp_path, monkeypatch, capsys):
    void = "- AC-0002：TICK-VOID，re_verified。回归后测试假绿。"
    first = _report([ROW_1, ROW_2])
    second = _report([ROW_1, void], round_header="## Round 2 (2026-11-03T10:00:00+08:00)")
    task_dir = _ac_task(tmp_path, monkeypatch, first + "\n" + second)
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "FAIL"


@pytest.mark.parametrize("row1,row2", [
    ("- AC-0001: TICK-VALID, re_verified. 证据", "- AC-0002: TICK-VALID, trust_prior. 证据"),
    ("- AC-0001：TICK-VALID，re_verified。证据", "- AC-0002: TICK-VALID，trust_prior. 证据"),
    ("- AC-0001 ：TICK-VALID ， re_verified。证据", "- AC-0002:TICK-VALID,trust_prior"),
    ("* AC-0001：TICK-VALID，re_verified。证据", "- **AC-0002**：`TICK-VALID`，trust_prior。证据"),
])
def test_ac_gate_accepts_fullwidth_and_halfwidth_punctuation(
    tmp_path, monkeypatch, capsys, row1, row2
):
    task_dir = _ac_task(tmp_path, monkeypatch, _report([row1, row2]))
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "PASS"
    assert out["ac_review"] == "ok"


def test_ac_gate_ignores_rows_inside_code_blocks(tmp_path, monkeypatch, capsys):
    """代码块里的示例行不计入：既不能补全缺行，也不产生多出 AC。"""
    report = (
        f"## Round 1\nreviewed_scope: {SCOPE}\n\n### AC 复验方式\n\n"
        f"{ROW_1}\n\n```markdown\n{ROW_2}\n- AC-0009：TICK-VOID，re_verified。示例\n```\n\n"
        "verdict: PASS\n"
    )
    task_dir = _ac_task(tmp_path, monkeypatch, report)
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "INCOMPLETE"
    assert "AC-0002" in out["ac_review_detail"]
    assert "AC-0009" not in out["ac_review_detail"]


@pytest.mark.parametrize("heading", ["## AC 复验方式", "### AC 复验方式", "#### AC 复验方式（逐条）"])
def test_ac_gate_accepts_section_heading_levels(tmp_path, monkeypatch, capsys, heading):
    task_dir = _ac_task(tmp_path, monkeypatch, _report([ROW_1, ROW_2], heading=heading))
    assert _check(task_dir, monkeypatch, capsys)["overall"] == "PASS"


def test_ac_gate_section_ends_at_next_heading(tmp_path, monkeypatch, capsys):
    """小节之后其它标题下的 AC 行不计入本小节。"""
    report = _report([ROW_1, ROW_2]).replace(
        "coverage = 1 / 2", "### 其它\n\n- AC-0009：随笔，不属于 AC 小节"
    )
    task_dir = _ac_task(tmp_path, monkeypatch, report)
    assert _check(task_dir, monkeypatch, capsys)["overall"] == "PASS"


def test_ac_gate_full_level_checks_both_reports(tmp_path, monkeypatch, capsys):
    void = "- AC-0002：TICK-VOID，re_verified。无有效测试。"
    ok = _report([ROW_1, ROW_2])
    task_dir = _ac_task(
        tmp_path, monkeypatch, {"code": ok, "test": _report([ROW_1, void])}, level="full",
    )
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "FAIL"
    assert "review_test.md" in out["ac_review_detail"]


def test_ac_gate_full_level_missing_section_in_one_report(tmp_path, monkeypatch, capsys):
    """full 级 code 与 test 报告都须含 AC 小节：任一缺失 → INCOMPLETE。"""
    bare = f"reviewed_scope: {SCOPE}\n\nverdict: PASS\n"
    task_dir = _ac_task(
        tmp_path, monkeypatch, {"code": _report([ROW_1, ROW_2]), "test": bare}, level="full",
    )
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "INCOMPLETE"
    assert out["next_action"] == "complete_ac_review"
    assert "review_test.md" in out["ac_review_detail"]


def test_ac_gate_full_level_all_valid_passes(tmp_path, monkeypatch, capsys):
    task_dir = _ac_task(tmp_path, monkeypatch, _report([ROW_1, ROW_2]), level="full")
    assert _check(task_dir, monkeypatch, capsys)["overall"] == "PASS"


def test_ac_gate_without_task_md_still_rejects_void_and_missing_rows(tmp_path, monkeypatch, capsys):
    """checker 单独运行且目录缺 task.md 时无法比对 AC 集合，但 VOID 与缺小节仍拦截。"""
    task_dir = _ac_task(tmp_path, monkeypatch, _report([ROW_1, ROW_2]), spec=None)
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "PASS"
    assert out["ac_review"] == "no_spec"
    (task_dir / "review_general.md").write_text(
        _report([ROW_1, "- AC-0002：TICK-VOID，trust_prior。无证据。"]), encoding="utf-8"
    )
    assert _check(task_dir, monkeypatch, capsys)["overall"] == "FAIL"
    (task_dir / "review_general.md").write_text(_report([]), encoding="utf-8")
    assert _check(task_dir, monkeypatch, capsys)["overall"] == "INCOMPLETE"


def test_ac_gate_rejects_second_valid_report_when_other_is_missing(tmp_path, monkeypatch, capsys):
    """缺一份报告仍优先 collect_reports，AC 问题不抢占。"""
    task_dir = _ac_task(
        tmp_path, monkeypatch, {"code": _report([ROW_1])}, level="full",
    )
    out = _check(task_dir, monkeypatch, capsys)
    assert out["overall"] == "INCOMPLETE"
    assert out["next_action"] == "collect_reports"


@pytest.mark.parametrize("name", ["code_prompt.md", "test_prompt.md", "general_prompt.md"])
def test_prompt_output_examples_parse_with_the_gate(name):
    """prompt 输出格式里的 AC 示例行必须能被门禁解析，防模板与 AC_ROW_RE 漂移。"""
    text = (SCRIPTS_DIR.parent / "docs/review_prompts" / name).read_text(encoding="utf-8")
    examples = [line for line in text.splitlines() if line.startswith("- AC-000")]
    assert [line.split("：")[1].split("，")[0] for line in examples] == ["TICK-VALID", "TICK-VOID"]
    for line in examples:
        assert AC_ROW_RE.match(line), line


@pytest.mark.parametrize("name", ["code_prompt.md", "test_prompt.md", "general_prompt.md"])
def test_prompt_output_format_forbids_absolute_repo_root(name):
    """输出格式模板不得写入 {repo_root} 或 {task_dir}（Issue #89）。"""
    text = (SCRIPTS_DIR.parent / "docs/review_prompts" / name).read_text(encoding="utf-8")
    assert "- target：`git diff {diff_anchor}`" in text
    assert "- target：`git -C '{repo_root}' diff {diff_anchor}`" not in text


def test_review_parse_front_matter_raises_on_missing_or_corrupt_file(tmp_path):
    """A05：review.parse_front_matter 不再把缺失或损坏元数据降级为 {}。"""
    with pytest.raises(ReviewDataError):
        parse_front_matter(tmp_path / "missing.md")
    bad = tmp_path / "corrupt.md"
    bad.write_text("---\ntid: t0001\ntid: t0001\n---\n", encoding="utf-8")
    with pytest.raises(ReviewDataError, match="front matter 重复键"):
        parse_front_matter(bad)


def test_disposition_stats_rejects_duplicate_round_heading(tmp_path):
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n## Review 处置\n\n"
        "### Round 1 (2026-12-01T10:00:00+08:00)\n\n"
        "| finding_id | status |\n|---|---|\n| t0001_code_f0001 | 已修 |\n\n"
        "### Round 1 (2026-12-01T11:00:00+08:00)\n\n"
        "| finding_id | status |\n|---|---|\n| t0001_code_f0001 | 撤回 |\n",
        encoding="utf-8",
    )
    with pytest.raises(ReviewDataError, match="严格递增"):
        disposition_stats(p)


def test_disposition_stats_rejects_out_of_order_rounds(tmp_path):
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n## Review 处置\n\n"
        "### Round 2 (2026-12-02T10:00:00+08:00)\n\n"
        "| finding_id | status |\n|---|---|\n| t0001_code_f0001 | 已修 |\n\n"
        "### Round 1 (2026-12-01T10:00:00+08:00)\n\n"
        "| finding_id | status |\n|---|---|\n| t0001_code_f0002 | 已修 |\n",
        encoding="utf-8",
    )
    with pytest.raises(ReviewDataError, match="严格递增"):
        disposition_stats(p)
