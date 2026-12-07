---
name: task-draft
description: 持续接收口述并快速登记/更新/暂搁草稿态 task（draft/parked）。bug 派子代理按 task-bug 研究记录，非 bug 轻量记录；主会话不停聊。
disable-model-invocation: true
metadata:
  opencode/autoinvoke: "false"
---

# task-draft

持续接收用户口述并登记为 `draft` 态 task（`docs/tasks/tNNNN_{slug}/`）。输入清楚时一句复述后直接落盘；只有歧义、暂搁（`park`）或覆盖已有条目时才确认。主会话继续接下一条。

## 组合契约

仅用户显式授权入口或 `registry.json` 已登记父流程可执行；作为子流程时由父流程直接读取本正文，原样传递参数、identity、owner_id 与授权，不扩大授权。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 路由

- **bug 事项**：派后台子代理按 `task-bug` 流程（`analysis-only` 模式，直接读取 `.repo_template/skills/task-bug/SKILL.md`）研究并登记（复现、根因、同类扫描、测试缺口，用 `task.py add --draft --kind bug` 落盘）；主会话不等待耗时分析，继续接下一条。
- **非 bug 事项（普通待办/需求/技术债）**：先经 `task.py list --status draft --status parked --status todo --status active` 查重，不重时用 `task.py add --slug <slug> --title <title> --draft --kind entry` 新建并填好 `task.md` 的 `## 背景`（`- 来源：` / `- 内容：`）。
- **已有更新 / 暂搁**：用户同意后只更新指定 `tNNNN` 的 `task.md` 或 `task.py edit`，保持原编号；用户明确近期不办时调用 `task.py park <tid> --reason ...` 置为 `parked`（不新建重复条目）。

## 会话管理

主会话维护：

- in-flight：后台 bug 子代理的 `worker_id / topic / target tid（若有）`；
- 本次已新建/更新/暂搁的 `tNNNN` 路径；
- 失败项。

派发或记录前先查已落盘草稿与活跃任务和 in-flight 主题，避免语义重复。bug worker 完成后简短报告 `tNNNN`、动作或失败原因。宿主不支持后台子代理时，主会话可顺序执行同一流程。

## Worker 边界

bug worker 只写 `.scratch/` 和 `draft` 条目；创建必须经 `task.py add --draft --kind bug`，更新保留原编号。禁止 commit、晋升 `todo`、run-begin 或改生产代码，不进入 `task-bug` 的分流立项与提交阶段。

## 收尾

用户结束或要求提交时，先等待所有 in-flight 终态，或由用户明确排除仍在运行的项。随后列出本次新建/更新/park 的 `docs/tasks/tNNNN_{slug}/` 路径并询问是否提交；未改或失败项不提交。

## 边界

本 skill 只记草稿（`draft` / `parked`），不写契约区（`AC-NNNN`）、不设依赖边、不改生产代码。已验证技术事实进 `docs/findings/`（`findings.py new`）；`park` 必须来自用户明确「近期不办/暂搁」。
