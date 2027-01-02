# 消费仓如何使用 repo_template

多会话接管与恢复见 `recovery.md`；模板同步、升级与降级见 `sync.md`。

## 工具链路径与写权

写权归属列声明路径的写入责任与时机；具体步骤见对应 skill 或文件内注释。

|路径|用途|写权归属|
|---|---|---|
|`docs/tasks/tNNNN_{slug}/`|task 需求规格、草稿/缺陷定义、进展与评审证据|终生在 `docs/tasks/` 原位流转（`draft / parked / todo / active / done / dropped`），不进 `archive/`。`task.md`、`progress.md`、`handoff.json`、`review_*.md` 属于受保护核心资产，禁止跨 task 篡改（worktree 内仅允许纯新增旁支 `draft`）|
|`docs/specs/<slug>.md`|需求级 spec；front matter 仅含 `slug/status`|task 收尾时在 task `progress.md` 用 `task.py edit {tid} --spec <slug>` 单向声明关联并同步更新 spec 正文；废弃置 `status: retired`，不迁移目录|
|`docs/spikes/sNNNN_{slug}/`|技术 spike 报告与实验代码|终生在 `docs/spikes/` 原位流转（`active / completed / superseded`），不进 `archive/`|
|`docs/findings/dNNNN_{slug}.md`|技术发现|在 `docs/findings/` 递增保存已验证技术事实，不进 `archive/`|
|`docs/handoff.md`|当前项目交接快照（人类上下文）|固定单文件维护当前焦点与交接上下文，不进 `archive/`（历史由 Git 提交保存）|
|`.repo_template/docs/task_template/`|task 文件模板（非工作项）|只改模板本身|
|`$GIT_COMMON_DIR/repo_template/tasks_audit.log`|状态回退审计（append-only）|`task.py rewind`、`recovery unwind` 与 `rewind_failed` 恢复分支经 `append_audit` 独占 append，禁止 agent 手动修改|
|`$GIT_COMMON_DIR/repo_template/ledger.jsonl`|attempt 控制面（append-only；仅主仓）|`run-begin` / `run-close` / `rewind` / `recovery resume` / `recovery reopen` 记录执行与撤回，`integrate` 写 `integrated`；`recovery ledger-tail` 只读；禁止手工编辑。身份解析与恢复命令见 `recovery.md`|
|`.repo_template/docs/review_prompts/`|review prompt 模板|改审查标准时更新|
|`.repo_template/docs/spike_report_template.md`|spike 报告模板|只改模板本身|
|`.repo_template/skills/`|模板内置 skill 正文（单向硬同步镜像，严禁放项目业务 skill）|仅模板演进时修改；同步覆盖并清理已退役模板 skill（预检阻断镜像内未知自定义目录，防硬同步误删）|
|`.agents/skills/`|模板 skill 软链与消费仓自有项目 skill 目录|模板 skill 维护指向 `.repo_template/skills/` 的软链；消费仓自有业务 skill 直接建为 `.agents/skills/<name>/` 真实目录，同步器原生识别为消费仓独有并永久保留|
|`.opencode/commands/`|公开 skill 的 opencode `/` 触发器（由 SKILL.md description 生成，调 `skill` 工具执行）|只读（改 SKILL.md 后重跑 `link-skills`）；手写命令保留|
|`.repo_template/scripts/`|模板自带工具链：`task.py`（20 个正交顶级命令，业务在 `repo_domain/`、`repo_persistence/`、`repo_services/`、`repo_cli/`），另含 `findings.py` / `spikes.py` / `repo_sync.py` / `repo_cleanup.py` / `export_template.py` / `md_format.py` / `skill_registry.py` / `code_line_limit.py` / `architecture_guard.py` / `link_check.py` 等 CLI/工具适配器|仅模板演进时修改；复制或维护必须保留 `task.py`、`_runtime.py` 与完整四个分层包；其余根脚本只调用分层包实现|

