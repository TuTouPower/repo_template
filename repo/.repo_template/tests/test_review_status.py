"""task.py review-status 门禁测试。"""
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from repo_services import review_service as crs
from repo_persistence.context import RepoContext
from repo_domain.errors import ReviewDataError
from repo_persistence.review_document import (
    AC_ROW_RE,
    disposition_stats,
    disposed_findings,
    extract_verdicts,
    parse_front_matter,
    regression_rounds,
    reported_findings,
    reviewed_scope,
    reviewed_scope_hint,
)
from review_support import ac_review_section

pytestmark = pytest.mark.contract


# --- extract_verdicts ---

def test_extract_verdicts_finds_all(tmp_path):
    p = tmp_path / "review_code.md"
    p.write_text("verdict: FAIL\n...\nverdict: PASS\n", encoding="utf-8")
    assert extract_verdicts(p) == ["FAIL", "PASS"]


def test_extract_verdicts_empty_when_no_file(tmp_path):
    assert extract_verdicts(tmp_path / "missing.md") == []


def test_extract_verdicts_empty_when_no_match(tmp_path):
    p = tmp_path / "r.md"
    p.write_text("no verdict here\n", encoding="utf-8")
    assert extract_verdicts(p) == []


def test_extract_verdicts_strict_line_match(tmp_path):
    """带尾随注释的 verdict 行不被匹配（\\s*$ 限制）。"""
    p = tmp_path / "r.md"
    p.write_text("verdict: PASS # 注释\n", encoding="utf-8")
    assert extract_verdicts(p) == []


def test_extract_verdicts_ignores_fenced_and_quoted_examples(tmp_path):
    p = tmp_path / "r.md"
    p.write_text(
        "```markdown\nverdict: FAIL\n```\n"
        "> verdict: FAIL\n"
        "verdict: PASS\n",
        encoding="utf-8",
    )
    assert extract_verdicts(p) == ["PASS"]


def test_extract_verdicts_ignores_shorter_fence_inside_block(tmp_path):
    p = tmp_path / "r.md"
    p.write_text(
        "````markdown\nverdict: PASS\n```\nverdict: PASS\n````\n"
        "verdict: FAIL\n",
        encoding="utf-8",
    )
    assert extract_verdicts(p) == ["FAIL"]


def test_extract_verdicts_info_string_fence_is_content_not_close(tmp_path):
    """带 info string 的同宽围栏行是内容：不提前闭合外层 code block。"""
    p = tmp_path / "r.md"
    p.write_text(
        "```markdown\n```python\nreviewed_scope: ffffffffffffffff\nverdict: FAIL\n```\n"
        "reviewed_scope: 0123456789abcdef\nverdict: PASS\n",
        encoding="utf-8",
    )
    assert extract_verdicts(p) == ["PASS"]
    assert reviewed_scope(p) == "0123456789abcdef"


def test_reviewed_scope_ignores_fenced_example(tmp_path):
    """fenced 示例中的 reviewed_scope 不算声明；取可见行最后一条。"""
    p = tmp_path / "r.md"
    p.write_text(
        "reviewed_scope: 0123456789abcdef\n"
        "verdict: PASS\n\n"
        "```markdown\nreviewed_scope: ffffffffffffffff\n```\n",
        encoding="utf-8",
    )
    assert reviewed_scope(p) == "0123456789abcdef"


def test_reviewed_scope_hint_ignores_fenced_only_mention(tmp_path):
    p = tmp_path / "r.md"
    p.write_text(
        "```markdown\nreviewed_scope: not-hex\n```\nverdict: PASS\n",
        encoding="utf-8",
    )
    assert reviewed_scope(p) is None
    assert reviewed_scope_hint(p) is False


def test_reviewed_scope_rejects_noncanonical_list_continuation_indent(tmp_path):
    """规范要求 reviewed_scope 顶格独立成段；缩进续行不得静默放行。

    `- reviewed_at：…` 下一行的指纹是列表续行（非缩进代码块），格式化器按
    indent_width=4 缩进后不得被当代码块丢弃。
    """
    p = tmp_path / "r.md"
    p.write_text(
        "- reviewed_at：2026-12-08T15:34:00+08:00\n"
        "    reviewed_scope: 0123456789abcdef\n"
        "verdict: PASS\n",
        encoding="utf-8",
    )
    assert reviewed_scope(p) is None
    assert reviewed_scope_hint(p) is True


