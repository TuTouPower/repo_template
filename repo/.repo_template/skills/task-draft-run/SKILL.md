---
name: task-draft-run
description: 仅在用户显式输入 /task-draft-run 时调用，禁止自然语言隐式自动触发。在主仓默认分支直修小而低风险的 draft task：复现、TDD 靶向测试、端到端实景黑盒验效，经 task.py finish --direct 生成 direct 回执并单次提交闭环。
disable-model-invocation: true
---

# task-draft-run

在主仓默认分支（如 `main`）直修小而低风险的 `draft` 态 task（`status == draft`），每条经 `task.py finish <tid> --direct` 原子完成 `done[direct]`、`handoff.json` 与唯一修复 commit `fix: {摘要} (tNNNN)`。不升 `todo`、不建 worktree、不进独立 review；超出准入的条目跳过并建议走 `task-todo-create tNNNN`（或 `/task-auto-run` 统一清盘）。

## 组合契约

仅用户显式 `/` 入口或 `registry.json` 已登记父流程（`task-auto-run`）可执行；作为子流程时由父流程直接读取本正文，原样传递参数、队列与授权，不扩大授权。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 授权与队列

- **显式 `tNNNN` 列表**：执行范围严格锁定为给定条目，按 `tNNNN` 升序。通过 `task.py list --json` 确认目标同时满足 `status == draft` 和 `source == main`。其它状态报告并跳过或拒绝。
- **无参数调用**：从 `task.py list --status draft --json` 选取 `source == main` 的条目，按 `tNNNN` 升序。
- `source` 为 `worktree` 或 `branch` 的旁支草稿列为待合入，报告 `read_at`，合入主干后再纳入直修。
- **独立启动**：开始前列出队列（`tNNNN`、`kind`、`title`）并向用户确认；若工作区仅含前置治理资产白名单内未提交文档（如刚新建的 `draft` / `review` / `spike` / `finding`），一并说明在确认后先前置归档提交再逐条直修；同意即授权队列内每条的直修与单次 `finish --direct` 提交，不逐条询问。不 push。
- **由 `task-auto-run` 调用**：直接执行父流程已获用户授权的直修子队列，不重复确认队列；同样不 push。

## 准入

每条轮到时按当前主干现场判定：

- **状态合法**：当前有效状态必须为 `draft`，且问题仍在（已过时、已覆盖时跳过并建议 `task.py drop`）。
- **改动小且低风险**：不涉及安全、鉴权、资金、并发、持久化迁移、协议兼容、架构或对外接口契约变更、复杂跨模块状态流转，不新增依赖。明确的小文案、局部 UI 或小范围局部行为修正可纳入直修。
- **根因清楚**：若为 `kind: bug` 且根因尚未落到可验证机制，跳过并建议先经 `task-draft-create` 完成根因分析。

不满足准入时跳过该条，报告原因并建议走 `task-todo-create tNNNN` 正规立项，继续下一条。

## 流程

每条开始前主仓 `git status --short` 必须完全干净（若独立启动时存在白名单前置治理资产，须在队列确认后先行单独提交一次前置治理 commit，再开始首条直修）；存在业务代码脏改动时立即停止并报告，不 stash、不覆盖。

1. 读 `docs/tasks/tNNNN_{slug}/{task.md, progress.md}`、`AGENTS.md`、`docs/blueprint/conventions.md` 与相关代码；在 `.scratch/` 最小复现。
2. **TDD 修复与靶向测试**：可测行为先写失败测试再修复。确认 `docs/blueprint/testing.md` 的 `verification_policy` 为 `project_configured`（否则停止），运行与本次改动相关的靶向单测与关联类型/lint 检查（触及构建配置时补跑构建；不跑 `.repo_template/tests`）。
3. **端到端实景黑盒验效**：按 `docs/blueprint/testing.md` 的 `## live_verify_guide`，凡触及运行时代码、界面、CLI/API 或配置，必须拉起真实运行载体针对本次修复点完成端到端实测并将客观证据存入 `.scratch/e2e_{tid}/`（严禁以 mock/jsdom 单测冒充黑盒；纯文档直修写「无运行时变更（纯文档）」；遇锁屏/真机未解锁/抢焦点必须暂停请求解锁或授权）。
4. 检查新增调试输出与临时文件，运行项目 lint/format，执行 `git diff --check`，Markdown 用 `md_format.py --changed`。
5. 长期文档闭环：若触及长期需求规格，用 `task.py edit {tid} --spec <slug>` 登记并同步更新对应 spec 正文；未触及长期规格保持 `spec: ""` 即可（无需手写 `specs_index: not_applicable`）。
6. 原位填写 `docs/tasks/tNNNN_{slug}/progress.md`（保持 `task.md` 草稿形态不变，绝不事后补写伪造契约区与 AC）：
    - `## 实施笔记` 追加简明修复与验证记录；
    - `## 收尾报告 / ### 验收与验证` 填写 `- 结果：全部满足`、`- 测试：<实际靶向测试与静态检查命令及结果>`、`- 黑盒：<真实运行载体 + 端到端操作与观测结果，或纯文档声明>`、`- 证据：`（下方缩进四个空格，逐行用反引号列出相对 `.scratch/e2e_{tid}/` 的文件路径，见 `.repo_template/docs/usage.md`）、`- review：无（delivery_mode=direct，跳过独立审阅）`、`- AC 判定：草稿直修不适用`；
    - `### 结果摘要` 填写修复要点。
7. 将本次修复涉及的代码、测试、docs 与 `docs/tasks/tNNNN_{slug}/` 等全部明确路径 `git add`（**禁止 `git add -A`**；临时文件与实景证据留 `.scratch/` 不得暂存）；将提交说明（首行格式 `fix: {摘要} ({tid})`）写入仓外或 `.scratch/` 临时文件。
8. 运行 `task.py finish {tid} --direct --message-file {path}`：脚本在单事务中完成门禁核验、改 `status=done` 与 `delivery_mode=direct`、机器生成含 `base_sha` 的 `handoff.json`，并创建唯一提交 `fix: {摘要} ({tid})`。提交失败即回滚自身写入，修复后重跑；若提交已落盘但因消费仓自动格式化钩子导致落盘 tree 漂移，按 `recovery inspect {tid}` 核验提交内容与测试无误后运行 `task.py recovery txn-clear {tid} --accept-tree-drift --reason <核验说明>` 审计清理（勿手工删除 `.git/` 私有目录）。

## 停止

- 测试、实景黑盒或格式门禁无法闭环：停止整个队列，保留现场，报告失败命令、关键输出和已做改动，不擅自回退。
- 需要解锁设备/桌面、密钥、账号、外部环境或产品决策：停止整个队列并说明所需输入。
- 用户指定停止。

队列结束或停止时报告：已修复条目（`tNNNN` 与 commit SHA）、跳过条目与原因、停止点与剩余队列。

## 边界

只写本条修复涉及的代码、测试、文档、`.scratch/e2e_{tid}/` 与当前 `draft` 条目；不建 worktree、不改其它 task、不手写 `handoff.json` 或绕过 `finish --direct`。修复中发现的范围外新问题用 `task.py add --draft` 新建登记，不混入当前修复 commit。
