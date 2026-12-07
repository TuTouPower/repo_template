# Pending 与 Task 合并及全仓四位 ID 重构完整方案

本方案从顶层架构消除 `pending` 与 `task` 双工作项账本的概念重叠与转办同步税，将「待办记录 / Bug 根因排查」统一定义为「尚未给出正式实施契约的草稿态 Task」，同时裁撤已失去多上下文前提的 `/task-schedule`、`/task-combine` 及其图收缩事务，并将全仓所有编号体系一次性升级为定长四位数（`0001~9999`，`0000` 保留为模板占位符）。

> 本文件为方案讨论与实施期文档，位于 `factory_docs/`（不进入 `repo/` 产物分发）；按 [`README.md`](README.md) 纪律，方案落地并记入 [`decision_log.md`](decision_log.md) 后从工作区移除，历史留存 Git。

本次重构遵循**零兼容性负担**与**数据安全可回退**原则：运行期工具链彻底移除对 `docs/pending/`、`pNNN`、三位旧编号及图合并事务的兼容逻辑；存量消费仓的历史数据通过模板同步器的单事务内置迁移一次性完成升版、结构统一与并轨，失败或拒绝可完整回滚。

## 领域实体收敛

废除独立的 `pending` 实体与 `docs/pending/` 目录后，仓库内受工具链编号管理的领域实体从四类收敛为职责完全正交的三类（定义于 [`entity_schema.json`](../repo/.repo_template/entity_schema.json)）：

|实体类别|固定存储路径|领域定位|生命周期状态|
|---|---|---|---|
|**Task（`tNNNN`）**|`docs/tasks/tNNNN_{slug}/`|一切待办事项、Bug 修复与功能交付单元|`draft` / `parked` / `todo` / `active` / `done` / `dropped`|
|**Spike（`sNNNN`）**|`docs/spikes/sNNNN_{slug}/`|针对未知外部契约或技术选型的受控实验|`active` / `completed` / `superseded`|
|**Finding（`dNNNN`）**|`docs/findings/dNNNN_{slug}.md`|经实验或排障证实、可跨任务复用的技术事实|递增沉淀、就地修订（无状态流转）|

长期需求规格（`docs/specs/<slug>.md`）、长期架构蓝图（`docs/blueprint/`）、单文件交接快照（`docs/handoff.md`）与评审会话记录（`docs/reviews/`）保持既有定位不变。

## 统一文档结构规范（核心设计）

`pending` 与 `task` 可以**100% 统一到同一套目录与双文件结构**，核心原理是把「问题定义」与「方案契约」拆成**严格的前缀扩展关系**，把「状态元数据」与「过程日志」收敛到唯一元数据文件。

### 固定目录与文件边界

严守「实体终生原位流转、零物理搬迁」契约：任何 Task 从 `draft` 诞生起即固定在 `docs/tasks/tNNNN_{slug}/`，全生命周期**始终由两个身份文件构成**：

- **`task.md`**（无 front matter）：纯业务内容载体，承载问题定义与方案契约。
- **`progress.md`**（含 YAML front matter）：唯一状态权威、元数据与过程日志载体。

附属执行产物仅随执行阶段自然产生，不改变目录结构与身份定义：

- `draft` / `parked` / `todo`：仅 `task.md` + `progress.md`。
- `active`：`task.md` + `progress.md` + 执行期产出的 `review_*.md`。
- `done[standard]`：`task.md` + `progress.md` + `review_*.md` + `handoff.json`（由 `finish` 生成）。
- `done[direct]`：`task.md` + `progress.md` + `handoff.json`（由 `finish --direct` 生成，**无 `review_*.md`**）。
- `dropped`：保留放弃前已有文件集合（无 `handoff.json`）。

### `task.md` 统一结构：草稿是正式契约的严格前缀

现行 `task.md` 本身由三个顶级 H2 区域构成：`## 背景`、`## 契约区`、`## 上下文区`。原 `pending` 的全部业务正文（普通待办的来源/内容，或 Bug 分析的现象/影响/根因/测试缺口/线索）**本质上就是 `task.md` 的 `## 背景`（问题定义）**，只是尚未展开后两段方案契约。

因此，全生命周期统一采用**单向追加、零搬运**的两阶段前缀模型：

