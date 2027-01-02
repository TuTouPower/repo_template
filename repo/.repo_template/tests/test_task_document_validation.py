"""task 创建文档结构校验。"""
from pathlib import Path
import sys

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
REPO_ROOT = SCRIPTS_DIR.parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from repo_persistence.markdown import parse_front_matter, validate_task_documents
from repo_persistence.context import RepoContext, TaskDataError
from repo_persistence.task_store import task_record
from review_support import fill_spec_text

pytestmark = pytest.mark.contract
REPO_CTX = RepoContext.for_root(REPO_ROOT)

SPEC_TEMPLATE = (REPO_ROOT / ".repo_template/docs/task_template/task.md").read_text(encoding="utf-8")
_, TASK_BODY_TEMPLATE = parse_front_matter(REPO_ROOT / ".repo_template/docs/task_template/progress.md")


def _fill_spec_text(text: str) -> str:
    return fill_spec_text(text, contract_item="无")


def _filled_spec() -> str:
    return _fill_spec_text(SPEC_TEMPLATE)


def test_template_documents_pass_with_placeholders_allowed():
    problems, warnings = validate_task_documents(
        SPEC_TEMPLATE,
        TASK_BODY_TEMPLATE,
        allow_template_placeholders=True,
        repo=REPO_CTX,
    )

    assert problems == []
    assert warnings == []


def test_filled_documents_pass():
    problems, warnings = validate_task_documents(_filled_spec(), TASK_BODY_TEMPLATE, repo=REPO_CTX)

    assert problems == []
    assert warnings == []


def test_acceptance_missing_ac_id_fails():
    spec = _filled_spec().replace(
        "- [ ] AC-0001：可验证行为。",
        "- [ ] 可验证行为。",
        1,
    )

    problems, _ = validate_task_documents(spec, TASK_BODY_TEMPLATE, repo=REPO_CTX)

    assert any("缺有效四位 AC 编号" in problem for problem in problems)

    for bad_ac in ("AC-0000", "AC-001"):
        bad_spec = _filled_spec().replace("AC-0001", bad_ac, 1)
        bad_problems, _ = validate_task_documents(bad_spec, TASK_BODY_TEMPLATE, repo=REPO_CTX)
        assert any("缺有效四位 AC 编号" in problem for problem in bad_problems)


def test_acceptance_duplicate_ac_id_fails():
    spec = _filled_spec().replace(
        "- [ ] AC-0001：可验证行为。",
        "- [ ] AC-0001：可验证行为。\n- [ ] AC-0001：重复编号。",
        1,
    )

    problems, _ = validate_task_documents(spec, TASK_BODY_TEMPLATE, repo=REPO_CTX)

    assert any("AC 编号重复" in problem for problem in problems)


def test_acceptance_deploy_ac_id_passes():
    spec = _filled_spec().replace(
        "- [ ] AC-0001：可验证行为。",
        "- [ ] [deploy] AC-0001：需真实部署验证。",
        1,
    )

    problems, _ = validate_task_documents(spec, TASK_BODY_TEMPLATE, repo=REPO_CTX)

    assert problems == []


@pytest.mark.parametrize(
    "old,new,expected",
    [
        ("### 范围", "#### 范围", "### 范围"),
        ("### 测试策略", "### 测试方案", "### 测试策略"),
        ("## 上下文区", "## 其它", "## 上下文区"),
    ],
)
def test_missing_or_wrong_level_heading_fails(old, new, expected):
    problems, _ = validate_task_documents(
        _filled_spec().replace(old, new, 1),
        TASK_BODY_TEMPLATE,
        repo=REPO_CTX,
    )

    assert any(expected in problem for problem in problems)


def test_heading_order_change_fails():
    spec = _filled_spec()
    scope = spec.index("### 范围")
    non_scope = spec.index("### 非范围")
    acceptance = spec.index("### 验收标准")
    scope_block = spec[scope:non_scope]
    non_scope_block = spec[non_scope:acceptance]
    spec = spec[:scope] + non_scope_block + scope_block + spec[acceptance:]

    problems, _ = validate_task_documents(spec, TASK_BODY_TEMPLATE, repo=REPO_CTX)

    assert any("顺序错误" in problem for problem in problems)


def test_missing_fixed_guidance_fails():
    # 从原始模板删除第一个 `<!-- 规范 -->` 块，门禁应失败。
    # 按原始文本行扫描删除（含空行），不硬编码块格式，模板空行变化不影响本测试。
    lines = SPEC_TEMPLATE.splitlines()
    out, in_block, skipped = [], False, False
    for line in lines:
        if not skipped and line.strip() == "<!-- 规范（门禁必留，不得删除） -->":
            in_block, skipped = True, True
            continue
        if in_block:
            if line.strip() == "<!-- /规范 -->":
                in_block = False
            continue
        out.append(line)
    spec = _fill_spec_text("\n".join(out))

    problems, _ = validate_task_documents(spec, TASK_BODY_TEMPLATE, repo=REPO_CTX)

    assert any("规范块" in problem for problem in problems)


