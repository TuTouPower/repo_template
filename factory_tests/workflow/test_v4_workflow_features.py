"""v4 工作流核心能力测试：rebase、批量 edit 上限、--spec 动态反查、治理白名单与黑盒防空话门禁。"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from factory_paths import FACTORY_ROOT
from git_repo_support import fast_copy_repo
from repo_task.context import RepoContext, TaskDataError
from repo_task.documents import parse_front_matter, write_front_matter
from repo_task.monitoring import classify_governance_dirty_paths, read_verification_summary
from task_flow_support import finish_cli, git_in, prepare_finish

SCRIPTS_DIR = FACTORY_ROOT / "repo/.repo_template/scripts"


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


# --- task.py rebase ---


def test_rebase_advances_diff_anchor_preserves_spec_source_and_integrates(git_repo: Path) -> None:
    owner = "owner-rebase-ok"
    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    wt = Path(json.loads(begun.stdout)["worktree"])

    fm_before, _ = parse_front_matter(wt / "docs/tasks/t0001_alpha/progress.md")
    orig_spec_sha = fm_before["spec_source_sha"]
    orig_anchor = fm_before["diff_anchor"]

    # 主干前移一个无冲突提交
    (git_repo / "main_update.txt").write_text("from main\n", encoding="utf-8")
    git_in(git_repo, "add", "main_update.txt")
    git_in(git_repo, "commit", "-m", "chore: advance main")
    new_main_sha = git_in(git_repo, "rev-parse", "HEAD").stdout.strip()
    assert new_main_sha != orig_anchor

    # 错误 owner 拒绝
    bad_owner = _task_cli(wt, "rebase", "t0001", "--owner-id", "wrong-owner")
    assert bad_owner.returncode != 0

    # 在主仓运行拒绝
    in_main = _task_cli(git_repo, "rebase", "t0001", "--owner-id", owner)
    assert in_main.returncode != 0

    # 正确 owner 在 worktree 内变基
    rebased = _task_cli(wt, "rebase", "t0001", "--owner-id", owner)
    assert rebased.returncode == 0, rebased.stdout + rebased.stderr
    assert (wt / "main_update.txt").read_text(encoding="utf-8") == "from main\n"

    fm_after, _ = parse_front_matter(wt / "docs/tasks/t0001_alpha/progress.md")
    assert fm_after["diff_anchor"] == new_main_sha
    assert fm_after["spec_source_sha"] == orig_spec_sha

    # 继续实施 -> finish -> run-close -> integrate 全链路畅通
    def mutate(root: Path) -> None:
        (root / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")

    msg = prepare_finish(wt, "t0001", "alpha", mutate=mutate)
    fin = finish_cli(wt, "t0001", owner, msg)
    assert fin.returncode == 0, fin.stdout + fin.stderr

    closed = _task_cli(git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "done")
    assert closed.returncode == 0, closed.stdout + closed.stderr

    integ = _task_cli(git_repo, "integrate", "t0001")
    assert integ.returncode == 0, integ.stdout + integ.stderr
    cont = _task_cli(git_repo, "integrate", "t0001", "--continue")
    assert cont.returncode == 0, cont.stdout + cont.stderr
    assert (git_repo / "feature.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_rebase_aborts_cleanly_on_conflict_and_restores_anchor(git_repo: Path) -> None:
    owner = "owner-rebase-conflict"
    (git_repo / "shared.txt").write_text("base\n", encoding="utf-8")
    git_in(git_repo, "add", "shared.txt")
    git_in(git_repo, "commit", "-m", "add shared")

    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    wt = Path(json.loads(begun.stdout)["worktree"])
    orig_anchor = parse_front_matter(wt / "docs/tasks/t0001_alpha/progress.md")[0]["diff_anchor"]

    # 两边改同一行制造冲突
    (wt / "shared.txt").write_text("worktree side\n", encoding="utf-8")
    (git_repo / "shared.txt").write_text("main side\n", encoding="utf-8")
    git_in(git_repo, "add", "shared.txt")
    git_in(git_repo, "commit", "-m", "main edit shared")

    # worktree 脏文件冲突 -> rebase 自动中止并恢复现场
    res = _task_cli(wt, "rebase", "t0001", "--owner-id", owner)
    assert res.returncode != 0
    assert parse_front_matter(wt / "docs/tasks/t0001_alpha/progress.md")[0]["diff_anchor"] == orig_anchor
    assert (wt / "shared.txt").read_text(encoding="utf-8") == "worktree side\n"
    assert not (Path(git_in(wt, "rev-parse", "--git-dir").stdout.strip()) / "rebase-merge").exists()


def test_rebase_rejects_task_with_depends_on_lineage(git_repo: Path) -> None:
    owner = "owner-dep"
    assert _task_cli(git_repo, "edit", "t0002", "--depends-on", "t0001").returncode == 0
    git_in(git_repo, "add", "-A")
    git_in(git_repo, "commit", "-m", "set dep")

    begun1 = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun1.returncode == 0, begun1.stderr
    wt1 = Path(json.loads(begun1.stdout)["worktree"])
    msg1 = prepare_finish(wt1, "t0001", "alpha", mutate=lambda r: (r / "a.txt").write_text("a\n"))
    assert finish_cli(wt1, "t0001", owner, msg1).returncode == 0
    assert _task_cli(git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "done").returncode == 0

    begun2 = _task_cli(git_repo, "run-begin", "t0002", "--owner-id", owner, "--base", "t0001_alpha")
    assert begun2.returncode == 0, begun2.stderr
    wt2 = Path(json.loads(begun2.stdout)["worktree"])

    res = _task_cli(wt2, "rebase", "t0002", "--owner-id", owner)
    assert res.returncode != 0
    assert "前置依赖 t0001" in res.stderr


# --- batch edit limits & --spec ---


def test_batch_edit_limits_on_todo_and_spec_aggregation(git_repo: Path) -> None:
    # 批量调整多个 todo 的 review_limit / verify_limit
    res = _task_cli(
        git_repo, "edit", "t0001", "t0002",
        "--review-limit", "8", "--verify-limit", "7",
        "--reason", "复杂跨模块改造",
    )
    assert res.returncode == 0, res.stdout + res.stderr
    for tid, slug in (("t0001", "alpha"), ("t0002", "beta")):
        fm, body = parse_front_matter(git_repo / f"docs/tasks/{tid}_{slug}/progress.md")
        assert fm["review_limit"] == "8"
        assert fm["verify_limit"] == "7"
        assert "复杂跨模块改造" in body

    # 降额拒绝、无 reason 拒绝
    assert _task_cli(git_repo, "edit", "t0001", "--review-limit", "6", "--reason", "降").returncode != 0
    assert _task_cli(git_repo, "edit", "t0001", "--review-limit", "9").returncode != 0

    # --spec 登记与 specs --json 动态聚合
    spec_dir = git_repo / "docs/specs"
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "auth.md").write_text("---\nslug: auth\nstatus: active\n---\n\n# Auth\n", encoding="utf-8")
    (spec_dir / "billing.md").write_text("---\nslug: billing\nstatus: active\n---\n\n# Billing\n", encoding="utf-8")

    assert _task_cli(git_repo, "edit", "t0001", "--spec", "auth, billing").returncode == 0
    assert _task_cli(git_repo, "add", "--title", "新鉴权", "--slug", "new_auth", "--draft", "--spec", "auth").returncode == 0

    specs_out = _task_cli(git_repo, "specs", "--json")
    assert specs_out.returncode == 0, specs_out.stderr
    specs = {item["slug"]: item for item in json.loads(specs_out.stdout)}
    assert specs["auth"]["tasks"] == ["t0001", "t0004"]
    assert specs["billing"]["tasks"] == ["t0001"]


# --- classify_governance_dirty_paths ---


def test_classify_governance_dirty_paths_allows_governance_blocks_business(git_repo: Path) -> None:
    repo = RepoContext.for_root(git_repo)
    # 1. 新建未提交的合法 draft、review、spike、finding、spec、decision、handoff 全部放行
    assert _task_cli(git_repo, "add", "--title", "草稿", "--slug", "draft_ok", "--draft").returncode == 0
    (git_repo / "docs/reviews/review_20261214_010000").mkdir(parents=True)
    (git_repo / "docs/reviews/review_20261214_010000/review_general.md").write_text("PASS\n", encoding="utf-8")
    (git_repo / "docs/spikes/s0001_probe").mkdir(parents=True)
    (git_repo / "docs/spikes/s0001_probe/report.md").write_text("# s0001\n", encoding="utf-8")
    (git_repo / "docs/findings").mkdir(parents=True, exist_ok=True)
    (git_repo / "docs/findings/d0001_fact.md").write_text("# d0001\n", encoding="utf-8")
    (git_repo / "docs/specs").mkdir(parents=True, exist_ok=True)
    (git_repo / "docs/specs/core.md").write_text("---\nslug: core\nstatus: active\n---\n\n# Core\n", encoding="utf-8")
    (git_repo / "docs/blueprint/decisions").mkdir(parents=True, exist_ok=True)
    (git_repo / "docs/blueprint/decisions/20261214_choice.md").write_text("# ADR\n", encoding="utf-8")
    (git_repo / "docs/handoff.md").write_text("# Handoff\n\n- branch: main\n", encoding="utf-8")

    res1 = classify_governance_dirty_paths(repo)
    assert res1["blocked"] == []
    assert any(p.startswith("docs/tasks/t0004_draft_ok/") for p in res1["governance"])
    assert "docs/handoff.md" in res1["governance"]
    assert "docs/specs/core.md" in res1["governance"]

    # 2. 加入业务代码脏文件 -> 立即阻断
    (git_repo / "src").mkdir(exist_ok=True)
    (git_repo / "src/app.py").write_text("x = 1\n", encoding="utf-8")
    res2 = classify_governance_dirty_paths(repo)
    assert "src/app.py" in res2["blocked"]

    # 2b. review_* 目录下混入非 .md 脚本/附件 -> 阻断（仅放行顶层 *.md 评审报告）
    (git_repo / "src/app.py").unlink()
    (git_repo / "docs/reviews/review_20261214_010000/helper.py").write_text("print(1)\n", encoding="utf-8")
    res2b = classify_governance_dirty_paths(repo)
    assert "docs/reviews/review_20261214_010000/helper.py" in res2b["blocked"]
    (git_repo / "docs/reviews/review_20261214_010000/helper.py").unlink()

    # 3. 篡改存量 task 为 active -> 阻断
    prog = git_repo / "docs/tasks/t0001_alpha/progress.md"
    fm, body = parse_front_matter(prog)
    fm["status"] = "active"
    write_front_matter(prog, fm, body)
    res3 = classify_governance_dirty_paths(repo)
    assert any(p.startswith("docs/tasks/t0001_alpha/") for p in res3["blocked"])


# --- read_verification_summary anti-empty-claim blackbox guard ---


@pytest.mark.parametrize(
    "bad_claim",
    ["无黑盒", "无", "不适用", "见单测", "已验证", "功能正常", "验证完成", "N/A", "单元测试通过"],
)
def test_read_verification_summary_rejects_empty_blackbox_claims(bad_claim: str) -> None:
    note_body = (
        f"## 收尾报告\n\n### 验收与验证\n\n- 测试：pytest tests/test_x.py 通过\n- 黑盒：{bad_claim}\n- review：PASS\n"
    )
    with pytest.raises(TaskDataError, match="黑盒"):
        read_verification_summary(note_body)


@pytest.mark.parametrize("good_claim", [
    "无运行时变更（纯文档）",
    "Playwright 实测登录页提交成功，证据 .scratch/e2e_t0001/login.png",
])
def test_read_verification_summary_accepts_real_e2e_or_pure_doc(good_claim: str) -> None:
    note_body = (
        f"## 收尾报告\n\n### 验收与验证\n\n- 测试：pytest tests/test_x.py 通过\n- 黑盒：{good_claim}\n- review：PASS\n"
    )
    summary = read_verification_summary(note_body)
    assert summary["blackbox"] == good_claim


# --- P1 #1 / P2 #5: rebase 隔离快照、部分暂存保真、共享 stash 隔离、回滚失败留证、拒绝倒退 ---


def test_rebase_preserves_partial_staging_ita_and_ignores_global_stash(git_repo: Path) -> None:
    owner = "owner-rebase-isolation"
    (git_repo / "partial.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
    git_in(git_repo, "add", "partial.txt")
    git_in(git_repo, "commit", "-m", "add partial")

    # 主仓写入一条全局 stash，验证 rebase 绝不触碰共享 stash 栈
    (git_repo / "partial.txt").write_text("user_global_stash\n", encoding="utf-8")
    git_in(git_repo, "stash", "push", "-m", "user-own-stash")
    stash_before = git_in(git_repo, "stash", "list").stdout
    assert "user-own-stash" in stash_before

    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    wt = Path(json.loads(begun.stdout)["worktree"])

    # 主干前移无冲突提交
    (git_repo / "other.txt").write_text("main advance\n", encoding="utf-8")
    git_in(git_repo, "add", "other.txt")
    git_in(git_repo, "commit", "-m", "advance main")

    # worktree 同时构造：部分暂存 + 未暂存修改 + git add -N 新文件 + 未跟踪文件
    (wt / "partial.txt").write_text("line1-staged\nline2\nline3\n", encoding="utf-8")
    git_in(wt, "add", "partial.txt")
    (wt / "partial.txt").write_text("line1-staged\nline2\nline3-unstaged\n", encoding="utf-8")
    (wt / "added_ita.py").write_text("ITA = 1\n", encoding="utf-8")
    git_in(wt, "add", "-N", "added_ita.py")
    (wt / "scratch_untracked.txt").write_text("keep untracked\n", encoding="utf-8")

    res = _task_cli(wt, "rebase", "t0001", "--owner-id", owner)
    assert res.returncode == 0, res.stdout + res.stderr

    # 校验暂存区与工作区边界完整保留
    assert "+line1-staged" in git_in(wt, "diff", "--cached", "partial.txt").stdout
    assert "+line3-unstaged" in git_in(wt, "diff", "partial.txt").stdout
    assert " A added_ita.py" in git_in(wt, "status", "--short").stdout
    assert (wt / "added_ita.py").read_text(encoding="utf-8") == "ITA = 1\n"
    assert (wt / "scratch_untracked.txt").read_text(encoding="utf-8") == "keep untracked\n"
    assert (wt / "other.txt").read_text(encoding="utf-8") == "main advance\n"
    # 全局共享 stash 完全未动，隔离快照 ref 已清理
    assert git_in(git_repo, "stash", "list").stdout == stash_before
    assert git_in(wt, "show-ref", "--verify", "refs/repo-task-rebase/t0001", check=False).returncode != 0


def test_rebase_rejects_backward_and_unrelated_onto_and_preserves_snapshot_on_rollback_failure(
    git_repo: Path, monkeypatch,
) -> None:
    import argparse
    from repo_task import lifecycle

    owner = "owner-rebase-guards"
    base_old = git_in(git_repo, "rev-parse", "HEAD").stdout.strip()
    (git_repo / "step1.txt").write_text("v1\n", encoding="utf-8")
    git_in(git_repo, "add", "step1.txt")
    git_in(git_repo, "commit", "-m", "step1")

    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    wt = Path(json.loads(begun.stdout)["worktree"])

    # P2 #5：拒绝倒退到旧提交 base_old
    backward = _task_cli(wt, "rebase", "t0001", "--owner-id", owner, "--onto", base_old)
    assert backward.returncode != 0
    assert "后继提交" in backward.stderr

    # P1 #1：构造冲突 + 注入回滚期 stash apply 失败，验证隔离快照 ref 必须保留绝不删除
    (wt / "step1.txt").write_text("wt-conflict\n", encoding="utf-8")
    (git_repo / "step1.txt").write_text("main-conflict\n", encoding="utf-8")
    git_in(git_repo, "add", "step1.txt")
    git_in(git_repo, "commit", "-m", "main conflict")

    real_git = lifecycle._git
    apply_calls = {"n": 0}

    def flaky_git(args_list, **kwargs):
        if args_list[:2] == ["stash", "apply"]:
            apply_calls["n"] += 1
            return subprocess.CompletedProcess(args_list, 1, "", "simulated apply failure")
        return real_git(args_list, **kwargs)

    monkeypatch.setattr(lifecycle, "_git", flaky_git)
    with pytest.raises(SystemExit) as exc:
        lifecycle.cmd_rebase(
            argparse.Namespace(tid="t0001", owner_id=owner, onto=None, repo=RepoContext.for_root(wt))
        )
    assert apply_calls["n"] == 2
    assert "refs/repo-task-rebase/t0001" in str(exc.value)
    assert "绝未删除" in str(exc.value)
    # 快照 ref 仍在，可完整恢复用户改动
    snap_sha = git_in(wt, "rev-parse", "--verify", "refs/repo-task-rebase/t0001").stdout.strip()
    assert snap_sha


# --- P1 #4: 修改或清空关联 spec 使已通过评审指纹失效 ---


def test_changing_or_clearing_spec_invalidates_review_scope_and_blocks_finish(git_repo: Path) -> None:
    from repo_task.monitoring import review_scope_fingerprint

    owner = "owner-spec-scope"
    spec_dir = git_repo / "docs/specs"
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "auth.md").write_text("---\nslug: auth\nstatus: active\n---\n\n# Auth\n", encoding="utf-8")
    (spec_dir / "billing.md").write_text("---\nslug: billing\nstatus: active\n---\n\n# Billing\n", encoding="utf-8")
    git_in(git_repo, "add", "docs/specs")
    git_in(git_repo, "commit", "-m", "add specs")

    assert _task_cli(git_repo, "edit", "t0001", "--spec", "auth").returncode == 0
    git_in(git_repo, "add", "-A")
    git_in(git_repo, "commit", "-m", "link auth spec")

    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    wt = Path(json.loads(begun.stdout)["worktree"])

    msg = prepare_finish(wt, "t0001", "alpha", mutate=lambda r: (r / "x.py").write_text("X = 1\n"))
    anchor = parse_front_matter(wt / "docs/tasks/t0001_alpha/progress.md")[0]["diff_anchor"]
    scope_auth = review_scope_fingerprint(anchor, "docs/tasks/t0001_alpha", repo_root=wt)

    # 切换关联 spec 为 billing -> 指纹变化，旧 PASS 失效，finish 被拒
    assert _task_cli(wt, "edit", "t0001", "--spec", "billing").returncode == 0
    scope_billing = review_scope_fingerprint(anchor, "docs/tasks/t0001_alpha", repo_root=wt)
    assert scope_billing != scope_auth
    res_stale = finish_cli(wt, "t0001", owner, msg)
    assert res_stale.returncode != 0
    assert "stale" in res_stale.stderr or "review" in res_stale.stderr

    # 清空关联 spec -> 指纹再变，仍与 auth 不同
    assert _task_cli(wt, "edit", "t0001", "--spec", "").returncode == 0
    scope_empty = review_scope_fingerprint(anchor, "docs/tasks/t0001_alpha", repo_root=wt)
    assert scope_empty not in {scope_auth, scope_billing}


def test_rebase_hardening_shadowed_delete_rollback_non_running_tag_literal_and_pass_invalidation(
    git_repo: Path, monkeypatch,
) -> None:
    """#1/#2/#3/#4/#5/#6/#7：覆盖 rebase 全套边界与数据安全回归。"""
    import argparse
    from repo_task import lifecycle
    from repo_task.monitoring import review_scope_fingerprint

    owner = "owner-rebase-hardening"
    (git_repo / "victim.txt").write_text("tracked\n", encoding="utf-8")
    git_in(git_repo, "add", "victim.txt")
    git_in(git_repo, "commit", "-m", "add victim")

    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    wt = Path(json.loads(begun.stdout)["worktree"])
    old_anchor = parse_front_matter(wt / "docs/tasks/t0001_alpha/progress.md")[0]["diff_anchor"]

    # #5：在旧提交上打同名 tag `main`，主干继续前移
    git_in(git_repo, "tag", "main", old_anchor)
    (git_repo / "advance.txt").write_text("main-v2\n", encoding="utf-8")
    git_in(git_repo, "add", "advance.txt")
    git_in(git_repo, "commit", "-m", "advance main beyond tag")
    new_main = git_in(git_repo, "rev-parse", "refs/heads/main").stdout.strip()

    # #1：staged deletion + 同路径未跟踪目录 -> 必须 fail-closed，不丢失未跟踪目录
    git_in(wt, "rm", "--cached", "victim.txt")
    (wt / "victim.txt").unlink()
    (wt / "victim.txt").mkdir()
    (wt / "victim.txt/keep.txt").write_text("precious\n", encoding="utf-8")
    res_shadow = _task_cli(wt, "rebase", "t0001", "--owner-id", owner)
    assert res_shadow.returncode != 0
    assert "同名未跟踪文件或目录" in res_shadow.stderr
    assert (wt / "victim.txt/keep.txt").read_text(encoding="utf-8") == "precious\n"
    import shutil
    shutil.rmtree(wt / "victim.txt")
    git_in(wt, "checkout", "HEAD", "--", "victim.txt")

    # #2/#3：append_audit 抛异常时，快照尚未提前删除且整体回滚至 old_anchor
    (wt / "victim.txt").write_text("user-edit\n", encoding="utf-8")
    real_audit = lifecycle.append_audit

    def boom_audit(*_a, **_kw):
        raise OSError("audit disk full")

    monkeypatch.setattr(lifecycle, "append_audit", boom_audit)
    with pytest.raises(SystemExit, match="audit disk full"):
        lifecycle.cmd_rebase(
            argparse.Namespace(tid="t0001", owner_id=owner, onto=None, repo=RepoContext.for_root(wt))
        )
    assert git_in(wt, "rev-parse", "HEAD").stdout.strip() == old_anchor
    assert (wt / "victim.txt").read_text(encoding="utf-8") == "user-edit\n"
    assert git_in(wt, "show-ref", "--verify", "refs/repo-task-rebase/t0001", check=False).returncode != 0
    monkeypatch.setattr(lifecycle, "append_audit", real_audit)

    # #6 + #5 + #7：含通配符路径 `[id].txt` 的 intent-to-add + 同名 tag `main` 下 rebase 成功，且旧 PASS 失效
    (wt / "[id].txt").write_text("literal glob\n", encoding="utf-8")
    git_in(wt, "add", "-N", "--", ":(literal)[id].txt")
    scope_before = review_scope_fingerprint(old_anchor, "docs/tasks/t0001_alpha", repo_root=wt)
    res_ok = _task_cli(wt, "rebase", "t0001", "--owner-id", owner)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert git_in(wt, "rev-parse", "HEAD").stdout.strip() == new_main
    assert (wt / "[id].txt").read_text(encoding="utf-8") == "literal glob\n"
    scope_after = review_scope_fingerprint(new_main, "docs/tasks/t0001_alpha", repo_root=wt)
    assert scope_after != scope_before

    # 删除歧义 tag 后校验 #4：blocked 非 running attempt 拒绝 rebase
    git_in(git_repo, "tag", "-d", "main")
    assert _task_cli(
        git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "blocked", "--reason", "pause"
    ).returncode == 0
    res_blocked = _task_cli(wt, "rebase", "t0001", "--owner-id", owner)
    assert res_blocked.returncode != 0
    assert "running" in res_blocked.stderr