1. **草稿形态（`draft` / `parked` / `done[direct]`）——仅包含 `# Task spec` + `## 背景`**：
    - **普通草稿（`kind: entry`）**：

        ```markdown
        # Task spec

        ## 背景

        - 来源：{用户提出 / t0000 遗留 / 技术债自查}
        - 内容：{要做什么、为什么值得做、当前背景}
        ```

    - **缺陷草稿（`kind: bug`）**：

        ```markdown
        # Task spec

        ## 背景

        - 现象：{发生什么预期外行为}
        - 影响：{受影响的功能和范围；含已确认同类位点并集}
        - 根因：{可验证机制与分类；已确认同类位点清单或「已扫无同类」}
        - 测试缺口：{现有测试为何漏过、应补哪层验证；须覆盖各已确认位点}
        - 线索：{`.scratch/` 最小复现路径；无则写「无」}
        ```

    - 草稿形态不再包含原 `pending` 的 `- 处理：未开`、`- 暂搁：`、`- 闭环：` 等状态行——所有状态与变更审计全部归入 `progress.md`。
2. **完整契约形态（`todo` / `active` / `done[standard]`）——原地保留 `## 背景`，在其后追加完整 `## 契约区` + `## 上下文区`**：
    - **从 `draft` 升格 `todo`**：原 `task.md` 的 `## 背景`（含 Bug 根因、同类清单、测试缺口与线索）**一字不动完整保留**，脚本原地追加标准 `## 契约区`（范围、非范围、`AC-NNNN` 验收标准、可测试性声明）与 `## 上下文区`（关联 spec、来源、有意不测、测试策略、未知契约清单、风险与回退、依赖与约束、Finalization 更新的 blueprint）模板骨架；填写完并通过 `preflight --creation` 门禁后，状态切换为 `todo`。
    - **直接新建 `todo`**：一次生成完整三段式 `task.md`（与现行完全一致）。
    - **草稿走主仓直修（`draft → done[direct]`）**：`task.md` 保持草稿形态不变，绝不事后补写伪造契约区或伪造 AC；修复验证记录与关联 spec 闭环写入 `progress.md`。

### `progress.md` 统一结构：单套 Front Matter + 固定三段正文

#### Front Matter 唯一字段集（全六态共用）

彻底合并原 `pending` 与原 `task` 的重复字段（`pid` 并入 `tid`、`reason` 并入 `note`、废弃 `fix_ref`——`done` 的实现提交由 `handoff.json` 精确绑定，`dropped(combined)` 的目标编号记入 `note` 与正文），新增正交的 `kind` 与 `delivery_mode`：

|字段分组|字段名|允许取值与约束|
|---|---|---|
|**身份元数据**（创建即写，终身不变）|`tid`、`slug`、`title`|四位 `tNNNN`、规范 slug、标题（模板占位 `t0000`）|
||`kind`|`entry`（普通需求/待办）或 `bug`（缺陷根因），决定草稿初始 `## 背景` 模板|
||`created_at`、`created_at_source`|带时区 ISO 8601；`created_at_source` 仅历史迁移回填写入，新建不写|
|**状态与结案**|`status`|`draft` / `parked` / `todo` / `active` / `done` / `dropped`|
||`delivery_mode`|非 `done` 必须为空 `""`；`done` 必填 `standard` 或 `direct`|
||`resolution`|非 `dropped` 必须为空 `""`；`dropped` 必填 `obsolete` / `duplicate` / `combined` / `rejected`|
||`note`|通用状态备注；`parked`（暂搁理由）与 `dropped`（放弃理由）强制非空|
|**标准通道执行与调度**|`branch`、`worktree`、`diff_anchor`、`spec_source_sha`|`draft` / `parked` / `todo` / `done[direct]` 必须为空；仅标准通道 `active` / `done[standard]` 写入|
||`review_level`|`draft` / `parked` / `done[direct]` 为空 `""`；`todo` / `active` / `done[standard]` 必填 `full` 或 `single`|
||`review_limit`、`verify_limit`|默认 `5`，仅标准通道跨 attempt 持久生效|
||`depends_on`、`conflicts_with`|`draft` / `parked` 必须为空；`todo` / `active` 可填四位 `tNNNN` 列表（不可引用 `draft` / `parked` / `dropped`）|

#### `progress.md` 正文固定骨架（全六态共用）

始终保留现行三个固定 H2 标题（`# Task 进展` → `## 实施笔记` → `## Review 处置` → `## 收尾报告`），按状态决定填写责任：

1. **`## 实施笔记`**：统一记录全部生命周期事件与执行日志——包括暂搁（`park`）、复活（`revive`）、晋升（`draft → todo`）、放弃（`drop`）、审计撤回（`rewind`）、阻塞说明、轮次上限调增以及实施关键决策，**只追加不覆写**，彻底承载原 `pending` 末尾追加的历史审计行。
2. **`## Review 处置`**：仅标准通道（`active` / `done[standard]`）按轮记录结构化 finding 处置表；`draft` / `parked` / `todo` / `done[direct]` 保持模板空白或「无」。
3. **`## 收尾报告`**（`### 验收与验证` + `### 结果摘要` + `### 长期文档闭环`）：
    - `done[standard]`：填写测试、黑盒、review 三行实际摘要，AC 判定指向 `task.md` 勾选，核验 active spec `tasks` 清单或 `specs_index: not_applicable`。
    - `done[direct]`：填写测试与黑盒实际摘要，`- review：` 固定写明直修跳过（`delivery_mode=direct`），`- AC 判定：` 固定写明草稿直修不适用，`### 结果摘要` 写修复要点，`### 长期文档闭环` 同样校验关联 spec 登记或豁免声明。
    - 两条通道共用同一套 `progress.md` 摘要解析器机器生成 `handoff.json`，不分裂两套解析格式。