内部清理工具：`.repo_template/scripts/repo_cleanup.py` 不再提供公开 skill；先运行 `scan` 查看候选与 `--plan-token`，核对保护路径后以相同类别/`--keep` 运行 `apply --plan-token`，候选或内容变化零删除拒绝。
|`../{repo}_{tid}/`（仓库外）|标准通道 task 工作副本（git worktree）|`run-begin` 在主仓默认分支执行，保留主仓未提交改动；实施、测试、review、`finish`/`drop` 只在自身 worktree 执行；worktree 私有 Git 目录保存 `repo-task-execution.json` 执行上下文，不入库。`finish` 机器生成 `handoff.json`（不手写）并提交实现 commit；`run-close` 在主仓收尾与清理，`integrate` 负责合并；本地 `.env` 与 `.worktreeinclude` 命中的忽略路径软链回主仓|
|`.worktreeinclude`|task worktree 本地文件接管清单（gitignore 语法）|消费仓自有；初始化时随模板复制示例，同步不覆盖|

## 命令执行约定与 CLI 结构

本文与 skill 中的 `task.py`、`repo_sync.py` 等均指消费仓根下 `.repo_template/scripts/` 中的同名脚本，统一通过 `uv run --project .repo_template/tooling --locked python .repo_template/scripts/<脚本名>` 调用；参数先查该子命令 `--help`。维护/控制面命令与直修 `finish --direct` 在主仓执行，标准 task 实施命令在已登记 worktree 执行。`{tid}`、`{sid}`、`{did}` 等取实际四位条目，不原样执行占位示例（`t0000`、`AC-0000` 等保留为模板占位符，真实条目拒绝使用）。

`task.py` 收敛为 **20 个正交顶级命令**：

- **生命周期（7 个）**：`add`（支持 `--draft --kind entry|bug` 与 `--spec`）、`edit`（支持更新标题/依赖/冲突/关联 `--spec`，以及主仓 `todo` 多 `tid` 批量调增 `--review-limit/--verify-limit --reason`，与 `active` 期自身 worktree 单任务调增上限或升级 `--review-level full --reason`）、`promote`（`draft -> todo`，支持 `--scaffold` 原位追加契约骨架）、`park`（`draft -> parked --reason`）、`revive`（`parked -> draft`）、`drop`（非终态 -> `dropped --resolution obsolete|duplicate|combined|rejected --reason`）、`rewind`（`active -> todo`；`dropped -> draft|todo`）。
- **执行、门禁与合并（7 个）**：`preflight`（只接受 `todo`/`active`）、`run-begin`、`rebase`（`active` 分支安全变基最新默认分支并推进 `diff_anchor`）、`review-status`、`finish`（standard worktree 事务提交，或 `--direct` 主仓默认分支 `draft` 直修单提交）、`run-close`、`integrate`（自动识别 `standard` `done` 单体分支或线性链尾）。
- **只读查询、规划与视图（5 个）**：`list`（默认输出有效状态，支持 `--status` 与 `--ref`）、`show`、`plan`、`view`（终端文本视图）、`specs`（`[--all] [--json]`，从 task `progress.md` 的 `spec` 动态反查关联任务）。
- **灾难恢复命名空间（1 个）**：`recovery`（`inspect` / `resume` / `unwind` / `reopen` / `txn-clear` / `ledger-import` / `ledger-tail`，详见 `recovery.md`）。

脚本与命令示例按 POSIX 环境书写（Linux/macOS/WSL/Git Bash）；Windows 原生 shell 下 `python3`/`command -v` 等不可直接用，经 WSL/Git Bash 执行或换成等价调用。运行前核对目标目录和 `git status --short`，保护已有改动；非零退出先检查报错与现场，不盲目重复写操作。

## task 状态读取与双阶段文档

task 状态读取优先级：登记 worktree → 未合并 task 分支 ref → 主干，`task.py list` 默认按此优先序只读输出**真实有效状态**与来源（`--ref` 读分支快照）。列表包含主干尚未收录的旁支草稿，每个编号显示一次。`read_at` 给出 worktree 绝对路径或分支名，主仓来源在 JSON 中为 `null`。`task.py show <tid>` 优先读取当前工作区；从主仓查找尚未合入的草稿时，按列表来源定位。旁支草稿合入主干后进入执行队列。`task.py list --status corrupt` 按损坏条目显示来源与诊断。Task 终生在 `docs/tasks/tNNNN_{slug}/` 原位流转，六态为 **`draft` / `parked` / `todo` / `active` / `done` / `dropped`**，无物理搬迁归档机制：

