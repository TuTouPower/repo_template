# Pending 与 Task 合并及全仓四位 ID 重构完整方案

本方案从顶层架构消除 `pending` 与 `task` 双工作项账本的概念重叠与转办同步税，将「待办记录 / Bug 根因排查」统一定义为「尚未给出正式实施契约的草稿态 Task」，并将全仓所有编号体系一次性升级为定长四位数（`0001~9999`，`0000` 保留为模板占位符）。

> 本文件为方案讨论与实施期文档，位于 `factory_docs/`（不进入 `repo/` 产物分发）；按 [`README.md`](README.md) 纪律，方案落地并记入 [`decision_log.md`](decision_log.md) 后从工作区移除，历史留存 Git。

本次重构遵循**零兼容性负担**与**数据安全可回退**原则：运行期工具链彻底移除对 `docs/pending/`、`pNNN` 及三位旧编号的兼容逻辑；存量消费仓的历史数据通过模板同步器的单事务内置迁移一次性完成升版与并轨，失败或拒绝可完整回滚。

## 领域实体收敛与存储原理

### 正交三实体模型

废除独立的 `pending` 实体与 `docs/pending/` 目录后，仓库内受工具链编号管理的领域实体从四类收敛为职责完全正交的三类（定义于 [`entity_schema.json`](../repo/.repo_template/entity_schema.json)）：

|实体类别|固定存储路径|领域定位|生命周期状态|
|---|---|---|---|
|**Task（`tNNNN`）**|`docs/tasks/tNNNN_{slug}/`|一切待办事项、Bug 修复与功能交付单元|`draft` / `parked` / `todo` / `active` / `done` / `dropped`|
|**Spike（`sNNNN`）**|`docs/spikes/sNNNN_{slug}/`|针对未知外部契约或技术选型的受控实验|`active` / `completed` / `superseded`|
|**Finding（`dNNNN`）**|`docs/findings/dNNNN_{slug}.md`|经实验或排障证实、可跨任务复用的技术事实|递增沉淀、就地修订（无状态流转）|

长期需求规格（`docs/specs/<slug>.md`）、长期架构蓝图（`docs/blueprint/`）、单文件交接快照（`docs/handoff.md`）与评审会话记录（`docs/reviews/`）保持既有定位不变。

### Task 终生固定目录与双阶段文档形态

为严守「实体终生原位流转、零物理搬迁」契约（避免状态演进触发 `git mv` 导致跨分支重命名合并冲突），Task 从 `draft` 诞生起即固定在 `docs/tasks/tNNNN_{slug}/` 目录，包含身份元数据文件 `progress.md` 与任务说明文件 `task.md`，但**按成熟度分两阶段约束文档结构**：

1. **草稿期（`draft` / `parked`）——轻量记录形态**：
    - 不要求填写 70 余行的重型契约模板，避免过早形式化。
    - `task.md` 仅承载问题定义，支持两种轻量初始结构：
        - **普通草稿（需求 / 技术债 / 随手记）**：仅含背景来源与待办内容摘要。
        - **缺陷草稿（Bug 根因记录）**：承载现象、影响范围（含同类位点并集）、可验证根因机制、现有测试缺口及 `.scratch/` 复现线索。
    - `progress.md` 承载统一 front matter（含 `tid`、`slug`、`title`、`created_at`、`status: draft` 等）与空白进展骨架。
2. **就绪与执行期（`todo` / `active` / `done[standard]`）——完整契约形态**：
    - 当草稿决定走标准工程流程实施时，在原 `task.md` 就地扩写完整的「契约区」（范围、非范围、`AC-NNNN` 验收标准、可测试性声明）与「上下文区」（关联 spec、有意不测、测试策略、未知契约清单、风险与回退、blueprint 更新计划）。
    - 通过创建有效性门禁（`preflight --creation`）校验全部规范章节与可证伪 AC 后，状态从 `draft` 原位晋升为 `todo`。
    - 若草稿直接通过主仓低风险快车道完成（`draft → done[direct]`），保留原轻量 `task.md` 记录事实，无需伪造补写事后契约区。