### 逐状态文档与门禁校验矩阵

|状态|必需文件|`task.md` 门禁规则|`progress.md` 门禁规则|可参与 `plan` / `goal` / `run-begin`|
|---|---|---|---|---|
|**`draft`**|`task.md`、`progress.md`|必须含 `# Task spec` + `## 背景` 且正文非空；禁止残留 `{...}` 占位符与 `0000` 编号；不要求契约区|`delivery_mode=""`、`resolution=""`、`depends_on=""`、`conflicts_with=""`、`branch=""`、`worktree=""`、`review_level=""`|否|
|**`parked`**|`task.md`、`progress.md`|同 `draft`（保留原貌不删改）|同 `draft`，且 `note` 强制非空、`## 实施笔记` 记录暂搁|否（无参批量扫描亦静默跳过）|
|**`todo`**|`task.md`、`progress.md`|强制完整三段式（含规范注释块、至少 1 条未勾选 `AC-NNNN`、可测试性声明、关联 spec）；通过 `preflight --creation`（无裸 `UNVERIFIED`、无 `0000`、无残留 `{...}`）|`delivery_mode=""`、`resolution=""`、`review_level` 为 `full\|single`、`branch=""`、`worktree=""`；调度边合法且无环|是（唯一可调度待办态）|
|**`active`**|`task.md`、`progress.md`（及执行期 `review_*.md`）|同 `todo`；实施前须通过严格 `preflight --require-verified`（无未解 `UNVERIFIED-BLOCKING` / `UNVERIFIED-SPIKE`）；验证通过后就地勾选 `AC-NNNN` 为 `- [x]`|`branch`、`worktree`、`diff_anchor`、`spec_source_sha` 非空；`review_level` 仅允许单调升 `full`|是（执行中链首）|
|**`done [standard]`**|`task.md`、`progress.md`、`review_*.md`、`handoff.json`|同 `todo`，且全部 `AC-NNNN` 勾选 `- [x]`|`delivery_mode="standard"`、`resolution=""`；review 报告 PASS 且 `reviewed_scope` 匹配最终交付；`## 收尾报告` 完整；`handoff.json` 含 `review_scope`|终态（待 `/task-integrate` 合入）|
|**`done [direct]`**|`task.md`、`progress.md`、`handoff.json`（无 `review_*.md`）|保持 `draft` 形态（`# Task spec` + `## 背景`），禁止伪造契约区与 AC|`delivery_mode="direct"`、`resolution=""`、`branch=""`、`worktree=""`、`review_level=""`；`## 收尾报告` 含实际测试/黑盒摘要与 spec 闭环；`handoff.json` 含 `delivery_mode="direct"` 与 `base_sha`|终态（直落 `main`，无需 `integrate`）|
|**`dropped`**|保留放弃前已有文件（无 `handoff.json`）|保留放弃前原貌（草稿形态或完整契约形态均可）|`delivery_mode=""`、`resolution` 必填四选一、`note` 必填非空理由、`## 实施笔记` 记录放弃原因|终态（仅误操作经审计 `rewind` 恢复）|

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
    todo --> dropped: drop（取消或合并淘汰）
    active --> dropped: drop（放弃实施并清理执行面）

    active --> todo: rewind（审计撤回待办）
    dropped --> draft: rewind（误放弃草稿，审计恢复）
    dropped --> todo: rewind（误放弃正式任务，复验契约后审计恢复）
