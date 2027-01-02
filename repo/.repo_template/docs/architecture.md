# 模板仓库执行架构

task 工具链的执行拓扑、六态状态机、双通道交付、review 与合并授权。项目业务架构不写在这里。

## 执行拓扑与六态分离

全仓工作项收敛为单一 `task`（`t0001~t9999`），与 `spike`（`s0001~s9999`）、`finding`（`d0001~d9999`）构成正交三实体：

- **未排期池（`draft` / `parked`）**：仅包含 `# Task spec` + `## 背景`（普通需求 `kind: entry` 或缺陷分析 `kind: bug`）。严禁持有 `depends_on` / `conflicts_with` 边；`plan` / `run-begin` 严格排除，任何活跃任务引用 `draft` / `parked` / `dropped` 立即报 `invalid_graph` 阻断。`parked` 表示用户明确暂搁（必填非空 `note`），无参批扫静默跳过。
- **调度与标准执行池（`todo` / `active`）**：具备完整三段式契约（`## 背景` + `## 契约区` + `## 上下文区`）与行为 `AC-NNNN`。每个标准通道 `todo` task 通过独立分支 `tNNNN_{slug}` 和 worktree 执行，产出恰好 1 个实现 commit（含 `delivery_mode="standard"` `handoff.json`）。`task-todo-run` 按给定顺序串行执行，并按成员间 `depends_on` / `conflicts_with` 连通分量分链；链首以默认分支为 base，后继以紧邻前一成员分支为 `--base`：

```text
main ─┬─ t0001 ── t0003 ── t0004   链 1：三者经依赖或冲突相连
      └─ t0002                     链 2：与其它成员无关
```

每个成员的链编号与 base 由 `task.py plan --serial --json [tid ...]` 给出。`run-begin` 检查：

- `depends_on` 有效状态均为 `done`；
- 实际 base 包含每个依赖通过 `handoff.json` 锚定的实现 SHA（兼容标准 commit 与主仓直修提交、以及同步期迁移生成的 `legacy_impl_sha`）；
- 分支和 worktree 没有被其它会话占用。

成员阻塞（`report=blocked`）只停所在链。合并阶段一次性列出全部待合分支，统一通过 `task.py integrate {tid}`（自动识别单体分支与线性链尾）经用户单独授权合入默认分支；主仓直修的 `done[direct]` 已在主干，不进入待合并清单。

- **两条交付通道在 `done` 合流（`standard` vs `direct`）**：
    - **标准通道（`delivery_mode: "standard"`）**：`todo -> active -> done`。独立 worktree + 测试/黑盒 + 独立 review + `finish` 生成含 `review_scope` 与 `attempt` 的 `handoff.json`。
    - **直修快车道（`delivery_mode: "direct"`）**：`draft -> done`。仅限授权低风险 `draft` 在主仓默认分支直接 TDD 修复并完成与改动对应的定向测试与端到端真实验证，用 `finish --direct` 原位落盘 `done[direct]`、生成标记 `delivery_mode="direct"` 的 `handoff.json`（不伪造独立审查与 AC 契约）并提交单一 commit `fix: {摘要} (tNNNN)`。下游 `depends_on` 血缘校验与 `spec` 闭环完全统一。

## Attempt

标准通道执行实例身份为 `(tid, attempt, execution_id)`：

```text
run-begin(start → reserve → claim) → task-work(finish) → run-close(terminal → report → cleanup)
```

主路径只传 `tid` 与 `owner_id`：`run-begin` 在控制面锁内完成建工作区、分配 attempt 与 claim；`run-close` 按 `done`/`blocked`/`failed` 写 terminal 与 report（`done` 另 exact cleanup），已写事件重入不重复写。attempt、execution_id 从主仓 ledger 或 worktree 私有 `repo-task-execution.json` 解析。中断或失败统一交由 `task.py recovery` 命名空间诊断与恢复（`direct` 模式不进入 worktree/attempt ledger）。

`review_limit` 和 `verify_limit` 跨 attempt 持久化，新 attempt 不清零历史轮次。用户批准追加轮次时，只能通过 `task.py edit <tid ...> --review-limit ... --verify-limit ... --reason ...` 增加绝对上限并记录原因；代码核对 `--reason` 与上限严格递增且允许执行（主仓 `todo` 支持多 `tid` 批量调整，`active` 为保持 worktree 写权隔离仅支持在自身 worktree 内单任务调整）。

