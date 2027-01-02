---
name: task-auto-run
description: 仅在用户显式输入 /task-auto-run 时调用，禁止自然语言隐式自动触发。全仓自动清盘编排：放行并收纳未提交合法治理资产，一次性盘点分流 draft 与存量 todo，先直修轻项（task-draft-run），再统筹立项（task-todo-create），无新歧义直通串行执行（task-todo-run），收尾统一询问 merge。
disable-model-invocation: true
---

# task-auto-run

面向「清盘推进」的顶层自动编排入口：一次盘点分流后，按严格阶段顺序串联 `task-draft-run`（Phase 1 主干直修）、`task-todo-create`（Phase 2 统筹立项与淘汰/暂搁，必要时经 `task-draft-create` `analysis-only` 补查未清 bug 根因）与 `task-todo-run`（Phase 3 存量及新晋升 `todo` 重装串行执行及收尾合并确认）。全程复用既有脚本、门禁与子 skill 正文，不绕过任何状态机不变量。

## 组合契约

仅用户显式 `/` 入口（或 Codex 显式 `$task-auto-run`）可执行。本流程按 `registry.json` 直接读取以下子流程的 canonical 正文执行，禁止通过原生 Skill 工具嵌套调用：

- `.repo_template/skills/task-draft-create/SKILL.md`（`analysis-only` 模式补查根因未清的 bug draft）
- `.repo_template/skills/task-draft-run/SKILL.md`（Phase 1 主干直修）
- `.repo_template/skills/task-todo-create/SKILL.md`（Phase 2 统筹立项与淘汰）
- `.repo_template/skills/task-todo-run/SKILL.md`（Phase 3 标准重装队列执行及收尾合并询问）

父流程授权不扩大，merge 永远不在启动授权内；最终合并询问与合并执行均委托给 `task-todo-run` 原生承接，本流程不越边直接读取 `task-integrate`。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 候选范围与前置治理资产放行

启动前主仓必须位于默认分支。主仓工作区按 `repo_services.monitoring.governance.classify_governance_dirty_paths` 二分判定：

- **严格阻断区**：只要存在任何非治理路径的未提交改动或未跟踪文件（如 `src/`、`tests/`、`scripts/`、`config/`、`assets/`、`schemas/`、`.repo_template/` 或 `active`/`done` 任务目录），立即停止并报告，保护现场。
- **前置治理资产白名单（免阻断放行）**：若工作区未提交/未跟踪文件 **100% 仅落在**以下合法规划、评审或调研资产内，不阻断启动，直接纳入 Step 0 盘点并在闸门 1 批准后前置校验归档入 `HEAD`：
    1. `docs/tasks/tNNNN_{slug}/`（`status` 为 `draft` / `parked` / `todo`，无 `handoff.json` 与 `review_*.md`）；
    2. `docs/reviews/review_*/`（审阅报告 `review_*.md` 与 `adoption_decision.md`；`_meta/` 保持 gitignore）；
    3. `docs/spikes/sNNNN_{slug}/`（合法 spike 报告与实验材料）；
    4. `docs/findings/dNNNN_{slug}.md`（合法技术发现）；
    5. `docs/specs/<slug>.md`、`docs/blueprint/decisions/YYYYMMDD_<slug>.md`、`docs/handoff.md`。

候选任务范围：

- **无参数调用（全仓清盘）**：通过 `task.py list --json` 纳入 `source == main` 的 `draft` 与存量 `todo`（含上方刚放行的未提交合法立项目录）；静默跳过 `parked` 与终态。仓内 `active` 条目在 Step 0 表外单列提示，默认不静默接管。
- **显式 `tNNNN` 列表**：执行范围严格锁定为指定条目（接受 `draft`、`todo` 及用户明确点名接续的待恢复 `active`）；包含 `parked` 或终态则拒绝或报告跳过。
- 两种调用都将 `source` 为 `worktree` 或 `branch` 的旁支草稿列为待合入，报告 `read_at`，合入主干后再分流。

## 流水线

### Step 0：只读盘点与四栏分流（唯一前置闸门）

本步骤严格只读，**不修改主仓任何文件**。

1. 核对候选 `draft` 与存量 `todo` 的 `task.md`、`progress.md`、关联 `docs/specs/` 及相关代码现场，按 `task-draft-run` 准入标准判断轻重，识别已过时/重复项、根因未清的 bug 项、可聚合主题及产品歧义。
2. 若主仓存在白名单内未提交治理资产（`tasks` / `reviews` / `spikes` / `findings` / `specs` / `decisions` / `handoff.md`），在分流表首部单列「**待随本轮前置归档的未提交治理资产**」；若 `docs/reviews/review_*` 总数超过 5 个，必须逐个列明拟删除的最旧目录名，提示其下未入库 `_meta/` 将一并移除，建议用户确认是否跳过或先备份后再在闸门 1 显式批准裁剪。
3. 输出统一四栏分流表：
    - **淘汰（`drop`）**：`obsolete` / `duplicate` 的 `draft` 及理由；
    - **直修（Phase 1 `task-draft-run`）**：符合小而低风险准入的 `draft`（按 `tNNNN` 升序）；
    - **立项后重装（Phase 2 `task-todo-create` → Phase 3 `task-todo-run`）**：需完整契约与独立 review 的 `draft`（列明初步聚合/拆合建议、待补查根因的 bug、以及须用户拍板的产品歧义）；
    - **存量重装（Phase 3 `task-todo-run`）**：已有 `todo`（将在 Phase 3 按拓扑执行）。
    - 若仓内存在未纳入的 `active` 条目，单列于表外提示其当前状态与恢复入口。
