"""A test file that leaves a temporary folder in ``sys.path`` or ``sys.modules`` fails (OI-3900).
Compared before its first test and after the teardown of its last one: added ``sys.path`` entries
(copies count) and new modules under a temporary root and outside the checkout. Both are removed.
What an open session or package fixture adds, or is imported from there, is expected.
Not covered: collection, a file cut short by ``-x``, a module without ``__file__``.
"""
from __future__ import annotations

import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

import pytest
from env_left_behind import WIDE, EnvLeftBehind
from env_left_behind import _file as file_of

SECTION = "imports left behind"
ADVICE = ("Ask the copy in a process of its own, or use monkeypatch.syspath_prepend and "
          "monkeypatch.delitem(sys.modules, ...). delitem records nothing for a name that is "
          "not there yet; monkeypatch.setitem does.")
CHECKOUT = os.path.realpath(Path(__file__).resolve().parents[1])


def register(config: pytest.Config) -> None:
    config.pluginmanager.register(ImportLeftBehind(config), "import_left_behind")


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(os.path.join(root, ""))


PATHS = (str, bytes, os.PathLike)  # the import system skips any other entry: it is no folder


def _entries() -> Counter:
    return Counter(os.fsdecode(e) for e in sys.path if isinstance(e, PATHS))


def _module_file(module) -> str | None:
    file = getattr(module, "__file__", None)  # None for a built-in: it lies in no folder
    return file if isinstance(file, str) else None


def _remove_entry(entry: str, count: int) -> None:
    found = [i for i, e in enumerate(sys.path) if isinstance(e, PATHS) and os.fsdecode(e) == entry]
    for index in reversed(found[:count]):
        del sys.path[index]


def _remove_module(name: str, module, before) -> None:
    if before is not None:
        sys.modules[name] = before
        return
    sys.modules.pop(name, None)
    parent, _, child = name.rpartition(".")
    package = sys.modules.get(parent)
    if package is not None and vars(package).get(child) is module:
        delattr(package, child)  # or ``from parent import child`` still finds the copy


class ImportLeftBehind:
    SECTION, KEY = SECTION, "import_left_behind"
    # The sister's: a plugin error as a line, the section, and the lines of xdist workers.
    _broke = EnvLeftBehind._broke
    pytest_fixture_post_finalizer = EnvLeftBehind.pytest_fixture_post_finalizer
    pytest_sessionfinish = EnvLeftBehind.pytest_sessionfinish
    pytest_testnodedown = EnvLeftBehind.pytest_testnodedown
    pytest_terminal_summary = EnvLeftBehind.pytest_terminal_summary

    def __init__(self, config: pytest.Config) -> None:
        self.config, self.lines = config, set()
        self.roots = {os.path.realpath(root) for root in (tempfile.gettempdir(), os.environ.get("TMPDIR")) if root}
        self.factory = None  # tmp_path_factory, once a fixture asked for it
        self.before: tuple[Counter, dict] | None = None
        self.test = ""
        # Open wide fixture: (opening test, entries it added, modules it added).
        self.held: dict[object, tuple[str, Counter, dict]] = {}
        self.left: dict[str, str] = {}  # entry or module name a closed fixture added: opening test

    def _temporary(self, path: str) -> bool:
        real = os.path.realpath(path)
        base = [os.path.realpath(self.factory.getbasetemp())] if self.factory is not None else []
        return not _under(real, CHECKOUT) and any(_under(real, root) for root in [*self.roots, *base])

    def _added(self, entries: Counter, modules: dict) -> tuple[Counter, dict]:
        """The temporary entries and modules that are there now and not in the arguments."""
        paths = Counter({e: n for e, n in (_entries() - entries).items() if self._temporary(e)})
        new = {}
        for name, module in list(sys.modules.items()):
            if modules.get(name) is not module:
                file = _module_file(module)
                if file and self._temporary(file):
                    new[name] = module
        return paths, new

    def _held_paths(self) -> Counter:
        return sum((paths for _, paths, _ in self.held.values()), Counter())

    def _covered(self, name: str, module) -> bool:
        if any(mods.get(name) is module for _, _, mods in self.held.values()):
            return True
        file = _module_file(module)
        return bool(file) and any(
            _under(os.path.realpath(file), os.path.realpath(entry)) for entry in self._held_paths())

    def _snapshot(self) -> tuple[Counter, dict]:
        """What is there now, without what an open fixture holds: that is judged when it closes."""
        modules = dict(sys.modules)
        if self.held:
            modules = {n: m for n, m in modules.items() if not self._covered(n, m)}
        return _entries() - self._held_paths(), modules

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_setup(self, item):
        self.test = item.nodeid
        if self.before is None:
            try:
                self.before = self._snapshot()
            except Exception as exc:  # vnx-silent-except: the error becomes a line in the section
                self._broke(f"before {item.nodeid}", exc)
        return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef, request):
        before = None
        try:
            if fixturedef.scope in WIDE:
                before = _entries(), dict(sys.modules)
        except Exception as exc:  # vnx-silent-except: the error becomes a line in the section
            self._broke(f"before fixture {fixturedef.argname}", exc)
        try:
            result = yield
            if fixturedef.argname == "tmp_path_factory":
                self.factory = result
            return result
        finally:
            if before is not None:
                try:
                    paths, modules = self._added(*before)
                    if paths or modules:
                        self.held[fixturedef] = (self.test, paths, modules)
                except Exception as exc:  # vnx-silent-except: the error becomes a line in the section
                    self._broke(f"after fixture {fixturedef.argname}", exc)

    def _release(self, fixturedef) -> None:
        if fixturedef in self.held:
            opened, paths, modules = self.held.pop(fixturedef)
            self.left.update(dict.fromkeys([*paths, *modules], opened))

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item, nextitem):
        failing: list[str] = []
        try:
            result = yield  # wide fixtures close in here (_release), ahead of _compare
        finally:
            if nextitem is None or file_of(nextitem.nodeid) != file_of(item.nodeid):
                try:
                    failing = self._compare(item)
                except Exception as exc:  # vnx-silent-except: the error becomes a line in the section
                    self._broke(f"after {item.nodeid}", exc)
                    self.before = None
        if failing:
            pytest.fail("\n".join([*failing, ADVICE]), pytrace=False)
        return result

    def _compare(self, item) -> list[str]:
        """At the end of a file: report and remove what it left, and return the lines."""
        if self.before is None:
            return []
        (entries, modules), self.before = self.before, None
        paths, new = self._added(entries, modules)
        found = []
        for entry, count in sorted((paths - self._held_paths()).items()):
            found.append((entry, f"sys.path entry {entry}"))
            _remove_entry(entry, count)
        for name, module in sorted(new.items()):
            if not self._covered(name, module):
                found.append((name, f"module {name} from {_module_file(module)}"))
                _remove_module(name, module, modules.get(name))
        lines = [f"{file_of(self.left.get(key, item.nodeid))}: {what} left behind" for key, what in found]
        self.left.clear()
        self.lines.update(lines)
        return lines
