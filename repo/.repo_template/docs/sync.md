# 模板同步与升级

`repo-template-sync` 的配置与恢复步骤。日常任务用法见 `usage.md`，执行恢复见 `recovery.md`。

## AGENTS.md 同步分区协议

`AGENTS.md` 用 `<!-- repo-template:begin -->` / `<!-- repo-template:end -->` 分两区：`begin` 之前的项目区原样保留；`begin`/`end` 之间的模板区由同步整块替换；`end` 之后不得有内容。消费仓须已处于 v3+ 两区结构；若缺少完整标记，`apply` 会拒绝覆盖，请先按模板手动补齐两区标记（或先升至 v3）后再执行同步；不支持软链 `AGENTS.md`。

`.gitignore` 使用 `# repo-template:begin` / `# repo-template:end` 托管块：`apply` 整块替换块内模板规则，块外消费仓规则保留。

## apply 内置迁移

`apply` 是同步与迁移唯一写入口。从固定来源 product 运行来源脚本，指定 `--consumer`、`--source`、`--checkout`；先 `status` / `plan` 只读展示迁移明细、删除清单与数据阻断项，再运行：

```bash
python3 "$product/.repo_template/scripts/repo_sync.py" --consumer "$consumer" --source "$source" --checkout "$checkout" apply --expected-commit "$commit"
```

一次同步只开一个 `FileTransaction`，覆盖全部待迁移路径、模板同步路径与 common 状态文件。固定顺序为：

`legacy-state → v4-cleanup → reviews → retired-hooks`

随后同步模板树（含自动清理已下线的 `task-preflight` 等宿主软链、`.claude/skills/` 与 `.opencode/commands/` 退役命令）、格式化本次变更 Markdown、校验迁移收敛、spec 与实体契约、项目验证策略和模板契约测试。任一步失败整体回滚，不保留已完成迁移。同步先持控制面锁、再持公共 ID 锁。

开始前主仓工作区与暂存区必须完全干净（含未跟踪文件，忽略文件除外）；来源 clean 且 SHA 与 `plan` 一致；无登记 worktree、无未合入旧 task 分支、无未结束同步或遗留 `graph_transaction` 事务；`md_kx` 可用。

## 技能目录所有权与防误删护栏

`.repo_template/`（含 `.repo_template/skills/` 与 `registry.json`）属于模板到消费仓的**单向硬同步镜像**：模板内置 skill 由同步器强制覆盖，历史已退役模板 skill 由同步器按预期清理。消费仓自有的项目业务 skill **严禁**放入 `.repo_template/skills/`，必须作为真实目录直接放在 `.agents/skills/<skill-name>/`（同步器原生识别为 `consumer_only` 永久保留；`.opencode/commands/` 下不带自动生成标记的手写命令同样原样保留）。

为防止消费仓误将自有业务 skill 放入 `.repo_template/skills/` 后被硬同步静默删除，`status` / `plan` 会显式标出镜像内不在目标模板源中的目录；`preflight` / `apply` 对既不在目标模板源、也不属于模板历史退役名单的未知目录执行 **fail-closed 阻断**，须先将其迁出为 `.agents/skills/<name>/` 真实目录并清理旧软链与自定义注册表条目后再同步。

## v4 升级与清理迁移（`v4-cleanup`）

现行工具链要求消费仓先处于 v3（`entity_schema.json` `version: 3`；更早的 v1/v2 一次性历史迁移模块已退役，需先用 v3 版本升级后再升 v4）。`v4-cleanup` 在同一 `FileTransaction` 与全局 ID 锁内完成 v3 → v4 升级：

