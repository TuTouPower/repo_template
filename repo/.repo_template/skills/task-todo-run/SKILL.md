---
name: task-todo-run
description: 仅在用户显式输入 /task-todo-run 时调用，禁止自然语言隐式自动触发。按给定顺序串行执行固定 todo/active task 队列：task-work 实施、run-close 收尾；merge 与全量回归门禁不在启动授权内，整链完成后统一询问。
disable-model-invocation: true
---

# task-todo-run

按给定顺序串行执行固定 `todo`（及待恢复 `active`）task 队列。单 task 实施由 `task-work` 完成，合并与合并前全量回归由 `task-integrate` 完成。严禁将 `draft`、`parked` 或已终态 task 纳入执行队列。

## 组合契约

仅用户显式 `/` 入口或 `registry.json` 已登记父流程（`task-auto-run`）可执行；作为子流程时由父流程直接读取本正文，原样传递参数、identity、owner_id 与授权，不扩大授权。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 授权与队列

执行范围严格限定在已获授权的队列成员内，队列外任务绝不执行。merge 不在启动授权内，队列处理完后必须单独向用户请求明确授权。

- 显式指定 `tNNNN` 或由 `task-auto-run` 传入的已获授权目标队列：成员必须均处于可调度状态（`todo` 或待恢复 `active`）；执行范围严格锁定为给定的成员序列；队列内成员按指定顺序执行到各自实现 commit 与 `run-close` 收尾，不逐 task 询问 commit。无论显式指定还是无参启动，在 `run-begin` 前均须先用 `classify_governance_dirty_paths` 检查主仓工作区：若存在前置治理资产白名单内未提交文档（`tasks`/`reviews`/`spikes`/`findings`/`specs`/`decisions`/`handoff.md`），经用户确认后前置归档提交至 `HEAD` 再 `run-begin`；存在任何非白名单业务代码脏改动（或删除/冲突/过期状态任务）则立即阻断。
- 无参数独立调用：必须先列出 `task.py plan --serial --json` 拟定执行的成员清单（仅含 `todo`/`active`，含 `tid`、title、顺序、所属链与 base）并向用户确认，取得明确同意后方可开始执行，禁止静默全量执行。
- `draft` / `parked` / `done` / `dropped` 严禁作为新执行成员；若用户显式点名了 `draft` 或 `parked`，报错拒绝并提示先走 `task-todo-create`（或低风险直修 `/task-draft-run`、全仓自动分流 `/task-auto-run`）。
- 队列启动后成员和顺序固定；依赖必须位于依赖者之前。队列外依赖须在 `run-begin` 前已 `done`。
- 队列按[执行拓扑](../../docs/architecture.md#%E6%89%A7%E8%A1%8C%E6%8B%93%E6%89%91%E4%B8%8E%E5%85%AD%E6%80%81%E5%88%86%E7%A6%BB)分链。执行前运行 `task.py plan --serial --json {队列 tid 按顺序}`，读取 `members[]` 的 `chain`、`base.tid`、`base.branch` 与 `queue_chains[]` 的 `tail`；队列启动后沿用该结果。

## 执行

主路径只传 `tid` 与本会话 `owner_id`（唯一标识，队列内复用同一个）；`attempt`、`execution_id` 由脚本解析并回显，不手动传递。

对每个 `tNNNN`：

1. 新 `todo` task：`task.py run-begin {tid} --owner-id {owner_id}`，一次完成建分支、建 worktree、reserve 与 claim 并输出 JSON identity。该成员 `base.tid` 非空时加 `--base {base.branch}`；链首不加 `--base`，以默认分支起步。已有 `active`、attempt、worktree 或同名分支时脚本拒绝并提示恢复：运行 `task.py recovery inspect {tid}`，按其 phase 与 `.repo_template/docs/recovery.md` 处理，不重复 `run-begin`。
2. 在登记 worktree 直接读取 `task-work/SKILL.md` 正文执行，原样传递 `tid` 与 `owner_id`；不通过原生 Skill 工具调用。若实施期主仓先合入了基线修复，可在 worktree 内运行 `task.py rebase {tid} --owner-id {owner_id}` 原子前移 `diff_anchor` 续跑。`task-work` 止于 `finish` 提交的实现 commit。
3. 回到主仓：`task.py run-close {tid} --owner-id {owner_id} --result done`，一次完成 terminal completed、report done 与 exact cleanup；中途失败按提示重跑同一命令（重入安全）。
4. 同链后继的 `--base` 是刚完成的前一成员分支；其它链的成员各自从默认分支起步，互不继承。

阻塞时 task 保持 `active`：实施笔记记录原因和恢复入口，主仓运行 `task.py run-close {tid} --owner-id {owner_id} --result blocked --reason {原因}`，保留 worktree，只停当前链：同链排在它之后的成员全部跳过，继续执行其它链。无法继续的失败用 `--result failed [--class infra|task|contract] --reason {原因}`，同样只停所在链。

用户补齐条件后，`task.py recovery inspect {tid}` 判定 phase 为 `retry_ready`，按 `recovery.md` 用 `task.py recovery resume {tid} --owner-id {owner_id}` 开新 attempt 继续；新 attempt 不重置 review/verify 历史。用户批准追加轮次上限时，主仓 `todo` 可用 `task.py edit {tid ...} --review-limit <N> --verify-limit <M> --reason ...` 单条或批量调整，`active` 任务须在自身 worktree 内单条执行 `task.py edit {tid} ...`。

`recovery`（`inspect / resume / unwind / reopen / txn-clear / ledger-import / ledger-tail`）只在故障与异常中断恢复时使用（含合并全量门禁检出真实缺陷后的受控重开）；`running` 恢复先核 `owner_id`，跨会话接管规程见 `recovery.md`，原会话存活则停止，禁止复用他人 `owner_id`。`done` 后 `review stale` 按 `recovery.md` 的 review 修复规程处理。

## 合并

所有可执行成员处理完并 cleanup 后，一次性向用户列出全部待合 `standard` `done` 分支并询问是否 merge：统一使用 `task.py integrate {tid}`（脚本自动识别单体分支或线性链尾 `queue_chains[].tail`）；被阻塞的链只列已完成的前缀，阻塞与跳过成员保留现场不列入。用户同意后按完成顺序逐项直接读取 `task-integrate` 正文合并（合并前统一运行 `docs/blueprint/testing.md` 的 `full_gate_cmd` 全量门禁；若检出真实缺陷，中止合并并通过 `task.py recovery reopen` 受控重开修复重审）；不同意则保留分支。不 push。

## 停止

遇到以下情况保留现场，只停当前链（`run-close --result blocked`），跳过同链后续成员，继续其它链：

- preflight、靶向测试、端到端实景黑盒或 review 门禁无法闭环；
- 需要解锁设备/桌面、密钥、账号、外部环境或产品决策。

遇到以下情况停止整个队列：

- merge 冲突无法可靠裁决；
- 工作区所有权或无关业务脏改动冲突；
- 用户指定停止。

队列结束或整体停止时报告：已完成成员、阻塞点（`tid` 与原因）、被跳过成员（`tid` 与所属阻塞点）和剩余队列。
