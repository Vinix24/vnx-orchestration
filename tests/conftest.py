"""Shared pytest fixtures for VNX burn-in and snapshot tests.

Provides common fixtures used by test_burnin_certification.py,
test_vnx_snapshot_tooling.py, and the burn-in CI workflow tests.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import types
import uuid
from pathlib import Path

import pytest

# Subsystem dirs that scripts/lib/vnx_paths.py's resolve_paths() honors as
# LITERAL env-var overrides — independent of VNX_DATA_DIR/VNX_DATA_DIR_EXPLICIT.
# A worker/T0 process inherits these pointed at the real central store
# (~/.vnx-data/<project>/state, .../dispatches, ...), so pinning VNX_DATA_DIR
# alone leaves isolation half-done: resolve_paths() still resolves these
# straight back to production regardless of what VNX_DATA_DIR is set to
# (w22/PR#1333 — this bit two since-removed PRQueueManager test files, whose own
# fixtures had the same gap, and it bit the module-level pin below too: a module
# that resolves and caches VNX_STATE_DIR/VNX_DISPATCH_DIR at import time leaks an
# ambient-polluted env into its cached paths for the rest of the
# session unless this pin closes the gap before any test module is collected).
_VNX_SUBSYSTEM_DIRS = {
    "VNX_STATE_DIR": "state",
    "VNX_DISPATCH_DIR": "dispatches",
    "VNX_LOGS_DIR": "logs",
    "VNX_PIDS_DIR": "pids",
    "VNX_LOCKS_DIR": "locks",
    "VNX_SOCKETS_DIR": "sockets",
    "VNX_REPORTS_DIR": "unified_reports",
    "VNX_DB_DIR": "database",
    "VNX_HEADLESS_REPORTS_DIR": "unified_reports/headless",
}

# ---------------------------------------------------------------------------
# Module-level isolation pin (import-time / collection-time guard)
# ---------------------------------------------------------------------------
# _pytest_db_isolation_guard detects pytest via sys.modules (active from
# collection onward, before PYTEST_CURRENT_TEST is set). This pin ensures
# VNX_DATA_DIR_EXPLICIT=1 and a temp VNX_DATA_DIR (+ every subsystem dir
# resolve_paths() honors directly) are in place from the moment conftest
# loads, so any module-level run() call during collection — or any
# module-level path caching (a STATE_DIR/DISPATCHES_DIR constant) — hits the
# isolated tmp tree instead of ~/.vnx-data, regardless of what the ambient shell environment set before
# pytest started.
# Per-module (_fsr_migration_module_isolation) and per-test (_vnx_data_dir_isolation)
# fixtures re-pin to tighter tmp dirs; this is the fallback floor.
def align_temp_root() -> None:
    """Make ``tempfile.gettempdir()`` the root that pytest puts ``tmp_path`` in.

    A claude builder's sandbox keeps ``TMPDIR=/tmp/claude-<uid>`` while the lane moves
    ``PYTEST_DEBUG_TEMPROOT`` to the dispatch TMPDIR. The "a test writes only under the temp
    dir" guards in product code then refuse every ``tmp_path``. ``TMPDIR`` moves too, so a
    subprocess of a test agrees. A root that is relative, missing, or holds or lies in
    ``~/.vnx-data`` changes nothing, and the guards stay as strict as they were.
    """
    raw = os.environ.get("PYTEST_DEBUG_TEMPROOT", "")
    if not os.path.isabs(raw) or not os.path.isdir(raw):
        return
    root, store = Path(raw).resolve(), (Path.home() / ".vnx-data").resolve()
    if root.is_relative_to(store) or store.is_relative_to(root):
        return
    current = Path(tempfile.gettempdir()).resolve()
    if not root.is_relative_to(current):
        os.environ["TMPDIR"] = tempfile.tempdir = str(root)


align_temp_root()
_CONFTEST_ISOLATION_TMP = tempfile.mkdtemp(prefix="vnx_conftest_")
os.environ["VNX_DATA_DIR_EXPLICIT"] = "1"
os.environ["VNX_DATA_DIR"] = _CONFTEST_ISOLATION_TMP


def leave_a_closed_home(empty: Path) -> bool:
    """Give the tests ``empty`` as HOME when ``~/.config/vnx`` exists and may not be read.

    A review seat runs the tests in a sandbox that denies that folder. A claude spawn rightly refuses to start when
    it cannot list what it has to deny, so more than sixty tests were red there and green in CI, and a real failure
    among them looked the same (OI-3784). Everywhere else HOME stays what it is.
    """
    try:
        os.listdir(Path.home() / ".config" / "vnx")
    except PermissionError:
        (empty / ".config" / "vnx").mkdir(parents=True)
        os.environ["HOME"] = str(empty)
        return True
    except OSError:  # absent or unusable, not denied: HOME stays, so the lane still says what is wrong
        pass
    return False


leave_a_closed_home(Path(_CONFTEST_ISOLATION_TMP) / "open-home")
for _env_key, _subdir in _VNX_SUBSYSTEM_DIRS.items():
    os.environ[_env_key] = str(Path(_CONFTEST_ISOLATION_TMP) / _subdir)
del _env_key, _subdir
# VNX_DATA_HOME (scripts/lib/vnx_paths.py's operator-chosen "$VNX_DATA_HOME/
# <project_id>" root, also the account-wide root orphan_sweep.py's OI-1424
# cross-project owner lookup scans for OTHER projects' registers) is not one
# of the per-project subsystem dirs above -- it is the ACCOUNT-wide parent a
# real ~/.vnx-data would be. Left unset, any code that reads it directly
# (nothing did before OI-1424) would resolve straight to the real ~/.vnx-data
# and glob actual account data during a test run. Pinned here for the same
# reason as VNX_DATA_DIR above -- tests that need it unset/pointed elsewhere
# already delenv/setenv it themselves (test_data_dir_guard.py,
# test_path_resolution_regression.py, etc.) and win via monkeypatch.
os.environ["VNX_DATA_HOME"] = str(Path(_CONFTEST_ISOLATION_TMP) / "account-home")
# Every lifecycle line starts a detached `build_t0_state.py` (state_rebuild_trigger) that
# inherits the test's VNX_STATE_DIR and runs init_schema on it while the test reads the same
# store: "no such table: dispatches" / "no such column: project_id" under load (OI-2590,
# OI-2712, OI-2729). Set here, it reaches every test and every subprocess a test starts;
# a test of the trigger itself removes it with monkeypatch.delenv.
os.environ["VNX_STATE_REBUILD_TRIGGER"] = "0"
# VNX_PROJECT_ID is the operator's own project (every operator shell and worker here
# exports vnx-dev). Left in the environment it outranks the project a test's fixture
# derives: init/migrate backfills refuse with an ADR-007 project_id conflict, and
# tenant-scoped readers query the operator's project instead of the seeded one
# (58 failures in eleven files, OI-2589 D2). Removed once at import time, before any
# test module loads; a test that needs a project id sets it with monkeypatch.setenv
# and keeps winning.
os.environ.pop("VNX_PROJECT_ID", None)
# Provider switch (provider-schakelaar A): the operator's ~/.vnx/providers.json is a
# fleet-level operator file, like ~/.vnx/projects.json. VNX_PROVIDER_SWITCH_FILE moves the
# switch file and, with it, the audit log, the lock and every quarantined copy (they live in
# its directory), so pinning it here keeps all four out of the real ~/.vnx for the whole
# session. _provider_switch_isolation below re-pins it per test to tmp_path. Ambient
# VNX_OVERRIDE_PROVIDER_* emergency brakes are operator state too: a test that needs one sets
# it with monkeypatch.
_PROVIDER_SWITCH_ISOLATION_FILE = Path(_CONFTEST_ISOLATION_TMP) / "provider-switch" / "providers.json"
os.environ["VNX_PROVIDER_SWITCH_FILE"] = str(_PROVIDER_SWITCH_ISOLATION_FILE)
for _env_key in [k for k in os.environ if k.startswith("VNX_OVERRIDE_PROVIDER_")]:
    del os.environ[_env_key]
# The publication check reads the private-names lists in ~/.config/vnx, which a CI host lacks and the sandbox of a
# builder may deny (``publication_names_unavailable``). An invented list stands in for all of them, in every test and
# in every subprocess; a test of the default place or the folder removes the variable with monkeypatch.delenv.
_INVENTED_NAMES_FILE = Path(_CONFTEST_ISOLATION_TMP) / "invented-names.txt"
_INVENTED_NAMES_FILE.write_text("qqinventednameqq\n", encoding="utf-8")
os.environ["VNX_PRIVATE_NAMES_FILE"] = str(_INVENTED_NAMES_FILE)
# The pip command writes its call down in a detached child (`_recorded` in vnx_cli/main.py). That child can outlive
# its test and make folders in the same numbered tmp_path of the next one: `home.mkdir()` then failed on a file that
# exists (VNX CI run 53078643335). With the id of this process the command sees that its parent records the call.
os.environ["VNX_CLI_RECORDED"] = str(os.getpid())
# ---------------------------------------------------------------------------
# git auto-maintenance guard (D3-9, ci-profile-a-xdist)
# ---------------------------------------------------------------------------
# Every `git commit` in a throwaway test repo ends with run_auto_maintenance(),
# which spawns a detached `git maintenance run --auto --quiet --detach` child
# that creates and removes .git/objects/maintenance.lock a few milliseconds
# later. A TemporaryDirectory deleting the repo in that window failed VNX CI
# run 39971696706 with "OSError: [Errno 39] Directory not empty: 'objects'".
# Injecting maintenance.auto=false and gc.auto=0 as git command-scope config
# stops the child from ever being spawned. Done once, process-wide, so it
# covers every repo-creating helper in tests/ — including helpers added after
# this date — and every subprocess they drive; tests/git_maintenance_guard.py
# documents the two settings and also writes them repo-locally where a
# TemporaryDirectory owns the repo. Only this process's environment changes:
# the operator's ~/.gitconfig is never read or written.
def _install_git_maintenance_guard() -> None:
    tests_dir = str(Path(__file__).resolve().parent)
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    from git_maintenance_guard import install_auto_maintenance_guard

    install_auto_maintenance_guard()


_install_git_maintenance_guard()


# A test that replaces ``os.write`` replaces it for the whole process, and the resource tracker
# of multiprocessing writes to its helper whenever a semaphore of an earlier test is cleaned up.
# The tracker gets its own copy of the names of ``os``, made before any test runs.
# A Python whose tracker has no ``os`` is left alone here; test_resource_tracker_isolation.py fails.
def _isolate_resource_tracker_os() -> None:
    from multiprocessing import resource_tracker

    if getattr(resource_tracker, "os", None) is os:
        resource_tracker.os = types.SimpleNamespace(**vars(os))


_isolate_resource_tracker_os()
import env_left_behind  # noqa: E402
import import_left_behind  # noqa: E402

# A new entry in the root of the checkout fails the test that made it (FQ-3). Imported
# here, before every fixture below, so its first listing comes before what they write.
from checkout_guard import (  # noqa: E402,F401
    _checkout_stays_clean,
    pytest_terminal_summary,
    pytest_testnodedown,
)
# ---------------------------------------------------------------------------
# launchctl shim (OI-1891): no test may mutate the operator's launchd domain
# ---------------------------------------------------------------------------
# A test that points Path.home at a tmp dir passes the LaunchAgents WRITE guard
# and still ran the real `launchctl unload/load -w`: com.vnx.*.project0 got
# loaded on the operator's Mac and com.vnx.ledger-health was replaced. The shim
# sits first on PATH for the whole session, so it also covers bash paths and
# subprocesses. Read verbs are forwarded to the launchctl that was on PATH when
# conftest loaded; every other verb (unknown ones included) is refused with
# `[TEST ISOLATION GUARD]`, logged, and fails the test that triggered it
# (_fail_on_refused_launchctl below). Installed ONLY when a launchctl exists:
# without one (Linux CI) the `which("launchctl") is None` branches keep behaving
# as they do there today.
_LAUNCHCTL_READ_VERBS = ("list", "print", "print-disabled", "blame", "version", "help", "error")
_LAUNCHCTL_SHIM_REFUSED_LOG = None


def _install_launchctl_shim() -> None:
    global _LAUNCHCTL_SHIM_REFUSED_LOG
    import atexit
    import shlex
    import shutil
    import stat

    real = shutil.which("launchctl")
    if real is None:
        return
    shim_dir = Path(tempfile.mkdtemp(prefix="vnx_launchctl_shim_"))
    calls_log = shim_dir / "calls.log"
    refused_log = shim_dir / "refused.log"
    shim = shim_dir / "launchctl"
    shim.write_text(
        "#!/bin/sh\n"
        f"REAL={shlex.quote(real)}\n"
        f"printf '%s\\t%s\\n' \"$*\" \"${{PYTEST_CURRENT_TEST:-}}\" >> {shlex.quote(str(calls_log))}\n"
        'case "$1" in\n'
        f"  {'|'.join(_LAUNCHCTL_READ_VERBS)}) exec \"$REAL\" \"$@\" ;;\n"
        "esac\n"
        f"printf '%s\\t%s\\n' \"$*\" \"${{PYTEST_CURRENT_TEST:-}}\" >> {shlex.quote(str(refused_log))}\n"
        'echo "[TEST ISOLATION GUARD] launchctl $* refused: a test must not change the '
        "operator's launchd domain. Stub the install instead of reaching launchctl.\" >&2\n"
        "exit 78\n",
        encoding="utf-8",
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    refused_log.touch()
    os.environ["PATH"] = str(shim_dir) + os.pathsep + os.environ.get("PATH", "")
    os.environ["VNX_TEST_LAUNCHCTL_SHIM"] = str(shim)
    _LAUNCHCTL_SHIM_REFUSED_LOG = refused_log
    atexit.register(shutil.rmtree, str(shim_dir))


_install_launchctl_shim()
del _install_launchctl_shim

# The suite is not a dispatch. A dispatch worker that runs it exports
# VNX_CURRENT_DISPATCH_ID / VNX_DISPATCH_ID, which arms the OI-975 git-target
# guard and would refuse every tmp repo (structurally the main checkout of its
# own repo). Removing the ids here, before any test, covers the pytest process
# and every child it spawns, which inherits the removal. A test that needs a
# dispatch context sets the id itself with monkeypatch.setenv.
for _dispatch_id_var in ("VNX_CURRENT_DISPATCH_ID", "VNX_DISPATCH_ID"):
    os.environ.pop(_dispatch_id_var, None)
del _dispatch_id_var

# Make the repo root importable for all tests. pytest's prepend import mode
# only inserts the first non-package dir (tests/) into sys.path, so top-level
# packages like scripts.* are unreachable when pytest is invoked on an absolute
# path — which is exactly what CI does (pytest "$VNX_HOME/tests"). Inserting the
# root mirrors `python -m pytest` from the repo root, where cwd is on sys.path.
_ROOT_DIR = Path(__file__).resolve().parent.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

# Make scripts/lib importable for all tests
_LIB_DIR = _ROOT_DIR / "scripts" / "lib"
_SCHEMAS_DIR = _ROOT_DIR / "schemas"

if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))


# ---------------------------------------------------------------------------
# Session-wide census of the repo's git-tracked .py files (test-suite-kosten TSK-3)
# ---------------------------------------------------------------------------
# The three call-site contracts each scan every git-tracked .py file and parse
# it. The scan IS their assertion, so it stays; one census per session, keyed per
# file on (path, size, mtime_ns), stops them re-reading and re-parsing the same
# files three times over (measured: 935 parses per contract file, 935 in total).

def _git_tracked_py_files(root: Path) -> list[str]:
    """Repo-relative paths of every git-tracked ``.py`` file under ``root``.

    Tracked-ness keeps build artifacts, nested worktrees and CI rollout copies
    out (OI-1597); an unavailable git fails CLOSED with ``RuntimeError``, never
    an incomplete namelist.
    """
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"],
            cwd=str(root), capture_output=True, timeout=10,
        )
    except OSError as exc:
        raise RuntimeError(
            f"git is not available to determine tracked .py files under {root}"
        ) from exc
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"`git ls-files` failed under {root} (not a git work tree?): {stderr}")
    return [rel for rel in result.stdout.decode("utf-8").split("\0") if rel]


class CensusEntry:
    """One git-tracked ``.py`` file: ``source`` and ``tree`` load lazily and are memoised.

    A file that cannot be read or parsed stays an entry with ``error`` set —
    ``source``/``tree`` raise it and the caller decides; never silently dropped.
    """

    __slots__ = ("key", "path", "rel", "_error", "_loaded", "_source", "_tree")

    def __init__(self, *, path: Path, rel: str, key: tuple[int, int] | None) -> None:
        self.path = path
        self.rel = rel
        self.key = key
        self._source: str | None = None
        self._tree: ast.Module | None = None
        self._error: BaseException | None = None
        self._loaded = False

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            source = self.path.read_text(encoding="utf-8")
            self._tree = ast.parse(source, filename=str(self.path))
            self._source = source
        except (OSError, SyntaxError, ValueError) as exc:
            self._error = exc

    @property
    def error(self) -> BaseException | None:
        """The read/parse failure for this file, or ``None`` when it loaded."""
        self._load()
        return self._error

    @property
    def source(self) -> str:
        self._load()
        if self._error is not None:
            raise self._error
        assert self._source is not None
        return self._source

    @property
    def tree(self) -> ast.Module:
        self._load()
        if self._error is not None:
            raise self._error
        assert self._tree is not None
        return self._tree


class RepoPythonCensus:
    """The git-tracked ``.py`` files of one root, read and parsed once.

    ``git ls-files`` runs once; every :meth:`entries` call re-stats each file and
    rebuilds the entry whose ``(size, mtime_ns)`` key changed, so a file rewritten
    between two scans is parsed again.
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self._tracked: tuple[str, ...] | None = None
        self._entries: dict[str, CensusEntry] = {}

    def entries(self) -> dict[str, CensusEntry]:
        """Map of repo-relative path -> entry, reusing entries whose stat key is unchanged."""
        if self._tracked is None:
            self._tracked = tuple(_git_tracked_py_files(self.root))
        entries: dict[str, CensusEntry] = {}
        for rel in self._tracked:
            path = self.root / rel
            try:
                stat = path.stat()
            except OSError:
                key: tuple[int, int] | None = None
            else:
                key = (stat.st_size, stat.st_mtime_ns)
            cached = self._entries.get(rel)
            if cached is None or key is None or cached.key != key:
                cached = CensusEntry(path=path, rel=rel, key=key)
            entries[rel] = cached
        self._entries = entries
        return dict(entries)


