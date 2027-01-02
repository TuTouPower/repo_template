"""主干轻量草稿直修（draft -> parked -> revive -> finish --direct）、门禁、promote/drop/rewind 端到端测试。"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from repo_services import commit_txn as commit_txn
from repo_persistence import context as ctx
from repo_persistence.markdown import parse_front_matter
from task_flow_support import _run, finish_cli, git_in, prepare_finish, run_task_cli

from repo_services import execution_service as lifecycle_execution_service


def _task_cli(cwd: Path, *args: str):
    return run_task_cli(cwd, *args)


def _fill_placeholders(text: str) -> str:
    return re.sub(r"\{[^{}\n]+\}", "已确认行为与验证", text)


def _prepare_direct_finish_docs(
    repo: Path, tid: str, slug: str, *, specs_line: str = "- specs_index: not_applicable: 低风险草稿直修"
) -> None:
    task_dir = repo / f"docs/tasks/{tid}_{slug}"
    task_md = task_dir / "task.md"
    task_md.write_text(_fill_placeholders(task_md.read_text(encoding="utf-8")), encoding="utf-8")

    prog_md = task_dir / "progress.md"
    body = prog_md.read_text(encoding="utf-8")
    body = body.replace("- 结果：全部满足 / 未满足", "- 结果：全部满足")
    body = re.sub(r"(?m)^- 测试：待执行时填写.*$", "- 测试：pytest -q -> passed", body)
    body = re.sub(
        r"(?m)^- 黑盒：待执行时填写.*$",
        "- 黑盒：CLI smoke passed",
        body,
    )
    body = re.sub(r"(?m)^- review：待执行时填写.*$", "- review：直修豁免", body)
    body = body.replace("- 待执行时填写；遗留只写引用，不复制正文", "- 完成直修变更。")
    if specs_line:
        body = body.rstrip() + f"\n\n{specs_line}\n"
    prog_md.write_text(body, encoding="utf-8")


def test_direct_fix_park_revive_and_active_spec_closure(git_repo: Path, tmp_path: Path) -> None:
    # 1. draft -> park -> revive -> finish --direct (specs_index: not_applicable)
    r_add = _task_cli(git_repo, "add", "--title", "直修边界Bug", "--slug", "direct_bug", "--draft", "--kind", "bug")
    assert r_add.returncode == 0, r_add.stdout + r_add.stderr

    r_park = _task_cli(git_repo, "park", "t0004", "--reason", "暂搁等待信号")
    assert r_park.returncode == 0, r_park.stdout + r_park.stderr
    fm4, _ = parse_front_matter(git_repo / "docs/tasks/t0004_direct_bug/progress.md")
    assert fm4["status"] == "parked" and fm4["note"] == "暂搁等待信号"

    r_revive = _task_cli(git_repo, "revive", "t0004")
    assert r_revive.returncode == 0, r_revive.stdout + r_revive.stderr
    fm4, _ = parse_front_matter(git_repo / "docs/tasks/t0004_direct_bug/progress.md")
    assert fm4["status"] == "draft" and fm4["note"] == ""

    git_in(git_repo, "add", "docs/tasks/t0004_direct_bug")
    git_in(git_repo, "commit", "-m", "chore: record draft t0004")
    head_before = git_in(git_repo, "rev-parse", "HEAD").stdout.strip()

    (git_repo / "src").mkdir(exist_ok=True)
    (git_repo / "src/direct_bug.py").write_text("FIXED = True\n", encoding="utf-8")
    git_in(git_repo, "add", "src/direct_bug.py")
    _prepare_direct_finish_docs(git_repo, "t0004", "direct_bug")

    msg1 = tmp_path / "direct_msg1.txt"
    msg1.write_text("fix(core): resolve direct bug (t0004)\n", encoding="utf-8")
    fin1 = _task_cli(git_repo, "finish", "t0004", "--direct", "--message-file", str(msg1))
    assert fin1.returncode == 0, fin1.stdout + fin1.stderr

    fm4_done, _ = parse_front_matter(git_repo / "docs/tasks/t0004_direct_bug/progress.md")
    assert fm4_done["status"] == "done" and fm4_done["delivery_mode"] == "direct"
    h4 = json.loads((git_repo / "docs/tasks/t0004_direct_bug/handoff.json").read_text(encoding="utf-8"))
    assert h4["delivery_mode"] == "direct" and h4["base_sha"] == head_before
    assert git_in(git_repo, "rev-list", "--count", f"{head_before}..HEAD").stdout.strip() == "1"
    assert git_in(git_repo, "status", "--porcelain").stdout.strip() == ""

    # 2. 关联 active spec 并通过 progress.md spec 字段完成 finish --direct
    spec_file = git_repo / "docs/specs/core.md"
    spec_file.parent.mkdir(parents=True, exist_ok=True)
    spec_file.write_text(
        "---\nslug: core\nstatus: active\n---\n\n# Core Spec\n\n核心契约。\n",
        encoding="utf-8",
    )
    git_in(git_repo, "add", "docs/specs/core.md")
    git_in(git_repo, "commit", "-m", "docs: add active core spec")

    r_add5 = _task_cli(git_repo, "add", "--title", "直修登记Spec", "--slug", "direct_spec", "--draft", "--kind", "entry", "--spec", "core")
    assert r_add5.returncode == 0, r_add5.stdout + r_add5.stderr
    git_in(git_repo, "add", "docs/tasks/t0005_direct_spec")
    git_in(git_repo, "commit", "-m", "chore: record draft t0005")

    (git_repo / "src/direct_spec.py").write_text("SPEC_FIX = True\n", encoding="utf-8")
    spec_file.write_text(
        "---\nslug: core\nstatus: active\n---\n\n# Core Spec\n\n核心契约已更新。\n",
        encoding="utf-8",
    )
    git_in(git_repo, "add", "src/direct_spec.py", "docs/specs/core.md")
    _prepare_direct_finish_docs(git_repo, "t0005", "direct_spec", specs_line="")

    msg2 = tmp_path / "direct_msg2.txt"
    msg2.write_text("fix(spec): update core spec (t0005)\n", encoding="utf-8")
    fin2 = _task_cli(git_repo, "finish", "t0005", "--direct", "--message-file", str(msg2))
    assert fin2.returncode == 0, fin2.stdout + fin2.stderr
    fm5_done, _ = parse_front_matter(git_repo / "docs/tasks/t0005_direct_spec/progress.md")
    assert fm5_done["status"] == "done" and fm5_done["delivery_mode"] == "direct"
    assert git_in(git_repo, "status", "--porcelain").stdout.strip() == ""


def test_direct_fix_guards_and_promote_drop_rewind_transitions(git_repo: Path, tmp_path: Path) -> None:
    msg = tmp_path / "guard_msg.txt"
    msg.write_text("fix: guard test\n", encoding="utf-8")

    # 1. todo 态禁止 finish --direct
    res_todo = _task_cli(git_repo, "finish", "t0001", "--direct", "--message-file", str(msg))
    assert res_todo.returncode != 0

    # 2. active 与非主仓 worktree 禁止 finish --direct
    begin = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", "worker-guard")
    assert begin.returncode == 0, begin.stdout + begin.stderr
    wt = Path(json.loads(begin.stdout)["worktree"])

    res_active = _task_cli(wt, "finish", "t0001", "--direct", "--message-file", str(msg))
    assert res_active.returncode != 0
    assert _task_cli(wt, "add", "--draft", "--kind", "bug", "--title", "WT Draft", "--slug", "wt_draft").returncode == 0
    res_wt_draft = _task_cli(wt, "finish", "t0004", "--direct", "--message-file", str(msg))
    assert res_wt_draft.returncode != 0

    # 清理 t0001 现场，测试主仓非默认分支禁止 finish --direct
    close_res = _task_cli(git_repo, "run-close", "t0001", "--owner-id", "worker-guard", "--result", "blocked", "--reason", "test")
    assert close_res.returncode == 0, close_res.stdout + close_res.stderr
    git_in(git_repo, "worktree", "remove", "--force", str(wt))
    git_in(git_repo, "branch", "-D", "t0001_alpha")
    fm_t1_back, _ = parse_front_matter(git_repo / "docs/tasks/t0001_alpha/progress.md")
    assert fm_t1_back["status"] == "todo"

    assert _task_cli(git_repo, "add", "--draft", "--kind", "entry", "--title", "转换验证", "--slug", "lifecycle_t4").returncode == 0
    git_in(git_repo, "add", "docs/tasks/t0004_lifecycle_t4")
    git_in(git_repo, "commit", "-m", "chore: commit t0004 draft")

    git_in(git_repo, "checkout", "-b", "feature/non_default")
    res_branch = _task_cli(git_repo, "finish", "t0004", "--direct", "--message-file", str(msg))
    assert res_branch.returncode != 0
    git_in(git_repo, "checkout", "main")
    git_in(git_repo, "branch", "-D", "feature/non_default")

    # 3. promote --scaffold -> 填实契约 -> promote -> drop --resolution -> rewind --to draft/todo
    scaf = _task_cli(git_repo, "promote", "t0004", "--scaffold")
    assert scaf.returncode == 0, scaf.stdout + scaf.stderr
    fm_scaf, _ = parse_front_matter(git_repo / "docs/tasks/t0004_lifecycle_t4/progress.md")
    assert fm_scaf["status"] == "draft"
    spec_path = git_repo / "docs/tasks/t0004_lifecycle_t4/task.md"
    spec_text = spec_path.read_text(encoding="utf-8")
    assert "## 契约区" in spec_text and "## 上下文区" in spec_text
    filled = (
        spec_text.replace("- 关联 spec：{spec 路径；无关联写“无”}", "- 关联 spec：无")
        .replace("- 来源：{来源 tid / finding_id；无外部来源写「无」}", "- 来源：无")
        .replace("AC-0000：", "AC-0001：")
        .replace("- AC-0000：{不可测原因与替代验证方式}", "- 全部 AC 可自动测试")
    )
    spec_path.write_text(_fill_placeholders(filled), encoding="utf-8")
    prog_path = git_repo / "docs/tasks/t0004_lifecycle_t4/progress.md"
    prog_path.write_text(
        prog_path.read_text(encoding="utf-8").rstrip() + "\n\n- specs_index: not_applicable: 测试契约升级\n",
        encoding="utf-8",
    )

    prom = _task_cli(git_repo, "promote", "t0004", "--review-level", "full")
    assert prom.returncode == 0, prom.stdout + prom.stderr
    fm_todo, _ = parse_front_matter(prog_path)
    assert fm_todo["status"] == "todo" and fm_todo["review_level"] == "full"

    drp = _task_cli(git_repo, "drop", "t0004", "--resolution", "duplicate", "--reason", "与已有方案重复")
    assert drp.returncode == 0, drp.stdout + drp.stderr
    fm_drp, _ = parse_front_matter(prog_path)
    assert fm_drp["status"] == "dropped" and fm_drp["resolution"] == "duplicate"

    rw_draft = _task_cli(git_repo, "rewind", "t0004", "--to", "draft", "--yes", "--reason", "重开降回草稿")
    assert rw_draft.returncode == 0, rw_draft.stdout + rw_draft.stderr
    fm_rw_d, _ = parse_front_matter(prog_path)
    assert fm_rw_d["status"] == "draft" and fm_rw_d["resolution"] == "" and fm_rw_d["review_level"] == ""

    assert _task_cli(git_repo, "drop", "t0004", "--resolution", "obsolete", "--reason", "暂不需要").returncode == 0
    rw_todo = _task_cli(git_repo, "rewind", "t0004", "--to", "todo", "--yes", "--reason", "重新排期")
    assert rw_todo.returncode == 0, rw_todo.stdout + rw_todo.stderr
    fm_rw_t, _ = parse_front_matter(prog_path)
    assert fm_rw_t["status"] == "todo" and fm_rw_t["resolution"] == "" and fm_rw_t["review_level"] == "full"

    # 4. P2 #9：draft 禁止先 edit --review-level，须填完契约后直接 promote --review-level single
    assert _task_cli(git_repo, "add", "--draft", "--kind", "entry", "--title", "单轮审直晋", "--slug", "promote_single").returncode == 0
    assert _task_cli(git_repo, "promote", "t0005", "--scaffold").returncode == 0
    edit_draft = _task_cli(git_repo, "edit", "t0005", "--review-level", "single", "--reason", "test")
    assert edit_draft.returncode != 0
    spec5 = git_repo / "docs/tasks/t0005_promote_single/task.md"
    filled5 = (
        spec5.read_text(encoding="utf-8")
        .replace("- 关联 spec：{spec 路径；无关联写“无”}", "- 关联 spec：无")
        .replace("- 来源：{来源 tid / finding_id；无外部来源写「无」}", "- 来源：无")
        .replace("AC-0000：", "AC-0001：")
        .replace("- AC-0000：{不可测原因与替代验证方式}", "- 全部 AC 可自动测试")
    )
    spec5.write_text(_fill_placeholders(filled5), encoding="utf-8")
    prog5 = git_repo / "docs/tasks/t0005_promote_single/progress.md"
    prog5.write_text(
        prog5.read_text(encoding="utf-8").rstrip() + "\n\n- specs_index: not_applicable: 单轮评审草稿晋升测试\n",
        encoding="utf-8",
    )
    prom_single = _task_cli(git_repo, "promote", "t0005", "--review-level", "single")
    assert prom_single.returncode == 0, prom_single.stdout + prom_single.stderr
    fm5, _ = parse_front_matter(prog5)
    assert fm5["status"] == "todo" and fm5["review_level"] == "single"


def _seed_committed_direct_draft(
    repo: Path, tid: str = "t0004", slug: str = "direct_txn", *, stage_code: bool = True
) -> Path:
    assert _task_cli(repo, "add", "--title", "直修事务样本", "--slug", slug, "--draft", "--kind", "bug").returncode == 0
    git_in(repo, "add", f"docs/tasks/{tid}_{slug}")
    git_in(repo, "commit", "-m", f"chore: commit draft {tid}")
    if stage_code:
        (repo / "src").mkdir(exist_ok=True)
        (repo / "src" / f"{slug}.py").write_text(f"{tid.upper()} = True\n", encoding="utf-8")
        git_in(repo, "add", f"src/{slug}.py")
        _prepare_direct_finish_docs(repo, tid, slug)
    msg = repo.parent / f"{tid}_msg.txt"
    msg.write_text(f"fix(core): {slug} ({tid})\n", encoding="utf-8")
    return msg


def test_finish_rejects_in_progress_merge_head_direct_and_standard(git_repo: Path, tmp_path: Path) -> None:
    """P1 #3：进行中的 MERGE_HEAD 在 --direct 与标准 worktree finish 均于写入前零写入拒绝。"""
    # 准备支线提交，供后续制造未提交的无冲突 MERGE_HEAD
    git_in(git_repo, "checkout", "-b", "other_side")
    (git_repo / "unrelated_side.txt").write_text("from other\n", encoding="utf-8")
    git_in(git_repo, "add", "unrelated_side.txt")
    git_in(git_repo, "commit", "-m", "chore: unrelated side commit")
    git_in(git_repo, "checkout", "main")

    msg = _seed_committed_direct_draft(git_repo, "t0004", "merge_guard", stage_code=False)
    git_in(git_repo, "merge", "--no-commit", "--no-ff", "other_side")
    (git_repo / "src").mkdir(exist_ok=True)
    (git_repo / "src/merge_guard.py").write_text("T0004 = True\n", encoding="utf-8")
    git_in(git_repo, "add", "src/merge_guard.py")
    _prepare_direct_finish_docs(git_repo, "t0004", "merge_guard")
    git_dir = Path(git_in(git_repo, "rev-parse", "--absolute-git-dir").stdout.strip())
    assert (git_dir / "MERGE_HEAD").exists()

    head_before = git_in(git_repo, "rev-parse", "HEAD").stdout.strip()
    blocked_direct = _task_cli(git_repo, "finish", "t0004", "--direct", "--message-file", str(msg))
    assert blocked_direct.returncode != 0
    assert "MERGE_HEAD" in blocked_direct.stderr
    assert git_in(git_repo, "rev-parse", "HEAD").stdout.strip() == head_before
    fm4, _ = parse_front_matter(git_repo / "docs/tasks/t0004_merge_guard/progress.md")
    assert fm4["status"] == "draft"
    assert not (git_repo / "docs/tasks/t0004_merge_guard/handoff.json").exists()
    assert commit_txn.load(git_repo) is None
    git_in(git_repo, "merge", "--abort")
    git_in(git_repo, "reset", "--hard", "HEAD")

    # 标准 worktree 存在 MERGE_HEAD 同样在写入前拒绝
    begin = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", "worker-merge")
    assert begin.returncode == 0, begin.stdout + begin.stderr
    wt = Path(json.loads(begin.stdout)["worktree"])
    git_in(wt, "merge", "--no-commit", "--no-ff", "other_side")
    wt_msg = prepare_finish(
        wt, "t0001", "alpha",
        mutate=lambda tree: (tree / "alpha_work.txt").write_text("alpha\n", encoding="utf-8"),
    )
    blocked_std = finish_cli(wt, "t0001", "worker-merge", wt_msg)
    assert blocked_std.returncode != 0
    assert "MERGE_HEAD" in blocked_std.stderr
    fm1, _ = parse_front_matter(wt / "docs/tasks/t0001_alpha/progress.md")
    assert fm1["status"] == "active"
    assert not (wt / "docs/tasks/t0001_alpha/handoff.json").exists()


