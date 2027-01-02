"""集成前门禁回归：DS L218 merge 血缘认领、DS L219 主干独立改写。

真实 Git 仓库，触达 verify_integrate_ready / cmd_integrate / integrate-chain 生产链路。
"""
import json

import pytest

from test_dispatch_integration import (
    git_repo, _git, _task_cli, _prepare_done, _cleanup, _identity_args,
    _read_ledger, _verify,
)
from repo_persistence.context import RepoContext, TaskDataError
from repo_persistence.markdown import parse_front_matter_text, write_front_matter

from repo_services.integration import merge as integration_merge
from repo_services.integration import start as integration_start
from repo_services.integration import verify as integration_verify

ACTIVE = "docs/tasks/t0001_alpha"


def test_claimed_merge_commit_rejects_forged_core_asset_tampering(git_repo):
    """DS L218：手工/伪造 merge 夹带核心资产篡改，认领时按自动合并一致性拒绝。

    根因修正后期望树改用 merge-tree 重算，旧「变更范围与 task 分支实现不一致」
    断言已失效并删除；伪造夹带现由「与 Git 自动合并结果不一致」门禁拦截。
    """
    identity, branch, _ = _prepare_done(git_repo, "t0001", "alpha")
    _cleanup(git_repo, "t0001", identity)
    _git(git_repo, "merge", "--no-ff", "--no-commit", "-m", "merge(t0001): t0001_alpha", branch)
    other = git_repo / "docs/tasks/t0002_beta/progress.md"
    other.write_text(other.read_text("utf-8") + "\ntampered\n", encoding="utf-8")
    _git(git_repo, "add", "docs/tasks/t0002_beta/progress.md")
    _git(git_repo, "commit", "-m", "merge(t0001): t0001_alpha")

    result = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity))
    assert result.returncode != 0
    assert "与 Git 自动合并结果不一致" in result.stderr
    assert "docs/tasks/t0002_beta/progress.md" in result.stderr
    assert not [e for e in _read_ledger(git_repo) if e["event"] == "integrated"]


def test_claimed_merge_lineage_rejects_first_parent_holding_branch_tip(git_repo):
    """DS L218：first parent 不能已含 task 分支实现，防止伪造任意主干基座。"""
    identity, branch, _ = _prepare_done(git_repo, "t0001", "alpha")
    _cleanup(git_repo, "t0001", identity)
    tip = _git(git_repo, "rev-parse", branch).stdout.strip()
    assert _git(
        git_repo, "merge", "--no-ff", "-m", "merge(t0001): t0001_alpha", branch
    ).returncode == 0
    merge = _git(git_repo, "rev-parse", "HEAD").stdout.strip()
    tree = _git(git_repo, "rev-parse", f"{merge}^{{tree}}").stdout.strip()
    # first parent 用「位于 branch tip 之上」的提交，含 task 分支实现；git 会去重相同 parent，
    # 故须另造一个 child commit 而非直接把 tip 同时作为两个 parent。
    extra = _git(
        git_repo, "commit-tree", tree, "-p", tip, "-m", "extra on branch"
    ).stdout.strip()
    forged = _git(
        git_repo, "commit-tree", tree, "-p", extra, "-p", tip,
        "-m", "merge(t0001): t0001_alpha",
    ).stdout.strip()
    _git(git_repo, "update-ref", "refs/heads/main", forged)
    with pytest.raises(TaskDataError, match="first parent 已含 task 分支实现"):
        integration_verify._validate_merge_lineage(
            forged, tip, repo=RepoContext.for_root(git_repo)
        )


