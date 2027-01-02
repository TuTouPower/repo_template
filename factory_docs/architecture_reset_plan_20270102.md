# 仓库模板架构重置计划

状态：`In Progress`

计划日期：`2027-01-02T10:32:05+08:00`

基线：`812ffe6`（`2026-12-31`，今日改动前的 `main`）

适用范围：工厂仓根、`repo/` 产物、`factory_tests/`、`factory_docs/`

本文记录架构重置计划的执行范围、实际落地情况与验证证据。计划状态只能由用户明确确认后变更；当前为 `In Progress`（阶段 1–7 与独立审阅修复已执行，待用户确认后改为 `Verified`）。

## 1. 重置结论

今日上午基于首版重构计划产生的 13 个提交已全部从 `main` 放弃，原始提交保存在备份标签 `archive/refactor-attempt-20270102`。首版计划归档于 [`archive/refactor_plan_20270102.md`](archive/refactor_plan_20270102.md)。

重置原因：

1. 首版计划先执行行数拆分，后考虑领域边界，导致 `exec` 加载片段、star import 门面和循环依赖。
2. 拆分丢失 `integration` 等模块的下划线符号，造成全量测试 `8 failed, 1482 passed`；后续提交通过修改旧测试预期掩盖失败。
3. review severity gate 没有读取处置状态、只识别单一标题格式，仍可误判和绕过。
4. 既有工作区改动被混入重构提交，历史证据删除和行为变更越过审批点，计划状态由模型自行改变。
5. 同步迁移行为、错误提示与现行文档不一致，破坏性变更没有可恢复的备份与回退验证。
6. 行数检查脚本没有接入任何门禁，指标本身成为目的，没有形成持续约束。

本计划不再以修补上述提交为目标，而是从基线重新设计领域模型、模块边界、质量门禁和执行顺序。

## 2. 设计原则

- **架构先行**：先确定领域模型、模块职责、公共接口和依赖方向，再迁移代码；行数只作为架构完成后的回归约束。
- **单一事实源**：同一规则只在领域层或唯一权威文档定义一次；CLI、测试、prompt、文档只引用该定义。
- **显式依赖**：所有模块显式导入公共接口，模块可独立导入；禁止循环依赖、star import、`exec` 加载片段和运行期动态查找门面模块。
- **零兼容性负担**：内部旧模块、旧导出、旧门面、旧测试内部引用直接删除，所有调用方一次迁移；对外产品行为变更必须记录裁决并更新文档与测试。
- **测试面向行为**：测试验证 CLI、服务接口、文件与 Git 可观察结果；禁止 monkeypatch 跨模块私有符号或为旧私有导出保留生产兼容层。
- **数据安全**：破坏性迁移与删除前定义备份、恢复验证、回退路径和零写入失败语义。
- **可验证执行**：每个阶段独立通过全量门禁后再进入下一阶段；提交保持单一目的，不混入既有改动。
- **机械约束优先**：能用测试、静态检查、事务和 Git 隔离强制执行的规则，不依赖自然语言自觉。

## 3. 已放弃提交

