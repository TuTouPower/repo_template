"""Issue #114：integrate --verify 与 --continue 合并树校验一致性，以及未合入已关闭标准分支受控重开修复。"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from git_repo_support import fast_copy_repo
from repo_task.context import RepoContext
from repo_task.documents import parse_front_matter
from repo_task.ledger import ledger_read
from review_support import pass_report
from task_flow_support import finish_cli, git_in, prepare_finish


@pytest.fixture
def git_repo(tmp_path: Path, workflow_three_tasks_seed: Path, monkeypatch) -> Path:
    return fast_copy_repo(workflow_three_tasks_seed, tmp_path / "repo", tmp_path, monkeypatch)


def _task_cli(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(cwd / ".repo_template/scripts/task.py"), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


def _configure_full_gate(repo: Path, cmd_text: str) -> None:
    gi = repo / ".gitignore"
    existing_gi = gi.read_text(encoding="utf-8") if gi.exists() else ""
    if ".scratch/" not in existing_gi:
        gi.write_text(existing_gi + "\n.scratch/\n", encoding="utf-8")
    (repo / "docs/blueprint/testing.md").write_text(
        "## verification_policy\n\nproject_configured\n\n"
        "## verification_notes\n\n启用合并前设计 token 审计全量门禁。\n\n"
        f"## full_gate_cmd\n\n```bash\n{cmd_text}\n```\n\n"
        "## live_verify_guide\n\n无\n",
        encoding="utf-8",
    )
    git_in(repo, "add", ".gitignore", "docs/blueprint/testing.md")
    git_in(repo, "commit", "-m", "configure full_gate_cmd for #114")


def _write_round_review(worktree: Path, tid: str, slug: str, *, round_no: int) -> None:
    from repo_task.monitoring import review_scope_fingerprint

    task_dir = worktree / f"docs/tasks/{tid}_{slug}"
    fm, _ = parse_front_matter(task_dir / "progress.md")
    scope = review_scope_fingerprint(fm["diff_anchor"], f"docs/tasks/{tid}_{slug}", repo_root=worktree)
    spec_text = (task_dir / "task.md").read_text(encoding="utf-8")
    for name in ("review_code.md", "review_test.md"):
        existing = (task_dir / name).read_text(encoding="utf-8") if (task_dir / name).is_file() else ""
        addition = pass_report(scope, spec_text, round_no=round_no)
        (task_dir / name).write_text((existing + "\n" + addition).lstrip("\n"), encoding="utf-8")


def _build_two_member_closed_chain(git_repo: Path, owner: str) -> None:
    """构造 2 成员已关闭 standard 线性链（t0002 依赖 t0001），t0001 含设计 token 违规类。"""
    assert _task_cli(git_repo, "edit", "t0002", "--depends-on", "t0001").returncode == 0
    git_in(git_repo, "add", "docs/tasks/t0002_beta/progress.md")
    git_in(git_repo, "commit", "-m", "chore: link t0002 depends_on t0001")

    begun1 = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun1.returncode == 0, begun1.stderr
    wt1 = Path(json.loads(begun1.stdout)["worktree"])
    msg1 = prepare_finish(
        wt1, "t0001", "alpha",
        mutate=lambda r: (r / "styles.css").write_text(".box { gap: bad-token; }\n", encoding="utf-8"),
    )
    assert finish_cli(wt1, "t0001", owner, msg1).returncode == 0
    assert _task_cli(git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "done").returncode == 0

    begun2 = _task_cli(git_repo, "run-begin", "t0002", "--owner-id", owner, "--base", "t0001_alpha")
    assert begun2.returncode == 0, begun2.stderr
    wt2 = Path(json.loads(begun2.stdout)["worktree"])
    msg2 = prepare_finish(
        wt2, "t0002", "beta",
        mutate=lambda r: (r / "feature.py").write_text("FEATURE = 'ok'\n", encoding="utf-8"),
    )
    assert finish_cli(wt2, "t0002", owner, msg2).returncode == 0
    assert _task_cli(git_repo, "run-close", "t0002", "--owner-id", owner, "--result", "done").returncode == 0


def test_integrate_verify_rejects_modified_staged_tree_consistently_with_continue(
    git_repo: Path, tmp_path: Path,
) -> None:
    """Issue #114：--verify 与 --continue 共用合并树合法性校验。
    在合并暂存区修改非冲突文件后，--verify 须在执行 full_gate_cmd 前即拒绝且不签发凭证。
    """
    marker = tmp_path / "gate_ran.flag"
    _configure_full_gate(
        git_repo,
        f"touch '{marker}' && ! grep -q 'bad-token' styles.css",
    )
    _build_two_member_closed_chain(git_repo, owner="owner-chain-1")

    assert _task_cli(git_repo, "integrate", "t0002").returncode == 0

    # 1. 原样跑 --verify：执行 full_gate_cmd 并因真实缺陷失败，提示走 recovery reopen
    fail_verify = _task_cli(git_repo, "integrate", "t0002", "--verify")
    assert fail_verify.returncode != 0
    assert marker.is_file()
    assert "recovery reopen" in fail_verify.stderr
    marker.unlink()

    # 2. 在合并暂存区直接修改非冲突文件 styles.css（试图绕过 review 修复）
    (git_repo / "styles.css").write_text(".box { gap: var(--space-2); }\n", encoding="utf-8")
    git_in(git_repo, "add", "styles.css")

    # 3. --verify 必须立即以「非冲突文件偏离 Git 自动合并结果」拒绝，不执行 full_gate_cmd 且不写凭证
    bad_verify = _task_cli(git_repo, "integrate", "t0002", "--verify")
    assert bad_verify.returncode != 0
    assert "非冲突文件偏离 Git 自动合并结果" in bad_verify.stderr
    assert "styles.css" in bad_verify.stderr
    assert not marker.exists(), "非法合并树不得浪费执行 full_gate_cmd"
    receipt = git_repo / ".git/repo-task/integrate_gate.json"
    assert not receipt.exists(), "非法合并树绝不能签发验证凭证"

    # 4. --continue 给出完全一致的判定
    bad_continue = _task_cli(git_repo, "integrate", "t0002", "--continue")
    assert bad_continue.returncode != 0
    assert "非冲突文件偏离 Git 自动合并结果" in bad_continue.stderr
    assert "styles.css" in bad_continue.stderr

    git_in(git_repo, "merge", "--abort")


def test_recovery_reopen_fixes_closed_chain_head_replays_successor_and_integrates(
    git_repo: Path, tmp_path: Path,
) -> None:
    """Issue #114 完整闭环：已关闭 2 成员链全量门禁失败 -> abort -> recovery reopen 链头修复重审
    -> recovery reopen --onto 重放链尾重审 -> integrate 三阶段全绿合入主干。
    """
    _configure_full_gate(git_repo, "! grep -q 'bad-token' styles.css && grep -q \"FEATURE = 'ok'\" feature.py")
    owner = "owner-chain-2"
    _build_two_member_closed_chain(git_repo, owner=owner)

    # 1. integrate --verify 检出 t0001 样式违规 -> abort
    assert _task_cli(git_repo, "integrate", "t0002").returncode == 0
    assert _task_cli(git_repo, "integrate", "t0002", "--verify").returncode != 0

    # pending merge 未中止时禁止 reopen
    blocked_merge = _task_cli(
        git_repo, "recovery", "reopen", "t0001", "--owner-id", owner, "--reason", "未中止 merge",
    )
    assert blocked_merge.returncode != 0
    assert "MERGE_HEAD" in blocked_merge.stderr or "git merge --abort" in blocked_merge.stderr
    git_in(git_repo, "merge", "--abort")

    # 2. 受控重开链头 t0001（attempt 1 -> attempt 2，保留原 attempt 1 不可变历史）
    reopen1 = _task_cli(
        git_repo, "recovery", "reopen", "t0001",
        "--owner-id", owner, "--reason", "full_gate 样式 token 审计失败，修复 styles.css",
    )
    assert reopen1.returncode == 0, reopen1.stdout + reopen1.stderr
    assert "t0002_beta" in reopen1.stderr  # 明确提示存在待重放后继分支
    info1 = json.loads(reopen1.stdout)
    assert info1["attempt"] == 2
    assert info1["conflicts"] == []
    assert info1["downstream_branches"] == ["t0002_beta"]
    wt1 = Path(info1["worktree"])
    assert (wt1 / "styles.css").read_text(encoding="utf-8") == ".box { gap: bad-token; }\n"
    assert not (wt1 / "docs/tasks/t0001_alpha/handoff.json").exists()
    fm1, _ = parse_front_matter(wt1 / "docs/tasks/t0001_alpha/progress.md")
    assert fm1["status"] == "active" and fm1["delivery_mode"] == ""

    # 修复 styles.css -> 校验旧 Round 1 review 已失效（必须重审）
    (wt1 / "styles.css").write_text(".box { gap: var(--space-2); }\n", encoding="utf-8")
    git_in(wt1, "add", "styles.css")
    msg1_v2 = tmp_path / "msg1_v2.txt"
    msg1_v2.write_text("feat(t0001): fix design token spacing\n", encoding="utf-8")
    stale_fin = finish_cli(wt1, "t0001", owner, msg1_v2)
    assert stale_fin.returncode != 0
    assert "review_scope=stale" in stale_fin.stderr or "review 门禁未通过" in stale_fin.stderr

    # 补 Round 2 独立 review PASS -> finish -> run-close --result done
    _write_round_review(wt1, "t0001", "alpha", round_no=2)
    assert finish_cli(wt1, "t0001", owner, msg1_v2).returncode == 0
    assert _task_cli(git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "done").returncode == 0

    # 3. 若不传 --onto 直接 reopen t0002，依赖血缘守卫拒绝并提示 --onto t0001_alpha
    bad_reopen2 = _task_cli(
        git_repo, "recovery", "reopen", "t0002",
        "--owner-id", owner, "--reason", "忘记传 onto",
    )
    assert bad_reopen2.returncode != 0
    assert "--onto t0001_alpha" in bad_reopen2.stderr

    # 4. 传 --onto t0001_alpha 受控重放后继 t0002 -> 重跑 Round 2 review -> finish -> run-close
    reopen2 = _task_cli(
        git_repo, "recovery", "reopen", "t0002",
        "--owner-id", owner, "--onto", "t0001_alpha", "--reason", "前驱 t0001 修复后重放",
    )
    assert reopen2.returncode == 0, reopen2.stdout + reopen2.stderr
    info2 = json.loads(reopen2.stdout)
    assert info2["attempt"] == 2
    assert info2["conflicts"] == []
    wt2 = Path(info2["worktree"])
    assert (wt2 / "styles.css").read_text(encoding="utf-8") == ".box { gap: var(--space-2); }\n"
    assert (wt2 / "feature.py").read_text(encoding="utf-8") == "FEATURE = 'ok'\n"

    # diff_anchor 已更新到新 t0001 -> 旧 Round 1 自动失效，必须重新 review
    msg2_v2 = tmp_path / "msg2_v2.txt"
    msg2_v2.write_text("feat(t0002): replay onto fixed t0001\n", encoding="utf-8")
    assert finish_cli(wt2, "t0002", owner, msg2_v2).returncode != 0
    _write_round_review(wt2, "t0002", "beta", round_no=2)
    assert finish_cli(wt2, "t0002", owner, msg2_v2).returncode == 0
    assert _task_cli(git_repo, "run-close", "t0002", "--owner-id", owner, "--result", "done").returncode == 0

    # 5. 重新三阶段 integrate：准备 -> --verify PASS -> --continue PASS
    assert _task_cli(git_repo, "integrate", "t0002").returncode == 0
    ver_ok = _task_cli(git_repo, "integrate", "t0002", "--verify")
    assert ver_ok.returncode == 0, ver_ok.stdout + ver_ok.stderr
    assert "integrate --verify PASS t0002" in ver_ok.stdout
    cont_ok = _task_cli(git_repo, "integrate", "t0002", "--continue")
    assert cont_ok.returncode == 0, cont_ok.stdout + cont_ok.stderr

    # 校验最终主干内容、账本审计（保留 attempt 1 + attempt_reopened + attempt 2 integrated）
    assert (git_repo / "styles.css").read_text(encoding="utf-8") == ".box { gap: var(--space-2); }\n"
    assert (git_repo / "feature.py").read_text(encoding="utf-8") == "FEATURE = 'ok'\n"
    events = ledger_read(repo=RepoContext.for_root(git_repo))
    assert any(e.get("event") == "attempt_reopened" and e.get("tid") == "t0001" and e.get("attempt") == 1 for e in events)
    assert any(e.get("event") == "attempt_reopened" and e.get("tid") == "t0002" and e.get("attempt") == 1 for e in events)
    integrated = {(e["tid"], e["attempt"]) for e in events if e.get("event") == "integrated"}
    assert integrated == {("t0001", 2), ("t0002", 2)}
    audit_text = RepoContext.for_root(git_repo).audit_path.read_text(encoding="utf-8")
    assert audit_text.count("recovery_reopen") == 2

    # 6. 已 integrated 的任务严禁再次 reopen
    after_merge = _task_cli(
        git_repo, "recovery", "reopen", "t0001",
        "--owner-id", owner, "--reason", "已合入不应允许重开",
    )
    assert after_merge.returncode != 0
    assert "integrated" in after_merge.stderr or "历史不可逆" in after_merge.stderr


def test_recovery_reopen_onto_latest_main_handles_conflict_cleanly_and_integrates(
    git_repo: Path, tmp_path: Path,
) -> None:
    """Issue #114：主干并发演进与已关闭分支发生冲突时，recovery reopen --onto main 暴露原生冲突标记（无 CHERRY_PICK_HEAD），
    解决后经 review/finish/run-close/integrate 顺利闭环。
    """
    (git_repo / "shared.txt").write_text("base\n", encoding="utf-8")
    git_in(git_repo, "add", "shared.txt")
    git_in(git_repo, "commit", "-m", "add shared file")
    _configure_full_gate(git_repo, "grep -q 'combined' shared.txt")

    owner = "owner-onto-main"
    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    wt = Path(json.loads(begun.stdout)["worktree"])
    msg = prepare_finish(
        wt, "t0001", "alpha",
        mutate=lambda r: (r / "shared.txt").write_text("branch-change\n", encoding="utf-8"),
    )
    assert finish_cli(wt, "t0001", owner, msg).returncode == 0
    assert _task_cli(git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "done").returncode == 0

    # 主干修改同一行制造并发冲突
    (git_repo / "shared.txt").write_text("main-change\n", encoding="utf-8")
    git_in(git_repo, "add", "shared.txt")
    git_in(git_repo, "commit", "-m", "main edits shared")

    reopen = _task_cli(
        git_repo, "recovery", "reopen", "t0001",
        "--owner-id", owner, "--onto", "main", "--reason", "对齐最新主干解决交互冲突",
    )
    assert reopen.returncode == 0, reopen.stdout + reopen.stderr
    info = json.loads(reopen.stdout)
    assert info["conflicts"] == ["shared.txt"]
    wt2 = Path(info["worktree"])
    wt_git_dir = Path(git_in(wt2, "rev-parse", "--absolute-git-dir").stdout.strip())
    assert not (wt_git_dir / "CHERRY_PICK_HEAD").exists()
    assert "<<<<<<<" in (wt2 / "shared.txt").read_text(encoding="utf-8")

    # 解决冲突 -> 重审 Round 2 -> finish -> run-close -> integrate
    (wt2 / "shared.txt").write_text("combined: main + branch\n", encoding="utf-8")
    git_in(wt2, "add", "shared.txt")
    _write_round_review(wt2, "t0001", "alpha", round_no=2)
    msg_v2 = tmp_path / "msg_v2.txt"
    msg_v2.write_text("feat(t0001): resolve conflict onto latest main\n", encoding="utf-8")
    assert finish_cli(wt2, "t0001", owner, msg_v2).returncode == 0
    assert _task_cli(git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "done").returncode == 0

    assert _task_cli(git_repo, "integrate", "t0001").returncode == 0
    assert _task_cli(git_repo, "integrate", "t0001", "--verify").returncode == 0
    assert _task_cli(git_repo, "integrate", "t0001", "--continue").returncode == 0
    assert (git_repo / "shared.txt").read_text(encoding="utf-8") == "combined: main + branch\n"


def test_recovery_reopen_rejects_direct_task_and_active_downstream_worktree(
    git_repo: Path, tmp_path: Path,
) -> None:
    """Issue #114 边界守卫：direct 直修任务不可重开；后继分支仍有活跃 worktree 时禁止重开前驱。"""
    from test_direct_fix_flow import _prepare_direct_finish_docs

    # 1. direct 模式草稿直修完成后 -> 拒绝 reopen
    assert _task_cli(git_repo, "add", "--title", "直修边界", "--slug", "direct_guard", "--draft", "--kind", "bug").returncode == 0
    git_in(git_repo, "add", "-A")
    git_in(git_repo, "commit", "-m", "add draft for direct reopen guard")
    (git_repo / "d.py").write_text("D = 1\n", encoding="utf-8")
    git_in(git_repo, "add", "d.py")
    _prepare_direct_finish_docs(git_repo, "t0004", "direct_guard")
    dmsg = tmp_path / "dmsg.txt"
    dmsg.write_text("fix(d): direct (t0004)\n", encoding="utf-8")
    assert _task_cli(git_repo, "finish", "t0004", "--direct", "--message-file", str(dmsg)).returncode == 0

    bad_direct = _task_cli(
        git_repo, "recovery", "reopen", "t0004",
        "--owner-id", "owner-guard", "--reason", "尝试重开 direct",
    )
    assert bad_direct.returncode != 0
    assert "attempt" in bad_direct.stderr or "direct" in bad_direct.stderr

    # 2. t0001 已关闭，t0002 基于 t0001 处于 active（持有 worktree）-> 拒绝重开 t0001
    owner = "owner-guard"
    assert _task_cli(git_repo, "edit", "t0002", "--depends-on", "t0001").returncode == 0
    git_in(git_repo, "add", "docs/tasks/t0002_beta/progress.md")
    git_in(git_repo, "commit", "-m", "link dep")
    b1 = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    wt1 = Path(json.loads(b1.stdout)["worktree"])
    m1 = prepare_finish(wt1, "t0001", "alpha", mutate=lambda r: (r / "a.py").write_text("A = 1\n"))
    assert finish_cli(wt1, "t0001", owner, m1).returncode == 0
    assert _task_cli(git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "done").returncode == 0

    b2 = _task_cli(git_repo, "run-begin", "t0002", "--owner-id", owner, "--base", "t0001_alpha")
    assert b2.returncode == 0, b2.stderr

    bad_active_down = _task_cli(
        git_repo, "recovery", "reopen", "t0001",
        "--owner-id", owner, "--reason", "后继活跃时不应允许重开前驱",
    )
    assert bad_active_down.returncode != 0
    assert "活跃 worktree" in bad_active_down.stderr and "t0002_beta" in bad_active_down.stderr
