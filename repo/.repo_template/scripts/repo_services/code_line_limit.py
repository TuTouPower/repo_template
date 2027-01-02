"""Check physical line limits for managed code files."""

import argparse
import subprocess
from pathlib import Path

CODE_SUFFIXES = frozenset({
    ".c", ".cc", ".cpp", ".cs", ".go", ".h", ".hpp", ".java", ".js",
    ".jsx", ".m", ".mm", ".php", ".py", ".rb", ".rs", ".sh", ".swift",
    ".ts", ".tsx",
})
IGNORED_PARTS = frozenset({".git", ".venv", "__pycache__", "node_modules", "target"})


def _tracked(root: Path) -> list[Path]:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True, check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return sorted(
            path for path in root.rglob("*")
            if path.is_file() and not any(part in IGNORED_PARTS for part in path.parts)
        )
    seen: list[Path] = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        path = root / raw.decode("utf-8")
        if path not in seen:
            seen.append(path)
    return seen


def _is_hook(rel: str) -> bool:
    parts = rel.split("/")
    return any(
        parts[index] == ".repo_template" and parts[index + 1] == "hooks"
        for index in range(len(parts) - 1)
    )


def violations(root: Path, limit: int = 1000, *, roots: list[str] | None = None) -> list[tuple[int, str]]:
    root = root.resolve()
    prefixes = tuple(roots or (".repo_template",))
    found = []
    for path in _tracked(root):
        rel = path.relative_to(root).as_posix()
        if not any(rel == prefix or rel.startswith(prefix.rstrip("/") + "/") for prefix in prefixes):
            continue
        if any(part in IGNORED_PARTS for part in path.parts):
            continue
        is_hook = _is_hook(rel) and not path.suffix
        if path.suffix not in CODE_SUFFIXES and not is_hook:
            continue
        if not path.is_file():
            continue
        lines = len(path.read_text(encoding="utf-8").splitlines())
        if lines > limit:
            found.append((lines, rel))
    return sorted(found, reverse=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--max-lines", type=int, default=1000)
    parser.add_argument("--path", action="append", dest="paths")
    args = parser.parse_args(argv)
    found = violations(args.root, args.max_lines, roots=args.paths)
    if found:
        print(f"代码文件超过 {args.max_lines} 行：")
        for lines, path in found:
            print(f"{lines:5} {path}")
        return 1
    print(f"代码行数检查通过：所有受管文件 <= {args.max_lines} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
