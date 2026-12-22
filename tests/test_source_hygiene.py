"""Mechanical guards against silent error swallowing and suppression comments."""

import ast
from pathlib import Path
import re
import tokenize
import tomllib


ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("pv_topology", "pv_agent", "pv_service", "tests")
SUPPRESSION = re.compile(r"#\s*(?:noqa\b|type:\s*ignore\b|pragma:\s*no\s*cover\b)", re.IGNORECASE)


def _python_files():
    for name in PACKAGES:
        yield from sorted((ROOT / name).rglob("*.py"))


def test_mypy_covers_all_production_python_files():
    configured = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["mypy"]["files"]
    selected = set()
    for entry in configured:
        path = ROOT / entry
        if path.is_dir():
            selected.update(item.relative_to(ROOT) for item in path.rglob("*.py"))
        elif path.is_file():
            selected.add(path.relative_to(ROOT))

    production = {
        path.relative_to(ROOT)
        for package in PACKAGES[:3]
        for path in (ROOT / package).rglob("*.py")
    }
    assert selected == production


def test_no_silent_exception_handlers_or_ignore_errors_staging():
    failures = []
    for path in _python_files():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                body = [item for item in node.body if not (
                    isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant)
                    and isinstance(item.value.value, str)
                )]
                if body and all(
                    isinstance(item, ast.Pass)
                    or (isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant)
                        and item.value.value in (None, Ellipsis))
                    for item in body
                ):
                    failures.append(f"{path.relative_to(ROOT)}:{node.lineno}: empty exception handler")
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    if (keyword.arg == "ignore_errors" and isinstance(keyword.value, ast.Constant)
                            and keyword.value.value is True):
                        failures.append(f"{path.relative_to(ROOT)}:{node.lineno}: ignore_errors=True")
    assert failures == []


def test_no_suppression_comments():
    failures = []
    for path in _python_files():
        with path.open(encoding="utf-8") as stream:
            for token in tokenize.generate_tokens(stream.readline):
                if token.type == tokenize.COMMENT and SUPPRESSION.search(token.string):
                    failures.append(f"{path.relative_to(ROOT)}:{token.start[0]}: {token.string.strip()}")
    assert failures == []



def _enclosing_function(node: ast.AST, parents: dict[ast.AST, ast.AST]):
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current
        current = parents.get(current)
    return None


def _has_boundary_marker(node: ast.AST) -> bool:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    return any(
        (isinstance(decorator, ast.Name) and decorator.id == "boundary_adapter")
        or (isinstance(decorator, ast.Attribute) and decorator.attr == "boundary_adapter")
        or (isinstance(decorator, ast.Call) and _has_boundary_marker_name(decorator.func))
        for decorator in node.decorator_list
    )


def _has_boundary_marker_name(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == "boundary_adapter") or (
        isinstance(node, ast.Attribute) and node.attr == "boundary_adapter"
    )


def test_broad_exception_handlers_are_declared_boundary_or_reraised():
    failures = []
    for package in PACKAGES[:3]:
        for path in sorted((ROOT / package).rglob("*.py")):
            relative = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
            for node in ast.walk(tree):
                if not isinstance(node, ast.ExceptHandler) or node.type is None:
                    continue
                broad = isinstance(node.type, ast.Name) and node.type.id in {"Exception", "BaseException"}
                if not broad:
                    continue
                declared = _has_boundary_marker(_enclosing_function(node, parents))
                reraises = any(isinstance(child, ast.Raise) for child in ast.walk(node))
                if not declared and not reraises:
                    failures.append(
                        f"{relative}:{node.lineno}: broad exception must be in @boundary_adapter or re-raise"
                    )
                    continue
                if declared and not reraises and not any(
                    isinstance(child, (ast.Call, ast.Assign, ast.AnnAssign)) for child in ast.walk(node)
                ):
                    failures.append(
                        f"{relative}:{node.lineno}: boundary broad exception needs a recovery/reporting action"
                    )
    assert failures == []


def test_removed_station_job_compatibility_api_is_not_reintroduced():
    source = (ROOT / "pv_topology" / "contracts" / "station_job.py").read_text(encoding="utf-8")
    exports = (ROOT / "pv_topology" / "contracts" / "__init__.py").read_text(encoding="utf-8")
    assert "legacy_station_job" not in source
    assert "legacy_station_job" not in exports
