# 测试与端到端验效

模板仓默认验证契约（复制新项目后按实际技术栈替换）。章节名 `verification_policy` / `verification_notes` / `full_gate_cmd` / `live_verify_guide` 是 preflight、sync 与 skill 的机械锚点，不得改名。

- **实施期靶向测试**：task 执行与 review 修复期不强制每轮重跑全量回归与生产构建，由实施 Agent 按本次改动模块自主选择最小相关单测与静态类型检查命令，在 `progress.md` 如实记录；**严禁改动可测代码却跳过靶向测试**。
- **合并前全量门禁（`full_gate_cmd`）**：只允许一个 bash/sh 代码块（按 Bash `-e -o pipefail` 执行），包含全仓单测/集成、类型检查、lint 与生产构建，下沉至 `task-integrate` 链尾合入默认分支前统一执行 1 次。不要把 `.repo_template/tests` 塞进日常业务 `full_gate_cmd`（模板自身契约测试仅在 `repo_sync.py apply` 升级模板时自动运行）。
- **端到端实景黑盒验效（`live_verify_guide`）**：黑盒验证的目标是站在真实用户或真实外部调用方入口端到端确认本次修改确实起效，不是写死一段全仓历史回归脚本。凡触及运行时代码、界面、CLI/API 或配置的改动，均须按 `live_verify_guide` 拉起真实运行载体完成端到端实测并在 `.scratch/e2e_{tid}/` 留存客观证据（截图、无障碍树快照或真实进程输出日志），严禁以 mock/jsdom 单测冒充黑盒；纯文档任务声明「无运行时变更（纯文档）」。

## verification_policy

template_default

## verification_notes

尚未选择业务验证策略。消费项目必须填写验证范围、靶向测试常用命令与不适用项说明，补齐 `full_gate_cmd` 与 `live_verify_guide` 后，将 `verification_policy` 改为 `project_configured`。

## full_gate_cmd

合并入默认分支前的全量回归与构建命令（模板契约需 Python 3.15.2+；消费项目按技术栈替换，例如 `pnpm test && pnpm typecheck && pnpm lint && pnpm build` 或 `pytest tests -q`）：

```bash
uv run --project .repo_template/tooling --locked --group dev pytest .repo_template/tests -q -m contract
```

## live_verify_guide

尚未填写实景验效指南。消费项目必须在此说明：

- **隔离运行态拉起方式**：如何在不冲掉用户正在使用的生产实例的前提下启动本地 Web 服务、隔离端口/数据目录的桌面应用包、测试容器或真实 CLI 进程；
- **端到端操控手段**：按项目形态列明对应工具（Web 页面用 Playwright / 浏览器工具实操，macOS / Electron 桌面应用经 Computer Use 如 `cua-driver` / `kimi-cu` 操控真实窗口，CLI / 服务直接发真实请求/命令，移动端或硬件经 ADB / 串口实测）；
- **高干扰红线**：明确哪些操作会抢占用户前台焦点、重启运行中服务或需要真机解锁（触发前必须暂停请求用户解锁或授权，严禁静默降级为单测放行）。

## Schema / codegen 验证

项目使用 schema、migration 或 codegen 时，维护以下内容；未使用时明确写「无」。

- 触发路径：会触发生成或兼容性检查的文件、目录或变更类型
- 生成命令：本地生成派生产物的命令
- 验证命令：验证生成结果与运行时兼容性的命令
- 合并后动作：合入默认分支后必须执行的本地动作及验证
- migration 窗口：是否需要串行或独占窗口；涉及数据迁移时写明环境、审批与执行入口

普通 merge 不自动执行生产 migration、部署或数据操作；此类动作遵循项目发布流程。

## 门禁类别清单

|类别|必须覆盖|常见盲区|
|---|---|---|
|单元测试|单测框架运行通过|mock 掉被测逻辑、断言过弱（假绿）|
|生产代码类型检查|全仓静态类型检查通过|类型错误被测试框架转译忽略|
|测试代码类型检查|测试文件独立类型检查通过|测试 mock 类型不匹配、长期积累无人修|
|lint|全仓静态规则通过，或与基线 diff 无新增违规|只查改动文件、存量无限积累|
|生产构建|生产编译 / 构建通过|codegen 与 schema 不同步、打包缺原生依赖或可执行位|
|端到端实景验效|真实运行态走通本次修改路径并留存 `.scratch/e2e_{tid}/` 证据|用 jsdom / mock 单测冒充真实界面或真实进程已生效|