```

### 核心状态边界与双通道合流

1. **`draft` 与 `parked` 的分工**：
    - `draft` 是活跃草稿池：无参调用 `/task-fix` 或 `/task-create` 整理草稿时默认扫描全部 `draft`。
    - `parked` 是消音冰冻池：用户明确表态「近期不办但保留记录」时转入 `parked`（强制非空 `note`），所有无参批量扫描、默认计划与自动队列均静默跳过，彻底避免反复打扰，也不与废弃结案的 `dropped` 混杂。
2. **`dropped` 与差异化 `rewind`**：
    - 放弃原因结构化为 `obsolete` / `duplicate` / `combined` / `rejected`，**彻底消灭 `transferred`（转办）**。
    - 误 `drop` 经 `rewind` 审计撤回时，脚本检查 `task.md` 是否具备合格的完整契约区：无契约草稿只能撤回 `draft`，具备完整契约且通过创建有效性校验才允许撤回 `todo`，防止未定方案的草稿借 `rewind` 混入调度池。
3. **两条交付通道在 `done` 合流（`standard` vs `direct`）**：
    - **标准通道（`delivery_mode: standard`）**：`todo → active → done`。独立 worktree 实施 + 测试/黑盒 + 独立 subagent review 指纹核验 + `finish` 生成含 `review_scope` 的 `handoff.json` 并提交单次实现 commit，回主仓经授权 `integrate`（`--no-ff`）。
    - **直修快车道（`delivery_mode: direct`）**：`draft → done`。仅限用户显式点名授权、主仓干净且满足低风险准入的 `draft` 任务。主仓 `main` 直接按 TDD 修复并跑通 `test_cmd` 与适用 `blackbox_verify` 后，调用 `finish --direct` 在单一持久提交事务内原位写 `done`、机器生成标记 `delivery_mode: "direct"` 的 `handoff.json`（诚实记录无独立审查指纹），并直接提交唯一 commit `fix: {摘要} (tNNNN)`。
    - **统一回执血缘价值**：保持「任何 `done` 任务必有唯一 `handoff.json` 绑定其实现 commit」的单一不变量。下游 `depends_on` 血缘校验、看板、`docs/specs/<slug>.md` 清单及 `recovery ledger-import` 灾难恢复全部天然打通，且绝不将直修冒充为独立审查交付。

## Skill 体系精简重构与工作流细节

### Skill 收敛对照表

废除全部 4 个 `pending` 专属 Skill，并彻底裁撤不再需要的独立 `/task-schedule` 与 `/task-combine`（排期写边与草稿聚合统一内聚进 `/task-create`）。消费仓公开用户入口从 **13 个精简为 10 个**（核心任务生命周期仅 7 个，另含 2 个内部流程，总计 12 个消费仓 Skill；工厂仓私有 [`issue-handler`](../.agents/skills/issue-handler/SKILL.md) 同步适配四位编号）：

|原 Skill|重构后 Skill|变更性质|核心职责变化|
|---|---|---|---|
|`pending-record`|**`task-draft`**|重命名 + 适配|主会话不停聊，持续接收口述并快速创建/更新/暂搁 `draft` 任务；Bug 项派后台子代理走 `task-bug`|
|`bug-to-pending`|**`task-bug`**|重命名 + 收敛|复现 Bug、定位可验证根因、扫描同类位点、分析测试缺口，落盘 `kind: bug` 的 `draft` 任务（只排查登记，不越权改代码）|
|`pending-to-task` + `task-create` + `task-schedule`|**`task-create`**|**三合一收敛**|唯一 `todo` 正式立项与排期入口：接新需求直建 `todo`，或核实聚合存量 `draft` 原位扩写契约升格 `todo`（过时/重复/被合并项原位 `drop`），**并在同一轮内对照既有 `todo`/`active` 写入 `depends_on` 与 `conflicts_with`、跑通 `task.py plan` 校验后一次提交**|
|`pending-fix`|**`task-fix`**|重命名 + 升级|主仓 `main` 直修低风险 `draft` 任务队列：复现、TDD 修复、跑门禁、经 `finish --direct` 生成 `direct` 回执并单次提交闭环|
|`task-combine`|*(废除)*|**彻底移除**|碎片聚合前移至 `draft` 阶段由 `/task-create` 直接处理；同步移除底层 `merge-todo` 与持久化 `graph_transaction/` 机制|
|`task-preflight`|**`task-preflight`**|增加状态诊断|只读检查 `todo` / `active` 开工门禁；若目标为 `draft` / `parked`，提示先经 `/task-create` 补契约或低风险走 `/task-fix`|
|`task-run`|**`task-run`**|编号与队列过滤|仅接受并执行 `todo`（及恢复 `active`）队列，严禁将 `draft` / `parked` 混入自动或串行 worktree 队列；适配四位 `tNNNN`|
|`task-work`（内部）|**`task-work`**（内部）|旁支登记切换|实施期发现范围外问题或处置 review `遗留` finding 时，在 worktree 内直接新建 `draft` 态 `tNNNN`；关联 `specs` 门禁不变|
|`task-integrate`|**`task-integrate`**|过滤直修项|只列举并合并分支态 `standard` `done` 任务/链尾（主仓 `direct` `done` 已在主干，不列为待合并候选）|
|`repo-cleanup`|**`repo-cleanup`**|引用源切换|`.scratch/` 3 天内有主草稿保护切换为扫描所有非终态任务（`draft / parked / todo / active`）文档中的 `.scratch/` 引用|
|`repo-template-sync`（及 `-core`）|同名保留|扩展内置迁移|单事务执行存量 `pending → task` 并轨、文档结构统一与全仓五类 ID 升四位|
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

### 日常工作流与积压全清路径

1. **随手记与 Bug 排障（`/task-draft`、`/task-bug`）**：
    - `/task-draft` 持续查重并快速落盘 `kind: entry` 轻量 `draft`（或按指令 `park`）；Bug 派后台子代理按 `/task-bug` 深度复现与定位根因落盘 `kind: bug` 的 `draft`。
    - `/task-bug` 专项排障落盘 `draft` 后，向用户汇报根因与影响面，清晰分流：低风险小改走 `/task-fix tNNNN`，高风险复杂项走 `/task-create tNNNN`，暂不处理仅提交草稿。
2. **创建草稿后直接主仓快修（`/task-fix`）**：
    - 显式传入 `tNNNN` 锁定范围，无参取全部 `status == draft`（不含 `parked` / `todo`），一次列出队列确认即授权逐条提交。
    - 逐条复核准入（问题仍在、低风险不改长期契约、根因已明确）→ `.scratch/` 复现与 TDD 修复 → `test_cmd` + 适用 `blackbox_verify` → 格式与清洁度检查 → 关联 spec 更新或记豁免 → `finish --direct` 原子落盘 `done[direct]` + `handoff.json` + 单次提交 `fix: {摘要} (tNNNN)`；超准入项跳过并建议走 `/task-create tNNNN`。
3. **立项、草稿整理与依赖排期合一（`/task-create`）**：
    - 支持口述新需求直建 `todo`，或指定/全捞存量 `draft`：核实现状（过时 `drop: obsolete`、重复 `drop: duplicate`）→ 未分析 Bug 先内部跑 `task-bug` 补根因 → 多条同交付面 `draft` 选主 `tNNNN` 保留原 `## 背景` 并原位扩写 `## 契约区` / `## 上下文区` 晋升 `todo`，被合并 `draft` 原位 `drop: combined` → **对照既有 `todo` / `active` 任务当场用 `task.py edit` 写齐 `depends_on` 与 `conflicts_with`** → 全部通过 `preflight --creation` 与 `task.py plan` 无环校验 → 一次提交收工。