def test_write_front_matter_many_rolls_back_earlier_files_on_replace_failure(tmp_path: Path, monkeypatch) -> None:
    """#8：批量写 front matter 中途 replace 失败时，已替换的前序文件必须完整回滚。"""
    import os
    from repo_task.documents import write_front_matter_many

    p1 = tmp_path / "p1.md"
    p2 = tmp_path / "p2.md"
    orig1 = "---\ntid: t0001\nreview_limit: 5\n---\nbody1\n"
    orig2 = "---\ntid: t0002\nreview_limit: 5\n---\nbody2\n"
    p1.write_text(orig1, encoding="utf-8")
    p2.write_text(orig2, encoding="utf-8")

    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated second replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    with pytest.raises(OSError, match="simulated second replace failure"):
        write_front_matter_many([
            (p1, {"tid": "t0001", "review_limit": "8"}, "body1\n"),
            (p2, {"tid": "t0002", "review_limit": "8"}, "body2\n"),
        ])
    assert p1.read_text(encoding="utf-8") == orig1
    assert p2.read_text(encoding="utf-8") == orig2


def test_e2e_evidence_gate_archive_on_run_close_and_integrate_verify_receipt(git_repo: Path) -> None:
    """#33/#34/#35/#37：实景 E2E 门禁 + run-close 归档防丢失 + 黑盒摘要绑定指纹 + integrate --verify 凭证。"""
    from repo_task.monitoring import review_scope_fingerprint

    owner = "owner-e2e-gate"
    gi = git_repo / ".gitignore"
    gi.write_text((gi.read_text(encoding="utf-8") if gi.exists() else "") + "\n.scratch/\n", encoding="utf-8")
    (git_repo / "docs/blueprint/testing.md").write_text(
        "## verification_policy\n\nproject_configured\n\n"
        "## verification_notes\n\n启用 full_gate_cmd 与 live_verify_guide。\n\n"
        "## full_gate_cmd\n\n```bash\ntest -f app.py\n```\n\n"
        "## live_verify_guide\n\n运行真实进程并将日志保存至 `.scratch/e2e_{tid}/`。\n",
        encoding="utf-8",
    )
    git_in(git_repo, "add", ".gitignore", "docs/blueprint/testing.md")
    git_in(git_repo, "commit", "-m", "enable full_gate_cmd and live_verify_guide")

    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    wt = Path(json.loads(begun.stdout)["worktree"])

    # 1. 非文档变更 + 纯文档黑盒声明 -> finish 拒
    msg = prepare_finish(wt, "t0001", "alpha", mutate=lambda r: (r / "app.py").write_text("RUN = True\n"))
    res_puredoc = finish_cli(wt, "t0001", owner, msg)
    assert res_puredoc.returncode != 0
    assert "纯文档" in res_puredoc.stderr

    # 2. 改成真实黑盒声明但未落盘 .scratch/e2e_t0001/ -> finish 拒
    prog = wt / "docs/tasks/t0001_alpha/progress.md"
    prog.write_text(
        prog.read_text(encoding="utf-8").replace(
            "无运行时变更（纯文档/测试夹具）",
            "CLI 真实进程运行通过，证据 .scratch/e2e_t0001/run.log",
        ),
        encoding="utf-8",
    )
    anchor = parse_front_matter(prog)[0]["diff_anchor"]
    scope1 = review_scope_fingerprint(anchor, "docs/tasks/t0001_alpha", repo_root=wt)
    for name in ("review_code.md", "review_test.md"):
        (wt / "docs/tasks/t0001_alpha" / name).unlink(missing_ok=True)
    from review_support import ensure_review_evidence
    ensure_review_evidence(wt, wt / "docs/tasks/t0001_alpha", anchor)

    res_no_dir = finish_cli(wt, "t0001", owner, msg)
    assert res_no_dir.returncode != 0
    assert ".scratch/e2e_t0001/" in res_no_dir.stderr

    # #37：PASS 后篡改 `- 黑盒：` 必须令 review_scope_fingerprint 失效
    prog.write_text(
        prog.read_text(encoding="utf-8").replace(
            "CLI 真实进程运行通过，证据 .scratch/e2e_t0001/run.log",
            "篡改后的黑盒描述 .scratch/e2e_t0001/fake.log",
        ),
        encoding="utf-8",
    )
    scope2 = review_scope_fingerprint(anchor, "docs/tasks/t0001_alpha", repo_root=wt)
    assert scope2 != scope1
    prog.write_text(
        prog.read_text(encoding="utf-8").replace(
            "篡改后的黑盒描述 .scratch/e2e_t0001/fake.log",
            "CLI 真实进程运行通过，证据 .scratch/e2e_t0001/run.log",
        ),
        encoding="utf-8",
    )

    # 3. 落盘真实证据文件 -> finish 通过
    e2e_dir = wt / ".scratch/e2e_t0001"
    e2e_dir.mkdir(parents=True)
    (e2e_dir / "run.log").write_text("RUN=True PASS\n", encoding="utf-8")
    res_fin = finish_cli(wt, "t0001", owner, msg)
    assert res_fin.returncode == 0, res_fin.stdout + res_fin.stderr

    # #33：run-close --result done 清理 worktree 前，必须把 E2E 证据归档至主仓 .scratch/e2e_t0001/attempt_1/
    res_close = _task_cli(git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "done")
    assert res_close.returncode == 0, res_close.stdout + res_close.stderr
    assert not wt.exists()
    archived = git_repo / ".scratch/e2e_t0001/attempt_1/run.log"
    assert archived.is_file() and archived.read_text(encoding="utf-8") == "RUN=True PASS\n"

    # #35：integrate 未跑 --verify 前 --continue 阻断；--verify 通过后 --continue 放行
    assert _task_cli(git_repo, "integrate", "t0001").returncode == 0
    blocked_cont = _task_cli(git_repo, "integrate", "t0001", "--continue")
    assert blocked_cont.returncode != 0
    assert "--verify" in blocked_cont.stderr

    ver = _task_cli(git_repo, "integrate", "t0001", "--verify")
    assert ver.returncode == 0, ver.stdout + ver.stderr
    assert "PASS" in ver.stdout

    cont_ok = _task_cli(git_repo, "integrate", "t0001", "--continue")
    assert cont_ok.returncode == 0, cont_ok.stdout + cont_ok.stderr


