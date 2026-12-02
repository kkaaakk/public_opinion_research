"""Native workflow ownership and retired execution boundary contracts."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = ROOT / "src/open_deep_research"


def test_only_three_workflows_are_registered():
    tree = ast.parse(
        (SOURCE_ROOT / "workflow/dbos_workflow.py").read_text(encoding="utf-8")
    )
    workflows = {
        kw.value.value
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        for decorator in node.decorator_list
        if isinstance(decorator, ast.Call)
        if isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr == "workflow"
        for kw in decorator.keywords
        if kw.arg == "name"
    }
    assert workflows == {
        "por.run",
        "por.events",
        "por.lifecycle",
    }
    assert not any(
        isinstance(node, ast.AsyncFunctionDef) and node.name == "business_step"
        for node in tree.body
    )
    assert not (SOURCE_ROOT / "workflow/business_steps.py").exists()
    assert not (SOURCE_ROOT / "workflow/durability.py").exists()


def test_graph_and_utils_keep_their_module_boundaries():
    shim = ast.parse((SOURCE_ROOT / "utils.py").read_text(encoding="utf-8"))
    assert all(
        isinstance(node, (ast.Expr, ast.ImportFrom, ast.Assign)) for node in shim.body
    )
    assert not any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        for node in shim.body
    )
    for path in SOURCE_ROOT.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith(
                    (
                        "langgraph",
                        "open_deep_research.runtime.agent_runtime",
                        "open_deep_research.workflow.graph",
                    )
                ), path
