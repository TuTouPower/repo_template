"""worktree 执行期旁路新建 draft 遗留任务与主干合入端到端测试。"""

import json
import re
import sys
from pathlib import Path

from _id_scan import validate_snapshot_ids
import repo_cleanup
from repo_task import context as ctx
from repo_task.attempts import current_attempt_record
from repo_task.documents import parse_front_matter
from repo_task.ledger import ledger_read
from repo_task.monitoring import review_scope_fingerprint
from repo_task.review import evaluate_review
from task_flow_support import _run, finish_cli, git_in, prepare_finish


def _task_cli(cwd: Path, *args: str):
    return _run(
        [sys.executable, str(Path(cwd) / ".repo_template/scripts/task.py"), *args],
        cwd,
    )


def _listed_tasks(cwd: Path, *args: str) -> dict[str, dict]:
    result = _task_cli(cwd, "list", "--json", *args)
    assert result.returncode == 0, result.stdout + result.stderr
    tasks = json.loads(result.stdout)["tasks"]
    indexed = {task["tid"]: task for task in tasks}
    assert len(indexed) == len(tasks)
    return indexed


def _draft_sources(cwd: Path) -> dict[str, str]:
    return {tid: task["source"] for tid, task in _listed_tasks(cwd, "--status", "draft").items()}


def _fill_draft_background(task_md: Path, replacements: dict[str, str]) -> None:
    text = task_md.read_text(encoding="utf-8")
    for old, new in replacements.items():
        text = text.replace(old, new)
    text = re.sub(r"\{[^{}\n]+\}", "已确认记录", text)
    task_md.write_text(text, encoding="utf-8")


def _inject_structured_finding(review_code_md: Path, finding_id: str, title: str) -> None:
    text = review_code_md.read_text(encoding="utf-8")
    finding_block = f"### Findings\n\n### {finding_id} - {title}\n\n- minor：需后续跟进。\n\n"
    assert "### AC 复验方式" in text
    review_code_md.write_text(
        text.replace("### AC 复验方式", finding_block + "### AC 复验方式", 1),
        encoding="utf-8",
    )


