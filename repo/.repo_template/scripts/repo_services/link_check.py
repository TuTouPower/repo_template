"""Scan Markdown relative links and report missing local targets."""

import argparse
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

from repo_persistence.context import FenceState

IGNORED_PARTS = frozenset({".git", ".venv", "__pycache__", "node_modules", ".pytest_cache", ".scratch"})
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
INLINE_CODE_RE = re.compile(r"`+[^`]*`+")
SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _strip_code(text: str) -> list[str]:
    fence = FenceState()
    lines: list[str] = []
    for line in text.splitlines():
        if fence.feed(line):
            lines.append("")
            continue
        lines.append(INLINE_CODE_RE.sub("", line))
    return lines


def _link_target(raw: str) -> str:
    value = raw.strip()
    if value.startswith("<") and ">" in value:
        return value[1:value.index(">")]
    return value.split()[0] if value.split() else ""


def broken_links(root: Path, *, rels: list[str] | None = None) -> list[tuple[str, int, str]]:
    root = Path(root).resolve()
    if rels is None:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard",
             "--", "*.md"],
            capture_output=True, check=True,
        )
        candidates = sorted({
            raw.decode("utf-8") for raw in result.stdout.split(b"\0") if raw
        })
    else:
        candidates = rels
    issues: list[tuple[str, int, str]] = []
    for rel in candidates:
        if any(part in IGNORED_PARTS for part in Path(rel).parts):
            continue
        path = root / rel
        if not path.is_file() or path.suffix.lower() != ".md":
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for lineno, line in enumerate(_strip_code(text), 1):
            for match in LINK_RE.finditer(line):
                target = _link_target(match.group(1))
                if not target or target.startswith("#") or SCHEME_RE.match(target):
                    continue
                if target.startswith("/"):
                    continue
                clean = unquote(target.split("#", 1)[0].split("?", 1)[0])
                if not clean:
                    continue
                resolved = (path.parent / clean).resolve()
                if not resolved.exists():
                    issues.append((rel, lineno, target))
    return issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--path", action="append", dest="paths")
    args = parser.parse_args(argv)
    issues = broken_links(args.root, rels=args.paths)
    if issues:
        print("Markdown 断链：")
        for rel, lineno, target in issues:
            print(f"  {rel}:{lineno}: {target}")
        return 1
    print("Markdown 断链检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