## 全仓四位 ID 契约（`0001~9999` + `0000` 占位）

全仓五类编号全部统一为**定长四位十进制数字**，消除不同实体与局部序号之间的宽度分叉：

|编号对象|真实分配范围|模板与示例占位符|作用范围与说明|
|---|---|---|---|
|**Task ID**|`t0001` ~ `t9999`|`t0000`|全仓唯一；覆盖目录名、分支名 `tNNNN_{slug}`、worktree 名 `../{repo}_tNNNN`|
|**Spike ID**|`s0001` ~ `s9999`|`s0000`|全仓唯一；覆盖 `docs/spikes/sNNNN_{slug}/` 及文档引用|
|**Finding ID**|`d0001` ~ `d9999`|`d0000`|全仓唯一；覆盖 `docs/findings/dNNNN_{slug}.md` 及文档引用|
|**验收标准编号**|`AC-0001` ~ `AC-9999`|`AC-0000`|单 Task 内唯一；从 `0001` 起顺序分配，删除后不复用|
|**评审发现编号**|`{tid}_{axis}_f0001` ~ `f9999`|`t0000_code_f0000`|单 Task 单评审轴（`code` / `test` / `gen`）跨轮全局续编|

### 编号技术原理

- **全局互斥扫描与定长封顶**：[`_id_scan.py`](../repo/.repo_template/scripts/_id_scan.py) 维护单一宽度规则（4 位）。在 Git 公共目录排他锁内，一次性扫描本地所有分支、已保存远端跟踪引用、tag、可达 Git 历史、以及主仓与所有登记 worktree 的磁盘和 Git index，取该类别最大已占编号加 1。任何进入过历史的编号永不复用；达到 `9999` 后拒绝分配并明确报错，**禁止静默溢出为 5 位数**；任何非 4 位 padding（如 `t001`、`t00001`）在解析与提交 hook 中直接判定为非法格式阻断。
- **`0000` 占位防泄漏门禁**：[`task_template/`](../repo/.repo_template/docs/task_template)、[`spike_report_template.md`](../repo/.repo_template/docs/spike_report_template.md) 与 [`review_prompts/`](../repo/.repo_template/docs/review_prompts) 中的示例统一使用 `0000`（如 `t0000`、`AC-0000`、`t0000_code_f0000`）。真实实体的目录校验、`preflight`、`review-status` 与 `finish` 机械拦截任何残留的 `0000` 编号（同时保留评审统计跳过模板示例行的规则），从根源杜绝把模板示例行漏改带入真实任务。

## Task 六态状态机与双通道交付原理

### 状态全景与流转图

```mermaid
stateDiagram-v2
    [*] --> draft: 轻量登记 / Bug 根因记录
    [*] --> todo: 直接按完整契约正式立项

    draft --> parked: park（暂搁并写明原因）
    parked --> draft: revive（恢复待处理）

    draft --> todo: 补齐契约区与 AC + preflight 通过
    draft --> done: 主仓低风险授权直修 [delivery_mode = direct]

    todo --> active: run-begin（建分支与 worktree + claim 执行权）
    active --> done: 测试/黑盒 + 独立 review 通过 + finish [delivery_mode = standard]

    draft --> dropped: drop（obsolete / duplicate / combined / rejected）
    parked --> dropped: drop（明确废弃）
    todo --> dropped: drop（取消或合并收缩）
    active --> dropped: drop（放弃实施并清理执行面）

    active --> todo: rewind（审计撤回待办）
    dropped --> draft: rewind（误放弃草稿，审计恢复）
    dropped --> todo: rewind（误放弃正式任务，复验契约后审计恢复）
```

### 核心状态边界

