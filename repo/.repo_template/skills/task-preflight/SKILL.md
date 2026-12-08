---
name: task-preflight
description: 只读检查待做 task 的机器门禁与用户不可替代缺口，输出可开工/阻塞结论。用户要求检查某 task 能否开工或排查阻塞时调用。
---

# task-preflight

只读检查待做 task 的机器门禁和用户不可替代缺口。

## 组合契约

本入口允许自然语言或 `/` 入口触发，也可由 `registry.json` 已登记父流程直接读取本正文执行（原样传递参数、identity、owner_id 与授权，不扩大授权；禁止通过原生 Skill 工具嵌套调用）。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 流程

1. 用 `task.py list` 确定每个 `tNNNN` 的有效状态、来源和读取位置；不得把主干滞后的 `todo` 当成未启动 task。若目标状态为 `draft`，直接停止检查并提示用户先经 `task-todo-create` 补齐契约（或若属低风险改动走 `/task-draft-run` 主仓直修、或 `/task-auto-run` 统一清盘）；若目标状态为 `parked`，直接停止检查并提示须先经 `task.py revive <tid>` 复活为 `draft` 后再按上述路径处理。
2. 在有效来源运行对应 preflight：`todo` 用 `--allow-todo`，`active` 在登记 worktree 中运行（不带 `--ref`），分支快照用 `--ref`。
3. 从 `docs/blueprint/testing.md` 的 `doctor_cmd` 章节读取无副作用命令并运行一次；正文为「无」或章节未定义则明确说明。
4. 读取 `task.md`、`progress.md` 和 `.env.example`，只列 Agent 无法替代的缺口：密钥、账号权限、外部服务、产品决策、外部数据或平台限制。检查环境变量只看是否存在，不读取值。
5. 输出 `tid`、有效状态、来源、preflight 结果、缺口、是否阻塞及用户动作。无阻塞时提示可运行 `/task-todo-run`。

## 边界

- 全程只读，不改 task、代码、测试或环境。
- `UNVERIFIED-SPIKE` 是执行期实验，不自动算用户缺口；`UNVERIFIED-BLOCKING` 和裸 `UNVERIFIED` 阻止 `run-begin`。