- **`task.md`**（纯业务内容，无 front matter）：采用两阶段前缀模型：
    - 草稿/直修形态（`draft` / `parked` / `done[direct]`）：仅包含 `# Task spec` + `## 背景`（普通草稿为 `- 来源` / `- 内容`，缺陷草稿 `kind: bug` 为 `- 现象` / `- 影响` / `- 根因` / `- 测试缺口` / `- 线索`）。禁止为直修条目事后伪造契约区与 AC。
    - 完整契约形态（`todo` / `active` / `done[standard]`）：原位保留 `## 背景`，追加标准 `## 契约区`（含至少一条 `AC-NNNN` 与可测试性声明）和 `## 上下文区`（含 `未知契约清单`；关联 spec 在 `progress.md` front matter `spec` 单向声明）。`promote --scaffold` 从草稿无损扩写骨架。
- **`progress.md`**（唯一状态元数据与过程日志）：包含全六态共用的 19 个模板常驻键（加历史同步回填可选键 `created_at_source` 共 20 个允许键，含 `tid`、`kind`、`delivery_mode`、`resolution`、`note`、`spec` 等）及固定三段正文（`## 实施笔记` / `## Review 处置` / `## 收尾报告`）。`done[standard]` 与 `done[direct]` 共用 `## 收尾报告` 生成机器回执 `handoff.json`，其中 `delivery_mode` 严格区分是否经过独立 review。
- **`dropped` 与差异化 `rewind`**：`drop` 强制记录 `--resolution`（`obsolete | duplicate | combined | rejected`）与非空 `--reason`。误 `drop` 后可用 `task.py rewind {tid} --reason "..."` 审计撤回：无完整契约草稿仅能撤回 `draft`，具备合格完整契约且通过创建有效性校验时可撤回 `todo`（默认按契约完整性自动判定，可用 `--to` 显式校验）。`done` 不可回退；review 失效的修复按 `recovery.md` 处理。

## task worktree 本地文件

`run-begin` 把主仓任意层级（跳过依赖、缓存与产物目录）的 `.env` 软链进 task worktree；主仓根有 `.worktreeinclude` 时，另把其命中且确被 `.gitignore` 忽略的文件或整目录软链到同相对路径，用于本地配置、证书、容器数据等不入库但测试必需的内容。未被忽略的未跟踪文件、已入库文件与 `.git` 不链接；仓库根 `local/` 默认不链接，需要时在 `.worktreeinclude` 显式声明 `/local/` 或其子路径；worktree 已有同名路径时跳过。`.gitignore` 以 `/` 结尾的规则（如 `node_modules/`）只匹配目录、不匹配同名软链，脚本对这类链接在 Git 公共目录 `info/exclude` 的托管块追加锚定规则（如 `/node_modules`），保证链接在 worktree 中仍被忽略。清理、`drop`、`rewind` 只删除脚本创建的软链，不触及主仓目标。

环境声明与软链规则：若开发者在 worktree 手工建立环境软链（例如软链到外部 `node_modules`），未被 `.gitignore` 或 `info/exclude` 忽略的环境软链会在 review 指纹与 `finish` 门禁阻断，应纳入 `.worktreeinclude` 或精准规则排除；合法相对代码软链正常 `git add` 纳入交付指纹。不含 `.venv` 可编辑安装目录等主仓绑定的配置；docker compose 隔离或复用由 `COMPOSE_PROJECT_NAME` 控制。

## 命名与格式

