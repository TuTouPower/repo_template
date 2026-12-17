---
name: task-todo-create
description: 指定需求或草稿批次的 todo 正式立项、契约补全与依赖排期规则入口（全仓跨任务产品分析与任务池重组走 task-analyze）。新建合格 todo task，或核实聚合指定 draft 补全契约晋升 todo 并写入 depends_on / conflicts_with。用户明确指定单条或批次需求/草稿立项、写 AC 或排依赖时调用。
---

# task-todo-create

指定需求或草稿批次的正式立项（`todo`）与依赖排期入口，同时定义立项契约、评审分级、依赖冲突与提交前校验规则；`task-analyze` 等入口获批后可依同口径执行任务池调整，但不嵌套调用本流程。接新需求直建 `todo`，或核实整理指定存量 `draft` 原位扩写契约晋升 `todo`，并在同一轮内写入 `depends_on` / `conflicts_with`、跑通 `task.py plan` 校验后一次提交。严格模板见 `.repo_template/docs/task_template/`，目录与写权见 `AGENTS.md` 和 `.repo_template/docs/usage.md`。

## 组合契约

本入口允许自然语言或 `/` 入口触发，也可由 `registry.json` 已登记父流程（`task-auto-run`）直接读取本正文执行（原样传递参数、identity、owner_id 与授权，不扩大授权；禁止通过原生 Skill 工具嵌套调用）。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 流程

### 1. 盘点候选与核实现状

1. 运行 `task.py list` 查看全部有效状态，避免重复创建；`parked` 仅在用户明确经 `task.py revive <tid>` 复活后才纳入整理。
2. 若整理用户显式指定的存量 `draft`（单条或明确列出的批次；全仓跨任务盘点与产品规划走 `task-analyze`）：
    - 逐条核对代码、specs 与测试：已过时或问题已消失，用 `task.py drop <tid> --resolution obsolete --reason ...` 原位淘汰；已有等价活跃或已完成 task，用 `--resolution duplicate --reason ...` 原位淘汰。
    - 未明确可验证根因的 bug 草稿，直接读取 `.repo_template/skills/task-draft-create/SKILL.md` 以 `analysis-only` 模式跑完复现、根因、同类扫描与测试缺口分析后再定范围。
    - 多条属于同一交付面的 `draft` 按主题聚合并选出主 `tNNNN`（仅当范围有产品取舍争议或影响极微小时询问用户），被合并条目用 `task.py drop <other_tid> --resolution combined --reason "合并入 <primary_tid>：..."` 原位收尾，并在主 `task.md` 写明来源与合并结论。

### 2. 确定规格、契约与风险等级

1. 只澄清代码库无法回答且会改变范围、AC 或产品行为的问题。没有可靠推荐时不要伪造推荐。
2. 拆分与合并确保每个 `todo` 有单一交付结果、可独立验证的 `AC-NNNN`（0001~9999，禁止残留 `AC-0000` / `t0000`）与最小依赖，适合一个工程意义明确的实现 commit。
3. 新建直立项用 `task.py add --slug <slug> --title <title> [--kind entry|bug] [--spec <slug>]`；由 `draft` 晋升用 `task.py promote <tid> --scaffold` 原位保留既有 `## 背景` 并追加标准 `## 契约区` + `## 上下文区` 骨架。
4. 严格填写 `task.md`（保留所有 `<!-- 规范 -->` 注释块，不手改 `progress.md` front matter）。若触及长期需求规格，运行 `task.py specs --json` 核对 active spec 并用 `task.py edit <tid> --spec <slug>` 登记（不触及长期规格留空 `spec: ""` 即可）。
5. 按 `.repo_template/docs/architecture.md`「Review 与验证」的风险分级规则确定 `review_level`（`full` / `single`）：由 `draft` 晋升的条目填完契约后直接运行 `task.py promote <tid> --review-level full|single` 正式切换 `status=todo`；新建或已有 `todo` 条目继续使用 `task.py edit <tid> --review-level full|single`。

### 3. 同一轮内写齐依赖与并发冲突

1. 对照当前所有有效 `todo` 与 `active` task（必要时查看活跃 worktree diff），只写可证实的边：
    - `depends_on`：必须先获得的行为、接口或产物；
    - `conflicts_with`：不宜并发的重叠改动面；
    - 不确定或契约仍粗时明确标注待澄清，不猜边；禁止引用 `draft` / `parked` / `dropped`。
2. 只用 `task.py edit <tid> --depends-on ... --conflicts-with ...` 写入，绝不手改 front matter。

### 4. 门禁校验与单次提交

1. 对本批每个 `todo` task 运行 `task.py preflight {tid} --creation`；结构、AC、占位符、`0000` 编号或裸 `UNVERIFIED` 为 FAIL；已分类的 `UNVERIFIED-BLOCKING` 可作为 `todo` WARN，但仍不能 `run-begin`。
2. 运行 `task.py view` 与 `task.py plan` 校验无环与拓扑合法（依赖环、非法引用必须修正）。
3. 提交边界：
    - **独立启动**：列出本批新建/晋升/淘汰 `tNNNN`、依赖冲突边、`preflight --creation` 结果与 `plan` 建议，询问是否提交；同意后将本批完整产出用一个创建/立项 commit 提交（不混入无关代码）。
    - **由 `task-auto-run` 调用**：按父流程已获批授权与条件闸门处理——仅当细化规格过程中出现 Step 0 未覆盖的新产品歧义、`UNVERIFIED-BLOCKING` 或 `preflight --creation` 阻断时在提交前统一暂停一次询问；无新歧义时直接用单一立项 commit 提交并交给父流程继续进入执行阶段。

## 边界

- 不修改生产实现代码，不 `run-begin`，不 `finish`。
- 只写本批目标 task 目录及配套清理/创建产出。
- 发现经实验证实的长期技术事实，记入 `docs/findings/`（`findings.py new`）。
