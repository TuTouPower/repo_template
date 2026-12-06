---
name: issue-handler
description: 模板仓（工厂仓）处理 GitHub 上报的模板问题。优先读取远程 GitHub Issues，gh 不可用或未登录时回退扫描消费仓本地交接报告；复现并定位根因，向用户报告问题分析与修复计划，批准后改 repo/ 产物树内的模板文件执行修复并跑测试。仅限用户在模板仓本体显式调用，不进消费仓产物。
disable-model-invocation: true
metadata:
  opencode/autoinvoke: "false"
---

# issue-handler

模板仓（工厂仓）的**实现方** skill：消费仓 agent 通过 `template-issue-report` 写交接报告（只描述现象与期望），本 skill 接手——复现、定位根因、定方案、执行修复。

**本 skill 只在模板仓本体（工厂仓，cwd = `repo_template` 工厂根）由用户显式调用运行**。它是工厂仓私有工具，不进 `repo/` 产物，不随模板分发到消费仓。

## 分工对照

|角色|skill|职责|
|---|---|---|
|需求方|消费仓 `template-issue-report`|观察现象、写报告，不定位根因、不给方案|
|实现方|本 skill（模板仓）|复现、读实现、定位根因、报告计划、修复|

消费仓报告只到「期望行为」为止；根因与方案由本 skill 补全。GitHub Issue 是主交接渠道，本地 `.scratch/repo_template_issues/` 仅作离线回退和复现补充。

## 硬边界

- **只改工厂仓真相源**：`repo/` 产物树内的模板文件（含 `repo/.repo_template/`、`repo/AGENTS.md`、`repo/README.md`、`repo/.claude/skills/`、`repo/docs/blueprint/` 等分发文件）。工厂根的 `factory_tests/` 是工厂测试，随修复按需增改。消费仓是副本，通过 `repo-template-sync` 拉取修复；绝不直接改消费仓里的模板产物。
- **报告后必须等用户批准再改代码**。模板仓改动影响所有消费仓，方案可能有多种取舍；分析+计划先呈用户，批准前不动上述真相源。
- **复现与定位可读实现**：本 skill 是模板仓 agent，可读 `repo/.repo_template/scripts/*.py`、`hooks/pre-commit`、`skills/*` 等实现源码——这是它与需求方 skill 的区别。
- **复现不改生产树**：在工厂仓 `repo/` 复现用只读命令或 `.scratch/` 隔离；进消费仓复现同样只读 + `.scratch/` 隔离，不碰消费仓生产文件。

## 流程

### 1. 扫描远程 GitHub Issues（主入口）

在工厂仓根确认模板仓远程地址和 `gh` 登录状态（`<owner>/<repo>` 取 `git remote get-url origin` 对应的 GitHub 仓库标识）：

```bash
git remote get-url origin
gh auth status
gh issue list --repo <owner>/<repo> --state open --limit 50 --json number,title,createdAt,updatedAt,url
```

- GitHub `open` Issue 是主待处理队列；用 `gh issue view <number> --repo <owner>/<repo>` 读取正文和评论。
- 已关闭 Issue 默认跳过，除非用户明确要求复查。
- 多个 open Issue 时列出编号、标题、更新时间，先让用户确认处理哪个；不要把同一 Issue 的重复本地文件当成多个问题。
- 不要默认创建、修改或关闭 Issue；创建由消费仓 `template-issue-report` 完成，关闭/评论需在修复流程中按回执规则执行。

### 1.1 GitHub 不可用时回退本地报告

仅当 `gh` 不可用、未登录，或用户明确要求核对本地交接时，才扫描消费仓本地报告。运行前由用户或当前会话通过环境变量 `REPO_TEMPLATE_CONSUMERS_DIR` 指定本机存放各消费仓的父目录绝对路径（未设置则退出提示，不硬编码个人目录）：

```bash
REPO_TEMPLATE_CONSUMERS_DIR="<消费仓父目录绝对路径>" python3 - <<'PY'
import os, pathlib, re, sys
raw_dir = os.environ.get("REPO_TEMPLATE_CONSUMERS_DIR", "").strip()
if not raw_dir or raw_dir.startswith("<"):
    sys.exit("请设置 REPO_TEMPLATE_CONSUMERS_DIR 为本机消费仓父目录绝对路径")
valid = re.compile(r"^https://github\.com/[^/\s]+/[^/\s]+/issues/[1-9][0-9]*$")
files = []
for p in pathlib.Path(raw_dir).expanduser().glob("*/.scratch/repo_template_issues/*.md"):
    if not p.is_file() or p.name.endswith(".issue.md"):
        continue
    parts = p.read_text(encoding="utf-8", errors="replace").split("---", 2)
    issue = ""
    if len(parts) > 2:
        for line in parts[1].splitlines():
            if line.startswith("issue:"):
                issue = line.split(":", 1)[1].strip().strip('"\'')
    if not valid.fullmatch(issue):
        files.append(p)
for p in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True):
    print(f"{p.stat().st_mtime:.0f} {p}")
PY
```

