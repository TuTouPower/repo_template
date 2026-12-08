---
name: task-auto-run
description: 全仓自动清盘编排：一次性盘点分流 draft 与存量 todo，先在主干直修低风险 draft（task-draft-run），再统筹立项重装 draft（task-todo-create），无新歧义默认直通串行执行全部目标 todo（task-todo-run），收尾由 task-todo-run 统一询问 merge。仅用户显式粘贴 /task-auto-run 时调用。
disable-model-invocation: true
---

# task-auto-run

面向「清盘推进」的顶层自动编排入口：一次盘点分流后，按严格阶段顺序串联 `task-draft-run`（轻项主干直修）、`task-todo-create`（重项统筹立项与淘汰/暂搁，必要时经 `task-draft-create` `analysis-only` 补查未清 bug 根因）与 `task-todo-run`（存量及新晋升 `todo` 重装串行执行及收尾合并确认）。全程复用既有脚本、门禁与子 skill 正文，不绕过任何状态机不变量。

## 组合契约

仅用户显式 `/` 入口（或 Codex 显式 `$task-auto-run`）可执行。本流程按 `registry.json` 直接读取以下子流程的 canonical 正文执行，禁止通过原生 Skill 工具嵌套调用：

- `.repo_template/skills/task-draft-create/SKILL.md`（`analysis-only` 模式补查根因未清的 bug draft）
- `.repo_template/skills/task-draft-run/SKILL.md`（Phase 1 主干直修）
- `.repo_template/skills/task-todo-create/SKILL.md`（Phase 2 统筹立项与淘汰）
- `.repo_template/skills/task-todo-run/SKILL.md`（Phase 3 标准重装队列执行及收尾合并询问）

父流程授权不扩大，merge 永远不在启动授权内；最终合并询问与合并执行均委托给 `task-todo-run` 原生承接，本流程不越边直接读取 `task-integrate`。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 候选范围

- **无参数调用（全仓清盘）**：通过 `task.py list --json` 纳入 `source == main` 的 `draft` 与存量 `todo`；静默跳过 `parked` 与终态。若仓内存在 `active` 条目，在 Step 0 单独列出其状态与恢复入口，默认不静默接管（避免误抢其它会话 worktree），除非用户在闸门 1 明确指示纳入。
- **显式 `tNNNN` 列表**：执行范围严格锁定为指定条目（接受 `draft`、`todo` 及用户明确点名接续的待恢复 `active`）；若包含 `parked` 或终态，报错拒绝或报告跳过（`parked` 须先经 `task.py revive <tid>` 复活为 `draft`）。
- 两种调用都将 `source` 为 `worktree` 或 `branch` 的旁支草稿列为待合入，报告 `read_at`，合入主干后再分流。

## 流水线

启动前主仓必须位于默认分支且 `git status --short` 完全干净；工作区有无关脏改动时立即停止并报告。

### Step 0：只读盘点与四栏分流（唯一前置闸门）

本步骤严格只读，**不修改主仓任何文件**（确保进入 Phase 1 时主仓零脏改动）。

1. 核对候选 `draft` 与存量 `todo` 的 `task.md`、`progress.md`、关联 `docs/specs/` 及相关代码现场，按 `task-draft-run` 准入标准判断轻重，识别已过时/重复项、根因未清的 bug 项、可聚合的同一交付面主题及代码库无法回答的产品歧义。
2. 输出统一四栏分流表：
    - **淘汰（`drop`）**：`obsolete` / `duplicate` 的 `draft` 及理由；
    - **直修（Phase 1 `task-draft-run`）**：符合小而低风险准入的 `draft`（按 `tNNNN` 升序）；
    - **立项后重装（Phase 2 `task-todo-create` → Phase 3 `task-todo-run`）**：需完整契约与独立 review 的 `draft`（列明初步聚合/拆合建议、待补查根因的 bug、以及须用户拍板的产品歧义问题列表）；
    - **存量重装（Phase 3 `task-todo-run`）**：已有 `todo`（将参与 Phase 2 依赖/冲突边核对并在 Phase 3 一并按拓扑执行）。
    - 若仓内存在未纳入的 `active` 条目，单列于表外提示其当前状态与恢复入口，不默认列入执行。
3. **【闸门 1】** 请用户确认分流表并回答列出的产品歧义。用户可一句话微调划拨：
    - 对 `draft`：可划入直修、重装、淘汰（`drop`）或暂搁（`park`，须给出或确认原因以便调用 `task.py park <tid> --reason "..."`）；
    - 对存量 `todo`：不可执行 `park`（`task.py park` 仅接受 `draft`），若本轮暂不执行可直接移出本轮队列（保持 `todo` 状态不变）。
    - 用户同意即一次性授权整条流水线（Phase 1 直修提交 + Phase 2 淘汰/暂搁/立项提交 + Phase 3 重装执行至 `run-close`），不包含最终 merge。不 push。

### Phase 1：主干直修轻项（`task-draft-run`）