def repo_python_census(root: Path | None = None) -> RepoPythonCensus:
    """Build a census over ``root`` (default: this repo). TSK-4 and the tests import this.

    Each call returns a NEW census, so a caller that mutates its tree between
    scans (the fixture-tree tests) gets a fresh ``git ls-files``; the session
    fixture below is the one the three contract files share.
    """
    return RepoPythonCensus(_ROOT_DIR if root is None else Path(root))


@pytest.fixture(scope="session", name="repo_python_census")
def _repo_python_census_fixture() -> RepoPythonCensus:
    """One census for the whole session.

    Under xdist every worker process runs its own session, so the census is per
    worker: expected, not a bug. The saving is one parse per file per worker
    instead of one per test file, and each worker's count stays deterministic.
    """
    return repo_python_census()


def pytest_configure(config: pytest.Config) -> None:
    """Register custom markers used by integration / canary suites."""
    env_left_behind.register(config)  # names leftover env vars; product writes go back after monkeypatch
    import_left_behind.register(config)  # a temporary folder left in sys.path or sys.modules is removed and named
    config.addinivalue_line(
        "markers",
        "integration: end-to-end integration tests (slower; opt-in via -m integration)",
    )
    config.addinivalue_line(
        "markers",
        "live: real headless-LLM inference (f39 replays; deselected by default — "
        "opt in with -m live or --dry-run, OI-908)",
    )
    # The data-dir guard warns on every temp data dir the suite pins (PR-Q3c-2: no `off` is left);
    # a guard test records it with its own catch_warnings, which beats this filter.
    config.addinivalue_line("filterwarnings", "ignore:VNX data-dir mismatch")


