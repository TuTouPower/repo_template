"""docs/specs front matter（两键静态身份）与 progress.md 单向 spec 反向聚合。"""

from pathlib import Path

from . import context as ctx
from .documents import parse_front_matter_text, tid_sort_key
from .git_ops import _git
from .store import discover_effective_tasks, git_text_at_ref

SPECS_DIR = "docs/specs"
SPEC_SLUG_RE = ctx.SLUG_RE
SPEC_STATUSES = ("active", "retired")
SPEC_FM_KEYS = frozenset({"slug", "status"})


class SpecError(ctx.TaskDataError):
    pass


def parse_spec_slug_list(value: str | list[str] | None, *, source: str) -> list[str]:
    """解析 progress.md front matter 的单向 spec 声明（空串表示无关联；拒绝空项如 ',' 或 'a,,b'）。"""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        if not value.strip():
            return []
        raw_parts = value.split(",")
        tokens: list[str] = []
        for part in raw_parts:
            token = part.strip()
            if not token:
                raise SpecError(f"{source}: spec 存在空项（拒绝尾随/连续逗号）：{value!r}")
            tokens.append(token)
    elif isinstance(value, list):
        tokens = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise SpecError(f"{source}: spec 列表包含空项或非字符串：{item!r}")
            tokens.append(item.strip())
    else:
        raise SpecError(f"{source}: spec 须为逗号分隔文本或列表")
    for token in tokens:
        if not SPEC_SLUG_RE.fullmatch(token):
            raise SpecError(f"{source}: spec slug 非法：{token!r}（须匹配 {SPEC_SLUG_RE.pattern}）")
    if len(tokens) != len(set(tokens)):
        raise SpecError(f"{source}: spec 存在重复 slug")
    return tokens


def build_spec(
    slug: str, status: str, body: str,
    *, source: str, path: Path | None = None,
) -> dict:
    """校验 spec 字段并构造记录；文本读取与迁移共用唯一语义入口。"""
    if path is not None and slug != path.stem:
        raise SpecError(f"{source}: slug 必须与文件名一致（{slug!r} != {path.stem!r}）")
    if not isinstance(slug, str) or not SPEC_SLUG_RE.fullmatch(slug):
        raise SpecError(f"{source}: slug 须匹配 {SPEC_SLUG_RE.pattern}")
    if status not in SPEC_STATUSES:
        raise SpecError(f"{source}: status 只允许 active/retired（实得 {status!r}）")
    title = slug
    for line in body.splitlines():
        if line.startswith("# "):
            title = line[2:].strip()
            break
    record = {
        "slug": slug,
        "status": status,
        "title": title,
        "body": body,
    }
    if path is not None:
        record["path"] = path
    return record


def parse_spec_text(
    text: str, *, source: str, path: Path | None = None,
) -> dict:
    """解析 front matter 后由 build_spec 校验字段，语法错误统一抛 SpecError。

    front matter 只允许 slug/status 两个键；关联 task 列表由各任务 progress.md 的 spec 字段反向聚合。
    """
    try:
        fm, body = parse_front_matter_text(text, source=source)
    except ctx.TaskDataError as error:
        raise SpecError(str(error)) from error
    extra = sorted(set(fm) - SPEC_FM_KEYS)
    if extra:
        raise SpecError(
            f"{source}: front matter 只允许 slug/status 两个键，多余字段：{', '.join(extra)}"
        )
    return build_spec(
        fm.get("slug", ""), fm.get("status", ""), body,
        source=source, path=path,
    )


def render_spec_text(slug: str, status: str, body: str) -> str:
    lines = ["---", f"slug: {slug}", f"status: {status}", "---", ""]
    return "\n".join(lines) + body.lstrip("\n")


