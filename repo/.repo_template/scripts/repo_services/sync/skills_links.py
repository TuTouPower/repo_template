"""宿主 skill 软链与 opencode 命令薄层的状态、修复与 link-skills 子命令。"""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from repo_persistence.transaction_store import FileTransaction, SYNC_TRANSACTION_DIR, state_transaction

from repo_services import skill_registry

from . import context as ctx
from .assets import _dir_has_diff
from .common import _load_json_object, consumer_locked
from .state import require_no_legacy_state


def _ensure_symlink(
    link: Path, target_rel: str, expected: Path, changed: set[Path],
    reports: list[str], sync: ctx.SyncContext,
) -> None:
    if link.is_symlink():
        if link.resolve() == expected:
            return
        link.unlink()
        os.symlink(target_rel, link)
        changed.add(link)
        return
    if link.is_dir():
        # 旧架构残留：宿主位曾是模板同步进去的真实目录。只允许删除与模板
        # skills 真相源同名的管理内容；任何额外文件（sync_state.json 等用户数据）
        # 都属未管理，拒绝 rmtree，防止转软链时静默删除本地数据。
        managed_names = {p.name for p in expected.iterdir()} if expected.is_dir() else set()
        unmanaged = sorted(
            item.name for item in link.iterdir()
            if item.name not in managed_names and item.name not in ctx.NOISE_NAMES
        )
        if unmanaged:
            raise ctx.SyncError(
                f"{sync.rel(link)} 是含未管理文件的真实目录（{', '.join(unmanaged)}），"
                "拒绝删除转软链；先备份并人工清理后重跑"
            )
        shutil.rmtree(link)
        os.symlink(target_rel, link)
        changed.add(link)
        reports.append(f"{sync.rel(link)} 旧真实目录已转软链（原内容入回滚栈）")
        return
    if link.exists():
        reports.append(f"{sync.rel(link)} 非本机制管理，跳过")
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target_rel, link)
    changed.add(link)


def repair_symlinks(changed: set[Path], sync: ctx.SyncContext) -> list[str]:
    """建/修 .agents/skills 软链，指向 .repo_template/skills/；清理已删除 skill 的残留软链及已退役 .claude/skills 受管软链。"""
    reports: list[str] = []
    valid_names = set()
    if sync.skills_src.exists():
        for entry in sync.skills_src.iterdir():
            if not entry.is_dir():
                continue
            valid_names.add(entry.name)
            expected = entry.resolve()
            _ensure_symlink(
                sync.skills_agents / entry.name,
                os.path.join("..", "..", ".repo_template", "skills", entry.name),
                expected, changed, reports, sync,
            )
    if sync.skills_agents.exists():
        for item in sorted(sync.skills_agents.iterdir()):
            if not item.is_symlink() or item.name in valid_names:
                continue
            try:
                target_resolved = item.resolve(strict=False)
                skills_src_resolved = sync.skills_src.resolve()
                is_managed = (
                    target_resolved != skills_src_resolved
                    and target_resolved.is_relative_to(skills_src_resolved)
                )
            except (OSError, ValueError):
                is_managed = False
            if is_managed:
                item.unlink()
                changed.add(item)
                reports.append(f"{sync.rel(item)} 已清理（对应 skill 已删除）")
    # 清理已退役的 .claude/skills 受管软链（拒绝跟随软链化的 .claude 或 .claude/skills）
    claude_root = sync.consumer / ".claude"
    if claude_root.is_symlink() or sync.skills_claude.is_symlink():
        reports.append(".claude 或 .claude/skills 为软链，跳过清理（拒绝跟随仓外目录）")
    elif sync.skills_claude.exists() and sync.skills_claude.is_dir():
        skills_src_resolved = sync.skills_src.resolve()
        for item in sorted(sync.skills_claude.iterdir()):
            if not item.is_symlink():
                continue
            try:
                target_resolved = item.resolve(strict=False)
                is_managed = (
                    target_resolved != skills_src_resolved
                    and target_resolved.is_relative_to(skills_src_resolved)
                )
            except (OSError, ValueError):
                is_managed = False
            if is_managed:
                item.unlink()
                changed.add(item)
                reports.append(f"{sync.rel(item)} 已清理（.claude/skills 已退役）")
    return reports