def restore_tree_writable(root: Path) -> None:
    """Give the owner write+exec on ``root`` and everything below it (symlinks untouched).

    A test that makes a tree read-only leaves pytest unable to remove its basetemp.
    """
    for dirpath, dirnames, filenames in os.walk(root):
        for name in (".", *dirnames, *filenames):
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                continue
            mode = os.lstat(path).st_mode
            extra = 0o300 if os.path.isdir(path) else 0o200
            if mode & extra != extra:
                os.chmod(path, mode | extra)


@pytest.fixture
def restore_writable_tmp(tmp_path: Path):
    """Finalizer: restore write permission under ``tmp_path`` on pass and on failure."""
    yield tmp_path
    restore_tree_writable(tmp_path)


# ---------------------------------------------------------------------------
# Future-state / migration module-level isolation (R8.6, PR-0)
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module", autouse=True)
def _fsr_migration_module_isolation(tmp_path_factory: pytest.TempPathFactory):
    """Module-scoped isolation for future-state and migration test modules.

    Ensures VNX_DATA_DIR_EXPLICIT=1 + VNX_DATA_DIR pointing at a per-module
    tmp dir for the duration of each test module. Complements the per-function
    _vnx_data_dir_isolation fixture below.

    Cannot use monkeypatch (function-scoped); uses os.environ directly and
    restores it via yield teardown.

    Targets: test_future_state_reconciliation.py, test_migrate_future_system.py,
    test_migrate_0022_preflight.py — and is harmlessly applied to all other
    modules in this directory (extra isolation is always safe).
    """
    isolated = tmp_path_factory.mktemp("_fsr_module")
    _prev = {
        "VNX_DATA_DIR": os.environ.get("VNX_DATA_DIR"),
        "VNX_DATA_DIR_EXPLICIT": os.environ.get("VNX_DATA_DIR_EXPLICIT"),
    }
    os.environ["VNX_DATA_DIR"] = str(isolated)
    os.environ["VNX_DATA_DIR_EXPLICIT"] = "1"
    yield isolated
    for key, val in _prev.items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val


# ---------------------------------------------------------------------------
# Production events-dir contamination guard
# ---------------------------------------------------------------------------