|提交|内容|放弃原因|后续处理|
|---|---|---|---|
|`ea30e5d`|允许 `task-analyze` 直接新建 `todo`|不在首版计划范围，新增裸 `python3` 命令与整句文档断言|若仍需该需求，作为独立产品变更重新评审|
|`60f02e7`|同步迁移重构、删除历史文件、写入首版计划|混入既有改动、未经审批删除、移除旧 state 迁移且文档不匹配|同步与迁移在阶段 3 重新设计；文件删除在阶段 6 独立处理|
|`9998d54`|删除 `repo-cleanup` 公开 skill|未完成脚本内部化与独立调用说明|已批准的去留需求在阶段 6 统一实施|
|`cf60e23`|增加 review severity gate|忽略处置状态与表格格式，旧测试失败|阶段 2 以领域模型重做|
|`efcce4b`|拆分 review status 测试并修改旧预期|修改旧测试适配实现，掩盖行为变化|测试在阶段 2、4 按行为边界重建|
|`4f4f611`|注册 review severity 契约测试|依赖上述缺陷实现|随阶段 2 重建|
|`5d52127`|新增行数检查脚本|未接入门禁，驱动了规避式拆分|阶段 1 设计，阶段 7 作为架构完成后的护栏接入|
|`bbb1bff`|计划状态改为 `In Progress`|自行越过审批状态，README 与计划不一致|由本计划与 `decision_log.md` 取代|
|`cabc778`|拆分 ledger 测试|属于行数拆分批次，依赖被放弃的测试结构|阶段 4 随模块边界迁移整理|
|`a8d754b`|拆分 monitoring|star import 丢失下划线符号并造成导入顺序污染|阶段 4 按职责迁移|
|`763751a`|拆分 store|产生循环导入并丢失模块常量|阶段 4 按职责迁移|
|`802d858`|拆分 integration|丢失 42 个下划线符号，直接导致 8 个测试失败|阶段 4 按职责迁移|
|`b7e42c1`|拆分 lifecycle 并修复前序拆分|使用 `exec` 加载片段，并夹带前序模块修复|阶段 4 按职责迁移|

`archive/refactor-attempt-20270102` 仅用于追溯与必要取证，不得作为实现基础、cherry-pick 来源或兼容依据。

## 4. 目标架构

### 4.1 分层与依赖方向

```text
CLI adapters
    ↓
Application services
    ↓
Domain model and pure transitions
    ↓
Persistence adapters
    ↓
Git / filesystem / process
```

依赖只允许指向内层：

- `repo_domain` 不读取当前目录、不运行 Git、不访问环境变量、不打印。
- `repo_persistence` 实现 Markdown、ledger、事务快照、路径身份和 Git 子进程，领域层不依赖具体存储格式。
- `repo_services` 编排领域规则与持久化，每个服务拥有清晰的事务边界。
- CLI 只做参数解析、调用服务、输出和退出码，不包含文档解析、状态迁移或 Git 细节。

### 4.2 目标模块

最终包名和文件清单在阶段 1 架构评审中冻结；初始候选如下，只保留有真实职责的模块，不为分层创建空壳。

```text
repo/.repo_template/scripts/
├── task.py, repo_sync.py, repo_cleanup.py, findings.py, spikes.py   # CLI adapters
├── repo_domain/
│   ├── task.py        # Task 模型、六态状态机、合法转移
│   ├── review.py      # Finding、Severity、Disposition、Round、AC、Verdict
│   ├── graph.py       # 依赖、冲突、拓扑与链分组
│   ├── entity.py      # task、spike、finding 的身份与 schema
│   └── errors.py      # 领域错误分类
├── repo_persistence/
│   ├── context.py     # RepoContext、仓库身份与路径派生
│   ├── markdown.py    # front matter、章节、原子写入
│   ├── git_runner.py  # 唯一 Git 子进程入口
│   ├── task_store.py  # task 文档读取、保存、有效状态发现
│   ├── ledger_store.py
│   ├── transaction_store.py
│   └── locks.py
└── repo_services/
    ├── task_service.py
    ├── execution_service.py
    ├── review_service.py
    ├── integration_service.py
    ├── sync_service.py
    └── cleanup_service.py
```

现有 `repo_task/`、`template_sync/` 及单文件脚本作为迁移来源；阶段 4–5 迁移完成后删除旧模块和旧导出，不保留兼容门面。

### 4.3 阶段 1 冻结映射

