# 仓库模板审阅与重构计划（归档）

归档状态：`Abandoned`（`2027-01-02T10:32:05+08:00`）

原状态：`In Progress`（计划先以 `Proposed` 写入，随后被改为 `In Progress` 并执行部分内容）

废弃依据：用户裁定（`2027-01-02`）。原计划的方向、执行顺序、审批门禁记录与部分提交均不符合开发铁律，相关 13 个提交已从 `main` 放弃并保存在备份标签 `archive/refactor-attempt-20270102`。

后续计划：[`../architecture_reset_plan_20270102.md`](../architecture_reset_plan_20270102.md)

> 以下保留原文快照，仅用于审计与追溯，不代表现行计划或当前能力。

---

# 仓库模板审阅与重构计划

状态：`In Progress`

计划日期：`2027-01-02T08:00:00+08:00`

适用范围：工厂仓根、`repo/` 产物、`factory_tests/`、`factory_docs/`

本文是未来状态计划，不代表已经实现。任何代码、测试、模板文档或目录删除，均须在对应审批点确认后执行。

## 1. 目标

1. 让当前文档按文档规范表达当前状态、过时状态和未来状态。
2. 删除把自然语言句子当作产品行为的脆弱测试，保留可验证的契约测试。
3. 修复已复现的流程门禁缺陷，避免错误的 PASS、错误的同步预检通过和错误的恢复指引。
4. 清理无调用点的死代码、重复实现和没有独立职责的兼容层。
5. 将工具链收敛为清晰的领域层、持久化层、应用服务层和 CLI 适配层。
6. 将所有受管代码文件限制在 1000 行以内，并把行数检查纳入全量门禁。
7. 删除无引用、无决策价值、无审计价值的历史文件，保留仍被裁决总账引用的证据。
8. 保持消费仓初始化、task 执行、review、同步、恢复和 cleanup 的外部行为契约稳定，除非审批明确批准破坏性变更。

## 2. 已核实基线

### 2.1 验证结果

以下结果来自本次审阅现场。

|检查|结果|
|---|---|
|工厂全量测试|`1488 passed`|
|Markdown 格式|`md_format.py --root . --all --check` 通过|
|CLI 帮助|`task.py --help` 通过|
|Markdown 相对链接|扫描结果为 0 条断链|
|Git diff 格式|`git diff --check` 通过|

### 2.2 工作区保护

任务开始时工作区已存在另一批同步器重构改动。本计划将这些改动视为既有改动，禁止覆盖、回退、格式化或混入新的提交。

既有改动主要位于以下范围：

- `factory_tests/support/migration_support.py`
- `factory_tests/sync/test_migration_interfaces.py`
- `factory_tests/sync/test_migration_transaction_and_reviews_guard.py`
- `factory_tests/sync/test_repo_sync_init.py`
- `factory_tests/sync/test_single_commit_sync.py`
- `factory_tests/sync/test_sync_preflight.py`
- `repo/.repo_template/scripts/template_sync/`

初始工作区已有 4 个 review `_meta` 文件删除，也保留原状态。

### 2.3 已完成清理

本次审阅已经删除以下无反向引用、无当前决策用途的文件：

- `factory_docs/reflections/analysis_omni_gate_gaps_2026_07.md`
- `factory_docs/reflections/analysis_orchestrate_parallel_work_2026_08.md`
- `factory_docs/reflections/reflection_agent_session_capacity_misjudgment.md`
- `factory_docs/reviews/review_20261210.md`
- `factory_tests/package.json`
- `factory_tests/sync/fixtures/pre_commit_988fd06`
- `factory_tests/sync/fixtures/spec_pre_workflow_simplification.md`

被 `factory_docs/decision_log.md`、`factory_docs/README.md` 或现行流程引用的审计、评审和复盘证据暂时保留。

## 3. 当前问题清单

### 3.0 已批准加入计划的 skill 调整

`repo-cleanup` 从未来用户入口中移除。当前工作区暂不执行删除。

执行阶段必须同时处理以下内容：