def test_main_independent_rewrite_reports_command_and_continue_succeeds(git_repo):
    """DS L219：Git 干净合并的主干独立改写须区分报告并给出可执行命令，修复后 --continue 成功。"""
    identity, branch, _ = _prepare_done(git_repo, "t0001", "alpha")
    _cleanup(git_repo, "t0001", identity)
    spec = git_repo / ACTIVE / "task.md"
    spec.write_text(spec.read_text("utf-8") + "\n主干独立追加说明\n", encoding="utf-8")
    _git(git_repo, "add", ACTIVE + "/task.md")
    _git(git_repo, "commit", "-m", "main edits spec tail")
    tip_spec = _git(git_repo, "show", f"{branch}:{ACTIVE}/task.md").stdout
    command = f"git checkout {branch} -- {ACTIVE}/task.md"

    prepared = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity))
    assert prepared.returncode != 0
    assert "独立改写" in prepared.stderr and command in prepared.stderr
    assert "原生冲突" not in prepared.stderr
    assert _git(git_repo, "diff", "--name-only", "--diff-filter=U", check=False).stdout.strip() == ""

    unfixed = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity), "--continue")
    assert unfixed.returncode != 0
    assert "未取分支实现内容" in unfixed.stderr and command in unfixed.stderr

    _git(git_repo, "checkout", branch, "--", ACTIVE + "/task.md")
    finished = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity), "--continue")
    assert finished.returncode == 0, finished.stderr
    merge = _git(git_repo, "rev-parse", "HEAD").stdout.strip()
    assert _git(git_repo, "show", f"{merge}:{ACTIVE}/task.md").stdout == tip_spec


def test_main_independent_new_member_file_reports_git_rm(git_repo):
    """DS L219：主干新增、分支不存在的成员路径，修复命令为 git rm 且可走通。"""
    identity, _, _ = _prepare_done(git_repo, "t0001", "alpha")
    _cleanup(git_repo, "t0001", identity)
    extra = git_repo / ACTIVE / "main_only.md"
    extra.write_text("main independent note\n", encoding="utf-8")
    _git(git_repo, "add", ACTIVE + "/main_only.md")
    _git(git_repo, "commit", "-m", "main adds member file")

    prepared = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity))
    assert prepared.returncode != 0
    assert "独立改写" in prepared.stderr
    assert f"git rm -f -- {ACTIVE}/main_only.md" in prepared.stderr
    _git(git_repo, "rm", "-f", "--", ACTIVE + "/main_only.md")
    finished = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity), "--continue")
    assert finished.returncode == 0, finished.stderr
    assert not (git_repo / ACTIVE / "main_only.md").exists()


def test_native_merge_conflict_is_reported_as_conflict(git_repo):
    """DS L219：真原生行级冲突仍按「解决冲突并 git add」报告，不误判为主干独立改写。"""
    identity, _, _ = _prepare_done(git_repo, "t0001", "alpha")
    _cleanup(git_repo, "t0001", identity)
    spec = git_repo / ACTIVE / "task.md"
    spec.write_text(
        spec.read_text("utf-8").replace("- [ ] AC-0001", "- [ ] AC-0001 主干改写"),
        encoding="utf-8",
    )
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-m", "main edit task.md")

    prepared = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity))
    assert prepared.returncode != 0
    assert "原生冲突" in prepared.stderr
    assert "解决冲突并 git add" in prepared.stderr
    assert ACTIVE + "/task.md" in prepared.stderr
    _git(git_repo, "merge", "--abort", check=False)


# --------------------------------------------------------------------------
# Issue #111：记录 base_sha 与实现提交之间插入已合入主干的提交
# --------------------------------------------------------------------------

def _main_docs_commit(repo):
    """主干在执行期新增 docs 提交 B（改另一 task 的 spec），返回 B 的 SHA。"""
    spec = repo / "docs/tasks/t0002_beta/task.md"
    spec.write_text(spec.read_text("utf-8") + "\n主干 docs 补充说明\n", encoding="utf-8")
    _git(repo, "add", "docs/tasks/t0002_beta/task.md")
    _git(repo, "commit", "-m", "docs: main advances during execution")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _replant_tip(repo, branch, tip, new_parent):
    """把实现提交 cherry-pick 到 new_parent 上并更新分支，返回新 tip。"""
    _git(repo, "switch", "--detach", new_parent)
    picked = _git(repo, "cherry-pick", tip)
    assert picked.returncode == 0, picked.stderr
    new_tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert _git(repo, "rev-parse", f"{new_tip}^1").stdout.strip() == new_parent
    _git(repo, "branch", "-f", branch, new_tip)
    _git(repo, "switch", "main")
    return new_tip