## 调度图与计划

- `depends_on`：真实硬前置（仅限 `todo`/`active`/`done`）；有环、引用缺失或引用 `draft`/`parked`/`dropped` 均拒绝。
- `conflicts_with`：并发提示；单向声明按无向读取；不引用 `draft`/`parked`/`dropped`。
- 硬前置仍为 `draft`/`parked` 时，不得将下游晋升或保留为可执行 `todo`：前置同批获批先晋升并写合法 `depends_on`；否则下游保持不可执行并报告阻断，不用文字备注冒充依赖阻断。
- `task-todo-create` 在建库或晋升 `todo` 同一轮内写齐 `depends_on`/`conflicts_with` 并跑 `task.py plan` 验图，不再设独立 `/task-schedule` 与 `/task-combine`。
- `task.py view` 展示全部六态分箱与调度建议；`task.py plan` 只规划 `todo`/`active` 队列。

## Task 存储架构与核心资产保护

### 固定路径契约

Task 终生在 `docs/tasks/tNNNN_{slug}/` 原位流转，不进行物理搬迁归档：

- `add [--draft]` 创建固定目录，初始状态 `draft` 或 `todo`；
- `park` / `revive` 在 `draft` 与 `parked` 间原位切换；
- `promote [--scaffold]` 在 `draft` 与 `todo` 间原位保留 `## 背景` 追加契约并升级状态；
- `run-begin` 保持同一相对路径在所属 worktree 激活为 `active`；
- `finish [--direct]` 验证后原位写 `done`（标 `standard` 或 `direct`），生成 `handoff.json` 并提交唯一实现 commit；
- `drop --resolution ... --reason ...` 原位写 `dropped` 并记录结构化归因（`obsolete | duplicate | combined | rejected`）；
- `rewind` 按契约完整性差异化撤回（`active -> todo`，`dropped -> draft | todo`），同步向 ledger 写入 `attempt_rewound` 并写 append-only 审计（后续 `run-begin` 递增分配新 attempt）；`done` 不可回退；
- `integrate` 保持所有成员目录在 `docs/tasks/` 原位，主干写 `integrated` 事件。

Spike 终生在 `docs/spikes/sNNNN_{slug}/` 原位流转；Finding 沉淀于 `docs/findings/dNNNN_{slug}.md`；交接快照固定在 `docs/handoff.md`。所有查询与恢复工具只认上述固定规范路径。

### 核心资产所有权与旁支草稿白名单

跨 task 写权以文件为边界。每个 task 目录内的 `task.md`、`progress.md`、`handoff.json`、`review_*.md` 属于受保护核心资产：

- 共享校验函数 `monitoring.validate_task_core_asset_changes(before_entries, after_entries, owner_names, blob_reader=...)` 贯穿 `finish`（含 `--direct`）、`verify_integrate_ready`、`integrate` 准备与 `--continue` 门禁，严禁跨 task 修改、删除或替换任何存量非 owner 核心资产。
- **纯新增旁支 `draft` 白名单**：允许执行期 worktree（含链式合并）在当前任务外纯新增旁支 `draft` 任务目录，且同时满足全部条件：
    1. 目标 `docs/tasks/tNNNN_{slug}/` 在基线 `before_entries` 中完全不存在；
    2. 仅包含普通文件（100644/100755，禁软链）`task.md` 与 `progress.md`（禁止 `handoff.json` / `review_*.md` / 其它文件）；
    3. `progress.md` 严格满足 `status == "draft"` 与合法 front matter 键集合不变量（19 个模板常驻键 + 可选 `created_at_source` 共 20 个允许键），且 `task.md` / `progress.md` 通过草稿文档校验（无 `{...}` / `0000` 占位泄漏）。
- Review 范围指纹同步排除上述合法纯新增 `draft` 目录与新增 `docs/findings/`，因此 review PASS 后在 `progress.md` 处置表补记 `遗留` follow-up `tNNNN` 与新建该旁支 `draft` 目录不会使已通过的 `reviewed_scope` 失效。

## Review 与验证

项目验证策略、命令及执行边界见 [testing.md](../../docs/blueprint/testing.md)；`verification_policy=project_configured` 后才可预检、直修或开工。创建或晋升 `todo` 时按风险确定 `review_level`：安全、鉴权、资金、并发、迁移、协议兼容用 `full`，其它通常用 `single`；`single` 风险扩大时在 `active` 期通过 `task.py edit <tid> --review-level full --reason ...` 单调升 `full`，评审级别参与内容指纹，旧 PASS 失效。

