"""C3：finish 原子化 —— 前置检查零写入、机器生成 handoff.json、提交失败整体回滚。"""

import argparse
import contextlib
import io
import json
import os
import re
from pathlib import Path

import pytest

from test_dispatch_integration import git_repo, _git, _task_cli, _worktree, _read_ledger
from task_flow_support import mark_done, fill_summary, finish_cli, prepare_finish
from review_support import pass_report
from git_repo_support import state_file
from repo_services import attempts as attempts
from repo_services import control as control
from repo_persistence import context as ctx
from repo_persistence.markdown import parse_front_matter

from repo_services.integration import start as integration_start
from repo_services.monitoring import integrate_ready as monitoring_integrate_ready
from repo_services.monitoring import review_scope as monitoring_review_scope

OWNER = "owner-fin"


def _begin(repo, tid="t0001", owner=OWNER):
    context = ctx.RepoContext.for_root(repo)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        control.cmd_run_begin(argparse.Namespace(
            tid=tid, owner_id=owner, base=None, repo=context
        ))
    return json.loads(buf.getvalue())


def _ready(repo, **kwargs):
    identity = _begin(repo)
    worktree = _worktree(repo, "t0001")
    message = prepare_finish(worktree, "t0001", "alpha", **kwargs)
    return identity, worktree, message


def _snapshot(repo, worktree):
    """finish 前后的全部可观察状态；零写入即前后相等。"""
    files = {
        path.relative_to(worktree).as_posix(): path.read_bytes()
        for path in sorted(worktree.rglob("*"))
        if path.is_file() and path.name != ".git" and "__pycache__" not in path.parts
    }
    git = {
        name: _git(worktree, *args).stdout
        for name, args in {
            "status": ("status", "--porcelain=v1", "-z", "--untracked-files=all"),
            "cached": ("diff", "--cached", "--binary"),
            "staged_files": ("ls-files", "-s"),
            "head": ("rev-parse", "HEAD"),
        }.items()
    }
    ledger = (state_file(repo, "ledger.jsonl")).read_bytes()
    return files, git, ledger


def _archive(worktree):
    return worktree / "docs/archive/tasks/t0001_alpha"


def _task_dir(worktree):
    return worktree / "docs/tasks/t0001_alpha"


def _committed_handoff(worktree):
    return json.loads(_git(worktree, "show", "HEAD:docs/tasks/t0001_alpha/handoff.json").stdout)


# --------------------------------------------------------------------------
# 接口：两个参数必填，不保留无提交的旧模式
# --------------------------------------------------------------------------


@pytest.mark.parametrize("missing", ["--owner-id", "--message-file"])
def test_finish_requires_owner_id_and_message_file(git_repo, missing):
    _, worktree, message = _ready(git_repo)
    args = {"--owner-id": OWNER, "--message-file": str(message)}
    del args[missing]
    command = ["finish", "t0001"] + [item for pair in args.items() for item in pair]
    before = _snapshot(git_repo, worktree)

    result = _task_cli(worktree, *command)

    assert result.returncode != 0
    assert missing in result.stderr
    assert _snapshot(git_repo, worktree) == before


def test_finish_without_any_option_is_rejected_with_zero_writes(git_repo):
    _, worktree, _ = _ready(git_repo)
    before = _snapshot(git_repo, worktree)
    result = _task_cli(worktree, "finish", "t0001")
    assert result.returncode != 0
    assert _snapshot(git_repo, worktree) == before


# --------------------------------------------------------------------------
# 正常路径：一个执行 commit + 机器生成 handoff
# --------------------------------------------------------------------------


def _add_draft(root, slug, title, *, kind="entry"):
    res = _task_cli(root, "add", "--draft", "--kind", kind, "--title", title, "--slug", slug)
    assert res.returncode == 0, res.stderr
    match = re.search(r"\b(t\d{4})_", res.stdout)
    assert match, res.stdout
    tid = match.group(1)
    task_md = root / f"docs/tasks/{tid}_{slug}/task.md"
    if kind == "bug":
        body = (
            "# Task spec\n\n## 背景\n\n"
            f"- 现象：{title} 缺陷\n"
            "- 影响：局部边界模块\n"
            "- 根因：待定位\n"
            "- 测试缺口：补充回归用例\n"
            "- 线索：无\n"
        )
    else:
        body = (
            "# Task spec\n\n## 背景\n\n"
            f"- 来源：t0001 实施遗留\n"
            f"- 内容：跟进 {title}\n"
        )
    task_md.write_text(body, encoding="utf-8")
    return tid