4. **标准重装执行与旁支登记（`/task-preflight` → `/task-run` → `/task-integrate`）**：
    - 执行拓扑、worktree 隔离、三道门禁不变；实施期遇范围外重要问题或 review `遗留` finding，在 worktree 内直接创建新 `draft` 态 `tNNNN`，处置表 `fix_ref` 填该 `tNNNN`，`handoff.json` 记录 `follow_up_tasks` 清单。
5. **批量清空全部积压（`draft` + `todo`）的标准 2~3 步路径**：
    - 因 `draft` 缺少经人确认的范围与 AC，且主仓直修与 worktree 队列存在 Git 基座先后顺序，不设无人值守黑盒清盘 Skill；砍掉 `/task-schedule` 后，全清积压缩短为固定 2~3 步：
        1. *(可选)* `/task-fix`：一口气清掉全部低风险 `draft`（复杂项自动跳过）；
        2. `/task-create`：把剩余 `draft` 整理聚合、补齐契约并当场写好依赖边，人只在此处把一次关并提交；
        3. `/task-run`（或 `task.py goal` 冻结队列 + `/goal` 自治跑完），最后统一 `/task-integrate`。

## 工具链脚本与底层门禁技术原理

### task.py CLI 精简收敛（39 → 20 个正交入口）

原有 `task.py` 32 个子命令与 `pending.py` 7 个子命令合计 39 个入口；合并与清理历史演进冗余后，全仓仅保留 **20 个正交顶级命令**，日常高频与灾难恢复彻底分层：

- **彻底删除（8 个）**：
    - `merge-todo`、`graph-transaction`：随裁撤 `/task-combine` 与图收缩事务整体移除；
    - `purge`：全仓零调用，误建未提交可直接删文件，已提交直接 `drop`；
    - `start`：已被一步到位的 `run-begin` 取代，保留内部函数、移除易造半途残态的 CLI 入口；
    - `ps`：全仓零调用，能力已被 `list` / `view` / `recovery` 覆盖；
    - `cleanup-worktree`、`attempt terminal`、`attempt report`：已被重入安全的 `run-close` 幂等收敛，不再单独暴露底层碎片。
