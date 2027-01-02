---
name: template-issue-report
description: 将消费仓发现的模板工具链或约定问题写成脱敏 issue；只描述现象和期望，不替模板仓定位根因。用户要求向模板仓上报工具链、skill 或工作流缺陷/需求时调用。
---

# template-issue-report

把消费仓观察到的模板问题交给模板仓维护者。报告模板和脱敏要求是硬契约。

## 组合契约

本入口允许自然语言或 `/` 入口触发，也可由 `registry.json` 已登记父流程直接读取本正文执行（原样传递参数、identity、owner_id 与授权，不扩大授权；禁止通过原生 Skill 工具嵌套调用）。无论如何触发，本地起草与脱敏可自动完成，但向外部 GitHub 仓库执行 `gh issue create` 发布前必须先向用户展示拟发内容并取得明确发布授权。完整规则见 `.repo_template/docs/usage.md`「skill 调用」。

## 流程

1. 收集可复现事实：触发操作、实际结果、期望结果、复现步骤和涉及的 `.repo_template` 组成部分。只读复现或写 `.scratch/`。
2. 判断归属：模板分发的 skill/script/hook/template 或通用工作流约定属于模板问题；消费项目业务代码走正常 task。
3. 分类为 `bug` 或 `需求`。
4. 在 `.scratch/repo_template_issues/` 写本地完整版，使用既定报告模板；文件以 front matter `issue: ""` 开头，发布地址回写此字段。
5. 生成 `.issue.md` 脱敏版：去除用户名、绝对路径、仓库名、业务细节、内部 URL/IP 和所有 secret；模板相对路径可保留。
6. 从已确认的模板源确定 GitHub `<owner>/<repo>`，不要默认用消费仓 origin。核对 `gh` 可用且已登录、目标仓库与脱敏正文并查重；目标无法确认或 GitHub 不可用则停止发布，报告两份本地文件供人工交接。核对无误后，先向用户展示目标 `<owner>/<repo>`、拟发标题与 `.issue.md` 脱敏正文并请求明确发布授权（禁止未经确认直接外发；若用户仅要求准备或核对材料则止于两份本地文件，并提示未发布报告 3 天未修改会被内部清理工具 `repo_cleanup.py` 清理，需长期保留请移到 `local/`）。仅在用户明确批准发布后，执行 `gh issue create --repo <owner>/<repo> --title <问题摘要> --body-file <脱敏版路径>`。成功须取得 issue 编号或地址，并把 `https://github.com/<owner>/<repo>/issues/<编号>` 回写到本地完整版 front matter 的 `issue` 字段；超时先查询是否已创建，查到后同样回写。发布失败时字段保持为空，并提示上述 3 天清理规则。

## 报告结构

本地完整版带发布状态 front matter；脱敏版不加该字段。

```markdown
---
issue: ""
---

# 模板仓问题报告

## 元信息
- 报告时间：ISO 8601 带时区
- 消费仓：本地版写真实信息；issue 版泛化
- 分类：bug | 需求
- 报告人视角：消费仓 agent

## 问题概述

## 现象
- 触发操作：
- 实际结果：
- 复现步骤：
- 涉及模板仓组成部分：

## 影响

## 期望行为

## 补充上下文
```

文件名为 `<YYYYMMDD>-<HHMMSS>.md` 和对应 `.issue.md`。一个无关问题一对文件，不 commit、不 push。报告只写现象和期望，不读模板实现、不提供根因或修复方案。