def test_integrate_3way_spec_conflict_blocks_independent_main_spec_edit(git_repo: Path) -> None:
    """#24：主干独立修改 task spec 时，A06 不得静默覆盖主干改动。"""
    from repo_task.integration import _is_pure_todo_to_done_member_conflict

    spec_dir = git_repo / "docs/specs"
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "auth.md").write_text("---\nslug: auth\nstatus: active\n---\n\n# Auth\n", encoding="utf-8")
    (spec_dir / "billing.md").write_text("---\nslug: billing\nstatus: active\n---\n\n# Billing\n", encoding="utf-8")
    git_in(git_repo, "add", "docs/specs")
    git_in(git_repo, "commit", "-m", "add specs")

    owner = "owner-3way-spec"
    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", owner)
    assert begun.returncode == 0, begun.stderr
    wt = Path(json.loads(begun.stdout)["worktree"])

    # 分支侧把 spec 改为 auth 并 finish
    assert _task_cli(wt, "edit", "t0001", "--spec", "auth").returncode == 0
    msg = prepare_finish(wt, "t0001", "alpha", mutate=lambda r: (r / "s.py").write_text("S=1\n"))
    assert finish_cli(wt, "t0001", owner, msg).returncode == 0
    assert _task_cli(git_repo, "run-close", "t0001", "--owner-id", owner, "--result", "done").returncode == 0

    repo = RepoContext.for_root(git_repo)
    # 主干未改 spec -> 允许自动消解
    assert _is_pure_todo_to_done_member_conflict(
        "t0001_alpha", ["t0001_alpha"], "docs/tasks/t0001_alpha/progress.md", repo=repo
    ) is True

    # 主干独立把 spec 改为 billing -> 必须拒绝静默覆盖
    prog = git_repo / "docs/tasks/t0001_alpha/progress.md"
    fm, body = parse_front_matter(prog)
    fm["spec"] = "billing"
    write_front_matter(prog, fm, body)
    git_in(git_repo, "add", str(prog))
    git_in(git_repo, "commit", "-m", "main edits spec independently")
    assert _is_pure_todo_to_done_member_conflict(
        "t0001_alpha", ["t0001_alpha"], "docs/tasks/t0001_alpha/progress.md", repo=repo
    ) is False