def test_direct_finish_timeout_and_crash_recovery_semantics(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #2 + P2 #10：直修支持提交前超时回滚、预提交中断恢复、提交后核验清理与快照损坏拒绝。"""
    msg = _seed_committed_direct_draft(git_repo, "t0004", "direct_recover")
    anchor = git_in(git_repo, "rev-parse", "HEAD").stdout.strip()
    orig_index_tree = git_in(git_repo, "write-tree").stdout.strip()
    orig_progress = (git_repo / "docs/tasks/t0004_direct_recover/progress.md").read_text(encoding="utf-8")

    # 1. 提交超时（HEAD 未前进）-> 精确回滚 progress/handoff/index，原暂存业务改动完整保留
    real_run_commit = commit_txn.run_git_commit
    monkeypatch.setattr(
        commit_txn, "run_git_commit",
        lambda worktree, message_file, timeout=600: subprocess.CompletedProcess(
            args=["git", "commit"], returncode=1, stdout="", stderr="git commit 超时"
        ),
    )
    with pytest.raises(SystemExit) as exc1:
        lifecycle_execution_service.cmd_finish(argparse.Namespace(
            tid="t0004", direct=True, owner_id=None, message_file=str(msg),
            repo=ctx.RepoContext.for_root(git_repo),
        ))
    monkeypatch.setattr(commit_txn, "run_git_commit", real_run_commit)
    assert "finish 自身写入已全部回滚" in str(exc1.value.code)
    assert git_in(git_repo, "rev-parse", "HEAD").stdout.strip() == anchor
    assert git_in(git_repo, "write-tree").stdout.strip() == orig_index_tree
    assert (git_repo / "docs/tasks/t0004_direct_recover/progress.md").read_text(encoding="utf-8") == orig_progress
    assert not (git_repo / "docs/tasks/t0004_direct_recover/handoff.json").exists()
    assert commit_txn.load(git_repo) is None

    # 2. 模拟「写入+暂存完成但未提交前强杀」：持久 journal 与半写现场留在主仓
    task_rel = "docs/tasks/t0004_direct_recover"
    txn = commit_txn.begin(
        git_repo, tid="t0004", attempt=0, execution_id="", branch="main",
        diff_anchor=anchor, review_scope="", task_rel=task_rel,
        message_file=str(msg), delivery_mode="direct",
    )
    commit_txn.write_file(
        git_repo, txn, ctx.PROGRESS_FILE,
        orig_progress.replace('status: "draft"', 'status: "done"').replace('delivery_mode: ""', 'delivery_mode: "direct"'),
    )
    commit_txn.write_file(
        git_repo, txn, "handoff.json",
        json.dumps({"tid": "t0004", "status": "done", "delivery_mode": "direct", "base_sha": anchor}) + "\n",
    )
    commit_txn.stage(git_repo, txn)

    state_before = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0004").stdout)
    assert state_before["phase"] == "finish_txn_rollback_safe"
    assert "finish --direct" in state_before["action"]

    # 2b. 若快照副本被损坏，则判 unknown 并禁止盲目重跑（P2 #10 检查 recovery inspect 提示）
    snap_prog = commit_txn.txn_dir(git_repo) / commit_txn.FILES_DIR / ctx.PROGRESS_FILE
    saved_snap = snap_prog.read_bytes()
    snap_prog.write_bytes(saved_snap + b"corrupt")
    state_corrupt = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0004").stdout)
    assert state_corrupt["phase"] == "finish_txn_unknown"
    blocked_corrupt = _task_cli(git_repo, "finish", "t0004", "--direct", "--message-file", str(msg))
    assert blocked_corrupt.returncode != 0
    assert "recovery inspect t0004" in blocked_corrupt.stderr
    assert "task.py recovery t0004" not in blocked_corrupt.stderr
    snap_prog.write_bytes(saved_snap)

    # 3. 修复/恢复后重跑 finish --direct -> 幂等回滚中断事务并完成正常提交
    fin_ok = _task_cli(git_repo, "finish", "t0004", "--direct", "--message-file", str(msg))
    assert fin_ok.returncode == 0, fin_ok.stdout + fin_ok.stderr
    assert "已幂等回滚上次中断的提交事务" in fin_ok.stderr
    assert commit_txn.load(git_repo) is None
    committed_sha = git_in(git_repo, "rev-parse", "HEAD").stdout.strip()
    assert git_in(git_repo, "rev-list", "--count", f"{anchor}..HEAD").stdout.strip() == "1"

    # 4. 模拟「提交已产生但清理前中断」：recovery inspect 报 finish_txn=committed，recovery txn-clear 可验树清理
    txn_after = {
        "version": commit_txn.JOURNAL_VERSION,
        "delivery_mode": "direct",
        "tid": "t0004",
        "attempt": 0,
        "execution_id": "",
        "branch": "main",
        "diff_anchor": anchor,
        "review_scope": "",
        "task_rel": task_rel,
        "message_file": str(msg),
        "original_head": anchor,
        "original_index_tree": orig_index_tree,
        "index_existed": True,
        "files": {},
        "phase": "committed",
        "expected_tree": git_in(git_repo, "rev-parse", "HEAD^{tree}").stdout.strip(),
        "expected_files": {},
        "pending_files": {},
        "pending_tree": "",
    }
    tdir = commit_txn.txn_dir(git_repo)
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / commit_txn.JOURNAL).write_text(json.dumps(txn_after, ensure_ascii=False), encoding="utf-8")

    state_after = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0004").stdout)
    assert state_after["phase"] == "integrated_or_terminal"
    assert state_after["finish_txn"] == "committed"
    assert "recovery txn-clear t0004" in state_after["action"]

    cleared = _task_cli(git_repo, "recovery", "txn-clear", "t0004")
    assert cleared.returncode == 0, cleared.stdout + cleared.stderr
    assert "已清理" in cleared.stdout
    assert commit_txn.load(git_repo) is None

    # 5. 下游 todo 依赖已 direct 完成的 t0004：能解析其直修提交 SHA 并成功 run-begin
    assert _task_cli(git_repo, "edit", "t0002", "--depends-on", "t0004").returncode == 0
    git_in(git_repo, "add", "docs/tasks/t0002_beta/progress.md")
    git_in(git_repo, "commit", "-m", "chore: link t0002 -> t0004")
    begin_t2 = _task_cli(git_repo, "run-begin", "t0002", "--owner-id", "worker-dep")
    assert begin_t2.returncode == 0, begin_t2.stdout + begin_t2.stderr
    wt2 = Path(json.loads(begin_t2.stdout)["worktree"])
    fm2, _ = parse_front_matter(wt2 / "docs/tasks/t0002_beta/progress.md")
    assert fm2["diff_anchor"] == git_in(git_repo, "rev-parse", "HEAD").stdout.strip()
    assert git_in(git_repo, "merge-base", "--is-ancestor", committed_sha, fm2["diff_anchor"]).returncode == 0