def test_guide_block_blank_line_insensitive():
    # prettier 会在 `<!-- 规范 -->` 后插空行；块内空行属格式噪音，
    # 模板与提交 spec 之间空行差异不得误报「缺规范块」。
    spec = _filled_spec().replace(
        "<!-- 规范（门禁必留，不得删除） -->\n\n",
        "<!-- 规范（门禁必留，不得删除） -->\n",
    )

    problems, _ = validate_task_documents(spec, TASK_BODY_TEMPLATE, repo=REPO_CTX)

    assert problems == []


def test_template_placeholder_fails_after_creation():
    problems, _ = validate_task_documents(SPEC_TEMPLATE, TASK_BODY_TEMPLATE, repo=REPO_CTX)

    assert any("模板占位符" in problem for problem in problems)


def test_empty_implementation_note_fails():
    task_body = TASK_BODY_TEMPLATE.replace("\n无\n\n## Review 处置", "\n## Review 处置", 1)

    problems, _ = validate_task_documents(_filled_spec(), task_body, repo=REPO_CTX)

    assert any("实施笔记为空" in problem for problem in problems)


def test_actual_implementation_note_can_replace_default_none():
    task_body = TASK_BODY_TEMPLATE.replace(
        "\n无\n\n## Review 处置",
        "\n- 已完成结构检查。\n\n## Review 处置",
        1,
    )

    problems, _ = validate_task_documents(_filled_spec(), task_body, repo=REPO_CTX)

    assert problems == []


def test_extract_ac_ids_ignores_fenced_code_examples():
    """验证 extract_ac_ids 忽略围栏代码块中的示例 AC 编号（Issue #31）。"""
    from repo_persistence.markdown import extract_ac_ids

    spec = """
### 验收标准

- [ ] AC-0001: 正式验收项。

```python
# 示例代码块：
# - [ ] AC-0002: 假验收项
print("AC-9999")
```

~~~markdown
- [ ] AC-0003: 另一个代码块内的假验收项
~~~
"""
    ids = extract_ac_ids(spec)
    assert ids == ["AC-0001"]


def test_extract_ac_statuses_tracks_checked_state():
    """验证 extract_ac_statuses 正确提取勾选状态并跳过代码块。"""
    from repo_persistence.markdown import extract_ac_statuses

    spec = """
### 验收标准

- [ ] AC-0001: 待实现。
- [x] AC-0002: 已实现。
- [X] AC-0003: 大写已实现。

```markdown
- [x] AC-9999: 假代码块
```
"""
    statuses = extract_ac_statuses(spec)
    assert statuses == [
        ("AC-0001", False),
        ("AC-0002", True),
        ("AC-0003", True),
    ]


def test_acceptance_checked_ac_allowed_in_implementation():
    """实施期（creation=False）允许 AC 打勾。"""
    spec = _filled_spec().replace(
        "- [ ] AC-0001：可验证行为。",
        "- [x] AC-0001：可验证行为。",
        1,
    )
    problems, _ = validate_task_documents(spec, TASK_BODY_TEMPLATE, creation=False, repo=REPO_CTX)
    assert problems == []


def test_acceptance_checked_ac_fails_during_creation():
    """创建期（creation=True）禁止 AC 提前打勾。"""
    spec = _filled_spec().replace(
        "- [ ] AC-0001：可验证行为。",
        "- [x] AC-0001：可验证行为。",
        1,
    )
    problems, _ = validate_task_documents(spec, TASK_BODY_TEMPLATE, creation=True, repo=REPO_CTX)
    assert any("创建期不得提前勾选" in p and "AC-0001" in p for p in problems)


def test_draft_task_documents_and_zero_placeholder_gates():
    """草稿双段校验与 0000 占位编号拦截契约。"""
    from repo_persistence.markdown import draft_task_md, validate_draft_task_documents

    raw_draft = draft_task_md("bug")
    problems_raw, _ = validate_draft_task_documents(raw_draft, TASK_BODY_TEMPLATE)
    assert any("模板占位符" in p for p in problems_raw)

    filled_draft = (
        "# Task spec\n\n## 背景\n\n"
        "- 现象：空输入崩溃\n"
        "- 影响：全部入口\n"
        "- 根因：未校验空串\n"
        "- 测试缺口：缺空串单测\n"
        "- 线索：无\n"
    )
    problems_ok, _ = validate_draft_task_documents(filled_draft, TASK_BODY_TEMPLATE)
    assert problems_ok == []

    # 遗留 t0000 / AC-0000 占位编号必须被拦截
    problems_zero, _ = validate_draft_task_documents(
        filled_draft + "\n- 来源：t0000\n", TASK_BODY_TEMPLATE
    )
    assert any("0000" in p for p in problems_zero)

    spec_with_zero = _filled_spec().replace(
        "- [ ] AC-0001：可验证行为。",
        "- [ ] AC-0000：误留占位。",
        1,
    )
    problems_ac_zero, _ = validate_task_documents(spec_with_zero, TASK_BODY_TEMPLATE, repo=REPO_CTX)
    assert any("0000" in p or "缺 AC 编号" in p for p in problems_ac_zero)


