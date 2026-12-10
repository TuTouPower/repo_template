# 问题登记：md_kx / md_format.py 格式化含未转义竖线 `|` 的表格单元格时静默丢列

- 登记时间：2026-12-10T15:05:00+08:00
- 状态：open（本地登记，未创建远端 GitHub issue）
- 分类：bug（工具链格式化门禁）
- 来源消费仓：omni_bot（模板 `resolved_commit: c0645e6e5493d4f09942e7c1e73c1bacb2da9008`）
- 涉及组件：`repo/.repo_template/scripts/md_format.py`、`.md_kx.toml`、`md_kx 1.0.1`

## 现象

在消费仓 task 收尾阶段运行 `python3 .repo_template/scripts/md_format.py --changed`（底层调用 `md_kx 1.0.1`）格式化含表格的 Markdown 文档时，若表格单元格的行内代码包含未转义竖线 `|`：

1. 格式化器将行内代码中的 `|` 误当作列分隔符拆列，**静默丢弃该行后续整列内容**；
2. 同时在反引号前插入字面反斜杠 `\`，破坏原有 Markdown 行内代码语法；
3. 命令退出码仍为 `0`，无任何警告或错误输出，文件被就地静默改坏。

消费仓实测受损案例（`omni_bot` t0150 收尾期 `docs/blueprint/architecture.md`）：

- 原行（3 列）：
    - `|源集|` + `` `src/standalone/assets|jniLibs` + `src/main` `` + `|` + `` `src/bridge` + `src/main` `` + `|`
    - `|权限|... 无障碍前台服务类型 \`specialUse|microphone\`|两者均 tools:node="remove"...|`
- 格式化后：第三列整列内容（含 `` `src/bridge` + `src/main` `` 与 `tools:node="remove"` 整段说明）静默丢失，反引号前出现字面 `\`。

## 最小复现步骤

环境：`md_kx 1.0.1`（macOS / darwin）。

1. 创建临时测试文件 `repro_table.md`：

   ```markdown
   # Repro

   |ColA|ColB|ColC|
   |---|---|---|
   |Row1|`foo|bar` + `baz`|col3_content_preserved|
   |Row2|text `a|b`|third_col_text|
   ```

2. 执行：

   ```bash
   md_kx repro_table.md
   # 或在消费仓通过门禁入口触发：
   python3 .repo_template/scripts/md_format.py --changed
   ```

3. 观察输出与文件 diff：
   - 退出码为 `0`，stdout/stderr 无报错。
   - 文件被改写为：

     ```markdown
     # Repro

     |ColA|ColB|ColC|
     |---|---|---|
     |Row1|\`foo|bar`+`baz\`|
     |Row2|text \`a|b\`|
     ```

   - 第三列 `col3_content_preserved` 与 `third_col_text` 全部丢失。

## 影响

- `task.py finish` 门禁要求存在格式漂移时先运行 `md_format.py --changed`；静默截断且退出码 `0` 会导致已审阅通过的文档在收尾期被损坏入库，并触发 `review_scope` 指纹失效。

## 期望行为

- 遇到表格单元格行内代码包含未转义 `|` 时，不应静默丢弃后续列或破坏反引号语法：
    - 要么保留全部列内容安全格式化（或自动转义为 `\|` 而不丢列）；
    - 要么在无法安全格式化该表格行时以非零退出码报错并保持原文件不被覆盖修改。

## 消费仓本地临时规避

- 从 git index 恢复被破坏前的文档内容，将表格单元格行内代码中的 `|` 手工转义为 `\|`（如 `` `src/standalone/assets\|jniLibs` ``、`` `specialUse\|microphone` ``）。
- 再次运行 `python3 .repo_template/scripts/md_format.py --check` 返回「格式一致」（退出码 `0`）且所有列内容完整保留。
