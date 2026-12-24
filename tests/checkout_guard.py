"""A test that leaves a new entry in the root of the checkout fails by name (FQ-3).

Such an entry turns another test red, in another run and under another name. The guard
lists the root, ``.vnx-data/`` and ``build/`` before and after each test. In a serial run
the test that made a new entry errors at teardown; its own failure, if any, stays. Under
pytest-xdist a neighbour in another worker can have made the entry, so a worker only
collects and the terminal summary shows one table. Nothing is ever removed: a guard that
deletes in the checkout can delete the work of a person.

Not covered:
- a write deeper in the tree than the three listed places;
- a changed file that was already there;
- a write outside the checkout;
- a write while pytest collects, or by a module or session fixture set up before the
  first listing of a test;
- an entry that a test makes and removes again.
"""
from __future__ import annotations

import fnmatch
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PLACES = ("", ".vnx-data", "build")
# Names (fnmatch) that are no finding. The junit file of the run is left out by its path.
LEFT_OUT = {
    ".git": "git keeps its own administration there",
    "__pycache__": "the interpreter writes it on import",
    ".pytest_cache": "pytest writes it for the run",
    ".coverage": "coverage writes its data file for the run",
    ".coverage.*": "coverage writes one data file per process",
}
_ROWS = pytest.StashKey[list]()


def _listing(directory: Path) -> set[str] | None:
    """Entry names of ``directory``; ``None`` when there is no such directory.

    Any other ``OSError`` propagates: an unreadable place is not a clean one.
    """
    try:
        return set(os.listdir(directory))
    except (FileNotFoundError, NotADirectoryError):
        return None


def _snapshot() -> dict[str, set[str] | None]:
    return {place: _listing(ROOT / place) for place in PLACES}


def _new_entries(before: dict, after: dict, junit: str | None) -> list[str]:
    """Paths relative to the root. A place that was absent is reported as the root entry only."""
    junit_path = Path(junit).resolve() if junit else None
    found = []
    for place in PLACES:
        if before[place] is None or after[place] is None:
            continue
        for name in sorted(after[place] - before[place]):
            if any(fnmatch.fnmatchcase(name, pattern) for pattern in LEFT_OUT):
                continue
            if (ROOT / place / name).resolve() != junit_path:
                found.append(os.path.join(place, name))
    return found


@pytest.fixture(autouse=True)
def _checkout_stays_clean(request: pytest.FixtureRequest):
    before = _snapshot()
    yield
    config = request.config
    found = _new_entries(before, _snapshot(), config.getoption("xmlpath", None))
    if not found:
        return
    if hasattr(config, "workerinput"):
        rows = config.workeroutput.setdefault("checkout_guard", [])
        worker = config.workerinput["workerid"]
        rows.extend((worker, request.node.nodeid, entry) for entry in found)
        return
    pytest.fail(
        f"{request.node.nodeid} left new entries in the checkout {ROOT}: {', '.join(found)}. "
        "Write under tmp_path instead.",
        pytrace=False,
    )


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error) -> None:
    rows = node.config.stash.setdefault(_ROWS, [])
    output = getattr(node, "workeroutput", None)
    if output is None:
        rows.append((node.gateway.id, "(worker ended without output)", "unknown"))
        return
    rows.extend(tuple(row) for row in output.get("checkout_guard", []))


def pytest_terminal_summary(terminalreporter, config) -> None:
    rows = config.stash.get(_ROWS, [])
    if not rows:
        return
    terminalreporter.section("new entries in the checkout (use tmp_path)")
    terminalreporter.write_line("worker | test | entry")
    for row in rows:
        terminalreporter.write_line(" | ".join(row))
