# 多会话接管与状态恢复

执行中断后先运行 `task.py recovery inspect {tid}` 判断现场。日常用法见 `usage.md`，模板同步见 `sync.md`。

## 多会话与接管

多会话仅支持同一机器、同一主 clone 的独立标准通道 task。每个执行会话生成独立 `owner_id`（例如 `python3 -c 'import uuid; print(uuid.uuid4().hex)'`），`run-begin` 在 reserve 后自动 claim；恢复不得复用另一个会话的 `owner_id`。claim 在 ledger 锁内比较并写入；无自动超时。接管须确认原会话已停止，展示 identity/worktree/owner，再用 `--replace-owner <旧owner> --confirm-stopped`。禁止在原会话存活时接管；`preflight` 携 `owner_id`，冲突即停止。

## recovery 命名空间与恢复指令

`task.py recovery inspect {tid}` 只读输出 phase、原 identity、worktree/task_dir 和下一步；Task 目录始终固定在 `docs/tasks/tNNNN_{slug}/`，恢复与诊断只认规范路径，不扫描、不依赖 `docs/archive/tasks/`。主路径 `run-begin` / `run-close` / `finish` 遇到已有现场或中途失败时不做隐式恢复，只报告失败步骤并指向 `recovery`。

全部底层恢复原语已统一收敛到 `task.py recovery`：

- `inspect {tid}`：只读判定当前 phase 与建议命令；
- `resume {tid} --owner-id <owner> [--replace-owner <old> --confirm-stopped] [--session-id <id>]`：
    - `started_without_attempt`：`run-begin` 建好分支/worktree 但未写 `attempt_reserved`，补 reserve + claim 后继续（不重复创建分支）；
    - `executing`（无 owner 或经核验后接管）：在原 identity 上写 `execution_claimed` 并绑定状态行；
    - `retry_ready`（`blocked` / `failed` 之后用户已补齐条件）：自动 allocate 新 attempt + `claim` 后继续原 worktree，不重复 `run-begin`（新 attempt 不重置 `review_limit` / `verify_limit`）。
- `unwind {tid} --reason ...`：撤销已提交但尚未 `run-close --result done` 的问题实现 commit（退回 `diff_anchor`、`progress.md` 还原 `active`）；
- `reopen {tid} --owner-id <owner> --reason ... [--onto <ref>] [--session-id <id>]`：将已 `run-close --result done` 但尚未 `integrated`（未合入主干）的标准通道分支受控重开回 `active` 新 attempt（保留历史 attempt 不可变、追加 `attempt_reopened` 与审计记录、无损重放改动至原基点或 `--onto <新基线>`）；
- `txn-clear {tid} [--accept-tree-drift --reason ...]`：当实现 commit 已落盘但私有 `finish` 事务 journal 遗留未清理时，默认严格核验父子提交与 `expected_tree` 一致后清除已完成 journal；若因消费仓自动格式化钩子改写导致落盘 tree 漂移（`finish_txn_tree_drifted`），经人工核验提交内容与测试无误后可加 `--accept-tree-drift --reason <核验说明>` 强校验身份、核心资产所有权及（标准通道）`review_scope` 一致后写审计清理；
- `ledger-import {tid} --confirm-stopped`：本机 ledger 丢失但分支和入库回执完整时重建已完成事件；
- `ledger-tail [--tid {tid}] [-n 20]`：只读倒序查看 ledger 原始事件。

`task.py rewind {tid} --reason ...` 在撤回 `active -> todo`（或带历史 attempt 的 `dropped`）时，会在清理 worktree 后向 ledger 原子写入 `attempt_terminal(stopped)`（若仍运行）与 `attempt_rewound`（保留历史 attempt 不可变，后续 `run-begin` 递增分配新 attempt）。若因中断或历史版本导致主仓已回 `todo`、无 worktree 且无本地分支但 ledger 仍残留未撤回的非完成 attempt，`recovery inspect` 会维持 `needs_attention` 并提示重跑 `task.py rewind {tid} --yes --reason ...` 审计闭合账本后再 `run-begin`（禁止手工编辑 `ledger.jsonl`）。

`--attempt/--execution-id` 在多数场景由主仓从 ledger 当前 attempt 自动解析；如显式提供须同时给出并与解析结果一致。`run-close` 中途失败时，已写事件不回滚，重跑同一 `run-close` 命令即可（重入安全）。

## finish 回滚语义

`finish`（含标准 worktree 提交与主仓 `--direct` 直修）均先做全部前置检查，任一项失败零写入退出。

- **标准通道（worktree）**：写入阶段依次为持久化提交事务 journal 与快照（worktree 私有 Git 目录）、原位写 `done`（`delivery_mode: standard`）、生成 `handoff.json`、暂存、`git commit -F`。提交结果按 Git 实际状态判定：HEAD 已前进则不回滚；HEAD 未前进且现场与期望一致则精确回滚自身写入；存在 Git 锁或外部改动则保留 journal 并报「提交结果未知」。遗留 journal 由 `recovery inspect {tid}` 报告 `finish_txn_committed` / `finish_txn_tree_drifted` / `finish_txn_rollback_safe` / `finish_txn_unknown`；收尾后可用 `recovery txn-clear {tid}` 清理已完成事务（若仅过程文档被提交钩子格式化改写且 `review_scope` 未变，人工核验后可用 `--accept-tree-drift --reason ...` 带审计清理；若交付内容或 `task.md` 偏离 `review_scope` 则拒绝接受漂移，须走 `recovery unwind`）。
- **直修通道（`--direct`）**：在主仓默认分支共用同一套持久提交事务，于公共 Git 目录持久化 `journal.json`（`delivery_mode: direct`）、原 `progress.md` 与 `index` 快照后，原子写入 `done`（`delivery_mode: direct`）与 `handoff.json` 并 `git commit -F`。写入前若存在未结束的 merge / cherry-pick / revert / rebase / bisect 直接零写入拒绝；若超时、进程中断或 hook 拒绝，按唯一父提交 `original_head`、直修 `handoff.json` 与 `expected_tree` 判定提交结果（即便主干后续继续前移，仍沿主干第一父链精准定位该直修提交，不退化为永久 `unknown`），并通过 `recovery inspect {tid}`（报告 `finish_txn_committed` / `finish_txn_tree_drifted` / `finish_txn_rollback_safe` / `finish_txn_unknown`）与 `finish {tid} --direct`（安全现场幂等回滚续跑）或 `recovery txn-clear {tid} [--accept-tree-drift --reason ...]` 闭环，保持调用方原有暂存改动完整无损。消费仓自定义提交钩子应保持只读并避免改写由 `md_kx` 管理的 Markdown 或已暂存文件。

