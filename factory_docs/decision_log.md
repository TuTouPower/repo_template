# decision_log

跨文档裁决总账。维护模板工厂历次复盘、审计、评审与架构演进的裁决状态。

状态枚举（严格使用以下四类）：

- `已落地`：已进入现行 `AGENTS.md`、skill、prompt、模板或脚本并仍有效；
- `开放`：已裁决方向但尚未实施，或待跨项目复测验证；
- `已否决`：明确不做；
- `已落地；被 Ln 取代`：原方案曾落地，现行行为以 successor 条目为准（原议题与历史裁决保留，不静默抹除）。

权威边界：现行行为与接口契约以 [`../AGENTS.md`](../AGENTS.md)、[`../repo/AGENTS.md`](../repo/AGENTS.md)、[`../repo/.repo_template/docs/usage.md`](../repo/.repo_template/docs/usage.md)、[`../repo/.repo_template/docs/architecture.md`](../repo/.repo_template/docs/architecture.md)、[`../repo/.repo_template/docs/recovery.md`](../repo/.repo_template/docs/recovery.md)、[`../repo/.repo_template/docs/sync.md`](../repo/.repo_template/docs/sync.md) 及各脚本 `--help` 为准。早期独立方案与归档草稿（原 `factory_docs/plans/` 与 `factory_docs/archive/`）历史上已按旧规则移除；现行废弃计划归档至 `factory_docs/archive/` 并保留状态说明，历史原文也可通过 `git log --diff-filter=D -- factory_docs/` 查阅。

历史术语映射：commit `35d298b` 改名后，旧 `spec.md` 对应现 `task.md`（需求规格，含契约区/验收标准）；旧过程总账 `task.md` 先改名 `note.md`，L50 再改名为 `progress.md`；commit `8f62c43`（L88）将 task 初始状态由 `backlog` 更名为 `todo`。出处列复盘简称：`feedback` = [`reflections/workflow_reflection_1.md`](reflections/workflow_reflection_1.md)；`incident_t071` = [`reflections/workflow_reflection_2.md`](reflections/workflow_reflection_2.md)；`retro_t001_t007` = [`reflections/workflow_reflection_3.md`](reflections/workflow_reflection_3.md)；`retro_t041_t061` = [`reflections/workflow_reflection_4.md`](reflections/workflow_reflection_4.md)；`analysis` = [`reflections/workflow_reflection_5.md`](reflections/workflow_reflection_5.md)。

## 总账（当前治理权威表）