def test_chain_first_member_with_main_intervening_commit_integrates(git_repo):
    """#111 正例：首成员实现提交 parent 为已合主干的 B、记录 base 为 B 的祖先时整链可合。

    B 改 t0002 的 spec（成员核心资产兼 scope 路径），证明核心资产与指纹校验以
    first parent 为基点，而不是误把 B 的变更归因给首成员实现提交。
    """
    first, branch, head1 = _prepare_done(git_repo, "t0001", "alpha")
    base_a = _git(git_repo, "rev-parse", f"{head1}^1").stdout.strip()
    _cleanup(git_repo, "t0001", first)
    b_sha = _main_docs_commit(git_repo)
    rebased = _replant_tip(git_repo, branch, head1, b_sha)

    second, _, _ = _prepare_done(git_repo, "t0002", "beta", base=branch)
    _cleanup(git_repo, "t0002", second)

    assert _verify(git_repo, "t0001", first["attempt"], first["execution_id"])[0] == "ready"
    assert _verify(git_repo, "t0002", second["attempt"], second["execution_id"])[0] == "ready"

    assert _task_cli(git_repo, "integrate", "t0002").returncode == 0
    finished = _task_cli(git_repo, "integrate", "t0002", "--continue")
    assert finished.returncode == 0, finished.stderr

    assert _git(git_repo, "merge-base", "--is-ancestor", b_sha, "HEAD", check=False).returncode == 0
    assert "主干 docs 补充说明" in (
        git_repo / "docs/tasks/t0002_beta/task.md"
    ).read_text("utf-8")
    integrated = [e for e in _read_ledger(git_repo) if e["event"] == "integrated"]
    assert {e["tid"] for e in integrated} == {"t0001", "t0002"}
    assert _git(git_repo, "branch", "--list", branch).stdout.strip() == ""
    # 分支清理后依赖解析仍能从主干历史定位首成员实现（parent 为 B 而非记录 base）。
    assert integration_start._dependency_implementations(
        "t0001", repo=RepoContext.for_root(git_repo)
    ) == [rebased]
    payload = json.loads((git_repo / ACTIVE / "handoff.json").read_text("utf-8"))
    assert payload["base_sha"] == base_a


def test_single_with_main_intervening_commit_integrates(git_repo):
    """#111 单体同形：记录 base 与实现提交之间多出已合主干提交时可整合。"""
    identity, branch, head1 = _prepare_done(git_repo, "t0001", "alpha")
    _cleanup(git_repo, "t0001", identity)
    b_sha = _main_docs_commit(git_repo)
    rebased = _replant_tip(git_repo, branch, head1, b_sha)

    assert _verify(git_repo, "t0001", identity["attempt"], identity["execution_id"])[0] == "ready"
    prepared = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity))
    assert prepared.returncode == 0, prepared.stderr
    finished = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity), "--continue")
    assert finished.returncode == 0, finished.stderr
    assert _git(git_repo, "merge-base", "--is-ancestor", rebased, "HEAD", check=False).returncode == 0
    assert len([e for e in _read_ledger(git_repo) if e["event"] == "integrated"]) == 1


def test_branch_only_intervening_commit_still_rejected(git_repo):
    """#111 负例：多出提交只在执行分支、未合入主干，仍机械拦截且零 merge。"""
    identity, branch, head1 = _prepare_done(git_repo, "t0001", "alpha")
    base_a = _git(git_repo, "rev-parse", f"{head1}^1").stdout.strip()
    _cleanup(git_repo, "t0001", identity)
    _git(git_repo, "switch", "--detach", base_a)
    _git(git_repo, "commit", "--allow-empty", "-m", "private branch only commit")
    private_sha = _git(git_repo, "rev-parse", "HEAD").stdout.strip()
    _git(git_repo, "cherry-pick", head1)
    private_tip = _git(git_repo, "rev-parse", "HEAD").stdout.strip()
    _git(git_repo, "branch", "-f", branch, private_tip)
    _git(git_repo, "switch", "main")

    verdict, kind, detail = _verify(
        git_repo, "t0001", identity["attempt"], identity["execution_id"]
    )
    assert verdict == "contract" and kind == "provenance"
    assert "执行分支必须恰好一个实现 commit" in detail
    assert "未合入主干" in detail
    before = _git(git_repo, "rev-parse", "HEAD").stdout.strip()
    result = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity))
    assert result.returncode != 0
    assert "未合入主干" in result.stderr
    assert _git(git_repo, "rev-parse", "HEAD").stdout.strip() == before
    assert not [e for e in _read_ledger(git_repo) if e["event"] == "integrated"]
    assert _git(git_repo, "merge-base", "--is-ancestor", private_sha, "HEAD", check=False).returncode != 0


