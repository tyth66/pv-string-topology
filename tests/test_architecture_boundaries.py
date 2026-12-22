"""Enforce package import direction and the two documented lazy CLI exceptions."""

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = {
    "pv_topology": ("pv_agent", "pv_service"),
    "pv_agent": ("pv_service",),
}
# CLI evaluators import the agent lazily; core modules must not.
LAZY_ALLOWED = {"pv_topology/evaluation/benchmark.py", "pv_topology/model/probe.py"}


def _imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


def _top_level_imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


def test_package_dependencies_only_point_downward():
    failures = []
    for package, forbidden in FORBIDDEN.items():
        for path in sorted((ROOT / package).rglob("*.py")):
            relative = path.relative_to(ROOT).as_posix()
            top = _top_level_imported_roots(path)
            for name in forbidden:
                if name in top:
                    failures.append(f"{relative} top-level imports {name}")
                if name in _imported_roots(path) and relative not in LAZY_ALLOWED:
                    failures.append(f"{relative} imports {name}")
    assert failures == []


def test_only_documented_cli_files_cross_the_layering_boundary():
    importers = set()
    for package, forbidden in FORBIDDEN.items():
        for path in sorted((ROOT / package).rglob("*.py")):
            if _imported_roots(path).intersection(forbidden):
                importers.add(path.relative_to(ROOT).as_posix())
    assert importers == LAZY_ALLOWED
