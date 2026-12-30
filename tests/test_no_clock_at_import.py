"""No test file reads the clock while pytest imports it (issue #3793).

pytest imports every file at the start of a run; in a serial round a test can run hours
later, and a record stamped at import is then old to the product.

Found: a direct call in a module or class body, a default argument or a decorator
(``parametrize`` lists included). Not found: a module-level call to a helper that reads the clock.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
CLOCK = {
    "datetime.datetime.now", "datetime.datetime.utcnow", "datetime.datetime.today",
    "datetime.date.today", "time.time", "time.time_ns",
}
# "path below tests/::enclosing name" -> why the read at import is right.
ALLOWED: dict[str, str] = {
    "test_contract_invalid_window.py::_NOW": "Passed to the code as its clock; elsewhere the windows are days.",
    "test_events_archive_compress_cli.py::OLD": "A file time 60 days back only has to stay old.",
    "test_golf_schoon_r43_characterisation.py::TS": "Signed into a record as its date; no age limit reads it.",
    "test_learning_loop_shadow_nightly.py::NOW": "Records only have to be later than a fixed cutoff date.",
    "test_login_ended_reason.py::NOW": "Only the day seven days back is taken from it.",
    "test_permission_events_scan.py::NOW": "The scan window is 7 days.",
    "test_permission_prompt_report.py::NOW": "The report window is 7 days; the old record is 9 days back.",
    "test_producer_freshness.py::NOW": "Passed to the code as its clock; thresholds are days.",
    "test_weekly_digest_outcome_classifier.py::_NOW": "The digest windows are 7 days or longer.",
}


def _aliases(tree: ast.Module) -> dict[str, str]:
    """Local name -> full dotted name, for every import in the file."""
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                names[alias.asname or top] = alias.name if alias.asname else top
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return names


def _dotted(node: ast.expr, aliases: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value, aliases)}.{node.attr}"
    return ""


def _at_import(node: ast.AST, owner: str):
    """``(node, owner)`` for everything below ``node`` that runs on import."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        owner = getattr(node, "name", owner)
        children = [*getattr(node, "decorator_list", []), *node.args.defaults, *node.args.kw_defaults]
    else:
        if isinstance(node, ast.ClassDef):
            owner = node.name
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            owner = getattr(target, "id", owner)
        children = ast.iter_child_nodes(node)
    for child in children:
        if child is not None:
            yield child, owner
            yield from _at_import(child, owner)


def clock_reads(source: str, filename: str = "<source>") -> list[tuple[int, str]]:
    """``(line, owner)`` of every clock call that runs when ``source`` is imported."""
    tree = ast.parse(source, filename)
    aliases = _aliases(tree)
    return sorted(
        (node.lineno, owner)
        for node, owner in _at_import(tree, "<module>")
        if isinstance(node, ast.Call) and _dotted(node.func, aliases) in CLOCK
    )


def scan(root: Path, allowed: dict[str, str]) -> list[str]:
    """Findings below ``root``; an unreadable or unparsable file raises."""
    files = sorted(root.rglob("*.py"))
    if not files:
        return [f"no .py file below {root}: nothing was checked"]
    findings, used = [], set()
    for path in files:
        name = path.relative_to(root).as_posix()
        for line, owner in clock_reads(path.read_text(encoding="utf-8"), str(path)):
            key = f"{name}::{owner}"
            if key in allowed:
                used.add(key)
            else:
                findings.append(f"{name}:{line} reads the clock at import ({owner})")
    findings += [f"{key} is in ALLOWED and has no hit" for key in sorted(set(allowed) - used)]
    return findings


def test_no_test_file_reads_the_clock_at_import():
    findings = scan(TESTS, ALLOWED)
    assert not findings, "Read the clock inside the test or a fixture:\n" + "\n".join(findings)


@pytest.mark.parametrize("source", [
    "from datetime import datetime\nFRESH = datetime.now()",
    "import datetime\nFRESH = datetime.datetime.utcnow().isoformat()",
    "import datetime as dt\nDAY = dt.date.today()",
    "from datetime import date\nclass T:\n    day = date.today()",
    "import time\ndef f(at=time.time()):\n    pass",
    "import time\ndef f(*, at=time.time_ns()):\n    pass",
    "from time import time as clock\nSTAMPS = [clock() for _ in range(2)]",
    "import pytest\nfrom datetime import datetime\n"
    "@pytest.mark.parametrize('at', [datetime.today()])\ndef test_x(at):\n    pass",
])
def test_clock_read_at_import_is_found(source):
    assert len(clock_reads(source)) == 1


@pytest.mark.parametrize("source", [
    "from datetime import datetime\ndef f():\n    return datetime.now()",
    "import time\nclass T:\n    def test_x(self):\n        time.time()",
    "import time\nCLOCK = lambda: time.time()",
    "SCRIPT = 'import time; time.time()'",
    "from datetime import datetime\nFIXED = datetime(2026, 1, 1)",
    "import time\nCLOCK = time.time",
])
def test_no_finding_without_a_read_at_import(source):
    assert clock_reads(source) == []


def test_findings_name_file_and_line_and_a_stale_or_empty_scan_fails(tmp_path):
    assert scan(tmp_path, {}) == [f"no .py file below {tmp_path}: nothing was checked"]
    (tmp_path / "test_a.py").write_text("import time\nAT = time.time()\n")
    assert scan(tmp_path, {}) == ["test_a.py:2 reads the clock at import (AT)"]
    assert scan(tmp_path, {"test_a.py::AT": "compared with itself"}) == []
    assert scan(tmp_path, {"test_a.py::AT": "x", "test_a.py::GONE": "x"}) == ["test_a.py::GONE is in ALLOWED and has no hit"]


def test_unparsable_file_is_not_clean(tmp_path):
    (tmp_path / "test_a.py").write_text("def (:\n")
    with pytest.raises(SyntaxError):
        scan(tmp_path, {})