1. **`draft` 与 `parked` 的分工**：
    - `draft` 是活跃草稿池：无参调用批量直修或批量整理立项时，默认扫描全部 `draft`。
    - `parked` 是消音冰冻池：用户明确表态「近期不办但保留记录」时转入 `parked`（强制非空理由），所有无参批量扫描、默认计划与自动队列均静默跳过，彻底避免反复打扰，也不与废弃结案的 `dropped` 混杂。
2. **`dropped` 彻底取代 `closed (obsolete/duplicate/transferred)`**：
    - 放弃原因结构化为四类：`obsolete`（代码已演进，问题已不存在）、`duplicate`（与既有任务重复）、`combined`（已合并并入目标 `tNNNN`）、`rejected`（产品或架构裁定不予采纳）。
    - **彻底消灭 `transferred`（转办）**：因为草稿升格或直修始终沿用出生时的同一个 `tNNNN`，不再发生跨账本转办。
    - **差异化 `rewind` 审计恢复**：误 `drop` 撤回时，脚本检查该任务是否具备合格的完整契约区——无契约草稿只能撤回 `draft`，具备完整契约且通过创建有效性检查才允许撤回 `todo`，防止未定方案的草稿借 `rewind` 混入 `todo` 调度池。
3. **两条交付通道在 `done` 合流的技术原理（`standard` vs `direct`）**：
    - **标准通道（`delivery_mode: standard`）**：`todo → active → done`。在独立 worktree 中完成实施、项目测试、黑盒验证、AC 逐条勾选与独立 subagent review 指纹核验，`finish` 生成含 `review_scope` 指纹的 `handoff.json` 并提交单次实现 commit，随后回主仓经用户授权执行 `integrate`（`--no-ff` 合入主干并在 ledger 记录 `integrated`）。
    - **直修快车道（`delivery_mode: direct`）**：`draft → done`。仅限用户显式点名授权、主仓干净且满足低风险准入的 `draft` 任务。在主仓 `main` 直接按 TDD 写测试与修复、跑通 `test_cmd` 与适用 `blackbox_verify`、完成格式检查后，调用专用收尾原语（如 `finish-direct`）：在单一持久提交事务内原位将 `progress.md` 更新为 `status: done`（标记 `delivery_mode: direct`、无需 `review_level` 派审），**同样由机器生成 `handoff.json`**（记录 `delivery_mode: "direct"`、基线 `base_sha`、测试与黑盒摘要，`review` 字段诚实标记直修无独立审查指纹），并直接在 `main` 生成单次修复提交 `fix: {摘要} (tNNNN)`（直达主干，天然已集成，无需 `integrate`）。
    - **统一回执血缘的价值**：保持「**任何 `done` 任务必有唯一 `handoff.json` 绑定其实现 commit**」的底层不变量。下游任务若 `depends_on` 一个直修完成的 `tNNNN`，依赖血缘检查依然能通过 `handoff.json` 对象在 Git 历史中唯一定位其实现提交并校验祖先关系；看板、`docs/specs/<slug>.md` 的 `tasks` 列表以及 `ledger import` 灾难恢复无需编写碎片化特判，同时协议层绝不把直修冒充为经过独立 review 的交付。

## Skill 体系全面重构与工作流细节

### Skill 收敛对照表

原有的 4 个 `pending` 专属 Skill 全部退场或重塑并入统一的 `task-*` 家族。公开用户入口从 13 个精简为 **12 个**（另含 2 个内部流程，总计 14 个消费仓 Skill；工厂仓私有 [`issue-handler`](../.agents/skills/issue-handler/SKILL.md) 同步适配新编号）：

