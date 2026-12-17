---
name: task-analyze
description: 按用户提示词综合分析当前全部 draft 与 todo（默认不分析 parked，仅在提示词涉及或用户明确要求时纳入），查清 bug 根因、任务冲突与资源缺口，整合产品方案与技术方案并与用户逐轮讨论；全部澄清且用户明确确认后统一更新任务池（修改任意相关 task、改造 todo 契约与依赖、暂搁或淘汰、将合适 draft / parked 升格 todo、自动新建新需求或新 bug 的 draft）并提交，汇报落实后的产品细节改动与技术方案原理，不实施代码。支持仅分析不落盘；用户要求盘点任务池、按新方向整理 backlog、评估方案或重整 task 时调用。
---

# task-analyze

任务池规划与产品决策入口。按用户提示词综合分析当前全部 `draft` 与 `todo`，查清 bug 根因、任务冲突和资源缺口；与用户逐轮讨论，全部澄清并获用户明确确认后才统一更新相关 task 并提交，完成后汇报落实的产品细节改动与技术方案原理。不执行实现，不修改生产代码。

与 `task-draft-create`（单条快速登记与缺陷排查）、`task-todo-create`（指定需求/草稿批次的正式立项与排期）、`task-auto-run`（自动分流执行）分工，跨任务综合分析、产品取舍与任务池重组由本入口承接。不内部调用其它 skill；共享规则只引用现行规范：

- 查重、缺陷复现、可验证根因、同类位点与测试缺口规范：`task-draft-create`。
- 立项契约、`AC-NNNN`、`spec` 关联、评审分级、依赖/冲突与提交前校验规范：`task-todo-create` 与 `.repo_template/docs/architecture.md`（评审分级以 `architecture.md`「Review 与验证」为准）。

## 组合契约

本入口允许自然语言或 `/` 入口触发，也可由 `registry.json` 已登记父流程读取（原样传递参数与授权，不扩大授权；禁止通过原生 Skill 工具嵌套调用）。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

授权闸门：分析阶段只读；所有 task 改写、状态迁移、新 draft 创建和 git commit 必须在全部讨论清楚且用户明确确认完整变更清单后执行。用户提示词用于裁定分析方向；缺失关键方向时先向用户询问。

## 启动前置与范围

1. 必须在主仓默认分支执行；当前在 task worktree 或非默认分支时停止，提示用户切回主仓默认分支后再分析，避免漏掉主仓新增任务或修改 worktree 副本。
2. 用 `task.py list --json` 盘点当前全部 `draft` 与 `todo`（含 `source` 为旁支或工作区条目），读取 `task.md`、`progress.md`、关联 `docs/specs/`、`docs/blueprint/` 与相关代码现场；只看标题不算完成分析。
3. 默认不分析 `parked`。根据用户提示词判断是否涉及已有暂搁项或需要复核暂搁池；需要纳入时先向用户说明包含 `parked`，再一起分析。纳入分析不代表复活或转 `todo`，任何动作仍由讨论结果决定。
4. `active`、`done`、`dropped` 不在本轮更新范围；与当前任务池存在依赖、冲突或阻塞关系时报告给用户，不静默修改。旁支或工作区中的条目只读分析，不修改其副本；需要更新时先说明来源与合入前置。
5. 用户提示词或分析过程引出新需求、新 bug 时，先按 `task-draft-create` 查重规则核对现有任务，不重复建档；列入结果并在确认后自动新建新需求或新 bug 的 `draft`（`kind: entry` 或 `kind: bug`），不直接新建 `todo`，同样在用户明确确认后才创建。

## 分析内容

按用户提示词逐条判断并给出理由，不预设只做晋升；任何 `task.py` 状态机允许的任务更新都可提出。包括但不限于：

- 更新现有 `draft` 或 `todo` 的背景、标题、范围、契约区及 `AC-NNNN`、上下文区、`spec` 关联、依赖或冲突关系、评审级别等；
- `draft` 暂搁（`park`）、淘汰（`drop`）、晋升 `todo`（`promote`）；
- `todo` 的契约改造、依赖调整或淘汰；
- 纳入分析后的 `parked` 保持现状、复活（`revive`）、复活后晋升 `todo` 或淘汰；
- 多任务之间的重复、聚合、拆分、合并与状态迁移影响；
- 新需求或新 bug 的新建 `draft`。