def _skill_description(skill_dir: Path, name: str) -> str:
    """读 SKILL.md frontmatter 的 description；缺失/无意义时回退。

    复用 skill_registry.parse_skill_frontmatter，正确处理带引号与折叠块（`>` / `|`）
    描述；多行描述压成单行，避免写坏 opencode 命令的双引号 frontmatter。
    """
    desc = f"Run {name} skill"
    try:
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        frontmatter, _ = skill_registry.parse_skill_frontmatter(name, text)
    except (OSError, ValueError):
        return desc
    value = frontmatter.get("description")
    if isinstance(value, str):
        normalized = " ".join(value.split())
        if normalized and normalized.lower() != "none":
            desc = normalized
    return desc.replace('"', "'")


def _expected_opencode_command_content(name: str, sync: ctx.SyncContext) -> str:
    return (
        "---\n"
        f'description: "{_skill_description(sync.skills_src / name, name)}"\n'
        "---\n"
        f"> {ctx.COMMAND_MARKER} '{name}'. Do not edit directly.\n\n"
        f"Load and execute the `{name}` skill via the `skill` tool, "
        "following its SKILL.md instructions.\n\n"
        "User arguments: $ARGUMENTS\n"
    )


def _load_skill_roles(sync: ctx.SyncContext) -> dict:
    path = sync.skills_src / "registry.json"
    if not path.exists():
        raise ctx.SyncError(
            "skills/registry.json 缺失：无法判定 skill 公开角色，"
            "拒绝生成 opencode 命令薄层；先补登记后重跑"
        )
    data = _load_json_object(path, "skills/registry.json")
    roles = data.get("skills")
    if not isinstance(roles, dict):
        raise ctx.SyncError("skills/registry.json 结构错误：缺 skills 对象")
    return roles


def _public_skill_names(names: list[str], sync: ctx.SyncContext) -> list[str]:
    """校验 registry 覆盖全部 skill；缺失/未登记/条目非对象即 fail-closed，apply 与 link-skills 同口径。

    status / plan 调用方须自行捕获本函数经 opencode_commands_status 抛出的
    SyncError 并降级为 BLOCKED 待办（指引补登记），不得在此直接放行。
    """
    roles = _load_skill_roles(sync)
    missing = sorted(name for name in names if name not in roles)
    if missing:
        raise ctx.SyncError(
            "skills/registry.json 未登记 skill：" + ", ".join(missing) + "；先补登记后重跑"
        )
    bad = sorted(name for name in names if not isinstance(roles[name], dict))
    if bad:
        raise ctx.SyncError(
            "skills/registry.json 条目结构错误（须为对象）："
            + ", ".join(bad)
            + "；先补登记后重跑"
        )
    return [name for name in names if roles[name].get("role") == "public"]


def opencode_commands_status(sync: ctx.SyncContext) -> list[dict]:
    """返回 opencode 命令薄层状态：[{"name": ..., "rel": ..., "state": ..., "desc": ...}]。"""
    items = []
    if not sync.skills_src.exists():
        return items
    names = sorted(e.name for e in sync.skills_src.iterdir() if e.is_dir())
    names = _public_skill_names(names, sync)
    for name in names:
        dest = sync.commands_opencode / f"{name}.md"
        expected = _expected_opencode_command_content(name, sync)
        if dest.is_symlink():
            items.append({
                "name": name,
                "rel": sync.rel(dest),
                "state": "unmanaged",
                "desc": "命令薄层为软链，跳过",
            })
        elif not dest.exists():
            items.append({
                "name": name,
                "rel": sync.rel(dest),
                "state": "create",
                "desc": "缺失命令薄层（apply 生成）",
            })
        elif not dest.is_file():
            items.append({
                "name": name,
                "rel": sync.rel(dest),
                "state": "unmanaged",
                "desc": "非文件目标，跳过",
            })
        else:
            try:
                existing = dest.read_text(encoding="utf-8")
                if existing == expected:
                    items.append({
                        "name": name,
                        "rel": sync.rel(dest),
                        "state": "same",
                        "desc": "一致",
                    })
                elif ctx.COMMAND_MARKER not in existing:
                    items.append({
                        "name": name,
                        "rel": sync.rel(dest),
                        "state": "unmanaged",
                        "desc": "疑似手写命令，跳过",
                    })
                else:
                    items.append({
                        "name": name,
                        "rel": sync.rel(dest),
                        "state": "update",
                        "desc": "描述或正文已漂移（apply 更新）",
                    })
            except OSError:
                continue

    if sync.commands_opencode.exists() and sync.commands_opencode.is_dir():
        for md in sorted(sync.commands_opencode.glob("*.md")):
            if md.stem not in names:
                try:
                    text = md.read_text(encoding="utf-8")
                    if ctx.COMMAND_MARKER in text:
                        items.append({
                            "name": md.stem,
                            "rel": sync.rel(md),
                            "state": "cleanup",
                            "desc": "skill 已移除，残留薄层（apply 清理）",
                        })
                except OSError:
                    continue
    return items