def test_governance_whitelist_blocks_stale_todo_deletions_and_loose_review_adr_spike_paths(git_repo: Path) -> None:
    """#44/#45/#46/#47/#48：阻断过期 main todo、删除操作、非规范 review/ADR/spike 文件。"""
    repo = RepoContext.for_root(git_repo)
    # #44：t0001 已在 worktree active，此时修改主仓滞后 todo 副本必须阻断
    begun = _task_cli(git_repo, "run-begin", "t0001", "--owner-id", "owner-gov")
    assert begun.returncode == 0, begun.stderr
    (git_repo / "docs/tasks/t0001_alpha/task.md").write_text("# stale edit\n", encoding="utf-8")
    res_stale = classify_governance_dirty_paths(repo)
    assert "docs/tasks/t0001_alpha/task.md" in res_stale["blocked"]
    git_in(git_repo, "checkout", "--", "docs/tasks/t0001_alpha/task.md")

    # #45：删除治理文件（D）必须阻断
    (git_repo / "docs/findings").mkdir(exist_ok=True)
    f = git_repo / "docs/findings/d0001_keep.md"
    f.write_text("# d0001\n", encoding="utf-8")
    git_in(git_repo, "add", str(f))
    git_in(git_repo, "commit", "-m", "add finding")
    f.unlink()
    res_del = classify_governance_dirty_paths(repo)
    assert "docs/findings/d0001_keep.md" in res_del["blocked"]
    git_in(git_repo, "checkout", "--", str(f))

    # #46/#47/#48：非 review_*.md/adoption_decision.md、非 YYYYMMDD ADR、spike 根目录杂文件均阻断
    (git_repo / "docs/reviews/review_20261214_010000").mkdir(parents=True, exist_ok=True)
    (git_repo / "docs/reviews/review_20261214_010000/random_notes.md").write_text("x\n", encoding="utf-8")
    (git_repo / "docs/blueprint/decisions").mkdir(parents=True, exist_ok=True)
    (git_repo / "docs/blueprint/decisions/no_date.md").write_text("x\n", encoding="utf-8")
    (git_repo / "docs/spikes/s0001_probe").mkdir(parents=True, exist_ok=True)
    (git_repo / "docs/spikes/s0001_probe/stray.txt").write_text("x\n", encoding="utf-8")
    res_strict = classify_governance_dirty_paths(repo)
    assert "docs/reviews/review_20261214_010000/random_notes.md" in res_strict["blocked"]
    assert "docs/blueprint/decisions/no_date.md" in res_strict["blocked"]
    assert "docs/spikes/s0001_probe/stray.txt" in res_strict["blocked"]