def test_reviewed_scope_ignores_indented_code_block(tmp_path):
    """前置空行的真正缩进代码块示例仍不采信。"""
    p = tmp_path / "r.md"
    p.write_text(
        "示例：\n\n"
        "    reviewed_scope: ffffffffffffffff\n"
        "verdict: PASS\n",
        encoding="utf-8",
    )
    assert reviewed_scope(p) is None
    assert reviewed_scope_hint(p) is False


def test_reviewed_scope_ignores_indented_block_after_fence_without_blank(tmp_path):
    """闭合围栏后无空行的 4 空格行仍按块起始丢弃，不被当作续行采信。"""
    p = tmp_path / "r.md"
    p.write_text(
        "段落\n```\ncode\n```\n"
        "    reviewed_scope: ffffffffffffffff\n"
        "verdict: PASS\n",
        encoding="utf-8",
    )
    assert reviewed_scope(p) is None
    assert reviewed_scope_hint(p) is False


# --- regression_rounds ---

def test_regression_rounds_single_pass(tmp_path):
    p = tmp_path / "r.md"
    p.write_text("verdict: PASS\n", encoding="utf-8")
    assert regression_rounds(p) == 1


def test_regression_rounds_fail_then_pass(tmp_path):
    p = tmp_path / "r.md"
    p.write_text("verdict: FAIL\nverdict: PASS\n", encoding="utf-8")
    assert regression_rounds(p) == 2


def test_regression_rounds_multi_fail(tmp_path):
    p = tmp_path / "r.md"
    p.write_text("verdict: FAIL\nverdict: FAIL\nverdict: PASS\n", encoding="utf-8")
    assert regression_rounds(p) == 3


def test_regression_rounds_uses_round_headers(tmp_path):
    p = tmp_path / "r.md"
    p.write_text("## Round 3\nverdict: PASS\n", encoding="utf-8")
    assert regression_rounds(p) == 3


def test_regression_rounds_picks_max_across_reports(tmp_path):
    a = tmp_path / "code.md"
    a.write_text("verdict: FAIL\nverdict: PASS\n", encoding="utf-8")  # round=2
    b = tmp_path / "test.md"
    b.write_text("## Round 5\nverdict: PASS\n", encoding="utf-8")  # round=5
    assert regression_rounds(a, b) == 5


def test_regression_rounds_ignores_fenced_round_header(tmp_path):
    p = tmp_path / "r.md"
    p.write_text(
        "```markdown\n## Round 99\nverdict: FAIL\n```\n"
        "## Round 2\nverdict: PASS\n",
        encoding="utf-8",
    )
    assert regression_rounds(p) == 2


# --- disposition_stats ---

def test_disposition_stats_counts(tmp_path):
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n"
        "## Review 处置\n\n### Round 1\n\n"
        "| finding_id | severity | status | rationale | fix_ref |\n"
        "|------------|----------|--------|-----------|---------|\n"
        "| t0001_code_f0001 | critical | 已修 | x | f:1 |\n"
        "| t0001_code_f0002 | minor | 遗留 | y | t0002 |\n"
        "| t0001_test_f0003 | important | 撤回 | z | - |\n",
        encoding="utf-8",
    )
    stats = disposition_stats(p)
    assert stats["已修"] == 1
    assert stats["遗留"] == 1
    assert stats["撤回"] == 1


def test_disposition_stats_skips_template_t0000(tmp_path):
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n"
        "## Review 处置\n\n"
        "| finding_id | severity | status | rationale | fix_ref |\n"
        "|------------|----------|--------|-----------|---------|\n"
        "| t0000_code_f0001 | critical | 已修 | x | f:1 |\n"
        "| t0001_test_f0001 | minor | 遗留 | y | t0002 |\n",
        encoding="utf-8",
    )
    stats = disposition_stats(p)
    assert stats["已修"] == 0
    assert stats["遗留"] == 1


def test_disposition_stats_empty_when_no_table(tmp_path):
    p = tmp_path / "task.md"
    p.write_text("---\ntid: t0001\n---\n无表\n", encoding="utf-8")
    stats = disposition_stats(p)
    assert sum(stats.values()) == 0


def test_disposition_stats_ignores_tables_outside_section(tmp_path):
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n"
        "## 其它\n"
        "| finding_id | status |\n|---|---|\n| t0001_code_f0001 | 撤回 |\n",
        encoding="utf-8",
    )
    assert sum(disposition_stats(p).values()) == 0