def sync_opencode_commands(changed: set[Path], sync: ctx.SyncContext) -> list[str]:
    """项目级 opencode 命令薄层：每个 skill 生成同名 /<skill> 命令。

    opencode 能直接识别 .agents/skills，但缺 / 触发器。命令正文只做一件事：
    让 agent 经 skill 工具加载执行对应 skill，$ARGUMENTS 透传。description
    取自 SKILL.md frontmatter（SKILL.md 是唯一真相源）。
    手写命令（无本机制标记）永不覆盖/删除；skill 删除后仅清理带标记残留。
    """
    reports: list[str] = []
    if not sync.skills_src.exists():
        return reports
    sync.commands_opencode.mkdir(parents=True, exist_ok=True)
    names = sorted(e.name for e in sync.skills_src.iterdir() if e.is_dir())
    names = _public_skill_names(names, sync)
    for name in names:
        content = _expected_opencode_command_content(name, sync)
        dest = sync.commands_opencode / f"{name}.md"
        if dest.is_symlink():
            # write_text 会跟随软链覆盖事务外目标；事务只备份链接，回滚无法恢复。
            reports.append(f"{sync.rel(dest)} 为软链，跳过（避免覆盖事务外目标）")
            continue
        if dest.exists() and not dest.is_file():
            continue
        if dest.is_file():
            existing = dest.read_text(encoding="utf-8")
            if existing == content:
                continue
            if ctx.COMMAND_MARKER not in existing:
                reports.append(f"{sync.rel(dest)} 疑似手写命令（与 skill 同名），跳过")
                continue
        dest.write_text(content, encoding="utf-8")
        changed.add(dest)
    for md in sync.commands_opencode.glob("*.md"):
        if md.stem in names:
            continue
        try:
            if ctx.COMMAND_MARKER in md.read_text(encoding="utf-8"):
                md.unlink()
                changed.add(md)
        except OSError:
            continue
    return reports


def _is_skill_noise(name: str) -> bool:
    return name in ctx.NOISE_NAMES or name in ctx.PROTECT_NAMES or name.endswith(".pyc")


def unmanaged_template_skills(src: Path, sync: ctx.SyncContext) -> list[str]:
    """返回消费仓 .repo_template/skills/ 下既不在模板源也不在退役名单中的未知条目名。"""
    if sync.skills_src.is_symlink() or not sync.skills_src.is_dir():
        return []
    src_skills = src / ".repo_template/skills"
    src_names = (
        {entry.name for entry in src_skills.iterdir() if not _is_skill_noise(entry.name)}
        if src_skills.is_dir()
        else set()
    )
    unknown: list[str] = []
    for entry in sorted(sync.skills_src.iterdir(), key=lambda p: p.name):
        if _is_skill_noise(entry.name):
            continue
        if not (entry.is_dir() or entry.is_symlink()):
            continue
        if entry.name in src_names or entry.name in ctx.RETIRED_TEMPLATE_SKILLS:
            continue
        unknown.append(entry.name)
    return unknown


def skill_status(src: Path, sync: ctx.SyncContext) -> list[dict]:
    """skill 状态：模板侧 override/same；镜像内退役 retire、未知目录 unmanaged；宿主侧独有 keep、旧真实目录 stale。"""
    out: list[dict] = []
    src_skills = src / ".repo_template/skills"
    src_names: set[str] = set()
    if src_skills.exists():
        for s in sorted(src_skills.iterdir(), key=lambda p: p.name):
            if s.is_dir() and not _is_skill_noise(s.name):
                src_names.add(s.name)
                d = sync.skills_src / s.name
                diff = not d.exists() or _dir_has_diff(s, d)
                out.append({"name": s.name, "action": "override" if diff else "same"})
    if sync.skills_src.is_dir() and not sync.skills_src.is_symlink():
        for entry in sorted(sync.skills_src.iterdir(), key=lambda p: p.name):
            if _is_skill_noise(entry.name) or not (entry.is_dir() or entry.is_symlink()):
                continue
            if entry.name in src_names:
                continue
            action = "retire" if entry.name in ctx.RETIRED_TEMPLATE_SKILLS else "unmanaged"
            out.append({"name": entry.name, "action": action})
    if sync.skills_agents.exists():
        for d in sorted(sync.skills_agents.iterdir(), key=lambda p: p.name):
            if not d.is_dir():
                continue
            if d.is_symlink():
                continue
            if src_skills.exists() and (src_skills / d.name).exists():
                out.append({"name": d.name, "action": "stale"})
                continue
            out.append({"name": d.name, "action": "keep"})
    return out


