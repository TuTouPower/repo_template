---
name: task-todo-run
description: 按给定顺序串行执行固定 todo/active task 队列：task-work 实施、run-close 收尾；merge 不在启动授权内，整链完成后再询问。仅用户显式粘贴 /task-todo-run 或 /goal 冻结队列时调用。
disable-model-invocation: true
---

# task-todo-run

按给定顺序串行执行固定 `todo`（及待恢复 `active`）task 队列。单 task 实施由 `task-work` 完成，合并由 `task-integrate` 完成。严禁将 `draft`、`parked` 或已终态 task 纳入执行队列。

## 组合契约

仅用户显式 `/` 入口、`/goal` 冻结队列或 `registry.json` 已登记父流程（`task-auto-run`）可执行；作为子流程时由父流程直接读取本正文，原样传递参数、identity、owner_id 与授权，不扩大授权。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 授权与队列

执行范围严格限定在已获授权的队列成员内，队列外任务绝不执行。merge 不在启动授权内，队列处理完后必须单独向用户请求明确授权。

- 显式指定 `tNNNN`、经 `task.py goal --check` 核验的 `/goal` 冻结队列、或由 `task-auto-run` 传入的已获授权目标队列：成员必须均处于可调度状态（`todo` 或待恢复 `active`）；执行范围严格锁定为给定的成员序列；队列内成员按指定顺序执行到各自实现 commit 与 `run-close` 收尾，不逐 task 询问 commit。
- 无参数独立调用：必须先列出 `task.py plan --serial --json` 拟定执行的成员清单（仅含 `todo`/`active`，含 `tid`、title、顺序、所属链与 base）并向用户确认，取得明确同意后方可开始执行，禁止静默全量执行。
- `draft` / `parked` / `done` / `dropped` 严禁作为新执行成员；若用户显式点名了 `draft` 或 `parked`，报错拒绝并提示先走 `task-todo-create`（或低风险直修 `/task-draft-run`、全仓自动分流 `/task-auto-run`）。
- 队列启动后成员和顺序固定；依赖必须位于依赖者之前。队列外依赖须在 `run-begin` 前已 `done`（若未合入主干，链首 `run-begin` 可加 `--base <链尾分支>` 或在未指定 `--base` 时由脚本自动落到未合并依赖分支 tip）。
- 队列按[执行拓扑](../../docs/architecture.md#%E6%89%A7%E8%A1%8C%E6%8B%93%E6%89%91%E4%B8%8E%E5%85%AD%E6%80%81%E5%88%86%E7%A6%BB)分链。执行前运行 `task.py plan --serial --json {队列 tid 按顺序}`（无参数调用直接用默认队列的输出），读取 `members[]` 的 `chain`、`base.tid`、`base.branch` 与 `queue_chains[]` 的 `tail`；队列启动后沿用该结果。

## 执行

主路径只传 `tid` 与本会话 `owner_id`（唯一标识，队列内复用同一个）；`attempt`、`execution_id` 由脚本解析并回显，不手动传递。

对每个 `tNNNN`：

1. 新 `todo` task：`task.py run-begin {tid} --owner-id {owner_id}`，一次完成建分支、建 worktree、reserve 与 claim 并输出 JSON identity。worktree 自动软链接管主仓 `.env` 与 `.worktreeinclude` 命中的忽略路径；未托管的本地环境软链须准确配置 Git 忽略以防阻断 review 与 `finish`。该成员 `base.tid` 非空（链内有前一成员）时加 `--base {base.branch}`；链首 `base.tid` 为空，不加 `--base`，以默认分支起步。已有 `active`、attempt、worktree 或同名分支时脚本拒绝并提示恢复：此时运行 `task.py recovery inspect {tid}`，按其 phase 与 `.repo_template/docs/recovery.md` 处理，不重复 `run-begin`。
2. 在登记 worktree 直接读取 `task-work/SKILL.md` 正文执行，原样传递 `tid` 与 `owner_id`；不通过原生 Skill 工具调用。`task-work` 止于 `finish` 提交的实现 commit。
3. 回到主仓：`task.py run-close {tid} --owner-id {owner_id} --result done`，一次完成 terminal completed、report done 与 exact cleanup；中途失败按提示重跑同一命令（重入安全）。
4. 同链后继的 `--base` 是刚完成的前一成员分支（即当前成员 `plan` 输出的 `base.branch`）；其它链的成员各自从默认分支起步，互不继承。

阻塞时 task 保持 `active`：实施笔记记录原因和恢复入口，主仓运行 `task.py run-close {tid} --owner-id {owner_id} --result blocked --reason {原因}`，保留 worktree，只停当前链：同链排在它之后的成员全部跳过（不 `run-begin`），继续执行其它链的成员。无法继续的失败用 `--result failed [--class infra|task|contract] --reason {原因}`，同样只停所在链。

用户补齐条件后，`task.py recovery inspect {tid}` 判定 phase 为 `retry_ready`，按 `recovery.md` 用 `task.py recovery resume {tid} --owner-id {owner_id}` 开新 attempt 继续；新 attempt 不重置 review/verify 历史。用户批准追加轮次上限时，在 worktree 内用 `task.py edit {tid} --review-limit <N> --verify-limit <M> --reason ...` 增加绝对上限。

`recovery`（`inspect / resume / unwind / txn-clear / ledger-import / ledger-tail`）只在故障与异常中断恢复时使用；恢复细节以 `task.py recovery inspect {tid}` 和脚本门禁为准，不在 skill 复制每个中断阶段；`running` 恢复先核 `owner_id`，跨会话接管规程见 `recovery.md`，原会话存活则停止，禁止复用他人 `owner_id`。`done` 后 `review stale` 按 `recovery.md` 的 review 修复规程处理。

## 合并

所有可执行成员处理完并 cleanup 后，一次性向用户列出全部待合 `standard` `done` 分支并询问是否 merge：统一使用 `task.py integrate {tid}`（脚本按 Git ancestry 自动识别单体分支或线性链尾 `queue_chains[].tail`）；被阻塞的链只列已完成的前缀（链尾取最后一个已完成成员），阻塞成员与被跳过成员保留现场，不列入。用户同意后按完成顺序逐项直接读取 `task-integrate` 正文合并；不同意则保留分支。不 push。

## 停止

遇到以下情况保留现场，只停当前链（`run-close --result blocked`），跳过同链后续成员，继续其它链：

- preflight、测试、黑盒或 review 门禁无法闭环；
- 需要密钥、账号、外部环境或产品决策。

该障碍显然同样阻断其它链（如共享外部环境不可用）时，一并停止并说明。

遇到以下情况停止整个队列：

- merge 冲突无法可靠裁决；
- 工作区所有权或无关脏改动冲突；
- 用户指定停止。

队列结束或整体停止时报告：已完成成员、阻塞点（`tid` 与原因）、被跳过成员（`tid` 与所属阻塞点）和剩余队列。
