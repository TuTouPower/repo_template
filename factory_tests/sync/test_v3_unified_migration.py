"""v2 -> v3 统一任务模型与全仓四位 ID 端到端真实同步迁移测试。"""

import argparse
import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

from factory_paths import FACTORY_ROOT

SCRIPTS = FACTORY_ROOT / "repo/.repo_template/scripts"
PRODUCT = FACTORY_ROOT / "repo"
SUPPORT = Path(__file__).resolve().parent.parent / "support"

for _path in (SCRIPTS, SUPPORT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from git_repo_support import get_controlled_git_env, install_fake_md_kx
from repo_task.context import common_state_dir
from repo_task.documents import parse_front_matter
from repo_task.entity_schema import SCHEMA_VERSION, V2_ENTITY_SPECS
from repo_task.integration import _dependency_implementations
from repo_task.context import RepoContext
from repo_task.specs import load_specs
from template_sync import context as ctx
from template_sync.transaction import cmd_transaction


def _run(command: list[str], *, cwd: Path | None = None, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=get_controlled_git_env(),
        timeout=timeout,
    )


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = _run(["git", "-C", str(repo), *args])
    if check:
        assert result.returncode == 0, result.stdout + result.stderr
    return result


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_v2_consumer(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "consumer"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "commit.gpgsign", "false")

    _write(root / ".gitignore", "__pycache__/\n*.py[cod]\n.scratch/\n")
    _write(root / ".md_kx.toml", 'table_mode = "compact"\n')
    _write(
        root / ".repo_template/entity_schema.json",
        json.dumps({"version": 2, "entities": copy.deepcopy(V2_ENTITY_SPECS)}, ensure_ascii=False, indent=2) + "\n",
    )
    _write(
        root / ".repo_template/sync_state.json",
        json.dumps(
            {
                "template_source": {"kind": "path", "value": str(PRODUCT)},
                "last_synced_commit": "988fd06",
                "last_synced_at": "2026-11-01T00:00:00+08:00",
                "resolved_checkout": str(PRODUCT),
                "user_prompts": [],
            }
        )
        + "\n",
    )
    # 已下线技能占位，用于验证清理
    _write(root / ".repo_template/skills/task-schedule/SKILL.md", "---\nname: task-schedule\n---\nlegacy\n")
    _write(root / ".repo_template/skills/task-combine/SKILL.md", "---\nname: task-combine\n---\nlegacy\n")

    # 1. t001: 历史已完成实现提交 + v2 handoff.json（含 pending/findings 3位引用）
    _write(root / "src/alpha.py", "def alpha():\n    return 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: base before t001")
    base_sha = _git(root, "rev-parse", "HEAD").stdout.strip()

    _write(root / "src/alpha.py", "def alpha():\n    return 42\n")
    _write(root / "docs/archive/tasks/t001_alpha/task.md", "# t001 alpha\n\n- [x] AC-001 实现 alpha\n")
    _write(
        root / "docs/archive/tasks/t001_alpha/progress.md",
        '---\ntid: "t001"\nslug: "alpha"\ntitle: "alpha"\nstatus: "done"\n'
        'branch: "t001_alpha"\nworktree: ""\nreview_level: "full"\ndiff_anchor: ""\nnote: ""\n---\n'
        "# Task 进展\n\n## 实施笔记\n\n完成。\n",
    )
    v2_handoff = {
        "tid": "t001",
        "attempt": 1,
        "execution_id": "exec_t001_v2",
        "status": "done",
        "branch": "t001_alpha",
        "base_sha": base_sha,
        "spec_source_sha": base_sha,
        "tests": "pytest passed",
        "blackbox": "ok",
        "review": "PASS",
        "review_scope": "src/alpha.py",
        "pending": ["p001"],
        "findings": ["d001"],
    }
    _write(root / "docs/archive/tasks/t001_alpha/handoff.json", json.dumps(v2_handoff, indent=2) + "\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat(t001): finish alpha")
    impl_sha = _git(root, "rev-parse", "HEAD").stdout.strip()

    # 2. t002 (todo with AC-001) & t003 (dropped)
    _write(root / "docs/tasks/t002_beta/task.md", "# t002 beta\n\n- [ ] AC-001 实现 beta\n")
    _write(
        root / "docs/tasks/t002_beta/progress.md",
        '---\ntid: "t002"\nslug: "beta"\ntitle: "beta"\nstatus: "todo"\n'
        'branch: ""\nworktree: ""\nreview_level: "full"\ndiff_anchor: ""\nnote: ""\n---\n'
        "# Task 进展\n\n## 实施笔记\n\n无。\n",
    )
    _write(root / "docs/tasks/t003_gamma/task.md", "# t003 gamma\n")
    _write(
        root / "docs/tasks/t003_gamma/progress.md",
        '---\ntid: "t003"\nslug: "gamma"\ntitle: "gamma"\nstatus: "dropped"\n'
        'branch: ""\nworktree: ""\nreview_level: "full"\ndiff_anchor: ""\nnote: "不再推进"\n---\n'
        "# Task 进展\n\n## 实施笔记\n\n无。\n",
    )

    # 3. 4 个 pending 覆盖 todo(bug) / parked / closed(resolved) / closed(obsolete)
    _write(
        root / "docs/pending/README.md",
        "# 待办与不办总账\n\n|目录|语义|\n|---|---|\n|`docs/pending/todo/`|未闭环、待启动|\n",
    )
    _write(
        root / "docs/pending/todo/p001_fix_bug.md",
        "# p001 修复空值崩溃\n\n- 现象：传 None 时崩溃\n- 根因：入口缺少判空\n",
    )
    _write(
        root / "docs/pending/parked/p002_wait_upstream.md",
        "# p002 升级依赖\n\n- 来源：技术评审\n- 暂搁：等待上游发布\n- 处理：不办\n",
    )
    _write(
        root / "docs/archive/pending/p003_hotfix_done.md",
        "# p003 历史热修\n\n- 来源：自查\n- 内容：修正超时\n- 处理：t001；resolution=resolved；reason=已在 t001 验证\n",
    )
    _write(
        root / "docs/archive/pending/p004_old_idea.md",
        "# p004 旧方案\n\n- 来源：历史讨论\n- 处理：resolution=obsolete；reason=已被新架构替代\n",
    )

    # 4. spike / finding / spec / handoff / testing.md / AGENTS.md
    _write(
        root / "docs/spikes/s001_probe/report.md",
        '---\nsid: "s001"\nslug: "probe"\nstatus: "active"\n---\n# Spike s001\n\n参考 d001。\n',
    )
    _write(root / "docs/findings/d001_fact.md", "# d001 事实依据\n\n- 结论：已核实\n")
    _write(
        root / "docs/specs/core.md",
        "---\nslug: core\nstatus: active\ntasks: [t001]\n---\n\n# Core Spec\n\n核心契约。\n",
    )
    _write(
        root / "docs/handoff.md",
        "# 交接\n\n- 历史任务：docs/archive/tasks/t001_alpha\n- 待办：docs/pending/todo/p001_fix_bug.md\n",
    )
    _write(
        root / "docs/blueprint/testing.md",
        "# 测试\n\n## verification_policy\n\nproject_configured\n\n"
        "## verification_notes\n\nv3 迁移契约验证。\n\n## doctor_cmd\n\n无\n\n"
        "## test_cmd\n\n无\n\n## blackbox_verify\n\n无\n",
    )
    _write(
        root / "AGENTS.md",
        "# 示例消费仓\n\n这是消费项目说明。\n\n## 目录与读写规则\n\n"
        "|路径|用途|写权归属|\n|---|---|---|\n"
        "|`docs/tasks/{tid}_{slug}/`|task 工作区|模板|\n"
        "|`src/`|源码|项目|\n\n"
        "## 开发原则\n\n- 旧原则：保持现有实现。\n",
    )

    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: setup v2 consumer baseline")
    return root, impl_sha


def _prepare_source_clone(tmp_path: Path) -> tuple[Path, str]:
    source = tmp_path / "source"
    res = _run(["git", "clone", "--shared", str(FACTORY_ROOT), str(source)])
    assert res.returncode == 0, res.stderr
    shutil.rmtree(source / "repo")
    shutil.copytree(
        PRODUCT,
        source / "repo",
        symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
    )
    if _git(source, "status", "--porcelain").stdout.strip():
        _git(source, "add", "-A")
        _git(source, "commit", "-m", "test: current v3 template snapshot")
    pin = _git(source, "rev-parse", "HEAD").stdout.strip()
    return source, pin


def test_v2_to_v3_unified_migration_e2e_and_contract_tests(
    tmp_path: Path, monkeypatch
) -> None:
    install_fake_md_kx(tmp_path, monkeypatch)
    consumer, impl_sha = _build_v2_consumer(tmp_path)
    source, pin = _prepare_source_clone(tmp_path)

    sync_cmd = [
        sys.executable,
        str(source / "repo/.repo_template/scripts/repo_sync.py"),
        "--consumer",
        str(consumer),
        "--source",
        str(source),
        "--checkout",
        str(source),
    ]

    plan_res = _run([*sync_cmd, "plan"])
    assert plan_res.returncode == 0, plan_res.stdout + plan_res.stderr
    assert "docs/pending" in plan_res.stdout

    apply_res = _run([*sync_cmd, "apply", "--expected-commit", pin, "--skip-tests"])
    assert apply_res.returncode == 0, apply_res.stdout + apply_res.stderr

    # 1. docs/pending/ 彻底并入 docs/tasks/t0004~t0007 并删除
    assert not (consumer / "docs/pending").exists()
    assert not (consumer / "docs/archive/pending").exists()
    assert not (consumer / "docs/archive/tasks").exists()

    schema = json.loads((consumer / ".repo_template/entity_schema.json").read_text(encoding="utf-8"))
    assert schema["version"] == SCHEMA_VERSION == 3
    assert set(schema["entities"]) == {"task", "spike", "finding"}

    expected_migrated = {
        "t0004_fix_bug": ("draft", "bug", "", ""),
        "t0005_wait_upstream": ("parked", "entry", "", ""),
        "t0006_hotfix_done": ("done", "entry", "direct", ""),
        "t0007_old_idea": ("dropped", "entry", "", "obsolete"),
    }
    for folder, (st, kind, dmode, res_val) in expected_migrated.items():
        task_dir = consumer / "docs/tasks" / folder
        assert (task_dir / "task.md").is_file(), folder
        fm, _ = parse_front_matter(task_dir / "progress.md")
        assert fm["status"] == st, (folder, fm)
        assert fm["kind"] == kind, (folder, fm)
        assert fm["delivery_mode"] == dmode, (folder, fm)
        assert fm["resolution"] == res_val, (folder, fm)
        if st == "done":
            h_done = json.loads((task_dir / "handoff.json").read_text(encoding="utf-8"))
            assert h_done["delivery_mode"] == "direct"

    # 2. 存量 tasks、handoff.json 血缘锚点、specs、findings、spikes 与下线技能清理
    h1 = json.loads((consumer / "docs/tasks/t0001_alpha/handoff.json").read_text(encoding="utf-8"))
    assert h1["tid"] == "t0001"
    assert h1["delivery_mode"] == "standard"
    assert h1["follow_up_tasks"] == ["t0004"]
    assert h1["findings"] == ["d0001"]
    assert h1["legacy_impl_sha"] == impl_sha

    assert "AC-0001" in (consumer / "docs/tasks/t0002_beta/task.md").read_text(encoding="utf-8")
    fm3, _ = parse_front_matter(consumer / "docs/tasks/t0003_gamma/progress.md")
    assert fm3["status"] == "dropped" and fm3["resolution"] == "rejected"

    assert (consumer / "docs/spikes/s0001_probe/report.md").is_file()
    assert (consumer / "docs/findings/d0001_fact.md").is_file()
    specs = {s["slug"]: s for s in load_specs(consumer)}
    assert specs["core"]["tasks"] == ["t0001"]

    handoff_doc = (consumer / "docs/handoff.md").read_text(encoding="utf-8")
    assert "docs/tasks/t0004_fix_bug/task.md" in handoff_doc
    assert "docs/pending/" not in handoff_doc

    assert not (consumer / ".repo_template/skills/task-schedule").exists()
    assert not (consumer / ".repo_template/skills/task-combine").exists()

    # 提交同步迁移并验收事务，随后验证血缘、重跑幂等、CLI 与消费仓契约测试全部通过
    _git(consumer, "add", "-A")
    _git(consumer, "commit", "--no-verify", "-m", "chore: sync and migrate to v3")
    monkeypatch.setattr("template_sync.transaction._run_tests", lambda _r: True)
    assert cmd_transaction(argparse.Namespace(sync=ctx.SyncContext.for_consumer(consumer), action="accept")) == 0
    assert json.loads((common_state_dir(consumer) / "sync_transaction/transaction.json").read_text())["status"] == "accepted"

    assert _dependency_implementations("t0001", repo=RepoContext.for_root(consumer)) == [impl_sha]

    second_apply = _run([*sync_cmd, "apply", "--expected-commit", pin, "--skip-tests"])
    assert second_apply.returncode == 0, second_apply.stdout + second_apply.stderr
    assert not _git(consumer, "status", "--porcelain").stdout.strip()

    for args in (["list"], ["show", "t0001"], ["plan"]):
        cli_res = _run([sys.executable, str(consumer / ".repo_template/scripts/task.py"), *args], cwd=consumer)
        assert cli_res.returncode == 0, f"{args}: {cli_res.stdout}\n{cli_res.stderr}"

    tpl_prog = (consumer / ".repo_template/docs/task_template/progress.md").read_text(encoding="utf-8")
    assert "task.py specs --json" in tpl_prog
    assert "task.py specs list" not in tpl_prog

    contract_res = _run(
        [
            "pytest", ".repo_template/tests", "-q", "-m", "contract",
            "-p", "no:cacheprovider", "--basetemp", str(tmp_path / "contract_basetemp"),
        ],
        cwd=consumer,
    )
    assert contract_res.returncode == 0, contract_res.stdout + contract_res.stderr


def test_v2_to_v3_overflow_archive_entity_blocks_apply_and_rolls_back(tmp_path: Path, monkeypatch) -> None:
    """P1 #1：repo_sync apply 遇到存量五位归档 Task/Spike/Pending 时必须阻断且完整保留源文件。"""
    install_fake_md_kx(tmp_path, monkeypatch)
    consumer, _ = _build_v2_consumer(tmp_path)
    _write(consumer / "docs/archive/tasks/t10000_overflow/task.md", "# t10000\n")
    _write(
        consumer / "docs/archive/tasks/t10000_overflow/progress.md",
        '---\ntid: "t10000"\nslug: "overflow"\nstatus: "done"\n---\n# Task\n',
    )
    _write(
        consumer / "docs/archive/spikes/s10000_overflow/report.md",
        "# Spike\n\n## 结论\nok\n\n## 关联 findings\n- d001\n",
    )
    _write(consumer / "docs/pending/todo/p10000_overflow.md", "# p10000\n\n- 处理：未开\n")
    _git(consumer, "add", "-A")
    _git(consumer, "commit", "-m", "chore: add 5-digit overflow legacy entities")

    source, pin = _prepare_source_clone(tmp_path)
    apply_res = _run([
        sys.executable,
        str(source / "repo/.repo_template/scripts/repo_sync.py"),
        "--consumer", str(consumer),
        "--source", str(source),
        "--checkout", str(source),
        "apply", "--expected-commit", pin, "--skip-tests",
    ])
    assert apply_res.returncode != 0
    combined = apply_res.stdout + apply_res.stderr
    assert "超出 v3 四位上限 9999" in combined or "位数/零填充非法" in combined
    assert (consumer / "docs/archive/tasks/t10000_overflow/progress.md").is_file()
    assert (consumer / "docs/archive/spikes/s10000_overflow/report.md").is_file()
    assert (consumer / "docs/pending/todo/p10000_overflow.md").is_file()


def test_v2_to_v3_closed_pending_with_3digit_ac_normalizes_and_converges(
    tmp_path: Path, monkeypatch
) -> None:
    """回归：closed pending 含三位 AC 与 finding 引用时，转换后全部升四位并完成 entity-created-at 收敛。"""
    from template_sync.entity_storage_migration import entity_storage_migration_status

    install_fake_md_kx(tmp_path, monkeypatch)
    consumer, _ = _build_v2_consumer(tmp_path)
    _write(
        consumer / "docs/pending/p009_telegram_live_user_session_e2e.md",
        "---\n"
        'pid: "p009"\n'
        'slug: "telegram_live_user_session_e2e"\n'
        'status: "closed"\n'
        'resolution: "resolved"\n'
        'reason: "已完成 E2E 验证并处理 t001_code_f001"\n'
        "---\n\n"
        "# p009 telegram live user session e2e\n\n"
        "- 内容：验证 AC-001/AC-002/AC-003 与 AC-000（占位符），保留 fenced 例证；处理 t001_code_f001。\n\n"
        "```text\n"
        "AC-009 围栏示例原样保留\n"
        "```\n",
    )
    _git(consumer, "add", "-A")
    _git(consumer, "commit", "-m", "chore: add closed pending p009 with 3-digit ACs")

    source, pin = _prepare_source_clone(tmp_path)
    sync_cmd = [
        sys.executable,
        str(source / "repo/.repo_template/scripts/repo_sync.py"),
        "--consumer", str(consumer),
        "--source", str(source),
        "--checkout", str(source),
    ]
    apply_res = _run([*sync_cmd, "apply", "--expected-commit", pin, "--skip-tests"])
    assert apply_res.returncode == 0, apply_res.stdout + apply_res.stderr

    converted_dir = consumer / "docs/tasks/t0008_telegram_live_user_session_e2e"
    assert (converted_dir / "task.md").is_file()
    spec_text = (converted_dir / "task.md").read_text(encoding="utf-8")
    for expected in ("AC-0001", "AC-0002", "AC-0003", "AC-000", "AC-009 围栏示例原样保留"):
        assert expected in spec_text
    for stale in ("AC-001", "AC-002", "AC-003"):
        assert stale not in spec_text

    fm, prog_body = parse_front_matter(converted_dir / "progress.md")
    assert fm["status"] == "done" and fm["delivery_mode"] == "direct"
    assert fm["created_at"] != ""
    assert "t0001_code_f0001" in prog_body
    assert "t001_code_f001" not in prog_body

    assert entity_storage_migration_status(sync=ctx.SyncContext.for_consumer(consumer)) == []

    _git(consumer, "add", "-A")
    _git(consumer, "commit", "--no-verify", "-m", "chore: sync and migrate closed pending")
    monkeypatch.setattr("template_sync.transaction._run_tests", lambda _r: True)
    assert cmd_transaction(argparse.Namespace(sync=ctx.SyncContext.for_consumer(consumer), action="accept")) == 0

    second_apply = _run([*sync_cmd, "apply", "--expected-commit", pin, "--skip-tests"])
    assert second_apply.returncode == 0, second_apply.stdout + second_apply.stderr
    assert not _git(consumer, "status", "--porcelain").stdout.strip()


def test_v2_to_v3_pending_preserves_attachment_links_urls_and_cjk_ac_boundaries(
    tmp_path: Path, monkeypatch
) -> None:
    """回归（审阅 01 & 05）：迁移不改坏附件名/外链并准确重定位，中文紧邻 AC 正确升级且保留零占位。"""
    from template_sync.entity_storage_migration import entity_storage_migration_status

    install_fake_md_kx(tmp_path, monkeypatch)
    consumer, _ = _build_v2_consumer(tmp_path)
    _write(consumer / "assets/AC-009.txt", "ac evidence\n")
    _write(consumer / "assets/t001_code_f001.txt", "finding evidence\n")
    _write(
        consumer / "docs/pending/p009_links_and_cjk.md",
        "---\n"
        'pid: "p009"\n'
        'slug: "links_and_cjk"\n'
        'status: "closed"\n'
        'resolution: "resolved"\n'
        'reason: "核对附件 ../../assets/t001_code_f001.txt 并处理t001_code_f001完成（保留 t000_code_f001 与 t001_code_f000占位）"\n'
        "---\n\n"
        "# p009 links and cjk\n\n"
        "- 内容：见 [附件](../../assets/AC-009.txt)、裸路径 ../../assets/AC-009.txt 与外链 https://example.com/AC-003，验收AC-002通过；"
        "保留 AC-000占位 与 AC-000（占位）。\n",
    )
    _git(consumer, "add", "-A")
    _git(consumer, "commit", "-m", "chore: add pending with attachments, url, and cjk AC boundaries")

    source, pin = _prepare_source_clone(tmp_path)
    sync_cmd = [
        sys.executable,
        str(source / "repo/.repo_template/scripts/repo_sync.py"),
        "--consumer", str(consumer),
        "--source", str(source),
        "--checkout", str(source),
    ]
    apply_res = _run([*sync_cmd, "apply", "--expected-commit", pin, "--skip-tests"])
    assert apply_res.returncode == 0, apply_res.stdout + apply_res.stderr

    converted_dir = consumer / "docs/tasks/t0008_links_and_cjk"
    spec_text = (converted_dir / "task.md").read_text(encoding="utf-8")
    assert "[附件](../../../assets/AC-009.txt)" in spec_text
    assert "裸路径 ../../../assets/AC-009.txt" in spec_text
    assert "https://example.com/AC-003" in spec_text
    assert "AC-0009.txt" not in spec_text
    assert "https://example.com/AC-0003" not in spec_text
    assert "验收AC-0002通过" in spec_text
    assert "验收AC-002通过" not in spec_text
    assert "AC-000占位" in spec_text
    assert "AC-000（占位）" in spec_text
    assert "AC-0000" not in spec_text

    _, prog_body = parse_front_matter(converted_dir / "progress.md")
    assert "../../../assets/t001_code_f001.txt" in prog_body
    assert "t0001_code_f0001.txt" not in prog_body
    assert "处理t0001_code_f0001完成" in prog_body
    assert "t000_code_f001" in prog_body
    assert "t001_code_f000占位" in prog_body
    assert entity_storage_migration_status(sync=ctx.SyncContext.for_consumer(consumer)) == []
