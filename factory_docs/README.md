# factory_docs

**仅本模板仓**的跨文档裁决总账、审计快照、实战复盘与多轮评审证据。不是消费仓业务文档，`export_template.py` 导出新项目时不会带入。

现行规则与行为唯一权威落在：

- 工厂根规则与版本门禁：[`../AGENTS.md`](../AGENTS.md)
- 消费仓骨架与状态机：[`../repo/AGENTS.md`](../repo/AGENTS.md)
- 消费仓日常用法、写权与 skill 调用：[`../repo/.repo_template/docs/usage.md`](../repo/.repo_template/docs/usage.md)
- 执行架构、恢复与同步规程：[`../repo/.repo_template/docs/architecture.md`](../repo/.repo_template/docs/architecture.md)、[`../repo/.repo_template/docs/recovery.md`](../repo/.repo_template/docs/recovery.md)、[`../repo/.repo_template/docs/sync.md`](../repo/.repo_template/docs/sync.md)

本目录保留裁决总账、现行重置计划、废弃计划归档与历史推导证据。改流程前读 [`decision_log.md`](decision_log.md)，不必重读全部复盘。已落地或退役的早期方案可从 Git 提交记录检索（`git log --diff-filter=D -- factory_docs/`），废弃计划归档保留在 `archive/` 并标注状态与后续计划。

## 目录

|路径|内容与状态语义|
|---|---|
|[`README.md`](README.md) / [`decision_log.md`](decision_log.md)|目录入口与跨文档裁决总账（现行裁决状态唯一权威表，附历史核验快照）|
|[`architecture_reset_plan_20270102.md`](architecture_reset_plan_20270102.md)|架构重置计划（`In Progress`，待用户确认）；从 `812ffe6` 基线重置领域模型、模块边界、质量门禁与分阶段迁移|
|`archive/`|已废弃计划归档（过时证据）：[2027-01-02 首版重构计划](archive/refactor_plan_20270102.md)（`Abandoned`，由新架构重置计划取代）|
|`audits/`|历史迁移前只读审计与隔离演练快照（过时证据）：[消费仓迁移就绪审计](audits/consumer_readiness_20261110.md)、[agent_rank 隔离迁移演练](audits/pilot_agent_rank_20261110.md)|
|`reflections/`|历史实战复盘、会话反思与外部方案借鉴分析（过时证据，`workflow_reflection_1.md`–`workflow_reflection_6.md`、`reflection_*`、`analysis_*`）|
|`reviews/`|各阶段多模型交叉评审与采纳处置记录（过时证据）：`review_202607/`、`review_20260805_133245/`、`review_20261104/`、`review_20261107/`、[2026-11-09 合并审阅](reviews/review_20261109.md)、[2026-11-10 宏观审阅](reviews/review_20261110_macro.md)、[2026-11-10 四线合并审阅处置](reviews/review_20261110/adoption.md)、[2026-11-10 实施审阅处置](reviews/review_20261110_impl/adoption.md)、[2026-11-10 深度审阅决策](reviews/review_20261110_203124/adoption_decision.md)|

## 命名

|前缀或路径|文体|
|---|---|
|`decision_log.md`|跨文档裁决总账（唯一权威裁决状态表）|
|`audits/*_YYYYMMDD.md`|特定时点的消费仓只读审计或隔离迁移演练报告|
|`reflections/workflow_reflection_*`|按 task 区间或主题的历史实战复盘（原 `retro_*` / `workflow_feedback` / `incident_*` 合并）|
|`reflections/analysis_*` / `reflection_*`|会话日志实证分析与单主题反思|
|`reviews/review_*/`|按日期或批次归档的多模型评审原文与 `adoption*.md` 采纳裁决|

## 纪律

- 同一议题的裁决状态只在 [`decision_log.md`](decision_log.md) 维护；复盘与评审文档不作为现行待办清单。
- 历史证据文档（`audits/`、`reflections/`、`reviews/`）正文保持当时快照，不静默覆写且由 `md_format.py` 黑名单豁免格式重排；结论被后续裁决推翻或演进时，在首部说明标注状态与 successor。
- 废弃的设计方案归档至 `archive/`，首部标注 `Abandoned`、废弃依据与 successor；归档内容只读留档，不作为现行待办或实现依据。