标准通道必须在 `finish` 前运行并通过受影响范围的定向测试、与改动对应的端到端真实验证（留档 `.scratch/e2e_{tid}/`）及独立 review；全量回归门禁（`## full_gate_cmd`）在 `task-integrate` 合并入主干前统一执行一次。`review_scope` 指纹对交付文件全量哈希（单文件上限 50MB，超限 fail-closed）。执行分支恰好 1 个实现 commit。`done` 后 review 失效处理见 `recovery.md`「review 门禁失败后的修复」。

## 合并

merge 必须获得用户明确授权。内容门禁要求 Git 2.38 或更高版本。统一按三个独立阶段调用 `task.py integrate`（脚本自动判定单体分支或线性链尾，`--verify` 与 `--continue` 互斥）：

```text
1. task.py integrate {tid}              → git merge --no-ff --no-commit <branch-or-tail>（成员目录原位保留）
2. task.py integrate {tid} --verify     → 先按与 --continue 同口径校验合并暂存树，再锁外运行 full_gate_cmd 并写入绑定 staged tree 的凭证与审计
3. task.py integrate {tid} --continue   → 复验凭证、核心资产所有权与内容一致性，提交 merge commit、写 integrated 并删除分支
   失败则 git merge --abort，通过 task.py recovery reopen [--onto <新基线>] 受控重开未合入分支修复重审（用户明确批准豁免门禁时可在阶段 3 加 --skip-gate --reason <理由>）
```

最终 staged 检查严格验证两层不变量：存量非成员核心资产相对当前 HEAD 完全不变（仅放行合法纯新增 `draft` 旁支）；成员核心资产严格等于该成员已验证实现 tip 中的相应条目。

## 写域

|阶段|写域|职责|
|---|---|---|
|`task-analyze`|主仓默认分支下的 `draft` / `parked` / `todo` 目标任务目录与 `.scratch/`|按用户提示词综合分析任务池与 bug 根因，逐轮讨论产品/技术方案、冲突和资源缺口，支持仅分析不落盘；默认不分析 `parked`；确认后修改任意相关 task、自动新建新需求或新 bug 的 `draft`、暂搁或淘汰、将合适 `draft` 或 `parked` 升格 `todo` 并提交；规则复用 `task-draft-create` / `task-todo-create` 与架构文档，不实施代码|
|`task-draft-create`|当前新增/更新的 `draft` / `parked` 目录、`.scratch/`|快速记录需求草稿或排查缺陷根因、同类位点与测试缺口并登记 `kind: bug` 草稿；含 `analysis-only` 供上层补查；不改生产代码|
|`task-draft-run`|主仓默认分支实现/测试/文档及当前 `draft` 目录|`draft` 低风险直修；`finish --direct` 原位落盘 `done[direct]` + `handoff.json` + 单 commit|
|`task-todo-create`|本批 `todo` / 淘汰 `dropped` 任务目录|直建或整理 `draft` 晋升 `todo`、补齐契约、同轮写依赖冲突边并跑 `plan`|
|`task-work`|当前 task worktree|实现、测试、黑盒、review、纯新增旁支 `draft`/`finding`、`finish` 提交标准实现 commit|
|`task-todo-run`|主仓控制面|`run-begin`、`run-close`、队列推进|
|`task-auto-run`|按阶段委托上述子流程写域|全仓盘点分流 `draft` 与存量 `todo`，严格串行编排 `task-draft-run` → `task-todo-create` → `task-todo-run`|
|`task-integrate`|主仓默认分支|经授权执行 Git merge、`integrated` 与分支清理|

## 实体协议（v4）与原子写

`.repo_template/entity_schema.json` 为 **version 4**（声明 `task` / `spike` / `finding` 三类实体与规范四位路径；运行期拒绝 v1/v2/v3 或三位/五位 ID，`0000` 占位仅允许在模板中使用）。三类仓级编号共用 `TASK_ID_LOCK_NAME` 排他锁扫描本机分支、远端跟踪分支、tag、历史与全部 worktree/index 分配唯一四位号。全部权威文件写入统一使用 `repo_persistence.markdown.atomic_write_text`（tmp + fsync + `os.replace`）。`handoff.json` 由 `repo_domain.handoff` 单点校验，工作区核心资产哈希比较基于 Git `clean`/EOL 规范化后的 blob OID。