def test_finish_commits_once_with_machine_generated_handoff_in_place(git_repo):
    identity, worktree, _ = _ready(git_repo)
    anchor = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    created_tids: list[str] = []

    def deliver(root):
        (root / "src").mkdir()
        (root / "src/new.txt").write_text("delivered\n", encoding="utf-8")
        created_tids.append(_add_draft(root, "new_item", "New Item"))
        created_tids.append(_add_draft(root, "bug_item", "Bug Item", kind="bug"))
        created_tids.append(_add_draft(root, "third_item", "Third Item"))
        finding = root / "docs/findings/d0001_verified_fact.md"
        finding.parent.mkdir(parents=True, exist_ok=True)
        finding.write_text("# item\n", encoding="utf-8")

    message = prepare_finish(
        worktree, "t0001", "alpha", mutate=deliver, message="feat(t0001): 完成 alpha\n\n正文第二段。\n",
    )

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _git(worktree, "rev-list", "--count", f"{anchor}..HEAD").stdout.strip() == "1"
    assert _git(worktree, "rev-parse", "HEAD^1").stdout.strip() == anchor
    assert _git(worktree, "log", "-1", "--format=%B").stdout.strip() == (
        "feat(t0001): 完成 alpha\n\n正文第二段。"
    )
    assert _git(worktree, "status", "--porcelain").stdout == ""
    assert _task_dir(worktree).is_dir() and not _archive(worktree).exists()
    handoff = _committed_handoff(worktree)
    assert handoff == {
        "tid": "t0001",
        "attempt": identity["attempt"],
        "execution_id": identity["execution_id"],
        "status": "done",
        "delivery_mode": "standard",
        "branch": "t0001_alpha",
        "base_sha": anchor,
        "spec_source_sha": _git(git_repo, "rev-parse", "HEAD").stdout.strip(),
        "tests": "pytest -q 通过",
        "blackbox": "无运行时变更（纯文档/测试夹具）",
        "review": "PASS",
        "review_scope": monitoring_review_scope.review_scope_fingerprint(
            anchor, "docs/tasks/t0001_alpha", repo_root=worktree, ref="HEAD"
        ),
        "follow_up_tasks": sorted(created_tids, key=lambda x: int(x[1:])),
        "findings": ["d0001"],
    }
    # 与既有验证契约同源：可被 verify_integrate_ready 接受
    verdict, kind, detail = monitoring_integrate_ready.verify_integrate_ready(
        "t0001", identity["attempt"], identity["execution_id"],
        repo=ctx.RepoContext.for_root(git_repo),
    )
    assert verdict == "ready", detail


def test_finish_handoff_lists_only_entries_added_after_base(git_repo):
    old_tid = _add_draft(git_repo, "existing_draft", "Existing Draft")
    (git_repo / f"docs/tasks/{old_tid}_existing_draft/notes.md").write_text("# old note\n", encoding="utf-8")
    finding_old = git_repo / "docs/findings/d0009_old.md"
    finding_old.parent.mkdir(parents=True, exist_ok=True)
    finding_old.write_text("# old\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-m", "seed existing ledger entries")
    identity = _begin(git_repo)
    worktree = _worktree(git_repo, "t0001")
    added: list[str] = []

    def touch(root):
        # base 已存在的条目只被修改：不算本 task 新增
        (root / f"docs/tasks/{old_tid}_existing_draft/notes.md").write_text("# edited\n", encoding="utf-8")
        (root / "docs/findings/d0009_old.md").write_text("# edited\n", encoding="utf-8")
        added.append(_add_draft(root, "new_followup", "New Followup"))

    message = prepare_finish(worktree, "t0001", "alpha", mutate=touch)
    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode == 0, result.stdout + result.stderr
    handoff = _committed_handoff(worktree)
    assert handoff["follow_up_tasks"] == added
    assert handoff["findings"] == []
    assert handoff["execution_id"] == identity["execution_id"]


def test_full_main_path_begin_finish_close_integrate_uses_only_tid_and_owner(git_repo):
    identity, worktree, message = _ready(git_repo)

    finished = finish_cli(worktree, "t0001", OWNER, message)
    assert finished.returncode == 0, finished.stdout + finished.stderr
    closed = _task_cli(git_repo, "run-close", "t0001", "--owner-id", OWNER, "--result", "done")
    assert closed.returncode == 0, closed.stderr
    assert not worktree.exists()
    assert _task_cli(git_repo, "integrate", "t0001").returncode == 0
    merged = _task_cli(git_repo, "integrate", "t0001", "--continue")
    assert merged.returncode == 0, merged.stderr

    integrated = [e for e in _read_ledger(git_repo) if e["event"] == "integrated"]
    assert [(e["attempt"], e["execution_id"]) for e in integrated] == [
        (identity["attempt"], identity["execution_id"])
    ]
    assert not _git(git_repo, "branch", "--list", "t0001_alpha").stdout.strip()
    assert (git_repo / "docs/tasks/t0001_alpha/handoff.json").is_file()


