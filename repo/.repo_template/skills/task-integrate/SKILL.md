---
name: task-integrate
description: 合并已完成的分支态 standard done 单 task 分支或线性链尾；必须经用户明确确认后才执行合并，只合入本地主干，不 push。用户要求合并已完成分支或查看待合分支时调用。
---

# task-integrate

用户可执行 `/task-integrate [tid]`。无参时先运行 `task.py integrate` 列出待合并的 `standard` `done` 单体/链尾（`delivery_mode == "direct"` 的 `done` 任务已在主干直落，不列入待合并候选），等待用户选择并授权；显式 `tid` 或链尾只授权该确切范围。将已完成的单 task 分支或线性链尾合入本地主干。必须先明确向用户核对并列出待合分支名（如 `t0001_xxx` 或链尾）与目标主干分支，取得明确批准后再执行本次 merge；禁止未经核对自动或推测性合并；不 push。

## 组合契约

本入口允许自然语言或 `/` 入口触发，也可由 `registry.json` 已登记父流程（`task-todo-run`）直接读取本正文执行（原样传递参数、identity、owner_id 与授权，不扩大授权；禁止通过原生 Skill 工具嵌套调用）。无论如何触发，真正执行 merge 前必须核对待合分支并取得用户明确批准。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 合并前门禁

- 当前在主仓默认分支，且没有其它 merge 或已跟踪脏改动。
- 待合成员均为 `delivery_mode == "standard"` 的 `done` task，worktree 已 exact cleanup。
- current attempt、terminal completed、report done、handoff identity、恰好一个实现 commit 且交付指纹与 `handoff.json` 一致、`task.md` `AC-NNNN` 全勾和最终 review PASS/scope 全部有效；若交付含旁支新建 `follow_up_tasks`，只允许纯新增 `draft` `docs/tasks/tNNNN_{slug}/{task.md, progress.md}`。实现 commit 的 first parent 可为记录 `base_sha` 的后继基点，但记录基点到该基点之间的提交必须全部已合入主干；交付指纹与核心资产校验以该 first parent 为基点。
- 链式成员沿 first parent 线性连续，链尾包含全部成员。

脚本负责机械校验；skill 不复制 `handoff.json` schema 内部细节。

## Git 原生事务

统一按三个独立阶段调用 `task.py integrate`（脚本从 ledger 当前 attempt 解析 identity，并按 Git ancestry 自动识别单体或线性链尾；`--verify` 与 `--continue` 互斥）：

```text
1. task.py integrate {tid}              # git merge --no-ff --no-commit <branch-or-tail>，停在未提交 merge 状态
2. task.py integrate {tid} --verify     # 先按与 --continue 同口径校验合并暂存树，再锁外执行 full_gate_cmd 并写入绑定 staged tree 的验证凭证与审计记录
3. task.py integrate {tid} --continue   # 复验凭证、核心资产与自动合并树，提交 merge commit、写 integrated 并删分支
```

阶段 2 先执行合并树合法性校验，再执行 `docs/blueprint/testing.md` `## full_gate_cmd` 声明的合并前全量回归与生产构建门禁（整条链合入默认分支前集中验证 1 次；不含 `.repo_template/tests` 模板自测）：

- 通过：运行独立阶段 3 命令 `task.py integrate {tid} --continue`（**不得**同时传 `--verify`；若用户明确批准跳过门禁，可运行 `task.py integrate {tid} --continue --skip-gate --reason <理由>`，豁免理由将持久写入审计日志）；
- 失败：`git merge --abort`，保留全部 task 分支；**严禁**在合并暂存区修改非冲突文件（`--verify` 与 `--continue` 均拒绝）。若为真实缺陷，经用户确认后对目标未合并成员运行 `task.py recovery reopen <tid> --owner-id <会话> --reason <原因>`（必要时加 `--onto <新基线>`）受控重开回 `active`，按 `task-work` 修复、重跑独立 review、重新 `finish` 与 `run-close --result done`（修复链前驱后，对其后继成员依次 `recovery reopen <后继tid> --onto <新前驱分支>` 重放重审），再重新执行三阶段合并；
- 冲突：只在 Git 原始冲突路径中按双方语义解决并 `git add`，无法判断时停止请用户裁决；不要在主仓顺手修改非冲突文件。解决后依次重新运行 `task.py integrate {tid} --verify` 与 `task.py integrate {tid} --continue`。

中断后用 `git status` 判断 pending merge。

## 常见冲突

- blueprint：合成一致语义，不机械拼接。
- task 目录内文件冲突：只解决冲突路径并保留在 `docs/tasks/tNNNN_{slug}/` 原位，不移动目录。
- 源码和测试：理解双方意图；不确定则停止。
- 实体同号冲突：说明全局 ID 锁被绕过，停止。

## 完成

报告成员、merge commit、`integrated`、关联 `follow_up_tasks` / `findings`、合并后验证和删除/保留的分支。不修改 task 内容，不启动或实施 task。
