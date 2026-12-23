"""The README promises no builder the door refuses, and it names the one platform a builder runs on.

The refused providers come from ``dispatch_plan._provider_reject``, never from a list here, so a
provider the door starts or stops refusing changes what this file demands of the README.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "scripts" / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from dispatch_plan import _provider_reject  # noqa: E402
from dispatch_spec import Provider  # noqa: E402
from provider_switch import family_of  # noqa: E402

README = (ROOT / "README.md").read_text(encoding="utf-8")
# Refused providers that are no product a reader can pick, so the README has no row for them.
NO_ROW = {"auto"}


def _section(heading: str) -> str:
    match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", README, re.M | re.S)
    assert match, f"README.md has no section {heading!r}"
    return match.group(1)


def _builds_column() -> dict[str, str]:
    """Bold name in the first cell -> the text of its "Builds" cell."""
    rows = [[cell.strip() for cell in line.strip().strip("|").split("|")]
            for line in _section("Works with").splitlines() if line.startswith("|")]
    assert len(rows) > 2, "the 'Works with' table is empty"
    column = rows[0].index("Builds")
    names = {re.match(r"\*\*(.+?)\*\*", row[0]): row[column] for row in rows[2:]}
    assert None not in names, "a row of the 'Works with' table has no bold name"
    return {match.group(1).lower(): cell for match, cell in names.items()}


def test_no_provider_the_door_refuses_is_sold_as_a_builder():
    refused = [p.value for p in Provider if _provider_reject(p) is not None]
    builds = _builds_column()
    cells = {p: [cell for name, cell in builds.items() if family_of(p) in name.split()] for p in refused}

    assert {provider for provider, found in cells.items() if not found} == NO_ROW
    wrong = {provider: found for provider, found in cells.items()
             if not all(re.match(r"no\b", cell) for cell in found)}
    assert not wrong, f"the door refuses these as a builder, the README does not say no: {wrong}"


def test_the_table_and_the_quickstart_name_macos():
    for heading in ("Works with", "Quickstart"):
        assert "macOS" in _section(heading), f"README section {heading!r} does not name macOS"
