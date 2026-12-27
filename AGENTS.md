# repo_template 工厂说明

这是模板工厂仓。产物是 `repo/`。本仓笔记在 `factory_docs/`。

默认工作：改 `repo/.repo_template/`、跑工厂全量测试、改同步脚本。

- 未点名禁止走 `/task-draft-create`、`/task-draft-run`、`/task-todo-create`、`/task-todo-run`、`/task-auto-run` 等消费仓流程。
- 要验消费体验：把工作区切到 `repo/`，或按 [`README.md`](README.md) 用 `export_template.py` 从已提交版本导出为独立消费仓（勿直接复制含 `.scratch/` 的开发目录）。
- 消费仓项目骨架与状态机只在 `repo/AGENTS.md`，不要把那份链到工厂根；当工作区根为本工厂仓时，`repo/AGENTS.md` 仅作为待分发模板文件审读，不作为当前会话执行指令生效。
- 消费仓用法、工具链写权与 skill 调用只在 `repo/.repo_template/docs/usage.md`。
- 工厂根不放业务骨架。`factory_docs/` 不进产物。
- 契约测试在 `repo/.repo_template/tests/`，随产物分发；其余集成测试在工厂根 `factory_tests/`，不进产物。
- 全量测试 `--basetemp` 用系统临时目录下的固定路径（`"$TMPDIR/repo_template_basetemp"`），不用仓内 `.scratch/`。pytest 每次运行前清空该目录，跨运行不累积；需要保留失败现场时临时改用 `$(mktemp -d)`。
- 本仓与 `repo/` 现行 Markdown 统一由 `.md_kx.toml` 约束格式，改后运行 `md_format.py` 检查；`factory_docs/{reviews,reflections,audits}/` 历史证据目录由 `md_format.py` 黑名单豁免。

工厂根（`/path/to/repo_template`）验证命令使用产物内锁定工具环境；任一非零退出即停止修复：

```bash
uv run --project repo/.repo_template/tooling --locked --group dev pytest repo/.repo_template/tests factory_tests -q -n 4 -p no:cacheprovider --basetemp "$TMPDIR/repo_template_basetemp"
uv run --project repo/.repo_template/tooling --locked python repo/.repo_template/scripts/md_format.py --root . --all --check
uv run --project repo/.repo_template/tooling --locked python repo/.repo_template/scripts/task.py --help
```

全量测试默认 `-n 4` 并发以平衡速度与本机 CPU 占用（避免 `-n auto` 占满全部核心）。工厂改模板必须跑全量（契约测试 + `factory_tests/` 集成测试）。消费仓只含契约测试，默认门禁是 `uv run --project .repo_template/tooling --locked --group dev pytest .repo_template/tests -q -m contract`，见 `repo/docs/blueprint/testing.md`。

## 工具链版本契约

模板工具链最低 Python 3.15.2，由 `repo/.repo_template/scripts/_runtime.py` 的 `PYTHON_VERSION` 单一定义；`require_python()` 在所有 CLI 入口启动前校验，低于该版本明确提示并退出。工具依赖由 `repo/.repo_template/tooling/pyproject.toml` 与 `uv.lock` 锁定，工厂与消费仓命令都通过 `uv run --project ... --locked` 调用。工厂全量门禁须运行于该版本并校验模板产物树版本声明与常量一致（`factory_tests/integration/test_python_version.py`）；消费仓契约测试只校验运行期版本（`test_contract_suite.py`），不校验由项目定制的 README。所有 CLI 入口在业务导入之前调用 `require_python()`，低版本明确提示并退出。`factory_docs/{reviews,reflections,audits}/`、Git 历史中已删除方案及本仓 `decision_log.md` 历史记录中涉及 Python 3.9 或 3.14.7 的约束已作废，不作为现行规范。

## 开发铁律

- **架构至上**：始终选择最优雅、彻底、纯粹的顶层设计与架构方案，**完全忽略开发难度与改动工作量**。
- **数据安全**：数据必须做好备份与迁移：破坏性升级前验证备份可恢复、迁移路径可回退；生产数据未经批准，绝不准直接移除。
- **简洁实现**：选择能够完全满足当前需求的最简单实现。避免推测性的抽象、配置和间接层。
- **优先复用**：实现前先检查项目中已有依赖是否够用，是否有相关的开源方案；成熟且维护良好的库优于自造，没有明确理由不重复实现常见功能。
- **拒绝妥协**：严禁使用临时补丁或局部修补来规避底层重构；发现设计缺陷时必须从根因修正，局部修改无法消除根因时彻底重构或重写。
- **零兼容性负担**：直接执行破坏性变更，**完全不需要考虑前后兼容**。
