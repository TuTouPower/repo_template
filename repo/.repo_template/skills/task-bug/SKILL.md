---
name: task-bug
description: 复现 bug、定位可验证根因、扫描同类位点、分析测试缺口并登记为 kind=bug 的 draft task；不在本 skill 修生产代码。用户报告 bug、要求排查根因或分析缺陷影响面时调用。
disable-model-invocation: true
metadata:
  opencode/autoinvoke: "false"
---

# task-bug

复现 bug、定位根因、扫描同类位点、分析测试缺口并登记为 `kind: bug` 的 `draft` task（`docs/tasks/tNNNN_{slug}/`）。不在本 skill 修改生产代码。

## 组合契约

仅用户显式授权入口或 `registry.json` 已登记父流程可执行；作为子流程时由父流程直接读取本正文，原样传递参数、identity、owner_id 与授权，不扩大授权。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 模式

- **默认**：分析并落盘 `draft` 后，向用户汇报根因、影响面与同类位点，给出清晰分流选项（低风险小改走 `/task-fix tNNNN`、需重装契约与评审走 `/task-create tNNNN`、或暂不修复仅提交草稿）；等待用户明确选择。
- **`analysis-only`**：只分析并落盘/更新 `tNNNN` 后结束，返回 `tNNNN`；不给交互提交、不晋升、不修复。供 `task-draft` / `task-create` 等内部调用。

## 流程

1. 确认可观察的期望、实际、触发线索和影响；信息不足时只问会改变结论的缺口。先用 `task.py list --status draft --status parked --status todo --status active` 查重。
2. 在 `.scratch/` 最小复现。复现失败则报告尝试和卡点，不硬写根因。
3. 根因必须落到可验证机制，并区分产品缺陷、环境、配置或测试假绿。
4. 按同一 helper/API 误用、校验缺失、默认值、复制块或对称路径扫描同类位点。确认成立的合并进同一修复范围；吃不准的单列，不算已确认。
5. 说明现有测试为何未发现，以及应在哪个层级、场景和断言补测，覆盖主点和已确认同类位点。
6. 用 `task.py add --slug <slug> --title <title> --draft --kind bug` 新建（或就地更新等价 `draft` 条目保留原 `tNNNN`），写齐 `task.md` 的 `## 背景`（`- 现象` / `- 影响` / `- 根因` / `- 测试缺口` / `- 线索`）。禁止保留 `t0000` 或 `{...}` 占位符。
7. `analysis-only` 到此结束，返回 `tNNNN`。默认模式向用户汇报根因与影响面，清晰提示 `/task-fix tNNNN`、`/task-create tNNNN` 或仅提交 `draft` 草稿。
8. 仅当用户确认只提交草稿时，只暂存本条 `docs/tasks/tNNNN_{slug}/` 并询问/执行草稿 commit；不混入无关改动。

## 边界

只写 `.scratch/` 与目标 `draft` task 目录；不晋升 `todo`、不 run-begin、不修改生产代码。环境或配置问题无需仓库修复时不强建修复任务。