- `AGENTS.md`、`README.md` 是工具入口例外。
- **全仓四位 ID 契约（`0001~9999`，`0000` 占位）**：
    - **Task 编号**：`t0001`~`t9999`（模板占位 `t0000`）。目录 / 分支 / finding / worktree：`docs/tasks/{tid}_{slug}/`、`{tid}_{slug}`、`{tid}_{axis}_fNNNN`（`axis` 为 `code|test|gen`）、`../{repo}_{tid}`。
    - **Spike 编号**：`s0001`~`s9999`（模板占位 `s0000`）。目录 `docs/spikes/sNNNN_{slug}/`，由 `spikes.py new` 分配，终生在 `docs/spikes/` 原位表达 `active / completed / superseded`。
    - **Finding 编号**：`d0001`~`d9999`（模板占位 `d0000`）。文件 `docs/findings/dNNNN_{slug}.md`，由 `findings.py new` 分配，递增沉淀技术事实。
    - **验收标准编号**：`AC-0001`~`AC-9999`（模板占位 `AC-0000`）。单 task 内顺序分配、唯一、删除不复用。
    - **评审发现编号**：`{tid}_{axis}_f0001`~`f9999`（模板占位 `t0000_code_f0000`）。单 task 单轴跨轮续编。
    - 以上任意类别达到 `9999` 后拒绝分配（不溢出 5 位数）；任何三位（如 `t001`、`AC-001`、`f001`）、五位或非模板中残留的 `0000` 均由校验器与提交 hooks 拒绝。
- 全局互斥编号：`task.py add` / `findings.py new` / `spikes.py new` 共用 `$GIT_COMMON_DIR` 的 `TASK_ID_LOCK_NAME` 排他锁，锁内扫描本地所有分支、已保存远端跟踪分支、tag、可达历史、全部登记 worktree 磁盘与 index，取该类别最大已占编号加 1；进入过历史的编号永不复用。
- **实体身份与创建时间**：`entity_schema.json`（**version 4**）只声明 `task`、`spike`、`finding` 三类实体，task 只认 `progress.md` / `task.md`，finding 认 `{entry}.md`，spike 认 `report.md`。`handoff.json`、`review_*.md` 不定义实体身份。三类实体创建命令写入一次 `created_at`（带时区 ISO 8601），`created_at_source` 仅用于历史同步迁移回填（`git-backfill` / `ledger-backfill` / `fs-mtime`）。
- AC 勾选与 Review 核验：`AC-NNNN` 创建时均为 `- [ ]`，验证通过后由实施 Agent 就地改为 `- [x]`，Reviewer 在「AC 复验方式」逐条判 `TICK-VALID` / `TICK-VOID`，`task.py review-status` 机械阻断未打勾或 `TICK-VOID`；`finish` / `integrate` 检查全部 AC 已勾完成。
- Review finding 规范：报告只接受 `## Findings` 下 `### {tid}_{code|test|gen}_fNNNN - 标题` 标题与唯一一行 `- 严重度：critical|important|minor`；`progress.md` 处置表最后一轮状态为 `遗留` 的 critical/important finding 强制 FAIL（不能由 `verdict: PASS` 覆盖），`已修` 与 `撤回` 不阻断；缺处置或格式非法为 INCOMPLETE。
- Markdown 嵌套缩进 4 空格，禁止 tab；统一用 `md_kx`（`md_format.py`）+ `.md_kx.toml` 维护 `compact` 表格。`.repo_template/hooks/pre-commit` 与 `commit-msg` 只读拦截格式漂移、非法 ID 形状、无效 merge 来源、架构导入/行数上限与 Markdown 断链，使用 `repo_sync.py install-hooks` 安装；消费仓自定义 `pre-commit` 钩子亦应保持只读并避免改写 `md_kx` 管理的 Markdown，否则会造成 `finish` 事务落盘 tree 漂移（人工核验后可用 `recovery txn-clear --accept-tree-drift --reason ...` 审计清理）。`pre-commit` 检查暂存内容，`repo_sync.py healthcheck` 检查当前工作区。受管 `task.md` 和 `docs/handoff.md` 必须是普通文件；前者保留 `# Task spec` 和 `## 背景`，后者保留非空内容。已有 `progress.md` 时，自检会报告缺失的 `task.md`。
- `prettier` 豁免路径与 `sync.md` 一致：`/.repo_template/`、`docs/**/handoff.json`、`.opencode/package.json`、`.opencode/package-lock.json`。
- front matter 注释独占整行；权威写入统一通过 `repo_persistence.markdown.atomic_write_text`（tmp + fsync + `os.replace`）。

