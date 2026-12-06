---
description: "模板仓（工厂仓）处理 GitHub 上报的模板问题。优先读取远程 GitHub Issues，gh 不可用或未登录时回退扫描消费仓本地交接报告；复现并定位根因，向用户报告问题分析与修复计划，批准后改 repo/ 产物树内的模板文件执行修复并跑测试。仅限用户在模板仓本体显式调用，不进消费仓产物。"
---

> 工厂仓本地命令，由 `.agents/skills/issue-handler/SKILL.md` 提供能力。仅在模板仓根目录运行时可用。

Load and execute the `issue-handler` skill via the `skill` tool, following its SKILL.md instructions.

User arguments: $ARGUMENTS