|现行模块|目标归属|
|---|---|
|`repo_task/context.py`|`repo_persistence/context.py`；纯错误与任务状态常量进入 `repo_domain/{errors,task}.py`|
|`repo_task/entity_schema.py`|`repo_domain/entity.py`|
|`repo_task/documents.py`|`repo_persistence/markdown.py`|
|`repo_task/git_ops.py`|`repo_persistence/git_runner.py`|
|`repo_task/locks.py`|`repo_persistence/locks.py`|
|`repo_task/ledger.py`|`repo_persistence/ledger_store.py`|
|`repo_task/file_transaction.py`|`repo_persistence/transaction_store.py`|
|`repo_task/store.py`|`repo_persistence/task_store.py`、`repo_persistence/task_location.py`|
|`repo_task/validation.py`|`repo_persistence/policy.py`|
|`repo_task/review.py`|`repo_domain/review.py`、`repo_persistence/review_document.py`|
|`repo_task/handoff.py`|`repo_domain/handoff.py`|
|`repo_task/scheduling.py`|纯图算法进入 `repo_domain/graph.py`，调度服务进入 `repo_services/scheduling.py`|
|`repo_task/review_status.py`|`repo_services/review_service.py`|
|`repo_task/lifecycle.py`|`repo_services/{task_service,preflight_service,execution_service,task_state_service,task_query_service,rebase_service}.py`|
|`repo_task/integration.py`|`repo_services/integration/{start,verify,merge}.py`|
|`repo_task/monitoring.py`|`repo_services/monitoring/{artifact_checks,review_scope,governance,integrate_ready}.py`|
|`repo_task/{attempts,commit_txn,control,finalization,plan,recovery,specs,spikes,statusline,worktrees}.py`|各同名服务模块移入 `repo_services/`|
|`repo_task/cli.py`|`repo_cli/task_cli.py`|
|`template_sync/`|`repo_services/sync/`（子模块按职责保留并显式导入）|
|`scripts/repo_cleanup.py`|业务逻辑进入 `repo_services/cleanup_service.py`，脚本保留为薄 CLI|
|其余根脚本|保留为 CLI/工具适配器，依赖倒置到上述包|

目标包必须满足：独立导入、无循环依赖、无 star import、无 `exec` 加载；分层导入方向由 `test_architecture.py` 强制。

### 4.4 硬性模块规则

1. 每个模块必须可独立导入。
2. 禁止 `from ... import *`、`exec(compile(...), globals())`、运行期为兼容私有符号动态导入门面模块。
3. 禁止循环依赖；由自动化测试或静态检查验证导入图。
4. 模块公共接口必须显式；跨模块只能 import 公共接口，测试不得依赖其他模块的私有函数。
5. Git 调用、front matter 解析、事务快照、锁路径和仓库身份解析各自只有一个实现。
6. 单文件 1000 行限制在目标模块边界稳定后作为回归护栏接入；不得为了行数拆分模块。

## 5. 关键领域方案

### 5.1 Review 证据与评估

- 定义唯一规范化的 review 报告结构，包含轮次、finding、严重度、位置/证据、AC 复验、scope 指纹和 verdict。
- prompt 模板、解析器和测试共用同一结构约束；不允许标题、表格、加粗修饰等多套兼容格式并存。旧格式按零兼容原则淘汰；如消费仓活跃任务仍有旧报告，迁移或切换点需单独审批并在文档说明。
- 定义纯领域模型 `ReviewState`，输入为解析后的报告轮次与 `progress.md` 处置记录，输出 overall、各报告 verdict、scope、AC 状态、blocking findings 与 next_action。
- 统一规则：
    - finding 有效处置状态取最后一轮处置记录；
    - `已修` 与 `撤回` 不再阻断；
    - 未解决（`遗留`）的 `critical` / `important` 必然导致 FAIL，不能由 `verdict: PASS` 覆盖；
    - 缺处置、格式非法、AC 缺项或 scope 不匹配按 INCOMPLETE 返回明确 next_action；
    - `minor` 不阻断 PASS。
- `review-status`、`finish`、worktree 检查、handoff 与集成前校验全部调用同一评估器。
- 测试使用领域状态矩阵覆盖：标题/表格不再并存，轮次继承与隐藏、撤回、已修、遗留、空处置、AC VOID、scope stale、占位 ID 等。

### 5.2 Sync 计划、迁移与状态数据安全