def test_disposition_stats_uses_header_columns(tmp_path):
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n## Review 处置\n"
        "| status | rationale | finding_id |\n"
        "|---|---|---|\n"
        "| 撤回 | x | t0001_gen_f0001 |\n",
        encoding="utf-8",
    )
    assert disposition_stats(p)["撤回"] == 1


def test_disposition_stats_accepts_escaped_and_code_span_pipes(tmp_path):
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n## Review 处置\n"
        "| finding_id | status | rationale |\n"
        "|---|---|---|\n"
        "| t0001_gen_f0001 | 已修 | `a|b` 和 a\\|b |\n",
        encoding="utf-8",
    )
    assert disposition_stats(p)["已修"] == 1


def test_disposition_stats_rejects_status_in_wrong_column(tmp_path):
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n## Review 处置\n"
        "| finding_id | status | rationale |\n"
        "|---|---|---|\n"
        "| t0001_code_f0001 | 待定 | 撤回 |\n",
        encoding="utf-8",
    )
    with pytest.raises(ReviewDataError, match="status 非法"):
        disposition_stats(p)


def test_disposition_stats_rejects_foreign_or_duplicate_finding(tmp_path):
    foreign = tmp_path / "foreign.md"
    foreign.write_text(
        "---\ntid: t0001\n---\n\n## Review 处置\n"
        "| finding_id | status |\n|---|---|\n| t0999_code_f0001 | 已修 |\n",
        encoding="utf-8",
    )
    with pytest.raises(ReviewDataError, match="不属于"):
        disposition_stats(foreign)

    duplicate = tmp_path / "duplicate.md"
    duplicate.write_text(
        "---\ntid: t0001\n---\n\n## Review 处置\n"
        "| finding_id | status |\n|---|---|\n"
        "| t0001_code_f0001 | 已修 |\n| t0001_code_f0001 | 撤回 |\n",
        encoding="utf-8",
    )
    with pytest.raises(ReviewDataError, match="重复"):
        disposition_stats(duplicate)


def test_disposition_stats_accepts_same_finding_across_rounds(tmp_path):
    """多轮账本：同一 finding 跨轮各记一行合法，统计取最后一轮状态。"""
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n## Review 处置\n\n"
        "### Round 1 (2026-12-01T10:00:00+08:00)\n\n"
        "| finding_id | severity | status | rationale | fix_ref |\n"
        "|---|---|---|---|---|\n"
        "| t0001_code_f0001 | critical | 遗留 | 未修 | t0002 |\n\n"
        "### Round 2 (2026-12-02T10:00:00+08:00)\n\n"
        "| finding_id | severity | status | rationale | fix_ref |\n"
        "|---|---|---|---|---|\n"
        "| t0001_code_f0001 | critical | 已修 | 已修 | review.py:227 |\n"
        "| t0001_code_f0002 | minor | 撤回 | 举证不成立 | - |\n",
        encoding="utf-8",
    )
    assert disposition_stats(p) == {"已修": 1, "遗留": 0, "撤回": 1}
    assert disposed_findings(p) == {"t0001_code_f0001", "t0001_code_f0002"}


def test_disposition_stats_rejects_duplicate_within_same_round(tmp_path):
    """同一轮内拆成两张表重复记账同一 finding → 仍拒绝（唯一性按轮成立）。"""
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n## Review 处置\n\n"
        "### Round 1 (2026-12-01T10:00:00+08:00)\n\n"
        "| finding_id | status |\n|---|---|\n| t0001_code_f0001 | 已修 |\n\n"
        "| finding_id | status |\n|---|---|\n| t0001_code_f0001 | 撤回 |\n",
        encoding="utf-8",
    )
    with pytest.raises(ReviewDataError, match="同一轮处置表内 finding_id 重复"):
        disposition_stats(p)


def test_disposition_stats_ignores_fenced_table(tmp_path):
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n## Review 处置\n"
        "```markdown\n| finding_id | status |\n|---|---|\n"
        "| t0001_code_f0001 | 撤回 |\n```\n",
        encoding="utf-8",
    )
    assert sum(disposition_stats(p).values()) == 0


def test_main_rejects_invalid_review_level(tmp_path, monkeypatch, capsys):
    """progress.md 中 review_level 非法时，review-status 拦截并以非零码退出。"""
    monkeypatch.chdir(tmp_path)
    task_dir = tmp_path / "docs" / "tasks" / "t0001_x"
    task_dir.mkdir(parents=True)
    (task_dir / "progress.md").write_text(
        "---\ntid: t0001\nreview_level: typo\n---\n## Review 处置\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sys, "argv", ["task.py", "--task-dir", str(task_dir)]
    )
    with pytest.raises(SystemExit) as exc:
        crs.main()
    assert exc.value.code == 1
    assert "review_level must be one of" in capsys.readouterr().err


