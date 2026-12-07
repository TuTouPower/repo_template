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
- `txn-clear {tid}`：当实现 commit 已落盘但私有 `finish` 事务 journal 遗留未清理时，核验父子提交一致后清除已完成 journal；
- `ledger-import {tid} --confirm-stopped`：本机 ledger 丢失但分支和入库回执完整时重建已完成事件；
- `ledger-tail [--tid {tid}] [-n 20]`：只读倒序查看 ledger 原始事件。

`--attempt/--execution-id` 在多数场景由主仓从 ledger 当前 attempt 自动解析；如显式提供须同时给出并与解析结果一致。`run-close` 中途失败时，已写事件不回滚，重跑同一 `run-close` 命令即可（重入安全）。

## finish 回滚语义

`finish`（含标准 worktree 提交与主仓 `--direct` 直修）均先做全部前置检查，任一项失败零写入退出。

- **标准通道（worktree）**：写入阶段依次为持久化提交事务 journal 与快照（worktree 私有 Git 目录）、原位写 `done`（`delivery_mode: standard`）、生成 `handoff.json`、暂存、`git commit -F`。提交结果按 Git 实际状态判定：HEAD 已前进则不回滚；HEAD 未前进且现场与期望一致则精确回滚自身写入；存在 Git 锁或外部改动则保留 journal 并报「提交结果未知」。遗留 journal 由 `recovery inspect {tid}` 报告 `finish_txn_committed` / `finish_txn_rollback_safe` / `finish_txn_unknown`；收尾后可用 `recovery txn-clear {tid}` 清理已完成事务。
- **直修通道（`--direct`）**：在主仓默认分支共用同一套持久提交事务，于公共 Git 目录持久化 `journal.json`（`delivery_mode: direct`）、原 `progress.md` 与 `index` 快照后，原子写入 `done`（`delivery_mode: direct`）与 `handoff.json` 并 `git commit -F`。写入前若存在未结束的 merge / cherry-pick / revert / rebase / bisect 直接零写入拒绝；若超时、进程中断或 hook 拒绝，按唯一父提交 `original_head`、直修 `handoff.json` 与 `expected_tree` 判定提交结果，并通过 `recovery inspect {tid}`（报告 `finish_txn_committed` / `finish_txn_rollback_safe` / `finish_txn_unknown`）与 `finish {tid} --direct`（安全现场幂等回滚续跑）或 `recovery txn-clear {tid}` 闭环，保持调用方原有暂存改动完整无损。

无 journal 的中断现场仍由 `recovery inspect` 按阶段诊断：`finish_interrupted` 停止人工核查，`finished_uncommitted`、`committed_unreported` 按提示收尾（`run-close`）；`review_repair` 按下节处理。

## 轮次上限

`review_limit` / `verify_limit` 在 `progress.md` front matter 持久保存，默认 `5`；只有用户批准后在 worktree 内通过 `task.py edit <tid> --review-limit <N> [--verify-limit <M>] --reason ...` 单调增加绝对上限并记录原因，新 attempt 不清零历史轮次。`--reason` 由调用方填写，代码核对记录与上限严格增加且不接受降低或无理由改动。

## review 门禁失败后的修复

如标准分支已提交且 review 门禁失败（`stale` / `missing` / `format_error` / `FAIL`），保留现场并报告用户；未经用户同意不得修改实现 commit。用户同意后：

- 交付内容未偏离，仅缺审或过程文件瑕疵：在原 worktree 对当前 tip 重新 review，只改 review 过程文件（`progress.md` 正文、`review_*.md`、渲染的 review prompt），用 `git commit --amend --no-edit` 并入同一实现 commit；`amend` 不得改 `handoff.json` 或业务交付文件。
- 交付内容已偏离 `reviewed_scope`（`review_mismatch`）：`amend` 修不好；当无后继分支且 `report` 尚未写入 `done` 时，运行 `task.py recovery unwind {tid} --reason ...` 撤销实现 commit 回到 `active` 重审再 `finish`。

两种修复都要求：没有其它分支包含当前 tip、tip 尚未合入默认分支、且该 attempt 尚未写 `report=done`；不满足时停止并报告。禁止 `rewind` / `resume`。

## 状态恢复与升级

升级到当前单块门禁策略或 v3 四位结构时，先核对 `docs/blueprint/testing.md` 单块门禁（见 [同步规程](sync.md)）。若历史仓残存已退役的 `.repo_template` 旧同步事务或旧 `$GIT_COMMON_DIR/repo_template/graph_transaction/`（`task-combine` 已退役）：未结束或损坏事务会阻断升级，须先在原旧版本工具链完成恢复后重试同步；已完结的历史 `graph_transaction/` 会在 `repo_sync.py apply` 事务内随备份安全退役移除。

各 standard worktree 私有 Git 目录的 `repo-task-execution.json` 留存原 reserve identity，ledger 丢失时用于 fail-closed 诊断，不代替 ledger、不入库。

ledger 丢失但 `standard` `done` 分支和入库 `handoff.json` 完整时，运行 `task.py recovery ledger-import {tid} --confirm-stopped` 原子重建完成事件；主仓直修的 `delivery_mode == "direct"` task 不参与 attempt ledger，明确拒绝 `ledger-import`。active、缺分支、缺回执或坏 review 不可猜补，须从备份恢复。`goal` 快照可用 `task.py goal --reset` 重建或 `--clear` 清除。
