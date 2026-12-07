---
name: task-work
description: 内部实施流程：task-run 读取正文后在登记 worktree 实施并完成 review，止于一个实现 commit。
disable-model-invocation: true
user-invocable: false
metadata:
  opencode/autoinvoke: "false"
---

# task-work

在已登记的 task worktree 中完成一个 task，止于 `finish` 提交的一个实现 commit。主仓 `run-begin`、`run-close` 和 merge 由 `task-run` 负责。项目骨架与状态权威见 `AGENTS.md`；工具链写权和调用契约见 `.repo_template/docs/usage.md`。

## 组合契约

仅用户显式授权入口或 `registry.json` 已登记父流程可执行；作为子流程时由父流程直接读取本正文，原样传递 `tid`、`owner_id`、写域与授权，不扩大授权。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 输入与写域

必填四位 `tid`（`tNNNN`）与本会话 `owner_id`；主仓 ledger 的 claim 必须一致（`run-begin` 已领取）。attempt 与 execution_id 由脚本从 worktree 私有 Git 目录的 `repo-task-execution.json` 解析，不手动传递。当前目录、分支和 worktree ownership 必须一致。

只写当前 task 的实现、测试、文档、新增旁支 `draft` task / `finding` 和当前 task 文件（`handoff.json` 由 `finish` 生成，不手写）；不写主仓控制面，不 merge、不 push、不清理自己的 worktree，不修改或删除任何存量非 owner task 目录。

## 三道硬门禁

### 项目测试

先确认 `verification_policy=project_configured`，`verification_notes` 写明适用门禁和不适用理由；模板默认或未定义策略即停止。运行 `docs/blueprint/testing.md` 定义的相关测试、lint、类型和构建检查。代码或测试在通过后变化，应重跑相关检查。不得通过弱化断言、mock 掉被测逻辑或只改预期制造假绿。

### 黑盒验证

`docs/blueprint/testing.md` 的 `blackbox_verify` 章节正文不是「无」时必须执行，并触达用户或调用方可观察行为。失败后修复并重验；达到 `verify_limit` 停止并报告。黑盒为「无」必须由项目明确选择并记录替代验收，不能继承未确认模板默认，更不能伪写通过。

### 独立 review

实施或 reviewer 发现鉴权、迁移、协议等风险扩大时，在自身 worktree 用 `task.py edit {tid} --review-level full --reason ...` 将 `single` 升 `full`；不得降级，升级后旧 review 失效。按 `review_level` 渲染 prompt 并派 reviewer（reviewer 负责审查代码质量并独立复核实施 Agent 的 `AC-NNNN` 打勾真实性）。最终报告必须 PASS、finding（`{tid}_{axis}_fNNNN`）全部处置且 `reviewed_scope` 对应最终内容；FAIL 修复后重审，INCOMPLETE 按 checker 的 `next_action` 补报告、处置或重审。review 判 FAIL 且随后要修改交付内容时，先把 `task.md` 全部 `AC-NNNN` 撤回为 `- [ ]`，修复后重跑测试与黑盒，逐条重新打勾，再派下一轮 review；只补报告或处置表、不改交付内容的 INCOMPLETE 不撤回。reviewer 不改 `task.md`。达到 `review_limit` 停止并报告。review 后改交付内容（新增纯旁支 `draft` task / `finding` 除外）必须重新 review。`done` 后 `review stale` 按 `recovery.md` 的 review 修复处理，禁止 `rewind` / `resume`。

## 实施