1. 删除 `repo/.repo_template/skills/repo-cleanup/SKILL.md` 和对应 skill 目录。
2. 从 `.repo_template/skills/registry.json` 移除公开 skill 条目。
3. 删除 `repo/.agents/skills/repo-cleanup` 软链。
4. 删除 `repo/.opencode/commands/repo-cleanup.md` 生成命令。
5. 重新生成 `repo/.repo_template/docs/usage.md` 的 skill 注册表区。
6. 清理 `repo/AGENTS.md`、`template-issue-report`、`issue-handler` 中对该入口的现行引用。
7. 检查 `repo_cleanup.py` 和 `test_repo_cleanup.py` 的剩余调用方。
    - 没有直接调用方时，同阶段删除脚本和专属测试。
    - 仍需保留脚本时，将其改成内部工具，不再作为用户 skill 或自然语言入口，并补充独立调用说明。
8. 保留 `factory_docs/decision_log.md` 中已有历史裁决，不把历史记录改写成当前能力。

本项验收要求：注册表、软链、OpenCode 命令、现行文档和测试清单中不存在已删除的公开 skill；模板导出和契约测试通过。

### 3.1 文档问题

|编号|问题|影响|处理阶段|
|---|---|---|---|
|DOC-01|`repo-cleanup` 将失败恢复指向同步事务备份，但 cleanup 没有对应事务回滚能力|执行者可能采用不存在的恢复入口|阶段 2|
|DOC-02|缺少 `AGENTS.md` 分区标记时，`repo_sync plan` 显示预检通过，`apply` 才失败|审批前无法可靠识别阻断项|阶段 2|
|DOC-03|多个 skill 使用裸 `python3`，与锁定工具链约定不一致|命令可能绕过锁定依赖和版本契约|阶段 1|
|DOC-04|`sync.md` 描述的旧事务路径与代码实际检查路径不一致|恢复操作可能指向错误目录|阶段 1|
|DOC-05|模板 README、架构和领域文档包含占位符|消费仓初始化前容易被误读为当前事实|阶段 1|
|DOC-06|`decision_log.md` 同时承担当前裁决和大量历史快照|查找当前结论成本高，历史与现行语义容易混淆|阶段 6|

### 3.2 流程和代码问题

|编号|问题|影响|处理阶段|
|---|---|---|---|
|BUG-01|review 评估器只使用 `verdict`，不校验 finding 严重度与 verdict 的一致性|`critical` finding 可配合 `verdict: PASS` 通过 finish|阶段 2|
|BUG-02|同步 plan 与 apply 对缺少 `AGENTS.md` 两区标记的判定不一致|预览结果不具备审批可信度|阶段 2|
|BUG-03|cleanup skill 的恢复语义与实现能力不匹配|失败后操作指引错误|阶段 2|
|BUG-04|大量文档测试依赖精确中文句子|同义改写造成误报，测试阻碍文档维护|阶段 3|
|BUG-05|测试夹具使用 `assert True` 作为伪业务测试文件|降低测试样例可信度|阶段 3|

### 3.3 死代码和重复代码候选

以下符号通过静态调用点扫描得到，暂列候选，不在审批前删除：

|模块|候选符号|
|---|---|
|`scripts/_id_scan.py`|`worktree_roots`、`entry_file_pattern`、`entry_dir_pattern`、`slug_from_title`|
|`scripts/template_sync/context.py`|`TASK_DIR_RE`、`SyncContext.conventions_path`|
|`scripts/repo_task/context.py`|`DELIVERY_MODES`、`DROP_RESOLUTIONS`、`DEFAULT_REWIND`|
|`scripts/repo_task/attempts.py`|`current_attempt`、`next_attempt`|
|`scripts/repo_task/git_ops.py`|`tracked_anywhere`|
|`scripts/repo_task/handoff.py`|`HANDOFF_TYPES`|
|`scripts/repo_task/monitoring.py`|`_ledger_tid_sort_key`、`worktree_dirty_summary`|
|`scripts/repo_task/plan.py`|`chain_text`|
|`scripts/repo_task/review.py`|`H2_RE`|
|`scripts/repo_task/specs.py`|`retired_spec_paths`|
|`scripts/repo_task/statusline.py`|`STATUSLINE_FILE`|

删除前必须补充动态导入、CLI 入口和外部脚本扫描，确认没有宿主通过字符串或反射调用。

### 3.4 代码行数门禁

当前仓库没有统一的代码文件行数门禁。当前超过 1000 行的受管 Python 文件如下：