def test_main_path_with_worktree_include_links_keeps_links_out_of_commit(git_repo):
    """.worktreeinclude 链入的忽略文件与目录不进实现 commit，run-close 清理后主仓目标完好。"""
    gitignore = git_repo / ".gitignore"
    gitignore.write_text(gitignore.read_text(encoding="utf-8") + "/data/\n.env.local\n", encoding="utf-8")
    (git_repo / ".worktreeinclude").write_text("/data/\n.env.local\n", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-m", "worktree include")
    (git_repo / "data").mkdir()
    (git_repo / "data/state.db").write_text("rows\n", encoding="utf-8")
    (git_repo / ".env.local").write_text("LOCAL=1\n", encoding="utf-8")

    _, worktree, message = _ready(git_repo)
    assert (worktree / "data").is_symlink() and (worktree / ".env.local").is_symlink()
    finished = finish_cli(worktree, "t0001", OWNER, message)
    assert finished.returncode == 0, finished.stdout + finished.stderr
    committed = _git(worktree, "show", "--name-only", "--format=", "HEAD").stdout.splitlines()
    assert "data" not in committed and ".env.local" not in committed

    closed = _task_cli(git_repo, "run-close", "t0001", "--owner-id", OWNER, "--result", "done")
    assert closed.returncode == 0, closed.stderr
    assert not worktree.exists()
    assert (git_repo / "data/state.db").read_text(encoding="utf-8") == "rows\n"
    assert (git_repo / ".env.local").read_text(encoding="utf-8") == "LOCAL=1\n"


# --------------------------------------------------------------------------
# handoff 的 tests / blackbox / review 来自 progress.md
# --------------------------------------------------------------------------


@pytest.mark.parametrize("label", ["测试", "黑盒", "review"])
@pytest.mark.parametrize("value", ["待执行时填写", ""])
def test_finish_rejects_placeholder_or_empty_verification_summary(git_repo, label, value):
    _, worktree, message = _ready(git_repo)
    note = worktree / "docs/tasks/t0001_alpha/progress.md"
    text = note.read_text(encoding="utf-8")
    text = re.sub(rf"(?m)^- {label}：.*$", f"- {label}：{value}".rstrip(), text)
    note.write_text(text, encoding="utf-8")
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert f"`- {label}：`" in result.stderr
    assert "模板占位" in result.stderr
    assert _snapshot(git_repo, worktree) == before


def test_finish_rejects_missing_summary_line(git_repo):
    _, worktree, message = _ready(git_repo)
    note = worktree / "docs/tasks/t0001_alpha/progress.md"
    note.write_text(re.sub(r"(?m)^- 黑盒：.*\n", "", note.read_text(encoding="utf-8")), encoding="utf-8")
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "缺 `- 黑盒：` 行" in result.stderr
    assert _snapshot(git_repo, worktree) == before


# --------------------------------------------------------------------------
# 前置检查失败：零写入
# --------------------------------------------------------------------------


def _touch_untracked(worktree):
    (worktree / "stray.txt").write_text("stray\n", encoding="utf-8")


def _modify_unstaged(worktree):
    (worktree / ".gitignore").write_text("__pycache__/\n*.py[cod]\ndocs/runtime/\n# edit\n", encoding="utf-8")


def _intent_to_add(worktree):
    (worktree / "intent.txt").write_text("i\n", encoding="utf-8")
    _git(worktree, "add", "-N", "--", "intent.txt")


def _staged_then_modified(worktree):
    (worktree / "both.txt").write_text("one\n", encoding="utf-8")
    _git(worktree, "add", "both.txt")
    (worktree / "both.txt").write_text("two\n", encoding="utf-8")


@pytest.mark.parametrize(("stray", "path"), [
    (_touch_untracked, "stray.txt"),
    (_modify_unstaged, ".gitignore"),
    (_intent_to_add, "intent.txt"),
    (_staged_then_modified, "both.txt"),
])
def test_finish_rejects_unstaged_or_untracked_files_with_zero_writes(git_repo, stray, path):
    _, worktree, message = _ready(git_repo)
    stray(worktree)
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "未暂存或未跟踪" in result.stderr and path in result.stderr
    assert _snapshot(git_repo, worktree) == before
    assert (worktree / "docs/tasks/t0001_alpha/progress.md").is_file()


def test_finish_ignores_ignored_files_and_task_directory_files(git_repo):
    def extra(root):
        (root / "cache.pyc").write_text("ignored", encoding="utf-8")
        (root / "docs/tasks/t0001_alpha/extra_notes.txt").write_text("task dir file", encoding="utf-8")

    _begin(git_repo)
    worktree = _worktree(git_repo, "t0001")
    message = prepare_finish(worktree, "t0001", "alpha", mutate=extra)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode == 0, result.stdout + result.stderr
    committed = _git(worktree, "show", "--name-only", "--format=", "HEAD").stdout.split()
    assert "docs/tasks/t0001_alpha/extra_notes.txt" in committed
    assert "cache.pyc" not in committed


def _fail_review(worktree):
    (worktree / "docs/tasks/t0001_alpha/review_code.md").write_text(
        "## Round 1\nverdict: FAIL\n", encoding="utf-8"
    )


def _stale_review(worktree):
    (worktree / "late.txt").write_text("changed after review\n", encoding="utf-8")
    _git(worktree, "add", "late.txt")


def _missing_review(worktree):
    (worktree / "docs/tasks/t0001_alpha/review_test.md").unlink()


def _uncheck_ac(worktree):
    spec = worktree / "docs/tasks/t0001_alpha/task.md"
    spec.write_text(spec.read_text(encoding="utf-8").replace("- [x] AC-0001", "- [ ] AC-0001"), encoding="utf-8")


def _extra_commit(worktree):
    _git(worktree, "commit", "--allow-empty", "-m", "intermediate")


@pytest.mark.parametrize(("break_it", "needle"), [
    (_fail_review, "overall=FAIL"),
    (_stale_review, "review_scope=stale"),
    (_missing_review, "overall=INCOMPLETE"),
    (_uncheck_ac, "存在未完成 AC（未打勾）：AC-0001"),
    (_extra_commit, "不是 diff_anchor"),
])
def test_finish_gate_failures_write_nothing(git_repo, break_it, needle):
    _, worktree, message = _ready(git_repo)
    break_it(worktree)
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert needle in result.stderr
    assert _snapshot(git_repo, worktree) == before


def test_finish_rejects_foreign_owner_and_unclaimed_attempt(git_repo):
    _, worktree, message = _ready(git_repo)
    before = _snapshot(git_repo, worktree)
    foreign = finish_cli(worktree, "t0001", "owner-other", message)
    assert foreign.returncode != 0
    assert "执行权未领取或 owner_id 不匹配" in foreign.stdout
    assert _snapshot(git_repo, worktree) == before

    # 另一 task：start + reserve 但未 claim
    repo_ctx = ctx.RepoContext.for_root(git_repo)
    integration_start.cmd_start(argparse.Namespace(tid="t0002", base=None, repo=repo_ctx))
    attempts.reserve_attempt("t0002", repo=repo_ctx)
    other = _worktree(git_repo, "t0002")
    other_message = prepare_finish(other, "t0002", "beta")
    unclaimed = finish_cli(other, "t0002", OWNER, other_message)
    assert unclaimed.returncode != 0
    assert "执行权未领取或 owner_id 不匹配" in unclaimed.stdout
    assert not (other / "docs/archive/tasks/t0002_beta").exists()


@pytest.mark.parametrize("content", [None, "", "   \n"])
def test_finish_rejects_missing_or_empty_message_file(git_repo, content):
    _, worktree, message = _ready(git_repo)
    target = worktree.parent / "other_message.txt"
    if content is not None:
        target.write_text(content, encoding="utf-8")
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, target)

    assert result.returncode != 0
    assert "--message-file" in result.stderr
    assert _snapshot(git_repo, worktree) == before