Bug 排查按 `task-draft-create` 规范执行：核实期望、实际、触发线索与影响；在 `.scratch/` 最小复现；根因落到可验证机制并区分产品缺陷、环境、配置或测试假绿；扫描同类位点并说明测试缺口。分析阶段只写 `.scratch/`，未确认前不落盘 task 文件；不猜造根因，缺少账号、数据、设备、外部环境或用户观察时明确列为需要用户提供的资源。

## 讨论与确认闸门

1. **先给整合方案**：先汇总整合后的产品方案（最终用户体验、权限与异常边界、产品行为改动）与技术方案（整体原理、技术取舍、任务拆分或合并、依赖与执行顺序），再逐条列出 `tNNNN`、当前状态、建议动作、理由及跨任务影响。新需求和新 bug 列出拟新建 `draft` 的类型、标题与拟写背景；bug 说明已证实根因、同类位点、测试缺口与未证实项。
2. **集中提问与资源**：合并提出所有需要用户决定的问题与需要用户提供的资源，包括产品取舍、范围冲突、不明确行为、无法从代码库得到答案的前提，以及账号、环境、设备、资料等。只问会改变结论的问题，能由代码或文档核实的自行核实。
3. **逐轮澄清与局部暂缓**：与用户逐轮讨论并按答复更新方案。单项缺少资源或无法裁决时，用户可明确裁定暂缓该项（仅限可合法暂搁的条目）或将其及受影响下游排除出本轮变更，其余项继续讨论并保留排除记录；未获明确裁定前不擅自跳过、忽略或修改该项及下游，也不把未解决项当作已阻断。讨论阶段不修改任何受版本控制的 `task.md` 或 `progress.md`，不新建 task，不执行 `park` / `drop` / `revive` / `promote`，不提交；临时复现与实验只写 `.scratch/`（已 gitignore）。
4. **一次确认**：全部讨论清楚后（含明确排除项），输出最终完整变更清单（所有更新、新 `draft`、状态迁移、依赖调整及拟提交范围），明确询问是否按该清单更新任务并提交。只有用户明确同意后才能进入执行阶段；初始提示词不视为确认，沉默或模糊回复不视为确认。执行中暴露新的产品歧义或阻断时暂停并重新确认。若用户只要分析、评估或讨论，不要求调整，则输出结论与待决策项后直接结束，不写 task、不提交；讨论后确认无需调整也直接结束。

## 确认后执行

1. 写入前复核：确认仍在主仓默认分支且 `git status --short` 无冲突性未提交改动；复核本轮目标当前状态与引用关系。无关路径已有未提交改动时不得覆盖、暂存或混入本次提交；目标路径存在冲突性未提交改动时停止并询问。

2. 新建 `draft`（先按 `task-draft-create` 查重）：

    ```bash
    python3 .repo_template/scripts/task.py add --slug <slug> --title <title> --draft --kind entry|bug
    ```

    填写 `task.md` 的 `## 背景`，清除 `t0000` 与 `{...}` 占位符；bug 写齐 `- 现象`、`- 影响`、`- 根因`、`- 测试缺口`、`- 线索`。

