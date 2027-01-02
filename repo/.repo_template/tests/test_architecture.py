"""Architecture guards for the template toolchain layers."""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
TARGET_LAYERS = ("repo_domain", "repo_persistence", "repo_services", "repo_cli")
ALLOWED_LAYER_IMPORTS = {
    "repo_domain": {"repo_domain"},
    "repo_persistence": {"repo_domain", "repo_persistence"},
    "repo_services": {"repo_domain", "repo_persistence", "repo_services"},
    "repo_cli": {"repo_domain", "repo_persistence", "repo_services", "repo_cli"},
}


def _python_files(root: Path):
    return sorted(path for path in root.rglob("*.py") if "__pycache__" not in path.parts)


def _layer_of(path: Path) -> str | None:
    rel = path.relative_to(SCRIPTS_DIR)
    return rel.parts[0] if rel.parts and rel.parts[0] in TARGET_LAYERS else None


def _module_name(path: Path) -> str:
    rel = path.relative_to(SCRIPTS_DIR).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolve_relative(module: str, level: int, imported: str | None) -> str:
    base = module.split(".")[:-1]
    if level > 1:
        base = base[: len(base) - (level - 1)]
    if imported:
        base.extend(imported.split("."))
    return ".".join(base)


def _import_targets(path: Path, module: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                targets.add(_resolve_relative(module, node.level, node.module))
            elif node.module:
                targets.add(node.module)
    return targets


def test_template_has_no_star_imports_or_exec_loading():
    violations = []
    for path in _python_files(SCRIPTS_DIR):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
                violations.append(f"{path.relative_to(SCRIPTS_DIR)}:{node.lineno}: star import")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "exec":
                violations.append(f"{path.relative_to(SCRIPTS_DIR)}:{node.lineno}: exec")
    assert not violations, "\n".join(violations)


def test_target_layers_respect_dependency_direction():
    violations = []
    for layer in TARGET_LAYERS:
        root = SCRIPTS_DIR / layer
        for path in _python_files(root):
            module = _module_name(path)
            for target in _import_targets(path, module):
                root_name = target.split(".", 1)[0]
                if root_name in ALLOWED_LAYER_IMPORTS and root_name not in ALLOWED_LAYER_IMPORTS[layer]:
                    violations.append(
                        f"{path.relative_to(SCRIPTS_DIR)} imports {target} (outer layer {root_name})"
                    )
                if root_name in {"repo_task", "template_sync"} and layer == "repo_domain":
                    violations.append(f"{path.relative_to(SCRIPTS_DIR)} imports legacy {target}")
    assert not violations, "\n".join(violations)


def test_target_layers_have_no_import_cycles():
    modules = {}
    for layer in TARGET_LAYERS:
        for path in _python_files(SCRIPTS_DIR / layer):
            modules[_module_name(path)] = path
    graph = {module: set() for module in modules}
    for module, path in modules.items():
        for target in _import_targets(path, module):
            candidate = target
            while candidate and candidate not in modules:
                candidate = candidate.rpartition(".")[0]
            if candidate:
                graph[module].add(candidate)

    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for child in sorted(graph[node]):
            if state.get(child, 0) == 0:
                visit(child)
            elif state.get(child) == 1:
                cycle = stack[stack.index(child):] + [child]
                raise AssertionError("import cycle: " + " -> ".join(cycle))
        stack.pop()
        state[node] = 2

    for module in sorted(modules):
        if state.get(module, 0) == 0:
            visit(module)


def test_target_layer_modules_import_independently():
    modules = []
    for layer in TARGET_LAYERS:
        root = SCRIPTS_DIR / layer
        if root.is_dir():
            modules.extend(_module_name(path) for path in _python_files(root))
    for module in modules:
        result = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            env={"PYTHONPATH": str(SCRIPTS_DIR)},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        assert result.returncode == 0, f"{module}: {result.stderr}"


def test_legacy_packages_are_removed():
    assert not (SCRIPTS_DIR / "repo_task").exists()
    assert not (SCRIPTS_DIR / "template_sync").exists()


def test_managed_code_line_limit():
    violations = []
    for root in (SCRIPTS_DIR, TESTS_DIR):
        for path in _python_files(root):
            lines = len(path.read_text(encoding="utf-8").splitlines())
            if lines > 1000:
                violations.append(f"{path.relative_to(SCRIPTS_DIR.parent)}: {lines}")
    assert not violations, "\n".join(violations)
