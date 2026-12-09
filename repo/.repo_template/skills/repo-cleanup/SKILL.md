---
name: repo-cleanup
description: 清理仓库缓存、构建产物与运行垃圾（pycache/pytest/logs/OS/编辑器/scratch），默认 dry-run；scratch 默认清理，3 天内有主草稿保留；node/artifacts/data 须点名。用户要求清理仓库垃圾、释放空间或核对可清文件时调用。
---

# repo-cleanup

清理缓存、构建产物和无用运行文件。默认 dry-run；脚本参数和分类以 `repo_cleanup.py --help` 为准。

## 组合契约

本入口允许自然语言或 `/` 入口触发，也可由 `registry.json` 已登记父流程直接读取本正文执行（原样传递参数、identity、owner_id 与授权，不扩大授权；禁止通过原生 Skill 工具嵌套调用）。无论如何触发，仅 `scan` 为只读预览，`apply` 删除前必须取得用户确认。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 流程

1. 在消费仓主仓根运行 `repo_cleanup.py scan`，记录输出的确认凭证（`--plan-token`），报告分类、路径、保护中的草稿和被 keep 的内容；scratch 默认参与。事务与清理边界见 `.repo_template/docs/sync.md`「apply 内置迁移」与「同步版本基线与回滚」。脚本不报告大小，需要时另行只读统计。
2. 用户未指定范围时采用默认类别；不把源码、测试、配置、文档、数据或未知目录当垃圾。scratch 只按脚本判定（扫描所有非终态 `draft / parked / todo / active` task 文档引用）：无主、超期草稿才进入候选，3 天内有主草稿保留。
3. 删除前将 scan 清单与 `git ls-files` 交叉核对。脚本按类别扫描，不以是否 tracked 自动保护；含受保护内容、仍在使用的文件或无法恢复的数据时停止。保存必须保留的未跟踪内容。须保留的路径用 `--keep`（精确 / glob / 前缀均生效，文件级命中同样排除）；scan 清单中仍出现应保留路径时停止，不执行 apply。
4. 用户确认后用相同类别、相同 `--keep` 参数及第 1 步 `scan` 输出的 `--plan-token <凭证>` 执行 `apply`；`apply` 重新扫描并核验候选路径集合、文件状态及参数与确认凭证完全一致，若期间发生新增、同数替换、内容改动或参数不一致将零删除停止并要求重新 `scan` 确认。事务与清理边界按第 1 步所引同步规程处理；失败时停止，检查已删范围，从备份恢复需要保留的内容，不盲目重试。
5. 清理后运行 `git status --short`，确保没有误删 tracked 文件。

## 边界

- 不使用通配 `rm` 代替脚本保护。
- 不清 `.git`、`.repo_template`、docs 账本、`.env`、用户数据或未识别目录；仓库根 `local/` 是用户私有目录，脚本不扫描不删除，也不得手工清理。需要长期保留的文件放 `local/`，不要依赖 scratch 的 3 天保留期。
- 用户给出的 keep 始终优先。