|#|议题|出处|裁决|落点|状态|
|---|---|---|---|---|---|
|L1|`tasks_index.json` 跨分支 merge 冲突|feedback §4/E、retro_t041_t061 §1、analysis §12|状态权威下沉到各 task 的 front matter；当时把 index 改为入库派生缓存。后续 front matter 迁至 `progress.md`（L50），派生 `tasks_index.json` 彻底废弃删除（L59、L74）|`repo/.repo_template/scripts/task.py`、`usage.md`「工具链路径与写权」|已落地；被 L50、L59 取代|
|L2|审阅 finding 无界、信噪比低|analysis §1、feedback §3/C、retro_t041_t061 §2、retro_t001_t007 痛点 3|blocking 必须锚 AC 或可观测行为缺陷；「建议加测」「覆盖可更广」降 minor|`share_prompt.txt`「blocking 硬阈值」|已落地|
|L3|reviewer 缺决策上下文致撤回率高|analysis §1b、feedback 再评估节|spec 契约区与上下文区正文直接注入 prompt，reviewer 不再自行读 spec|`render_review_prompts.py`、`share_prompt.txt`|已落地|
|L4|branch ≠ worktree，未提交改动丢失|incident_t071、retro_t041_t061 §1、analysis §11|默认每 task 独立 worktree（`../{repo}_{tid}`，`{repo}` = 消费仓目录名）+ `.env` 软链；禁止长期未提交|`task.py start` / `preflight`、`repo/AGENTS.md`「开发原则」|已落地|
|L5|审阅对所有 task 无差别|feedback §3/C、retro_t041_t061 §2、retro_t001_t007 痛点 3|`review_level: full\|single` 进 front matter，判不准取 `full`（`none` 未实现）|`task.py add --review-level`、`task-work`「独立 review」|已落地|
|L6|`plan.md` 退化为 spec 副本、实际弃用|feedback §1+A、retro_t041_t061 §4、analysis §1b|删除 `plan.md`；`task.md` 契约区/上下文区二分承接上下文，实施步骤由执行期记入 `progress.md`「实施笔记」|`repo/.repo_template/docs/task_template/`|已落地|
|L7|spec 写死技术选型致过时 FAIL 循环|retro_t001_t007 痛点 1、feedback §1|AC 只写行为；技术选择进 ADR（原 `decisions.md`，后由 L74 拆分为 `docs/blueprint/decisions/YYYYMMDD_<slug>.md`）；spec 过时处置为改 spec，不计 FAIL|`task_template/task.md`、`repo/AGENTS.md`、`share_prompt.txt`|已落地；被 L74 取代|
|L8|`max_review_round` 语义混乱（出场次数 vs 闭环次数）|retro_t041_t061 §3、retro_t001_t007 痛点 5、analysis §1|round = 回归轮次：上轮 FAIL 修完重审才计数；新 finding 当轮处置不强制 N+1|`repo_task/review_status.py`、`architecture.md`「Review 与验证」|已落地|
|L9|横向缺口只标遗留、不开 task|retro_t001_t007 根因节、feedback、analysis §13|遗留 finding 须映射 `pNNN` 或 follow-up `tid`；reviewer 引用已有 follow-up 不重复报|`pending-to-task` skill（L67 更名）、`share_prompt.txt`|已落地；被 L67 取代|
|L10|AC 三处维护（spec / task.md / 处置表）|retro_t001_t007 痛点 7|AC 唯一源 = `task.md` 契约区；`progress.md` 收尾报告只引用不复制|`task_template/task.md`、`task_template/progress.md`|已落地|
|L11|TDD 顺序违规：改测试适配实现|analysis §3|旧绿测只许保留或整体删除并说明；禁止就地改预期；reviewer 必须复核改测方向|`repo/AGENTS.md`「开发原则」、`task-work`、`test_prompt.txt`|已落地|
|L12|blocked 无基础设施失败出口|analysis §4|原方案加 `task.py block --reason infra` 与正式 `blocked` 状态；后由 L36 删除正式 `blocked` 状态，阻塞时 task 保持 `active`，attempt 记 `terminal=stopped` + `report=blocked`|`architecture.md`「Attempt」、`task-run`|已落地；被 L36 取代|
|L13|spec 脑补未核实的外部契约|analysis §5|`task.md` 上下文区加「未知契约清单」；现行按 `UNVERIFIED-BLOCKING` / `UNVERIFIED-SPIKE` 分类门禁管控|`task_template/task.md`「未知契约清单」、`share_prompt.txt`|已落地|
|L14|「一 task 一 commit」与实战脱节|feedback B、retro_t041_t061 §7|保留「一 task 一 commit」；task 太大回 `task-create` 拆，不在执行期切分 commit（L43 曾短暂引入证据 commit，L53 已恢复单 commit）|`repo/AGENTS.md`「开发原则」、`task-work`「完成」|已落地；被 L53 取代|
|L15|大模型进 plan mode 不执行既定 plan|早期遗留备忘 #2|显式 `tid` 与 `/goal` 冻结队列不二次确认；无参数调用 `task-run` 须先列出 `task.py plan --serial --json` 清单并取得用户确认|`task-run`「授权与队列」|已落地|
|L16|finding 无分类，噪音率靠人工事后统计|retro_t001_t007 数据概览、review_202607/glm §2.1|拟定 finding 必填 `category` 并由脚本算撤回率；字段尚未进模板与脚本，现行噪音控制靠 L2/L17|`share_prompt.txt`|开放|
|L17|行数与圈复杂度阈值制造 nitpick|review_202607/opus + 模板实读|两类命中默认不进 finding 表，只在结论段提示；仅当已产出可观测缺陷才按缺陷出 finding|`code_prompt.txt`「降级规则」|已落地|
|L18|`review.md` 模板与 prompt 两处定义报告格式|2026-07 审阅|格式唯一定义在 prompt；独立 `review.md` 模板删除|`.repo_template/docs/review_prompts/`|已落地|
|L19|模板占位符被原样留在 spec/task|retro_t001_t007|`preflight` 拒绝残留 `{...}` 占位符|`task.py preflight`|已落地|
|L20|契约在执行期被悄悄改动|2026-07 审阅|`render_review_prompts.py` 渲染时 diff 契约区相对 `spec_source_sha` 基线的变更并附警告块给 reviewer|`render_review_prompts.py`|已落地|
|L21|依赖关系散落文字、重复依赖 Agent 分析|feedback D、retro_t041_t061|`progress.md` front matter 增加 `depends_on`、`conflicts_with`；`task-schedule` 落盘，`task.py plan` 纯脚本推导（`schedule_status` 已由 L36 删除）|`task.py`、`task-schedule`、`architecture.md`「调度图与计划」|已落地|
|L22|subagent prompt 内联正文撑爆 context|analysis §2|派发只传文件路径，正文写 `.scratch/review_prompts/`|`task-work`、`render_review_prompts.py`|已落地|
|L23|遗留待办与 bugs 无统一登记|早期遗留备忘 #1、analysis §13|统一待办入口；原单文件与 `todo/parked` 子目录已由 L59 收敛为扁平 `docs/pending/pNNN_{slug}.md`|`docs/pending/`、`pending.py`、`pending-record`|已落地；被 L59 取代|
|L24|skill 之间规则重叠，可能成新漂移源|review_202607/glm §2.4|状态机与目录权责在 `AGENTS.md`，用法/写权/调用图在 `usage.md`，执行设计在 `architecture.md`，skill 只写阶段动作、写域与停止条件|各 `SKILL.md`、`usage.md`|开放|
|L25|分级与粒度规则本身会成为博弈点|review_202607/k3 跨文档总评|`review_level`（`full`/`single`）由创建期定并向用户说明理由，执行期仅允许 `review-upgrade` 单调升 `full`；分级效果待多项目复测|`task-create`、`task.py review-upgrade`|开放|
|L26|允许 agent 直接手改 index JSON|feedback E|否决：并发下放大损坏；派生索引删除后诉求自然消失|—|已否决|
|L27|plan 拆三套永久模板（code/doc/style）|feedback A|否决：维护成本高于收益；`plan.md` 已整体删除|—|已否决|
|L28|把 `/goal` hook、Electron ABI 写进通用模板|analysis §2/§8|否决：宿主与项目特有，不进通用模板|—|已否决|
|L29|换 reviewer 模型解决审阅信噪比|analysis §1|否决：根因在 prompt、上下文与阈值，不在模型|—|已否决|
|L30|「不切分支，全在 main 上做」|retro_t041_t061 §1 方案 C|否决为全局教条：并发或长未提交窗口必须 worktree（L4）；仅小而低风险 pending 可经 L54 `pending-fix` 授权直修|—|已否决|
|L31|已验证的技术发现无处沉淀|用户提出|`docs/findings/dNNN_{slug}.md` 一条目一文件记已验证事实；当时规定 spike 报告归档，后由 L59 改为 spike 原位保留|`docs/findings/`、`findings.py`、`task-work`|已落地；被 L59 取代|
|L32|`task-debt` 名字与职责不符|用户提出|当时改名 `task-from-pending` 并配 `pending.py archive`；后由 L59 改为原位 `close`、L67 更名为 `pending-to-task`|`.repo_template/skills/pending-to-task/`|已落地；被 L59、L67 取代|
|L33|skill 被 agent 按语义自动触发绕过批准|用户提出|消费仓全部 skill 与工厂 `issue-handler` 统一设置 `disable-model-invocation: true` 与 `opencode/autoinvoke: "false"`；后由 L90 改为按 `model_invocable` 分层放开并清理冗余 `opencode/autoinvoke`|各 `SKILL.md` frontmatter、`test_contract_suite.py`|已落地；被 L90 取代|
|L34|调度控制面边沿触发致 worker 全灭漏察|omni_media 2026-08 事故|曾实现水位触发 `task.py reconcile` + cron 兜底（历史方案见 Git `plan_dispatch_control_plane.md`）|已退役|已落地；被 L35 取代|
|L35|放弃 dispatch 自动并发，并发只留用户手动|用户决定（2026-08-06）|`task-dispatch` 与 `reconcile`/`observe` 等配套 API 退役；并发只允许用户手动多会话 `task-run`；保留 `task.py view --serve` 只读看板、ledger、`handoff.json` 与 `verify_integrate_ready`|`task.py view --serve`、`architecture.md`、`usage.md`|已落地|
|L36|工作流特殊机制与 skill 过度详细|用户逐项裁决（2026-09-06）|删除 merge token hook、正式 `blocked` 状态、`schedule_status`、反向冲突边维护和重复剧本；合并改为 `git merge --no-ff --no-commit` 验证后提交；保留严格模板、attempt、goal、单 commit 与 `limits`|`repo/.repo_template/skills/`、`repo_task/`|已落地；被 L46 取代|
|L37|消费仓首次追平大改版时同步脚本自举缺口|md_kx 迁 Mac 实证（2026-09-14）|曾引入复制模板源 `repo_sync.py` 自举与 `prep`；后由 L39 改为直接运行固定来源同步器|已退役|已落地；被 L39 取代|
|L38|`task-bug` 名字与职责不匹配|用户提出|改名 `bug-to-pending`；`pending-record` 区分路由：bug 派后台子代理按 `bug-to-pending`（`analysis-only`）研究记录，非 bug 主会话直接记录|`.repo_template/skills/bug-to-pending/`、`pending-record`|已落地|
|L39|初始化、组合、依赖合并、执行恢复与同步事务契约断点|`review_20261024` 核验|Git commit 干净导出；`registry.json` 单一角色/调用图；图收缩与状态持久事务；ledger `claim` 执行权；`review-upgrade` 单调升级；同步直接运行来源脚本并用 `FileTransaction` 保护；显式 `verification_policy`；`sync_manifest`/`sync_policy`/`sync_state` 三分|`export_template.py`、`skill_registry.py`、`repo_task/`、`repo_sync.py`|已落地|
|L40|手工编排执行身份与 attempt 收尾|宏观方案 D-01，用户批准|主路径使用 `run-begin` / `run-close`，默认解析 `attempt` 与 `execution_id`，保留低层恢复原语|`repo_task/{control,attempts}.py`、`task-run`|已落地|
|L41|finish 与 Git 提交分离产生中间态|宏观方案 D-02，用户批准|`finish --message-file` 在前置门禁通过后经持久事务原子写 `done`、`handoff.json` 与实现 commit，失败恢复自身写入|`repo_task/{lifecycle,commit_txn}.py`|已落地|
|L42|验证摘要与执行回执重复维护|宏观方案 D-03，用户批准|验证摘要只写 `progress.md`，「收尾报告」三行由 `finish` 机器生成 `handoff.json`，禁止手写|`repo_task/monitoring.py`、`task-work`|已落地|
|L43|执行分支归档与 amend 例外|宏观方案 D-04，用户批准|曾允许实现 commit 后追加仅含 review 过程文件的证据 commit；该设计随后由 L53 撤销|已由 L53 修订|已落地；被 L53 取代|
|L44|阻塞传播到无关队列成员|宏观方案 D-05，用户批准|按依赖与冲突关系分链，无关成员从主干起步；阻塞只停所在链，无可继续成员才判 `STOPPED`|`repo_task/{plan,goal}.py`、`task-run`|已落地|
|L45|消费仓携带工厂集成测试|宏观方案 D-06，用户批准|集成测试移至工厂根 `factory_tests/`，不随 `repo/` 分发；消费仓默认仅运行 `contract` 子集|`factory_tests/`、`repo/docs/blueprint/testing.md`|已落地|
|L46|默认状态栏 hook 缺少渲染端|宏观方案 D-07，用户批准|默认不分发 `.claude/settings.json`，状态行改由 `run-begin` 写入会话绑定（宿主自动识别于 L64 完善）|`template_sync/hooks.py`、`usage.md`|已落地；被 L64 取代|
|L47|看板 mock demo 与现行实现重复|宏观方案 D-08，用户批准|删除 demo 源码、附件 zip 与旧计划文档，保留 Git 历史；现行实现位于 `repo_task/view_static/`|`repo/.repo_template/scripts/repo_task/view_static/`|已落地|
|L48|工厂历史 basetemp 占用工作区|宏观方案 D-09，用户批准|全量测试 `--basetemp` 使用系统临时目录固定路径 `"$TMPDIR/repo_template_basetemp"`，不用仓内 `.scratch/`|工厂根 `AGENTS.md`|已落地|
|L49|宏观方案 D-10 候选改动|宏观方案 D-10，commit `d43deba`|撤销不做，编号保留占位以维持 L40–L53 映射稳定|—|已否决|
|L50|`note.md` 文件名与状态、进展职责不符|宏观方案 D-12，用户批准|过程与状态文件统一为 `progress.md`（标题 `# Task 进展`）；同步 `workflow-schema` 一次迁移旧布局|`repo_task/context.py`、`template_sync/workflow_migration.py`|已落地|
|L51|AC 打勾未进入独立 review 机器门禁|宏观方案 D-13，用户批准|reviewer 用 `TICK-VALID` / `TICK-VOID` 逐条复验；FAIL 后需改交付内容时实施方撤回全部打勾，修复重验后重勾|review prompts、`repo_task/review.py`、`task_template/task.md`|已落地|
|L52|工厂全量串行验证耗时长|宏观方案 D-14，用户批准|测试替身隔离到被测模块，移除 xdist 禁令；工厂全量启用 `-n auto`|`pytest.ini`、工厂根 `AGENTS.md`|已落地|
|L53|撤销证据 commit，恢复一 task 一 commit|`review_20261104` D01、用户裁定|撤销 L43 证据 commit，恢复一 task 一 commit；review 失效走 `recovery.md` 的 `amend`（内容未变）或 `finish-unwind`（`review_scope` 偏离）|`repo_task/{lifecycle,monitoring,recovery}.py`、`recovery.md`|已落地|
|L54|小 pending 走完整 task 过重；worktree 缺本地忽略文件|用户裁定（2026-11-05）|worktree 经 `.worktreeinclude` 软链被忽略本地文件并补 `info/exclude` 精确规则；小而低风险 pending 经 `pending-fix` 在 `main` 直修（每条一 commit）|`repo_task/worktrees.py`、`pending-fix`、`usage.md`|已落地|
|L55|模板同步与消费项目业务测试环境耦合|用户裁定（2026-11-06）|同步只执行模板 `contract` 测试，但始终校验 `testing.md` 存在性、策略配置与单块 bash 格式；`accept` 每次重读策略|`template_sync/{apply,transaction,cli}.py`、`sync.md`|已落地|
|L56|代码基座与主干规格来源混淆（Issue #90）|Issue #90|解耦 `diff_anchor` 与规格来源；主干 todo 为规格唯一权威，`spec_source_sha` 作为不可变字段贯穿生命周期、验证与 review 渲染|`repo_task/{store,integration,monitoring,lifecycle,render_review_prompts}.py`|已落地|
|L57|环境软链在尾斜杠规则下进入交付指纹（Issue #91）|Issue #91|`info/exclude` 写入不带尾斜杠规则；`_review_worktree` 与 `finish` 用 `git check-ignore --no-index` 阻断未忽略环境软链，保留合法代码软链|`repo_task/{worktrees,monitoring,lifecycle}.py`|已落地|
|L58|测试套件重复 Git 子进程与 Arrange 开销大|性能优化 P1–P4|Arrange 改用显式 `RepoContext` 领域 API；引入 `batch_cat_file` 批量读取与 `factory_tests` session 级种子仓高速复制|`repo_task/{git_ops,store}.py`、`factory_tests/support/`|已落地|
|L59|实体目录搬迁致路径变换与合并重命名冲突（Issue #92）|Issue #92|Task（`docs/tasks/`）、Pending（`docs/pending/`）、Spike（`docs/spikes/`）终生原位流转不进 `archive/`；交接固定单文件 `docs/handoff.md`；跨 task 核心资产按 `(mode, oid)` 严格拦截；`entity-storage` 内置迁移|`repo_task/`、`pending.py`、`spikes.py`、`entity_storage_migration.py`|已落地|
|L60|交付隐私门禁粒度与二进制策略分叉|`review_20261109`|曾统一 `scan_privacy_changes` 与 `privacy-audit`；整个路径隐私机制随后于 L79 彻底移除|已移除|已落地；被 L79 取代|
|L61|`finish` 半写入不可恢复、外部提交被误认领|`review_20261109`|持久提交事务 journal 记录逐步前后指纹与预期 index tree；提交认领核对阶段、唯一父提交与执行身份；`finish-unwind` 清理已认领事务|`repo_task/{commit_txn,lifecycle,recovery,monitoring}.py`|已落地|
|L62|迁移检测漏项、目标身份未验与运行期旧格式耦合|`review_20261109`|显式迁移转换源数据并通过运行期模型验收后写 `entity_schema.json`；早期逐项事务语义后收敛为整轮 `apply` 单 `FileTransaction`（见 `sync.md`）|`template_sync/`、`_id_scan.py`|已落地|
|L63|相邻 CLI 与格式化器隐式选择仓库|`review_20261109`|`pending`/`spikes`/`findings`/`md_format` 库调用显式传 `RepoContext`，CLI 支持 `--root`；删除 hook 改写全局身份|各对应脚本与 `hooks/pre-commit`|已落地|
|L64|状态行写入缺少宿主身份与渲染闭环|`review_20261109` + commit `e9a5170`|显式 `--session-id` 优先，未传时按宿主环境变量与 Kimi 祖先 PID 映射自动绑定/解绑；提供 `track_worktree.py render/resolve`，不改宿主 settings|`repo_task/{control,statusline,cli}.py`、`track_worktree.py`|已落地|
|L65|依赖错误压平、handoff 校验重复与原始字节哈希|`review_20261109`|`repo_task.handoff` 单点校验；依赖查询保留坏数据/查询失败/歧义诊断；核心资产按 Git clean/EOL 规范化 blob OID 比较|`repo_task/{handoff,integration,monitoring}.py`|已落地|
|L66|消费仓不入库私有文件无落点（与 `data/` 混淆）|用户裁定（2026-11-10）|新增仓库根 `local/`（gitignore，仅保留 `.gitkeep`）；`repo_cleanup` 不扫描不删除，worktree 默认不进入（需显式 `.worktreeinclude`）|`repo/{.gitignore,AGENTS.md}`、`repo_cleanup.py`、`usage.md`|已落地|
|L67|`task-from-pending` 未表达「转为 task」目标|用户提出（2026-11-10）|更名为 `pending-to-task`，同步 canonical skill、`registry.json`、`.opencode/commands/`、宿主软链与文档|`.repo_template/skills/pending-to-task/`、`registry.json`|已落地|
|L68|`repo-cleanup` 清理 `.scratch/` 与在用草稿保护|用户裁定（2026-11-10）|`scratch` 纳入默认清理类别，持控制面非阻塞锁；仅保护未关闭 pending 引用与未发布模板 issue 报告中 3 天内修改过的有主草稿|`repo_cleanup.py`、`repo-cleanup` / `template-issue-report` / `issue-handler`|已落地；公开 skill 入口已按 L98 移除|
|L69|自动解冲突以 `note` 子串认定上限调大「已授权」|`review_20261110` 第 8 项|维持一致性检查实现并修正文档表述：「用户批准后调大轮次上限」是 agent 流程约束，代码只核对记录一致性、不核验批准来源|`repo_task/integration.py`、`architecture.md`、`recovery.md`|已落地|
|L70|隐私门禁不阻断存量泄漏与 A07 冲突|`review_20261110` 第 14 项|当时裁定只阻断新增行并保留 `privacy-audit`；后随 L79 整体移除路径隐私门禁|已移除|已落地；被 L79 取代|
|L71|迁移备份恢复缺隔离消费仓回滚再迁移真实演练|`review_20261110` 第 33 项|否决额外演练：迁移恢复证据边界限定为代码路径与工厂 rollback 测试用例|[`reviews/review_20261110/adoption.md`](reviews/review_20261110/adoption.md)|已否决|
|L72|本机状态散落、worktree 与主仓状态混淆|2026-11-10 宏观改进 S4|主仓运行态统一迁入 `$GIT_COMMON_DIR/repo_template/`；worktree 执行上下文存私有 Git 目录；新增 `state-root` 迁移|`repo_task/context.py`、`state_root_migration.py`、`usage.md`|已落地|
|L73|模板与消费仓文件所有权不可机械判断|2026-11-10 宏观改进 S5|`AGENTS.md` 采用 `repo-template:begin/end` 两区整块替换；`.gitignore` 采用托管块；`conventions.md` 只留项目约定|`agents_merge.py`、`shared_files.py`、`conventions_migration.py`|已落地|
|L74|specs 归档、review 无界增长、ADR 单文件冲突|2026-11-10 宏观改进 S6|specs 取消归档改用 front matter（删除 `docs/specs_index.md`）；`docs/reviews/` 保留最近 5 个并由 pre-commit 守卫；ADR 拆为一条一文件；`repo-hygiene` 退役|`repo_task/specs.py`、`{specs,reviews,adr}_migration.py`、`hooks/pre-commit`|已落地|
|L75|task 实施与 spec 脱节，`finish` 重复跑测试|2026-11-10 宏观改进 S7|task 模板与 `preflight` 增加「关联 spec」校验；review prompt 注入关联 spec；`finish` 不重复执行 `test_cmd`|`task_template/task.md`、`repo_task/{specs,finalization}.py`|已落地|
|L76|`done` 未合并 task 缺公开入口，初始化步骤繁琐|2026-11-10 宏观改进 S8|`task-integrate` 公开；`task-merge` 改名 `task-combine`；补齐 `export_template.py --bootstrap`、`repo_sync.py healthcheck` 与 husky/lefthook 片段|`registry.json`、`skills/`、`export_template.py`、`healthcheck.py`|已落地|
|L77|产物文档掺杂审阅史，工厂测试平铺难定位|2026-11-10 宏观改进 S9|产物文档只陈述现行机制；`factory_tests/` 按 `docs/integration/review/state/support/sync/workflow` 分目录组织|`repo/.repo_template/docs/`、`factory_tests/`|已落地|
|L78|工厂笔记目录命名易与消费仓 `docs/` 混淆|用户裁定（2026-11-10）|`docs_repo/` 改名为 `factory_docs/`|工厂根 `AGENTS.md`、`README.md`、`factory_docs/`|已落地|
|L79|`finish` 路径隐私门禁误报测试合成家目录（Issue #93）|Issue #93、commit `fda80eb`（原追加时误重用编号 L72）|整体移除路径隐私检查机制：删除 `repo_task/privacy.py` 与 `privacy-audit`，摘除全部门禁调用与文档段落，不留旧消费仓兼容迁移|`repo/.repo_template/`、`repo/docs/blueprint/conventions.md`、`factory_tests/`|已落地|
|L80|`specs_index.md` 严格单表 schema（Issue #85）|Issue #85|曾由 `specs_index.py` 强制单表 3 列 schema 取代历史告警降级；后随 L74 废除 `docs/specs_index.md` 改用 spec front matter|已退役|已落地；被 L74 取代|
|L81|`goal` 快照拓扑缺失与旧说明文档残留（Issue #94、#95）|Issue #94/#95、commit `c237d9a`|`goal_queue.json` 升至 `version: 2`（含 `edges` 冻结拓扑）并加 `goal-snapshot` 迁移；新增 `retired-docs` 清理旧 `docs/{pending,findings}/README.md`|`goal_snapshot_migration.py`、`retired_docs_migration.py`、`sync.md`|已落地|
|L82|本地多 worktree 取号撞号与存量重复编号阻断同步（Issue #96）|Issue #96、commit `cfd8702`/`0ab0b42`/`f2d0986`|`t`/`p`/`d`/`s` 四类创建入口共用 `TASK_ID_LOCK_NAME`，统一扫描本地分支、远端跟踪分支、tag、可达历史、全部 worktree 磁盘与 index 最大占用号；`entity-storage` 合并旧总账并在单事务内对 `d`/`p`/`s` 一次性改号消重与更新精确路径引用|`_id_scan.py`、`entity_storage_migration.py`、`duplicate_ids_migration.py`、`sync.md`|已落地|
|L83|工具链最低 Python 3.14.7 单一契约与清除 3.9 包袱（Issue #97）|Issue #97、commit `8e1ace9`/`f4a1b2a`|新增 `scripts/_runtime.py` 单一定义 `PYTHON_VERSION` 并在入口导入前校验，移除全仓 `from __future__ import annotations` 与 3.9 兼容代码，保留 `export_template.py` 原始 `linkname` 手写受控解包；最低版本值后由 L86 升至 `3.15.2`|`scripts/_runtime.py`、`export_template.py`、`test_python_version.py`|已落地；被 L86 取代|
|L84|review 提示词渲染与证据收集依赖调用方 cwd（Issue #98、#99）|Issue #98/#99、commit `2f7fc65`–`5159b30`|`render_review_prompts.py` 仅按 `--tid` 经状态机与 ledger 注册分支定位唯一权威 worktree，提示词模板锁定自 `spec_source_sha`；消除门禁与取数对 cwd 的隐式依赖|`render_review_prompts.py`、`repo_task/`|已落地|
|L85|`pending` closed 终态无法纠正及引用更新缺口（Issue #100）|Issue #100、commit `2e48be6`/`502513b`|新增 `pending.py update-ref` 与 `pending.py reopen --to todo\|parked --reason ...`（保留原闭环记录并追加纠正审计）；明确误 `drop` 后 `task.py rewind` 撤回 `todo` 规程|`pending.py`、`usage.md`、`architecture.md`|已落地|
|L86|升级模板工具链最低 Python 版本契约至 3.15.2|commit `30dcfec`|`_runtime.py` 的 `PYTHON_VERSION` 升至 `"3.15.2"`，同步工厂根 `AGENTS.md`、`repo/README.md`、`usage.md` 与 `testing.md`|`scripts/_runtime.py`、`AGENTS.md`、`repo/README.md`、`usage.md`、`testing.md`|已落地|
|L87|`repo-cleanup` 误扫 `.pyd` 与 `scan`/`apply` 竞态（Issue #101、#102）|Issue #101/#102、commit `61b6c11`/`5441742`|`pycache` 类别不再误纳 `.pyd` 原生扩展（覆盖 `.pyc`/`.pyo`）；`repo_cleanup.py scan` 输出 `--plan-token` 候选身份凭证，`apply` 核验候选集、文件状态与参数一致否则零删除拒绝|`repo_cleanup.py`、`repo-cleanup/SKILL.md`|已落地；公开 skill 入口已按 L98 移除，脚本逻辑迁入 `repo_services/cleanup_service.py`|
|L88|Task 初始状态与耦合接口由 `backlog` 更名为 `todo`|commit `8f62c43`（2026-12-06）|task 四态统一为 `todo / active / done / dropped`；同步更名 `merge-todo`、`--allow-todo`、`rewind --to {todo,active}` 及看板 `summary.todo`；`workflow-schema` 自动将旧消费仓 `status: backlog` 迁移为 `todo`|`repo_task/`、`template_sync/`、全部现行 skill 与产物文档|已落地|
|L89|Pending 与 Task 并轨统一、全仓 ID 升级四位及 CLI/Skill 收敛|commit `1266944` 及本次重构|废除 `docs/pending/`、`pending.py` 与 `graph.py` / `graph_transaction/`；实体收敛为 `task`/`spike`/`finding` 三类（`entity_schema.json` v3）；Task 统一六态（`draft/parked/todo/active/done/dropped`）与双阶段双文件结构（`delivery_mode` 取 `standard` / `direct`）；全仓五类 ID 升定长四位（`0001~9999`，`0000` 为模板占位符）；`task.py` 精简为 20 个正交顶级命令 + 6 个 `recovery` 子命令；Skill 收敛为 10 公开 / 2 内部（废除 `task-schedule`、`task-combine` 与 `pending-*`，新增 `task-draft`、`task-bug`、`task-fix`）；同步期 `entity-storage` 单事务将存量 pending 按 Strategy 1 顺序迁入 `docs/tasks/tNNNN_{slug}/` 并写 `legacy_impl_sha` 保持血缘|`_id_scan.py`、`repo_task/`、`template_sync/`、`repo/.repo_template/skills/`、`usage.md`、`architecture.md`、`recovery.md`、`sync.md`|已落地|
|L90|Task Skill 2×2 正交重命名、`task-auto-run` 全仓清盘编排与 `model_invocable` 分层触发|用户裁定（2026-12-08）|原 `task-bug` 彻底并入 `task-draft-create`（含 `analysis-only` 模式）；重命名 `task-draft`→`task-draft-create`、`task-fix`→`task-draft-run`（准入务实化，允许低风险小文案/局部 UI 修正直修并同步 spec）、`task-create`→`task-todo-create`、`task-run`→`task-todo-run`；新增顶层全仓清盘编排 `task-auto-run`（无参扫 `draft` + 存量 `todo`，Step 0 只读四栏分流与一次确认 → Phase 1 主干直修 → Phase 2 统筹立项/淘汰/暂搁且无新产品歧义默认直通 → Phase 3 显式目标序列交 `task-todo-run` 串行执行并委托其统一询问 merge）；公开/内部总数维持 10/2。同步在 `registry.json` 引入 `model_invocable` 分层授权与结构化 YAML 校验：仅 3 个公开 `*-run` 入口与 2 个内部流程（配 `user-invocable: false`）同时在顶层设置 `disable-model-invocation: true`（Claude / OpenCode）并配 `agents/openai.yaml` `policy.allow_implicit_invocation: false`（Codex），其余 7 个公开 skill 开放自然语言触发（各流程写盘/提交/apply/merge/外发确认闸门保持有效）；全仓清除冗余 `metadata.opencode/autoinvoke`；保留 `.claude/skills/` 软链；CLI `plan`/`goal`/`board.js` 与报错指引同步切换至新命令名|`repo/.repo_template/skills/`、`skill_registry.py`、`repo_task/{plan,goal,control,lifecycle,cli,worktrees}.py`、`view_static/board.js`、`usage.md`、`architecture.md`、`repo/AGENTS.md`、`test_contract_suite.py`、`factory_tests/`|已落地；被 L91 部分取代|
|L91|v4 工作流实证瘦身与端到端实景验效重构|跨仓执行记录审计、用户裁定（2026-12-14）|（1）彻底下线退役资产：删除 `goal` 子系统与 `goal_queue.json`、本地 Web 看板（`view --serve` / `view_server.py` / `view_static/` / `scripts/package.json`）、`repo_state.py`、`task-preflight` 公开 skill、`.claude/skills/` 软链树、Kimi PID/Claude 环境变量探测、`docs/archive/reviews/` 及 13 个 pre-v3 一次性历史迁移模块；（2）升级实体协议至 **v4**（`entity_schema.json` version 4），`docs/specs/*.md` 收敛为 `slug`/`status` 双键，任务关联下沉至 `progress.md` front matter `spec` 单向声明并由 `task.py specs` 动态聚合（取消 `specs_index: not_applicable` 手写豁免），新增 `v4-cleanup` 内置迁移；（3）验证分层与实景黑盒强化：`testing.md` 升级为 `## full_gate_cmd` + `## live_verify_guide` 双章节契约，实施期按模块运行靶向测试与关联静态检查、全量回归下沉至 `task-integrate` 链尾合入前一次执行、双轴 Reviewer 禁止并发重跑重构建，凡触及运行时行为均须按 `live_verify_guide` 执行真实端到端验效并在 `.scratch/e2e_{tid}/` 留存客观证据（`read_verification_summary` 拒绝空泛黑盒声明，Reviewer 对 mock/单测冒充黑盒判 `TICK-VOID` + `FAIL`）；（4）新增 `task.py rebase` 原生重定基、支持 `todo`/`active` 批量 `task.py edit <tids...> --review-limit/--verify-limit`、`render_review_prompts.py` 派审前四项冻结门禁、PASS+minor 旁支草稿收敛铁律、`task-auto-run`/`task-draft-run`/`task-todo-run` 前置治理文档白名单自动归位、Antigravity CLI 显式调用守卫校验与 `md_format.py` 表格内联代码管道符 `\|` 自动转义及无损守卫（关闭 [`audits/md_format_table_pipe_bug_20261210.md`](audits/md_format_table_pipe_bug_20261210.md)）|`repo/.repo_template/`、`repo/{AGENTS.md,README.md,.gitignore}`、`repo/docs/blueprint/testing.md`、`factory_tests/`|已落地|
|L92|新增任务池综合分析入口 `task-analyze`|用户裁定（2026-12-18）|新增公开自然语言入口 `task-analyze`，与 `task-draft-create` / `task-todo-create` / `task-auto-run` 分工并只引用共享规则不嵌套调用：按用户提示词综合分析当前全部 `draft` 与 `todo`，默认不分析 `parked`（按提示词判断是否纳入且不代表复活）；bug 查根因，支持仅分析不落盘；先给出整合后的产品方案与技术方案，逐轮讨论冲突、资源缺口，单项缺资源可由用户明确暂缓/排除下游后继续，全部澄清并经用户明确确认后才更新任意合法 task（含修改 `todo`、暂搁/淘汰、`draft` 或 `parked` 升格 `todo`、自动新建新需求或新 bug 的 `draft`）并提交；必须在主仓默认分支执行，前置仍为 `draft`/`parked` 时不得将下游留作可执行 `todo`，`promote` 后再写依赖、`drop` 前清引用，仅对获批 Markdown 路径运行 `md_format.py`，失败即停不提交；完成后汇报落实结果及与确认方案差异，不实施代码、默认不展开代码细节|`repo/.repo_template/skills/{task-analyze,task-draft-create,task-todo-create}/`、`registry.json`、`usage.md`、`architecture.md`、`repo/README.md`、`factory_tests/`|已落地|
|L93|首版 2027-01-02 重构计划与执行提交失效|用户裁定（2027-01-02）|放弃提交 `ea30e5d`–`b7e42c1` 共 13 个提交并将 `main` 重置到 `812ffe6`；首版计划归档为 `Abandoned`；以 [`architecture_reset_plan_20270102.md`](architecture_reset_plan_20270102.md) 作为后续架构重置计划，按领域模型先行、真实模块边界、行为契约测试、机械门禁与数据安全顺序重新实施；旧提交仅保留于备份标签 `archive/refactor-attempt-20270102`，不得作为实现基础|`factory_docs/archive/refactor_plan_20270102.md`、`factory_docs/architecture_reset_plan_20270102.md`、`main`|已落地|
|L94|架构重置阶段 6 文档测试去脆弱化与历史证据清理|用户裁定（2027-01-02）|将 `test_orchestration_docs.py` 改为结构化契约（registry/frontmatter、命令参数与章节锚点），删除整句中文断言；按反向引用扫描删除无当前引用且无审计/决策价值的历史推导、临时 meta、旧 fixture 与未使用 package 文件，保留 Git 历史与仍被引用证据；更新 README/计划状态|`factory_tests/docs/test_orchestration_docs.py`、`factory_docs/`、`factory_tests/`|已落地|

