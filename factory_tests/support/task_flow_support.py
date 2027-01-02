"""finish 相关 fixture 辅助（工厂集成测试专用）。

`finish` 现在是原子收尾：严格 preflight、review 门禁、干净暂存区校验通过后才写入，
并生成 handoff.json 与执行 commit。多数测试需要构造异常现场（非法 handoff、stale
review、未提交的归档），因此提供：

- mark_done：只做「原位写 status: done」，不做前置门禁，也不生成 handoff 或提交；
  构造异常现场用。
- prepare_finish：把 worktree 布置到可通过 finish 全部前置检查的状态，供真实收尾测试用。
"""

import argparse
import contextlib
import io
import os
import subprocess
import sys
import threading
from pathlib import Path

from review_support import ensure_review_evidence
from repo_cli import task_cli as task_cli
from repo_persistence import context as ctx
from repo_persistence.markdown import parse_front_matter

from repo_services import execution_service as lifecycle_execution_service

_IN_PROCESS_LOCK = threading.Lock()


def _run(args, cwd):
    return subprocess.run(
        args, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=300,
    )


def run_task_cli(cwd: Path | str, *args: str) -> subprocess.CompletedProcess[str]:
    """进程内执行 repo_cli.task_cli.main，返回与 subprocess.run 等价的 CompletedProcess。

    避免每次 CLI 调用重复冷启动 Python 解释器与加载工具链模块，同时严格保存与恢复
    cwd / sys.argv / stdout / stderr，完整保持 sys.exit 与 argparse 退出码语义。
    若检测到多线程并发重入（例如并发锁竞态测试），自动回退真实子进程执行以保隔离。
    """
    target = Path(cwd).resolve()
    argv = [str(a) for a in args]
    cmd = [sys.executable, str(target / ".repo_template" / "scripts" / "task.py"), *argv]
    if not _IN_PROCESS_LOCK.acquire(blocking=False):
        return _run(cmd, target)
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    old_cwd = os.getcwd()
    old_argv = sys.argv
    returncode = 0
    try:
        os.chdir(target)
        sys.argv = ["task.py", *argv]
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            try:
                repo_ctx = ctx.RepoContext.for_root(target)
                task_cli.main(argv, repo=repo_ctx)
            except ctx.TaskDataError as error:
                stderr_buf.write(f"{error}\n数据不一致；请提示用户处理。\n")
                returncode = 1
            except SystemExit as exc:
                code = exc.code
                if code is None:
                    returncode = 0
                elif isinstance(code, int):
                    returncode = int(code)
                else:
                    stderr_buf.write(f"{code}\n")
                    returncode = 1
    finally:
        sys.argv = old_argv
        os.chdir(old_cwd)
        _IN_PROCESS_LOCK.release()
    return subprocess.CompletedProcess(
        args=cmd,
        returncode=returncode,
        stdout=stdout_buf.getvalue(),
        stderr=stderr_buf.getvalue(),
    )


def mark_done(worktree, tid):
    """在 worktree 内把 active task 原位写成 done（目录留在 docs/tasks/，不提交）；断言成功。"""
    target = Path(worktree).resolve()
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    old_cwd = os.getcwd()
    returncode = 0
    try:
        os.chdir(target)
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            try:
                repo = ctx.RepoContext.for_root(target)
                lifecycle_execution_service._close_task(argparse.Namespace(tid=tid), "done", None, repo=repo)
            except SystemExit as exc:
                code = exc.code
                if code is None:
                    returncode = 0
                elif isinstance(code, int):
                    returncode = int(code)
                else:
                    stderr_buf.write(f"{code}\n")
                    returncode = 1
    finally:
        os.chdir(old_cwd)
    result = subprocess.CompletedProcess(
        args=["mark_done", str(tid)],
        returncode=returncode,
        stdout=stdout_buf.getvalue(),
        stderr=stderr_buf.getvalue(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result


def finish_cli(worktree, tid, owner, message_file, *extra):
    return run_task_cli(
        worktree, "finish", tid, "--owner-id", owner, "--message-file", str(message_file), *extra,
    )


def git_in(path, *args, check=True):
    result = _run(["git", "-C", str(path), *args], None)
    if check:
        assert result.returncode == 0, result.stderr
    return result


def fill_summary(note_path, *, tests="pytest -q 通过", blackbox="无运行时变更（纯文档/测试夹具）", review="PASS"):
    import re
    text = note_path.read_text(encoding="utf-8")
    for label, value in (("测试", tests), ("黑盒", blackbox), ("review", review)):
        text = re.sub(
            rf"^- {re.escape(label)}：待执行时填写.*$",
            f"- {label}：{value}",
            text,
            flags=re.MULTILINE,
        )
    note_path.write_text(text, encoding="utf-8")


def prepare_finish(
    worktree, tid, slug, *, mutate=None, tick_ac=True, summary=True, evidence=True,
    stage=True, message="feat: 完成 task\n",
):
    """布置 worktree，使 finish 的全部前置检查通过；返回 commit message 文件路径。

    顺序固定：改交付内容 → 暂存 → 打勾与验证摘要（进 task 目录，不影响暂存检查）→
    以最终内容生成 PASS 证据。message 文件放在仓外，不制造未跟踪文件。
    """
    worktree = Path(worktree)
    task_dir = worktree / "docs" / "tasks" / f"{tid}_{slug}"
    if mutate:
        mutate(worktree)
    if stage:
        git_in(worktree, "add", "-A", "--", ".", f":(exclude)docs/tasks/{tid}_{slug}")
    if tick_ac:
        spec = task_dir / "task.md"
        spec.write_text(spec.read_text(encoding="utf-8").replace("- [ ] AC-0001", "- [x] AC-0001"),
                        encoding="utf-8")
    if summary:
        fill_summary(task_dir / "progress.md")
    if evidence:
        for name in ("review_code.md", "review_test.md", "review_general.md"):
            (task_dir / name).unlink(missing_ok=True)  # 内容变化后旧证据必然 stale，重新生成
        fm, _ = parse_front_matter(task_dir / "progress.md")
        ensure_review_evidence(worktree, task_dir, fm["diff_anchor"])
    message_file = worktree.parent / f"{worktree.name}_commit_message.txt"
    message_file.write_text(message, encoding="utf-8")
    return message_file
