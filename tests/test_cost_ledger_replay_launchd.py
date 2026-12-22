"""tests/test_cost_ledger_replay_launchd.py — the launchd host of the cost ledger's spool replay (C1, ADR-043 §6).

Track ``tmux-laag-opruimen``, C1. The acceptance of the row, one class each:

1. a synthetic spool entry in a throwaway store is replayed into
   ``provider_costs.ndjson`` by the job and ``vnx costs`` reads it;
2. an interrupted replay (killed by the job's hard timeout, or killed after
   its append and before its spool file went) resumes without a double booking;
3. a failing replay shows in the ``cost-ledger`` beacon, never silent (OI-3135).

Plus the template and its install path: one job per project through the
pinned launcher, installed by ``reload_plist.sh`` into a file per project.

The job is the real ``scripts/cost_ledger_replay_job.py`` started the way the
pinned launcher execs it (the interpreter and the script, the store resolved
from the environment), and the replay it starts is the real
``scripts/cost_ledger_replay.py``. A hang is a real child holding the real lock
file. ``launchctl`` is a recording stub that never touches launchd.
"""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_LIB = REPO_ROOT / "scripts" / "lib"
for _path in (str(REPO_ROOT), str(_LIB), str(REPO_ROOT / "scripts"), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import cost_ledger
from launchd_test_support import recording_launchctl, register_engine

JOB = REPO_ROOT / "scripts" / "cost_ledger_replay_job.py"
FAMILY = "com.vnx.cost-ledger-replay"
TEMPLATE = REPO_ROOT / "scripts" / "launchd" / f"{FAMILY}.plist"
RELOAD = REPO_ROOT / "scripts" / "launchd" / "reload_plist.sh"
PROJECT = "vnx-dev"
RUN_A1 = f"{PROJECT}:dispatch:20261203-c1-replay:1"
_ZERO = {"input_uncached": 0, "cache_hit": 0, "cache_write_5m": 0, "cache_write_1h": 0, "output": 0}
# A hanging replay is killed after this many seconds in the tests (the job allows 1 to 20).
TEST_TIMEOUT_SECONDS = 2
# What the job may take beyond the replay's timeout: starting python twice and the kill.
JOB_MARGIN_SECONDS = 4.0


def _record(**overrides) -> dict:
    fields = dict(
        run_id=RUN_A1, project_id=PROJECT, role="builder", provider="deepseek-harness", model="deepseek-v4-pro",
        occurred_from="2026-12-03T07:00:00Z", occurred_to="2026-12-03T07:30:00Z",
        tokens={**_ZERO, "input_uncached": 1000, "output": 200}, usage_completeness="complete",
        billing="metered", cost_usd=0.5, cost_source="provider_reported",
    )
    fields.update(overrides)
    return cost_ledger.build_record(cost_ledger.RunCost(**fields))


@pytest.fixture
def store(tmp_path: Path) -> Path:
    path = tmp_path / "store"
    (path / "state").mkdir(parents=True)
    return path


def _ledger(store: Path) -> Path:
    return store / "events" / "provider_costs.ndjson"


def _spool(store: Path, record: dict) -> Path:
    """A spool file holding ``record``, as the writer leaves it after its ledger write failed."""
    path = cost_ledger.spool_file_for(store / "events" / "provider_costs.spool", record["run_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([record], separators=(",", ":")), encoding="utf-8")
    return path


def _lines(store: Path) -> list:
    ledger = _ledger(store)
    if not ledger.is_file():
        return []
    return [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]


def _beacon(store: Path) -> dict:
    return json.loads((store / "health" / "cost-ledger.json").read_text(encoding="utf-8"))


def _env(store: Path, **extra: str) -> dict:
    env = dict(os.environ, VNX_DATA_DIR=str(store), VNX_DATA_DIR_EXPLICIT="1", VNX_STATE_DIR=str(store / "state"))
    env.update(extra)
    return env


def _job(store: Path, *args: str, **extra: str) -> subprocess.CompletedProcess:
    """The job as the pinned launcher execs it: the interpreter, the script, the store from the environment."""
    return subprocess.run([sys.executable, str(JOB), *args], env=_env(store, **extra),
                          capture_output=True, text=True, timeout=120, cwd=REPO_ROOT)


# Holds the lock file exclusively until killed; argv: the lock path, the marker to write once held.
_LOCK_HOLDER = textwrap.dedent("""
    import fcntl, os, sys, time
    fd = os.open(sys.argv[1], os.O_RDONLY | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    open(sys.argv[2], "w").write("1")
    time.sleep(120)
""")


@pytest.fixture
def hold_the_lock_file(tmp_path):
    """``hold(store)`` starts a child holding ``provider_costs.lock`` and returns it once it holds it."""
    holders: list = []

    def hold(store: Path) -> subprocess.Popen:
        marker = tmp_path / f"holds-{len(holders)}"
        lock = store / "events" / "provider_costs.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        child = subprocess.Popen([sys.executable, "-c", _LOCK_HOLDER, str(lock), str(marker)],
                                 stderr=subprocess.DEVNULL)
        holders.append(child)
        deadline = time.monotonic() + 30
        while not marker.exists():
            assert child.poll() is None, "the holder died before it took the lock file"
            assert time.monotonic() < deadline, "the holder never took the lock file"
            time.sleep(0.01)
        return child

    yield hold
    for child in holders:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=30)


def _hanging_job(store: Path, hold_the_lock_file) -> subprocess.CompletedProcess:
    """The job on a replay that waits on a held lock longer than the job's hard timeout."""
    holder = hold_the_lock_file(store)
    try:
        return _job(store, VNX_COST_LEDGER_TICK_TIMEOUT_SEC=str(TEST_TIMEOUT_SECONDS),
                    VNX_COST_LEDGER_LOCK_WAIT_SEC="60", VNX_COST_LEDGER_REPLAY_BUDGET_SEC="60")
    finally:
        holder.kill()
        holder.wait(timeout=30)


# ---------------------------------------------------------------------------
# The template and its install path
# ---------------------------------------------------------------------------


class TestTheTemplate:
    def test_one_job_per_project_through_the_pinned_launcher(self):
        data = plistlib.loads(TEMPLATE.read_bytes())

        assert data["Label"] == f"{FAMILY}.${{VNX_PROJECT_ID}}"
        assert data["ProgramArguments"] == [
            "/bin/bash", "${VNX_HOME}/scripts/launchd/vnx_pinned_launcher.sh", "${VNX_PROJECT_ID}",
            "scripts/cost_ledger_replay_job.py",
        ]
        assert (REPO_ROOT / data["ProgramArguments"][-1]).is_file()
        assert data["RunAtLoad"] is True
        assert 60 <= data["StartInterval"] <= 300
        assert data["EnvironmentVariables"]["VNX_PROJECT_ID"] == "${VNX_PROJECT_ID}"
        assert "${VNX_PROJECT_ID}" in data["StandardErrorPath"]

    def test_reload_plist_installs_one_file_per_project(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        (home / "Library" / "LaunchAgents").mkdir(parents=True)
        engine = register_engine(home, tmp_path / "engine", "engine")
        (engine / "scripts").symlink_to(REPO_ROOT / "scripts", target_is_directory=True)
        log = recording_launchctl(tmp_path / "bin", monkeypatch)
        env = {
            "HOME": str(home), "PATH": os.environ["PATH"], "VNX_HOME": str(engine),
            "VNX_LAUNCHD_GUARD_TEMP_ROOTS": os.environ["VNX_LAUNCHD_GUARD_TEMP_ROOTS"],
            "VNX_TEST_LAUNCHCTL_SHIM": os.environ["VNX_TEST_LAUNCHCTL_SHIM"],
        }

        for project in ("alpha", "beta"):
            done = subprocess.run(["bash", str(RELOAD), FAMILY, project], capture_output=True, text=True,
                                  env=env, timeout=60)
            assert done.returncode == 0, done.stdout + done.stderr

        for project in ("alpha", "beta"):
            installed = home / "Library" / "LaunchAgents" / f"{FAMILY}.{project}.plist"
            text = installed.read_text(encoding="utf-8")
            assert "${" not in text
            data = plistlib.loads(installed.read_bytes())
            assert data["Label"] == f"{FAMILY}.{project}"
            assert data["ProgramArguments"][1:] == [
                f"{engine}/scripts/launchd/vnx_pinned_launcher.sh", project, "scripts/cost_ledger_replay_job.py",
            ]
            assert data["EnvironmentVariables"]["VNX_PROJECT_ID"] == project
        assert sum(1 for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("bootstrap")) == 2


# ---------------------------------------------------------------------------
# Acceptance 1: a spooled run lands in the ledger and vnx costs reads it
# ---------------------------------------------------------------------------


class TestTheJobReplays:
    def test_a_spooled_run_lands_in_the_ledger_and_vnx_costs_reads_it(self, store):
        record = _record()
        spooled = _spool(store, record)

        done = _job(store)

        assert done.returncode == 0, done.stderr
        assert "1 spool files replayed" in done.stdout
        assert _lines(store) == [record] and not spooled.exists()
        report = subprocess.run([sys.executable, "-m", "vnx_cli.main", "costs", "report", "--json", "--by", "model"],
                                env=_env(store, PYTHONPATH=f"{REPO_ROOT}{os.pathsep}{_LIB}"),
                                capture_output=True, text=True, timeout=120, cwd=REPO_ROOT)
        assert report.returncode == 0, report.stderr
        read = json.loads(report.stdout.strip().splitlines()[-1])
        assert read["ledger"] == str(_ledger(store))
        assert read["totals"]["runs"] == 1 and read["totals"]["cost_usd"] == pytest.approx(0.5)
        assert [group["group"] for group in read["groups"]] == ["deepseek-v4-pro"]
        assert read["spool_pending"] == 0

    def test_with_an_empty_spool_the_job_writes_nothing(self, store):
        before = sorted(str(path) for path in store.rglob("*"))

        done = _job(store)

        assert done.returncode == 0, done.stderr
        assert sorted(str(path) for path in store.rglob("*")) == before

    @pytest.mark.parametrize("value, limit", [
        (None, 20), ("20", 20), ("5", 5), ("1", 1), ("60", 20), ("0", 20), ("-3", 20), ("abc", 20), ("", 20),
    ])
    def test_the_hard_timeout_is_20_seconds_and_can_only_be_lowered(self, value, limit):
        import cost_ledger_replay_job

        environ = {} if value is None else {"VNX_COST_LEDGER_TICK_TIMEOUT_SEC": value}
        assert cost_ledger_replay_job.hard_timeout(environ) == limit

    def test_an_argument_is_a_usage_error_and_replays_nothing(self, store):
        spooled = _spool(store, _record())

        done = _job(store, "--json")

        assert done.returncode == 2 and "takes no arguments" in done.stderr
        assert spooled.exists() and _lines(store) == []


# ---------------------------------------------------------------------------
# Acceptance 2: an interrupted replay resumes without a double booking
# ---------------------------------------------------------------------------


class TestAnInterruptedReplayResumes:
    def test_a_replay_killed_by_the_hard_timeout_is_finished_by_the_next_start(self, store, hold_the_lock_file):
        record = _record()
        spooled = _spool(store, record)

        started = time.monotonic()
        killed = _hanging_job(store, hold_the_lock_file)
        waited = time.monotonic() - started

        assert killed.returncode == 137, killed.stderr
        assert waited < TEST_TIMEOUT_SECONDS + JOB_MARGIN_SECONDS, f"the job took {waited:.1f}s"
        assert spooled.exists() and _lines(store) == []

        resumed = _job(store)

        assert resumed.returncode == 0, resumed.stderr
        assert _lines(store) == [record] and not spooled.exists()

    def test_a_replay_killed_after_its_append_books_the_run_once(self, store):
        """The state a kill between the ledger append and the spool file's removal leaves: line and file both there."""
        record = _record()
        spooled = _spool(store, record)
        kept = spooled.read_bytes()
        assert _job(store).returncode == 0
        spooled.write_bytes(kept)

        resumed = _job(store)

        assert resumed.returncode == 0, resumed.stderr
        assert "1 already landed" in resumed.stdout
        assert _lines(store) == [record] and not spooled.exists()


# ---------------------------------------------------------------------------
# Acceptance 3: a failing replay shows in the beacon (OI-3135)
# ---------------------------------------------------------------------------


class TestAFailingReplayShowsInTheBeacon:
    def test_a_killed_replay_writes_a_fail_beacon(self, store, hold_the_lock_file):
        _spool(store, _record())

        killed = _hanging_job(store, hold_the_lock_file)

        assert killed.returncode == 137
        beacon = _beacon(store)
        assert beacon["status"] == "fail"
        assert beacon["details"]["state"] == "failed" and beacon["details"]["exit_code"] == 137
        assert f"killed after its hard timeout of {TEST_TIMEOUT_SECONDS}s" in beacon["details"]["reason"]
        assert "killed after its hard timeout" in killed.stderr

    @pytest.mark.skipif(os.geteuid() == 0, reason="root lists a directory without read permission")
    def test_an_unreadable_spool_writes_a_fail_beacon_with_exit_1(self, store):
        spool_dir = store / "events" / "provider_costs.spool"
        spool_dir.mkdir(parents=True)
        spool_dir.chmod(0)
        try:
            failed = _job(store)
        finally:
            spool_dir.chmod(0o755)

        assert failed.returncode == 1, failed.stderr
        beacon = _beacon(store)
        assert beacon["status"] == "fail" and beacon["details"]["exit_code"] == 1
        assert "exited 1" in beacon["details"]["reason"] and "spool_unreadable" in beacon["details"]["reason"]

    def test_a_crashing_replay_writes_a_fail_beacon(self, store, tmp_path):
        """A replay that dies on a traceback writes no beacon itself; the job does."""
        shim = tmp_path / "shim"
        shim.mkdir()
        (shim / "sitecustomize.py").write_text(
            "import cost_ledger\n"
            "def _boom(*args, **kwargs):\n"
            "    raise RuntimeError('replay crashed in the test')\n"
            "cost_ledger.replay_spool = _boom\n", encoding="utf-8")
        _spool(store, _record())

        crashed = _job(store, PYTHONPATH=f"{shim}{os.pathsep}{_LIB}")

        assert crashed.returncode == 1, crashed.stderr
        beacon = _beacon(store)
        assert beacon["status"] == "fail" and beacon["details"]["exit_code"] == 1
        assert "replay crashed in the test" in beacon["details"]["reason"]

    def test_a_busy_lock_writes_a_stale_beacon_with_exit_3(self, store, hold_the_lock_file):
        _spool(store, _record())
        holder = hold_the_lock_file(store)
        try:
            busy = _job(store, VNX_COST_LEDGER_LOCK_WAIT_SEC="0.2")
        finally:
            holder.kill()
            holder.wait(timeout=30)

        assert busy.returncode == 3, busy.stderr
        beacon = _beacon(store)
        assert beacon["status"] == "stale"
        assert beacon["details"]["state"] == "degraded" and beacon["details"]["exit_code"] == 3
        assert "lock busy" in beacon["details"]["reason"]

    def test_the_next_successful_replay_clears_the_failure(self, store, hold_the_lock_file):
        record = _record()
        _spool(store, record)
        assert _hanging_job(store, hold_the_lock_file).returncode == 137
        assert _beacon(store)["status"] == "fail"

        done = _job(store)

        assert done.returncode == 0, done.stderr
        assert _beacon(store)["status"] == "ok" and _beacon(store)["details"]["state"] == "ok"
        assert _lines(store) == [record]

    def test_a_beacon_that_cannot_be_written_is_on_stderr_and_the_exit_stays(self, store, hold_the_lock_file):
        _spool(store, _record())
        (store / "health").write_text("not a directory", encoding="utf-8")

        killed = _hanging_job(store, hold_the_lock_file)

        assert killed.returncode == 137
        assert "the cost-ledger beacon could not be written" in killed.stderr

    @pytest.mark.parametrize("error", [OSError("no home"), ValueError("project_id must match")])
    def test_a_store_that_cannot_be_resolved_exits_1_on_stderr(self, monkeypatch, capsys, error):
        """No store, so no beacon: the failure is the exit code launchctl shows and the line on stderr."""
        import cost_ledger_replay
        import cost_ledger_replay_job

        def unresolvable():
            raise error

        monkeypatch.setattr(cost_ledger_replay, "_ledger_path", unresolvable)
        monkeypatch.setattr(cost_ledger_replay_job, "run_replay", lambda limit: pytest.fail("no replay without a store"))

        assert cost_ledger_replay_job.main([]) == 1
        assert f"the store cannot be resolved, no replay and no beacon: {error}" in capsys.readouterr().err