|L95|架构重置阶段 1–5、7 裁决与落地|架构重置计划阶段 1–7、独立审阅（2027-01-02）|冻结分层映射并完成根脚本依赖倒置：`md_format.py`→`repo_persistence/markdown_format.py`、`_id_scan.py`→`repo_persistence/id_scan.py`、`export_template.py`→`repo_services/export_template_service.py`、`skill_registry.py`→`repo_services/skill_registry.py`、`repo_cleanup.py`→`repo_services/cleanup_service.py`，根脚本保留薄 CLI；Task 纯状态机 `require_transition` 接入 promote/park/revive/drop/finish/rewind/start；统一 `git_common_dir`、`_git` 与 `visible_markdown_lines` 单一实现；新增 `architecture_guard.py`（相对导入/包初始化/动态加载/旧包与根脚本回导）、`code_line_limit.py`（覆盖无后缀 hook 与未跟踪文件复用）与 `link_check.py`，并接入 `pre-commit`；usage 明确最小复制依赖为 `task.py` + `_runtime.py` + 四个分层包|`repo/.repo_template/scripts/`、`repo/.repo_template/hooks/pre-commit`、`repo/.repo_template/docs/usage.md`、`factory_tests/`|已落地|
|L96|独立审阅 13 项缺陷修复|独立审阅（2027-01-02）|修复 legacy-state 损坏/软链/非对象预检阻断与迁移保留原 `template_source`；Review 解析器严格 fail-closed（仅 `## Findings` 规范标题、唯一严重度行、拒绝表格/错轴/错层级/重复 ID）；领域异常单一定义；Review 服务移除独立 CLI 入口；finish/integrate 透出 `review_format`、`review_format_detail`、`blocking_findings`；行数门禁修复工厂根 hook 漏检；架构守卫补齐相对导入、旧包全层与动态加载；计划声明与实现对齐；重复实现归一；结构文档测试恢复；清理无用导入、EOF、命名笔误与冗余判断|`repo/.repo_template/`、`factory_tests/`、`factory_docs/`|已落地|
|L97|Review 报告格式收紧为唯一规范并拒绝旧格式|独立审阅（2027-01-02）|只接受 `## Findings` 下规范标题 `### {tid}_{code|test|gen}_fNNNN - 标题` 与唯一紧跟的 `- 严重度：critical|important|minor`；表格 finding、非 Findings 标题、错轴/错层级、重复 ID 与重复严重度均判格式无效并 fail-closed；`reviewed_scope` 同样拒绝反引号/加粗/列表前缀/缩进代码等旧写法；不保留旧格式兼容，消费仓存量旧报告需人工改写后重审|`repo/.repo_template/scripts/repo_persistence/review_document.py`、`repo/.repo_template/docs/review_prompts/`、`repo/.repo_template/docs/usage.md`、`repo/.repo_template/tests/`|已落地|
|L98|移除 `repo-cleanup` 公开 skill 并内部化为 cleanup 服务|架构重置计划阶段 6、独立审阅（2027-01-02）|移除公开 skill / registry / 软链 / OpenCode 命令入口；`repo_cleanup.py` 业务逻辑迁入 `repo_services/cleanup_service.py`，根脚本保留薄 CLI；`usage.md` 与 `repo/AGENTS.md` 保留内部调用说明与 plan-token 确认凭证|`repo/.repo_template/scripts/{repo_cleanup.py,repo_services/cleanup_service.py}`、`repo/.repo_template/skills/`、`repo/.repo_template/docs/usage.md`、`repo/AGENTS.md`|已落地；取代 L68/L87 的公开 skill 入口|
|L99|恢复文档结构回归并补齐旧包名扫描|独立审阅（2027-01-02）|恢复 task-work 在 FAIL 后撤回全部 AC 勾选的结构锚点检查与分发文档禁止「证据 commit」检查；旧包名扫描由仅匹配带点前缀改为词边界匹配 `repo_task` / `template_sync`，覆盖 `import repo_task` 与 `from template_sync import` 形式|`factory_tests/docs/test_orchestration_docs.py`|已落地|

