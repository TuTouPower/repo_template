"""Static architecture guards for the layered toolchain.

Rules enforced:
- no star imports, exec/eval/__import__/importlib dynamic loading;
- layered package imports only point inward;
- packages never import root CLI scripts or removed legacy packages;
- the layer import graph is acyclic, including package ``__init__`` and
  ``from . import sibling`` / ``from pkg import submodule`` forms.
"""

import argparse
import ast
from pathlib import Path

TARGET_LAYERS = ("repo_domain", "repo_persistence", "repo_services", "repo_cli")
ALLOWED_LAYER_IMPORTS = {
    "repo_domain": {"repo_domain"},
    "repo_persistence": {"repo_domain", "repo_persistence"},
    "repo_services": {"repo_domain", "repo_persistence", "repo_services"},
    "repo_cli": {"repo_domain", "repo_persistence", "repo_services", "repo_cli"},
}
LEGACY_PACKAGES = ("repo_task", "template_sync")
DYNAMIC_NAMES = frozenset({"exec", "eval", "__import__"})
DYNAMIC_ATTRS = frozenset({"exec", "eval", "import_module", "__import__"})


def python_files(root: Path):
    return sorted(path for path in root.rglob("*.py") if "__pycache__" not in path.parts)


def module_name(path: Path, scripts_dir: Path) -> str:
    rel = path.relative_to(scripts_dir).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _is_package(path: Path) -> bool:
    return path.name == "__init__.py"


def _base_package(module: str, is_package: bool) -> str:
    if is_package:
        return module
    return module.rpartition(".")[0]


def _resolve_relative_base(module: str, is_package: bool, level: int) -> str:
    base = _base_package(module, is_package)
    if level <= 1:
        return base
    parts = base.split(".") if base else []
    drop = level - 1
    if drop > len(parts):
        return ""
    return ".".join(parts[: len(parts) - drop])


def module_names(scripts_dir: Path) -> tuple[dict[str, Path], set[str]]:
    modules: dict[str, Path] = {}
    for layer in TARGET_LAYERS:
        root = scripts_dir / layer
        if not root.is_dir():
            continue
        for path in python_files(root):
            modules[module_name(path, scripts_dir)] = path
    root_scripts = {
        path.stem
        for path in scripts_dir.glob("*.py")
        if path.name != "__init__.py"
    }
    return modules, root_scripts


def _module_exists(name: str, modules: dict[str, Path], root_scripts: set[str]) -> bool:
    return name in modules or ("." not in name and name in root_scripts)


def import_targets(
    path: Path,
    module: str,
    *,
    modules: dict[str, Path] | None = None,
    root_scripts: set[str] | None = None,
) -> set[str]:
    """Return imported module names, expanding submodule import forms."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules = modules or {}
    root_scripts = root_scripts or set()
    is_package = _is_package(path)
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = _resolve_relative_base(module, is_package, node.level)
            else:
                base = node.module or ""
            if node.module and node.level:
                base = f"{base}.{node.module}" if base else node.module
            elif node.module:
                base = node.module
            if base and (node.module or not node.level):
                targets.add(base)
            for alias in node.names:
                if alias.name == "*":
                    continue
                candidate = f"{base}.{alias.name}" if base else alias.name
                if _module_exists(candidate, modules, root_scripts):
                    targets.add(candidate)
    return targets


def _dynamic_violations(path: Path, scripts_dir: Path) -> list[str]:
    rel = path.relative_to(scripts_dir).as_posix()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
            violations.append(f"{rel}:{node.lineno}: star import")
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in DYNAMIC_NAMES:
            violations.append(f"{rel}:{node.lineno}: dynamic load via {func.id}")
        elif isinstance(func, ast.Attribute) and func.attr in DYNAMIC_ATTRS:
            violations.append(f"{rel}:{node.lineno}: dynamic load via .{func.attr}")
    return violations


def _layer_violations(
    scripts_dir: Path,
    modules: dict[str, Path],
    root_scripts: set[str],
) -> list[str]:
    violations: list[str] = []
    for layer in TARGET_LAYERS:
        root = scripts_dir / layer
        if not root.is_dir():
            continue
        for path in python_files(root):
            module = module_name(path, scripts_dir)
            rel = path.relative_to(scripts_dir).as_posix()
            for target in sorted(import_targets(path, module, modules=modules, root_scripts=root_scripts)):
                root_name = target.split(".", 1)[0]
                if root_name in LEGACY_PACKAGES:
                    violations.append(f"{rel} imports legacy {target}")
                    continue
                if root_name in root_scripts:
                    violations.append(f"{rel} imports root script {target}")
                    continue
                if root_name in TARGET_LAYERS and root_name not in ALLOWED_LAYER_IMPORTS[layer]:
                    violations.append(f"{rel} imports outer layer {target}")
    return violations


def _legacy_root_violations(scripts_dir: Path) -> list[str]:
    violations: list[str] = []
    for path in python_files(scripts_dir):
        rel = path.relative_to(scripts_dir).as_posix()
        if rel.split("/", 1)[0] in TARGET_LAYERS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for name in names:
                if name.split(".", 1)[0] in LEGACY_PACKAGES:
                    violations.append(f"{rel}:{node.lineno}: imports legacy {name}")
    return violations


def find_import_cycles(
    scripts_dir: Path,
    modules: dict[str, Path] | None = None,
    root_scripts: set[str] | None = None,
) -> list[list[str]]:
    if modules is None or root_scripts is None:
        modules, root_scripts = module_names(scripts_dir)
    graph: dict[str, set[str]] = {module: set() for module in modules}
    for module, path in modules.items():
        for target in import_targets(path, module, modules=modules, root_scripts=root_scripts):
            candidate = target
            while candidate and candidate not in modules:
                candidate = candidate.rpartition(".")[0]
            if candidate:
                graph[module].add(candidate)
    state: dict[str, int] = {}
    stack: list[str] = []
    cycles: list[list[str]] = []

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for child in sorted(graph[node]):
            if state.get(child, 0) == 0:
                visit(child)
            elif state.get(child) == 1:
                index = stack.index(child)
                cycles.append(stack[index:] + [child])
        stack.pop()
        state[node] = 2

    for module in sorted(modules):
        if state.get(module, 0) == 0:
            visit(module)
    return cycles


def check_tree(scripts_dir: Path) -> list[str]:
    scripts_dir = Path(scripts_dir).resolve()
    modules, root_scripts = module_names(scripts_dir)
    violations: list[str] = []
    for path in python_files(scripts_dir):
        violations.extend(_dynamic_violations(path, scripts_dir))
    violations.extend(_layer_violations(scripts_dir, modules, root_scripts))
    violations.extend(_legacy_root_violations(scripts_dir))
    for cycle in find_import_cycles(scripts_dir, modules, root_scripts):
        violations.append("import cycle: " + " -> ".join(cycle))
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(),
                        help="仓库根；默认检查 <root>/.repo_template/scripts")
    parser.add_argument("--scripts-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    scripts_dir = args.scripts_dir or (args.root / ".repo_template" / "scripts")
    if not scripts_dir.is_dir():
        print(f"architecture_guard: 缺脚本目录 {scripts_dir}")
        return 1
    violations = check_tree(scripts_dir)
    if violations:
        print("架构检查失败：")
        for item in violations:
            print(f"  {item}")
        return 1
    print("架构检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