def test_main_rejects_missing_task_directory(tmp_path, monkeypatch, capsys):
    """--task-dir 指向不存在的目录时，review-status 拦截并以非零码退出。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "docs" / "tasks").mkdir(parents=True)
    monkeypatch.setattr(
        sys,
        "argv",
        ["task.py", "--task-dir", "docs/tasks/missing"],
    )
    with pytest.raises(SystemExit) as exc:
        crs.main()
    assert exc.value.code == 1
    assert "task directory does not exist" in capsys.readouterr().err


def test_main_requires_explicit_root_when_repository_root_not_found(monkeypatch, capsys):
    """找不到 docs/tasks 祖先时不得退回 CWD；使用系统临时目录避免受调用方仓内 --basetemp 干扰。"""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="repo_template_outside_") as raw_dir:
        outside = Path(raw_dir) / "outside"
        outside.mkdir()
        monkeypatch.chdir(outside)
        monkeypatch.setattr(
            sys,
            "argv",
            ["task.py", "--task-dir", "docs/tasks/missing"],
        )
        with pytest.raises(SystemExit) as exc:
            crs.main()
        assert exc.value.code == 1
        assert "--root" in capsys.readouterr().err


def test_main_explicit_root_resolves_relative_task_dir(tmp_path, monkeypatch, capsys):
    """CWD 在仓外时，--root 可显式定位仓库并按相对 task-dir 评估。"""
    repo = tmp_path / "repo"
    task_dir = repo / "docs" / "tasks" / "t0001_x"
    task_dir.mkdir(parents=True)
    (task_dir / "progress.md").write_text(
        "---\ntid: t0001\nreview_level: single\n---\n## Review 处置\n",
        encoding="utf-8",
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.setattr(
        sys,
        "argv",
        ["task.py", "--task-dir", "docs/tasks/t0001_x", "--root", str(repo)],
    )
    crs.main()
    out = capsys.readouterr().out
    assert "review_level=single" in out


def test_main_rejects_root_without_tasks_dir(tmp_path, monkeypatch, capsys):
    """--root 指向无 docs/tasks 的目录时明确拒绝，不继续猜路径。"""
    root = tmp_path / "not_a_repo"
    root.mkdir()
    monkeypatch.setattr(
        sys,
        "argv",
        ["task.py", "--task-dir", "docs/tasks/t0001_x", "--root", str(root)],
    )
    with pytest.raises(SystemExit) as exc:
        crs.main()
    assert exc.value.code == 1
    assert "docs/tasks" in capsys.readouterr().err


# --- DS L283：resolve_task_dir 仓库包含性防护的越界场景 ---
def test_main_rejects_relative_task_dir_escaping_repository(tmp_path, monkeypatch, capsys):
    """--task-dir ../../etc：resolve 后越出仓库根，明确拒绝。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "docs" / "tasks").mkdir(parents=True)
    monkeypatch.setattr(
        sys, "argv", ["task.py", "--task-dir", "../../etc", "--root", str(tmp_path)]
    )
    with pytest.raises(SystemExit) as exc:
        crs.main()
    assert exc.value.code == 1
    assert "inside repository" in capsys.readouterr().err


def test_resolve_task_dir_rejects_absolute_outside_path(tmp_path):
    """仓外绝对路径即便含 progress.md 也不得被解析为 task 目录。"""
    repo = RepoContext.for_root(tmp_path / "repo")
    (tmp_path / "repo" / "docs" / "tasks").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "progress.md").write_text("---\ntid: t0001\n---\n", encoding="utf-8")
    with pytest.raises(ReviewDataError, match="inside repository"):
        crs.resolve_task_dir(str(outside), repo=repo)


