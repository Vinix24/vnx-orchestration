"""The pages on the plan gate record name its readers, and the merge path is not one of them."""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "scripts/lib/plan_gate_evidence.py"
PAGES = (MODULE, ROOT / "docs/core/HORIZON_LIFECYCLE.md", ROOT / "docs/core/LOCKS_AND_RELEASES.md")
MERGE_PATH = ("scripts/lib/verify_pr.py", "scripts/pr_merge.py")
READER = "verify_plan_gate_pass"
EVIDENCE_NAMES = {"plan_gate_evidence", "plan_gate_enforcement", READER, "verify_promotion_grant"}


def _name(node):
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None


def _callers(tree):
    """Names of the functions that call the reader."""
    return {
        func.name for func in ast.walk(tree) if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef))
        for node in ast.walk(func) if isinstance(node, ast.Call) and _name(node.func) == READER
    }


def _evidence_references(tree):
    """Imports, names and exact strings (a dynamic import, the ledger path) that reach the evidence."""
    found = set()
    for node in ast.walk(tree):
        names = {_name(node)}
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = {part for alias in node.names for part in alias.name.split(".")}
            names |= set((getattr(node, "module", None) or "").split("."))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names = {node.value.rsplit(".", 1)[-1]}
            if node.value.endswith("plan-gates.ndjson"):
                found.add("plan-gates.ndjson")
        found |= names & EVIDENCE_NAMES
    return found


def _page_text(page):
    text = page.read_text(encoding="utf-8")
    return ast.get_docstring(ast.parse(text)) if page.suffix == ".py" else text


def test_every_page_names_every_production_reader():
    readers = set()
    for folder in ("scripts", "vnx_cli"):
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if path != MODULE and READER in text:
                readers |= _callers(ast.parse(text))
    assert readers, f"no production code calls {READER}: update {[p.name for p in PAGES]}"
    missing = {p.name: sorted(r for r in readers if r not in _page_text(p)) for p in PAGES}
    assert not any(missing.values()), f"readers of the plan gate record that a page does not name: {missing}"


@pytest.mark.parametrize("path", MERGE_PATH)
def test_the_merge_path_does_not_read_the_record(path):
    found = _evidence_references(ast.parse((ROOT / path).read_text(encoding="utf-8")))
    assert not found, (
        f"{path} now refers to {sorted(found)}. The pages say that no merge is refused on the plan gate record: "
        f"update {', '.join(str(p.relative_to(ROOT)) for p in PAGES)} and ADR-030."
    )


@pytest.mark.parametrize("source", [
    "import plan_gate_evidence",
    "def f():\n    from scripts.lib import plan_gate_evidence as pge",
    "from plan_gate_enforcement import verify_promotion_grant",
    "importlib.import_module('scripts.lib.plan_gate_evidence')",
    "LEDGER = '.vnx-attest/plan-gates.ndjson'",
])
def test_a_new_reader_is_seen(source):
    assert _evidence_references(ast.parse(source))