- **合并或折叠（9 个）**：
    - `effective-status` → **并入 `list`**：`list` 默认直接输出真实有效状态（worktree → branch → main）与来源（`--ref` 读分支快照），消除误读主干过期状态；
    - `integrate-chain` → **并入 `integrate`**：按 Git ancestry 自动识别单体或线性链尾；
    - `goal-check` → **并入 `goal --check`**；
    - `review-upgrade`、`limits` → **并入 `edit`**：受控改写 front matter（`edit --review-level full --reason ...` / `edit --review-limit N --verify-limit N --reason ...`），在 `active` 态保持完全相同的单调递增与 `--reason` 校验；
    - `specs list` → 扁平为 `specs [--all] [--json]`；
    - 直修收尾复用 `finish --direct`；
    - `finish-unwind`、`finish-txn-clear`、`ledger`、`attempt reserve/claim`（合为 `resume`）→ **全部折叠进 `recovery` 命名空间**，避免日常与恢复原语混排导致误绕过主路径。
- **精简后的 20 个顶级命令**：
    1. **生命周期（7 个）**：`add`（支持 `--draft --kind entry|bug`）、`edit`（含执行期单调升级与轮次上限调增）、`promote`（`draft → todo` 原位扩写契约并校验）、`park`、`revive`、`drop`（支持 `--resolution`）、`rewind`（差异化恢复 `draft | todo`）；
    2. **执行、门禁与合并（6 个）**：`preflight`、`run-begin`、`review-status`、`finish`（支持 `--direct` 主仓直修）、`run-close`、`integrate`（自动识别单体/链尾）；
    3. **只读查询、规划与看板（6 个）**：`list`（默认有效状态）、`show`、`plan`、`view`、`goal`（含 `--check`）、`specs`；
    4. **灾难恢复命名空间（1 个）**：`recovery`（`inspect` / `resume` / `unwind` / `txn-clear` / `ledger-import` / `ledger-tail`）。

### 核心底层机制

1. **脚本版图大幅瘦身**：
    - **彻底删除** [`pending.py`](../repo/.repo_template/scripts/pending.py) 与 [`graph.py`](../repo/.repo_template/scripts/repo_task/graph.py)（及 `$GIT_COMMON_DIR/repo_template/graph_transaction/` 状态目录）；原待办维护能力全部内聚进 `task.py`（`repo_task/`）。
    - [`spikes.py`](../repo/.repo_template/scripts/spikes.py) 与 [`findings.py`](../repo/.repo_template/scripts/findings.py) 同步切换四位编号与 `0000` 占位校验。
    - [`skill_registry.py`](../repo/.repo_template/scripts/skill_registry.py) 与 `link-skills` 同步更新 `usage.md` 调用表、软链与 `.opencode/commands/`（自动清理已下线的 `pending-*`、`bug-to-pending`、`task-schedule`、`task-combine` 托管命令）。
2. **调度图与 Goal 队列硬隔离原理**：
    - [`scheduling.py`](../repo/.repo_template/scripts/repo_task/scheduling.py)、[`plan.py`](../repo/.repo_template/scripts/repo_task/plan.py)、[`goal.py`](../repo/.repo_template/scripts/repo_task/goal.py) 严格区分未排期池（`draft / parked`）、调度活跃池（`todo / active`）与终态池（`done / dropped`）。
    - `draft` / `parked` 禁止声明 `depends_on` / `conflicts_with`；任何 `todo` / `active` 引用了 `draft`、`parked` 或 `dropped` 时立即报 `invalid_graph` 阻断。
3. **Worktree 核心资产锁与 Review 指纹的草稿白名单原理**：
    - [`monitoring.py`](../repo/.repo_template/scripts/repo_task/monitoring.py) 维持严禁修改、删除或模式变更任何存量非 owner 任务目录的铁律，仅开一条精确单向白名单：**允许 worktree 纯新增（基线 `diff_anchor` 中不存在）、仅含普通文件 `task.md` + `progress.md`（无 `handoff.json` / `review_*.md`）且 `status == "draft"` 的新 `tNNNN` 目录**（单任务与链式 `integrate` 共用同一白名单）。
    - Review 范围指纹同步将上述纯新增的非 owner `draft` 目录排除在 `review_scope` 哈希外，保证 review PASS 后补记 `遗留` follow-up `draft` 不使已通过指纹失效。
4. **草稿引用保护与只读看板联动**：
    - [`repo_cleanup.py`](../repo/.repo_template/scripts/repo_cleanup.py) 改为扫描主仓及活跃 worktree 中所有非终态任务（`draft / parked / todo / active`）文档的 `.scratch/` 引用，维持 3 天内有主草稿保护。
    - 只读看板（[`view_server.py`](../repo/.repo_template/scripts/repo_task/view_server.py) 与 `view_static/`）新增可折叠的 `draft`（草稿箱）与 `parked`（暂搁箱）视图，并在 `done` 卡片区分展示 `standard`（待合入/已合入）与 `direct`（主仓直修）。