def test_tamper_after_replant_still_rejected_by_review_scope(git_repo):
    """#111 负例：rebase 后改动实现内容，scope 按有效基点重算仍拦截，不因放宽而绕过。"""
    identity, branch, head1 = _prepare_done(git_repo, "t0001", "alpha")
    _cleanup(git_repo, "t0001", identity)
    b_sha = _main_docs_commit(git_repo)
    rebased = _replant_tip(git_repo, branch, head1, b_sha)

    _git(git_repo, "switch", "--detach", rebased)
    (git_repo / "README.md").write_text("tampered after replant\n", encoding="utf-8")
    _git(git_repo, "add", "README.md")
    _git(git_repo, "commit", "--amend", "--no-edit")
    tampered = _git(git_repo, "rev-parse", "HEAD").stdout.strip()
    _git(git_repo, "branch", "-f", branch, tampered)
    _git(git_repo, "switch", "main")

    verdict, kind, detail = _verify(
        git_repo, "t0001", identity["attempt"], identity["execution_id"]
    )
    assert verdict == "contract" and kind == "review_scope_mismatch", detail
    result = _task_cli(git_repo, "integrate", "t0001", *_identity_args(identity))
    assert result.returncode != 0
    assert "review_scope" in result.stderr
    assert not [e for e in _read_ledger(git_repo) if e["event"] == "integrated"]


# --- review_20261110 F06：A06 merge-base 端解析失败 fail-closed ---


def _commit_progress(repo, progress_path, message):
    _git(repo, "add", progress_path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _write_done_progress(repo, progress_path, todo_text):
    fm, body = parse_front_matter_text(todo_text, source=progress_path)
    fm["status"] = "done"
    fm["delivery_mode"] = "standard"
    write_front_matter(repo / progress_path, fm, body)


def test_merge_base_unparseable_progress_is_not_auto_resolved(git_repo):
    """merge-base 处 progress.md 不可解析时，冲突不被自动消解。"""
    progress_path = f"{ACTIVE}/progress.md"
    branch = "f06_branch"
    todo_text = _git(git_repo, "show", f"HEAD:{progress_path}").stdout

    (git_repo / progress_path).write_text("这不是合法的 front matter\n", encoding="utf-8")
    base_sha = _commit_progress(git_repo, progress_path, "base: unparseable progress")
    _git(git_repo, "branch", branch, base_sha)

    (git_repo / progress_path).write_text(todo_text, encoding="utf-8")
    _commit_progress(git_repo, progress_path, "main: restore todo progress")

    _git(git_repo, "checkout", branch)
    _write_done_progress(git_repo, progress_path, todo_text)
    _commit_progress(git_repo, progress_path, "branch: done")
    _git(git_repo, "checkout", "main")

    assert _git(git_repo, "merge-base", "HEAD", branch).stdout.strip() == base_sha
    assert not integration_merge._is_pure_todo_to_done_member_conflict(
        branch, ["t0001_alpha"], progress_path, repo=RepoContext.for_root(git_repo),
    )


def test_merge_base_missing_progress_keeps_main_created_file_behavior(git_repo):
    """分叉后主干新建 progress.md 的场景，行为不变（仍可自动消解）。"""
    progress_path = f"{ACTIVE}/progress.md"
    branch = "f06_branch"
    todo_text = _git(git_repo, "show", f"HEAD:{progress_path}").stdout

    _git(git_repo, "rm", progress_path)
    _git(git_repo, "commit", "-m", "base: remove progress")
    base_sha = _git(git_repo, "rev-parse", "HEAD").stdout.strip()
    _git(git_repo, "branch", branch, base_sha)

    (git_repo / progress_path).write_text(todo_text, encoding="utf-8")
    _commit_progress(git_repo, progress_path, "main: create todo progress")

    _git(git_repo, "checkout", branch)
    _write_done_progress(git_repo, progress_path, todo_text)
    _commit_progress(git_repo, progress_path, "branch: create done progress")
    _git(git_repo, "checkout", "main")

    assert _git(git_repo, "merge-base", "HEAD", branch).stdout.strip() == base_sha
    assert integration_merge._is_pure_todo_to_done_member_conflict(
        branch, ["t0001_alpha"], progress_path, repo=RepoContext.for_root(git_repo),
    )
