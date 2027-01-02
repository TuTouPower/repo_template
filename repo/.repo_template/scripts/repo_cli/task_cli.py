"""Argument parser and command routing for task.py."""

import argparse
import sys
from pathlib import Path

import repo_persistence.context as ctx

from repo_services.control import (
    cmd_run_begin,
    cmd_run_close,
    cmd_view,
)
from repo_services.integration.merge import cmd_integrate
from repo_services.execution_service import cmd_finish
from repo_services.preflight_service import cmd_preflight
from repo_services.rebase_service import cmd_rebase
from repo_services.task_query_service import cmd_list, cmd_show
from repo_services.task_service import cmd_add, cmd_edit, cmd_park, cmd_promote, cmd_revive
from repo_services.task_state_service import cmd_drop, cmd_rewind
from repo_services.plan import cmd_plan
from repo_services.recovery import (
    cmd_finish_txn_clear,
    cmd_ledger_import,
    cmd_recovery,
    cmd_recovery_ledger_tail,
    cmd_recovery_reopen,
    cmd_recovery_resume,
    cmd_recovery_unwind,
)
from repo_services.review_service import cmd_review_status
from repo_services.specs import cmd_specs_list


def _add_identity(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--attempt", type=int, help="省略时自动解析；仅 recovery 指定 exact identity 时提供")
    parser.add_argument("--execution-id", help="与 --attempt 同时提供或同时省略")


def main(argv: list[str] | None = None, *, repo: ctx.RepoContext | None = None):
    parser = argparse.ArgumentParser(
        description=f"task 状态入口（状态权威 = {ctx.PROGRESS_FILE}；执行权威 = exact attempt identity）"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    # 1. 生命周期（7 个）
    add = sub.add_parser("add", help="新增 task（默认 todo；传 --draft 创建草稿）")
    add.add_argument("--title", required=True)
    add.add_argument("--slug", required=True)
    add.add_argument("--draft", action="store_true", help="创建 draft 轻量草稿（仅写 ## 背景）")
    add.add_argument("--kind", choices=ctx.TASK_KINDS, default=ctx.DEFAULT_TASK_KIND,
                     help="task 类型：entry（需求/待办）或 bug（缺陷根因）")
    add.add_argument("--spec", default="", help="可选关联的 active spec slug（多个用逗号分隔）")
    add.add_argument("--note", default="")
    add.add_argument("--review-level", choices=ctx.REVIEW_LEVELS, default=None,
                     help="仅 todo 使用；默认 full，--draft 时不得传")
    add.set_defaults(func=cmd_add)

    edit = sub.add_parser(
        "edit",
        help="修改 task 元数据、调度边，或调增轮次上限/升级 review_level（多 tid 批量仅支持主仓 todo；active 仅支持自身 worktree 单任务）",
    )
    edit.add_argument("tids", nargs="+", help="单个 tid，或仅调增主仓 todo 的 review/verify 上限时传多个 tid")
    edit.add_argument("--title")
    edit.add_argument("--spec", help="设置关联的 active spec slug（多个用逗号分隔；传空串清空）")
    edit.add_argument("--note")
    edit.add_argument("--note-append")
    edit.add_argument("--review-level", choices=ctx.REVIEW_LEVELS)
    edit.add_argument("--review-limit", type=int, help="调增 review 轮次上限（须 > 当前值且配 --reason；主仓 todo 支持多 tid 批量，active 仅自身 worktree 单任务）")
    edit.add_argument("--verify-limit", type=int, help="调增 verify 轮次上限（须 > 当前值且配 --reason；主仓 todo 支持多 tid 批量，active 仅自身 worktree 单任务）")
    edit.add_argument("--reason", help="调增上限或 active 升级 review_level 时必填")
    edit.add_argument("--depends-on")
    edit.add_argument("--depends-append")
    edit.add_argument("--depends-remove")
    edit.add_argument("--conflicts-with")
    edit.add_argument("--conflicts-append")
    edit.add_argument("--conflicts-remove")
    edit.set_defaults(func=cmd_edit)

    promote = sub.add_parser("promote", help="draft -> todo：原位追加契约骨架并校验升格")
    promote.add_argument("tid")
    promote.add_argument("--scaffold", action="store_true", help="只追加契约区与上下文区骨架，保持 draft 待填")
    promote.add_argument("--review-level", choices=ctx.REVIEW_LEVELS, default=None,
                         help="晋升 todo 时设定 review_level（默认 full）")
    promote.set_defaults(func=cmd_promote)

    park = sub.add_parser("park", help="draft -> parked：暂搁草稿（不进默认计划与批扫）")
    park.add_argument("tid")
    park.add_argument("--reason", required=True, help="非空暂搁理由，写入 note 与实施笔记")
    park.set_defaults(func=cmd_park)

    revive = sub.add_parser("revive", help="parked -> draft：复活暂搁草稿")
    revive.add_argument("tid")
    revive.add_argument("--note", default="", help="可选更新备注；默认清空暂搁理由")
    revive.set_defaults(func=cmd_revive)

    drop = sub.add_parser("drop", help="非终态 -> dropped（强制记录结案归因 --resolution）")
    drop.add_argument("tid")
    drop.add_argument("--resolution", required=True, choices=ctx.VALID_DROP_RESOLUTIONS,
                      help="放弃归因：obsolete / duplicate / combined / rejected")
    drop.add_argument("--reason", required=True)
    drop.set_defaults(func=cmd_drop)

    rewind = sub.add_parser("rewind", help="审计撤回（active -> todo；dropped -> draft | todo）")
    rewind.add_argument("tid")
    rewind.add_argument("--to", choices=("draft", "todo"),
                        help="target 状态（dropped 默认按契约完整性自动判 draft/todo）")
    rewind.add_argument("--yes", action="store_true")
    rewind.add_argument("--reason", required=True)
    rewind.set_defaults(func=cmd_rewind)

    # 2. 执行、门禁与合并（7 个）
    preflight = sub.add_parser("preflight", help="开干前门禁（只检查 todo / active）")
    preflight.add_argument("tid")
    preflight.add_argument("--allow-todo", action="store_true")
    preflight.add_argument("--creation", action="store_true", help="只验 todo 创建有效性；已分类 BLOCKING 不阻断创建")
    preflight.add_argument("--ref")
    preflight.add_argument("--require-verified", action="store_true")
    preflight.add_argument("--owner-id", help="当前会话执行权，须与 ledger claim 一致")
    preflight.set_defaults(func=cmd_preflight)

    run_begin = sub.add_parser(
        "run-begin",
        help="建分支与 worktree → reserve → claim 一次完成，输出 JSON identity（已有现场交 recovery）",
    )
    run_begin.add_argument("tid")
    run_begin.add_argument("--owner-id", required=True, help="当前会话唯一标识，写入 ledger claim")
    run_begin.add_argument(
        "--session-id",
        help="可选宿主真实 session ID（未传时自动读取宿主环境变量）；启用状态行绑定",
    )
    run_begin.add_argument("--base", help="可选上一已完成 task 分支")
    run_begin.set_defaults(func=cmd_run_begin)

    rebase = sub.add_parser(
        "rebase",
        help="活跃 worktree 原生重定基：安全前移至目标基线并原子更新 diff_anchor",
    )
    rebase.add_argument("tid")
    rebase.add_argument("--onto", help="目标基线 ref/SHA（默认主仓默认分支最新 HEAD）")
    rebase.add_argument("--owner-id", required=True, help="当前会话执行权，须与 ledger claim 一致")
    rebase.set_defaults(func=cmd_rebase)

    review_status = sub.add_parser(
        "review-status",
        help="读 review 报告与处置表输出 verdict/证据完整性/回归轮次（与 finish/integrate 同源）",
    )
    review_status.add_argument("--task-dir", required=True)
    review_status.set_defaults(func=cmd_review_status)

    finish = sub.add_parser(
        "finish",
        help="active -> done（worktree 事务提交），或 --direct 在主仓完成 draft 直修并提交",
    )
    finish.add_argument("tid")
    finish.add_argument("--owner-id", help="标准通道必填，须与 ledger claim 一致（--direct 时不传）")
    finish.add_argument("--direct", action="store_true", help="主仓默认分支低风险 draft 直修 -> done[direct]")
    finish.add_argument("--message-file", required=True, help="实现 commit message 文件（仓外或 .scratch/）")
    finish.set_defaults(func=cmd_finish)

    run_close = sub.add_parser(
        "run-close",
        help="按结果写 terminal + report（done 另 exact cleanup）；重入安全",
    )
    run_close.add_argument("tid")
    run_close.add_argument("--owner-id", required=True, help="须与 ledger claim 一致")
    run_close.add_argument(
        "--session-id",
        help="可选宿主真实 session ID（未传时自动读取宿主环境变量）；解除该会话状态行绑定",
    )
    run_close.add_argument("--result", required=True, choices=("done", "blocked", "failed"))
    run_close.add_argument("--class", dest="fail_class", choices=ctx.LEDGER_FAIL_CLASSES,
                           help="仅 --result failed")
    run_close.add_argument("--reason", help="blocked/failed 的原因，写入 report")
    run_close.set_defaults(func=cmd_run_close)

    integrate = sub.add_parser("integrate", help="合并单体分支或线性 task 链尾；无 tid 只列候选")
    integrate.add_argument("tid", nargs="?")
    _add_identity(integrate)
    integrate.add_argument(
        "--verify",
        action="store_true",
        help="在 pending merge 状态下执行 testing.md 的 full_gate_cmd 并写入绑定当前 staged tree 的验证凭证",
    )
    integrate.add_argument("--continue", dest="continue_merge", action="store_true")
    integrate.add_argument(
        "--skip-gate",
        action="store_true",
        help="仅配合 --continue 与 --reason：用户明确批准跳过本次 full_gate_cmd 时使用",
    )
    integrate.add_argument("--reason", help="配合 --skip-gate 填写跳过全量回归门禁的明确理由")
    integrate.add_argument("--keep-branch", action="store_true", help="仅在 --continue 收尾或幂等重入时保留已合入分支")
    integrate.set_defaults(func=cmd_integrate)

    # 3. 只读查询、规划与视图（5 个）
    listing = sub.add_parser("list", help="列出 task（默认返回有效状态；支持重复 --status）")
    listing.add_argument("--status", action="append", choices=ctx.LIST_STATUSES,
                         help="按状态过滤（可重复指定）")
    listing.add_argument("--ref", help="仅读取指定本地分支快照")
    listing.add_argument("--json", action="store_true", help="机器可读导出到 stdout（不落盘）")
    listing.set_defaults(func=cmd_list)

    show = sub.add_parser("show", help="显示 task front matter（主仓可定位旁支草稿）")
    show.add_argument("tid")
    show.add_argument("--ref")
    show.set_defaults(func=cmd_show)

    plan = sub.add_parser(
        "plan",
        help="本波并发链推荐（只读；含 title 与可复制 /task-todo-run）",
        description=(
            "按当前调度状态重算本波并发链。链首为 active 表示接续运行中 "
            "（task-todo-run 进已有 worktree）；runnable 表示新启动。"
            "状态变化后重跑得下一批。"
        ),
    )
    plan.add_argument(
        "--serial",
        action="store_true",
        help=(
            "全串行队列（依赖序 + 冲突对序号小者先）；按队列内 depends_on / conflicts_with "
            "分链，输出每个成员的 chain 与 base"
        ),
    )
    plan.add_argument(
        "tids",
        nargs="*",
        help="显式 tid 队列（须配合 --serial；保持给定顺序，依赖须排在依赖者之前）",
    )
    plan.add_argument(
        "--copy",
        action="store_true",
        help="只输出可粘贴的 /task-todo-run 行（active 链首附 # 接续 active）",
    )
    plan.add_argument("--json", action="store_true", help="JSON 输出")
    plan.set_defaults(func=cmd_plan)

    view = sub.add_parser("view", help="task 调度全景与六态分箱终端视图")
    view.set_defaults(func=cmd_view)

    specs = sub.add_parser("specs", help="列出长期 spec 清单（默认仅 active；动态聚合关联 task）")
    specs.add_argument("--all", action="store_true", help="包含 retired")
    specs.add_argument("--json", action="store_true", help="JSON 输出")
    specs.set_defaults(func=cmd_specs_list)

    # 4. 灾难恢复命名空间（1 个，含 7 个子命令）
    recovery = sub.add_parser("recovery", help="中断恢复、受控重开、事务清理与 ledger 灾难恢复命名空间")
    rec_sub = recovery.add_subparsers(dest="recovery_cmd", required=True)

    rec_inspect = rec_sub.add_parser("inspect", help="只读判定中断阶段与推荐恢复步骤（JSON）")
    rec_inspect.add_argument("tid")
    rec_inspect.set_defaults(func=cmd_recovery)

    rec_resume = rec_sub.add_parser("resume", help="恢复或接管 active worktree（按现场安全执行 claim 或 reserve+claim）")
    rec_resume.add_argument("tid")
    rec_resume.add_argument("--owner-id", required=True)
    rec_resume.add_argument("--session-id")
    rec_resume.add_argument("--model")
    _add_identity(rec_resume)
    rec_resume.add_argument("--replace-owner")
    rec_resume.add_argument("--confirm-stopped", action="store_true")
    rec_resume.set_defaults(func=cmd_recovery_resume)

    rec_unwind = rec_sub.add_parser("unwind", help="撤销与 review 内容不一致的实现 commit，退回 active（仅 review_mismatch 现场）")
    rec_unwind.add_argument("tid")
    rec_unwind.add_argument("--reason", required=True)
    _add_identity(rec_unwind)
    rec_unwind.set_defaults(func=cmd_recovery_unwind)

    rec_reopen = rec_sub.add_parser(
        "reopen",
        help="将已关闭（done）但未合入主干的标准分支受控重开为 active 新 attempt（支持 --onto 重放至新基线）",
    )
    rec_reopen.add_argument("tid")
    rec_reopen.add_argument("--owner-id", required=True, help="当前会话唯一标识，写入新 attempt 的 ledger claim")
    rec_reopen.add_argument("--reason", required=True, help="非空重开理由，写入账本、progress 与审计日志")
    rec_reopen.add_argument("--onto", help="可选目标基线 ref/SHA（链前驱修复后重放后继或对齐最新主干时指定）")
    rec_reopen.add_argument("--session-id", help="可选宿主真实 session ID（未传时自动读取宿主环境变量）")
    rec_reopen.add_argument("--model", help="可选记录本次重开执行模型")
    _add_identity(rec_reopen)
    rec_reopen.set_defaults(func=cmd_recovery_reopen)

    rec_txn_clear = rec_sub.add_parser("txn-clear", help="清理已完成（committed）的 finish 提交事务 journal")
    rec_txn_clear.add_argument("tid")
    rec_txn_clear.add_argument(
        "--accept-tree-drift",
        action="store_true",
        help="经人工核验落盘提交内容无误后，接受因提交钩子格式化等导致的落盘 tree 漂移（须配 --reason，仍强校验身份/核心资产/标准通道 review 指纹并写审计）",
    )
    rec_txn_clear.add_argument("--reason", help="配合 --accept-tree-drift 填写人工核验依据，写入审计日志")
    rec_txn_clear.set_defaults(func=cmd_finish_txn_clear)

    rec_import = rec_sub.add_parser("ledger-import", help="从严格验证的 standard done 分支/handoff 重建遗失 ledger")
    rec_import.add_argument("tid")
    rec_import.add_argument("--confirm-stopped", action="store_true")
    rec_import.set_defaults(func=cmd_ledger_import)

    rec_tail = rec_sub.add_parser("ledger-tail", help="倒序查看 attempt 账本记录")
    rec_tail.add_argument("--tid")
    rec_tail.add_argument("-n", type=int, default=20)
    rec_tail.set_defaults(func=cmd_recovery_ledger_tail)

    args = parser.parse_args(argv)
    # 入口构造不可变仓库身份，所有子命令显式接收；不再依赖模块级路径。
    args.repo = repo if repo is not None else ctx.RepoContext.from_code_location(Path(__file__))
    try:
        args.func(args)
    except ctx.TaskDataError as error:
        sys.exit(f"{error}\n数据不一致；请提示用户处理。")
    except OSError as error:
        # 磁盘/权限等系统错误统一入口，避免多步命令中途裸 traceback（F20）
        sys.exit(f"{args.cmd} 失败（{error}）")
    except (ValueError, TypeError, AttributeError) as error:
        # 展示层账本/绑定记录非法结构统一降级，避免裸 traceback 打断已完成业务（DS L268）
        sys.exit(f"{args.cmd} 失败（数据结构异常：{error}）；请检查相关 JSON/绑定记录")
