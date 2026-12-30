"""Check the export declarations against the published contract without importing them."""

import ast
import json
from pathlib import Path

import pytest


DIRECTORY = Path(__file__).resolve().parents[2] / "contracts" / "export"
CONTRACT = json.loads((DIRECTORY / "interface.json").read_text(encoding="utf-8"))
INTERFACE = DIRECTORY / "interface.py"
TREE = ast.parse(INTERFACE.read_text(encoding="utf-8"), filename=str(INTERFACE))
FUNCTIONS = {function["name"]: function for function in CONTRACT["functions"]}
TYPES = {item["name"]: item for item in CONTRACT["types"]}
RESULTS = [
    function["output_type"] for name, function in FUNCTIONS.items()
    if name.startswith("export_")
]


@pytest.mark.parametrize("name", FUNCTIONS)
def test_function_signature(name):
    (declaration,) = [
        node for node in TREE.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    args = declaration.args
    inputs = FUNCTIONS[name]["inputs"]
    assert not args.posonlyargs and not args.kwonlyargs
    assert args.vararg is None and args.kwarg is None
    assert [arg.arg for arg in args.args] == [item["name"] for item in inputs]
    for arg, item in zip(args.args, inputs, strict=True):
        assert arg.annotation is not None
        assert ast.unparse(arg.annotation) == item["type_ref"]
    assert [ast.unparse(default) for default in args.defaults] == [
        item["default"] for item in inputs if not item["required"]
    ]
    assert declaration.returns is not None
    assert ast.unparse(declaration.returns) == FUNCTIONS[name]["output_type"]


@pytest.mark.parametrize("name", RESULTS)
def test_result_fields(name):
    (declaration,) = [
        node for node in TREE.body
        if isinstance(node, ast.ClassDef) and node.name == name
    ]
    fields = {
        node.target.id: node for node in declaration.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    }
    for item in TYPES[name]["fields"]:
        assert item["name"] in fields
        field = fields[item["name"]]
        assert ast.unparse(field.annotation) == item["type_ref"]
        if item["required"]:
            assert field.value is None
        else:
            assert field.value is not None
            assert ast.unparse(field.value) == item["default"]
