"""A test file that leaves an environment variable behind is named itself.

``os.environ`` before the first test of a file is compared with what stands there after the
teardown of its last test, when the file's fixtures are closed. A finding is reported in one
section at the end of the run and the environment is put back, so the next file does not see
it. A value is never printed: it can be a secret. Under xdist each part of a file that a
worker gets counts on its own.

Not covered: a write while pytest collects, and a file whose last test never ran (``-x``).
"""
from __future__ import annotations

import os

import pytest

FAILS = False  # round two turns this on
KNOWN: frozenset[tuple[str, str]] = frozenset()  # (file, variable) pairs that do not fail
IGNORED = (
    "PYTEST_CURRENT_TEST",  # pytest writes it around every phase of a test
    "PYTEST_VERSION",  # pytest writes it while it is configured
    "PYTEST_XDIST_WORKER",  # xdist names the worker process in it
    "PYTEST_XDIST_WORKER_COUNT",  # xdist writes the number of workers in it
    "PYTEST_XDIST_TESTRUNUID",  # xdist writes the id of the run in it
)
SECTION = "environment left behind"
MAX_LINES = 200


def register(config: pytest.Config) -> None:
    config.pluginmanager.register(EnvLeftBehind(config), "env_left_behind")


def _file(item: pytest.Item) -> str:
    return item.nodeid.split("::", 1)[0]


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


def _put_back(before: dict[str, str], names) -> None:
    for name in names:
        if name in before:
            os.environ[name] = before[name]
        else:
            os.environ.pop(name, None)


class EnvLeftBehind:
    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.lines: set[str] = set()
        self.before: dict[str, str] | None = None
        self.first: dict[str, str] = {}

    def _broke(self, where: str, exc: Exception) -> None:
        # The type only: a message can quote a value.
        self.lines.add(f"plugin error {where}: {type(exc).__name__}")

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_setup(self, item):
        if self.before is None:
            try:
                self.before, self.first = _snapshot(), {}
            except Exception as exc:  # vnx-silent-except: the error becomes a line in the section
                self._broke(f"before {item.nodeid}", exc)
        return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item, nextitem):
        failing: list[str] = []
        try:
            result = yield
        finally:
            try:
                failing = self._compare(item, nextitem)
            except Exception as exc:  # vnx-silent-except: the error becomes a line in the section
                self._broke(f"after {item.nodeid}", exc)
                self.before = None
        if FAILS and failing:
            pytest.fail("\n".join(failing), pytrace=False)
        return result

    def _compare(self, item, nextitem) -> list[str]:
        """Note who changed what; at the end of a file report, restore and return what may fail."""
        if self.before is None:
            return []
        found = _differences(self.before, _snapshot())
        for name in found:
            self.first.setdefault(name, item.nodeid)
        file = _file(item)
        if nextitem is not None and _file(nextitem) == file:
            return []
        before, self.before = self.before, None
        failing = []
        for name, kind in sorted(found.items()):
            line = f"{file}: {name} {kind}, first changed in {self.first[name]}"
            self.lines.add(line)
            if (file, name) not in KNOWN:
                failing.append(line)
        _put_back(before, found)
        return failing

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session):
        if hasattr(self.config, "workeroutput"):
            self.config.workeroutput["env_left_behind"] = sorted(self.lines)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        lines = (getattr(node, "workeroutput", None) or {}).get("env_left_behind")
        if lines is None:
            self.lines.add(f"plugin error: no findings received from worker {node.gateway.id}")
        else:
            self.lines.update(lines)

    def pytest_terminal_summary(self, terminalreporter):
        if not self.lines:
            return
        terminalreporter.section(SECTION)
        ordered = sorted(self.lines)
        for line in ordered[:MAX_LINES]:
            terminalreporter.write_line(line)
        if len(ordered) > MAX_LINES:
            terminalreporter.write_line(f"... and {len(ordered) - MAX_LINES} more lines")