# --- Issue #109：六态交叉字段严格校验 ---

def _task_fm(**overrides):
    fm = {
        "tid": "t0001", "slug": "foo", "title": "Foo", "kind": "entry",
        "created_at": "2026-01-01T00:00:00+08:00", "created_at_source": "",
        "status": "todo", "delivery_mode": "", "resolution": "", "branch": "",
        "worktree": "", "review_level": "full", "review_limit": "5", "verify_limit": "5",
        "diff_anchor": "", "spec_source_sha": "", "depends_on": "", "conflicts_with": "",
        "note": "",
    }
    fm.update(overrides)
    return fm


def _record(fm, directory="docs/tasks/t0001_foo"):
    return task_record(fm, directory=directory, source="test")


def test_task_record_accepts_all_legal_state_shapes():
    legal = [
        _task_fm(status="draft", review_level=""),
        _task_fm(status="parked", review_level="", note="暂缓理由"),
        _task_fm(status="todo"),
        _task_fm(status="active", branch="t0001_foo", worktree="../repo_t0001",
                 diff_anchor="abc1234", spec_source_sha="def5678"),
        _task_fm(status="done", delivery_mode="standard", branch="t0001_foo",
                 diff_anchor="abc1234", spec_source_sha="def5678"),
        _task_fm(status="done", delivery_mode="direct", review_level=""),
        _task_fm(status="dropped", resolution="obsolete", note="不再推进"),
        _task_fm(status="dropped", resolution="obsolete", note="不再推进", review_level=""),
        _task_fm(status="dropped", resolution="duplicate", note="重复",
                 branch="t0001_foo", worktree="../repo_t0001",
                 diff_anchor="abc1234", spec_source_sha="def5678"),
        _task_fm(status="dropped", resolution="duplicate", note="重复",
                 branch="t0001_foo", diff_anchor="abc1234", spec_source_sha="def5678"),
    ]
    for fm in legal:
        record = _record(fm)
        assert record["tid"] == "t0001"
        assert record["status"] == fm["status"]


def test_task_record_rejects_cross_field_violations():
    illegal = [
        # todo 不得预置调度/锚点字段
        _task_fm(diff_anchor="abc1234"),
        _task_fm(spec_source_sha="def5678"),
        _task_fm(branch="t0001_foo"),
        # active 须完整归属：自身分支、派生 worktree、双锚点
        _task_fm(status="active"),
        _task_fm(status="active", branch="main", worktree="../repo_t0001",
                 diff_anchor="abc1234", spec_source_sha="def5678"),
        _task_fm(status="active", branch="t9999_other", worktree="../repo_t0001",
                 diff_anchor="abc1234", spec_source_sha="def5678"),
        _task_fm(status="active", branch="t0001_foo", worktree="../../evil",
                 diff_anchor="abc1234", spec_source_sha="def5678"),
        _task_fm(status="active", branch="t0001_foo", worktree="/tmp/evil",
                 diff_anchor="abc1234", spec_source_sha="def5678"),
        _task_fm(status="active", branch="t0001_foo", worktree="../repo_t0001",
                 diff_anchor="", spec_source_sha="def5678"),
        _task_fm(status="active", branch="t0001_foo", worktree="../repo_t0001",
                 diff_anchor="abc1234", spec_source_sha=""),
        _task_fm(status="active", branch="t0001_foo", worktree="../other_t9999",
                 diff_anchor="abc1234", spec_source_sha="def5678"),
        # done[standard] 不得残留 worktree，锚点与分支须完整归属
        _task_fm(status="done", delivery_mode="standard", branch="t0001_foo",
                 worktree="../repo_t0001", diff_anchor="abc1234", spec_source_sha="def5678"),
        _task_fm(status="done", delivery_mode="standard",
                 diff_anchor="abc1234", spec_source_sha="def5678"),
        _task_fm(status="done", delivery_mode="standard", branch="t0001_foo",
                 diff_anchor="", spec_source_sha="def5678"),
        # dropped：review_level 枚举、已启动形态完整性
        _task_fm(status="dropped", resolution="obsolete", note="理由", review_level="bogus"),
        _task_fm(status="dropped", resolution="obsolete", note="理由", branch="main"),
        _task_fm(status="dropped", resolution="obsolete", note="理由", diff_anchor="abc1234"),
        _task_fm(status="dropped", resolution="obsolete", note="理由",
                 branch="t0001_foo", diff_anchor="", spec_source_sha="def5678"),
        _task_fm(status="dropped", resolution="obsolete", note="理由",
                 branch="t0001_foo", worktree="../../evil",
                 diff_anchor="abc1234", spec_source_sha="def5678"),
        # slug 形态
        _task_fm(slug="foo-bar"),
    ]
    for fm in illegal:
        directory = f"docs/tasks/{fm['tid']}_{fm['slug']}"
        with pytest.raises(TaskDataError):
            _record(fm, directory=directory)