def test_finish_rejects_message_file_inside_repository(git_repo):
    _, worktree, _ = _ready(git_repo)
    message = worktree / "message.txt"
    message.write_text("feat: x\n", encoding="utf-8")
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "message.txt" in result.stderr
    assert _snapshot(git_repo, worktree) == before


# --------------------------------------------------------------------------
# 提交失败：整体回滚
# --------------------------------------------------------------------------


def _install_hook(repo, body):
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    os.chmod(hook, 0o755)
    return hook


def test_finish_commit_failure_rolls_back_every_write(git_repo):
    _, worktree, message = _ready(
        git_repo, mutate=lambda root: (root / "delivered.txt").write_text("d\n", encoding="utf-8"),
    )
    # 交付文件之外，task 目录里有一部分内容已被调用方暂存
    _git(worktree, "add", "docs/tasks/t0001_alpha/task.md")
    hook = _install_hook(git_repo, 'echo "hook-says-no" >&2\nexit 1')
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "hook-says-no" in result.stderr
    assert "已全部回滚" in result.stderr
    assert _snapshot(git_repo, worktree) == before
    assert (worktree / "docs/tasks/t0001_alpha/progress.md").is_file()
    fm_text = (worktree / "docs/tasks/t0001_alpha/progress.md").read_text(encoding="utf-8")
    assert 'status: "active"' in fm_text and 'worktree: "../' in fm_text
    # 回滚后现场可直接重试
    hook.unlink()
    retry = finish_cli(worktree, "t0001", OWNER, message)
    assert retry.returncode == 0, retry.stdout + retry.stderr
    assert _git(worktree, "status", "--porcelain").stdout == ""


def test_finish_commit_msg_hook_rejection_also_rolls_back(git_repo):
    _, worktree, message = _ready(git_repo)
    hook = git_repo / ".git" / "hooks" / "commit-msg"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text('#!/bin/sh\necho "bad-message" >&2\nexit 1\n', encoding="utf-8")
    os.chmod(hook, 0o755)
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "bad-message" in result.stderr
    assert _snapshot(git_repo, worktree) == before


