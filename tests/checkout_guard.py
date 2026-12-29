"""A test that leaves a new entry in the checkout, or grows ``.vnx-attest``, fails by name (FQ-3).

Such an entry turns another test red, in another run and under another name. The guard
lists the root, ``.vnx-data/`` and ``build/`` before and after each test. In ``.vnx-attest/``
it compares name and size, so a test that appends to a ledger or adds a file there is named
too (OI-3534); a directory that was absent is reported as the root entry. In a serial run
the test that made the finding errors at teardown; its own failure, if any, stays. Under
pytest-xdist a neighbour in another worker can have made the entry, so a worker only
collects and the terminal summary shows one table. A pytest started from inside a worker
inherits PYTEST_XDIST_WORKER and prints one warning line instead, so a file that runs
alone inside a worker is not failed by the guard. Nothing is ever removed: a guard that
deletes in the checkout can delete the work of a person.

Not covered:
- a write deeper in the tree than the three listed places and ``.vnx-attest/`` itself;
- a changed file that was already there, outside ``.vnx-attest/``;
- in ``.vnx-attest/``: a rewrite that keeps the size, a removed file, a write in a subdirectory;
- a write outside the checkout;
- a write while pytest collects, or by a module or session fixture set up before the
  first listing of a test;
- an entry that a test makes and removes again.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PLACES = ("", ".vnx-data", "build")
ATTEST = ".vnx-attest"
# Names (a trailing * matches any rest) that are no finding. The junit file of the run is left out by its path.
LEFT_OUT = {
    ".git": "git keeps its own administration there",
    "__pycache__": "the interpreter writes it on import",
    ".pytest_cache": "pytest writes it for the run",
    ".coverage": "coverage writes its data file for the run",
    ".coverage.*": "coverage writes one data file per process",
}
_ROWS = pytest.StashKey[list]()
_WARNINGS = pytest.StashKey[list]()
# Both taken at import: a test that patches them later does not reach the guard.
_listdir, _lstat, _SEP = os.listdir, os.lstat, os.sep
_IN_XDIST_CHILD = re.fullmatch(r"gw\d+", os.environ.get("PYTEST_XDIST_WORKER", "")) is not None


def child_pytest_env(environ) -> dict[str, str]:
    """``environ`` for a child pytest of this checkout: no ``PYTEST_*`` but the xdist worker id.

    The child loads the guard. Without the id it takes itself for a serial run and is failed on
    an entry that a neighbour of its worker made.
    """
    return {k: v for k, v in environ.items() if k == "PYTEST_XDIST_WORKER" or not k.startswith("PYTEST_")}


def _listing(directory: Path) -> set[str] | None:
    """Entry names of ``directory``; ``None`` when there is no such directory.

    Any other ``OSError`` propagates: an unreadable place is not a clean one.
    """
    try:
        return set(_listdir(directory))
    except (FileNotFoundError, NotADirectoryError):
        return None


def _sizes(directory: str) -> dict[str, int | None] | None:
    """Name and size of each entry (``None`` for a subdirectory); ``None`` for no directory."""
    names = _listing(directory)
    if names is None:
        return None
    sizes = {}
    for name in names:
        try:
            info = _lstat(f"{directory}{_SEP}{name}")
        except FileNotFoundError:  # gone since the listing: there is no entry to report
            continue
        sizes[name] = None if stat.S_ISDIR(info.st_mode) else info.st_size
    return sizes


def _left_out(name: str) -> bool:
    return any(name == p or (p[-1] == "*" and name.startswith(p[:-1])) for p in LEFT_OUT)


def _attest_findings(before: dict | None, after: dict | None, junit: set[str]) -> list[str]:
    """New and resized entries of ``.vnx-attest``. Nothing when it was absent before the test."""
    if before is None or after is None:
        return []
    found = []
    for name, size in sorted(after.items()):
        entry = f"{ATTEST}{_SEP}{name}"
        if _left_out(name) or entry in junit:
            continue
        if name not in before:
            found.append(entry)
        elif before[name] != size:
            found.append(f"{entry} (changed)")
    return found


def _snapshot(places: dict[str, str]) -> dict[str, set[str] | None]:
    return {place: _listing(directory) for place, directory in places.items()}


def _junit_entries(junit: str | None, places: dict[str, str]) -> set[str]:
    """The junit file as an entry of a listed place. Resolves paths: call before the test."""
    if not junit:
        return set()
    path = Path(junit).resolve()
    return {os.path.join(p, path.name) for p, d in places.items() if Path(d).resolve() == path.parent}


def _new_entries(before: dict, after: dict, junit: set[str]) -> list[str]:
    """Paths relative to the root. A place that was absent is reported as the root entry only."""
    found = []
    for place in PLACES:
        if before[place] is None or after[place] is None:
            continue
        for name in sorted(after[place] - before[place]):
            if _left_out(name):
                continue
            entry = f"{place}{_SEP}{name}" if place else name
            if entry not in junit:
                found.append(entry)
    return found


@pytest.fixture(autouse=True)
def _checkout_stays_clean(request: pytest.FixtureRequest):
    # Paths are worked out here: after the yield a patch of the test may still be active.
    config, root = request.config, str(ROOT)
    places = {place: os.path.join(root, place) for place in PLACES}
    attest = os.path.join(root, ATTEST)
    junit = _junit_entries(config.getoption("xmlpath", None), {**places, ATTEST: attest})
    before, attest_before = _snapshot(places), _sizes(attest)
    yield
    found = _new_entries(before, _snapshot(places), junit)
    found += _attest_findings(attest_before, _sizes(attest), junit)
    if not found:
        return
    if hasattr(config, "workerinput"):
        rows = config.workeroutput.setdefault("checkout_guard", [])
        worker = config.workerinput["workerid"]
        rows.extend((worker, request.node.nodeid, entry) for entry in found)
        return
    finding = f"{request.node.nodeid} left new entries in the checkout {root}: {', '.join(found)}."
    if _IN_XDIST_CHILD:
        line = f"WARNING checkout guard (inside an xdist worker, not failed): {finding}"
        config.stash.setdefault(_WARNINGS, []).append(line)
        return
    pytest.fail(f"{finding} Write under tmp_path instead.", pytrace=False)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error) -> None:
    rows = node.config.stash.setdefault(_ROWS, [])
    output = getattr(node, "workeroutput", None)
    if output is None:
        rows.append((node.gateway.id, "(worker ended without output)", "unknown"))
        return
    rows.extend(tuple(row) for row in output.get("checkout_guard", []))


def pytest_terminal_summary(terminalreporter, config) -> None:
    for line in config.stash.get(_WARNINGS, []):
        terminalreporter.write_line(line)
    rows = config.stash.get(_ROWS, [])
    if not rows:
        return
    terminalreporter.section("new entries in the checkout (use tmp_path)")
    terminalreporter.write_line("worker | test | entry")
    for row in rows:
        terminalreporter.write_line(" | ".join(row))