## 未闭环

|议题|当前阻塞或待办条件|
|---|---|
|跨仓库/跨会话统一 task 服务|早期遗留备忘 #3 提出，待用户决定是否需要；L1、L59 与 L72 已消除单仓并发写冲突与状态散落，优先级低|
|L16 finding `category` 结构化统计|已裁决方向但未进模板与脚本；当前审阅信噪比由 L2、L17 与 L51 门禁控制|
|L24 skill 与文档单一权威持续收敛|L36、L39、L77 已完成主干收敛；`repo/AGENTS.md` 与 `usage.md` 之间的目录状态摘要仍需防止后续扩写漂移|
|L25 `full` / `single` 分级效果跨项目复测|`analysis` 样本来自单一项目，待在更多非 Electron 消费仓统计 PASS 率与回归轮次|

## 历史专项核验记录（只读证据快照，不作现行规范）

以下各节保留特定演进节点的核验基线、测试计数与当时处理记录，供审计追溯；凡涉及旧文件名（如 `specs_index.md`、`decisions.md`）、旧状态名（`backlog`）、已移除机制（`privacy.py`、`repo_hygiene.py`）或旧 Python 版本（`3.9`、`3.14.7`）的内容均已被上方「总账」对应 successor 条目取代，不得作为现行实现依据。

