"""Keep package import failures visible throughout the test suite."""

import ast
import tomllib
from importlib import import_module
from pathlib import Path
from types import ModuleType

import pytest


TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
with (ROOT / "pyproject.toml").open("rb") as file:
    PROJECT = tomllib.load(file)

PACKAGES = PROJECT["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
LOCAL_NAMES = {Path(package).name for package in PACKAGES}
LOCAL_NAMES.update({"src", PROJECT["project"]["name"]})


@pytest.mark.parametrize("package", PACKAGES)
def test_wheel_package_imports_from_source(package):
    module = import_module(Path(package).name)
    assert module.__file__ is not None
    assert Path(module.__file__).resolve() == ROOT / package / "__init__.py"


@pytest.mark.parametrize("exports", [[], ["Severity"]])
def test_goodhart_checks_exports_on_imported_package(monkeypatch, exports):
    goodhart = import_module("tests.root.goodhart.goodhart_test")
    package = ModuleType("ledger")
    package.__all__ = exports
    package.Severity = goodhart.Severity
    monkeypatch.setattr(goodhart, "ledger", package)

    goodhart.TestGoodhartPublicExports().test_goodhart_all_names_are_importable()


def _imports_local_code(statement):
    if isinstance(statement, ast.ImportFrom):
        return (statement.module or "").split(".")[0] in LOCAL_NAMES
    if isinstance(statement, ast.Import):
        return any(alias.name.split(".")[0] in LOCAL_NAMES for alias in statement.names)
    return False


def _names(node, context):
    return {
        child.id for child in ast.walk(node)
        if isinstance(child, ast.Name) and isinstance(child.ctx, context)
    }


def _skip_conditions(tree):
    """Find flags used by skipif markers or by if statements guarding a skip."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) == "skipif":
            names.update(_names(node, ast.Load))
        if isinstance(node, ast.If) and _contains_skip(node):
            names.update(_names(node.test, ast.Load))
    return names


def _call_name(call):
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def _contains_skip(node):
    return any(
        isinstance(child, ast.Call)
        and _call_name(child) in {"skip", "skipif"}
        for child in ast.walk(node)
    )


@pytest.mark.parametrize(
    "path", sorted(str(path.relative_to(TESTS)) for path in TESTS.rglob("*.py"))
)
def test_local_import_errors_do_not_skip_tests(path):
    tree = ast.parse((TESTS / path).read_text(encoding="utf-8"), filename=str(path))
    flags = _skip_conditions(tree)
    failures = []
    for block in ast.walk(tree):
        if not isinstance(block, ast.Try):
            continue
        if not any(_imports_local_code(statement) for statement in block.body):
            continue
        for handler in block.handlers:
            if handler.type is None or not _names(handler.type, ast.Load) & {
                "ImportError", "ModuleNotFoundError",
            }:
                continue
            if _contains_skip(handler) or _names(handler, ast.Store) & flags:
                failures.append(handler.lineno)

    assert not failures, f"{path} skips on local import failure at lines {failures}"


@pytest.mark.parametrize(
    "path, minimum",
    [
        ("root/contract_test.py", 53),
        ("root/goodhart/goodhart_test.py", 73),
    ],
)
def test_root_test_definitions_retained(path, minimum):
    """Count definitions before pytest expands the parameterized export test."""
    tree = ast.parse((TESTS / path).read_text(encoding="utf-8"))
    definitions = [
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
    ]
    assert len(definitions) >= minimum