|行数|文件|
|---:|---|
|2636|`repo/.repo_template/scripts/repo_task/lifecycle.py`|
|1993|`repo/.repo_template/scripts/repo_task/integration.py`|
|1446|`repo/.repo_template/scripts/repo_task/monitoring.py`|
|1244|`repo/.repo_template/scripts/repo_task/store.py`|
|1179|`repo/.repo_template/tests/test_review_status.py`|
|1027|`factory_tests/integration/test_dispatch_integration.py`|

执行阶段新增 `code_line_limit.py` 检查。范围包含受管源码、测试和脚本，排除 Git 元数据、虚拟环境、缓存、lock 文件和生成产物。单文件超过 1000 行直接失败，不设置长期豁免。拆分后每个文件必须保持单一职责。

## 4. 目标架构

### 4.1 分层

从头设计时保留现有产品概念，重组实现边界。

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

### 4.2 Domain 层

建议目录：`repo/.repo_template/scripts/repo_domain/`

职责：

- `task.py`：Task、六态状态机、状态转移合法性
- `graph.py`：依赖、冲突、拓扑和链分组
- `review.py`：AC、finding、严重度、verdict、review scope
- `entity.py`：task、spike、finding 的身份和 schema
- `errors.py`：领域错误分类

Domain 层只接收值对象和数据，不读取当前工作目录，不运行 Git，不打印输出。

### 4.3 Persistence 层

建议目录：`repo/.repo_template/scripts/repo_persistence/`

职责：

- `repo_context.py`：统一仓库身份、主 worktree、Git common dir 和路径派生
- `markdown_store.py`：front matter、Markdown 章节、原子写入
- `task_store.py`：task 文档读取、保存和有效状态发现
- `ledger_store.py`：append-only ledger 读写、锁和损坏检测
- `transaction_store.py`：FileTransaction、快照、恢复和 journal
- `git_runner.py`：唯一 Git 子进程入口、超时、受控环境和错误转换

所有 Git 调用、front matter 解析、事务快照和路径边界检查只保留一个实现。

### 4.4 Application service 层

建议目录：`repo/.repo_template/scripts/repo_services/`

- `task_service.py`：add、edit、promote、park、revive、drop、rewind
- `execution_service.py`：run-begin、run-close、finish、rebase、recovery
- `review_service.py`：review-status、review scope、AC 复验和 severity gate
- `integration_service.py`：merge、verify、continue、集成后状态写入
- `sync_service.py`：status、plan、apply、迁移、回滚和 accept
- `cleanup_service.py`：scan、plan-token、apply、保护路径和删除

每个 service 只拥有一个写事务边界。服务层负责写入顺序和失败处理，领域层负责规则判断。

### 4.5 CLI 层

现有入口保留：

- `task.py`
- `repo_sync.py`
- `repo_cleanup.py`
- `findings.py`
- `spikes.py`

CLI 只负责参数解析、service 调用、JSON 或文本输出和退出码。CLI 不再包含业务状态转移、文档解析或 Git 细节。

### 4.6 Skill 和文档层

- `registry.json` 维护角色、触发策略和调用边
- `skill_registry.py` 生成导航表
- skill 只描述授权、输入、步骤、停止条件和输出
- 机械规则落在 CLI、schema 或测试中
- 文档测试读取结构化标记、命令参数和章节，而不依赖整句中文

## 5. 分阶段执行计划

## 阶段 0：冻结基线和拆分既有改动

### 工作

1. 保存当前 `git status --short`、`git diff --stat` 和完整测试结果。
2. 将既有同步器重构改动列为保护范围。
3. 建立本次计划的独立变更清单。
4. 禁止使用 `git reset --hard`、`git checkout --`、批量删除和隐式格式化。

### 验收

- 既有改动路径清单完整。
- 新变更不覆盖既有 diff。
- 基线测试、Markdown 检查和 CLI 帮助均通过。

### 停止条件

- 发现既有改动无法区分归属。
- 测试基线失败且原因与本计划无关。

## 阶段 1：建立文档权威和契约清单

### 工作