- `status`、`plan`、`apply` 共用同一个只读 `SyncPlan` 构建器，包含迁移项、写入根、状态根、预览和全部数据阻断项；`apply` 在任何阻断下保持零写入。
- 迁移声明显式描述：预览 findings、阻断检查、执行动作、事务影响根、状态文件根和回退语义，不使用动态函数表或运行时反射。
- `AGENTS.md` 分区标记、未知 skill 目录、软链、实体 schema、spec 与 review 目录校验全部进入同一预检模型。
- 旧布局 `sync_state.json` 的处理在阶段 3 明确选择并验证：
    - 默认提供事务内迁移，迁移前备份可恢复，失败完整回滚；
    - 若决定移除迁移能力，必须经用户批准，并提供可执行人工导出步骤与文档，不允许静默阻断或删除。
- `sync.md`、错误提示与实现同步修改；涉及迁移步骤的错误提示必须指向存在的章节，并由文档结构测试覆盖。

### 5.3 Task、集成与清理

- Task 状态机、合法转移和调度图规则在领域层实现纯函数；服务层负责锁、文件写入、Git 与事务。
- `finish`、`rewind`、`run-begin/run-close`、`integrate` 每个写入口保持独立事务边界和失败回滚测试。
- Monitoring 的 review scope、脏路径分类、证据摘要和核心资产校验按领域拆入服务与持久化接口，不直接访问全局模块状态。
- Cleanup 的公开入口去留在阶段 6 按已批准产品决定处理；若保留脚本，必须转为内部工具并补充独立调用、确认凭证与数据保护说明。

## 6. 测试与门禁策略

### 6.1 测试边界

- 以 CLI、服务接口、临时 Git 仓库、文件结果、持久化状态和事务回滚作为测试边界。
- 禁止跨模块 monkeypatch 私有函数；需要控制时间、环境或外部进程时，在服务入口显式注入。
- 删除只验证完整中文句子的文档测试；文档测试只验证结构化标记、章节锚点、命令参数和 schema 一致性。
- 每个行为修复先写失败回归测试，再实现；禁止通过修改旧测试预期适配实现。行为契约变化必须有裁决记录和同步测试更新。

### 6.2 机械检查

- 全量测试：现有工厂命令，阶段提交前必须全绿。
- Markdown 格式与断链检查。
- CLI `--help` 快速检查。
- 模块导入检查：逐模块独立导入成功；禁止循环依赖、star import、`exec` 片段和门面模块动态回导。
- 行数检查：目标架构落地后作为 1000 行护栏接入提交前检查与全量门禁，覆盖受管源码、测试、无后缀脚本，排除虚拟环境、缓存、生成产物和 lock 文件。
- 模板导出 smoke test、`repo_sync` 失败路径、review 状态矩阵、cleanup plan-token 防重放测试。
- 提交前自动化必须覆盖上述全部门禁；任何门禁失败停止当前阶段并保留现场。

## 7. 分阶段执行计划

### 阶段 0：基线隔离与失败资产封存

本次用户授权下已执行：

1. 创建备份标签 `archive/refactor-attempt-20270102` 指向被放弃提交。
2. `main` 重置到 `812ffe6`，工作区保持干净。
3. 首版计划归档至 `factory_docs/archive/refactor_plan_20270102.md`。
4. 更新 `factory_docs/README.md` 与 `factory_docs/decision_log.md`，记录废弃与后续计划。

验收：重置操作将 `main` 回退到 `812ffe6` 后，归档与计划文档以独立提交保存且不包含代码改动；基线全量门禁实测 `1485 passed`（`388.73s`）。

### 阶段 1：架构基线与模块契约

工作：

1. 扫描现有模块依赖、调用点、CLI 入口和测试边界，产出职责归属表。
2. 冻结目标包、模块清单、公共接口、错误模型、事务边界和导入方向；将决策写入本计划或 `decision_log.md`。
3. 建立架构检查测试骨架：独立导入、禁止循环依赖、禁止 star import 与 `exec` 加载。
4. 确认基线全量门禁命令和耗时；建立阶段提交前检查清单。