1. **升级实体协议版本**：将 `.repo_template/entity_schema.json` 升级至 `version: 4`。
2. **清理退役控制面与备份产物**：移除已下线的 `@state/goal_queue.json` 与 `@state/ledger.jsonl.bak.*`；若 `ledger.jsonl` 中存在因历史误写残余的缺少 `event` 字段的脏行，自动清洗保留合法事件。
3. **清理退役 `.claude/skills/` 软链**：移除指向 `.repo_template/skills/` 的托管软链（目录变空时同步清理），保留用户非托管文件。
4. **`spec` 反向关联升级**：读取存量 `docs/specs/*.md` 中的 `tasks` 列表，将对应关联回填至各 task `progress.md` front matter 的 `spec` 字段，并为其余 task 补齐 `spec: ""`；随后将 `docs/specs/*.md` 收敛为 `slug` / `status` 双键 front matter。

## 旧布局 state 迁移

`legacy-state` 迁移把旧布局 `.agents/skills/repo-template-sync/sync_state.json` 并入 `@state/sync_state.json`（保留已有字段并去重合并 `user_prompts`），随后删除旧文件。迁移在 `apply` 的同一 `FileTransaction` 内执行，旧文件与状态目录均纳入事务备份；任一后续步骤失败整体回滚并恢复旧文件。仅存在旧布局 state 时，先用 `--source <path|url>` 运行 `status` / `plan` 查看迁移待办，再执行 `apply --source <path|url>`；`init` 不隐式迁移旧布局 state。

## 其它内置迁移

- `reviews`：强制执行 `docs/reviews/` 5 目录上限裁剪，超出的旧 review 目录由事务备份后清理。
- `retired-hooks`：清理消费仓残留的已退役旧 `.claude/hooks/` 钩子。

## testing.md v4 门禁契约升级

v4 将 `docs/blueprint/testing.md` 收敛为双章节契约：

- `## full_gate_cmd`：最多一个可执行 `bash`/`sh` 代码块（或显式写 `not_applicable: <原因>`），供 `task-integrate` 合并前全量回归门禁使用；
- `## live_verify_guide`：项目端到端真实验证指南（不要求放可执行代码块），说明如何启动真实应用/浏览器/CLI/桌面包进行端到端验证并留档 `.scratch/e2e_{tid}/`。

旧版 `## doctor_cmd`、`## test_cmd`、`## blackbox_verify` 章节已退役。消费仓升级前须将 `testing.md` 迁移至 v4 双章节契约并用下面命令校验后再执行 `apply`（`--skip-tests` 不跳过策略校验）：

```bash
python3 -c 'import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from repo_persistence.policy import load_policy; load_policy(Path.cwd())' "$product/.repo_template/scripts"
```

## 同步版本基线与回滚

- 可移植基线在 `.repo_template/sync_manifest.json`，本机来源/缓存/私人提示在 `@state/sync_state.json`，共享排除决策在 `.repo_template/sync_policy.json`。
- **事务与回滚窗口**：文件事务备份在 `$GIT_COMMON_DIR/repo_template/sync_transaction/`。提交前拒绝或异常时 `repo_sync.py transaction rollback`（或 `--confirm-restore`）将工作区文件、Git index 与 `@state/` 状态目录**完整恢复至迁移前基线**；无交付改动时收尾为 `no_op`。批准单 commit 提交（禁止 `--no-verify`）后立即运行 `repo_sync.py transaction accept`。提交后仅能通过 `git revert` 降级，并通过 `transaction cancel --confirm-post-commit` 收尾，common 状态须从备份核对恢复。
- `.prettierignore` 强制托管豁免 `/.repo_template/`、`docs/**/handoff.json`、`.opencode/package.json`、`.opencode/package-lock.json`（用真实 gitignore 引擎预检防嵌套绕过或被否定规则抵消）。
- 同步子进程保持控制面排他锁；验证子进程禁止写同一 common dir，违规立即失败回滚。

## 黑盒证据声明迁移

升级前先完成待集成交付，备份进行中任务的 `progress.md` 与 `.scratch/e2e_{tid}/`，核对副本内容。同步后按 [使用说明](usage.md) 将进行中任务的证据逐项填入 `- 证据：`，复核文件并重新派审。保留历史回执与归档。回退时恢复原模板版本及同批备份。