### 123.md 核验与处理（2026-10-24T01:03:18+08:00，对应 L39）

> 现行状态说明：下表 M-01 中「同步事务运行项目 doctor/test/blackbox」已被 L55 取代；H-03 中 `merge-backlog` 与归档表述已被 L59、L88 取代。

|编号|当时核验结论|当时落地处理|
|---|---|---|
|H-01|存在；rsync 复制忽略文件|`export_template.py` 只导出指定 commit，拒绝 tracked secret 与本机状态，校验软链|
|H-02|父子调用契约冲突存在|父流程直接读取 canonical 正文；`registry.json` 定义角色与调用边，隐藏内部 OpenCode 命令|
|H-03|存在；来源依赖被删除|图合并原子收缩子图，继承外部前置、下游改指去重、环与所有权检查|
|H-04|存在；原 identity 可被多会话接续|ledger 内原子 `claim` `owner_id`，接管比较原 owner 并要求确认已停止|
|H-05|存在；自举/prep 不属于 apply 基线|移除自覆盖与 `prep`；直接运行来源脚本，取 Git archive 快照并纳入 `FileTransaction`|
|H-06|存在；工厂根/URL 示例不可执行|统一解析 `product`/`checkout`，显式传入 `--consumer`/`--source`|
|M-01|存在；默认 contract 可被误当业务验证|引入显式 `verification_policy` / `verification_notes`（同步侧执行项目门禁部分后由 L55 移除）|
|M-02|存在；active 无合法升级入口|`review-upgrade` 仅允许 `single -> full`，纳入指纹使旧 PASS 失效|
|M-03|单机边界属取舍；恢复缺口存在|`sync_manifest` / `sync_policy` / `sync_state` 分离；严格 `done` `ledger import`；补恢复与降级文档|
|M-04|存在；tid 序可能违背依赖，`COMPLETE` 含未 merge|默认队列复用依赖拓扑；`goal-check` 分列 `execution_complete`、`integrated`、`awaiting_merge`|
|M-05|存在；回滚、归档和调用图漂移|机械恢复以持久日志为准；`skill_registry.py` 生成入口与调用表|
|M-06|存在；转办/修复混淆，spec/spike 缺收尾门禁|`pending` 区分 `transferred/resolved/obsolete/duplicate`；`finish` 检查关联 spec 与 spike 闭环|
|M-07|支持边界缺失|`usage.md` 补充宿主、系统与工具版本边界|
|M-08|内部入口遗漏与初始化判据缺失|明确公开入口与内部流程分层；`repo/README.md` 补充最短工作路径与初始化完成判据|