|原 Skill|重构后 Skill|变更性质|核心职责变化|
|---|---|---|---|
|`pending-record`|**`task-draft`**|重命名 + 适配|主会话不停聊，持续接收口述并快速创建/更新/暂搁 `draft` 任务；Bug 项派后台子代理走 `task-bug`|
|`bug-to-pending`|**`task-bug`**|重命名 + 收敛|复现 Bug、定位可验证根因、扫描同类位点、分析测试缺口，创建或更新 `draft` 任务（不越权改代码，不产生跨账本转办）|
|`pending-to-task` + `task-create`|**`task-create`**|**二合一合并**|唯一 `todo` 正式立项入口：既支持将新需求直接拆为 `todo` 任务，也支持对存量 `draft` 任务核实现状、去重聚合、补齐契约原位晋升为 `todo`（过时/重复项原位 `drop`）|
|`pending-fix`|**`task-fix`**|重命名 + 升级|主仓 `main` 直修低风险 `draft` 任务队列：复现、TDD 修复、跑门禁、经 `finish-direct` 生成 `direct` 回执并单次提交闭环|
|`task-combine`|**`task-combine`**|扩展状态域|支持将重叠或拆得过细的多个 `draft` / `todo` 任务合并收缩为一个（保留来源历史，非目标来源原位 `dropped: combined`）|
|`task-schedule`|**`task-schedule`**|增加边界约束|只为 `todo` 任务写入 `depends_on` / `conflicts_with`；明确拒绝 `draft` / `parked` 进入调度图|
|`task-preflight`|**`task-preflight`**|增加状态诊断|只读检查 `todo` / `active` 开工门禁；若目标处于 `draft` / `parked`，明确提示需先经 `task-create` 补契约立项或低风险走 `task-fix`|
|`task-run`|**`task-run`**|编号与队列过滤|仅接受并执行 `todo`（及恢复 `active`）队列，严禁将 `draft` / `parked` 混入自动或串行 worktree 队列；适配四位 `tNNNN`|
|`task-work`（内部）|**`task-work`**（内部）|旁支登记切换|实施期发现范围外问题或处置 review `遗留` finding 时，不再调 `pending.py`，改为在 worktree 内新建 `draft` 态 `tNNNN`；关联 `specs` 门禁不变|
|`task-integrate`|**`task-integrate`**|过滤直修项|只列举并合并分支态 `standard` `done` 任务/链尾（主仓 `direct` `done` 已在主干，不列为待合并候选）|
|`repo-cleanup`|**`repo-cleanup`**|引用源切换|`.scratch/` 3 天内有主草稿保护改为提取所有非终态任务（`draft / parked / todo / active`）中的 `.scratch/` 引用|
|`repo-template-sync`（及 `-core`）|同名保留|扩展内置迁移|单事务执行 `pending → task` 并轨及全仓五类 ID 三位升四位迁移|
|`template-issue-report`|同名保留|示例更新|流程不变，模板引用与文档示例同步更新|

### 无环调用图（DAG）

Skill 注册表（[`registry.json`](../repo/.repo_template/skills/registry.json)）保持严格有向无环图，父流程直接读取子流程正文执行，不扩大授权：

```mermaid
flowchart LR
    TD["task-draft"] --> TB["task-bug"]
    TC["task-create"] --> TB
    TR["task-run"] --> TW["task-work (internal)"]
    TR --> TI["task-integrate"]
    RS["repo-template-sync"] --> RSC["repo-template-sync-core (internal)"]
```

### 四条核心日常工作流细节

#### 工作流 1：持续登记与 Bug 根因排查（`/task-draft`、`/task-bug`）

- **边聊边记（`/task-draft`）**：用户连续抛想法或问题时，Agent 先对全量非终态任务（`draft / parked / todo / active`）查重。普通事项直接创建轻量 `draft` `tNNNN`（用户明确说「先不做/搁置」则置 `parked`）；Bug 事项派后台子代理按 `task-bug`（只读分析模式）在 `.scratch/` 最小复现、定位机制级根因、扫描同类位点并创建/更新 `draft` `tNNNN`，主会话不阻塞继续对话。结束时汇总本次新建/更新/暂搁的 `tNNNN` 询问提交。
- **专项排障（`/task-bug`）**：针对单个复杂 Bug 深度复现与根因定位，落盘为 `draft` `tNNNN` 后向用户汇报根因、同类清单与测试缺口，并给出清晰分流提示：小而低风险直接运行 `/task-fix tNNNN`；高风险或需多步设计运行 `/task-create tNNNN`；暂不处理则仅提交该 `draft` 记录。