def test_resolve_task_dir_rejects_internal_symlink_to_external_dir(tmp_path):
    """repo 内软链指向仓外目录：resolve 后越界，拒绝。"""
    repo = RepoContext.for_root(tmp_path / "repo")
    task_root = tmp_path / "repo" / "docs" / "tasks"
    task_root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "progress.md").write_text("---\ntid: t0001\n---\n", encoding="utf-8")
    (task_root / "t0001_link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ReviewDataError, match="inside repository"):
        crs.resolve_task_dir("docs/tasks/t0001_link", repo=repo)


def test_current_scope_fingerprint_returns_none_for_outside_task_dir(tmp_path):
    """越界 task 目录的指纹不可验证，返回 None 而非伪造指纹。"""
    repo = RepoContext.for_root(tmp_path / "repo")
    (tmp_path / "repo" / "docs" / "tasks").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    assert crs.current_scope_fingerprint(outside, "abc", repo=repo) is None


def test_main_reports_missing_disposition(tmp_path, monkeypatch, capsys):
    """报告含但处置表未处置的 finding → overall=INCOMPLETE 并列出漏记。"""
    task_dir = tmp_path / "docs" / "tasks" / "t0001_x"
    task_dir.mkdir(parents=True)
    (task_dir / "progress.md").write_text(
        "---\ntid: t0001\nreview_level: single\n---\n## Review 处置\n\n"
        "| finding_id | severity | status | rationale | fix_ref |\n"
        "|---|---|---|---|---|\n"
        "| t0001_gen_f0001 | minor | 已修 | x | f:1 |\n",
        encoding="utf-8",
    )
    (task_dir / "task.md").write_text(SPEC_TICKED, encoding="utf-8")
    (task_dir / "review_general.md").write_text(
        "verdict: PASS\n\n## Findings\n\n"
        "### t0001_gen_f0001 - a\n\n- 严重度：minor\n\n"
        "### t0001_gen_f0002 - b\n\n- 严重度：minor\n\n"
        "## 结论\n\n" + ac_review_section(SPEC_TICKED),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys, "argv", ["task.py", "--task-dir", str(task_dir)]
    )
    crs.main()
    out = capsys.readouterr().out
    assert "overall=INCOMPLETE" in out
    assert "missing_disposition=t0001_gen_f0002" in out


def test_main_reports_missing_disposition_for_heading_findings(tmp_path, monkeypatch, capsys):
    """prompt 模板标题格式 finding 未处置 → 与表行格式同样进 missing_disposition。"""
    task_dir = _scope_task_dir(tmp_path, monkeypatch, f"reviewed_scope: {SCOPE}\n")
    report = task_dir / "review_general.md"
    report.write_text(
        report.read_text()
        + "\n## Findings\n\n"
        + "### t0001_gen_f0001 - 标题一\n\n- 严重度：important\n\n"
        + "### t0001_gen_f0002 - 标题二\n\n- 严重度：minor\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(crs, "current_scope_fingerprint", lambda *args, **kwargs: SCOPE)
    monkeypatch.setattr(
        sys, "argv", ["task.py", "--task-dir", str(task_dir)]
    )
    crs.main()
    out = capsys.readouterr().out
    assert "overall=INCOMPLETE" in out
    assert "missing_disposition=t0001_gen_f0001,t0001_gen_f0002" in out
    assert "next_action=complete_disposition" in out


def test_disposition_legacy_requires_fix_ref(tmp_path):
    """status=遗留 缺 fix_ref（- 或空）→ 拒绝。"""
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n## Review 处置\n\n"
        "| finding_id | severity | status | rationale | fix_ref |\n"
        "|---|---|---|---|---|\n"
        "| t0001_code_f0001 | critical | 遗留 | x | - |\n",
        encoding="utf-8",
    )
    with pytest.raises(ReviewDataError, match="fix_ref"):
        disposition_stats(p)


def test_disposition_legacy_rejects_free_text_and_retired_pending_fix_ref(tmp_path):
    """遗留 fix_ref 填 TODO/later/p001/t001 等非四位 tNNNN → 拒绝（须四位 follow-up tid）。"""
    for bad_ref in ("TODO", "p001", "p0001", "t001"):
        p = tmp_path / f"task_{bad_ref}.md"
        p.write_text(
            "---\ntid: t0001\n---\n\n## Review 处置\n\n"
            "| finding_id | severity | status | rationale | fix_ref |\n"
            "|---|---|---|---|---|\n"
            f"| t0001_code_f0001 | minor | 遗留 | x | {bad_ref} |\n",
            encoding="utf-8",
        )
        with pytest.raises(ReviewDataError, match="fix_ref 非法"):
            disposition_stats(p)


def test_disposition_legacy_requires_fix_ref_column(tmp_path):
    """处置表有遗留行但缺 fix_ref 列 → 拒绝。"""
    p = tmp_path / "task.md"
    p.write_text(
        "---\ntid: t0001\n---\n\n## Review 处置\n\n"
        "| finding_id | status | rationale |\n|---|---|---|\n"
        "| t0001_code_f0001 | 遗留 | x |\n",
        encoding="utf-8",
    )
    with pytest.raises(ReviewDataError, match="fix_ref 列"):
        disposition_stats(p)


def test_main_keeps_fail_when_disposition_missing(tmp_path, monkeypatch, capsys):
    """首轮 FAIL（报告含 blocker、处置表未填）→ overall 保留 FAIL，不降 INCOMPLETE。"""
    task_dir = tmp_path / "docs" / "tasks" / "t0001_x"
    task_dir.mkdir(parents=True)
    (task_dir / "progress.md").write_text(
        "---\ntid: t0001\nreview_level: single\ndiff_anchor: "
        + "0" * 40 + "\n---\n## Review 处置\n",
        encoding="utf-8",
    )
    (task_dir / "review_general.md").write_text(
        "verdict: FAIL\n\n## Findings\n\n"
        "### t0001_gen_f0001 - x\n\n- 严重度：critical\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        crs, "current_scope_fingerprint", lambda *args, **kwargs: SCOPE
    )
    monkeypatch.setattr(
        sys, "argv", ["task.py", "--task-dir", str(task_dir)]
    )
    crs.main()
    out = capsys.readouterr().out
    assert "overall=FAIL" in out
    assert "missing_disposition=t0001_gen_f0001" in out


def test_reported_findings_ignores_foreign_task(tmp_path):
    """报告引用其它 task finding（t0099_...）→ 不进入本 task 的 missing 集合。"""
    p = tmp_path / "review_general.md"
    p.write_text(
        "verdict: PASS\n\n## Findings\n\n"
        "### t0001_gen_f0001 - 本 task\n\n- 严重度：minor\n\n"
        "### t0099_code_f0001 - 历史引用\n\n- 严重度：minor\n",
        encoding="utf-8",
    )
    assert reported_findings("t0001", p) == {"t0001_gen_f0001"}


def test_reported_findings_accepts_only_canonical_headings(tmp_path):
    """只接受 ## Findings 下的规范三级标题；代码块/引用块/正文提及不算。"""
    p = tmp_path / "review_general.md"
    p.write_text(
        "# Task review t0001\n\n"
        "## Findings\n\n"
        "### t0001_gen_f0001 - 标题一\n\n- 严重度：important\n\n"
        "```markdown\n### t0001_gen_f0002 - 代码块示例\n```\n\n"
        "> ### t0001_gen_f0003 - 引用块\n\n"
        "### t0099_code_f0001 - 历史 task 标题\n\n- 严重度：minor\n\n"
        "正文提及 t0001_gen_f0004 不计。\n",
        encoding="utf-8",
    )
    assert reported_findings("t0001", p) == {"t0001_gen_f0001"}


@pytest.mark.parametrize("finding_block", [
    "#### t0001_gen_f0001 - 二级标题\n\n- 严重度：minor\n",
    "### t0001_gen_f0001\n\n- 严重度：minor\n",
    "### t0001_general_f0001 - 错轴\n\n- 严重度：minor\n",
    "| finding_id | severity |\n|---|---|\n| t0001_gen_f0001 | critical |\n",
])
def test_reported_findings_rejects_noncanonical_finding_formats(tmp_path, finding_block):
    p = tmp_path / "review_general.md"
    p.write_text("# Task review t0001\n\n## Findings\n\n" + finding_block, encoding="utf-8")
    with pytest.raises(ReviewDataError):
        reported_findings("t0001", p)


def test_malformed_three_digit_or_zero_finding_ids_raise_review_data_error(tmp_path):
    """三位或全零占位的 finding_id 在处置表与本 task 报告抽取中均必须 fail-closed 拒绝。"""
    for bad_fid in ("t0001_code_f001", "t001_code_f0001", "t0001_code_f0000"):
        disp = tmp_path / f"disp_{bad_fid}.md"
        disp.write_text(
            "---\ntid: t0001\n---\n\n## Review 处置\n"
            "| finding_id | status |\n|---|---|\n"
            f"| {bad_fid} | 已修 |\n",
            encoding="utf-8",
        )
        with pytest.raises(ReviewDataError):
            disposition_stats(disp)

    for bad_fid in ("t0001_code_f001", "t0001_code_f0000"):
        rep = tmp_path / f"rep_{bad_fid}.md"
        rep.write_text(
            "verdict: FAIL\n\n## Findings\n\n"
            f"### {bad_fid} - 非法格式\n",
            encoding="utf-8",
        )
        with pytest.raises(ReviewDataError):
            reported_findings("t0001", rep)


SCOPE = "abcdef0123456789"
SPEC_TICKED = (
    "# Spec\n\n## 契约区\n\n### 验收标准\n\n"
    "- [x] AC-0001：甲\n- [x] [deploy] AC-0002：乙\n"
)


def _scope_task_dir(tmp_path, monkeypatch, scope_line):
    task_dir = tmp_path / "docs/tasks/t0001_x"
    task_dir.mkdir(parents=True)
    (task_dir / "progress.md").write_text(
        "---\ntid: t0001\nreview_level: single\ndiff_anchor: "
        + "0" * 40 + "\n---\n## Review 处置\n",
        encoding="utf-8",
    )
    (task_dir / "task.md").write_text(SPEC_TICKED, encoding="utf-8")
    (task_dir / "review_general.md").write_text(
        "verdict: PASS\n\n" + ac_review_section(SPEC_TICKED) + scope_line,
        encoding="utf-8",
    )
    return task_dir


def test_main_pass_requires_matching_scope(tmp_path, monkeypatch, capsys):
    """PASS + 报告指纹与当前一致 → overall=PASS, review_scope=ok。"""
    task_dir = _scope_task_dir(
        tmp_path, monkeypatch, f"reviewed_scope: {SCOPE}\n"
    )
    monkeypatch.setattr(
        crs, "current_scope_fingerprint", lambda *args, **kwargs: SCOPE
    )
    monkeypatch.setattr(
        sys, "argv", ["task.py", "--task-dir", str(task_dir)]
    )
    crs.main()
    out = capsys.readouterr().out
    assert "overall=PASS" in out
    assert "review_scope=ok" in out


def test_main_accepts_finding_redisposed_in_later_round(tmp_path, monkeypatch, capsys):
    """Round 1 遗留、Round 2 已修：跨轮重复记账不阻断 review-status PASS。"""
    task_dir = _scope_task_dir(
        tmp_path, monkeypatch, f"reviewed_scope: {SCOPE}\n"
    )
    progress = task_dir / "progress.md"
    progress.write_text(
        progress.read_text()
        + "\n### Round 1 (2026-12-01T10:00:00+08:00)\n\n"
        "| finding_id | severity | status | rationale | fix_ref |\n"
        "|---|---|---|---|---|\n"
        "| t0001_gen_f0001 | important | 遗留 | 未修 | t0002 |\n\n"
        "### Round 2 (2026-12-02T10:00:00+08:00)\n\n"
        "| finding_id | severity | status | rationale | fix_ref |\n"
        "|---|---|---|---|---|\n"
        "| t0001_gen_f0001 | important | 已修 | 已修 | review.py:227 |\n",
        encoding="utf-8",
    )
    report = task_dir / "review_general.md"
    report.write_text(
        report.read_text()
        + "\n## Findings\n\n"
        "### t0001_gen_f0001 - a\n\n- 严重度：important\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        crs, "current_scope_fingerprint", lambda *args, **kwargs: SCOPE
    )
    monkeypatch.setattr(
        sys, "argv", ["task.py", "--task-dir", str(task_dir)]
    )
    crs.main()
    out = capsys.readouterr().out
    assert "overall=PASS" in out
    assert "next_action=finalize" in out


def test_main_pass_stale_scope_fails(tmp_path, monkeypatch, capsys):
    """PASS 后 diff 变（指纹不等）→ overall=INCOMPLETE, review_scope=stale。"""
    task_dir = _scope_task_dir(
        tmp_path, monkeypatch, f"reviewed_scope: {SCOPE}\n"
    )
    monkeypatch.setattr(
        crs, "current_scope_fingerprint", lambda *args, **kwargs: "0" * 16
    )
    monkeypatch.setattr(
        sys, "argv", ["task.py", "--task-dir", str(task_dir)]
    )
    crs.main()
    out = capsys.readouterr().out
    assert "overall=INCOMPLETE" in out
    assert "review_scope=stale" in out


def test_main_pass_missing_scope_fails(tmp_path, monkeypatch, capsys):
    """报告缺 reviewed_scope → overall=INCOMPLETE, review_scope=missing。"""
    task_dir = _scope_task_dir(tmp_path, monkeypatch, "verdict: PASS\n")
    monkeypatch.setattr(
        crs, "current_scope_fingerprint", lambda *args, **kwargs: SCOPE
    )
    monkeypatch.setattr(
        sys, "argv", ["task.py", "--task-dir", str(task_dir)]
    )
    crs.main()
    out = capsys.readouterr().out
    assert "overall=INCOMPLETE" in out
    assert "review_scope=missing" in out


def test_main_scope_rejects_backtick_wrapped(tmp_path, monkeypatch, capsys):
    """规范禁止反引号包裹 reviewed_scope；非规范格式判 format_error。"""
    task_dir = _scope_task_dir(
        tmp_path, monkeypatch, f"`reviewed_scope: {SCOPE}`\n"
    )
    monkeypatch.setattr(
        crs, "current_scope_fingerprint", lambda *args, **kwargs: SCOPE
    )
    monkeypatch.setattr(
        sys, "argv", ["task.py", "--task-dir", str(task_dir)]
    )
    crs.main()
    out = capsys.readouterr().out
    assert "overall=INCOMPLETE" in out
    assert "review_scope=format_error" in out


@pytest.mark.parametrize("prefix", ["**", "- "])
def test_main_scope_rejects_bold_and_list_prefix(
    prefix, tmp_path, monkeypatch, capsys
):
    """规范禁止加粗或列表前缀修饰 reviewed_scope；非规范格式判 format_error。"""
    task_dir = _scope_task_dir(
        tmp_path, monkeypatch, f"{prefix}reviewed_scope: {SCOPE}\n"
    )
    monkeypatch.setattr(
        crs, "current_scope_fingerprint", lambda *args, **kwargs: SCOPE
    )
    monkeypatch.setattr(
        sys, "argv", ["task.py", "--task-dir", str(task_dir)]
    )
    crs.main()
    out = capsys.readouterr().out
    assert "overall=INCOMPLETE" in out
    assert "review_scope=format_error" in out


def test_main_scope_reports_format_error(tmp_path, monkeypatch, capsys):
    """报告含 reviewed_scope 但格式无法解析 → format_error，区分于 missing。"""
    task_dir = _scope_task_dir(
        tmp_path, monkeypatch, "reviewed_scope: not-hex\n"
    )
    monkeypatch.setattr(
        crs, "current_scope_fingerprint", lambda *args, **kwargs: SCOPE
    )
    monkeypatch.setattr(
        sys, "argv", ["task.py", "--task-dir", str(task_dir)]
    )
    crs.main()
    out = capsys.readouterr().out
    assert "overall=INCOMPLETE" in out
    assert "review_scope=format_error" in out


def test_checker_reads_persisted_budget_and_refuses_implicit_raise(tmp_path, monkeypatch, capsys):
    task_dir = _scope_task_dir(tmp_path, monkeypatch, f'reviewed_scope: {SCOPE}\n')
    path = task_dir / 'progress.md'
    path.write_text(path.read_text().replace('review_level: single', 'review_level: single\nreview_limit: 8\nverify_limit: 7'))
    monkeypatch.setattr(crs, 'current_scope_fingerprint', lambda *args, **kwargs: SCOPE)
    monkeypatch.setattr(sys, 'argv', ['task.py', '--task-dir', str(task_dir)])
    crs.main()
    out = capsys.readouterr().out
    assert 'max_review_round=8' in out
    assert 'max_verify_round=7' in out
    assert 'next_action=finalize' in out


@pytest.mark.parametrize('defect,action', [
    ('missing_report', 'collect_reports'), ('stale', 'rerender_review'),
    ('missing_disposition', 'complete_disposition'),
])
def test_incomplete_has_explicit_recovery_action(tmp_path, monkeypatch, capsys, defect, action):
    task_dir = _scope_task_dir(tmp_path, monkeypatch, f'reviewed_scope: {SCOPE}\n')
    report = task_dir / 'review_general.md'
    if defect == 'missing_report':
        report.unlink()
    elif defect == 'missing_disposition':
        report.write_text(
            report.read_text()
            + '\n## Findings\n\n### t0001_gen_f0001 - bug\n\n- 严重度：important\n'
        )
    monkeypatch.setattr(crs, 'current_scope_fingerprint', lambda *args, **kwargs: '0' * 16 if defect == 'stale' else SCOPE)
    monkeypatch.setattr(sys, 'argv', ['task.py', '--task-dir', str(task_dir)])
    crs.main()
    out = capsys.readouterr().out
    assert 'overall=INCOMPLETE' in out
    assert f'next_action={action}' in out
