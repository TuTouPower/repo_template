#!/usr/bin/env python3
"""spikes.py - spike 目录的条目分配、状态流转与列举入口。

一 spike 一目录：`docs/spikes/sNNNN_{slug}/`（四位定长 0001~9999），`report.md` 包含元数据 Front Matter；有实验代码
自行加 `code/`。终生固定在 `docs/spikes/`，不再移动到 `docs/archive/spikes/`。

用法：
  python3 .repo_template/scripts/spikes.py new <slug> [--title ...]
  python3 .repo_template/scripts/spikes.py list [--state {active,completed,superseded,unknown,all}]
  python3 .repo_template/scripts/spikes.py complete <sid> [--write]
  python3 .repo_template/scripts/spikes.py supersede <sid> --by <successor_sid> --reason "..." [--write]

list 对 front matter 损坏或缺失的 spike 打印 stderr 警告并归入 unknown，不静默吞错。
"""

from _runtime import require_python, run

require_python()

import argparse
from repo_persistence.context import RepoContext, TaskDataError
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from repo_persistence.id_scan import (
    IdScanError,
    _assert_no_symlink,
    allocate_dir,
    canonical_entry_id,
    id_lock,
    parse_entry_dir_name,
)
from repo_persistence.markdown_format import MdFormatError, format_file
from repo_persistence import context as ctx
from repo_persistence.markdown import (
    parse_front_matter,
    parse_front_matter_text,
    write_front_matter,
)
from repo_services.finalization import validate_spike
from repo_services.spikes import (
    SLUG_RE,
    SpikeMetadataError,
    _canonical_sid,
    find_spike_dir,
    load_validated_spike,
    spike_dir_slug,
    validate_spike_metadata,
)

PREFIX = "s"


def _load_spike_or_exit(
    root: Path, sid: str, *, as_successor: bool = False
) -> tuple[Path, Path, dict, str]:
    """委托 load_validated_spike 完成入口校验，按主条目或替代目标语义映射 CLI 退出文案。"""
    try:
        return load_validated_spike(root, sid)
    except FileNotFoundError as err:
        if as_successor:
            sys.exit(f"错误: 替代目标{err}")
        sys.exit(f"错误: {err}")
    except SpikeMetadataError as err:
        if as_successor and ("未找到 spike" in str(err) or "缺目录 docs/spikes" in str(err)):
            sys.exit(f"错误: 替代目标 {sid} 不存在")
        if as_successor:
            sys.exit(f"错误: 替代目标元数据非法：{err}")
        sys.exit(f"错误: {err}")
    except Exception as err:
        if as_successor:
            sys.exit(f"错误: 替代目标元数据非法：{err}")
        sys.exit(f"错误: {err}")


def cmd_new(args: argparse.Namespace) -> None:
    repo = args.repo
    slug = args.slug or args.slug_opt
    if not slug:
        sys.exit("错误: 缺少 slug 参数")
    if not SLUG_RE.match(slug):
        sys.exit(f"错误: slug 须匹配 {SLUG_RE.pattern}（收到 {slug!r}）")
    if not (repo.toolkit_root / "docs/spike_report_template.md").is_file():
        raise IdScanError(f'缺模板 {(repo.toolkit_root / "docs/spike_report_template.md").relative_to(repo.root).as_posix()}')

    template_text = (repo.toolkit_root / "docs/spike_report_template.md").read_text(encoding="utf-8")
    if not template_text.startswith("---"):
        raise IdScanError(
            f'模板缺少标准 Front Matter (---)：{(repo.toolkit_root / "docs/spike_report_template.md").relative_to(repo.root).as_posix()}'
        )
    content = template_text.replace("{slug}", slug).replace(
        "{created_at}", ctx.now_iso()
    )

    if args.title:
        title = args.title.strip()
        if "# Spike report" in content:
            content = content.replace("# Spike report", f"# Spike report: {title}")
        elif "{title}" in content:
            content = content.replace("{title}", title)

    try:
        path = allocate_dir(
            repo.root,
            prefix=PREFIX,
            target_dir=(repo.root / "docs/spikes"),
            slug=slug,
            files={"report.md": content},
            formatter=format_file,
        )
    except (IdScanError, MdFormatError) as error:
        sys.exit(f"错误: {error}")
    print(path.relative_to(repo.root).as_posix())