#### 工作流 2：创建草稿后直接主仓快修（`/task-fix`）——高频短路径

- **队列与授权**：显式传入 `tNNNN` 列表则锁定该范围；无参调用则提取全部 `status == draft` 任务（`parked` 与 `todo` 不在无参候选内），按编号升序展示清单向用户确认，一次确认即授权队列内每条的独立修复提交。
- **准入硬门槛**：逐条按当前 `main` 现场复核：① 问题仍存在（已消失或已被其它任务覆盖则跳过报告，不擅自改状态）；② 小而低风险（不碰安全/鉴权/资金/并发/迁移/协议兼容、不增外部依赖、不改长期接口契约）；③ 根因已落到可验证机制（未分析清楚的 Bug 跳过并提示先跑 `/task-bug`）。不满足准入的条目跳过并建议走 `/task-create tNNNN`。
- **单提交闭环**：确认主仓干净 → `.scratch/` 复现与先红后绿补测 → 跑项目 `test_cmd` 与适用 `blackbox_verify` → 格式与清洁度检查 → 若关联既有 active spec 则将 `tNNNN` 累加进该 spec 的 `tasks` 清单（无关联则在 `progress.md` 记 `specs_index: not_applicable`）→ 调用 `finish-direct` 原子写 `done (direct)`、生成 `handoff.json` 并提交唯一 commit `fix: {摘要} (tNNNN)`。

#### 工作流 3：立项与草稿升格聚合（`/task-create`、`/task-combine`）

- **新需求直接立项**：查重（命中等价 `draft` 时直接复用原 `tNNNN`）→ 澄清关键业务分歧 → 拆分为单一交付结果的任务，直接生成并填满完整契约区与 `AC-NNNN`、设置 `review_level`、通过 `preflight --creation` 落为 `todo`。
- **从存量 `draft` 整理立项**：指定若干 `draft` `tNNNN` 或批量捞取全部 `draft` → 逐条核实当前代码与测试（已过时不存在的原位 `drop` 为 `obsolete`，重复的 `drop` 为 `duplicate`）→ 尚未做根因分析的 Bug 草稿先内部执行 `task-bug` 补齐根因与同类位点 → 同主题同交付面的多条 `draft` 选定主 `tNNNN` 原位扩写完整契约晋升为 `todo`，其余被合并 `draft` 在同一图事务内原位标记 `dropped (combined)` 并记录目标 `tNNNN`；单条过大 `draft` 需拆分时，原 `tNNNN` 承接第一部分晋升 `todo`，其余部分新建后续 `todo` `tNNNN` → 全部通过 `preflight --creation` 后用一个立项 commit 提交（消除原「建 task 一个 commit + 关 pending 另一个 commit」的双提交流程）。

#### 工作流 4：标准重装执行与旁支收尾（`/task-schedule` → `/task-run` → `/task-integrate`）

- 拓扑排期、分链启动 worktree、三道门禁（测试、黑盒、独立 subagent review + AC 打勾真实性复核）保持现有严密机制不变。
- **执行期旁支变化**：在 worktree 内实施 `t0010` 时，若发现不属于本任务范围的重要问题，或需要将某条 `minor` review finding 处置为 `遗留`，实施方直接在当前 worktree 调用草稿创建命令分配全局唯一的新编号 `t0025`（`status: draft`），在 `t0010` 的处置表 `fix_ref` 填写 `t0025`（不再存在 `pNNN`），随 `t0010` 的实现 commit 一并带回主干，并在 `t0010` 的 `handoff.json` 中记录 `follow_up_tasks: ["t0025"]`（取代原 `pending` 字段）。

## 工具链脚本与底层门禁技术原理