def test_finish_destructive_hook_reports_unknown_and_keeps_journal(git_repo):
    """A01：hook 破坏现场后 HEAD 未前进但现场偏离事务期望 → 结果未知，保留 journal，不自动回滚。"""
    _, worktree, message = _ready(git_repo)
    # hook 失败的同时把 progress.md 换成目录，使现场偏离事务期望且无法确定归属
    _install_hook(
        git_repo,
        '/bin/rm docs/tasks/t0001_alpha/progress.md && mkdir docs/tasks/t0001_alpha/progress.md\n'
        'echo "hook-says-no" >&2\nexit 1',
    )

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "提交结果未知" in result.stderr
    assert "已保留 journal 与现场" in result.stderr
    assert (worktree / "docs/tasks/t0001_alpha/progress.md").is_dir()
    state = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0001").stdout)
    assert state["phase"] == "finish_txn_unknown"
    assert "不重复提交" in state["action"] or "人工核查" in state["action"]


def test_transaction_judge_rejects_external_head_advance(git_repo):
    """外部 HEAD 前进不能认领为 finish 提交；保留现场且不得回滚。"""
    from repo_services import commit_txn as commit_txn

    _, worktree, message = _ready(git_repo)
    assert finish_cli(worktree, "t0001", OWNER, message).returncode == 0
    head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    parent = _git(worktree, "rev-parse", "HEAD^1").stdout.strip()
    journal = {
        "version": commit_txn.JOURNAL_VERSION,
        "delivery_mode": "standard",
        "tid": "t0001", "attempt": 1, "execution_id": "x", "branch": "t0001_alpha",
        "diff_anchor": parent, "review_scope": "x", "task_rel": "docs/tasks/t0001_alpha",
        "message_file": str(message), "original_head": parent,
        "original_index_tree": "",
        "index_existed": True, "files": {}, "phase": "committing",
        "expected_tree": "", "expected_files": {}, "pending_files": {}, "pending_tree": "",
    }
    verdict, detail = commit_txn.judge(worktree, journal)
    assert verdict == "unknown"
    assert "执行回执" in detail


def test_leftover_transaction_with_git_lock_reports_unknown_without_rollback(git_repo):
    """A01：Git 锁仍在表示子进程可能未结束 → 结果未知，保留现场；recovery 如实报告。"""
    from repo_services import commit_txn as commit_txn

    _, worktree, message = _ready(git_repo)
    git_dir = Path(_git(worktree, "rev-parse", "--absolute-git-dir").stdout.strip())
    txn = commit_txn.begin(
        worktree, tid="t0001", attempt=1, execution_id="x", branch="t0001_alpha",
        diff_anchor=_git(worktree, "rev-parse", "HEAD").stdout.strip(),
        review_scope="x", task_rel="docs/tasks/t0001_alpha", message_file=str(message),
    )
    (git_dir / "index.lock").write_text("", encoding="utf-8")

    verdict, detail = commit_txn.judge(worktree, txn)
    assert verdict == "unknown"
    assert "index.lock" in detail

    state = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0001").stdout)
    assert state["phase"] == "finish_txn_unknown"
    assert "人工核查" in state["action"]


def test_finish_settles_leftover_rollback_safe_transaction_idempotently(git_repo):
    """P1-13：直接 begin 构造遗留 rollback_safe 事务，finish 幂等回滚后只产生一个实现 commit。"""
    from repo_services import commit_txn as commit_txn

    _, worktree, message = _ready(git_repo)
    anchor = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    txn = commit_txn.begin(
        worktree, tid="t0001", attempt=1, execution_id="x", branch="t0001_alpha",
        diff_anchor=anchor, review_scope="x", task_rel="docs/tasks/t0001_alpha",
        message_file=str(message),
    )
    assert commit_txn.judge(worktree, txn)[0] == "rollback_safe"

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "已幂等回滚上次中断的提交事务" in result.stderr
    assert _git(worktree, "rev-list", "--count", f"{anchor}..HEAD").stdout.strip() == "1"
    assert _git(worktree, "rev-parse", "HEAD^1").stdout.strip() == anchor
    assert _git(worktree, "status", "--porcelain").stdout == ""
    assert commit_txn.load(worktree) is None


# --------------------------------------------------------------------------
# 中断：由 recovery 现有阶段检测兜底
# --------------------------------------------------------------------------


def test_recovery_detects_finish_interrupted_before_handoff(git_repo):
    _, worktree, _ = _ready(git_repo)
    mark_done(worktree, "t0001")

    result = _task_cli(git_repo, "recovery", "inspect", "t0001")

    assert result.returncode == 0, result.stderr
    state = json.loads(result.stdout)
    assert state["phase"] == "finish_interrupted"
    assert "不重复 finish" in state["action"]


