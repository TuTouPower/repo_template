---
name: task-draft-create
description: 单条快速登记、更新或暂搁草稿态 task（draft/parked），并负责 bug 复现、可验证根因定位、同类位点扫描与测试缺口分析；不改生产代码。用户口述单条待办或需求、报告 bug 或要求排查缺陷根因时调用；全仓跨任务规划走 task-analyze。
---

# task-draft-create

统一承接草稿态 task（`docs/tasks/tNNNN_{slug}/`，`draft` / `parked`）的单条口述登记、更新、暂搁以及 bug 深度排查建档；查重与缺陷研究规范同时作为 `task-analyze` 分析阶段的共享规则来源，不嵌套调用。不在本 skill 修改生产代码、不写契约区（`AC-NNNN`）、不设依赖边。

## 组合契约

本入口允许自然语言或 `/` 入口触发，也可由 `registry.json` 已登记父流程直接读取本正文执行（原样传递参数、identity、owner_id 与授权，不扩大授权；禁止通过原生 Skill 工具嵌套调用）。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 模式

- **默认（用户交互）**：
    - **非 bug（普通待办/需求/技术债）**：先查重，输入清楚时一句复述后直接落盘 `draft`；只有歧义、暂搁（`park`）或覆盖已有条目时才确认；连续口述场景主会话继续接下一条。
    - **bug 事项**：执行下方完整 bug 研究流程并落盘 `kind: bug` 草稿。连续口述多条时，主会话派后台子代理按本流程 `analysis-only` 模式异步研究落盘、主会话不停聊（宿主不支持后台子代理时顺序执行）；单条直接报 bug 时，直接完成分析落盘后向用户汇报根因、影响面与同类位点，并提示后续分流路径（`/task-draft-run tNNNN`、`task-todo-create tNNNN`、`/task-auto-run` 或仅提交草稿）。
- **`analysis-only`（父流程或后台子代理调用）**：只完成 bug 复现、根因定位、同类位点扫描、测试缺口分析并新建或就地更新目标 `draft` 后返回 `tNNNN`；不给交互分流、不 commit、不晋升 `todo`、不改生产代码。供 `task-todo-create`、`task-auto-run` 及本 skill 后台 bug 子代理复用。

## 路由与流程

### 1. 非 bug 事项（`kind: entry`）

1. 先经 `task.py list --status draft --status parked --status todo --status active` 查重（同时核对本次会话 in-flight 主题，避免语义重复）。
2. 不重时用 `task.py add --slug <slug> --title <title> --draft --kind entry` 新建并填好 `task.md` 的 `## 背景`（`- 来源：` / `- 内容：`），清除 `t0000` 与 `{...}` 占位符。

### 2. bug 事项（`kind: bug`）

1. 确认可观察的期望、实际、触发线索和影响；信息不足时只问会改变结论的缺口。先经 `task.py list --status draft --status parked --status todo --status active` 查重。
2. 在 `.scratch/` 最小复现。复现失败则报告尝试和卡点，不硬写根因。
3. 根因必须落到可验证机制，并区分产品缺陷、环境、配置或测试假绿；环境或配置问题无需仓库修复时不强建修复任务。
4. 按同一 helper/API 误用、校验缺失、默认值、复制块或对称路径扫描同类位点。确认成立的合并进同一修复范围；吃不准的单列，不算已确认。
5. 说明现有测试为何未发现，以及应在哪个层级、场景和断言补测，覆盖主点和已确认同类位点。
6. 用 `task.py add --slug <slug> --title <title> --draft --kind bug` 新建（或就地更新等价 `draft` 条目保留原 `tNNNN`），写齐 `task.md` 的 `## 背景`（`- 现象` / `- 影响` / `- 根因` / `- 测试缺口` / `- 线索`）。禁止保留 `t0000` 或 `{...}` 占位符。
7. `analysis-only` 模式到此结束并返回 `tNNNN`。

### 3. 已有更新与暂搁

用户同意后只更新指定 `tNNNN` 的 `task.md` 或 `task.py edit`，保持原编号；仅当用户明确「近期不办/暂搁」时调用 `task.py park <tid> --reason ...` 置为 `parked`（不新建重复条目）。

## 会话管理与 Worker 边界

连续口述时主会话维护：

- in-flight：后台 bug 子代理的 `worker_id / topic / target tid（若有）`；
- 本次已新建/更新/暂搁的 `tNNNN` 路径；
- 失败项。

bug worker 完成时简短报告 `tNNNN`、动作或失败原因。bug worker 只写 `.scratch/` 和目标 `draft` 目录；创建必须经 `task.py add --draft --kind bug`，更新保留原编号；禁止 commit、晋升 `todo`、`run-begin` 或改生产代码。

## 收尾

用户结束或要求提交时，先等待所有 in-flight 终态，或由用户明确排除仍在运行的项。随后列出本次新建/更新/park 的 `docs/tasks/tNNNN_{slug}/` 路径并询问是否提交；仅在用户确认后只暂存本次改动路径执行草稿 commit，未改、失败或无关项不混入。

## 边界

只写 `.scratch/` 与目标 `draft` / `parked` 目录；不写契约区（`AC-NNNN`）、不设依赖边、不晋升 `todo`、不 `run-begin`、不改生产代码。已验证可跨 task 复用的长期技术事实记入 `docs/findings/`（`findings.py new`）。