1. **脚本版图精简**：
    - **彻底删除** [`pending.py`](../repo/.repo_template/scripts/pending.py)；其原有的草稿创建、暂搁（`park`）、复活（`revive`）、直修收尾（`finish-direct`）与按状态筛选列举能力全部内聚进 `task.py`（`repo_task/`）。
    - [`spikes.py`](../repo/.repo_template/scripts/spikes.py) 与 [`findings.py`](../repo/.repo_template/scripts/findings.py) 同步切换为四位编号 `sNNNN` / `dNNNN` 与 `0000` 占位校验。
    - [`skill_registry.py`](../repo/.repo_template/scripts/skill_registry.py) 与 `link-skills` 重新生成 `usage.md` 调用表、软链及 `.opencode/commands/` 下的公开 `/` 命令（自动清理已下线的 `pending-*` / `bug-to-pending` 旧生成命令）。
2. **调度图与 Goal 队列硬隔离原理**：
    - 调度引擎（[`scheduling.py`](../repo/.repo_template/scripts/repo_task/scheduling.py)、[`plan.py`](../repo/.repo_template/scripts/repo_task/plan.py)、[`goal.py`](../repo/.repo_template/scripts/repo_task/goal.py)）将任务严格划分为**未排期池（`draft / parked`）**、**调度活跃池（`todo / active`）**与**终态池（`done / dropped`）**。
    - 机械图校验规则：`draft` 与 `parked` 任务自身的 `depends_on` / `conflicts_with` 必须为空；任何 `todo` 或 `active` 任务一旦在 `depends_on` 或 `conflicts_with` 中引用了 `draft`、`parked` 或 `dropped` 任务，图校验立即报 `invalid_graph` 阻断，防止未定方案的草稿阻塞或污染可执行拓扑。
3. **Worktree 核心资产锁与 Review 指纹的草稿白名单原理**：
    - 跨任务核心资产保护（[`monitoring.py`](../repo/.repo_template/scripts/repo_task/monitoring.py)）维持铁律：**严禁任何执行分支修改、删除、重命名或模式变更任何已存在的非 owner 任务目录**。
    - 针对执行期顺手登记遗留项的需求，开启且仅开启一条**精确单向白名单**：若某个非 owner 的 `docs/tasks/tNNNN_{slug}/` 目录在 `diff_anchor` 基线中完全不存在（纯新增），且其内部仅含普通文件模式的 `task.md` 与 `progress.md`（严禁夹带 `handoff.json` 或 `review_*.md`），且 `progress.md` 状态严格为 `draft`，则判定为合法的旁支新建草稿予以放行（单任务与链式 `integrate` 合并门禁共用同一白名单规则）。
    - Review 范围指纹计算同步将上述「非当前 owner 的纯新增 `draft` 任务目录」排除在 `review_scope` 哈希之外——保证实施方在独立 review 给出 PASS 后，为处置 `minor` 遗留项而新建 `draft` 任务并更新 `progress.md` 处置表时，**不会导致已通过的交付指纹失效**。
4. **草稿文件保护与只读看板联动**：
    - [`repo_cleanup.py`](../repo/.repo_template/scripts/repo_cleanup.py) 扫描 `.scratch/` 有主草稿时，改为读取主仓及活跃 worktree 中所有非终态任务（`draft / parked / todo / active`）文档内引用的 `.scratch/` 路径，保留 3 天内修改过的有主实验与复现脚本。
    - 本地只读看板（`task.py view --serve`，[`view_server.py`](../repo/.repo_template/scripts/repo_task/view_server.py) 与 `view_static/`）实现全仓工作项一屏统览：主调度区继续展示 `active / runnable / blocked_deps / blocked_conflict / todo` 并发建议链；新增独立可折叠的 `draft`（草稿箱）与 `parked`（暂搁箱）分组，并在 `done` 卡片上直观区分 `standard`（含待合入/已合入徽标）与 `direct`（主仓直修）。

## 存量消费仓单事务同步迁移原理