def test_recovery_detects_finish_interrupted_before_commit(git_repo):
    identity, worktree, _ = _ready(git_repo)
    mark_done(worktree, "t0001")
    base = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    handoff = {
        "tid": "t0001", "attempt": identity["attempt"], "execution_id": identity["execution_id"],
        "status": "done", "delivery_mode": "standard", "branch": "t0001_alpha",
        "base_sha": base,
        "spec_source_sha": _git(git_repo, "rev-parse", "HEAD").stdout.strip(),
        "tests": "t", "blackbox": "b", "review": "r", "follow_up_tasks": [], "findings": [],
        "review_scope": monitoring_review_scope.review_scope_fingerprint(
            base, "docs/tasks/t0001_alpha", repo_root=worktree
        ),
    }
    (_task_dir(worktree) / "handoff.json").write_text(json.dumps(handoff), encoding="utf-8")

    state = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0001").stdout)

    assert state["phase"] == "finished_uncommitted"
    assert "不重复 finish" in state["action"]

# --------------------------------------------------------------------------
# M01：提交前后都绑定 review 内容；A03/A04/A05：零写入前置检查
# --------------------------------------------------------------------------


def _fake_md_kx(tmp_path):
    script = (
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        "path = Path(sys.argv[-1])\n"
        "text = path.read_text(encoding='utf-8')\n"
        "out = text.replace('|------|------|', '|---|---|')\n"
        "if '--check' in sys.argv:\n"
        "    sys.exit(0 if out == text else 1)\n"
        "path.write_text(out, encoding='utf-8')\n"
    )
    bin_dir = tmp_path / "bin_real_md"
    bin_dir.mkdir(exist_ok=True)
    exe = bin_dir / "md_kx"
    exe.write_text(script, encoding="utf-8")
    exe.chmod(0o755)
    return bin_dir


def test_finish_rejects_unformatted_markdown_when_template_hooks_enabled(
    git_repo, tmp_path, monkeypatch,
):
    bin_dir = _fake_md_kx(tmp_path)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    _git(git_repo, "config", "core.hooksPath", ".repo_template/hooks")
    _begin(git_repo)
    worktree = _worktree(git_repo, "t0001")

    def deliver(root):
        (root / "notes.md").write_text(
            "|a|b|\n|------|------|\n|1|2|\n", encoding="utf-8",
        )

    message = prepare_finish(worktree, "t0001", "alpha", mutate=deliver)
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "Markdown 格式漂移" in result.stderr
    assert "notes.md" in result.stderr
    assert "md_format.py --changed" in result.stderr
    assert _snapshot(git_repo, worktree) == before


def test_finish_rejects_missing_md_kx_when_template_hooks_enabled(git_repo, monkeypatch):
    _, worktree, message = _ready(git_repo)
    monkeypatch.setenv("PATH", os.pathsep.join(
        path for path in os.environ.get("PATH", "").split(os.pathsep)
        if path and not (Path(path) / "md_kx").exists()
    ))
    _git(git_repo, "config", "core.hooksPath", ".repo_template/hooks")
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "找不到 md_kx" in result.stderr
    assert _snapshot(git_repo, worktree) == before


def test_finish_reports_fail_when_hook_rewrites_delivered_markdown(git_repo):
    _, worktree, message = _ready(git_repo)
    before_head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    _install_hook(
        git_repo,
        "printf '\\nhook rewrite\\n' >> docs/tasks/t0001_alpha/task.md\n"
        "git add docs/tasks/t0001_alpha/task.md",
    )

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "finish=FAIL：提交内容与 review 内容不一致" in result.stderr
    assert "finish=OK" not in result.stdout
    assert _git(worktree, "rev-parse", "HEAD").stdout.strip() != before_head
    assert "hook rewrite" in _git(worktree, "show", "HEAD:docs/tasks/t0001_alpha/task.md").stdout


def test_finish_rejects_tampered_other_task_core_asset_with_zero_writes(git_repo):
    """拦截对其他 task 核心资产的篡改，零写入退出。"""
    _, worktree, message = _ready(git_repo)
    other_task_md = worktree / "docs/tasks/t0002_beta/task.md"
    other_task_md.write_text("# tampered\n", encoding="utf-8")
    _git(worktree, "add", "docs/tasks/t0002_beta/task.md")
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "禁止修改其他 task 核心资产" in result.stderr
    assert _snapshot(git_repo, worktree) == before