- 若整批**无 Phase 2**（无须立项的重装 `draft`），但存在待淘汰（`drop`）或待暂搁（`park`）的 `draft`：在 Phase 1 直修开始前（或仅存清理项时单独）统一执行 `task.py drop` / `task.py park <tid> --reason "..."` 并提交一次状态清理 commit，确保每条 `task-draft-run` 开始前 `git status --short` 完全干净。
- 若分流表存在直修项：直接读取 `task-draft-run/SKILL.md` 正文，按 `tNNNN` 升序逐条在主仓完成复现、TDD 修复、门禁验证与 `finish --direct` 单提交（不再二次询问队列）。若某条轮到时因前面修复改变现场而超出直修准入，跳过并自动并入本轮 Phase 2 立项处理（若其存在未决产品歧义则在 Phase 2 条件闸门确认）。
- 任一条直修因测试、黑盒或格式门禁无法闭环：按 `task-draft-run` 停止规则保留未提交现场，立即停止整条流水线，不进入 Phase 2/3。

### Phase 2：主干统筹立项与状态维护（`task-todo-create`）

- 当本轮存在尚未提交的待淘汰项（`drop`）、待暂搁项（`park`）或待立项的重装 `draft` 时执行；若均为空则直接跳过本阶段进入 Phase 3。
- 基于 Phase 1 推进后的最新主干 `HEAD`，直接读取 `task-todo-create/SKILL.md` 正文执行：
    1. 统一处理本轮待淘汰 `draft`（`task.py drop`）与闸门 1 批准暂搁的 `draft`（`task.py park <tid> --reason "..."`）；
    2. 对未明确可验证根因的 bug 草稿，按 `task-draft-create/SKILL.md` 的 `analysis-only` 模式跑完复现、根因、同类扫描与测试缺口分析；
    3. 按交付面统筹聚合（`combined`）、`promote --scaffold` 补齐 `AC-NNNN` 与关联 spec、设定 `review_level`；
    4. 对照仓内**全部存量 + 本批新晋升 `todo`**（及 `active`）写齐 `depends_on` / `conflicts_with`，跑通 `task.py preflight {tid} --creation`、`task.py view` 与 `task.py plan`。
- **【条件闸门】** 仅当细化规格时出现 Step 0 未覆盖的新产品歧义、`UNVERIFIED-BLOCKING` 阻断项或无法自解的 `preflight --creation` 失败时，在立项 commit 前统一暂停一次向用户问清（保证全局依赖图完整与单次立项 commit）；拍板并补齐后立即提交立项 commit 并直通 Phase 3。
- 若无新产品歧义且全部 `preflight --creation` 与 `plan` 通过：**不再二次询问提交确认**，直接完成唯一立项/整理 commit，无缝直通 Phase 3。

### Phase 3：自动重装串行执行（`task-todo-run`）

- 目标队列严格限定为本轮已获授权的 `todo`（闸门 1 保留的存量 `todo` + Phase 2 新晋升 `todo`）以及仅当用户在闸门 1 明确指示纳入的待恢复 `active`。若目标队列为空，跳过本阶段并直接输出整批汇总报告结束。
- **严禁无参调用 `task.py plan --serial --json` 作为执行队列**（无参 `plan --serial` 会纳入全仓所有 `active`）。一律按依赖拓扑序向 `task.py plan --serial --json <目标 tid 序列>` 显式传入本轮获授权的 `tid` 列表（必要时先只读 `task.py plan --serial --json` 过滤出目标集合的相对顺序，再以显式目标 `tid` 列表重跑以锁定不含未授权 `active` 的链式拓扑）。
- 若某目标 `todo` 硬依赖仓内未获授权的 `active`：不得静默接管该 `active`，将其从本轮执行序列剔除、记录跳过原因（待前置 `active` 完结后再跑），继续执行其余无前置冲突的目标链。
- 将最终锁定的显式目标 `tid` 序列直接交由 `task-todo-run/SKILL.md` 正文串行按链执行（`run-begin` → `task-work` → `run-close`），不再二次确认启动队列；单链阻塞只停所在链、继续其它链。
- **【闸门 2】** 执行完毕后的待合分支列举、用户合并授权询问以及批准后的合并调用，均完整委托给 `task-todo-run` 原生「合并」流程承接（由 `task-todo-run` 经已登记调用边读取 `task-integrate` 正文合并），本流程不重复询问、不越边直接读取 `task-integrate`。不 push。

## 停止与汇总

- **立即停止整条流水线**：Phase 1 直修门禁失败留脏现场、工作区所有权或无关脏改动冲突、merge 冲突无法可靠裁决、共享外部环境阻断全部链路、或用户指定停止。
- **条件暂停**：Phase 2 出现 Step 0 未覆盖的新产品歧义或 `UNVERIFIED-BLOCKING`（等用户一次拍板后继续）。
- **局部跳过**：Phase 3 单链阻塞只停所在链，继续其它链；硬依赖未授权 `active` 的 `todo` 跳过并说明前置阻塞。

结束或停止时输出完整清盘报告：已淘汰项（`dropped`）、已暂搁项（`parked`）、本轮移出队列的存量 `todo`、主干直修项（`done[direct]` 与 commit SHA）、本轮立项/整理 commit（新增/合并 `todo`）、重装已完成项（`done[standard]` 与分支/merge 状态）、阻塞或跳过项及恢复入口。