1. 为每个现行 Markdown 文件标注当前、过时、未来或模板占位语义。
2. 建立规则到权威位置的映射表。
3. 统一所有可复制 CLI 命令为锁定工具链调用形式。
4. 修正 `repo-cleanup` 恢复说明、`sync.md` 旧路径说明和模板占位符说明。
5. 为 `testing.md`、`AGENTS.md`、`usage.md`、`architecture.md` 建立章节级锚点检查。
6. 保留项目模板必须保留的占位符，明确“复制后必须填写”，不把占位符当作当前能力。

### 目标文件

- `repo/.repo_template/skills/*.md`
- `repo/.repo_template/docs/usage.md`
- `repo/.repo_template/docs/sync.md`
- `repo/.repo_template/docs/recovery.md`
- `repo/README.md`
- `repo/docs/blueprint/*.md`
- `factory_docs/README.md`

### 验收

- 当前、过时、未来语义分区清晰。
- 可复制命令均指向锁定工具环境。
- 链接、标题、命令和占位符检查通过。

## 阶段 2：修复高优先级行为缺陷

### BUG-01 review severity gate

1. 扩展 review 解析器，读取 finding 的 severity。
2. 定义机器规则：存在未撤回的 `critical` 或 `important` finding 时，报告必须为 `FAIL`。
3. `verdict: PASS` 与 blocking finding 冲突时返回 `FAIL`，并给出明确诊断。
4. 对 `minor` finding 保持现有 PASS 规则。
5. 添加回归测试，覆盖报告、处置表、重审轮次和撤回状态。

### BUG-02 sync plan/apply consistency

1. 抽取统一的 preflight 结果模型。
2. `status`、`plan`、`apply` 共用同一判定函数。
3. 任何数据阻断在 `status` 和 `plan` 中均显示 `BLOCKED`。
4. `apply` 继续保持零写入失败语义。
5. 添加缺失标记、重复标记、尾部内容和软链场景测试。

### BUG-03 cleanup recovery wording

采用以下方案之一，审批时二选一：

- 方案 A：为 cleanup 增加独立事务快照和恢复命令。
- 方案 B：删除同步事务恢复措辞，改为明确的“停止、重新 scan、保留删除清单、从用户备份恢复”。

推荐方案 B。cleanup 删除范围受 plan-token 保护，独立事务会增加维护面。

### 阶段验收

- 三个缺陷均有失败回归测试。
- 修复后回归测试通过。
- 无新增未授权删除、提交、发布或外部资源操作。

## 阶段 3：重构文档测试

### 工作分类

#### 保留为契约测试

- CLI 子命令和参数
- JSON 字段和 schema
- 退出码
- 状态转移
- 文件写入范围
- review scope、AC、finding 编号
- 同步事务状态

#### 改为结构化测试

- skill registry 角色和调用图
- prompt 的 AC 行格式
- review 输出路径规则
- `AGENTS.md` 分区标记
- `testing.md` 章节存在性和可执行命令

#### 删除

- 只验证完整中文句子的测试
- 只验证同义词不存在的测试
- 只验证文档段落顺序、没有行为含义的测试

### 夹具整改

1. 删除 `assert True` 伪业务测试文件。
2. 夹具只提供输入文件或最小可观察实现。
3. 对每个测试说明被测行为和失败结果。
4. 禁止通过修改旧测试预期来适配当前实现。

### 阶段验收

- 文档测试不再依赖整句中文。
- 每个保留测试至少有一个结构化断言或外部可观察行为。
- 测试命名能说明被测契约。

## 阶段 4：死代码和重复实现清理

### 工作

1. 对候选符号执行静态引用扫描、动态导入扫描和 CLI smoke test。
2. 删除确认无调用点的函数、常量和字段。
3. 合并以下重复基础设施：
    - `git_common_dir`
    - Git 子进程包装
    - front matter 解析
    - Markdown H2 章节提取
    - review scope 指纹计算
4. 每次删除保持一个独立提交。

### 验收

- 每个删除符号都有“无调用点 + smoke test”证据。
- 全量测试通过。
- CLI 帮助和模板导出通过。
- 无动态导入报错。

## 阶段 4A：代码文件行数收敛

### 工作