def symlink_status(sync: ctx.SyncContext) -> list[dict]:
    out: list[dict] = []
    valid_names = set()
    host = sync.skills_agents
    host_rel = ".agents/skills"
    if sync.skills_src.exists():
        for entry in sync.skills_src.iterdir():
            if not entry.is_dir():
                continue
            valid_names.add(entry.name)
            link = host / entry.name
            rel = f"{host_rel}/{entry.name}"
            if link.is_symlink() and link.resolve() == entry.resolve():
                out.append({"name": entry.name, "rel": rel, "state": "ok"})
            elif link.exists() and not link.is_symlink():
                out.append({"name": entry.name, "rel": rel, "state": "convert"})
            else:
                out.append({"name": entry.name, "rel": rel, "state": "repair"})
    if host.exists():
        for entry in sorted(host.iterdir()):
            if not entry.is_symlink() or entry.name in valid_names:
                continue
            try:
                target_resolved = entry.resolve(strict=False)
                skills_src_resolved = sync.skills_src.resolve()
                is_managed = (
                    target_resolved != skills_src_resolved
                    and target_resolved.is_relative_to(skills_src_resolved)
                )
            except (OSError, ValueError):
                is_managed = False
            if is_managed:
                out.append({
                    "name": entry.name,
                    "rel": f"{host_rel}/{entry.name}",
                    "state": "cleanup",
                })
    claude_root = sync.consumer / ".claude"
    if (
        not claude_root.is_symlink()
        and not sync.skills_claude.is_symlink()
        and sync.skills_claude.exists()
        and sync.skills_claude.is_dir()
    ):
        skills_src_resolved = sync.skills_src.resolve()
        for entry in sorted(sync.skills_claude.iterdir()):
            if not entry.is_symlink():
                continue
            try:
                target_resolved = entry.resolve(strict=False)
                is_managed = (
                    target_resolved != skills_src_resolved
                    and target_resolved.is_relative_to(skills_src_resolved)
                )
            except (OSError, ValueError):
                is_managed = False
            if is_managed:
                out.append({
                    "name": entry.name,
                    "rel": f".claude/skills/{entry.name}",
                    "state": "cleanup",
                })
    return out


@consumer_locked
def cmd_link_skills(args: argparse.Namespace) -> int:
    sync: ctx.SyncContext = args.sync
    require_no_legacy_state(sync)
    changed: set[Path] = set()
    transaction = state_transaction(sync.consumer, SYNC_TRANSACTION_DIR)
    paths = [".claude/skills", ".agents/skills", ".opencode/commands"]
    try:
        transaction.begin(paths)
    except ValueError as error:
        raise ctx.SyncError(str(error)) from error
    try:
        reports = repair_symlinks(changed, sync=sync)
        reports += sync_opencode_commands(changed, sync=sync)
        transaction.applied()
        transaction.accept()
    except Exception as error:
        # 任意异常（含 KeyError / AttributeError 等嵌套结构异常）都必须回滚，
        # 绝不让 journal 停留在 applying。KeyboardInterrupt / SystemExit 属
        # BaseException，不在此捕获。
        rollback_ok = True
        try:
            transaction.rollback(automatic=True)
        except Exception as rollback_error:
            rollback_ok = False
            print(
                f"WARNING: link-skills 回滚失败（{rollback_error}），"
                f"备份保留在 {SYNC_TRANSACTION_DIR}",
                file=sys.stderr,
            )
        suffix = "已回滚" if rollback_ok else "回滚未完成，请人工恢复"
        raise ctx.SyncError(f"link-skills 失败（{error}）；{suffix}") from error
    for r in reports:
        print(f"提示: {r}")
    if not changed:
        print("软链均已正确")
    for path in sorted(changed, key=str):
        print(f"已修: {sync.rel(path)}")
    return 0