当存量消费仓运行 `repo_sync.py apply` 升级到本版本时，所有历史数据在**同一个 `FileTransaction` 持久备份事务与全局 ID 锁**内一次性迁移到位，不留任何过渡期双轨格式：

### 迁移前置条件

- 延续现行严格预检：消费仓工作区与暂存区干净、无登记的活跃 worktree、无已完成但未 `integrate` 合入主干的遗留任务分支、无未结束的旧同步或图事务。

### 编号升版与 `pending → task` 并轨映射

1. **存量三类实体原号补零升四位**：
    - `docs/tasks/tNNN_{slug}/` → `docs/tasks/t0NNN_{slug}/`（如 `t001 → t0001`，`t086 → t0086`，数值 1:1 保持不变；若存量超过 `9999` 直接阻断）。
    - `docs/spikes/sNNN_{slug}/` → `docs/spikes/s0NNN_{slug}/`，`docs/findings/dNNN_{slug}.md` → `docs/findings/d0NNN_{slug}.md`（若旧仓同时命中历史重复号消重，先消重再统一格式化为四位）。
    - 同步将任务文档与评审报告内的 `AC-NNN` 规范化为 `AC-0NNN`，将 `{tid}_{axis}_fNNN` 规范化为 `{四位tid}_{axis}_f0NNN`，将 `depends_on`、`conflicts_with`、`docs/specs/*.md` front matter 中的 `tasks` 清单全部升为四位 `tNNNN`。
2. **存量 `docs/pending/` 迁入 `docs/tasks/`**：
    - 按原 `pNNN` 升序，从当前仓库已占用的最大 `tid` 之后依次分配全新的四位 `tNNNN`，在 `docs/tasks/tNNNN_{slug}/` 生成规范的 `task.md` 与 `progress.md`（完整保留原 `created_at`、`created_at_source` 与历史正文记录），随后彻底删除 `docs/pending/` 目录。
    - **状态无损映射规则**：
        - 原 `status: todo` → 新 `status: draft`；
        - 原 `status: parked` → 新 `status: parked`（保留 `reason`）；
        - 原 `status: closed` 且 `resolution: resolved` → 新 `status: done`（标记 `delivery_mode: direct`，并生成带历史迁移来源标记的 `handoff.json`，保留原 `fix_ref` 与验证备注）；
        - 原 `status: closed` 且 `resolution: obsolete | duplicate` → 新 `status: dropped`（保留对应 `resolution` 与 `reason`）；
        - 原 `status: closed` 且 `resolution: transferred` → 新 `status: dropped`（`resolution: combined`，`reason` 自动记录已转交并关联升为四位后的目标 `tNNNN`）。
3. **引用改写与控制面状态同步**：
    - 文档中可精确解析的旧实体相对路径自动重写为新四位路径；任务处置表与报告中的引用映射在迁移报告中完整列出明细供用户审阅。
    - `$GIT_COMMON_DIR/repo_template/` 下的 `ledger.jsonl`、`tasks_audit.log`、`goal_queue.json`、`statusline_workdir.jsonl` 在同一事务备份保护下将内部记录的 `tNNN` 同步升为 `t0NNN`。
    - 已下线的 `.opencode/commands/{bug-to-pending,pending-fix,pending-record,pending-to-task}.md` 托管命令与对应软链随同步自动清理，替换为新 Skill 集合。

### 历史 `done` 任务回执血缘保持原理（防断链关键机制）

现行依赖校验在启动依赖了历史 `done` 任务的新任务时，会读取主干上该历史任务的 `handoff.json` blob OID，通过 Git 历史检索唯一引入该 blob 且父提交匹配 `base_sha` 的实现 commit。由于本次迁移会将主干上存量 `done` 任务的 `handoff.json` 内部的 `"tid"`（及关联列表）统一升为四位，文件字节变化会产生新的 blob OID（新 blob 出现在本次同步迁移 commit 中，而非当年的实现 commit 中）：