只列未发布（`issue` 字段为空或格式非法）的完整版，已发布报告跳过；读取不带 `.issue.md` 的文件。列清单（路径 + 修改时间），已含「## 处理结果」段的报告默认跳过。未发布报告 3 天未修改会被 `repo-cleanup` 清理，处理前先核对。若 GitHub 和本地同时存在，以 GitHub Issue 为准，本地文件只用于补充复现上下文。

### 2. 读 Issue / 报告

理解：分类（`bug` / `需求`）、问题概述、现象（触发操作 + 报错原文）、涉及模板仓组成部分、期望行为。GitHub Issue 正文优先；仅当脱敏正文缺少复现所需真实路径或状态细节且用户已提供消费仓路径时，读取对应消费仓本地完整版补充。

### 3. 复现

- 优先在工厂仓 `repo/` 复现——`repo/` 就是模板真相源，消费仓是它的副本。
- 现象依赖消费仓特定状态（特定文件、git 状态、配置）时，进入对应消费仓复现：只读 + 写入 `.scratch/` 隔离。
- 复现不了或报告信息不足 → 回消费仓补现象，或向用户问清，不猜测。

### 4. 定位根因

读 `repo/.repo_template/` 下相关实现，定位根因机制。这是与需求方 skill 的分界——本步读实现、下结论。

### 5. 报告分析与计划（等批准）

向用户呈现：

- **问题分析**：根因机制、影响面（哪些消费仓 / 场景受影响）。
- **修复计划**：改哪些文件、怎么改、补什么测试、验证方式。
- 方案有取舍时列出备选与推荐，不默认独断。

**批准前不写代码。** 用户明确同意后进第 6 步。

### 6. 执行修复

改工厂仓真相源：`repo/` 产物树内的模板文件（`repo/.repo_template/` 的脚本 / skill / hook / 模板文件 / 约定文档，以及 `repo/AGENTS.md`、`repo/README.md`、`repo/docs/blueprint/` 等分发文件），按需补或改测试。契约测试（`pytest.mark.contract`）放 `repo/.repo_template/tests/` 并随产物分发，其余集成测试放工厂根 `factory_tests/`。

### 7. 验证

在工厂根运行（前置：Python 3.15.2+，PATH 中有 `pytest`、`pytest-xdist` 与 `md_kx`）：

```bash
pytest repo/.repo_template/tests factory_tests -q -n auto -p no:cacheprovider --basetemp "$TMPDIR/repo_template_basetemp"
```

`--basetemp` 用系统临时目录下的固定路径 `"$TMPDIR/repo_template_basetemp"`，pytest 每次运行前清空，跨运行不累积；不用仓内 `.scratch/`。需要保留失败现场时临时改用 `$(mktemp -d)`。需要快速信号时先跑契约子集 `pytest repo/.repo_template/tests -q -m contract`。改动 Markdown 时一并运行 `python3 repo/.repo_template/scripts/md_format.py --root repo --all --check` 与 `python3 repo/.repo_template/scripts/md_format.py --root . --all --check`。失败 → 修到绿，不提交。

### 8. 回执

GitHub 可用时，在对应 Issue 追加评论，写明：修复结论、涉及的工厂仓改动文件、测试结果、修复 commit（若已提交）以及消费仓同步提示；修复已验证且用户确认关闭时再关闭 Issue。不要把 GitHub 回执写回消费仓生产文件。

GitHub 不可用时，才在对应消费仓本地报告末尾追加「## 处理结果」段，内容同上，供人工交接。

### 9. 汇报与提交

汇总改动，向用户报告；commit 走正常门禁——列改动文件，用户同意后提交，不 `push` 除非用户另说。消费仓通过 `repo-template-sync` 拉取修复。

## 完成

问题已定位、修复已落地工厂仓真相源并通过测试，报告已回执，消费仓待同步。未批准不写代码、未验证不提交。