## skill 调用

用户入口与内部流程以 `.repo_template/skills/registry.json` 为唯一角色和调用图来源。下表由 `skill_registry.py --write` 生成，无参数执行校验。内部流程不生成 OpenCode `/` 命令；宿主可能仍展示其文件，展示不代表执行授权。

<!-- skill_registry:start -->

|skill|角色|触发方式|
|---|---|---|
|`repo-template-sync`|用户入口|自然语言 / `/` 入口|
|`repo-template-sync-core`|内部正文流程|仅父流程读取|
|`task-analyze`|用户入口|自然语言 / `/` 入口|
|`task-auto-run`|用户入口|仅显式 `/` 入口|
|`task-draft-create`|用户入口|自然语言 / `/` 入口|
|`task-draft-run`|用户入口|仅显式 `/` 入口|
|`task-integrate`|用户入口|自然语言 / `/` 入口|
|`task-todo-create`|用户入口|自然语言 / `/` 入口|
|`task-todo-run`|用户入口|仅显式 `/` 入口|
|`task-work`|内部正文流程|仅父流程读取|
|`template-issue-report`|用户入口|自然语言 / `/` 入口|

|父流程|子流程（直接读取 canonical 正文）|
|---|---|
|`task-auto-run`|`task-draft-create`|
|`task-auto-run`|`task-draft-run`|
|`task-auto-run`|`task-todo-create`|
|`task-auto-run`|`task-todo-run`|
|`task-todo-create`|`task-draft-create`|
|`task-todo-run`|`task-work`|
|`task-todo-run`|`task-integrate`|
|`repo-template-sync`|`repo-template-sync-core`|

<!-- skill_registry:end -->

父流程直接读取 `.repo_template/skills/{child}/SKILL.md` 执行正文，禁止通过原生 Skill 工具嵌套调用。只接受注册调用边，主路径传 `tid`、`owner_id`、写域与授权；`attempt` / `execution_id` 仅在 recovery 显式指定 exact identity 时传。父流程授权不扩大，缺少所需授权时停止；`analysis-only` 不含立项或 commit，merge 必须另行授权。触发分层以 `registry.json` 的 `model_invocable` 为唯一权威：仅 3 个公开执行入口（`task-auto-run` / `task-draft-run` / `task-todo-run`）与 2 个内部流程（`task-work` / `repo-template-sync-core`，另带 `user-invocable: false`）同时在 `SKILL.md` 顶层设置 `disable-model-invocation: true`（OpenCode）、在 `description` 明确声明仅允许显式 `/` 调用（Antigravity CLI）并在 `agents/openai.yaml` 设置 `policy.allow_implicit_invocation: false`（Codex）禁止自动触发；其余 7 个公开 skill 允许自然语言或 `/` 入口触发（模型中自动加载 skill 不得跳过流程内的写盘、commit、apply、merge 或外部发布确认闸门）。

CLI/reviewer 接口与 skill 调用图分开：创建有效性用 `preflight {tid} --creation`；执行就绪用 `preflight {tid} --allow-todo`，执行期严格验证用 `preflight --require-verified --owner-id ...`。reviewer 只读，`review-status` 的 PASS/FAIL/INCOMPLETE 和 `next_action` 是机械判定，不授予写权。

多会话 `owner_id`、claim、接管与 `task.py recovery` 诊断、`review_limit` / `verify_limit` 上限见 `recovery.md`。

在 `progress.md`「收尾报告 / 验收与验证」中，`- 黑盒：` 记录运行载体、操作和观测结果。`- 证据：` 单独占一行，子项缩进四个空格，每项用反引号包裹一个相对 `.scratch/e2e_{tid}/` 的文件路径。