def cmd_list(args: argparse.Namespace) -> None:
    repo = args.repo
    if (repo.root / "docs/spikes").is_symlink():
        raise IdScanError(f'拒绝经软链目录列举 spike：{(repo.root / "docs/spikes")}')
    if not (repo.root / "docs/spikes").is_dir():
        print("(no spikes)")
        return
    rows: list[tuple[str, str]] = []
    for path in sorted((repo.root / "docs/spikes").iterdir()):
        if path.is_symlink() or not path.is_dir() or parse_entry_dir_name(PREFIX, path.name) is None:
            continue
        report = path / "report.md"
        status = "unknown"
        if report.is_file() and not report.is_symlink():
            try:
                fm, _ = parse_front_matter(report)
                validate_spike_metadata(
                    fm,
                    expected_sid=canonical_entry_id(PREFIX, parse_entry_dir_name(PREFIX, path.name)[0]),
                    expected_slug=spike_dir_slug(path),
                )
                status = fm.get("status", "unknown")
            except Exception as error:
                status = "unknown"
                sys.stderr.write(
                    f"警告：{path.name} 元数据非法，按 unknown 处理：{error}\n"
                )
        else:
            if report.is_symlink():
                sys.stderr.write(f"警告：{path.name} report.md 为软链，按 unknown 处理\n")
            else:
                sys.stderr.write(f"警告：{path.name} 缺 report.md，按 unknown 处理\n")
        if args.state == "all" or status == args.state:
            rows.append((status, path.name))
    if not rows:
        print("(no spikes)")
        return
    for status, name in sorted(rows, key=lambda row: row[1]):
        print(f"{status:<10} {name}")


def cmd_complete(args: argparse.Namespace) -> None:
    repo = args.repo
    sid = args.sid
    spike_dir, report, fm, body = _load_spike_or_exit(repo.root, sid)

    current_status = fm.get("status")
    if current_status == "completed":
        sys.exit(f"错误: spike {sid} 已处于 completed 状态")
    if current_status == "superseded":
        sys.exit(f"错误: spike {sid} 已处于 superseded 状态，无法 complete")

    try:
        validate_spike(repo.root, spike_dir)
    except (ValueError, ctx.TaskDataError) as err:
        sys.exit(f"错误: spike {sid} 闭环校验未通过：{err}")

    if not args.write:
        print(f"dry-run: spike {sid} 闭环校验通过，可标记为 completed（加 --write 落盘）")
        return

    with id_lock(repo.root):
        spike_dir, report, fm, body = _load_spike_or_exit(repo.root, sid)
        if fm.get("status") == "completed":
            sys.exit(f"错误: spike {sid} 已处于 completed 状态")
        if fm.get("status") == "superseded":
            sys.exit(f"错误: spike {sid} 已处于 superseded 状态，无法 complete")
        try:
            validate_spike(repo.root, spike_dir)
        except (ValueError, ctx.TaskDataError) as err:
            sys.exit(f"错误: spike {sid} 闭环校验未通过：{err}")
        fm["status"] = "completed"
        fm.pop("superseded_by", None)
        fm.pop("reason", None)
        if report.is_symlink():
            sys.exit(f"错误: 拒绝向软链写入：{report}")
        _assert_no_symlink(repo.root, report)
        write_front_matter(report, fm, body)

    print(f"已完成 spike {sid}：{spike_dir.name}")


def check_supersede_cycle(root: Path, sid: str, successor_sid: str) -> None:
    """检测若将 sid 替代为 successor_sid 是否会形成循环引用；检测到环则退出阻断。"""
    visited = {sid}
    curr = successor_sid
    while curr:
        if curr in visited:
            sys.exit(f"错误: 严禁循环引用：检测到替代循环涉及 {curr}")
        visited.add(curr)
        try:
            curr_dir = find_spike_dir(root, curr)
        except SpikeMetadataError:
            break
        report = curr_dir / "report.md"
        if not report.is_file():
            break
        try:
            curr_fm, _ = parse_front_matter(report)
        except Exception:
            break
        if curr_fm.get("status") == "superseded":
            curr = curr_fm.get("superseded_by")
        else:
            break