4. **【闸门 1】** 请用户确认分流表并回答列出的产品歧义。用户同意即一次性授权整条流水线（前置治理资产归档提交 + Phase 1 直修提交 + Phase 2 淘汰/暂搁/立项提交 + Phase 3 重装执行至 `run-close`），不包含最终 merge。不 push。

### Pre-Phase：前置未提交治理资产归档（存在白名单脏文件时执行）

- 若 Step 0 检测到白名单内未提交治理资产（`tasks` / `reviews` / `spikes` / `findings` / `specs` / `decisions` / `handoff.md`）：在进入 Phase 1 直修或 Phase 3 `run-begin` 之前，统一对这些路径执行 `md_format.py --changed`、四位 ID 与无占位符校验、经闸门 1 明确批准的 `docs/reviews/review_*` 超 5 裁剪（仅删除 Step 0 已列名的最旧目录；涉及 `_meta/` 等未追踪证据时优先保留在 Git 历史/备份中）及存量 `todo` 的 `preflight --creation`，然后精准 `git add` 这些白名单路径并提交一笔干净的前置治理 commit 到默认分支 `HEAD`（确保后续 `finish --direct` 工作区干净且每个 `run-begin` 派生的 worktree 都能在 `HEAD` 中完整看到这些立项、审阅与调研产物）。

### Phase 1：主干直修轻项（`task-draft-run`）

- 若整批**无 Phase 2**，但存在待淘汰（`drop`）或待暂搁（`park`）的 `draft`：在 Phase 1 直修开始前（或仅存清理项时单独）统一执行 `task.py drop` / `task.py park <tid> --reason "..."` 并提交一次状态清理 commit，确保每条 `task-draft-run` 开始前 `git status --short` 完全干净。
- 若分流表存在直修项：直接读取 `task-draft-run/SKILL.md` 正文，按 `tNNNN` 升序逐条在主仓完成复现、TDD 靶向测试、端到端实景黑盒验效与 `finish --direct` 单提交（不再二次询问队列）。超出准入则并入 Phase 2。
- 任一条直修门禁失败：按 `task-draft-run` 停止规则保留未提交现场，立即停止整条流水线。

### Phase 2：主干统筹立项与状态维护（`task-todo-create`）

- 当本轮存在尚未提交的待淘汰项、待暂搁项或待立项的重装 `draft` 时执行；均为空则跳过进入 Phase 3。
- 基于最新主干 `HEAD`，直接读取 `task-todo-create/SKILL.md` 正文执行淘汰/暂搁、补查 bug 根因、统筹聚合、`promote --scaffold` 补全契约、通过 `task.py edit --spec` 登记关联 spec、写齐 `depends_on` / `conflicts_with` 并跑通 `preflight --creation`、`view` 与 `plan`。
- **【条件闸门】** 仅当细化规格出现新产品歧义、`UNVERIFIED-BLOCKING` 或 `preflight --creation` 阻断时暂停一次确认；否则不再二次确认提交，直接完成唯一立项 commit 并直通 Phase 3。

### Phase 3：自动重装串行执行（`task-todo-run`）

- 目标队列严格限定为本轮已获授权的 `todo` 及闸门 1 明确纳入的 `active`；为空则跳过并输出汇总报告。
- **严禁无参调用 `task.py plan --serial --json` 作为执行队列**，一律显式传入本轮获授权的 `tid` 序列。硬依赖未获授权 `active` 的 `todo` 剔除并记录跳过原因。
- 将最终锁定的显式目标 `tid` 序列交由 `task-todo-run/SKILL.md` 正文串行按链执行（`run-begin` → `task-work` → `run-close`），单链阻塞只停所在链。
- **【闸门 2】** 待合分支列举、合并授权询问与批准后调用 `task-integrate`（合并前跑 `full_gate_cmd`）均完整委托给 `task-todo-run` 原生承接。不 push。

## 停止与汇总

- **立即停止整条流水线**：非白名单业务脏改动冲突、Phase 1 直修门禁失败留脏现场、工作区所有权冲突、merge 冲突无法可靠裁决、共享外部环境阻断全部链路、或用户指定停止。
- **局部跳过**：Phase 3 单链阻塞只停所在链，继续其它链；硬依赖未授权 `active` 的 `todo` 跳过并说明前置阻塞。

结束或停止时输出完整清盘报告：前置归档治理 commit（若有）、已淘汰/暂搁/移出项、主干直修项（`done[direct]` 与 SHA）、立项 commit、重装已完成项（`done[standard]` 与分支/merge 状态）、阻塞或跳过项及恢复入口。
