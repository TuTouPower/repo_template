---
name: task-work
description: 内部实施流程（仅父流程读取，禁止模型自动触发）：task-todo-run 读取正文后在登记 worktree 实施、完成靶向测试、端到端实景黑盒验效与独立 review，止于一个实现 commit。
disable-model-invocation: true
user-invocable: false
---

# task-work

在已登记的 task worktree 中完成一个 task，止于 `finish` 提交的一个实现 commit。主仓 `run-begin`、`run-close` 和 merge 由 `task-todo-run` 负责。项目骨架与状态权威见 `AGENTS.md`；工具链写权和调用契约见 `.repo_template/docs/usage.md`。

## 组合契约

仅用户显式授权入口或 `registry.json` 已登记父流程可执行；作为子流程时由父流程直接读取本正文，原样传递 `tid`、`owner_id`、写域与授权，不扩大授权。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 输入与写域

必填四位 `tid`（`tNNNN`）与本会话 `owner_id`；主仓 ledger 的 claim 必须一致（`run-begin` 已领取）。attempt 与 execution_id 由脚本从 worktree 私有 Git 目录的 `repo-task-execution.json` 解析，不手动传递。当前目录、分支和 worktree ownership 必须一致。若实施期主仓先合入了基线修复，可在自身 worktree 运行 `task.py rebase {tid} [--onto <ref>] --owner-id {owner_id}` 原子前移 `diff_anchor`，无需 `rewind` 拆现场。

只写当前 task 的实现、测试、文档、新增旁支 `draft` task / `finding`、`.scratch/e2e_{tid}/` 实景证据和当前 task 文件（`handoff.json` 由 `finish` 生成，不手写）；不写主仓控制面，不 merge、不 push、不清理自己的 worktree，不修改或删除任何存量非 owner task 目录。

## 三道硬门禁

### 1. 靶向测试与关联静态检查

先确认 `docs/blueprint/testing.md` 的 `verification_policy=project_configured`（模板默认即停止）。实施与 review 修复期**不强制每轮重跑全量 `full_gate_cmd` 或生产打包**，也**不跑** `.repo_template/tests` 模板契约自测；由实施 Agent 按本次改动模块自主选择最小相关单测与关联类型/lint 检查，确保代码或测试每次变化后均重跑通过（全量回归与生产构建下沉至 `task-integrate` 链尾合入主干前统一跑 1 次）。严禁改了可测代码却跳过靶向测试，或通过弱化断言、mock 掉被测逻辑、就地改旧测试预期制造假绿。

### 2. 端到端实景黑盒验效（Live E2E Verification）

按 `docs/blueprint/testing.md` 的 `## live_verify_guide`，站在真实用户或外部调用方入口**针对本次修改目标执行真实运行态端到端验效**（Web 改动启动真实服务并用浏览器实操、桌面应用构建/启动隔离实例并用 Computer Use 操控真实窗口、CLI/后端启动真实进程喂真实输入、移动端/硬件经 ADB 或串口实测）。

- **严禁以 mock/jsdom 单测通过代替端到端实景验效**；仅纯文档变更可声明「无运行时变更（纯文档）」。
- **客观证据落盘**：将实测截图、无障碍树快照或真实进程输出日志保存至 `.scratch/e2e_{tid}/`，并在 `progress.md` 的 `- 黑盒：` 写清「运行载体 + 端到端操作步骤 + 观测结果」，在 `- 证据：` 下逐行列出相对文件路径（缩进四个空格，每项用反引号包裹，见 `.repo_template/docs/usage.md`）。项目配置了 `live_verify_guide` 且交付含非文档变更时，`finish` 会要求非空列表并逐项核对文件；`run-close --result done` 清理 worktree 前会自动将该目录归档至主仓 `.scratch/e2e_{tid}/attempt_{attempt}/`。
- **物理受限诚实停机**：遇系统锁屏（`screen_locked`）、真机未解锁/断连或操作必然抢占用户前台焦点时，严禁静默降级为单测放行，保留已完成代码与靶向单测现场并暂停向用户汇报所需解锁或授权。失败修复并重验，达到 `verify_limit` 停止并报告。

### 3. 独立 review

实施或 reviewer 发现鉴权、迁移、协议等风险扩大时，在自身 worktree 用 `task.py edit {tid} --review-level full --reason ...` 将 `single` 升 `full`（不得降级，升级后旧 review 失效）。派审前必须先运行 `render_review_prompts.py --tid {tid}`（内置派审前冻结门禁：强制校验全部 `AC-NNNN` 已勾选 `- [x]`、`md_format.py --changed --check` 零漂移、无未分类 `??` 文件、新增旁支 `draft` 零占位符），再按现役宿主标准姿势派发独立 reviewer：