def test_worktree_draft_followup_passes_gates_and_integrates(git_repo: Path) -> None:
    """P2 #5 / #7 / #11：PASS 后追加旁支草稿与匹配 finding 处置（指纹不变），finish/close/integrate --continue 落入 HEAD。"""
    # 1. 在主仓启动 t0001
    begin = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", "worker-followup")
    assert begin.returncode == 0, begin.stdout + begin.stderr
    claim = json.loads(begin.stdout)
    wt = Path(claim["worktree"])
    assert wt.is_dir()

    # 2. 先完成交付与首轮 PASS review（含真实结构化 finding t0001_code_f0001，尚未处置前应判 INCOMPLETE）
    def _mutate(tree: Path) -> None:
        (tree / "src").mkdir(exist_ok=True)
        (tree / "src/alpha_impl.py").write_text("ALPHA = 1\n", encoding="utf-8")

    msg_file = prepare_finish(
        wt, "t0001", "alpha", mutate=_mutate, message="feat(t0001): implement alpha and log followups\n"
    )
    t1_dir = wt / "docs/tasks/t0001_alpha"
    t1_prog = t1_dir / "progress.md"
    _inject_structured_finding(t1_dir / "review_code.md", "t0001_code_f0001", "边界空值后续处理")
    fm1, _ = parse_front_matter(t1_prog)
    scope_before = review_scope_fingerprint(fm1["diff_anchor"], "docs/tasks/t0001_alpha", repo_root=wt)
    pre_unhandled = evaluate_review(t1_dir, fm1, scope_before)
    assert pre_unhandled["overall"] == "INCOMPLETE"
    assert pre_unhandled["missing_disposition"] == "t0001_code_f0001"

    # 3. PASS 证据生成之后，再在 worktree 内新建两张旁支草稿（t0004/t0005）并登记遗留处置，核对 review_scope 不漂移
    add_bug = _task_cli(
        wt, "add", "--draft", "--kind", "bug", "--title", "发现边界空值崩溃", "--slug", "edge_null_bug"
    )
    assert add_bug.returncode == 0, add_bug.stdout + add_bug.stderr
    add_entry = _task_cli(
        wt, "add", "--draft", "--kind", "entry", "--title", "后续结构重构", "--slug", "later_refactor"
    )
    assert add_entry.returncode == 0, add_entry.stdout + add_entry.stderr
    assert _draft_sources(git_repo) == {"t0004": "worktree", "t0005": "worktree"}
    assert _listed_tasks(git_repo)["t0004"]["read_at"] == str(wt)
    shown = _task_cli(git_repo, "show", "t0004")
    assert shown.returncode == 0 and str(wt / "docs/tasks/t0004_edge_null_bug/task.md") in shown.stdout

    t4_dir = wt / "docs/tasks/t0004_edge_null_bug"
    t5_dir = wt / "docs/tasks/t0005_later_refactor"
    assert (t4_dir / "progress.md").is_file() and (t5_dir / "progress.md").is_file()
    _fill_draft_background(t4_dir / "task.md", {})
    (t4_dir / "task.md").write_text(
        (t4_dir / "task.md").read_text(encoding="utf-8").rstrip() + "\n- 复现证据：.scratch/followup_repro.py\n",
        encoding="utf-8",
    )
    _fill_draft_background(t5_dir / "task.md", {"t0000 遗留": "t0001 遗留"})
    (git_repo / ".scratch").mkdir(exist_ok=True)
    (git_repo / ".scratch/followup_repro.py").write_text("repro()\n", encoding="utf-8")

    # 在 t0001 的 Review 处置表登记遗留 fix_ref 指向 t0004，且仅暂存 t0004/t0005 后重算 review_scope 保持完全一致
    t1_prog.write_text(
        t1_prog.read_text(encoding="utf-8").replace(
            "|t0000_code_f0000|critical/important/minor|已修/遗留/撤回|一句话|文件:行 / tNNNN|",
            "|t0001_code_f0001|minor|遗留|边界问题转入草稿 t0004|t0004|",
        ),
        encoding="utf-8",
    )
    git_in(wt, "add", "docs/tasks/t0004_edge_null_bug", "docs/tasks/t0005_later_refactor")
    assert _draft_sources(git_repo) == {"t0004": "worktree", "t0005": "worktree"}
    fm1_after, _ = parse_front_matter(t1_prog)
    assert review_scope_fingerprint(fm1_after["diff_anchor"], "docs/tasks/t0001_alpha", repo_root=wt) == scope_before
    assert evaluate_review(t1_dir, fm1_after, scope_before)["overall"] == "PASS"
    assert repo_cleanup.open_scratch_references(ctx.RepoContext.for_root(git_repo)) == {
        ".scratch/followup_repro.py": "t0004"
    }

    # 门禁负向：worktree 触碰存量非 owner task（t0002_beta）须被 finish 拒绝
    other_spec = wt / "docs/tasks/t0002_beta/task.md"
    orig_other_spec = other_spec.read_text(encoding="utf-8")
    other_spec.write_text(orig_other_spec + "\n非法篡改\n", encoding="utf-8")
    git_in(wt, "add", "docs/tasks/t0002_beta/task.md")
    blocked_fin = finish_cli(wt, "t0001", "worker-followup", msg_file)
    assert blocked_fin.returncode != 0
    assert "t0002_beta" in blocked_fin.stdout + blocked_fin.stderr or "禁止修改其他 task 核心资产" in blocked_fin.stdout + blocked_fin.stderr
    git_in(wt, "checkout", "HEAD", "--", "docs/tasks/t0002_beta/task.md")

    # 4. 干净现场下完成 preflight -> finish -> run-close；分支未合并前清理扫描仍保护 t0004 引用
    pre_ok = _task_cli(wt, "preflight", "t0001", "--owner-id", "worker-followup")
    assert pre_ok.returncode == 0, pre_ok.stdout + pre_ok.stderr

    fin = finish_cli(wt, "t0001", "worker-followup", msg_file)
    assert fin.returncode == 0, fin.stdout + fin.stderr

    close_res = _task_cli(git_repo, "run-close", "t0001", "--owner-id", "worker-followup", "--result", "done")
    assert close_res.returncode == 0, close_res.stdout + close_res.stderr
    assert not wt.exists()
    assert _draft_sources(git_repo) == {"t0004": "branch", "t0005": "branch"}
    assert _listed_tasks(git_repo)["t0004"]["read_at"] == "t0001_alpha"
    shown = _task_cli(git_repo, "show", "t0004")
    assert shown.returncode == 0 and "t0001_alpha:docs/tasks/t0004_edge_null_bug/task.md" in shown.stdout
    assert repo_cleanup.open_scratch_references(ctx.RepoContext.for_root(git_repo)) == {
        ".scratch/followup_repro.py": "t0004"
    }

    # 5. 回主仓完成两阶段合并（integrate -> integrate --continue），从 HEAD 验证 merge 提交、分支清理与回执
    integ = _task_cli(git_repo, "integrate", "t0001")
    assert integ.returncode == 0, integ.stdout + integ.stderr
    cont = _task_cli(git_repo, "integrate", "t0001", "--continue")
    assert cont.returncode == 0, cont.stdout + cont.stderr

    assert len(git_in(git_repo, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()) == 3
    assert git_in(git_repo, "branch", "--list", "t0001_alpha").stdout.strip() == ""
    assert git_in(git_repo, "status", "--porcelain", "--untracked-files=no").stdout.strip() == ""
    assert _draft_sources(git_repo) == {"t0004": "main", "t0005": "main"}

    head_fm4, _ = parse_front_matter(git_repo / "docs/tasks/t0004_edge_null_bug/progress.md")
    head_fm5, _ = parse_front_matter(git_repo / "docs/tasks/t0005_later_refactor/progress.md")
    assert head_fm4["status"] == "draft" and head_fm4["kind"] == "bug"
    assert head_fm5["status"] == "draft" and head_fm5["kind"] == "entry"
    assert git_in(git_repo, "show", "HEAD:docs/tasks/t0004_edge_null_bug/task.md").stdout
    assert git_in(git_repo, "show", "HEAD:docs/tasks/t0005_later_refactor/task.md").stdout

    handoff = json.loads(git_in(git_repo, "show", "HEAD:docs/tasks/t0001_alpha/handoff.json").stdout)
    assert handoff["follow_up_tasks"] == ["t0004", "t0005"]
    rec1 = current_attempt_record("t0001", ledger_read(repo=ctx.RepoContext.for_root(git_repo)))
    assert rec1 is not None and rec1["state"] == "integrated"

    validate_snapshot_ids(git_repo)
    for args in (["list"], ["show", "t0004"], ["plan"]):
        cli_res = _task_cli(git_repo, *args)
        assert cli_res.returncode == 0, f"{args}: {cli_res.stdout}\n{cli_res.stderr}"


def test_legacy_disposition_fix_ref_validation_and_existing_target(git_repo: Path) -> None:
    """P2 #7：遗留 fix_ref 在 finish 与合入前校验目标存在与可追踪性，既定目标同步记入 handoff.follow_up_tasks。"""
    begin = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", "worker-fixref")
    assert begin.returncode == 0, begin.stdout + begin.stderr
    wt = Path(json.loads(begin.stdout)["worktree"])

    msg_file = prepare_finish(
        wt, "t0001", "alpha",
        mutate=lambda tree: (tree / "src_fixref.py").write_text("X = 1\n", encoding="utf-8"),
    )
    t1_dir = wt / "docs/tasks/t0001_alpha"
    t1_prog = t1_dir / "progress.md"
    orig_prog = t1_prog.read_text(encoding="utf-8")
    _inject_structured_finding(t1_dir / "review_code.md", "t0001_code_f0001", "待跟踪遗留问题")

    def _set_disposition(fix_ref: str) -> None:
        t1_prog.write_text(
            orig_prog.replace(
                "|t0000_code_f0000|critical/important/minor|已修/遗留/撤回|一句话|文件:行 / tNNNN|",
                f"|t0001_code_f0001|minor|遗留|跟踪修复|{fix_ref}|",
            ),
            encoding="utf-8",
        )

    anchor = git_in(wt, "rev-parse", "HEAD").stdout.strip()

    # 1. 不存在的 fix_ref=t9999 -> finish 零写入拒绝
    _set_disposition("t9999")
    res_unknown = finish_cli(wt, "t0001", "worker-fixref", msg_file)
    assert res_unknown.returncode != 0
    assert "t9999" in res_unknown.stderr
    assert parse_front_matter(t1_prog)[0]["status"] == "active"
    assert not (t1_dir / "handoff.json").exists()
    assert git_in(wt, "rev-parse", "HEAD").stdout.strip() == anchor

    # 2. 新增草稿 t0004 未进入暂存（经 git info/exclude 模拟未暂存交付）-> finish 零写入拒绝
    assert _task_cli(wt, "add", "--draft", "--kind", "entry", "--title", "未交付草稿", "--slug", "untracked_draft").returncode == 0
    t4_dir = wt / "docs/tasks/t0004_untracked_draft"
    _fill_draft_background(t4_dir / "task.md", {"t0000 遗留": "t0001 遗留"})
    common_exclude = git_repo / ".git/info/exclude"
    common_exclude.parent.mkdir(parents=True, exist_ok=True)
    orig_exclude = common_exclude.read_text(encoding="utf-8") if common_exclude.exists() else ""
    common_exclude.write_text(orig_exclude + "\ndocs/tasks/t0004_untracked_draft/\n", encoding="utf-8")
    _set_disposition("t0004")
    res_unstaged = finish_cli(wt, "t0001", "worker-fixref", msg_file)
    assert res_unstaged.returncode != 0
    assert "未进入交付暂存" in res_unstaged.stderr
    assert git_in(wt, "rev-parse", "HEAD").stdout.strip() == anchor
    common_exclude.write_text(orig_exclude, encoding="utf-8")
    git_in(wt, "add", "docs/tasks/t0004_untracked_draft")

    # 3. 指向已存在开放 todo 任务 t0002 -> finish 成功、写入 handoff["follow_up_tasks"] 含 ["t0002", "t0004"] 且可顺利合入
    _set_disposition("t0002")
    res_ok = finish_cli(wt, "t0001", "worker-fixref", msg_file)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    handoff = json.loads(git_in(wt, "show", "HEAD:docs/tasks/t0001_alpha/handoff.json").stdout)
    assert handoff["follow_up_tasks"] == ["t0002", "t0004"]

    assert _task_cli(git_repo, "run-close", "t0001", "--owner-id", "worker-fixref", "--result", "done").returncode == 0
    assert _task_cli(git_repo, "integrate", "t0001").returncode == 0
    assert _task_cli(git_repo, "integrate", "t0001", "--continue").returncode == 0
    merged_handoff = json.loads(git_in(git_repo, "show", "HEAD:docs/tasks/t0001_alpha/handoff.json").stdout)
    assert merged_handoff["follow_up_tasks"] == ["t0002", "t0004"]


def test_chain_tail_worktree_draft_followup_integrates(git_repo: Path) -> None:
    """P2 #11：串行链尾 worktree 在 PASS 后新建旁支草稿与匹配处置，整链合并后全部落入主干。"""
    # 先完成链头 t0001（run-begin -> finish -> run-close，保留 t0001_alpha）
    b1 = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", "w1")
    assert b1.returncode == 0, b1.stdout + b1.stderr
    wt1 = Path(json.loads(b1.stdout)["worktree"])
    m1 = prepare_finish(wt1, "t0001", "alpha", mutate=lambda tree: (tree / "chain1.txt").write_text("1\n", encoding="utf-8"))
    head_draft = _task_cli(wt1, "add", "--draft", "--title", "链头遗留项", "--slug", "head_followup")
    assert head_draft.returncode == 0, head_draft.stdout + head_draft.stderr
    _fill_draft_background(wt1 / "docs/tasks/t0004_head_followup/task.md", {"t0000 遗留": "t0001 遗留"})
    git_in(wt1, "add", "docs/tasks/t0004_head_followup")
    assert finish_cli(wt1, "t0001", "w1", m1).returncode == 0
    assert _task_cli(git_repo, "run-close", "t0001", "--owner-id", "w1", "--result", "done").returncode == 0
    assert _draft_sources(git_repo) == {"t0004": "branch"}

    # 从链头 t0001_alpha 启动链尾 t0002
    b2 = _task_cli(git_repo, "run-begin", "t0002", "--owner-id", "w2", "--base", "t0001_alpha")
    assert b2.returncode == 0, b2.stdout + b2.stderr
    wt2 = Path(json.loads(b2.stdout)["worktree"])
    m2 = prepare_finish(wt2, "t0002", "beta", mutate=lambda tree: (tree / "chain2.txt").write_text("2\n", encoding="utf-8"))
    t2_dir = wt2 / "docs/tasks/t0002_beta"
    t2_prog = t2_dir / "progress.md"
    _inject_structured_finding(t2_dir / "review_code.md", "t0002_code_f0001", "链尾后续优化")
    fm2, _ = parse_front_matter(t2_prog)
    scope2 = review_scope_fingerprint(fm2["diff_anchor"], "docs/tasks/t0002_beta", repo_root=wt2)

    assert _task_cli(wt2, "add", "--draft", "--kind", "entry", "--title", "链尾遗留项", "--slug", "chain_followup").returncode == 0
    assert _draft_sources(git_repo) == {"t0004": "worktree", "t0005": "worktree"}
    t5_dir = wt2 / "docs/tasks/t0005_chain_followup"
    _fill_draft_background(t5_dir / "task.md", {"t0000 遗留": "t0002 遗留"})
    t2_prog.write_text(
        t2_prog.read_text(encoding="utf-8").replace(
            "|t0000_code_f0000|critical/important/minor|已修/遗留/撤回|一句话|文件:行 / tNNNN|",
            "|t0002_code_f0001|minor|遗留|链尾遗留转入草稿 t0005|t0005|",
        ),
        encoding="utf-8",
    )
    git_in(wt2, "add", "docs/tasks/t0005_chain_followup")
    fm2_after, _ = parse_front_matter(t2_prog)
    assert review_scope_fingerprint(fm2_after["diff_anchor"], "docs/tasks/t0002_beta", repo_root=wt2) == scope2
    assert finish_cli(wt2, "t0002", "w2", m2).returncode == 0
    assert _task_cli(git_repo, "run-close", "t0002", "--owner-id", "w2", "--result", "done").returncode == 0
    assert _draft_sources(git_repo) == {"t0004": "branch", "t0005": "branch"}

    # 无参 integrate 折叠为链尾 t0002_beta（不单独列出链头 t0001_alpha）
    candidates = _task_cli(git_repo, "integrate")
    assert candidates.returncode == 0, candidates.stderr
    assert "t0002_beta（链：t0001_alpha -> t0002_beta）" in candidates.stdout
    assert "\n- t0001_alpha\n" not in candidates.stdout

    assert _task_cli(git_repo, "integrate", "t0002").returncode == 0
    assert _task_cli(git_repo, "integrate", "t0002", "--continue").returncode == 0
    assert git_in(git_repo, "branch", "--list", "t0001_alpha").stdout.strip() == ""
    assert git_in(git_repo, "branch", "--list", "t0002_beta").stdout.strip() == ""
    fm5, _ = parse_front_matter(git_repo / "docs/tasks/t0005_chain_followup/progress.md")
    assert fm5["status"] == "draft"
    h2 = json.loads(git_in(git_repo, "show", "HEAD:docs/tasks/t0002_beta/handoff.json").stdout)
    assert h2["follow_up_tasks"] == ["t0005"]


def test_main_status_takes_precedence_over_inherited_draft(git_repo: Path) -> None:
    added = _task_cli(git_repo, "add", "--draft", "--slug", "main_draft", "--title", "主干草稿")
    assert added.returncode == 0, added.stdout + added.stderr
    git_in(git_repo, "add", "docs/tasks/t0004_main_draft")
    git_in(git_repo, "commit", "-m", "docs: add draft on main")
    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", "worker-main-status")
    assert begun.returncode == 0, begun.stdout + begun.stderr
    wt = Path(json.loads(begun.stdout)["worktree"])
    try:
        parked = _task_cli(git_repo, "park", "t0004", "--reason", "等待后续排期")
        assert parked.returncode == 0, parked.stdout + parked.stderr
        assert _draft_sources(wt) == {"t0004": "worktree"}
        assert _draft_sources(git_repo) == {}
        listed = _task_cli(git_repo, "list", "--status", "parked", "--json")
        assert listed.returncode == 0, listed.stdout + listed.stderr
        tasks = json.loads(listed.stdout)["tasks"]
        assert [(task["tid"], task["source"]) for task in tasks] == [("t0004", "main")]
    finally:
        git_in(git_repo, "worktree", "remove", "--force", str(wt))


def test_effective_views_report_corrupt_followup_without_blame_on_owner(git_repo: Path) -> None:
    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", "worker-corrupt-followup")
    assert begun.returncode == 0, begun.stdout + begun.stderr
    wt = Path(json.loads(begun.stdout)["worktree"])
    try:
        added = _task_cli(wt, "add", "--draft", "--slug", "good_followup", "--title", "可查看草稿")
        assert added.returncode == 0, added.stdout + added.stderr
        bad_task = wt / "docs/tasks/t0005_bad_followup"
        bad_task.mkdir()
        (bad_task / "task.md").write_text("# Task spec\n\n## 背景\n\n仍有正文。\n", encoding="utf-8")
        stale_note = wt / "docs/tasks/t0002_beta/progress.md"
        stale_note.write_text("旧 worktree 副本损坏\n", encoding="utf-8")
        unrelated = wt / "docs/tasks/notes"
        unrelated.mkdir()
        (unrelated / "README.md").touch()
        rows = _listed_tasks(git_repo)
        assert rows["t0001"]["status"] == "active"
        assert rows["t0002"]["source"] == "main" and rows["t0002"]["status"] == "todo"
        assert rows["t0004"]["status"] == "draft"
        corrupt = _listed_tasks(git_repo, "--status", "corrupt")
        assert list(corrupt) == ["t0005"] and corrupt["t0005"]["read_at"] == str(wt)
        assert "progress.md" in corrupt["t0005"]["note"]
        git_in(wt, "add", "docs/tasks")
        git_in(wt, "commit", "-m", "test: preserve damaged followup on unmerged branch")
    finally:
        git_in(git_repo, "worktree", "remove", "--force", str(wt))

    rows = _listed_tasks(git_repo)
    assert rows["t0001"]["status"] == "todo" and rows["t0002"]["status"] == "todo"
    assert rows["t0004"]["status"] == "draft" and rows["t0004"]["read_at"] == "t0001_alpha"
    assert rows["t0005"]["status"] == "corrupt" and rows["t0005"]["read_at"] == "t0001_alpha"
    for args in [("show", "t0004"), ("show", "t0004", "--ref", "t0001_alpha")]:
        shown = _task_cli(git_repo, *args)
        assert shown.returncode == 0 and "t0001_alpha:docs/tasks/t0004_good_followup/task.md" in shown.stdout
    refused = _task_cli(git_repo, "plan")
    assert refused.returncode != 0 and "t0005_bad_followup" in refused.stderr
