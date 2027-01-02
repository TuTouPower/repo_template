"""Review status service: parse task evidence and evaluate review gates."""

import argparse
import sys
from pathlib import Path

from repo_domain.errors import ReviewDataError
from repo_domain.review import (
    VALID_REVIEW_LEVELS,
    evaluate_review as evaluate_review_domain,
    review_limits,
)
from repo_persistence.review_document import (
    parse_dispositions,
    parse_front_matter,
    parse_review_report,
    read,
)

from repo_persistence import context as ctx
from repo_persistence.context import PROGRESS_FILE, RepoContext, TaskDataError
from repo_persistence.markdown import extract_ac_statuses
from repo_services.monitoring.review_scope import review_scope_fingerprint as monitoring_scope_fingerprint


def current_scope_fingerprint(
    task_dir: Path, diff_anchor: str, *, repo: ctx.RepoContext,
) -> str | None:
    if not diff_anchor:
        return None
    try:
        rel = task_dir.resolve().relative_to(repo.root.resolve())
    except ValueError:
        return None
    return monitoring_scope_fingerprint(diff_anchor, rel.as_posix(), repo_root=repo.root)


def resolve_task_dir(value: str, *, repo: ctx.RepoContext) -> Path:
    root = repo.root.resolve()
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as e:
        raise ReviewDataError(f"task directory must stay inside repository: {value}") from e
    if not candidate.is_dir():
        raise ReviewDataError(f"task directory does not exist: {value}")
    if not (candidate / PROGRESS_FILE).is_file():
        raise ReviewDataError(f"missing {PROGRESS_FILE} in: {value}")
    return candidate


def evaluate_review(
    task_dir: Path, fm: dict, current_scope: str | None, spec_text: str | None = None
) -> dict:
    tid = fm.get("tid", "")
    level = fm.get("review_level") or "full"
    if level not in VALID_REVIEW_LEVELS:
        raise ReviewDataError(f"review_level 非法：{level!r}")
    names = ("general",) if level == "single" else ("code", "test")
    reports = {}
    for axis in names:
        path = task_dir / f"review_{axis}.md"
        reports[axis] = parse_review_report(path, tid, axis) if path.is_file() else None
    if spec_text is None and (task_dir / "task.md").is_file():
        spec_text = read(task_dir / "task.md")
    expected = None if spec_text is None else dict(extract_ac_statuses(spec_text))
    dispositions = parse_dispositions(task_dir / PROGRESS_FILE)
    return evaluate_review_domain(
        tid=tid,
        level=level,
        current_scope=current_scope,
        expected_ac=expected,
        reports=reports,
        dispositions=dispositions,
    )


def run_review_status(task_dir: str, *, repo: ctx.RepoContext) -> tuple[dict, dict[str, int]]:
    resolved = resolve_task_dir(task_dir, repo=repo)
    fm = parse_front_matter(resolved / PROGRESS_FILE)
    if fm.get("review_level", "full") not in VALID_REVIEW_LEVELS:
        raise ReviewDataError(f"review_level must be one of {sorted(VALID_REVIEW_LEVELS)}")
    limits = review_limits(fm)
    scope = current_scope_fingerprint(resolved, fm.get("diff_anchor", ""), repo=repo)
    return evaluate_review(resolved, fm, scope), limits


def cmd_review_status(args: argparse.Namespace) -> None:
    repo = getattr(args, "repo", None)
    if repo is None:
        repo = ctx.RepoContext.from_code_location(Path(__file__))
    try:
        result, limits = run_review_status(args.task_dir, repo=repo)
    except (ReviewDataError, TaskDataError, OSError) as error:
        print(f"review-status=FAIL：{error}", file=sys.stderr)
        sys.exit(1)
    for key, value in result.items():
        if value != "":
            print(f"{key}={value}")
    print(f"max_review_round={limits['review_limit']}")
    print(f"max_verify_round={limits['verify_limit']}")


def main(argv: list[str] | None = None, *, repo: ctx.RepoContext | None = None) -> None:
    parser = argparse.ArgumentParser(description="review 状态门禁（与 finish/integrate 同源）")
    parser.add_argument("--task-dir", required=True)
    parser.add_argument("--root", help="仓库根；找不到 docs/tasks 祖先时必须显式指定")
    args = parser.parse_args(argv)
    if repo is None:
        if args.root:
            root = Path(args.root).expanduser().resolve()
            if not (root / "docs" / "tasks").is_dir():
                print(f"--root {root} 下不存在 docs/tasks；请指定正确的仓库根", file=sys.stderr)
                sys.exit(1)
            repo = ctx.RepoContext.for_root(root)
        else:
            cand = Path(args.task_dir)
            if not cand.is_absolute():
                cand = Path.cwd() / cand
            cand = cand.resolve()
            root = None
            for p in (cand, *cand.parents):
                if (p / "docs" / "tasks").is_dir():
                    root = p
                    break
            if root is None:
                print(
                    f"无法从 {args.task_dir} 定位仓库根（docs/tasks）；"
                    "请用 --root 显式指定仓库根",
                    file=sys.stderr,
                )
                sys.exit(1)
            repo = ctx.RepoContext.for_root(root)
    args.repo = repo
    cmd_review_status(args)


if __name__ == "__main__":
    from _runtime import require_python, run

    require_python()
    run(main)
