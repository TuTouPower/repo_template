# 模板同步与升级

`repo-template-sync` 的配置与恢复步骤。日常任务用法见 `usage.md`，执行恢复见 `recovery.md`。

## AGENTS.md 同步分区协议

`AGENTS.md` 用 `<!-- repo-template:begin -->` / `<!-- repo-template:end -->` 分两区：`begin` 之前的项目区原样保留；`begin`/`end` 之间的模板区由同步整块替换；`end` 之后不得有内容。缺少完整标记时 `apply` 在统一事务内转换；不支持软链 `AGENTS.md`。

`.gitignore` 使用 `# repo-template:begin` / `# repo-template:end` 托管块：`apply` 整块替换块内模板规则，块外消费仓规则保留。

## apply 内置迁移

`apply` 是同步与迁移唯一写入口。从固定来源 product 运行来源脚本，指定 `--consumer`、`--source`、`--checkout`；先 `status` / `plan` 只读展示迁移明细、删除清单与数据阻断项，再运行：

```bash
python3 "$product/.repo_template/scripts/repo_sync.py" --consumer "$consumer" --source "$source" --checkout "$checkout" apply --expected-commit "$commit"
```

一次同步只开一个 `FileTransaction`，覆盖全部待迁移路径、模板同步路径与 common 状态文件。固定顺序为：

`legacy-state → state-root → specs-layout → retired-docs → workflow-schema → entity-storage → entity-created-at → goal-snapshot → conventions → agents-zones → reviews → adr → retired-hooks`

随后同步模板树（含自动清理已下线的 `pending-*`、`bug-to-pending`、`task-create`、`task-run`、`task-schedule`、`task-combine` 宿主软链与 `.opencode/commands/` 命令）、格式化本次变更 Markdown、校验迁移收敛、spec 与实体契约、项目验证策略和模板契约测试。任一步失败整体回滚，不保留已完成迁移。同步先持控制面锁、再持公共 ID 锁。

开始前主仓工作区与暂存区必须完全干净（含未跟踪文件，忽略文件除外）；来源 clean 且 SHA 与 `plan` 一致；无登记 worktree、无未合入旧 task 分支、无未结束同步或遗留 `graph_transaction` 事务；`md_kx` 可用。

## v3 统一并轨与四位 ID 迁移（`entity-storage`）

`entity-storage` 在同一 `FileTransaction` 与全局 ID 锁内一次性将 v1/v2 消费仓升版至现行 **v3** 协议（`entity_schema.json` `version: 3`），运行期不保留三位编号或 `pending` 兼容双轨：

1. **存量 task 升级（`tNNN` → `t0NNN`）**：
    - `docs/archive/tasks/` 迁回 `docs/tasks/`，目录名与分支/worktree 记录零填充升为四位 `t0NNN_{slug}`；数值 1:1 对齐（`t000` 占位或超 `t9999` 直接阻断；`t` 同号多处直接阻断）。
    - `task.md` 保留完整三段正文，将围栏外 `AC-NNN` 升为 `AC-0NNN`。
    - `progress.md` 补齐全 19 键 front matter（默认 `kind: "entry"`；`done` 按回执标记 `delivery_mode: "standard"` 或 `"direct"`，`dropped` 归因写 `combined` / `rejected` 并保障非空 `note`），处置表finding ID 升为 `t0NNN_{axis}_f0NNN`，`depends_on` / `conflicts_with` 与处置 `fix_ref`（含 `pNNN` 转指）升四位。
    - `review_*.md` 将 `AC-NNN` 与 `{tid}_{axis}_fNNN` 升为四位，**严格保持历史 `reviewed_scope:` 指纹行原样不动**。
    - **历史 `done` `handoff.json` 血缘保真**：改写已有 `handoff.json` 前，migrations 先在当前 Git 历史中校验 `base_sha` 并按原 blob OID 与唯一父提交解析原唯一实现 commit，写入不可变字段 `legacy_impl_sha`；若已有 `handoff.json` 损坏 `base_sha`、归档后被改写致原对象失踪或匹配多个候选提交，直接阻断迁移并提示核查，绝不以同步前 HEAD 冒充实现锚点。仅对历史明确无原始回执的 `done` 任务（或由 `pending` `closed(resolved)` 迁入项）合成标记 `delivery_mode: "direct"` 与 `legacy_impl_sha=迁移前 HEAD` 的历史迁移回执。随后升级 `tid` 为四位、将 `pending` 字段重命名并映射为 `follow_up_tasks` 四位 `tNNNN`、`findings` 映射为四位 `dNNNN`、写入 `delivery_mode` 并严格校验回执契约。后续新建 `todo` 若 `depends_on` 依赖历史已集成任务，`run-begin` 直接验证 `legacy_impl_sha` 祖先链，杜绝跨代断链。