1. 先建立行数检查脚本和失败报告。
2. 拆分 `lifecycle.py`，将任务生命周期、finish、状态迁移和 preflight 分离。
3. 拆分 `integration.py`，将 merge、依赖校验、验证回执和集成收尾分离。
4. 拆分 `monitoring.py`，将 review scope、脏路径分类、证据摘要和核心资产校验分离。
5. 拆分 `store.py`，将 task 发现、ref 读取、状态聚合和实体定位分离。
6. 拆分超限测试文件，按领域或契约主题分组。
7. 将行数检查接入工厂全量门禁和提交前检查。

### 验收

- 受管代码文件全部 `<= 1000` 行。
- 行数检查覆盖新建文件，防止后续重新膨胀。
- 全量测试和 CLI smoke test 通过。

## 阶段 5：架构重构

### 执行顺序

1. 新建统一 `RepoContext`、`GitRunner`、`MarkdownStore` 和 `TransactionStore`。
2. 迁移 review 解析和 severity gate。
3. 迁移 TaskStore 与状态转移纯函数。
4. 迁移 sync service。
5. 迁移 cleanup service。
6. 将 CLI 改为薄适配层。
7. 删除旧模块和兼容导出。

### 约束

- 每一步保持 CLI 行为和退出码可验证。
- 每一步先添加行为回归测试，再迁移实现。
- 不在一次提交中同时改变状态机、文件布局和 CLI 参数。
- 每个 service 只拥有一个写事务边界。

### 阶段验收

- `lifecycle.py`、`integration.py`、`monitoring.py`、`store.py` 明显缩小。
- 领域层不执行 IO。
- CLI 不包含业务状态转移细节。
- 事务、review、同步和 cleanup 均可独立测试。

## 阶段 6：历史文件最终清理

### 工作

1. 扫描所有历史文件的反向引用。
2. 分类为保留、迁移摘要、删除候选。
3. 删除仅满足以下条件的文件：
    - 无当前文档引用
    - 不承担审计、决策或追溯价值
    - 内容已被现行文档或 Git 历史替代
4. 更新 `factory_docs/README.md` 和必要导航。
5. 运行断链扫描和 Markdown 检查。

### 禁止删除

- `decision_log.md` 引用的证据
- 当前审计仍依赖的报告
- 解释重要架构取舍的 ADR 或历史决策
- 仍被测试夹具读取的 fixture

## 6. 提交边界

建议拆分为以下提交：

1. `docs: normalize current and future documentation`
2. `fix(review): enforce blocking finding severity`
3. `fix(sync): make preflight status consistent`
4. `test: replace prose assertions with behavioral contracts`
5. `refactor: remove confirmed dead tooling paths`
6. `refactor: separate domain persistence services and cli`
7. `docs: remove unreferenced historical evidence`

每个提交必须单独可验证。禁止把既有未提交改动混入上述提交。

## 7. 全量验收门禁

每个阶段至少执行：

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

- Markdown 相对链接扫描
- 模板导出 smoke test
- `repo_sync status` / `plan` / `apply` 失败路径
- `task.py review-status` 的 blocking severity 回归
- `repo_cleanup scan` / `apply` 的 plan-token 防重放

任何门禁失败时停止当前阶段，保留现场，不盲目重试写操作。

## 8. 审批点

需要用户明确批准的动作：

1. 采用 cleanup 方案 A 或方案 B。
2. 删除候选死代码。
3. 修改 review severity gate 的当前行为。
4. 文档测试批量重写。
5. 进入架构重构阶段。
6. 删除后续历史证据。
7. 创建或提交任何 Git commit。

`repo-cleanup` skill 删除已加入计划，执行时间待后续阶段开始时确定。

本计划写入完成后，默认停在 `Proposed`，不执行上述审批点后的动作。

## 9. 完成定义

- 所有当前文档都有唯一权威位置。
- 未来计划不会冒充当前能力。
- review blocking finding 无法伪装成 PASS。
- 同步预检、预览和写入使用同一判定结果。
- 文档测试验证结构和行为，不验证自然语言措辞。
- 无调用点死代码已经删除或明确保留理由。
- 目标架构分层清楚，CLI、服务、领域和持久化职责分离。
- 历史文件删除有反向引用扫描和保留理由。
- 全量测试、格式检查、CLI smoke test 和链接检查全部通过。
- 所有受管代码文件不超过 1000 行，行数门禁持续生效。