验收：架构设计获用户确认；每个现行模块都有目标归属；`test_architecture.py` 已建立并通过基线检查（无 star import、无 `exec`、目标层导入方向与循环依赖检查）。

### 阶段 2：Review 领域模型与门禁修复

工作：

1. 在 `repo_domain` 建立 review 模型与纯评估器；在持久化层建立唯一规范解析器。
2. 迁移 `review-status`、`finish`、worktree 检查、handoff 和集成校验到统一评估器。
3. 更新 prompt 模板与示例，使输出结构唯一且可被解析器回环验证。
4. 删除旧正则路径和双格式兼容；建立 review 状态矩阵测试。
5. 更新 `usage.md`、`architecture.md`、prompt 共享规则中受影响的现行说明。

验收：未解决 critical/important 无法以 PASS 通过；撤回与已修不再阻断；表格/多轮/缺处置/AC/scope 场景全部由状态矩阵覆盖；全量门禁通过。

### 阶段 3：Sync 预检、迁移与恢复重做

工作：

1. 建立统一 `SyncPlan` 与迁移声明模型；`status`、`plan`、`apply` 共用判定与影响范围。
2. 收拢 `AGENTS.md` 标记、未知 skill、实体与 review 校验，补齐缺失标记与重复标记测试。
3. 重做旧布局 state 迁移/保留策略，验证备份可恢复、失败回滚与零写入阻断。
4. 修正 `sync.md`、`recovery.md` 与错误提示；增加错误提示所引用章节存在的结构检查。
5. 删除重复迁移逻辑与不再使用的运行时兼容路径。

验收：预检阻断在 `status/plan/apply` 一致；迁移失败可完整恢复；文档与实现一致；同步失败路径测试与全量门禁通过。

### 阶段 4：Task 核心按职责迁移

按子阶段提交，每次只迁移一个边界并保持全量门禁绿色：

1. **基础设施**：`RepoContext`、`MarkdownStore`、`GitRunner`、`LedgerStore`、`FileTransaction`、锁和路径身份；统一重复实现。
2. **Task 领域与生命周期服务**：六态状态机、创建/编辑/晋升/暂搁/复活/淘汰/回退/收尾/查询与 preflight；CLI 改为薄适配。
3. **Review、Monitoring 与集成服务**：review scope、证据摘要、脏路径分类、核心资产校验、merge/verify/continue/cleanup。
4. **Sync 与 Cleanup 服务**：模板同步、迁移编排、cleanup 扫描与确认凭证，复用共享持久化接口。

约束：

- 先定义公共接口和回归测试，再迁移实现。
- 不按行数切文件；每个模块按职责可独立导入。
- 不保留旧模块门面、旧私有导出或动态反向导入。
- 每次迁移直接更新调用方与测试，禁止修改旧测试预期来掩盖行为差异。

验收：目标模块职责清晰、无循环依赖与动态加载；旧模块删除后全量测试、CLI smoke test、模板导出与关键场景全部通过。

### 阶段 5：死代码与兼容层清理

工作：

1. 对死代码候选执行静态引用、动态导入、CLI 入口、字符串反射和外部脚本扫描。
2. 删除无调用点符号、重复实现与无独立职责兼容层；每个领域独立提交并附证据。
3. 删除旧 `repo_task/`、`template_sync/` 模块中已被服务替换的实现与导出。

验收：每个删除项有调用点扫描与测试证据；全量门禁通过；无遗留兼容导出。

### 阶段 6：文档、测试与历史资产清理

工作：

1. 文档按当前、过时、未来三种状态重新标注；删除依赖整句中文的测试。
2. 处理 `repo-cleanup` 公开入口去留与内部工具说明。
3. 历史文件删除前执行反向引用扫描，确认不承担裁决、审计或追溯价值，删除动作独立提交并经审批。
4. 更新 `factory_docs/README.md`、`decision_log.md` 与相关导航，保持单一权威。