无 journal 的中断现场仍由 `recovery inspect` 按阶段诊断：`finish_interrupted` 停止人工核查，`finished_uncommitted`、`committed_unreported` 按提示收尾（`run-close`）；`review_repair` 按下节处理。

## 轮次上限

`review_limit` / `verify_limit` 在 `progress.md` front matter 持久保存，默认 `5`；用户批准后可通过 `task.py edit <tid ...> --review-limit <N> [--verify-limit <M>] --reason ...` 单调增加绝对上限并记录原因（主仓 `todo` 支持多 `tid` 批量调整，`active` 仅支持在自身 worktree 内单任务调整），新 attempt 不清零历史轮次。`--reason` 由调用方填写，代码核对记录与上限严格增加且不接受降低或无理由改动。

## review 门禁失败后的修复

如标准分支已提交且 review 门禁失败（`stale` / `missing` / `format_error` / `FAIL`），保留现场并报告用户；未经用户同意不得修改实现 commit。用户同意后：

- 交付内容未偏离，仅缺审或过程文件瑕疵：在原 worktree 对当前 tip 重新 review，只改 review 过程文件（`progress.md` 正文、`review_*.md`、渲染的 review prompt），用 `git commit --amend --no-edit` 并入同一实现 commit；`amend` 不得改 `handoff.json` 或业务交付文件。
- 交付内容已偏离 `reviewed_scope`（`review_mismatch`）：`amend` 修不好；当无后继分支且 `report` 尚未写入 `done` 时，运行 `task.py recovery unwind {tid} --reason ...` 撤销实现 commit 回到 `active` 重审再 `finish`。

两种修复都要求：没有其它分支包含当前 tip、tip 尚未合入默认分支、且该 attempt 尚未写 `report=done`；不满足时停止并报告。禁止 `rewind` / `resume`。

## integrate 全量门禁失败后的受控重开修复

当已关闭（`run-close --result done`）但\*\*尚未合入主干（未 `integrated`）\*\*的标准通道分支或线性链在 `task.py integrate {tid} --verify` 执行 `full_gate_cmd` 时检出真实缺陷，**严禁**在合并暂存区修改非冲突文件（`--verify` 与 `--continue` 共用同一合并树合法性门禁，均会拒绝）：

1. 先执行 `git merge --abort` 退出 pending merge，保留全部任务分支；
2. 对需要修复的成员运行 `task.py recovery reopen {tid} --owner-id <会话> --reason <原因>`（如需直接对齐最新主干或修复后的前驱分支，加 `--onto <目标基线>`）：
    - 原已完成 attempt 的 ledger 记录原样保留，原子追加 `attempt_reopened`、`start`、新 `attempt` 与 `claim` 并写 `tasks_audit.log` 审计；
    - 重新挂载 worktree 并无损重放该成员的实现改动（清除旧 `handoff.json`、`progress.md` 还原 `active` 并更新 `diff_anchor`、保留历史 `review_limit` / `verify_limit`）；
3. 在新 worktree 内修复缺陷、运行定向测试与实景验效、重新完成独立 review（`diff_anchor` 或交付内容变化自动使旧 `review_scope` 失效），再依次执行 `finish` 与 `run-close --result done`；
4. 若修复的是线性链前驱成员（例如 `t0001 -> t0002` 中修复了 `t0001`），待前驱 `run-close --result done` 产生新提交后，对后继成员执行 `task.py recovery reopen t0002 --onto t0001_... --owner-id <会话> --reason <原因>` 重放至新前驱并重验重审；全部重新结案后再次走 `task.py integrate` 三阶段合并。

已 `integrated` 合入主干或 `delivery_mode == "direct"` 的任务历史不可逆，一律拒绝 `recovery reopen`（须新建 task 修复）。

## 状态恢复与升级

升级到当前 **v4** 协议前，消费仓须已处于 v3（`entity_schema.json` `version: 3`），并按 [同步规程](sync.md) 完成 `testing.md` 升级（`## full_gate_cmd` + `## live_verify_guide`）。若历史仓残存已退役的 `.repo_template` 旧同步事务或旧 `$GIT_COMMON_DIR/repo_template/graph_transaction/`：未结束或损坏事务会阻断升级，须先在原旧版本工具链完成恢复后重试同步。

各 standard worktree 私有 Git 目录的 `repo-task-execution.json` 留存原 reserve identity，ledger 丢失时用于 fail-closed 诊断，不代替 ledger、不入库。

ledger 丢失但 `standard` `done` 分支和入库 `handoff.json` 完整时，运行 `task.py recovery ledger-import {tid} --confirm-stopped` 原子重建完成事件；主仓直修的 `delivery_mode == "direct"` task 不参与 attempt ledger，明确拒绝 `ledger-import`。active、缺分支、缺回执或坏 review 不可猜补，须从备份恢复。