## 存量消费仓单事务同步迁移原理

存量消费仓运行 `repo_sync.py apply` 升级时，在**单个 `FileTransaction` 持久备份事务与全局 ID 锁**内一次性完成结构统一、数据并轨与编号升四位，运行期不留双轨兼容：

### 迁移前置预检

- 主仓工作区与暂存区干净、无登记活跃 worktree、无已完成未 `integrate` 的旧任务分支、无未结束的旧同步事务或旧 `graph_transaction/`（存在未结束图事务须先在旧版恢复后升级；已结束的旧 `graph_transaction/` 随本轮迁移清理）。

### 存量两类文档的无损统一转换规则

1. **存量 `docs/tasks/tNNN_{slug}/` 转换（原号补零升四位）**：
    - **目录名**：`tNNN_{slug}` → `t0NNN_{slug}`（数值 1:1 对齐；超 `9999` 阻断）。
    - **`task.md`**：既有三段式结构天然符合完整契约形态，保留全部正文，仅将 `AC-NNN` 规范化为 `AC-0NNN`，更新仓内精确路径与编号引用。
    - **`progress.md`**：`tid` 与 `depends_on` / `conflicts_with` 升四位；补写 `kind: "entry"`；`status == "done"` 写 `delivery_mode: "standard"`、其余写 `""`；`status == "dropped"` 写 `resolution`（识别合并历史写 `combined`，否则写 `rejected`）、其余写 `""`；处置表内 `tNNN_{axis}_fNNN` 升为四位 `t0NNN_{axis}_f0NNN`，可确定映射的旧 `pNNN` 引用替换为迁入后的新四位 `tNNNN`。
    - **`review_*.md`**：编号规范化为四位（历史 `done` 报告保持只读，不重算历史指纹）。
    - **`handoff.json`**（历史 `done`）：`tid` 及列表字段升四位（原 `pending` 列表更名并映射为 `follow_up_tasks` 四位 `tNNNN`），补写 `delivery_mode: "standard"`，并写入下方所述的历史实现锚点。
2. **存量 `docs/pending/pNNN_{slug}.md`（及历史旧目录/旧单文件总账）拆入统一双文件**：
    - **编号与目录**：排在全仓最大已占 `tid` 之后按原 `pNNN` 升序分配新四位 `tNNNN`，生成 `docs/tasks/tNNNN_{slug}/{task.md, progress.md}`，验证验收通过后整目录删除 `docs/pending/`。
    - **自动判别 `kind`**：原正文含 `- 现象：` 与 `- 根因：` 判定为 `kind: "bug"`，其余判定为 `kind: "entry"`。
    - **拆入 `task.md`（草稿形态 `# Task spec` + `## 背景`）**：
        - 提取 H1 `# pNNN {title}` 中的 `{title}` 写入 `progress.md` front matter `title`。
        - 剥离原脚本维护的状态过程行（`- 处理：`、`- 暂搁：`、`- 闭环：`、`- 状态纠正：`、`- 引用变更：`）。
        - 其余全部原始业务正文（来源/内容、或现象/影响/根因/测试缺口/线索，及所有人工补充段落）**原样无损放入 `# Task spec` → `## 背景` 下**，末尾附 `- 迁移来源：原 pNNN`。
    - **拆入 `progress.md`（状态 + 过程历史）**：
        - 保留原 `created_at` 与 `created_at_source`，写入新 `tid`、`slug`、`title`、`kind`。
        - 状态与字段精确映射：
            - 原 `todo` → `status: "draft"`，`delivery_mode: ""`，`resolution: ""`，`note: ""`；
            - 原 `parked` → `status: "parked"`，`delivery_mode: ""`，`resolution: ""`，`note: <原 reason>`；
            - 原 `closed (resolved)` → `status: "done"`，`delivery_mode: "direct"`，`resolution: ""`，`note: <原 reason 与原 fix_ref>`；同时生成 `handoff.json`（`delivery_mode: "direct"`，历史实现锚点指向迁移前主干 HEAD 基线），并将原闭环说明填入 `## 收尾报告`；
            - 原 `closed (obsolete | duplicate)` → `status: "dropped"`，`delivery_mode: ""`，`resolution: <原值>`，`note: <原 reason>`；
            - 原 `closed (transferred)` → `status: "dropped"`，`delivery_mode: ""`，`resolution: "combined"`，`note` 自动记录已转交至升四位后的目标 `tNNNN` 及原 `reason`。
        - 剥离出来的全部原状态过程行按原时间顺序无损写入 `## 实施笔记`。