def test_finish_gate_failure_reports_ac_review_detail(git_repo):
    _, worktree, message = _ready(git_repo)
    task_dir = _task_dir(worktree)
    fm, _ = parse_front_matter(task_dir / "progress.md")
    scope = monitoring_review_scope.review_scope_fingerprint(
        fm["diff_anchor"], "docs/tasks/t0001_alpha", repo_root=worktree,
    )
    spec_text = (task_dir / "task.md").read_text(encoding="utf-8")
    for name in ("review_code.md", "review_test.md"):
        (task_dir / name).write_text(
            pass_report(scope, spec_text, round_no=2, tick="TICK-VOID"), encoding="utf-8",
        )
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "overall=FAIL" in result.stderr
    assert "ac_review=" in result.stderr and "ac_review_detail=" in result.stderr
    assert "TICK-VOID" in result.stderr
    assert _snapshot(git_repo, worktree) == before


def test_finish_gate_failure_reports_review_format_and_blocking_findings(git_repo):
    _, worktree, message = _ready(git_repo)
    task_dir = _task_dir(worktree)
    fm, _ = parse_front_matter(task_dir / "progress.md")
    scope = monitoring_review_scope.review_scope_fingerprint(
        fm["diff_anchor"], "docs/tasks/t0001_alpha", repo_root=worktree,
    )
    spec_text = (task_dir / "task.md").read_text(encoding="utf-8")
    finding = "## Findings\n\n| t0001_code_f0001 | critical |\n\n"
    for name in ("review_code.md", "review_test.md"):
        report = pass_report(scope, spec_text, round_no=2).replace(
            "verdict: PASS", finding + "verdict: PASS",
        )
        (task_dir / name).write_text(report, encoding="utf-8")
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "review_format=invalid" in result.stderr
    assert "review_format_detail=" in result.stderr and "禁止表格" in result.stderr
    assert "blocking_findings=" in result.stderr
    assert _snapshot(git_repo, worktree) == before


def test_finish_gate_failure_reports_unresolved_blocking_finding(git_repo):
    _, worktree, message = _ready(git_repo)
    task_dir = _task_dir(worktree)
    fm, _ = parse_front_matter(task_dir / "progress.md")
    scope = monitoring_review_scope.review_scope_fingerprint(
        fm["diff_anchor"], "docs/tasks/t0001_alpha", repo_root=worktree,
    )
    spec_text = (task_dir / "task.md").read_text(encoding="utf-8")
    findings = {
        "code": "## Findings\n\n### t0001_code_f0001 - 阻断\n\n- 严重度：critical\n\n",
        "test": "## Findings\n\n### t0001_test_f0001 - 阻断\n\n- 严重度：important\n\n",
    }
    for axis, finding in findings.items():
        report = pass_report(scope, spec_text, round_no=2).replace(
            "verdict: PASS", finding + "verdict: PASS",
        )
        (task_dir / f"review_{axis}.md").write_text(report, encoding="utf-8")
    progress = task_dir / "progress.md"
    rows = (
        "| finding_id | severity | status | rationale | fix_ref |\n"
        "|---|---|---|---|---|\n"
        "| t0001_code_f0001 | critical | 遗留 | 未修 | t0002 |\n"
        "| t0001_test_f0001 | important | 遗留 | 未修 | t0002 |\n\n"
    )
    progress.write_text(
        progress.read_text(encoding="utf-8").replace("## 收尾报告", rows + "## 收尾报告", 1),
        encoding="utf-8",
    )
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "overall=FAIL" in result.stderr
    assert "review_format=ok" in result.stderr
    assert "blocking_findings=" in result.stderr
    assert "t0001_code_f0001" in result.stderr and "t0001_test_f0001" in result.stderr
    assert _snapshot(git_repo, worktree) == before


def test_finish_rejects_message_file_inside_task_directory(git_repo):
    _, worktree, _ = _ready(git_repo)
    message = _task_dir(worktree) / "message.txt"
    message.write_text("feat: x\n", encoding="utf-8")
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "位于当前 task 目录内" in result.stderr
    assert _snapshot(git_repo, worktree) == before


# --------------------------------------------------------------------------
# M01 / P1 补覆盖
# --------------------------------------------------------------------------


def _committed_journal(worktree, anchor, message, execution_id=None):
    """构造「实现 commit 已产生但 journal 残留」的 committed 事务。"""
    from repo_services import commit_txn as commit_txn

    scope = monitoring_review_scope.review_scope_fingerprint(
        anchor, "docs/tasks/t0001_alpha", repo_root=worktree, ref="HEAD"
    )
    receipt = json.loads(_git(worktree, "show", "HEAD:docs/tasks/t0001_alpha/handoff.json").stdout)
    if execution_id is None:
        execution_id = receipt["execution_id"]
    expected_tree = _git(worktree, "rev-parse", "HEAD^{tree}").stdout.strip()
    data = {
        "version": commit_txn.JOURNAL_VERSION, "delivery_mode": "standard", "tid": "t0001", "attempt": receipt["attempt"],
        "execution_id": execution_id, "branch": "t0001_alpha", "diff_anchor": anchor,
        "review_scope": scope, "task_rel": "docs/tasks/t0001_alpha",
        "message_file": str(message), "original_head": anchor,
        "original_index_tree": "",
        "index_existed": True, "files": {}, "phase": "committed",
        "expected_tree": expected_tree, "expected_files": {}, "pending_files": {}, "pending_tree": "",
    }
    directory = commit_txn.txn_dir(worktree)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / commit_txn.JOURNAL).write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8"
    )
    return data


