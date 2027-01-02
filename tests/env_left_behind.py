"""A test file that leaves an environment variable behind is named itself.

``os.environ`` before the first test of a file is compared with what stands there after the
teardown of its last test, when the file's fixtures are closed. A finding is reported in one
section at the end of the run and the environment is put back, so the next file does not see
it. A value is never printed: it can be a secret. Under xdist each part of a file that a
worker gets counts on its own.

What a session or package fixture sets is expected for as long as that fixture is open.

Not covered: a write while pytest collects, and a file whose last test never ran (``-x``).
Nor a test that itself adds one of the five ``PATH_DEFAULTS``.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

FAILS = True
ADVICE = ("Use monkeypatch.setenv in the test, or add the name to PRODUCT_WRITES in "
          "tests/env_left_behind.py when the product writes it.")
# What the product writes for the process it is about to start, per file that writes it.
# In a test that process goes on, so the plugin puts these back after each test (``_arm``).
PRODUCT_WRITES = (
    ("scripts/lib/dispatch_cli.py", (
        "VNX_CURRENT_MODEL", "VNX_CURRENT_PROVIDER", "VNX_CURRENT_TERMINAL", "VNX_TASK_CLASS",
        "VNX_TIER_TO", "VNX_TIER_FROM", "VNX_WORK_REF", "VNX_PARENT_DISPATCH", "VNX_PR_ID")),
    ("scripts/lib/provider_dispatch.py", ("VNX_ROUTE_STRATEGY",)),
    ("scripts/lib/gate_executor.py", ("VNX_CODEX_HEADLESS_ENABLED",)),
)
PRODUCT_NAMES = tuple(name for _, names in PRODUCT_WRITES for name in names)
# ``vnx_paths.ensure_env`` adds these, when missing, as a script is imported: ``added`` is no finding.
PATH_DEFAULTS = (
    "PROJECT_ROOT", "VNX_CANONICAL_ROOT", "VNX_HOME", "VNX_INTELLIGENCE_DIR", "VNX_SKILLS_DIR")
KNOWN: frozenset[tuple[str, str]] = frozenset()  # (file, variable) pairs that do not fail
IGNORED = (  # pytest and xdist write these themselves
    "PYTEST_CURRENT_TEST", "PYTEST_VERSION",
    "PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT", "PYTEST_XDIST_TESTRUNUID",
)
SECTION = "environment left behind"
MAX_LINES = 200
WIDE = ("session", "package")  # fixture scopes that can stay open after a file


def register(config: pytest.Config) -> None:
    config.pluginmanager.register(EnvLeftBehind(config), "env_left_behind")


def _file(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


def _snapshot() -> dict[str, str]:
    return dict(os.environ)


def _differences(before: dict[str, str], after: dict[str, str]) -> dict[str, str]:
    """Name to ``added``, ``changed`` or ``removed``."""
    found = {}
    for name in before.keys() | after.keys():
        if name in IGNORED or before.get(name) == after.get(name):
            continue
        found[name] = "added" if name not in before else "removed" if name not in after else "changed"
    return found


def _put_back(values: dict[str, str | None], target=os.environ) -> None:
    for name, value in values.items():
        if value is None:
            target.pop(name, None)
        else:
            target[name] = value


def unwritten(writes, root: Path) -> list[tuple[str, str]]:
    """The (file, name) pairs whose file no longer assigns ``os.environ[name]``."""
    return [(file, name) for file, names in writes
            for text in [(root / file).read_text(encoding="utf-8")] for name in names
            if not re.search(rf"""os\.environ\[\s*["']{re.escape(name)}["']\s*\]\s*=(?!=)""", text)]


class EnvLeftBehind:
    SECTION, KEY = SECTION, "env_left_behind"  # import_left_behind reuses the report methods

    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.lines: set[str] = set()
        self.before: dict[str, str] | None = None
        self.first: dict[str, str] = {}
        self.test = ""
        self.armed = False  # the put-back of PRODUCT_NAMES is registered for this test
        # Open wide fixture, in setup order: (opening test, name to the value it covers).
        self.held: dict[object, tuple[str, dict[str, str | None]]] = {}
        self.left: dict[str, str] = {}  # not put back at closing: name to opening test

    def _broke(self, where: str, exc: Exception) -> None:
        # The type only: a message can quote a value.
        self.lines.add(f"plugin error {where}: {type(exc).__name__}")

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_setup(self, item):
        self.test, self.armed = item.nodeid, False
        if self.before is None:
            try:
                self.before, self.first = _snapshot(), {}
            except Exception as exc:  # vnx-silent-except: the error becomes a line in the section
                self._broke(f"before {item.nodeid}", exc)
        return (yield)

    def _arm(self, item) -> None:
        """Before the first function fixture: finalizers run last in, first out, so this one
        runs after every ``monkeypatch`` undo. Module and class values stay until they close."""
        if not self.armed:
            self.armed = True
            before = {name: os.environ.get(name) for name in PRODUCT_NAMES}
            item.addfinalizer(lambda: _put_back(before))

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_call(self, item):
        self._arm(item)  # a test without any function fixture
        return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item, nextitem):
        failing: list[str] = []
        try:
            result = yield  # wide fixtures close in here (_release), ahead of _compare
        finally:
            try:
                failing = self._compare(item, nextitem)
            except Exception as exc:  # vnx-silent-except: the error becomes a line in the section
                self._broke(f"after {item.nodeid}", exc)
                self.before = None
        if FAILS and failing:
            pytest.fail("\n".join([*failing, ADVICE]), pytrace=False)
        return result

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef, request):
        if fixturedef.scope == "function":
            self._arm(request.node)
        before = None
        try:
            if fixturedef.scope in WIDE:
                before = _snapshot()
        except Exception as exc:  # vnx-silent-except: the error becomes a line in the section
            self._broke(f"before fixture {fixturedef.argname}", exc)
        try:
            return (yield)
        finally:
            if before is not None:
                try:
                    self._hold(fixturedef, before)
                except Exception as exc:  # vnx-silent-except: the error becomes a line in the section
                    self._broke(f"after fixture {fixturedef.argname}", exc)

    def _hold(self, fixturedef, before: dict[str, str]) -> None:
        after = _snapshot()
        names = _differences(before, after)
        if self.before is None or not names:
            return
        self.held[fixturedef] = (self.test, {name: self.before.get(name) for name in names})
        _put_back({name: after.get(name) for name in names}, self.before)
        for name in names:
            self.left.pop(name, None)

    def pytest_fixture_post_finalizer(self, fixturedef):
        try:
            self._release(fixturedef)
        except Exception as exc:  # vnx-silent-except: the error becomes a line in the section
            self._broke(f"closing fixture {fixturedef.argname}", exc)

    def _release(self, fixturedef) -> None:
        """A session or package fixture closes inside the teardown of the last test under its
        node: the run's (session) or the package's. ``pytest_runtest_teardown`` runs ``_compare``
        after its ``yield``, so ``self.before`` still holds that file's snapshot here.
        """
        if fixturedef not in self.held:
            return
        order = list(self.held)
        later = [self.held[key][1] for key in order[order.index(fixturedef) + 1:]]
        opened, covered = self.held.pop(fixturedef)
        for name, value in covered.items():
            heir = next((names for names in later if name in names), None)
            if heir is not None:
                heir[name] = value
            elif self.before is not None:
                _put_back({name: value}, self.before)
                if os.environ.get(name) != value:
                    self.left[name] = opened

    def _compare(self, item, nextitem) -> list[str]:
        """Note who changed what; at the end of a file report, restore and return what may fail."""
        if self.before is None:
            return []
        found = _differences(self.before, _snapshot())
        for name in found:
            self.first.setdefault(name, item.nodeid)
        file = _file(item.nodeid)
        if nextitem is not None and _file(nextitem.nodeid) == file:
            return []
        before, self.before = self.before, None
        failing = []
        for name, kind in sorted(found.items()):
            if kind == "added" and name in PATH_DEFAULTS:
                continue  # still put back below, so the next file does not see it
            first = self.left.get(name, self.first[name])
            where = _file(first) if name in self.left else file
            line = f"{where}: {name} {kind}, first changed in {first}"
            self.lines.add(line)
            if (where, name) not in KNOWN:
                failing.append(line)
        _put_back({name: before.get(name) for name in found})
        self.left.clear()
        return failing

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session):
        if hasattr(self.config, "workeroutput"):
            self.config.workeroutput[self.KEY] = sorted(self.lines)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        lines = (getattr(node, "workeroutput", None) or {}).get(self.KEY)
        if lines is None:
            self.lines.add(f"plugin error: no findings received from worker {node.gateway.id}")
        else:
            self.lines.update(lines)

    def pytest_terminal_summary(self, terminalreporter):
        if not self.lines:
            return
        terminalreporter.section(self.SECTION)
        ordered = sorted(self.lines)
        for line in ordered[:MAX_LINES]:
            terminalreporter.write_line(line)
        if len(ordered) > MAX_LINES:
            terminalreporter.write_line(f"... and {len(ordered) - MAX_LINES} more lines")