2. **存量 `pending` 全量并入统一 Task（Strategy 1）**：
    - 收集 `docs/pending/*.md`、`docs/pending/{todo,parked}/`、`docs/archive/pending/` 与 `docs/pending.md` 旧总账。若同号 `p` 碰撞，先按首次提交时间消重。
    - 排在全仓最大已占 `tid` 之后按原 `pNNN` 升序分配唯一四位 `tNNNN`，拆分为 `docs/tasks/tNNNN_{slug}/{task.md, progress.md}`：
        - 正文含 `- 现象：` 与 `- 根因：` 自动识别为 `kind: "bug"`，其余为 `kind: "entry"`；
        - 剥离原脚本状态行（`- 处理：` / `- 暂搁：` / `- 闭环：` / `- 状态纠正：` / `- 引用变更：`）按时间序写入 `progress.md` `## 实施笔记`，其余原始业务正文无损置于 `task.md` `# Task spec` + `## 背景`（末尾附 `- 迁移来源：原 pNNN`）；
        - 状态精确映射：`todo -> draft`、`parked -> parked`（保留 `reason` 至 `note`）、`closed(resolved) -> done`（标 `delivery_mode: "direct"`，生成 `direct` `handoff.json` 绑定 `legacy_impl_sha=迁移前 HEAD` 并填写 `## 收尾报告` 含 `not_applicable` 豁免）、`closed(obsolete|duplicate) -> dropped`、`closed(transferred) -> dropped`（`resolution: "combined"`，自动把目标 `p`/`t` 映射为四位 `tNNNN` 写入 `note`）。
    - 验证收敛后清理全部 `pending` 源与空 `docs/pending/` 目录（含模板 `.gitkeep` / `.DS_Store` / 纯旧版 `docs/pending/README.md`）。
3. **Findings / Spikes / Specs / `@state/` 同步升四位**：
    - `docs/findings/dNNN_*.md` 与 `docs/findings.md`、 `docs/spikes/sNNN_*/` 与 `docs/archive/spikes/` 先消重再统一升为 `d0NNN` / `s0NNN`（同步更新 H1、front matter 与 spike 报告中的 finding/task 引用）。
    - `docs/specs/*.md` front matter `tasks` 升为四位 `tNNNN`；同步更新仓内跟踪文档与实体间的精确路径引用，裸编号与只读历史引用列入迁移报告供人工复核。
    - `$GIT_COMMON_DIR/repo_template/` 下的 `ledger.jsonl`、`tasks_audit.log`（含 `docs/archive/tasks_audit.log` 直迁 `@state/tasks_audit.log`）、`goal_queue.json`、`statusline_workdir.jsonl` 在同一事务备份内升级内部 `tNNN` 为 `t0NNN`。
4. **旧归档目录非实体清理**：`docs/archive/{tasks,pending,spikes}` 与 `docs/pending/{todo,parked}` 中顶层非实体杂项与软链逐项列出报告后删除，并可通过回滚完整恢复原始字节。

## 其它内置迁移

- `state-root`：将旧 `docs/runtime/` 与 `.scratch/statusline_workdir.jsonl` 迁入 `$GIT_COMMON_DIR/repo_template/`；检查并清理已结束的 `@state/graph_transaction/`（原 `task-combine` 图事务）与 `.scratch` 历史事务目录，若遗留未结束或损坏的图事务则立即阻断，要求先在旧版本完成恢复后同步。
- `specs-layout`：将 `docs/archive/specs/` 迁回 `docs/specs/`、补齐 front matter（并将 3 位 `tNNN` 规范为 4 位 `t0NNN`）并删除 `docs/specs_index.md`。
- `retired-docs`：清理已下线旧模板文档 `docs/pending/README.md` 与 `docs/findings/README.md`（若包含消费仓自定义内容则阻断，须迁出后删除）。
- `workflow-schema`：将 `spec.md + task.md` 或 `task.md + note.md` 升级为 `task.md + progress.md`（并将旧 `blocked -> active`、`backlog -> todo`）。为有内容的历史规格补齐 `# Task spec` 和 `## 背景`，保留原题、正文和已有背景。内容丢失的空规格需从历史恢复。
- `entity-created-at`：为存量 `task` / `finding` / `spike` 按历史首次提交回填 `created_at`（含已由 `pending` 迁入的 `task` 追溯原 `pNNN` / `docs/pending.md` 历史）。
- `goal-snapshot`：将 `goal_queue.json` 升至 `version: 2`（补齐冻结拓扑 `edges`）。
- `conventions` / `agents-zones` / `reviews` / `adr` / `retired-hooks`：分别负责约定词条更新、`AGENTS.md` 双区拆分、`docs/reviews/` 5 目录上限裁剪、`decisions.md` 拆为单决策文件与退役旧 `.claude/hooks/` 钩子清理。

## testing.md 单块门禁迁移

旧版允许同一门禁章节包含多个 bash/sh 代码块；新版要求 `doctor_cmd`、`test_cmd`、`blackbox_verify` 各自最多一个可执行块。消费仓升级前若存在多块，须先合并为单块，示例改 `text` 围栏，并用下面命令校验后再执行 `apply`（`--skip-tests` 不跳过策略校验）：

```bash
python3 -c 'import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from repo_task.validation import load_policy; load_policy(Path.cwd())' "$product/.repo_template/scripts"
```

## 同步版本基线与回滚

- 可移植基线在 `.repo_template/sync_manifest.json`，本机来源/缓存/私人提示在 `@state/sync_state.json`，共享排除决策在 `.repo_template/sync_policy.json`。
- **事务与回滚窗口**：文件事务备份在 `$GIT_COMMON_DIR/repo_template/sync_transaction/`。提交前拒绝或异常时 `repo_sync.py transaction rollback`（或 `--confirm-restore`）将工作区文件、Git index 与 `@state/` 状态目录**完整恢复至迁移前基线**；无交付改动时收尾为 `no_op`。批准单 commit 提交（禁止 `--no-verify`）后立即运行 `repo_sync.py transaction accept`。提交后仅能通过 `git revert` 降级，并通过 `transaction cancel --confirm-post-commit` 收尾，common 状态须从备份核对恢复。
- `.prettierignore` 强制托管豁免 `/.repo_template/`、`docs/**/handoff.json`、`.opencode/package.json`、`.opencode/package-lock.json`（用真实 gitignore 引擎预检防嵌套绕过或被否定规则抵消）。
- 同步子进程保持控制面排他锁；验证子进程禁止写同一 common dir，违规立即失败回滚。