验收：现行文档与实现一致；断链检查通过；保留的历史证据有明确状态与 successor；全量门禁通过。

### 阶段 7：质量门禁固化与最终验证

工作：

1. 将模块导入检查、行数护栏、全量测试、格式、帮助、断链与关键场景检查接入提交前自动化。
2. 运行完整验收矩阵：工厂全量测试、契约测试、模板导出、同步迁移失败回滚、review 状态矩阵、cleanup 防重放、CLI 帮助。
3. 更新本计划状态与 `decision_log.md` 最终裁决，记录实测结果。

验收：所有完成定义满足；计划状态由用户确认后改为 `Implemented` / `Verified`。

## 8. 提交、审批与状态纪律

1. 每个阶段或子阶段独立提交，提交前工作区只包含本阶段改动，全量门禁必须通过。
2. 既有未提交改动不得覆盖、暂存、格式化或混入提交；需要改动的既有内容先由用户确认归属。
3. 以下动作必须先取得用户明确批准并记录到 `decision_log.md`：
    - 冻结目标架构与模块清单；
    - 改变外部 CLI、报告格式、状态迁移或移除既有能力；
    - 删除历史证据、公开 skill 或用户可见入口；
    - 任何不可逆数据操作。
4. 计划状态只能由用户确认后修改；模型不得自行把 `Proposed` 改为 `In Progress`，也不得在审批前执行审批点后的动作。
5. 每个阶段结束时更新本计划的实现状态与实际验证证据，不保留与现状矛盾的 README 或计划描述。

## 9. 数据安全与回滚

- 放弃提交保存在 `archive/refactor-attempt-20270102` 标签，必要时只读取证，不作为回滚后继续开发的基础。
- 架构迁移按阶段提交，失败时以新阶段提交为单位撤回；不重写或覆盖用户工作区改动。
- Sync 迁移、事务清理和 destructive cleanup 必须使用文件事务快照，验证备份可恢复并在失败时完整回滚。
- 历史文件删除仅通过 Git 历史保留，不手工永久删除唯一副本。
- 任何数据迁移变更必须先有失败回滚回归测试再启用。

## 10. 全量验收门禁

```bash
uv run --project repo/.repo_template/tooling --locked --group dev pytest \
  repo/.repo_template/tests factory_tests -q -n 4 -p no:cacheprovider \
  --basetemp "$TMPDIR/repo_template_basetemp"

uv run --project repo/.repo_template/tooling --locked python \
  repo/.repo_template/scripts/md_format.py --root . --all --check

uv run --project repo/.repo_template/tooling --locked python \
  repo/.repo_template/scripts/task.py --help

git diff --check
```

额外检查：

- 模块独立导入与依赖方向检查。
- 行数护栏检查（`code_line_limit`，覆盖源码、测试与无后缀 hook）。
- Markdown 相对链接扫描（`link_check`）。
- 模板导出 smoke test。
- `repo_sync status` / `plan` / `apply` 失败路径与数据回滚验证。
- `task.py review-status` 状态矩阵回归。
- `repo_cleanup scan` / `apply` plan-token 防重放。

## 11. 完成定义

- 目标分层与模块边界落地，旧模块、旧门面和兼容导出删除。
- 所有模块可独立导入，无循环依赖、star import、`exec` 片段或运行期动态门面回导。
- Review 规则由唯一领域模型和评估器实现，所有入口共用；blocking finding 无法伪装 PASS，撤回与已修处理正确。
- Sync 预检、计划、执行使用同一判定，数据阻断零写入，迁移备份可恢复并验证回滚。
- 文档、prompt、错误提示与实现一致，文档测试不依赖整句自然语言。
- 死代码清理与历史文件删除有扫描证据、审批记录与独立提交。
- 全量测试、格式、CLI、断链、模板导出、关键场景与架构检查全部通过。
- 行数护栏在架构完成后持续生效；所有阶段提交独立可验证，工作区无未记录混入改动。