def pin_vnx_data_dir(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> None:
    """Pin VNX_DATA_DIR and every subsystem dir resolve_paths() derives from it.

    Sets VNX_DATA_DIR_EXPLICIT=1 plus VNX_DATA_DIR, and ALSO pins
    VNX_STATE_DIR / VNX_DISPATCH_DIR / etc. (see _VNX_SUBSYSTEM_DIRS) to the
    same isolated tree. Without the subsystem pins, an ambient
    VNX_STATE_DIR/VNX_DISPATCH_DIR inherited from a real worker/T0 shell
    environment wins outright in resolve_paths() — VNX_DATA_DIR alone does
    not shadow it. Shared by the isolation fixtures below.
    """
    monkeypatch.setenv("VNX_DATA_DIR", str(data_dir))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    for env_key, subdir in _VNX_SUBSYSTEM_DIRS.items():
        monkeypatch.setenv(env_key, str(data_dir / subdir))
    # VNX_DATA_HOME is the ACCOUNT-wide parent (sibling to data_dir here, not
    # a subsystem dir under it) -- see the module-level pin's comment above
    # for why this needs isolating too (OI-1424's cross-project owner scan).
    monkeypatch.setenv("VNX_DATA_HOME", str(data_dir.parent / "_vnx_account_home"))


def guard_consistent_env(home: Path, project_id: str = "vnx-dev") -> dict[str, str]:
    """HOME, VNX_PROJECT_ID and an explicit VNX_DATA_DIR on which the data-dir guard agrees.

    scripts/lib/data_dir_guard.py expects the data dir under $HOME/.vnx-data/<project_id>;
    a temp ``home`` keeps the real store out of reach. Creates the data dir.
    """
    data_dir = home / ".vnx-data" / project_id
    data_dir.mkdir(parents=True, exist_ok=True)
    return {"HOME": str(home), "VNX_PROJECT_ID": project_id,
            "VNX_DATA_DIR": str(data_dir), "VNX_DATA_DIR_EXPLICIT": "1"}


def drop_data_dir_mismatch_warning(stderr: str) -> str:
    """``stderr`` without the one VNXDataDirMismatchWarning: its header line and the indented
    source line ``warnings`` prints under it. Every other line stays, the order too."""
    lines = stderr.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if ": VNXDataDirMismatchWarning: VNX data-dir mismatch: " in line:
            end = i + 2 if i + 1 < len(lines) and lines[i + 1].startswith("  ") else i + 1
            return "".join(lines[:i] + lines[end:])
    return stderr


@pytest.fixture
def guard_consistent_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """In-process: the guard_consistent_env pin, every subsystem dir included; returns the data dir."""
    env = guard_consistent_env(tmp_path / "guard-home")
    monkeypatch.setenv("HOME", env["HOME"])
    monkeypatch.setenv("VNX_PROJECT_ID", env["VNX_PROJECT_ID"])
    pin_vnx_data_dir(monkeypatch, Path(env["VNX_DATA_DIR"]))
    return Path(env["VNX_DATA_DIR"])


@pytest.fixture
def restore_project_scope():
    """Undo ``importlib.reload(project_scope)`` after the test.

    A reload rebinds ``TenantUnresolved`` (and every other name) in the module in
    place. Modules that bound the class at import (coordination_db, test modules)
    then raise and catch two different classes for the rest of the session. Putting
    the original namespace back keeps one class identity across test files.
    """
    module = sys.modules.get("project_scope")
    saved = dict(vars(module)) if module is not None else None
    yield
    module = sys.modules.get("project_scope")
    if module is not None and saved is not None:
        vars(module).clear()
        vars(module).update(saved)


@pytest.fixture(autouse=True)
def _no_ambient_vnx_project_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test starts with a VNX_PROJECT_ID in the environment, whoever set it before.

    The import-time pop above clears the operator's shell once. A test module that writes
    os.environ["VNX_PROJECT_ID"] at import (every pytest-xdist worker imports every module
    at collection) or a test that writes it without restoring puts it back for every later
    test in that worker (OI-2589 D2: ADR-007 project_id conflict, 58 failures on #2456).
    delenv here, per test, closes that: monkeypatch restores whatever it found at teardown,
    and a test or fixture that calls monkeypatch.setenv itself runs after this one and wins.
    """
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)


@pytest.fixture
def receipt_project(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt-in attribution for receipt fixtures that previously relied on the default."""
    monkeypatch.setenv("VNX_PROJECT_ID", "vnx-dev")


@pytest.fixture
def worktree_without_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a lane test whose worktree is a stand-in folder: the result skips the check against the remote.

    The real check asks git for the head of that folder and rightly fails a round that gives no answer.
    ``test_lane_trusted_publication.py`` covers the check itself, against real repositories.
    """
    monkeypatch.setattr("publication_outcome.settle", lambda result, **_: result)


@pytest.fixture(autouse=True)
def _besluiten_register_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # No test reads the checkout's real daily-log/besluiten.ndjson: build_t0_state resolves the folder from here.
    import besluiten_adapter
    import vnx_paths  # scripts/lib only: scripts/ is not on sys.path and must not be (shared module names)

    real_state_block = besluiten_adapter.state_block
    # The folder build_t0_state._besluiten_logdir() resolves: PROJECT_ROOT from vnx_paths, also in a worktree.
    checkout_logdir = Path(vnx_paths.resolve_paths()["PROJECT_ROOT"]).resolve() / "daily-log"

    def _isolated_state_block(project_id, logdir, **kwargs):
        # Only the checkout's own folder is redirected; a test that names another folder keeps it.
        if Path(logdir).resolve() == checkout_logdir:
            logdir = tmp_path / "_besluiten_isolated"
        return real_state_block(project_id, logdir, **kwargs)

    monkeypatch.setattr(besluiten_adapter, "state_block", _isolated_state_block)


@pytest.fixture(autouse=True)
def _launchd_guard_temp_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fake engine under ``tmp_path`` is under the temp dir the install guard refuses.

    The guard keeps its temp-dir rule in the suite: this swaps the set of temp roots for
    one nothing lives under, in the environment so the ``reload_plist.sh`` subprocess sees
    it too. The guard's own temp-root tests delete or re-set the variable.
    """
    monkeypatch.setenv("VNX_LAUNCHD_GUARD_TEMP_ROOTS", "/nonexistent-vnx-test-temp-root")


@pytest.fixture(autouse=True)
def _morning_pause_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The morning pause is on by default (ADR-095, D4b); a test outside it must not depend on the clock.

    Inside the morning window a door or merge test without a morning snapshot, state dir or project id
    reads ``decision_unknown`` and pauses, so the suite would turn red at 07:00-09:00 Amsterdam. The gate
    itself stays fail-closed; the morning-pause tests inject their config (``get=``) or set the variable
    back with their own ``monkeypatch.setenv``.
    """
    monkeypatch.setenv("VNX_MORNING_PAUSE_ENABLED", "false")


@pytest.fixture(autouse=True)
def _vnx_data_dir_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect VNX_DATA_DIR (+ subsystem dirs) so EventStore() without an
    explicit events_dir cannot write to ~/.vnx-data during any test run.

    Sets VNX_DATA_DIR_EXPLICIT=1 so the explicit-path branch in _events_dir()
    is taken. Tests that need a specific value can override via their own
    monkeypatch.setenv — the last setenv wins within the same function scope.
    Tests that need the fallback behaviour (no explicit flag) can monkeypatch
    delenv("VNX_DATA_DIR_EXPLICIT") to undo this guard for that test only.

    This is the "point the store at tmp_path" half of the class-wide guard
    (w19c/OI-934). It is NOT itself the backstop: a test that opts out of the
    explicit flag (or a subprocess that loses it) still has a legitimate
    no-flag resolution path (fresh-install / project-local fallbacks),
    so this fixture cannot unconditionally refuse — and neither can the
    resolver itself (``vnx_paths.resolve_paths()`` / ``_resolve_state_root()``
    are pure computations with plenty of legitimate read-only callers that
    must keep resolving to wherever production would, real central store
    included, without failing).

    The "fail loud when about to WRITE into the real ~/.vnx-data" half lives
    at the actual write surfaces instead:
    ``vnx_paths.refuse_real_central_store_write_under_test_runner`` is called from
    ``PRQueueManager.__init__`` (scripts/pr_queue_manager.py) and from
    ``vnx_mode._guard_mode_write_target`` (scripts/lib/vnx_mode.py, alongside
    the existing OI-911 divergence/cross-project checks). New write surfaces
    should call it too — see that function's docstring in
    scripts/lib/vnx_paths.py. Regression tests:
    tests/test_vnx_data_dir_real_store_guard.py.
    """
    isolated = tmp_path / "_vnx_test_data"
    isolated.mkdir(parents=True, exist_ok=True)
    pin_vnx_data_dir(monkeypatch, isolated)


@pytest.fixture(autouse=True)
def _data_dir_guard_record_reset(_besluiten_register_isolation, _vnx_data_dir_isolation):
    """A data-dir finding from setup or an earlier test never reaches this test's phase 2 (PR-Q3c)."""
    import data_dir_guard

    data_dir_guard.clear_recorded()
    yield
    data_dir_guard.clear_recorded()


@pytest.fixture(autouse=True)
def _provider_switch_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the provider switch file (and so its audit log, lock and quarantine) per test.

    The module-level pin above keeps every test out of the operator's ~/.vnx; this one keeps
    tests out of each other's switches. A test that needs a specific file sets
    VNX_PROVIDER_SWITCH_FILE itself: same function-scoped monkeypatch, later call wins.
    """
    monkeypatch.setenv("VNX_PROVIDER_SWITCH_FILE", str(tmp_path / "_vnx_provider_switch" / "providers.json"))


@pytest.fixture
def temp_lock_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temporary HOME, so the door's account-wide slot locks (~/.vnx-data/locks)
    are never the operator's and ``gh`` finds no real login."""
    home = tmp_path / "lock-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GH_CONFIG_DIR", str(home / "gh"))
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return home


@pytest.fixture
def temp_consumer_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway git repo as the consumer project, so dispatch worktrees and
    the repo-wide worktree lock never land in the real git common dir."""
    repo = tmp_path / "consumer-project"
    origin = tmp_path / "consumer-origin.git"
    identity = ["-c", "user.name=vnx-test", "-c", "user.email=vnx-test@example.invalid",
                "-c", "commit.gpgsign=false"]
    for args in (
        ["init", "-q", "--bare", str(origin)],
        ["init", "-q", str(repo)],
        ["-C", str(repo), *identity, "commit", "-q", "--allow-empty", "-m", "seed"],
        ["-C", str(repo), "remote", "add", "origin", str(origin)],
        ["-C", str(repo), "push", "-q", "origin", "HEAD:refs/heads/main"],
    ):
        subprocess.run(["git", *args], check=True, capture_output=True)
    import dispatch_worktree_isolation  # noqa: PLC0415
    monkeypatch.setattr(dispatch_worktree_isolation, "resolve_consumer_project_root", lambda: repo)
    return repo


@pytest.fixture(autouse=True)
def _global_config_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the global config file (ADR-087 layer 3) to an absent file in an empty temp dir.

    Layer 3 beats env (layer 4), so a developer's ~/.vnx/config.json would otherwise beat a
    monkeypatched env value in a local test (plan V3.6). A test that needs a specific file
    sets VNX_GLOBAL_CONFIG_FILE itself: same function-scoped monkeypatch, later call wins.
    """
    monkeypatch.setenv("VNX_GLOBAL_CONFIG_FILE", str(tmp_path / "_vnx_global_config" / "config.json"))


@pytest.fixture(autouse=True)
def _vnx_provider_env_file_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """OI-2182: keep every test off the operator's real provider env file.

    ``load_deepseek_key.provider_env_file_path`` defaults to
    ``~/.config/vnx/provider-usage.env``; on a host where that file carries a
    DEEPSEEK_API_KEY, any test that asserts "no own key => unavailable" (the
    account-safety property) would read the real key and fail. Point
    VNX_PROVIDER_ENV_FILE at an absent path for every test so the default
    fallback is empty; a test that needs a real file sets the var itself
    (same function-scoped monkeypatch, later call wins).
    """
    monkeypatch.setenv("VNX_PROVIDER_ENV_FILE", str(tmp_path / "absent-provider-usage.env"))


@pytest.fixture(autouse=True)
def _claude_sandbox_probe_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-100: the sandbox preflight answers yes in every test, so a Linux CI host does not
    refuse the claude spawns of unrelated tests. tests/test_claude_sandbox.py patches the probe itself.
    The guard check starts a shell, which a test that replaces Popen cannot give; tests/test_lane_guard.py runs it."""
    import claude_sandbox

    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: True)
    monkeypatch.setattr(claude_sandbox, "_check_guard", lambda: None, raising=False)


@pytest.fixture(autouse=True)
def _claude_login_off(monkeypatch: pytest.MonkeyPatch):
    """OI-3664: no test starts the real CLI or depends on the login of the machine.
    A test of the module asks for ``real_claude_login``."""
    import claude_login

    real = claude_login.read
    off = claude_login.Login("unmeasured", None, "off in tests")
    monkeypatch.setattr(claude_login, "read", lambda env, *, now, timeout=None: off)
    return real


@pytest.fixture
def real_claude_login(_claude_login_off, monkeypatch: pytest.MonkeyPatch) -> None:
    import claude_login

    monkeypatch.setattr(claude_login, "read", _claude_login_off)


_REAL_GH_SOURCE: dict = {}


@pytest.fixture(autouse=True)
def _reconcile_git_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """OI-1155: stub track_reconciler source 3 (``gh pr list``) to an empty set for the suite.

    The source is always on in production (_load_merged_pr_numbers), which would
    make every reconciler test shell out to a live, network ``gh pr list`` from
    the repo-root CWD and pollute local-only assertions with real merged PR
    numbers. The stub keeps the suite deterministic and offline-safe. A test that
    needs a gh answer patches ``_load_merged_prs_from_gh`` itself (the later write
    wins) or takes the ``real_load_merged_prs_from_gh`` fixture to run the real one.
    """
    import track_reconciler

    _REAL_GH_SOURCE.setdefault("fn", track_reconciler._load_merged_prs_from_gh)
    monkeypatch.setattr(track_reconciler, "_load_merged_prs_from_gh", lambda *a, **k: frozenset())


@pytest.fixture(autouse=True)
def _blast_radius_gh_off(monkeypatch: pytest.MonkeyPatch) -> None:
    import blast_radius_gate
    monkeypatch.setattr(blast_radius_gate, "gh", lambda argv, cwd: (_ for _ in ()).throw(RuntimeError("gh is off in tests")))


@pytest.fixture
def real_load_merged_prs_from_gh():
    """The unstubbed gh merged-PR source, for the tests that exercise it directly."""
    return _REAL_GH_SOURCE["fn"]


@pytest.fixture(autouse=True)
def _stub_gate_identity_gh_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """OI-1307/B6: keep the suite offline for PR-head identity lookups.

    ``get_pr_head_sha``/``get_pr_head_branch`` resolve the PR head via
    ``gh pr view --json headRefOid|headRefName`` — a live network call that now
    fires from every gate request/record test, since writers source the sha from
    GitHub instead of ``git rev-parse HEAD``. Stub just that one call shape
    (returncode!=0, empty output → the callers return "" exactly as they would on
    a real gh failure) so the suite stays deterministic and offline, mirroring
    ``_reconcile_git_off`` for ``gh pr list``.

    ``gate_recorder.py`` does a bare ``import subprocess``, so
    ``gate_recorder.subprocess`` IS the global ``subprocess`` module: this patch
    replaces ``subprocess.run`` process-wide for the duration of the test, not a
    gate_recorder-scoped attribute. Every ``subprocess.run`` call in the process
    runs through ``fake_run``; anything whose argv is not the standalone
    identity shape (``gh pr view <n> --json headRefOid|headRefName``) is
    forwarded unchanged to the real ``subprocess.run`` — that forwarding is what
    keeps the suite correct today, not the patch being narrow. The combined
    ``--json headRefOid,headRefName`` shape used by ``pr_merge`` is NOT
    intercepted. Tests that need a real ``headRefOid`` override
    ``gate_recorder.subprocess.run`` themselves
    (tests/test_pr_merge_review_gate.py::TestRealWriterThroughRealMergeCheck);
    their function-scoped patch wins over this autouse stub.

    R3b round 3: the PR's base branch is looked up the same way
    (``gh pr view <n> [--repo R] --json baseRefName``) by the request side
    (``gate_recorder.get_pr_base_branch``) and the summary check
    (``forge_gate_publisher.pr_base_branch``). That one field is stubbed with
    or without ``--repo``: no base, so the risk class reads high, the verdict
    the offline fetch stub below already gives every test written before R3b.
    """
    import subprocess as _subprocess

    try:
        import gate_recorder
    except (ImportError, ModuleNotFoundError):
        # Standalone CI steps (e.g. "Run out-of-repo symlink guard unit tests")
        # put only scripts/lib + the repo root on sys.path; gate_recorder →
        # governance_receipts → append_receipt (scripts/append_receipt.py) is
        # not importable there. This is a network-off stub, not a governance
        # control: when gate_recorder can't load, the tests in that step never
        # touch gate_recorder code, so there is nothing to stub. No-op rather
        # than failing the test on the fixture's own import.
        return

    real_run = gate_recorder.subprocess.run
    real_view = gate_recorder._gh_pr_view_json
    offline_commits = [{"messageHeadline": "fix: offline", "messageBody": ""}]  # read, no Dispatch-ID

    def view(pr_number, field, *args, **kwargs):
        # A test that hides gh from ``shutil.which`` never reaches the subprocess stub below.
        if field == "commits" and gate_recorder.shutil.which("gh") is None:
            return offline_commits
        return real_view(pr_number, field, *args, **kwargs)

    def base_lookup(argv) -> bool:
        words = list(argv)
        return "--json" in words[3:-1] and words[words.index("--json") + 1] == "baseRefName"

    def fake_run(argv, **kwargs):
        if (
            isinstance(argv, (list, tuple))
            and len(argv) >= 6
            and list(argv[:3]) == ["gh", "pr", "view"]
            and ((argv[4] == "--json" and argv[5] in ("headRefOid", "headRefName", "commits")) or base_lookup(argv))
        ):
            if argv[5] == "commits":  # read, and no Dispatch-ID: codex keeps its seat
                answer = json.dumps({"commits": offline_commits})
                return _subprocess.CompletedProcess(list(argv), 0, stdout=answer, stderr="")
            return _subprocess.CompletedProcess(list(argv), 1, stdout="", stderr="")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(gate_recorder.subprocess, "run", fake_run)
    monkeypatch.setattr(gate_recorder, "_gh_pr_view_json", view)


@pytest.fixture(autouse=True)
def _stub_adr_gate_gh_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Golfb-b6 fix-forward (leeszetel finding 1): keep pr_merge's ADR gate offline.

    ``pr_merge.main()`` runs a third gate, ``_run_adr_gate``, which delegates
    to ``merge_preflight_adr_check.check_adr_numbers_for_pr`` — a real
    ``gh api pulls/<n>/files`` + ``gh api contents/...`` network call for
    whatever PR number the test happens to drive ``main()`` with. Before this
    fixture, only ``tests/test_pr_merge_ci_gate.py`` mocked that call per-file;
    every other test that drives ``pr_merge.main()`` through the CI/review
    gates also hit this live call. In CI (no ``GH_TOKEN``) it fails
    fail-closed and turned unrelated CI/review-gate tests into a false NO-GO
    (measured: CI run 34108139082, 7 failures across three files that never
    touch the ADR gate:
    ``test_pr_merge_match_head.py``, ``test_pr_merge_outcome_exitcode.py``,
    ``test_pr_merge_review_gate.py``).

    Stubs the NETWORK CALL (``pr_merge.check_adr_numbers_for_pr``, the name
    ``_run_adr_gate`` calls into), not ``_run_adr_gate`` itself: the gate
    function's own OI-1518-recovery and base-ref logic
    (tests/test_merge_preflight_adr_check.py::TestRunAdrGateOi1518Recovery)
    still runs for real against this stub. Tests that specifically exercise
    the ADR gate's verdict (tests/test_merge_preflight_adr_check.py::
    TestPrMergeAdrGateWiring) override ``_run_adr_gate`` wholesale in the test
    body — same monkeypatch instance, later call wins.
    """
    try:
        import pr_merge
    except ImportError:
        # pr_merge (scripts/, not scripts/lib/) is only on sys.path once a
        # pr_merge test module has been collected and inserted it — see the
        # sys.path.insert calls at the top of tests/test_pr_merge_*.py. A
        # test run that never collects one of those files never imports
        # pr_merge either, so there is nothing to stub.
        return
    monkeypatch.setattr(
        pr_merge,
        "check_adr_numbers_for_pr",
        lambda *a, **k: {
            "verdict": "GO",
            "message": "Geen nieuwe ADR-bestanden in deze PR: geen ADR-nummerbotsing mogelijk",
            "colliding_number": None,
            "pr_file": None,
            "main_file": None,
        },
    )


@pytest.fixture(autouse=True)
def _stub_merge_target_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    """OI-1849: ``pr_merge.main()`` decides its merge target (project root plus
    the ``owner/name`` behind it) before any gate runs, and that decision is a
    ``gh repo view`` in the project root. Every test that drives ``main()``
    through stubbed gates would otherwise make that call for real, and in CI
    (no ``GH_TOKEN``) refuse before it reached the gate it is about.

    Stubbed at ``pr_merge.resolve_merge_target``, the name ``main()`` calls, to
    the checkout the suite runs in. Tests that exercise the resolution itself
    (tests/test_pr_merge_target_repo.py, tests/test_merge_target.py) put the real
    function back or run it against a stub ``gh`` on PATH: same function-scoped
    ``monkeypatch`` instance, later call wins.

    DR-7 round 2: ``pr_merge._git_in_target`` is refused here as well, because
    the merge-tree record that runs after a confirmed merge reads git in the
    pinned target — the suite's own checkout for every ``main()``-route test.
    That was a real ``git fetch origin`` per successful merge test (up to twice,
    a network dependency that also moved the checkout's remote-tracking refs).
    The refused runner returns a failed ``CompletedProcess`` (128, fixed stderr)
    without starting a process, so such a record books
    ``merge_tree_unavailable`` and the suite stays offline and isolated. The
    tests that drive a real throwaway repository
    (tests/test_pr_merge_merged_tree.py) put the real runner back over it.
    """
    try:
        import pr_merge
    except ImportError:
        # Same reason as the two stubs beside this one: pr_merge is only
        # importable once a pr_merge test module has put scripts/ on sys.path.
        return
    import subprocess

    from merge_target import MergeTarget

    monkeypatch.setattr(
        pr_merge,
        "resolve_merge_target",
        lambda engine_root, **_kwargs: MergeTarget(project_root=Path(engine_root), repo="vnx-test/target"),
    )

    def refused_git_in_target(args, timeout=None):
        return subprocess.CompletedProcess(
            ["git", *args], 128, stdout="",
            stderr="git is offline in the unit-test run "
                   "(tests/conftest.py::_stub_merge_target_resolution)",
        )

    monkeypatch.setattr(pr_merge, "_git_in_target", refused_git_in_target)


@pytest.fixture(autouse=True)
def _stub_branch_protection_gate_gh_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Golf B, B1: keep pr_merge's branch-protection preflight offline + a
    no-op by default for every test that doesn't specifically exercise it.

    ``pr_merge.main()`` runs a fourth gate, ``_run_branch_protection_gate``,
    whose steps read the project's ``branch_protection.yaml`` over ``gh api
    contents/...``, on main and at the PR head. Every read is stubbed to "not
    found", on every ref and path: the gate then takes its missing-file
    branch (OI-1849), a warn GO with ``reason_code: protection_file_missing``
    that checked nothing. That is NOT the production state: main carries
    ``scripts/forge/branch_protection.yaml``. It is the verdict the old
    bootstrap no-op gave, so it masks nothing a test here is about. The
    missing-file branch reads the head too (for the CI floor: a PR that
    declares ``ci_workflow`` needs ``--allow-weaken``), which here is the same
    "not found" and so leaves the verdict at GO, provided the PR data carries a
    ``headRefOid``. Every other test that drives ``pr_merge.main()`` through
    the upstream gates would otherwise also hit these live calls and, in CI
    (no ``GH_TOKEN``), fail closed the same way the ADR-gate stub above
    (``_stub_adr_gate_gh_calls``) was added to prevent.

    Stubs the two OFFLINE-BREAKING steps, not the gate function itself —
    mirrors the ADR-gate stub's own reasoning:

    - ``pr_merge._door_blob_hash_gate``, the gate's FIRST step since the B1
      fix-forward, which shells out to ``git hash-object`` plus one ``gh api
      contents/...`` read per door file. It used to sit last, behind the
      old bootstrap branch, so this fixture never had to account for it.
    - ``pr_merge.fetch_yaml_from_ref``, the contents read of the project's
      YAML on every candidate path (``.vnx/`` then ``scripts/forge/``), on
      main and at the PR head.

    Tests that specifically exercise this gate override these names (or
    ``_run_branch_protection_gate`` wholesale) in the test body — same
    monkeypatch instance, later call wins. The door-integrity check has its
    own direct coverage in tests/test_pr_merge_branch_protection.py
    (``TestDoorBlobHashGate``, ``TestDoorBlobHashCoversTheWholeDoor``), so
    defaulting it to GO here hides nothing.
    """
    try:
        import pr_merge
    except ImportError:
        return
    from forge_protection_drift import YamlFetchResult
    from optional_features import FeatureState

    # OF-3's own tests restore the real snapshot; unrelated door tests retain required CI.
    monkeypatch.setattr(pr_merge, "_door_features", lambda: {
        "ci": FeatureState("ci", True, "required", "test"),
        "branch_protection": FeatureState("branch_protection", False, "absent", "file_absent"),
    })

    monkeypatch.setattr(
        pr_merge, "_door_blob_hash_gate",
        lambda project_root: {
            "verdict": "GO", "message": "deur-integriteit: gestubd in de testsuite",
            "overridden": False, "override_reason": None,
        },
    )
    monkeypatch.setattr(
        pr_merge, "fetch_yaml_from_ref",
        lambda *a, **k: YamlFetchResult(text=None, not_found=True, error=None),
    )


@pytest.fixture(autouse=True)
def _stub_forge_check_run_post(monkeypatch: pytest.MonkeyPatch) -> None:
    """Golf B, OP-B3 fix-forward: no check-run POST leaves a unit-test run.

    ``gate_recorder.publish_forge_check_run`` fires after EVERY gate-result
    write, and since the OP-B3 fix-forward it publishes twice (the per-gate
    check and the required ``vnx-gate/review`` summary). Both end in
    ``forge_gate_publisher.publish_check_run`` → keychain → an installation
    token from ``api.github.com`` → ``POST /repos/{owner}/{repo}/check-runs``.

    Measured on this branch, over the 21 test files that drive a recorder
    write: **51** outbound TCP connections to ``140.82.121.5:443`` before the
    summary wiring and **102** after it — a live GitHub call per publication,
    from a machine whose keychain happens to hold the App key. It swallows its
    own failures (a fabricated sha earns a 422), so the suite stayed green and
    said nothing about it. Green is not the same as offline.

    Stubbed at ``forge_gate_publisher.publish_check_run``, the one choke point
    both publications share, and NOT at ``forge_check_run.publish_check_run``:
    that module's own transport tests (tests/test_forge_check_run_client.py)
    exercise the real function against a stubbed ``_api_request`` and must keep
    doing so. Returns GitHub's response shape rather than raising — a raise
    would exercise the recorder's failure handler on every gate write instead
    of its success path.

    Tests that assert on WHAT was published set their own stub in the test body
    (``tests/test_forge_gate_publisher.py::_capture_publish`` and the summary
    fixture beside it): same function-scoped ``monkeypatch`` instance, later
    call wins — the convention the three stubs above already document.
    """
    try:
        import forge_gate_publisher
    except ImportError:
        # Only importable once a test module has put scripts/lib on sys.path.
        # A run that never collects one never reaches the publisher either.
        return

    def offline_publish_check_run(
        head_sha: str, name: str, conclusion: str, summary: str, **_kwargs: object
    ) -> dict:
        return {"id": 0, "name": name, "head_sha": head_sha, "conclusion": conclusion}

    monkeypatch.setattr(
        forge_gate_publisher, "publish_check_run", offline_publish_check_run
    )


@pytest.fixture(autouse=True)
def _stub_review_risk_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """R3b: no ``git fetch`` against the forge leaves a unit-test run.

    The seat evaluation reads the risk class of the head it judges
    (``review_risk_class.merge_head_risk_class``), and that fetches the PR head
    and the PR's base branch from ``origin`` first. A test that drives ``pr_merge.main()``
    hands it the checkout the suite runs in (``_stub_merge_target_resolution``
    above), so without this stub every such test made a live fetch of a
    fixture branch. Stubbed as a refused fetch: the class is then ``high`` and
    every seat of the stack is required, the verdict every test written before
    R3b expects.

    Tests about the class itself put the real function back in the test body
    (``tests/test_r3b_risk_seats.py``, against a local ``origin``): same
    function-scoped ``monkeypatch`` instance, later call wins.
    """
    try:
        import review_risk_class
    except ImportError:
        # Only importable once a test module has put scripts/lib on sys.path.
        return

    monkeypatch.setattr(
        review_risk_class, "fetch_merge_refs",
        lambda *_a, **_k: "offline in the unit-test run (tests/conftest.py::_stub_review_risk_fetch)",
    )


@pytest.fixture(autouse=True)
def _publication_notice_is_given() -> None:
    """It is printed once per process, so without this it lands in the output of whichever test comes first."""
    import contextlib, io
    with contextlib.suppress(ImportError), contextlib.redirect_stderr(io.StringIO()):
        import publication_names
        publication_names._notice_absent()


@pytest.fixture()
def attributed_forge_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> "object":
    """Give the publisher's store -> project -> repo resolution a fixed answer.

    For the tests about WHICH CONCLUSION a record maps to: they write records
    into a bare ``tmp_path`` that belongs to no project, and the publisher now
    refuses such a store (OI-1789). The resolution itself is covered, unstubbed,
    by tests/test_forge_project_target.py. Returns the ``ForgeTarget`` it hands
    out, so a test can assert the repo that reached ``gh`` or the POST.
    """
    try:
        import forge_gate_publisher
        from forge_project_target import ForgeTarget
    except ImportError:
        return None

    checkout = tmp_path / "attributed-checkout"
    checkout.mkdir(exist_ok=True)
    target = ForgeTarget(project_id="proj-a", project_root=checkout, owner_repo="acme/proj-a")
    monkeypatch.setattr(forge_gate_publisher, "resolve_forge_target", lambda _results_dir: target)
    return target


@pytest.fixture(autouse=True)
def _fail_on_refused_launchctl():
    """Fail a test that reached the refusing launchctl shim with a mutating verb."""
    log = _LAUNCHCTL_SHIM_REFUSED_LOG
    if log is None:
        yield
        return
    before = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    yield
    after = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    new = after[len(before):]
    if new:
        argv = [line.split("\t", 1)[0] for line in new]
        pytest.fail(
            "[TEST ISOLATION GUARD] this test ran a mutating launchctl, which the "
            f"conftest shim refused: {argv}. Stub the launchd install in the test.",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _refuse_signal_to_own_process_group(monkeypatch):
    """OI-2599: raise instead of sending a signal aimed at the test's own group.

    A fake pid (99) resolved by getpgid to 0 on a Linux runner turned killpg(0, ...)
    into a signal for pytest, the step shell and the runner; this refuses that call.
    """
    real_killpg, real_kill = os.killpg, os.kill
    own = os.getpgrp()

    def _group_is_own_or_wider(pgid: int) -> bool:
        return pgid <= 1 or pgid == own

    def _killpg(pgid, sig):
        if _group_is_own_or_wider(pgid):
            raise AssertionError(f"[TEST ISOLATION GUARD] os.killpg({pgid}, {sig}) targets the test's own group or wider")
        return real_killpg(pgid, sig)

    def _kill(pid, sig):
        if pid in (0, -1) or (pid < -1 and _group_is_own_or_wider(-pid)):
            raise AssertionError(f"[TEST ISOLATION GUARD] os.kill({pid}, {sig}) targets the test's own group or wider")
        return real_kill(pid, sig)

    monkeypatch.setattr(os, "killpg", _killpg)
    monkeypatch.setattr(os, "kill", _kill)


# ---------------------------------------------------------------------------
# DB / registry fixtures  (shared with test_burnin_certification)
# ---------------------------------------------------------------------------

@pytest.fixture()
def vnx_state_dir(tmp_path: Path) -> Path:
    """Temp state directory with initialized runtime-coordination schema."""
    from runtime_coordination import init_schema

    sd = tmp_path / "state"
    sd.mkdir()
    init_schema(sd, _SCHEMAS_DIR / "runtime_coordination.sql")
    return sd


@pytest.fixture()
def vnx_registry(vnx_state_dir: Path):
    """HeadlessRunRegistry backed by a fresh in-memory-like state dir."""
    from headless_run_registry import HeadlessRunRegistry

    return HeadlessRunRegistry(vnx_state_dir)


@pytest.fixture()
def vnx_artifact_dir(tmp_path: Path) -> Path:
    d = tmp_path / "artifacts"
    d.mkdir()
    return d


@pytest.fixture()
def vnx_dispatch_dir(tmp_path: Path) -> Path:
    d = tmp_path / "dispatches"
    d.mkdir()
    return d


# ---------------------------------------------------------------------------
# Snapshot / project-layout fixtures  (shared with test_vnx_snapshot_tooling)
# ---------------------------------------------------------------------------

@pytest.fixture()
def vnx_fake_project(tmp_path: Path) -> Path:
    """Minimal project layout with .vnx-data skeleton."""
    vnx_data = tmp_path / ".vnx-data"
    state = vnx_data / "state"
    (vnx_data / "dispatches" / "active").mkdir(parents=True)
    (vnx_data / "dispatches" / "pending").mkdir(parents=True)
    state.mkdir(parents=True)
    (state / "t0_receipts.ndjson").write_text("{}\n", encoding="utf-8")
    return tmp_path


@pytest.fixture()
def vnx_snapshot_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Override ~/vnx-snapshots to a temp dir so tests don't touch home."""
    snap_dir = tmp_path / "vnx-snapshots"
    snap_dir.mkdir()
    monkeypatch.setattr("vnx_snapshot._snapshots_dir", lambda: snap_dir)
    return snap_dir


# ---------------------------------------------------------------------------
# Dispatch-bundle builder helper
# ---------------------------------------------------------------------------

def make_dispatch_bundle(
    dispatch_dir: Path,
    dispatch_id: str | None = None,
    prompt: str = "Summarize the architecture.",
    task_class: str = "research_structured",
) -> tuple[str, Path]:
    """Create a minimal dispatch bundle on disk.  Returns (dispatch_id, bundle_path)."""
    did = dispatch_id or f"fixture-dispatch-{uuid.uuid4().hex[:8]}"
    bundle_path = dispatch_dir / did
    bundle_path.mkdir(parents=True, exist_ok=True)
    (bundle_path / "bundle.json").write_text(
        json.dumps({"dispatch_id": did, "task_class": task_class}),
        encoding="utf-8",
    )
    (bundle_path / "prompt.txt").write_text(prompt, encoding="utf-8")
    return did, bundle_path


@pytest.fixture()
def make_vnx_dispatch_bundle(vnx_dispatch_dir: Path):
    """Fixture that returns a callable for creating dispatch bundles in the shared dispatch dir."""

    def _make(
        dispatch_id: str | None = None,
        prompt: str = "Summarize the architecture.",
        task_class: str = "research_structured",
    ) -> tuple[str, Path]:
        return make_dispatch_bundle(vnx_dispatch_dir, dispatch_id, prompt, task_class)

    return _make


@pytest.fixture(autouse=True)
def _restore_sys_modules():
    """Put back every ``sys.modules`` entry a test removed or replaced.

    A test that pops a module and re-imports it leaves a fresh object behind. A later test
    file that patched the collection-time object then patches a module the code under test
    no longer imports (E1: the patch missed and the write hit the real central store). Only
    removed or replaced entries return; a module first imported during the test stays.
    """
    before = dict(sys.modules)
    yield
    for name, module in before.items():
        if sys.modules.get(name) is not module:
            sys.modules[name] = module


@pytest.fixture(autouse=True)
def _operator_actor_class_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """In-process planning commands run as the operator unless a test says otherwise.

    ``vnx deliverable promote`` refuses every actor class but the operator (ADR-056),
    and the class needs a TTY that pytest and CI do not have. No agent marker and a
    TTY give ``operator``; a test that exercises another class sets its own markers
    or patches ``actor_class._stdin_isatty`` after this fixture (the later call wins).
    """
    for marker in (
        "CLAUDE_ROLE", "VNX_TERMINAL", "VNX_TERMINAL_ID", "VNX_DISPATCH_ID",
        "VNX_CURRENT_DISPATCH_ID", "VNX_PROCESS_OWNER",
    ):
        monkeypatch.delenv(marker, raising=False)
    lib_dir = str(Path(__file__).resolve().parent.parent / "scripts" / "lib")
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import actor_class

    # Patch the probe, not the stream: derive() resolves _stdin_isatty at call time,
    # and sys.stdin stays what pytest provides for every other code path.
    monkeypatch.setattr(actor_class, "_stdin_isatty", lambda: True)


@pytest.fixture()
def approve_learning_persist(monkeypatch: pytest.MonkeyPatch):
    """Write an unused learning-loop approval record and select it (ADR-068 besluit 18), the way
    ``_write_record`` in test_qi_learning_approval.py does until ``write_record`` lands. Without an id
    it approves the empty change set: a persist-mode loop whose bridge step writes no rows. Returns the path."""
    import qi_learning_approval as qla
    from atomic_io import slot_lock

    def _approve(state_dir, proposal_id=None):
        proposal_id = proposal_id or qla.preview([])["proposal_id"]
        path = qla.record_path(Path(state_dir), proposal_id)
        record = {"proposal_id": proposal_id, "changes_sha256": proposal_id[6:], "approved_by": "operator",
                  "approved_at": "2026-11-10T08:00:00+00:00", "reason": "test approval", "consumed_at": None}
        with slot_lock(path):
            path.write_text(json.dumps(record), encoding="utf-8")
        monkeypatch.setenv(qla.APPROVED_ENV, proposal_id)
        return path

    return _approve


@pytest.fixture(autouse=True)
def _codex_review_scratch_in_tmp(request, tmp_path_factory, monkeypatch):  # ADR-104: not in the real home
    parent = tmp_path_factory.mktemp("review-scratch")
    if request.path.name != "test_env_reads_n1a_constants.py":  # that file asserts the real default path
        import content_class  # the machine's own boundary file reads as absent; a test's own HOME still counts
        real = content_class.default_boundary_path
        machine = real()
        monkeypatch.setattr(content_class, "default_boundary_path",
                            lambda: parent / "no-boundary.json" if real() == machine else real())
    for name in ("codex_review_argv", "gate_runner"):
        module = sys.modules.get(name)
        if module is not None and hasattr(module, "default_scratch_parent"):
            monkeypatch.setattr(module, "default_scratch_parent", lambda project_id, _p=parent: _p)
    monkeypatch.setattr("review_read_deny.shared_temp_folder", lambda: (parent / "shared-temp",))  # tmp_path can be in the real one
    if request.path.name not in ("test_codex_seat_connectors.py", "test_codex_builder_argv.py"):  # they have their own codex; CI has none
        import codex_review_argv
        monkeypatch.setattr(codex_review_argv, "_mcp_servers", lambda argv, cwd, env: {})


@pytest.fixture(autouse=True)
def _lane_inputs_off(request):
    """S9a: a mocked worktree has no remote to fetch the base from; test_lane_inputs runs the real step.

    Never imports lane_inputs (Profile C has no jsonschema). The envelope imports it inside the
    call, so while it is not loaded yet a stand-in takes its place for this one test.

    The patch is private on purpose, not the test's ``monkeypatch``: a test that calls
    ``monkeypatch.undo()`` would remove the stand-in mid-test, and ``_restore_sys_modules``,
    whose snapshot holds it, would put it back for good (S9i).
    """
    if request.path.name == "test_lane_inputs.py":
        yield
        return
    with pytest.MonkeyPatch.context() as private:
        module = sys.modules.get("lane_inputs")
        if module is None:
            module = types.ModuleType("lane_inputs")
            module.LaneInputsRefused = type("LaneInputsRefused", (Exception,), {})
            private.setitem(sys.modules, "lane_inputs", module)
        private.setattr(module, "bring_inputs", lambda **_: None, raising=False)
        yield


@pytest.fixture
def git_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """For tests whose folders and refs are made up: the git readiness check (F9) answers OK."""
    from vnx_cli import git_readiness

    monkeypatch.setattr(git_readiness, "check_git", lambda folder, *_a, **_k:
                        git_readiness.GitReadiness(git_readiness.OK, str(folder)))