- **OpenCode**：通过原生子会话任务工具派发只读审阅子代理；若子代理无文件写入权限，由其返回完整审阅报告 Markdown，主会话原样写入 `{task_dir}/review_*.md`（不得删改 verdict 或 finding）；
- **Antigravity CLI**：通过 `invoke_subagent` 派发具备写文件能力的 `self` 子代理（在 prompt 中严格限定只写 `{task_dir}/review_*.md`，不使用无写权的只读 `research` 子代理落盘报告）；
- **Codex**：通过独立审阅子代理或独立无头会话基于渲染出的 prompt 写出 `{task_dir}/review_*.md`（若子代理为严格只读沙箱，则原样返回完整 Markdown 由主会话落盘至 `{task_dir}/review_*.md`）。

Reviewer 负责静态审代码、审测试断言真伪并核查 `.scratch/e2e_{tid}/` 实景黑盒证据，**不在 worktree 内并发重跑全量测试或重构建**。

- **PASS + minor 收敛铁律**：当全部评审轴均已判 `verdict: PASS`（所有 AC 均为 `TICK-VALID`，无 `critical`/`important`）且仅剩非契约 `minor` 建议时，**严禁再修改受 `review_scope` 保护的交付文件**（避免击穿已通过的指纹引发多轮死循环）；一律用 `task.py add --draft` 新建合法旁支草稿，在 `progress.md` 处置表标 `遗留 -> tNNNN` 直接 `finish`。
- **FAIL / INCOMPLETE**：review 判 FAIL 且随后要修改交付内容时，先把 `task.md` 全部 `AC-NNNN` 撤回为 `- [ ]`，修复并重跑靶向测试与实景黑盒，逐条重新打勾，再重新冻结渲染派下一轮 review；只补报告或处置表、不改交付内容的 INCOMPLETE 不撤回。达到 `review_limit` 停止并报告（需追加上限时经用户批准用 `task.py edit {tid} --review-limit <N> --reason ...`）。`done` 后 `review stale` 按 `recovery.md` 的 review 修复处理，禁止 `rewind` / `resume`。

## 实施

1. 读取 `task.md`、`progress.md`、`AGENTS.md`、项目约定和现有现场，运行 `task.py preflight {tid} --owner-id {owner_id}`。`UNVERIFIED-SPIKE` 先实验并将标记改写为结论；一次性实验仅写 `.scratch`，若建立正式 spike，须记录 `sNNNN`、补全 report/finding/采纳结论与后续说明并用 `spikes.py complete` 原位闭环，随后加 `--require-verified` 重跑 preflight。
2. 对可测试行为默认先建失败测试或复现证据；实现 AC，依次通过靶向测试、关联静态检查与端到端实景黑盒验效（证据落 `.scratch/e2e_{tid}/`），验证通过后在 `task.md` 就地勾选 `- [x]`。
3. 逐项检查长期文档：触及长期需求规格时，用 `task.py edit {tid} --spec <slug>` 登记（可逗号分隔多个 active spec，见 `task.py specs --json`）并按需更新对应 spec 正文；不触及长期规格留空 `spec: ""` 即可（无需手写 `not_applicable`）。同步更新过时的 blueprint、guides 或 README。
4. 派审前冻结准备：先在 `progress.md`「收尾报告 / 验收与验证」填妥实际的 `- 测试：`、`- 黑盒：` 与 `- 证据：`（含文件 SHA-256，均绑定进 `review_scope` 指纹，派审 PASS 后不可再改）；运行 `git ls-files --others --exclude-standard` 检查未跟踪文件，把临时调试脚本移入 `.scratch/`，对所有交付新文件执行 `git add -N -- <path...>` 使其进入 diff，运行 `md_format.py --changed` 消除格式漂移并执行 `git diff --check`，再运行 `render_review_prompts.py --tid {tid}` 校验冻结门禁并派发独立 review。该命令总是把当前 prompt 同步到任务 worktree 的 `.scratch/review_prompts/`，reviewer 只读取该目录；stdout 是同一份内容展示。
5. 对范围外重要问题或 `PASS` 后的 `minor` 建议：在当前 worktree 内用 `task.py add --slug <slug> --title <title> --draft [--kind entry|bug]` 新建纯旁支 `draft`（填妥 `## 背景` 并清除占位符）；可复用技术事实用 `findings.py new` 抽取。
6. review 通过后更新 `progress.md` 的实施笔记、Review 处置表（每条 `遗留` 的 `fix_ref` 须指向本次随交付暂存的新建旁支 `draft` 或既有未闭环任务），并核对「收尾报告 / 验收与验证」验证摘要（`- 测试：`、`- 黑盒：`、`- 证据：`、`- review：`；其中测试、黑盒与证据已在步骤 4 冻结，本步仅补齐 `- review：` 与结果摘要）。
7. 暂存全部交付文件（`git add` 实现、测试、文档、旁支新建 `draft`、finding 等；`git add -N` 不算暂存；owner task 目录由 `finish` 自行处理），提交说明写至仓外或 `.scratch/` 临时文件，运行 `task.py finish {tid} --owner-id {owner_id} --message-file {path}` 原子提交唯一实现 commit。期间不手写 `handoff.json`、不手动 `git commit`。

## 完成

交给 `task-todo-run`：`tid`、分支与最终 commit SHA，附靶向测试、端到端实景黑盒证据、review、旁支新建 `draft` / finding 和 worktree 摘要。