3. **其余实体、规格清单与本机控制面同步升版**：
    - `docs/spikes/sNNN_{slug}/` → `s0NNN_{slug}/`，`docs/findings/dNNN_{slug}.md` → `d0NNN_{slug}.md`（若同时命中历史重复号，先消重再升四位）。
    - `docs/specs/*.md` front matter 的 `tasks` 清单全部升为四位 `tNNNN`；文档内可精确解析的旧路径引用统一改写；无法自动替换的裸编号与核心资产引用在迁移报告中列出明细供复核。
    - `$GIT_COMMON_DIR/repo_template/` 下的 `ledger.jsonl`、`tasks_audit.log`、`goal_queue.json`、`statusline_workdir.jsonl` 在同一事务备份下同步将内部 `tNNN` 升为 `t0NNN`。
    - 自动清理已下线的 `pending-*`、`bug-to-pending`、`task-schedule`、`task-combine` 软链与 `.opencode/commands/` 托管命令。

### 历史 `done` 回执血缘保持原理（防断链关键机制）

迁移升版存量 `done` 任务的 `handoff.json` 为四位 `tid` 后，文件字节变化会产生新的 blob OID（新 blob 出现在本次同步提交中，而非原实现 commit 中）：

- **解决原理**：迁移器在改写历史 `done` 的 `handoff.json` 之前，先在当前 Git 历史中按旧 blob OID 与 `base_sha` 解析出当年唯一实现 commit SHA（旧归档迁入或原 `pending` 直修迁入无分支回执的，锚定为迁移前主干 HEAD 基线），写入升版后 `handoff.json` 的不可变字段 `legacy_impl_sha`。
- 运行期依赖血缘核验对新任务继续按「当前 `handoff.json` blob + `base_sha`」核验；对含 `legacy_impl_sha` 的历史已集成任务，直接验证该锚点 commit 是否为新任务实际 `base` 的 Git 祖先。既实现全仓 **100% 纯四位 ID 零残留**，又保证跨代 `depends_on` 血缘校验 **100% 严密不断裂**。

## 文档与测试改造全景清单

1. **消费仓分发规范与模板文档**：
    - [`repo/AGENTS.md`](../repo/AGENTS.md) 与 [`repo/README.md`](../repo/README.md)：移除 `docs/pending/` 与 `pending.py`，更新六态写权、四位编号、精简后的最短工作路径。
    - [`usage.md`](../repo/.repo_template/docs/usage.md)、[`architecture.md`](../repo/.repo_template/docs/architecture.md)、[`recovery.md`](../repo/.repo_template/docs/recovery.md)、[`sync.md`](../repo/.repo_template/docs/sync.md)：更新三实体模型（`entity_schema.json` 升至 `version: 3`）、六态与双阶段文档规范、双通道交付回执、10 公开 / 2 内部 Skill 注册表、移除 `graph-transaction` 说明、新增四位升版与 `pending → task` 并轨迁移规程。
    - 模板与 Prompt：[`task_template/task.md`](../repo/.repo_template/docs/task_template/task.md)（`AC-0000` 占位）及新增轻量草稿模板、`progress.md`（`t0000` / `t0000_code_f0000` 占位、`kind` / `delivery_mode` / `resolution` 字段）、[`spike_report_template.md`](../repo/.repo_template/docs/spike_report_template.md)（`s0000` / `d0000` / `t0000`）、[`review_prompts/`](../repo/.repo_template/docs/review_prompts)（四位 `AC-NNNN` 与 `{tid}_{axis}_fNNNN`、指纹排除纯新增草稿、遗留项指向 `tNNNN`）。
2. **工厂仓文档与全量测试套件**：
    - 工厂根 [`AGENTS.md`](../AGENTS.md)、[`decision_log.md`](decision_log.md) 及工厂私有 [`issue-handler`](../.agents/skills/issue-handler/SKILL.md)。
    - **契约测试（`repo/.repo_template/tests/`）**：移除 `test_pending.py`、`merge-todo` / `graph-transaction` 以及废弃的 `purge` / `ps` / 旧低层原语专项测试；将其有效状态流转、暂搁/复活、直修闭环与 `.scratch/` 保护断言并入 Task 契约测试集；全量更新四位 ID、`0000` 占位拦截、`entity_schema` v3、双阶段 `task.md` 校验、20 个顶级 CLI 入口契约与 Skill 注册表测试。
    - **工厂集成测试（`factory_tests/`）**：全量夹具切换为四位编号；新增「存量 `tNNN` + 存量 `pNNN`（含 `entry`/`bug` 与全状态）+ `sNNN` + `dNNN` + `handoff` 血缘 + 本机状态单事务无损迁入统一双文件结构与回滚」集成测试、「Worktree 实施期新建 `draft` 旁支任务不破坏核心资产锁与 review 指纹」集成测试、「`draft` 直修快车道与下游 `depends_on` 血缘联通」集成测试。