```markdown
- 黑盒：在真实 CLI 导入两条记录，导出后逐项核对一致。
- 证据：
    - `import.log`
    - `截图/导出结果、详情 1.png`
```

启用 `live_verify_guide` 且交付含非文档变更时，标准交付与直修均须列出证据。纯文档可留空。每项须唯一、非空且为普通文件，禁止绝对路径、目录、软链、跨任务引用、反斜杠与反引号。正文中的路径不参与解析。两种通道均将已声明路径及 SHA-256 写入 `handoff.json` 的 `evidence` 映射。标准通道派审前冻结列表与文件内容，修改后重新评审。`run-close` 核对工作区文件，清理后 `integrate` 核对主仓 `.scratch/e2e_{tid}/attempt_{attempt}/` 归档，集成前须保留原文件。

review 指纹绑定实际交付内容（包含当前 task 的 spec、新文件、mode 与软链变化，并单向排除 worktree 内纯新增的合法旁支 `draft` 目录），不随暂存、提交改变；`handoff.json` 的 `review_scope` 记录 `finish` 时的指纹，最终提交必须与之一致。`run-close` / `integrate` 对 `standard` `done` 成员从最终提交重算同一指纹。`done` 后 review 失效处理见 `recovery.md`。

## 数据迁移与工具边界

消费仓旧布局与旧 schema（含历史 `docs/pending/` 并轨与 3 位升 4 位）升级规程统一见 [sync.md](sync.md)「apply 内置迁移」。

Git 原生 `integrate` 的内容校验依赖 `git merge-tree --write-tree --name-only`，最低要求 Git 2.38；工具会在执行 `git merge --no-commit` 前检查，版本不足时不会留下 pending merge。

## workflow 示例

1. **全仓自动清盘最快路径**：通过 `task-draft-create` 持续记录 `draft`（或 `park`）与排查 bug 根因 → 先用 `task-analyze` 按提示词综合分析任务池、讨论产品/技术方案与资源并在确认后统一更新 task（支持仅分析不落盘），或直接运行 `/task-auto-run` 一次性盘点分流全部 `draft` 与存量 `todo`（未提交的合法治理立项文档如 `draft`/`todo`、review、spike、finding、spec、decision、handoff 会先自动单提交归位）：确认一次分流表后自动先在主干直修低风险 `draft`（`task-draft-run` + `finish --direct`）、再统筹淘汰/聚合/立项重装 `draft`（`task-todo-create`）、无新产品歧义时默认直通串行跑完存量及新晋升 `todo`（`task-todo-run`），收尾统一询问 `task-integrate` 合并。
2. **原子入口按需单步执行**：只直修指定轻草稿用 `/task-draft-run tNNNN`；只做立项排期不开工用 `task-todo-create`；`task.py plan` / `task.py view` 后一个或多个会话跑固定队列用 `/task-todo-run`（仅接受 `todo` / 待恢复 `active`）。标准通道为主仓 `run-begin` → `render_review_prompts.py --tid {tid}` / worktree 内 `preflight` / `task.py review-status` / `finish` → 主仓 `run-close --result done` → 授权后 `task-integrate`（依次运行三个独立命令 `task.py integrate {tid}` → `task.py integrate {tid} --verify` → `task.py integrate {tid} --continue`，自动识别单体/链尾；`direct` 模式不进入待合并清单）。`render_review_prompts.py` 每次把当前结果同步到任务 worktree 的 `.scratch/review_prompts/`，stdout 与该目录内容相同，reviewer 以该目录为唯一文件来源。主干前移导致基线过期时可在 worktree 执行 `task.py rebase {tid} --owner-id ...`。阻塞或失败用 `run-close --result blocked|failed`。

### `.repo_template/scripts/` 使用示例

```bash
uv run --project .repo_template/tooling --locked python .repo_template/scripts/task.py --help        # 20 个正交子命令与参数
uv run --project .repo_template/tooling --locked python .repo_template/scripts/findings.py --help    # 技术发现（dNNNN）
uv run --project .repo_template/tooling --locked python .repo_template/scripts/spikes.py --help      # 技术 spike（sNNNN）
```