def load_spec(path: Path, *, root: Path | None = None) -> dict:
    source = str(path.relative_to(root).as_posix()) if root is not None and path.is_relative_to(root) else str(path)
    if path.is_symlink():
        raise SpecError(f"spec 文件不能是软链：{source}")
    if root is not None:
        specs_root = (Path(root) / SPECS_DIR).resolve()
        if (Path(root) / SPECS_DIR).is_symlink():
            raise SpecError(f"{SPECS_DIR} 不能是软链目录")
        try:
            resolved = path.resolve(strict=True)
        except OSError as error:
            raise SpecError(f"spec 无法读取：{source}（{error}）") from error
        if not resolved.is_relative_to(specs_root):
            raise SpecError(f"spec 路径越出 {SPECS_DIR} 边界：{source}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise SpecError(f"spec 无法读取：{source}（{error}）") from error
    return parse_spec_text(text, source=source, path=path)


def _unique_specs(specs: list[dict]) -> list[dict]:
    seen: set[str] = set()
    for spec in specs:
        if spec["slug"] in seen:
            raise SpecError(f"spec slug 重复：{spec['slug']}")
        seen.add(spec["slug"])
    return specs


def load_specs(root: Path | str, *, include_retired: bool = True) -> list[dict]:
    root = Path(root)
    directory = root / SPECS_DIR
    if directory.is_symlink():
        raise SpecError(f"{SPECS_DIR} 不能是软链目录")
    if not directory.is_dir():
        return []
    specs = _unique_specs([
        load_spec(path, root=root)
        for path in sorted(directory.glob("*.md"))
    ])
    return [spec for spec in specs if include_retired or spec["status"] == "active"]


def _spec_paths_at_ref(ref: str, *, root: Path | None, repo: ctx.RepoContext) -> list[str]:
    result = _git(
        [
            "ls-tree", "-r", "-z", "--name-only", "--end-of-options",
            ref, "--", SPECS_DIR,
        ],
        root=root, repo=repo,
    )
    if result.returncode != 0:
        raise SpecError(f"无法读取 {ref!r} 中 {SPECS_DIR}：{result.stderr.strip()}")
    return sorted(
        path for path in result.stdout.split("\0")
        if path.startswith(SPECS_DIR + "/") and path.endswith(".md")
    )


def load_specs_at_ref(
    ref: str, *, root: Path | None = None, repo: ctx.RepoContext,
    include_retired: bool = True,
) -> list[dict]:
    specs = _unique_specs([
        parse_spec_text(
            git_text_at_ref(ref, path, root=root, repo=repo),
            source=f"{ref}:{path}",
            path=Path(path),
        )
        for path in _spec_paths_at_ref(ref, root=root, repo=repo)
    ])
    return [spec for spec in specs if include_retired or spec["status"] == "active"]


def active_specs(root: Path | str) -> list[dict]:
    return load_specs(root, include_retired=False)


def spec_tasks_map(
    root: Path | str, *, repo: ctx.RepoContext | None = None,
) -> dict[str, list[str]]:
    """从各 task 的 progress.md front matter `spec` 字段反向聚合每个 spec 下的 tid 列表。"""
    resolved_root = Path(root)
    resolved_repo = repo if repo is not None else ctx.RepoContext.for_root(resolved_root)
    mapping: dict[str, set[str]] = {}
    if (resolved_root / ".git").exists():
        tasks = discover_effective_tasks(repo=resolved_repo)
        for tid, record in tasks.items():
            if record.get("status") == "corrupt":
                continue
            for slug in parse_spec_slug_list(record.get("spec", ""), source=f"{tid}.spec"):
                mapping.setdefault(slug, set()).add(tid)
    else:
        from .documents import parse_front_matter

        tasks_dir = resolved_root / "docs" / "tasks"
        if tasks_dir.is_dir():
            for entry in sorted(tasks_dir.iterdir()):
                progress = entry / "progress.md"
                if (
                    not entry.is_dir()
                    or entry.is_symlink()
                    or entry.name.startswith(".tmp_")
                    or not progress.is_file()
                    or progress.is_symlink()
                ):
                    continue
                fm, _ = parse_front_matter(progress)
                tid = fm.get("tid", "")
                if not tid or tid == "t0000":
                    continue
                for slug in parse_spec_slug_list(fm.get("spec", ""), source=f"{tid}.spec"):
                    mapping.setdefault(slug, set()).add(tid)
    return {
        slug: sorted(tids, key=tid_sort_key)
        for slug, tids in mapping.items()
    }


def _validate_spec_slugs_against(
    slugs: list[str],
    all_specs: list[dict],
    *,
    source: str,
    require_active: bool = True,
) -> list[str]:
    all_slugs = {spec["slug"]: spec["status"] for spec in all_specs}
    active = {slug for slug, status in all_slugs.items() if status == "active"}
    valid = active if require_active else set(all_slugs)
    missing = [slug for slug in slugs if slug not in valid]
    if missing:
        details = []
        for slug in missing:
            if slug in all_slugs:
                details.append(f"{slug}（已 {all_slugs[slug]}）")
            else:
                details.append(f"{slug}（不存在 docs/specs/{slug}.md）")
        raise SpecError(
            f"{source}: spec 引用无效：{', '.join(details)}；"
            f"有效 active spec：{sorted(active) or '无'}"
        )
    return slugs


def validate_task_spec_refs(
    root: Path | str, fm: dict, *, source: str, require_active: bool = True,
) -> list[str]:
    """校验 progress.md front matter 声明的 spec slug 均指向现存 spec（默认须为 active）。"""
    slugs = parse_spec_slug_list(fm.get("spec", ""), source=source)
    if not slugs:
        return []
    return _validate_spec_slugs_against(
        slugs,
        load_specs(root, include_retired=True),
        source=source,
        require_active=require_active,
    )


def validate_task_spec_refs_at_ref(
    ref: str,
    fm: dict,
    *,
    source: str,
    require_active: bool = True,
    repo: ctx.RepoContext,
) -> list[str]:
    """在指定 Git ref 快照内校验 progress.md 声明的 spec slug 存在且满足 active 约束。"""
    slugs = parse_spec_slug_list(fm.get("spec", ""), source=source)
    if not slugs:
        return []
    return _validate_spec_slugs_against(
        slugs,
        load_specs_at_ref(ref, repo=repo, include_retired=True),
        source=source,
        require_active=require_active,
    )


def retired_spec_paths(root: Path | str) -> set[str]:
    return {
        spec["path"].relative_to(Path(root)).as_posix()
        for spec in load_specs(root, include_retired=True)
        if spec["status"] == "retired"
    }


def validate_specs(root: Path | str) -> list[str]:
    """逐文件检查全部 docs/specs/*.md，汇总所有违规项而非首个异常短路。"""
    root_path = Path(root)
    directory = root_path / SPECS_DIR
    if directory.is_symlink():
        return [f"{SPECS_DIR} 不能是软链目录"]
    if not directory.is_dir():
        return []
    errors: list[str] = []
    seen: set[str] = set()
    for path in sorted(directory.glob("*.md")):
        try:
            spec = load_spec(path, root=root_path)
        except SpecError as error:
            errors.append(str(error))
            continue
        if spec["slug"] in seen:
            errors.append(f"spec slug 重复：{spec['slug']}")
        else:
            seen.add(spec["slug"])
    return errors


def cmd_specs_list(args) -> None:
    import json

    all_local = load_specs(args.repo.root, include_retired=True)
    known_local = {spec["slug"] for spec in all_local}
    specs = [spec for spec in all_local if args.all or spec["status"] == "active"]
    tasks_by_spec = spec_tasks_map(args.repo.root, repo=args.repo)
    rows = [
        {
            "slug": spec["slug"],
            "path": spec["path"].relative_to(args.repo.root).as_posix(),
            "status": spec["status"],
            "tasks": tasks_by_spec.get(spec["slug"], []),
            "title": spec["title"],
        }
        for spec in specs
    ]
    for slug in sorted(set(tasks_by_spec) - known_local):
        rows.append({
            "slug": slug,
            "path": f"{SPECS_DIR}/{slug}.md",
            "status": "unmerged",
            "tasks": tasks_by_spec[slug],
            "title": "（未合入当前工作区）",
        })
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    for row in rows:
        print(f"{row['slug']}\t{row['status']}\t{','.join(row['tasks'])}\t{row['path']}")