- **解决原理**：迁移器在改写存量 `done` 任务的 `handoff.json` 之前，先在当前 Git 历史中按旧 blob OID 解析出当年已验证的实现 commit SHA（若系旧归档迁入或原 `pending` 直修迁入无标准分支回执，则锚定为迁移前主干 HEAD 基线），作为不可变的历史实现锚点字段写入升版后的 `handoff.json`。
- 运行期依赖血缘核验对常规新任务仍按「当前 `handoff.json` blob + `base_sha`」核验；对带有历史迁移锚点的已集成任务，直接验证该历史锚点 commit 是否为新任务实际 `base` 的 Git 祖先。既保证全仓磁盘 **100% 纯四位 ID 零残留**，又保证跨代 `depends_on` 的 Git 血缘校验 **100% 严密不断裂**。

## 文档与测试改造全景清单

1. **消费仓分发规范与模板文档**：
    - [`repo/AGENTS.md`](../repo/AGENTS.md)：移除 `docs/pending/` 行，更新 `docs/tasks/` 六态与直修写权规则、四位编号说明。
    - [`repo/README.md`](../repo/README.md)：移除 `pending.py --help` 入口，更新最短工作路径示例为 `t0001` 与新 Skill 名称。
    - [`usage.md`](../repo/.repo_template/docs/usage.md)：更新路径写权表、四位编号与 `0000` 占位规范、三实体总账取号说明、由 `skill_registry.py` 重新生成的 Skill 角色与调用图表、直修与放弃恢复闭环规程。
    - [`architecture.md`](../repo/.repo_template/docs/architecture.md)：更新六态生命周期、双通道交付回执契约、调度图未排期隔离规则、核心资产锁草稿白名单与三实体协议（`entity_schema.json` 升至 `version: 3`）。
    - [`recovery.md`](../repo/.repo_template/docs/recovery.md) 与 [`sync.md`](../repo/.repo_template/docs/sync.md)：补充 `dropped → draft|todo` 差异化 `rewind`、`direct` 模式在 `ledger import` 中的边界、以及四位编号与 `pending → task` 内置迁移规程。
    - 模板文件：[`task_template/task.md`](../repo/.repo_template/docs/task_template/task.md)（`AC-0000` 占位与轻量草稿模板分离）、[`task_template/progress.md`](../repo/.repo_template/docs/task_template/progress.md)（`t0000` / `t0000_code_f0000` 占位与 `delivery_mode` 字段）、[`spike_report_template.md`](../repo/.repo_template/docs/spike_report_template.md)（`s0000` / `d0000` / `t0000`）、[`review_prompts/`](../repo/.repo_template/docs/review_prompts)（`AC-NNNN`、`{tid}_{axis}_fNNNN`、指纹排除说明与遗留项指向 `tNNNN`）。
2. **工厂仓文档与全量测试套件**：
    - 工厂根 [`AGENTS.md`](../AGENTS.md)（核对禁止误触的消费仓流程名列表）、[`decision_log.md`](decision_log.md)（追加本次实体合并与全仓四位 ID 架构决策记录）及工厂私有 [`issue-handler`](../.agents/skills/issue-handler/SKILL.md)。
    - **契约测试（`repo/.repo_template/tests/`）**：移除 `test_pending.py`，将其有效状态流转、草稿引用保护、暂搁/复活与直修闭环契约并入 Task 契约测试集；全量更新四位 ID、`0000` 占位阻断、`entity_schema` v3 与 Skill 注册表断言。
    - **工厂集成测试（`factory_tests/`）**：全量迁移测试夹具至四位编号；新增「存量消费仓含 `tNNN + pNNN + sNNN + dNNN + handoff 血缘 + ledger/goal` 单事务升级与回滚」端到端集成测试、「Worktree 实施期新建 `draft` 旁支任务不破坏核心资产锁与 review 指纹」集成测试、以及「`draft` 直修快车道与下游 `depends_on` 血缘联通」集成测试。