def cmd_supersede(args: argparse.Namespace) -> None:
    repo = args.repo
    sid = args.sid
    try:
        _canonical_sid(sid)
    except SpikeMetadataError as err:
        sys.exit(f"错误: {err}")
    successor_sid = args.by
    try:
        _canonical_sid(successor_sid)
    except SpikeMetadataError:
        sys.exit(f"错误: --by 参数格式应为四位 sNNNN（如 s0002），收到 {successor_sid!r}")

    if not args.reason or not args.reason.strip():
        sys.exit("错误: --reason 不能为空")
    if "\n" in args.reason or "\r" in args.reason:
        sys.exit("错误: --reason 严禁包含换行符")
    reason = args.reason.strip()

    if sid == successor_sid:
        sys.exit(f"错误: 严禁自引用：{sid} 不能替代自身")

    spike_dir, report, fm, body = _load_spike_or_exit(repo.root, sid)
    if fm.get("status") == "superseded":
        sys.exit(f"错误: spike {sid} 已处于 superseded 状态")

    succ_dir, _succ_report, succ_fm, _ = _load_spike_or_exit(
        repo.root, successor_sid, as_successor=True
    )

    # 循环引用检查：若将 sid 替代为 successor_sid，检测是否存在反向或传递循环
    check_supersede_cycle(repo.root, sid, successor_sid)

    if succ_fm.get("status") != "completed":
        sys.exit(
            f"错误: 替代目标 {successor_sid} 状态必须为 completed（当前为 {succ_fm.get('status')}）"
        )

    try:
        validate_spike(repo.root, succ_dir)
    except (ValueError, ctx.TaskDataError) as err:
        sys.exit(f"错误: 替代目标 {successor_sid} 证据校验未通过：{err}")

    if not args.write:
        print(f"dry-run: spike {sid} 可替代为 {successor_sid}（加 --write 落盘）")
        return

    with id_lock(repo.root):
        spike_dir, report, fm, body = _load_spike_or_exit(repo.root, sid)
        if fm.get("status") == "superseded":
            sys.exit(f"错误: spike {sid} 已处于 superseded 状态")
        check_supersede_cycle(repo.root, sid, successor_sid)
        succ_dir, _succ_report, succ_fm, _ = _load_spike_or_exit(
            repo.root, successor_sid, as_successor=True
        )
        if succ_fm.get("status") != "completed":
            sys.exit(
                f"错误: 替代目标 {successor_sid} 状态必须为 completed（当前为 {succ_fm.get('status')}）"
            )
        try:
            validate_spike(repo.root, succ_dir)
        except (ValueError, ctx.TaskDataError) as err:
            sys.exit(f"错误: 替代目标 {successor_sid} 证据校验未通过：{err}")
        fm["status"] = "superseded"
        fm["superseded_by"] = successor_sid
        fm["reason"] = reason
        if report.is_symlink():
            sys.exit(f"错误: 拒绝向软链写入：{report}")
        _assert_no_symlink(repo.root, report)
        write_front_matter(report, fm, body)

    print(f"已替代 spike {sid} -> {successor_sid}")


def main(argv: list[str] | None = None, *, repo: RepoContext | None = None) -> None:
    parser = argparse.ArgumentParser(description="spike 条目分配与状态流转")
    parser.add_argument("--root", type=Path, help="目标仓库根（默认脚本所在仓库）")
    sub = parser.add_subparsers(dest="command", required=True)

    new_parser = sub.add_parser("new", help="锁内取号并从模板建 spike 目录")
    new_parser.add_argument("slug", nargs="?", help="snake_case 主题标识")
    new_parser.add_argument("--slug", dest="slug_opt", help="snake_case 主题标识")
    new_parser.add_argument("--title", help="可选 Spike 标题")
    new_parser.set_defaults(func=cmd_new)

    list_parser = sub.add_parser("list", help="列举 spike")
    list_parser.add_argument(
        "--state",
        choices=("active", "completed", "superseded", "unknown", "all"),
        default="active",
        help="按状态过滤（默认 active；损坏/缺 report.md 的条目归 unknown）",
    )
    list_parser.set_defaults(func=cmd_list)

    complete_parser = sub.add_parser("complete", help="闭环并标记 spike 为 completed")
    complete_parser.add_argument("sid", help="spike sid（如 s0001）")
    complete_parser.add_argument("--write", action="store_true", help="落盘（默认 dry-run）")
    complete_parser.set_defaults(func=cmd_complete)

    supersede_parser = sub.add_parser("supersede", help="标记 spike 为 superseded 并指定有效后继")
    supersede_parser.add_argument("sid", help="被替代的 spike sid（如 s0001）")
    supersede_parser.add_argument("--by", required=True, help="替代目标的 spike sid（如 s0002）")
    supersede_parser.add_argument("--reason", required=True, help="替代原因")
    supersede_parser.add_argument("--write", action="store_true", help="落盘（默认 dry-run）")
    supersede_parser.set_defaults(func=cmd_supersede)

    args = parser.parse_args(argv)
    args.repo = repo if repo is not None else (RepoContext.for_root(args.root) if args.root else RepoContext.from_code_location(__file__))
    try:
        args.func(args)
    except (IdScanError, TaskDataError) as e:
        sys.exit(str(e))


if __name__ == "__main__":
    run(main)