## 支持边界

|维度|契约|
|---|---|
|系统|macOS、Linux 的 POSIX/Bash 路径；WSL/Git Bash 须自行验证软链与 shell，原生 Windows 全流程未验证|
|基础工具|Python 3.15.2+、Git 2.38+、Bash；测试与 Markdown 工具由 `.repo_template/tooling/pyproject.toml` 和 `uv.lock` 锁定|
|工厂测试|工厂全量 pytest，消费默认 contract 不运行全部 Git 集成场景|
|Antigravity CLI|原生加载 `AGENTS.md` 与 `.agents/skills/`；通过 `SKILL.md` `description` 中的显式调用守卫约束仅 `/` 触发的执行入口|
|OpenCode|原生读取 `.agents/skills/` 与顶层 `disable-model-invocation: true`（等价 `autoinvoke: false`，从模型自动发现列表隐藏；公开 `/` 命令经 `link-skills` 薄层按 ID 加载）。OpenCode 原生允许模型已知 ID 时显式按工具加载，因此各执行入口与内部流程正文仍保留写域与显式授权守卫|
|Codex|原生读取 `.agents/skills/`；通过 `agents/openai.yaml` 的 `policy.allow_implicit_invocation: false` 禁止隐式自动触发（仍支持用户显式 `$skill-name` 调用；不解析 `SKILL.md` 的 `disable-model-invocation`）|
|可选能力|后台子代理不支持时顺序执行；hooks 需显式 install-hooks|
|网络|本地固定来源可离线同步；URL clone/fetch 与 GitHub issue 需要网络及用户现有凭据|

## 状态行绑定与执行范围

状态行绑定优先使用显式 `--session-id <宿主真实会话ID>`；未传时，`run-begin`、`recovery resume` 与 `run-close` 自动读取宿主环境变量（依次为 `ANTIGRAVITY_CONVERSATION_ID`、`OPENCODE_SESSION_ID`），缺失时跳过绑定；执行权仍用独立 `--owner-id`。绑定记录保存在 `$GIT_COMMON_DIR/repo_template/statusline_workdir.jsonl`，解析时核对当前 ledger 身份。`run-close` 自动解除会话绑定。

渲染端与手动绑定继续通过 `.repo_template/scripts/track_worktree.py render|resolve|bind` 调用。

## 长期文档与证据闭环

- `docs/specs/<slug>.md` 的 front matter 仅允许 `slug` / `status` 两个键，多余字段一律拒绝：`slug` 必须等于文件名并匹配 `^[a-z][a-z0-9_]*$`，`status` 只允许 `active` / `retired`。任务与 spec 的关联统一在各 task `progress.md` front matter 的 `spec` 字段单向声明（逗号分隔的 active spec slug，无关联时为空字符串 `""`，可用 `task.py edit {tid} --spec <slug>` 维护）。`task.py specs [--all] [--json]` 只读扫描全部 task 反查派生关联清单。`finish`（含 `--direct` 与标准模式）只校验非空 `spec` 引用的每个 slug 均为有效 active spec，不再要求空关联任务手写 `specs_index: not_applicable`。
- 正式 spike 的 `report.md`、`docs/findings/dNNNN_*.md`、采纳决定与后续 `tNNNN`/无需后续理由由 `finish` 与 `spikes.py complete` 共用检查；一次性 `.scratch` 实验不创建正式 `sNNNN`。
- `docs/reviews/review_*` 以最近 5 个为上限，超出的旧目录由 `apply` 内置 `reviews` 迁移清理；`pre-commit` 在新增 review 目录超限时阻断。项目交接固定在 `docs/handoff.md` 单文件快照。

Python 3.15.2 是模板脚本最低版本，由 `.repo_template/scripts/_runtime.py` 的 `PYTHON_VERSION` 单一定义；所有 CLI 入口在文件顶部（业务导入之前）校验，低于该版本时明确提示并退出。测试与 Markdown 工具通过 `uv run --project .repo_template/tooling --locked` 提供，命令不依赖全局 PATH 上的 pytest 或 md_kx。