## 12. 执行记录（2027-01-02）

已执行并独立验证：

1. **阶段 0**：归档旧计划、放弃 13 个提交并保留备份标签；基线全量测试实测 `1485 passed`。
2. **阶段 1**：冻结模块映射，新增 `test_architecture.py`：禁止 star import、`exec`/`eval`/`builtins.exec`/`importlib.import_module` 动态加载与循环依赖，限制分层导入方向；后续补齐相对导入解析、`from . import`、旧包全层检查与根脚本反向导入检查，并抽出可复用 `architecture_guard`。
3. **阶段 2**：建立 `repo_domain.review` 纯领域模型、`repo_persistence.review_document` 唯一规范解析器与 `repo_services.review_service`；`review-status` 统一评估；severity gate 按处置表最终状态判定（`已修`/`撤回` 不阻断，未解决 `遗留` critical/important 强制 FAIL）；解析器严格 fail-closed：仅接受 `## Findings` 下规范标题与唯一严重度行，拒绝表格/错轴/错层级/重复 ID；`finish`/`integrate` 透出 `review_format`、`review_format_detail`、`blocking_findings` 诊断；旧 `repo_task/review.py` 与 `review_status.py` 删除。
4. **阶段 3**：同步 `build_sync_plan` 统一 `status/plan/apply`；AGENTS 两区标记、重复/尾部/软链纳入阻断；`legacy-state` 损坏/软链/非对象进入预检阻断，迁移保留原 `template_source`；同步文档与错误提示对齐。
5. **阶段 4**：代码迁入 `repo_domain`、`repo_persistence`、`repo_services`、`repo_cli` 分层包；`store`、`integration`、`monitoring`、`lifecycle` 按职责拆分（受管代码文件均 `<= 1000` 行）；`template_sync` 迁入 `repo_services/sync`；`cleanup_service` 拆分完成，根脚本统一为薄 CLI；领域异常单一来源；Task 纯状态机接入服务层；`git_common_dir`、`_git` 与 `visible_markdown_lines` 去重；旧 `repo_task/` 与 `template_sync/` 删除；所有分层模块独立导入且无循环依赖。
6. **阶段 5**：删除确认无调用点的死代码符号（`_id_scan` 四个旧 helper、`tracked_anywhere`、`HANDOFF_TYPES`、`_ledger_tid_sort_key`、`worktree_dirty_summary`、`chain_text`、`retired_spec_paths`、`STATUSLINE_FILE`），并清理拆分产物无用导入、EOF 空行与命名笔误。
7. **阶段 6**：移除 `repo-cleanup` 公开 skill / 注册表 / 软链 / OpenCode 命令入口，脚本转为内部清理工具并在 `usage.md` 写明独立调用与 plan-token 确认；现行文档旧包名更新为新分层包名；`test_orchestration_docs.py` 保持结构化契约并恢复 AC 撤回与「证据 commit」禁现检查；按反向引用扫描删除无当前引用的历史证据与旧 fixture，仍被引用证据与 Git 历史保留。
8. **阶段 7**：`code_line_limit.py` 迁入服务并修复工厂布局无后缀 hook 与未跟踪文件检查，`test_architecture.py` 复用该实现；新增 `architecture_guard`、`link_check` 并全部接入 `repo/.repo_template/hooks/pre-commit`；`usage.md` 明确最小复制依赖为 `task.py`、`_runtime.py` 与四个分层包；`md_format --all --check`、CLI `--help`、断链、行数与全量门禁通过，本次全量测试实测 `1531 passed`（`203.96s`）。
9. **独立审阅修复**：完成审阅 13 项缺陷修复与回归测试（数据安全阻断、Review fail-closed、异常身份、诊断透出、门禁盲区、计划债务、依赖倒置、重复实现、文档与卫生），破坏性 review 格式收紧与公开 skill 移除已记入 `decision_log.md`。

阶段 1–7 与独立审阅修复已执行；计划状态保持 `In Progress`，由用户确认后再标记为 `Verified`。