3. 更新现有 task：`task.md` 按 `.repo_template/docs/task_template/` 保持结构；标题、`spec`、依赖或冲突、评审级别、已批准轮次上限等元数据通过 `task.py edit` 修改，不手改 `progress.md` front matter。`todo` 更新后必须保留完整三段式契约与 `AC-NNNN`（唯一、顺序，无 `AC-0000`，计划期保持未勾选 `- [ ]`）。只通过脚本命令做合法的状态迁移，不直接改状态字段：

    - `draft -> parked`：`task.py park <tid> --reason <理由>`；
    - 非终态 -> `dropped`：先按已确认方案用 `task.py edit <peer_tid> --depends-remove <tid>` / `--conflicts-remove <tid>` 清理其它任务对本条的依赖/冲突引用，再运行 `task.py drop <tid> --resolution obsolete|duplicate|combined|rejected --reason <理由>`；仍有引用时 drop 会拒绝，不得强删；
    - `parked -> draft`：`task.py revive <tid>`；
    - `draft -> todo`：补齐背景、契约区、上下文区后按共享规则选定 `review_level` 并运行 `task.py promote <tid> --review-level full|single`（可先 `--scaffold` 生成骨架，保持 `draft`，填完再晋升）；
    - `parked -> todo`：先 `revive` 回 `draft`，补齐契约后 `promote`；先完成状态迁移，再写依赖或冲突边，`draft` / `parked` 上不可写边；
    - `todo` 内容与契约改造：保持 `todo` 状态，必要时用 `task.py edit --spec`、`--depends-on`、`--conflicts-with` 等，完整填写行为 AC 与上下文区；
    - 脚本不支持的伪迁移（如 `todo` 直接改 `parked`）不靠手改文件实现，向用户说明合法替代方案后再确认。

4. 补全关联：只引用存在的 `active` spec（用 `task.py specs --json` 核对），不新建或篡改长期 spec 正文；`depends_on` 只能引用 `todo` / `active` / `done`，`conflicts_with` 不引用 `draft` / `parked` / `dropped`。硬前置仍为 `draft` / `parked` 时，不得将下游晋升为 `todo` 或保留为可执行 `todo`：若前置同获批，先在同一批晋升前置为 `todo`，再给下游写 `depends_on`；前置仍保持 `draft` / `parked` 或无法合法建边时，下游保持 `draft` / 不可执行并如实报告用户，不得以文字“待决”冒充阻断。已有 `todo` 存在未满足硬前置时列为阻断项、不纳入可执行范围，请用户裁定（如是否晋升前置），不靠备注放行。

5. 校验：对每个新建、改造或晋升后的 `todo` 运行 `task.py preflight <tid> --creation`；全量运行 `task.py plan` 检查依赖环与非法引用，运行 `task.py list` / `task.py view` 复核最终状态。仅对本次获批改动的 Markdown 路径运行 `python3 .repo_template/scripts/md_format.py --root . <path...>`（禁止使用 `--changed` / `--all`，避免改写无关文件），并运行 `git diff --check`。任一命令或校验失败立即停止且不提交，报告已完成项、现场与剩余项；仅在已确认范围内修复并重跑，超出范围先询问；不擅自回滚或覆盖用户改动。

6. 提交：校验全部通过后，只暂存本次用户确认的任务目录及相关元数据路径（禁止 `git add -A`），将全部已批准更新作为一个任务规划 commit 提交，说明本次任务池分析与调整，不混入生产代码、测试或无关文件；不 push。

## 完成汇报

更新并提交后按确认方案汇报落实结果及差异（不重复整份方案），默认不展开代码细节：

- 已落实的任务池变化：新建、更新、暂搁、淘汰、晋升、复活的 `tNNNN` 与结论；
- 这些 task 合并后的产品细节改动，按产品行为或主题归并，避免逐文件复述；
- 执行技术方案与技术原理：整体实现方向、共享原则、任务间依赖或冲突及执行顺序、验证策略与已知风险；
- 仍未决的问题或需要用户后续提供的资源（若有）。

除非用户特意询问，否则汇报不涉及源码文件、函数、类名、具体实现步骤等代码级细节。

## 停止与边界

- 不在主仓默认分支、讨论未完成、用户未明确确认、缺少用户资源且未获明确暂缓或排除裁定、存在无法自行裁决的产品冲突、`preflight` 或 `task.py plan` 阻断、目标路径脏改动冲突时停止，不写入任务文件、不提交。
- 分析阶段只写 `.scratch/`；确认后只写本次批准的目标 `draft` / `parked` / `todo` 目录及其合法元数据。
- 不修改生产代码、测试、配置或蓝图正文；不执行实现、不 `run-begin`、不 `finish`、不运行 `task-draft-run` / `task-todo-run` / `integrate`、不 merge、不 push。
- 不分析或复活默认范围外的 `parked`，不修改 `active` / `done` / `dropped`，不删除或改写既有历史证据，不手写 `handoff.json` 或伪造 review。