1. 读取 `task.md`、`progress.md`、`AGENTS.md`、项目约定和现有现场，运行 `task.py preflight {tid} --owner-id {owner_id}`。`UNVERIFIED-SPIKE` 先实验并将标记改写为结论；一次性实验仅写 `.scratch`，若建立正式 spike，必须记录 `sNNNN`，补全 report、现存 finding（`dNNNN`）、采纳结论、`后续 task: tNNNN` 或无需后续理由，并用 `spikes.py complete` 原位闭环；改写后加 `--require-verified` 再跑 preflight，严格 PASS 后再实施。无 spike 时 `finish` 内含同一严格 preflight，不必提前重复。
2. Agent 自主决定阅读、调试和实现顺序。对可测试行为，默认先建立失败测试或复现证据；不适用时在实施笔记简述原因。
3. 实现 AC，依次通过项目测试和黑盒门禁；验证通过后在 `task.md` 验收标准中就地将对应条目勾选为 `- [x]`。
4. 逐项检查 finalization：累积或更新 `docs/specs/<slug>.md` 的 front matter `tasks`（四位 `tNNNN`）；废弃 spec 只置 `status: retired`，不迁移目录；不适用时在 `progress.md` 明确理由（`- specs_index: not_applicable: 具体原因`）。查看候选列表运行 `task.py specs --json`。更新因实现而过时的 blueprint、guides、README 或接口文档。派审前用 `git ls-files --others --exclude-standard` 找出本 task 新文件，剔除无关、临时和 `.scratch/` 内容后，对明确路径执行 `git add -N -- <path...>`，使新文件进入 reviewer 可见的 diff；若存在本地环境软链，须通过 `.worktreeinclude` 或精准忽略规则排除，未被忽略的环境软链会阻断 review 指纹与 `finish`；合法代码软链须作为交付物保留；然后完成最终 review。
5. 收尾前检查新增调试输出、临时文件和未解释 TODO，运行项目定义的 lint/format/typecheck，并执行 `git diff --check`。检查方式按技术栈选择，不使用通用固定 grep。
6. 对实际遇到且不属于本 task 的重要问题，或处置 review 产生的 `遗留` finding：在当前 worktree 内直接运行 `task.py add --slug <slug> --title <title> --draft [--kind entry|bug]` 新建纯旁支 `draft` 任务（`docs/tasks/tNNNN_{slug}/{task.md, progress.md}`，填妥 `## 背景` 并清除 `t0000`/`AC-0000`/`{...}` 占位符）；可跨 task 复用的已验证技术事实用 `findings.py new` 抽取。禁止在非 owner 目录放 `handoff.json`/`review_*.md` 或修改任何已有非 owner 任务目录。
7. 更新 `progress.md` 的实施、review 结果和结果摘要；`## Review 处置` 中每条最终为 `遗留` 的 finding，其 `fix_ref` 必须指向本次随交付暂存的新建旁支 `draft` 或既有未闭环任务（`draft`/`parked`/`todo`/`active`，不能指向本 task 自身）。在「收尾报告 / 验收与验证」填写 `- 测试：`、`- 黑盒：`、`- review：` 三行实际验证摘要，不得为空或「待执行时填写」；`finish` 据此生成 `handoff.json`。
8. 暂存全部交付文件：`git add` 实现、测试、文档、旁支新建 `draft` task、finding、specs 等本 task 改动（`git add -N` 不算暂存）；owner task 目录由 `finish` 自行处理。无关或临时文件删除或移入 `.scratch/`。把实现 commit message 写入仓外或 `.scratch/` 的文件。
9. `task.py finish {tid} --owner-id {owner_id} --message-file {path}` 完成校验（含 `遗留` `fix_ref` 目标存在性与交付检查）、原位写 `done`（`delivery_mode: standard`）、机器生成 `handoff.json`（`follow_up_tasks` 收录本次暂存新增草稿与已校验 `遗留` 目标，`findings` 收录暂存新增 finding）并提交唯一实现 commit；集成由 `task-integrate` 完成。前置检查失败不写入，提交失败则回滚 `finish` 自身写入，修复后重跑；中断或回滚失败按 `recovery.md`「finish 回滚语义」处理。期间不手写 `handoff.json`、不手动 `git commit`、不创建正式中间 commit。

## 完成

交给 `task-run`：`tid`、分支与最终 commit SHA，附测试、黑盒、review、旁支新建 `draft` task / finding 和 worktree 摘要。已提交后的 review 修复按 `recovery.md` 处理；停止时报告门禁、所需输入和恢复入口。