def test_finish_refuses_leftover_committed_transaction(git_repo):
    """P1-13：HEAD 已前进的 journal，finish 拒绝重提交并提示 recovery / 清理出口。"""
    _, worktree, message = _ready(git_repo)
    anchor = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    assert finish_cli(worktree, "t0001", OWNER, message).returncode == 0
    head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    assert head != anchor
    _committed_journal(worktree, anchor, message)

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "不重复提交" in result.stderr
    assert "事务已清理" in result.stderr
    assert "recovery inspect t0001" in result.stderr
    assert "task.py recovery t0001" not in result.stderr
    assert _git(worktree, "rev-parse", "HEAD").stdout.strip() == head


def test_recovery_does_not_short_circuit_on_committed_journal(git_repo):
    """P1-2：committed journal 不再短路 recovery，落入常规判定并给出清理出口。"""
    _, worktree, message = _ready(git_repo)
    anchor = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    assert finish_cli(worktree, "t0001", OWNER, message).returncode == 0
    _committed_journal(worktree, anchor, message)

    state = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0001").stdout)

    assert state["phase"] != "finish_txn_committed"
    assert state["finish_txn"] == "committed"
    assert "recovery txn-clear" in state["action"]


def test_finish_txn_clear_cleans_committed_journal(git_repo):
    """P1-2：显式 recovery txn-clear 清理已完成（committed）事务。

    journal 身份须与实现 commit 的执行回执一致（P1-3 对应性核对），故用真实 identity。
    """
    from repo_services import commit_txn as commit_txn

    identity, worktree, message = _ready(git_repo)
    anchor = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    assert finish_cli(worktree, "t0001", OWNER, message).returncode == 0
    _committed_journal(worktree, anchor, message, execution_id=identity["execution_id"])
    assert commit_txn.load(worktree) is not None

    result = _task_cli(git_repo, "recovery", "txn-clear", "t0001")

    assert result.returncode == 0, result.stderr
    assert "已清理" in result.stdout
    assert commit_txn.load(worktree) is None


def test_finish_blocks_leftover_unknown_transaction_after_manual_repair(git_repo):
    """P1-1/P1-13：writing 阶段崩溃后人工修复，重跑 finish 判 unknown 且不覆盖修复。"""
    from repo_services import commit_txn as commit_txn

    _, worktree, message = _ready(git_repo)
    anchor = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    txn = commit_txn.begin(
        worktree, tid="t0001", attempt=1, execution_id="x", branch="t0001_alpha",
        diff_anchor=anchor, review_scope="x", task_rel="docs/tasks/t0001_alpha",
        message_file=str(message),
    )
    commit_txn.mark_phase(worktree, txn, "writing")
    note = worktree / "docs/tasks/t0001_alpha/progress.md"
    note.write_text(note.read_text(encoding="utf-8") + "\n人工修复：补充验证摘要\n", encoding="utf-8")

    result = finish_cli(worktree, "t0001", OWNER, message)

    assert result.returncode != 0
    assert "结果未知" in result.stderr and "保留现场" in result.stderr
    assert "人工修复" in note.read_text(encoding="utf-8")
    assert _git(worktree, "rev-parse", "HEAD").stdout.strip() == anchor
    assert commit_txn.load(worktree) is not None
    state = json.loads(_task_cli(git_repo, "recovery", "inspect", "t0001").stdout)
    assert state["phase"] == "finish_txn_unknown"


def test_finish_rejects_symlink_message_file(git_repo):
    """DS L210：--message-file 为软链时拒绝，零写入。"""
    _, worktree, _ = _ready(git_repo)
    outside = worktree.parent / "outside_message.txt"
    outside.write_text("feat: x\n", encoding="utf-8")
    link = worktree.parent / "message_link.txt"
    link.symlink_to(outside)
    before = _snapshot(git_repo, worktree)

    result = finish_cli(worktree, "t0001", OWNER, link)

    assert result.returncode != 0
    assert "是软链" in result.stderr
    assert _snapshot(git_repo, worktree) == before


def test_finish_rejects_symlink_message_file_inside_task_dir(git_repo):
    """DS L210：task 目录内指向仓外的软链不得靠 resolve 绕过包含检查。"""
    _, worktree, _ = _ready(git_repo)
    outside = worktree.parent / "outside_secret.txt"
    outside.write_text("feat: x\n", encoding="utf-8")
    link = _task_dir(worktree) / "message.txt"
    link.symlink_to(outside)

    result = finish_cli(worktree, "t0001", OWNER, link)

    assert result.returncode != 0
    assert "位于当前 task 目录内" in result.stderr