当时全量验证基线：`553 passed`（补充归档备注契约后 `562 passed`）；Claude 与 OpenCode 字段语义对照官方文档核验（[Claude skills](https://code.claude.com/docs/en/skills)、[OpenCode skills](https://opencode.ai/docs/skills/)）。

### 2026-10 缺陷核验与 Python 3.9 阶段快照（已被 L74、L83、L86 演进）

> 现行状态说明：下表中「历史索引异常仅告警」先后被 L80、L74 取代；「Python 3.9 作为最低版本」已被 L83（`3.14.7`）及现行 L86（`3.15.2`）废止。

|报告项|当时核验与修复快照|
|---|---|
|finalization `d1`/`s1` 与代码块假阳性|复用 fenced Markdown 解析，识别至少三位规范 ID 与显式 docs 路径，排除代码块|
|spike 决定字段空格/冒号|统一容忍中英文冒号、水平空白及列表符，真实引用缺失仍阻断|
|agents-file 逆向覆盖原则|从固定模板快照缓存原则后再合成，消除执行顺序依赖|
|历史 task 目录连带阻断|仅强校验当前 `tid` 闭环（索引告警逻辑后随 L74 移除）|
|同步验证父子进程锁死锁|锁支持同线程重入；验证子进程对同一 Git common dir 控制面写入立即失败并回滚|
|`graph.split` 跨平台路径|改为 `Path.name` 与 `as_posix`，移除手工路径切分|
|`execution_context` 只判 ledger 非空|锁内校验 `(tid, attempt, execution_id)` 与最新 ledger 一致，不一致输出 `runtime_mismatch`|
|共享锁文件写后加锁|POSIX 在 OS 锁内初始化；Windows 从私有 inode 原子发布锁文件|
|Python 3.9 阶段兼容（已作废）|当时应要求兼容 3.9（全量 `599 passed`）；后于 L83 彻底移除兼容包袱，现行契约为 L86 Python `3.15.2`|

### L56–L59 与 L83 阶段全量实测基准快照（2026-11-08 至 2026-11-17）

> 现行状态说明：以下仅保留关键重构节点的实测性能与用例规模基线；其中 L59 初版的 `docs/archive/{reviews,specs}`、`repo_hygiene.py`、`docs/runtime/` 与 `backlog` 命名已被 L72、L74、L88 取代，L83 的 Python `3.14.7` 已被 L86（`3.15.2`）取代。

1. **2026-11-08（L56、L57、L58 落地）**：全量用例由 `1055`（`255.77s`）增至 `1098`（`1097 passed, 1 skipped`），耗时降至 `179.29s`。
2. **2026-11-08（L59 初版落地）**：契约子集 `367 passed`（`13.52s`）；工厂全量 `1175` 用例（`1174 passed, 1 skipped`，`203.27s`）。
3. **2026-11-17（L83 Issue #97 审查复核后）**：契约子集 `385 passed`（`30.50s`）；工厂全量 `1674 passed`（`535.74s`）。