def test_impl_note_append_and_finish_direct_pass_precommit_md_format_hook(
    git_repo: Path, tmp_path: Path,
) -> None:
    """审阅 #1：_append_impl_note_entry 保持列表前置空行，安装 pre-commit hook 时 finish --direct 不漂移回滚。"""
    from repo_persistence import markdown_format as mdf
    from factory_paths import FACTORY_ROOT

    if not mdf.find_md_kx():
        pytest.skip("md_kx 不可用")

    # 拷贝仓根 .md_kx.toml 并启用真实 pre-commit / commit-msg hooks
    (git_repo / ".md_kx.toml").write_text(
        (FACTORY_ROOT / ".md_kx.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    git_in(git_repo, "add", ".md_kx.toml")
    git_in(git_repo, "commit", "-m", "chore: add .md_kx.toml")
    git_in(git_repo, "config", "core.hooksPath", ".repo_template/hooks")

    # 1. 新建 draft，仅由 park -> revive -> finish --direct 触发多次 _append_impl_note_entry
    assert _task_cli(git_repo, "add", "--title", "直修格式检查", "--slug", "direct_fmt", "--draft").returncode == 0
    assert _task_cli(git_repo, "park", "t0004", "--reason", "等待复现").returncode == 0
    prog_rel = "docs/tasks/t0004_direct_fmt/progress.md"
    assert mdf.format_paths([prog_rel], check=True, repo=ctx.RepoContext.for_root(git_repo)) == []

    assert _task_cli(git_repo, "revive", "t0004").returncode == 0
    assert mdf.format_paths([prog_rel], check=True, repo=ctx.RepoContext.for_root(git_repo)) == []

    # 直接以初始模板「无」的另一个 draft 验证首次追加（finish --direct 直接写入实施笔记）
    assert _task_cli(git_repo, "add", "--title", "首次追加笔记", "--slug", "first_note", "--draft").returncode == 0
    git_in(git_repo, "add", "docs/tasks/t0004_direct_fmt", "docs/tasks/t0005_first_note")
    commit_draft = git_in(git_repo, "commit", "-m", "chore: record drafts t0004 and t0005")
    assert commit_draft.returncode == 0, commit_draft.stdout + commit_draft.stderr

    (git_repo / "src").mkdir(exist_ok=True)
    (git_repo / "src/first_note.py").write_text("OK = True\n", encoding="utf-8")
    git_in(git_repo, "add", "src/first_note.py")
    _prepare_direct_finish_docs(git_repo, "t0005", "first_note")

    msg = tmp_path / "direct_fmt_msg.txt"
    msg.write_text("fix(core): keep blank line before impl note list (t0005)\n", encoding="utf-8")
    fin = _task_cli(git_repo, "finish", "t0005", "--direct", "--message-file", str(msg))
    assert fin.returncode == 0, fin.stdout + fin.stderr
    assert mdf.format_paths(
        ["docs/tasks/t0005_first_note/progress.md"],
        check=True,
        repo=ctx.RepoContext.for_root(git_repo),
    ) == []


def test_park_revive_and_unscheduled_edit_reject_stale_primary_copy(git_repo: Path) -> None:
    """审阅 #9：main 副本为 draft/parked 但被未合并分支覆盖时，park/revive/edit 均拒绝操作过期副本。"""
    assert _task_cli(git_repo, "add", "--title", "过期草稿", "--slug", "stale_draft", "--draft").returncode == 0
    assert _task_cli(git_repo, "add", "--title", "过期暂搁", "--slug", "stale_parked", "--draft").returncode == 0
    assert _task_cli(git_repo, "park", "t0005", "--reason", "原暂搁理由").returncode == 0
    git_in(git_repo, "add", "docs/tasks/t0004_stale_draft", "docs/tasks/t0005_stale_parked")
    git_in(git_repo, "commit", "-m", "chore: seed draft t0004 and parked t0005")

    # 在各自未合并分支上推进状态，使 main 副本成为过期副本
    for tid, slug, new_status in (
        ("t0004", "stale_draft", "done"),
        ("t0005", "stale_parked", "done"),
    ):
        branch = f"{tid}_{slug}"
        git_in(git_repo, "checkout", "-b", branch)
        prog = git_repo / f"docs/tasks/{tid}_{slug}/progress.md"
        text = prog.read_text(encoding="utf-8")
        text = re.sub(r'^status:\s*".*"$', f'status: "{new_status}"', text, flags=re.M)
        text = re.sub(r'^delivery_mode:\s*".*"$', 'delivery_mode: "direct"', text, flags=re.M)
        text = re.sub(r'^note:\s*".*"$', 'note: ""', text, flags=re.M)
        prog.write_text(text, encoding="utf-8")
        git_in(git_repo, "add", str(prog))
        git_in(git_repo, "commit", "-m", f"chore: advance {tid} on branch")
        git_in(git_repo, "checkout", "main")

    r_park = _task_cli(git_repo, "park", "t0004", "--reason", "不应成功")
    assert r_park.returncode != 0
    assert "滞后" in r_park.stderr or "未合并分支" in r_park.stderr

    r_edit_draft = _task_cli(git_repo, "edit", "t0004", "--title", "新标题")
    assert r_edit_draft.returncode != 0
    assert "过期状态" in r_edit_draft.stderr or "滞后" in r_edit_draft.stderr

    r_revive = _task_cli(git_repo, "revive", "t0005")
    assert r_revive.returncode != 0
    assert "滞后" in r_revive.stderr or "未合并分支" in r_revive.stderr

    r_edit_parked = _task_cli(git_repo, "edit", "t0005", "--note", "新理由")
    assert r_edit_parked.returncode != 0
    assert "过期状态" in r_edit_parked.stderr or "滞后" in r_edit_parked.stderr

    fm4, _ = parse_front_matter(git_repo / "docs/tasks/t0004_stale_draft/progress.md")
    fm5, _ = parse_front_matter(git_repo / "docs/tasks/t0005_stale_parked/progress.md")
    assert fm4["status"] == "draft" and fm4["title"] == "过期草稿"
    assert fm5["status"] == "parked" and fm5["note"] == "原暂搁理由"


def test_direct_fix_requires_e2e_evidence_when_live_verify_guide_configured(git_repo: Path, tmp_path: Path) -> None:
    """#34/#65：配置 live_verify_guide 时，直修非文档改动缺 .scratch/e2e_{tid}/ 或填纯文档声明必须阻断，补齐真证据后放行。"""
    gi = git_repo / ".gitignore"
    gi.write_text((gi.read_text(encoding="utf-8") if gi.exists() else "") + "\n.scratch/\n", encoding="utf-8")
    (git_repo / "docs/blueprint/testing.md").write_text(
        "## verification_policy\n\nproject_configured\n\n"
        "## verification_notes\n\n启用端到端实景验效。\n\n"
        "## full_gate_cmd\n\n无\n\n"
        "## live_verify_guide\n\n运行真实 CLI 并将输出日志写入 `.scratch/e2e_{tid}/`。\n",
        encoding="utf-8",
    )
    assert _task_cli(git_repo, "add", "--title", "直修验效", "--slug", "e2e_direct", "--draft", "--kind", "bug").returncode == 0
    git_in(git_repo, "add", "-A")
    git_in(git_repo, "commit", "-m", "enable live_verify_guide and add draft")

    (git_repo / "src").mkdir(exist_ok=True)
    (git_repo / "src/runtime.py").write_text("VAL = 42\n", encoding="utf-8")
    git_in(git_repo, "add", "src/runtime.py")
    _prepare_direct_finish_docs(git_repo, "t0004", "e2e_direct", specs_line="")

    progress = git_repo / "docs/tasks/t0004_e2e_direct/progress.md"
    progress.write_text(progress.read_text().replace("- 证据：", "- 证据：\n    - `cli_output.log`"))
    msg = tmp_path / "direct_e2e_msg.txt"
    msg.write_text("fix(runtime): enforce live e2e (t0004)\n", encoding="utf-8")

    # 1. 缺少 .scratch/e2e_t0004/ -> 拒绝
    res_missing = _task_cli(git_repo, "finish", "t0004", "--direct", "--message-file", str(msg))
    assert res_missing.returncode != 0
    assert ".scratch/e2e_t0004/" in res_missing.stderr

    # 2. 落盘真实证据文件 -> 放行
    e2e_dir = git_repo / ".scratch/e2e_t0004"
    e2e_dir.mkdir(parents=True)
    (e2e_dir / "cli_output.log").write_text("VAL=42 OK\n", encoding="utf-8")
    res_ok = _task_cli(git_repo, "finish", "t0004", "--direct", "--message-file", str(msg))
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    receipt = json.loads(progress.with_name("handoff.json").read_text())
    assert list(receipt["evidence"]) == ["cli_output.log"]


def test_direct_finish_hook_format_drift_recovers_via_audited_txn_clear_even_after_main_advances(
    git_repo: Path, tmp_path: Path,
) -> None:
    """Issue #112：直修提交期被自动格式化钩子改写致落盘 tree 漂移时：
    - finish 明确列漂移路径且不误导走 recovery unwind；
    - recovery inspect 判 finish_txn_tree_drifted（非 unknown）；
    - 默认 txn-clear 仍拦截、缺 --reason 仍拦截；
    - 即使主干随后又前进了无关提交，仍能沿第一父链追溯该直修提交；
    - recovery txn-clear --accept-tree-drift --reason ... 校验核心不变量、写审计并清理，后续直修恢复通畅。
    """
    import os
    from repo_services import commit_txn as commit_txn
    from repo_persistence.context import RepoContext

    assert _task_cli(git_repo, "add", "--title", "直修钩子漂移", "--slug", "hook_drift", "--draft", "--kind", "bug").returncode == 0
    assert _task_cli(git_repo, "add", "--title", "后续直修", "--slug", "next_direct", "--draft", "--kind", "bug").returncode == 0
    git_in(git_repo, "add", "-A")
    git_in(git_repo, "commit", "-m", "add drafts for hook drift test")

    (git_repo / "app_fix.py").write_text("FIXED = True\n", encoding="utf-8")
    git_in(git_repo, "add", "app_fix.py")
    _prepare_direct_finish_docs(git_repo, "t0004", "hook_drift")
    msg = tmp_path / "drift_msg.txt"
    msg.write_text("fix(app): direct fix with formatting hook (t0004)\n", encoding="utf-8")

    # 模拟消费仓自动格式化提交钩子：改写 progress.md 与 handoff.json 格式并重新暂存
    hook = git_repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(
        "#!/bin/sh\n"
        "set -e\n"
        "printf '\\n' >> docs/tasks/t0004_hook_drift/progress.md\n"
        "python3 -c 'import json, pathlib; p = pathlib.Path(\"docs/tasks/t0004_hook_drift/handoff.json\"); "
        "p.write_text(json.dumps(json.loads(p.read_text()), indent=4, ensure_ascii=False) + \"\\n\")'\n"
        "git add docs/tasks/t0004_hook_drift/progress.md docs/tasks/t0004_hook_drift/handoff.json\n",
        encoding="utf-8",
    )
    os.chmod(hook, 0o755)

    res = _task_cli(git_repo, "finish", "t0004", "--direct", "--message-file", str(msg))
    hook.unlink()

    assert res.returncode != 0
    assert "落盘 tree 与事务期望不一致" in res.stderr
    assert "docs/tasks/t0004_hook_drift/progress.md" in res.stderr
    assert "docs/tasks/t0004_hook_drift/handoff.json" in res.stderr
    assert "--accept-tree-drift" in res.stderr
    assert "recovery unwind" not in res.stderr
    direct_sha = git_in(git_repo, "rev-parse", "HEAD").stdout.strip()
    assert commit_txn.load(git_repo) is not None

    # recovery inspect 精准诊断为 finish_txn_tree_drifted
    insp = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0004").stdout)
    assert insp["phase"] == "finish_txn_tree_drifted"
    assert insp["finish_txn"] == "committed_tree_drifted"
    assert insp["committed_sha"] == direct_sha
    assert set(insp["drifted_paths"]) == {
        "docs/tasks/t0004_hook_drift/progress.md",
        "docs/tasks/t0004_hook_drift/handoff.json",
    }

    # 默认无参 txn-clear 与缺 reason 仍 fail-closed
    assert _task_cli(git_repo, "recovery", "txn-clear", "t0004").returncode != 0
    assert _task_cli(git_repo, "recovery", "txn-clear", "t0004", "--accept-tree-drift").returncode != 0
    assert _task_cli(git_repo, "recovery", "txn-clear", "t0004", "--reason", "only-reason").returncode != 0

    # 主干继续前进新提交：仍能沿第一父链精准定位 t0004 直修提交而不退化为 unknown
    (git_repo / "later_main.txt").write_text("subsequent main commit\n", encoding="utf-8")
    git_in(git_repo, "add", "later_main.txt")
    git_in(git_repo, "commit", "-m", "chore: advance main after drifted direct fix")

    insp_after_advance = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0004").stdout)
    assert insp_after_advance["phase"] == "finish_txn_tree_drifted"
    assert insp_after_advance["committed_sha"] == direct_sha

    # 人工核验后带 --accept-tree-drift --reason 清理并落审计
    cleared = _task_cli(
        git_repo, "recovery", "txn-clear", "t0004",
        "--accept-tree-drift", "--reason", "人工核验仅格式化改写 Markdown/JSON，测试全绿",
    )
    assert cleared.returncode == 0, cleared.stdout + cleared.stderr
    assert "已按人工核验确认接受 tree 漂移" in cleared.stdout
    assert commit_txn.load(git_repo) is None
    audit = RepoContext.for_root(git_repo).audit_path.read_text(encoding="utf-8")
    assert "finish_txn_accept_drift" in audit and "人工核验仅格式化改写 Markdown/JSON" in audit

    insp_final = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0004").stdout)
    assert insp_final["phase"] == "integrated_or_terminal"

    # 后续直修 t0005 完全畅通
    (git_repo / "next_fix.py").write_text("NEXT = 1\n", encoding="utf-8")
    git_in(git_repo, "add", "next_fix.py")
    _prepare_direct_finish_docs(git_repo, "t0005", "next_direct")
    msg5 = tmp_path / "next_msg.txt"
    msg5.write_text("fix(app): subsequent direct fix (t0005)\n", encoding="utf-8")
    res5 = _task_cli(git_repo, "finish", "t0005", "--direct", "--message-file", str(msg5))
    assert res5.returncode == 0, res5.stdout + res5.stderr


def test_direct_txn_clear_accept_drift_still_blocks_hook_core_asset_tampering(
    git_repo: Path, tmp_path: Path,
) -> None:
    """Issue #112 安全底线：若提交钩子篡改其它 task 核心资产，即使传 --accept-tree-drift 仍必须拒绝清理。"""
    import os
    from repo_services import commit_txn as commit_txn

    assert _task_cli(git_repo, "add", "--title", "直修安全底线", "--slug", "hook_tamper", "--draft", "--kind", "bug").returncode == 0
    git_in(git_repo, "add", "-A")
    git_in(git_repo, "commit", "-m", "add draft for tamper test")

    (git_repo / "ok.py").write_text("OK = 1\n", encoding="utf-8")
    git_in(git_repo, "add", "ok.py")
    _prepare_direct_finish_docs(git_repo, "t0004", "hook_tamper")
    msg = tmp_path / "tamper_msg.txt"
    msg.write_text("fix(app): direct fix (t0004)\n", encoding="utf-8")

    hook = git_repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(
        "#!/bin/sh\n"
        "printf '\\ntampered by hook\\n' >> docs/tasks/t0001_alpha/task.md\n"
        "git add docs/tasks/t0001_alpha/task.md\n",
        encoding="utf-8",
    )
    os.chmod(hook, 0o755)

    res = _task_cli(git_repo, "finish", "t0004", "--direct", "--message-file", str(msg))
    hook.unlink()
    assert res.returncode != 0

    blocked = _task_cli(
        git_repo, "recovery", "txn-clear", "t0004",
        "--accept-tree-drift", "--reason", "试图绕过核心资产保护",
    )
    assert blocked.returncode != 0
    assert "核心资产" in blocked.stderr
    assert commit_txn.load(git_repo) is not None


def test_standard_txn_clear_accept_drift_allows_process_format_but_blocks_review_scope_drift(
    git_repo: Path, tmp_path: Path,
) -> None:
    """Issue #112 标准通道边界：
    - 仅 process 文件（progress.md）被钩子改写且 review_scope 未变：允许 --accept-tree-drift 清理并继续 run-close；
    - 业务文件/task.md 被钩子改写导致 review_scope 偏离：--accept-tree-drift 仍硬拒绝，强制 recovery unwind。
    """
    import os
    from repo_services import commit_txn as commit_txn
    from task_flow_support import finish_cli, prepare_finish

    owner = "owner-std-drift"
    # Case 1: t0001 仅 progress.md 被钩子排版改写（review_scope 保持一致）
    begun1 = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun1.returncode == 0, begun1.stderr
    wt1 = Path(json.loads(begun1.stdout)["worktree"])
    msg1 = prepare_finish(wt1, "t0001", "alpha", mutate=lambda r: (r / "f1.py").write_text("X = 1\n"))

    hook = git_repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(
        "#!/bin/sh\n"
        "printf '\\n' >> docs/tasks/t0001_alpha/progress.md\n"
        "git add docs/tasks/t0001_alpha/progress.md\n",
        encoding="utf-8",
    )
    os.chmod(hook, 0o755)
    fin1 = finish_cli(wt1, "t0001", owner, msg1)
    hook.unlink()
    assert fin1.returncode != 0
    assert "progress.md" in fin1.stderr

    insp1 = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0001").stdout)
    assert insp1["phase"] == "finish_txn_tree_drifted"
    assert "docs/tasks/t0001_alpha/progress.md" in insp1["drifted_paths"]

    clear1 = _task_cli(
        git_repo, "recovery", "txn-clear", "t0001",
        "--accept-tree-drift", "--reason", "仅 progress.md 末尾空行格式化，review_scope 一致",
    )
    assert clear1.returncode == 0, clear1.stdout + clear1.stderr
    assert commit_txn.load(wt1) is None
    close1 = _task_cli(git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "done")
    assert close1.returncode == 0, close1.stdout + close1.stderr

    # Case 2: t0002 业务交付文件被钩子改写 -> review_scope 偏离 -> --accept-tree-drift 必须硬拒
    begun2 = _task_cli(git_repo, "run-begin", "t0002", "--owner-id", owner)
    assert begun2.returncode == 0, begun2.stderr
    wt2 = Path(json.loads(begun2.stdout)["worktree"])
    msg2 = prepare_finish(wt2, "t0002", "beta", mutate=lambda r: (r / "f2.py").write_text("Y = 1\n"))

    hook.write_text(
        "#!/bin/sh\n"
        "printf 'Y = 999\\n' >> f2.py\n"
        "git add f2.py\n",
        encoding="utf-8",
    )
    os.chmod(hook, 0o755)
    fin2 = finish_cli(wt2, "t0002", owner, msg2)
    hook.unlink()
    assert fin2.returncode != 0
    assert "提交内容与 review 内容不一致" in fin2.stderr

    blocked2 = _task_cli(
        git_repo, "recovery", "txn-clear", "t0002",
        "--accept-tree-drift", "--reason", "试图绕过 review_scope",
    )
    assert blocked2.returncode != 0
    assert "提交内容与 review 内容不一致" in blocked2.stderr
    assert commit_txn.load(wt2) is not None
