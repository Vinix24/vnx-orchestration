"""tests/test_cost_ledger_tick.py — the beacon after a spool replay and the known files (K2a-3c).

Track ``kosten-per-model-in-het-grootboek``, plan ``k2a3-spool-een-lock.md``
§ Acceptatie item 13, ADR-043 §6:

13. the ``cost-ledger`` beacon is degraded while the spool is not empty or not
    readable, ok after.

Plus the cost ledger's own files as known files in both ``vnx doctor``
entrances and the footprint probe. The dispatcher tick this file is named after
is gone; item 12 (timeout, failure, empty spool) is tested on the replay's host
in ``tests/test_cost_ledger_replay_launchd.py``.

The replay is the real ``scripts/cost_ledger_replay.py``, and a held lock is a
real child process holding the real lock file.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_LIB = REPO_ROOT / "scripts" / "lib"
_SCRIPT = REPO_ROOT / "scripts" / "cost_ledger_replay.py"
for _path in (str(REPO_ROOT), str(_LIB), str(REPO_ROOT / "scripts")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import cost_ledger

PROJECT = "vnx-dev"
RUN_A1 = f"{PROJECT}:dispatch:20261021-kp-tick:1"
_ZERO = {"input_uncached": 0, "cache_hit": 0, "cache_write_5m": 0, "cache_write_1h": 0, "output": 0}
# What a replay may take beyond the wait it is given: starting python and reading the spool.
TICK_MARGIN_SECONDS = 3.0


def _record(**overrides) -> dict:
    fields = dict(
        run_id=RUN_A1, project_id=PROJECT, role="builder", provider="deepseek-harness", model="deepseek-v4-pro",
        occurred_from="2026-10-21T07:00:00Z", occurred_to="2026-10-21T07:30:00Z",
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


def _spool_dir(store: Path) -> Path:
    return store / "events" / "provider_costs.spool"


def _spool(store: Path, record: dict) -> Path:
    """A spool file holding ``record``, as the writer leaves it after its ledger failed."""
    path = cost_ledger.spool_file_for(_spool_dir(store), record["run_id"])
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


def _tree(root: Path) -> dict:
    """Every path under ``root`` with its bytes, a directory as ``None``."""
    return {str(path.relative_to(root)): (None if path.is_dir() else path.read_bytes())
            for path in sorted(root.rglob("*"))}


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
    """``hold(store)`` starts a child holding ``provider_costs.lock``, or ``lock``, and returns it once it holds it."""
    holders: list = []

    def hold(store: Path, lock: Path = None) -> subprocess.Popen:
        marker = tmp_path / f"holds-{len(holders)}"
        lock = lock or store / "events" / "provider_costs.lock"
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


# ---------------------------------------------------------------------------
# Item 13: the beacon
# ---------------------------------------------------------------------------


def _replay_env(store: Path, **extra: str) -> dict:
    return dict(os.environ, VNX_DATA_DIR=str(store), VNX_DATA_DIR_EXPLICIT="1", VNX_STATE_DIR=str(store / "state"),
                **extra)


def _replay_cli(store: Path, **extra: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(_SCRIPT), "--json"], env=_replay_env(store, **extra),
                          capture_output=True, text=True, timeout=60)


def _start_replay_cli(store: Path, **extra: str) -> subprocess.Popen:
    """``vnx costs replay --json`` as a person runs it by hand: no watchdog around it."""
    return subprocess.Popen([sys.executable, str(_SCRIPT), "--json"], env=_replay_env(store, **extra),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


# The lock wait of the round-1 reproduction of #2159 (codex): 0.1 seconds.
LOCK_WAIT_SECONDS = 0.1
# What one call may take beyond its lock wait: reading the spool, one poll step of a lock and the warning.
CALL_MARGIN_SECONDS = 0.5
# Calls report_spool_health once; prints what it returned and how long the call itself took (the imports come
# first). argv: scripts/lib, the ledger.
_REPORTER = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, sys.argv[1])
    from pathlib import Path
    import cost_ledger, effectiveness_probe, health_beacon
    started = time.monotonic()
    state = cost_ledger.report_spool_health(Path(sys.argv[2]))
    print(state, round(time.monotonic() - started, 3))
""")


def _beacon_lock(store: Path) -> Path:
    return store / "health" / "cost-ledger.json.lock"


def _ended_within(child: subprocess.Popen, seconds: float) -> bool:
    """True when ``child`` exits within ``seconds``; a child still running then is left running."""
    deadline = time.monotonic() + seconds
    while child.poll() is None:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


def _finish(child: subprocess.Popen) -> tuple:
    """``(stdout, stderr)`` of ``child``; one that still runs is killed first."""
    if child.poll() is None:
        child.kill()
    return child.communicate(timeout=30)


def _a_writer_takes_the_lock_file(store: Path) -> bool:
    """A cost writer's exclusive hold of ``provider_costs.lock``, tried once with ``LOCK_NB``."""
    fd = os.open(store / "events" / "provider_costs.lock", os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
    return True


def _an_ok_beacon(store: Path, age_seconds: float) -> bytes:
    """The ok beacon an empty spool leaves, as written ``age_seconds`` ago; returns its bytes on disk."""
    from health_beacon import HealthBeacon

    HealthBeacon(store, "cost-ledger", expected_interval_seconds=None).heartbeat_strict(status="ok", details={
        "state": "ok", "spool_files": 0, "spool_pending": 0, "spool_unreadable": False,
        "spool_quarantined": 0, "spool_conflicts": 0,
    })
    path = store / "health" / "cost-ledger.json"
    beacon = json.loads(path.read_text(encoding="utf-8"))
    beacon["last_run_ts"] = int(time.time() - age_seconds)
    beacon["last_run_iso"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(beacon["last_run_ts"]))
    path.write_text(json.dumps(beacon, indent=2, sort_keys=True), encoding="utf-8")
    return path.read_bytes()


def _health(store: Path) -> str:
    """The cost-ledger beacon as ``health_beacon.all_beacons`` reads it, for sessionstart.sh and health_check.py."""
    import health_beacon

    return health_beacon.all_beacons(store)["cost-ledger"]["health"]


class TestTheBeacon:
    def test_degraded_while_a_file_waits_and_ok_once_the_spool_is_empty(self, store):
        """Acceptance 13: the batch bound leaves a file and the beacon degraded; the next replay empties it: ok."""
        _spool(store, _record())
        _spool(store, _record(run_id=f"{PROJECT}:dispatch:20261021-kp-tick:2"))

        bounded = _replay_cli(store, VNX_COST_LEDGER_REPLAY_BATCH="1")

        assert bounded.returncode == 0 and json.loads(bounded.stdout)["files_remaining"] == 1, bounded.stderr
        beacon = _beacon(store)
        assert (beacon["component"], beacon["status"], beacon["expected_interval_seconds"]) == (
            "cost-ledger", "stale", None)
        assert beacon["details"] == {
            "state": "degraded", "spool_files": 1, "spool_pending": 1, "spool_unreadable": False,
            "spool_quarantined": 0, "spool_conflicts": 0, "reason": beacon["details"]["reason"],
        }
        assert "holds 1 file (1 run waiting" in beacon["details"]["reason"]

        done = _replay_cli(store)

        assert done.returncode == 0, done.stderr
        assert not list(_spool_dir(store).glob("*.json")) and len(_lines(store)) == 2
        beacon = _beacon(store)
        assert beacon["status"] == "ok"
        assert beacon["details"] == {
            "state": "ok", "spool_files": 0, "spool_pending": 0, "spool_unreadable": False,
            "spool_quarantined": 0, "spool_conflicts": 0,
        }

    def test_a_held_lock_file_never_makes_the_beacon_hang(self, store, hold_the_lock_file):
        """The replay is lock_busy within its wait, and the beacon's shared lock is bounded by the same wait."""
        spooled = _spool(store, _record())
        hold_the_lock_file(store)

        started = time.monotonic()
        busy = _replay_cli(store, VNX_COST_LEDGER_LOCK_WAIT_SEC="0.3")
        waited = time.monotonic() - started

        assert busy.returncode == 3, busy.stderr
        assert waited < 0.3 * 2 + TICK_MARGIN_SECONDS, f"it took {waited:.1f}s"
        assert "the cost-ledger beacon was not written this time" in busy.stderr
        assert spooled.exists() and not (store / "health" / "cost-ledger.json").exists()

    @pytest.mark.skipif(os.geteuid() == 0, reason="root lists a directory without read permission")
    def test_degraded_while_the_spool_cannot_be_read(self, store):
        _spool(store, _record())
        _spool_dir(store).chmod(0)
        try:
            refused = _replay_cli(store)
        finally:
            _spool_dir(store).chmod(0o755)

        assert refused.returncode == 1, refused.stderr
        assert (_beacon(store)["status"], _beacon(store)["details"]["spool_unreadable"]) == ("stale", True)
        assert _beacon(store)["details"]["state"] == "degraded"

        assert _replay_cli(store).returncode == 0
        assert _beacon(store)["details"]["state"] == "ok"

    def test_degraded_while_a_file_is_in_quarantine_and_ok_once_a_person_removed_it(self, store):
        corrupt = cost_ledger.spool_file_for(_spool_dir(store), RUN_A1)
        corrupt.parent.mkdir(parents=True)
        corrupt.write_text("not json", encoding="utf-8")

        for _call in range(2):
            assert _replay_cli(store).returncode == 0
            details = _beacon(store)["details"]
            assert (details["state"], details["spool_quarantined"], details["spool_files"]) == ("degraded", 1, 0)

        (_spool_dir(store) / "quarantine" / corrupt.name).unlink()
        assert _replay_cli(store).returncode == 0
        assert _beacon(store)["details"]["state"] == "ok"

    def test_an_empty_spool_and_an_ok_beacon_write_nothing(self, store):
        """Event-driven: no beacon is owed while nothing happens, and an ok one is left as it is."""
        assert cost_ledger.report_spool_health(_ledger(store)) is None
        assert not (store / "health").exists() and not (store / "events").exists()
        _spool(store, _record())
        assert _replay_cli(store).returncode == 0
        assert not (store / "health" / "cost-ledger.json").exists(), "drained in one call: nothing to report"

        before = _an_ok_beacon(store, age_seconds=0)
        assert cost_ledger.report_spool_health(_ledger(store)) is None
        assert (store / "health" / "cost-ledger.json").read_bytes() == before

    @pytest.mark.parametrize("on_disk", ['{"status": "stale"}', "not json", '{"status": "ok"}'])
    def test_a_beacon_that_is_not_ok_is_set_to_ok_on_an_empty_spool(self, store, on_disk):
        """An ``ok`` without ``last_run_ts`` is no ok beacon either: the reader calls it corrupt."""
        (store / "health").mkdir()
        (store / "health" / "cost-ledger.json").write_text(on_disk, encoding="utf-8")

        assert cost_ledger.report_spool_health(_ledger(store)) == "ok"

        assert (_beacon(store)["status"], _beacon(store)["details"]["state"]) == ("ok", "ok")

    def test_a_beacon_that_cannot_be_written_is_logged_and_keeps_the_exit_code(self, store):
        _spool(store, _record())
        _spool(store, _record(run_id=f"{PROJECT}:dispatch:20261021-kp-tick:2"))
        (store / "health").write_text("a file where the health directory goes", encoding="utf-8")

        bounded = _replay_cli(store, VNX_COST_LEDGER_REPLAY_BATCH="1")

        assert bounded.returncode == 0, bounded.stderr
        assert "the cost-ledger beacon could not be written" in bounded.stderr
        assert json.loads(bounded.stdout)["stopped"] == "batch"

    def test_the_beacon_is_written_under_the_shared_lock_file(self, store, hold_the_lock_file):
        """It counts and writes in one scope under LOCK_SH: a writer holding the lock file keeps it waiting."""
        _spool(store, _record())
        holder = hold_the_lock_file(store)
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import cost_ledger; "
             "from pathlib import Path; print(cost_ledger.report_spool_health(Path(sys.argv[2])))",
             str(_LIB), str(_ledger(store))], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ, VNX_COST_LEDGER_LOCK_WAIT_SEC="20"))
        time.sleep(1.0)
        assert child.poll() is None, "it wrote the beacon while an exclusive holder had the lock file"
        assert not (store / "health" / "cost-ledger.json").exists()
        holder.kill()
        holder.wait(timeout=30)
        out, err = child.communicate(timeout=30)
        assert child.returncode == 0, err
        assert out.strip() == "degraded" and _beacon(store)["details"]["spool_pending"] == 1

    def test_a_held_beacon_lock_is_waited_on_for_the_lock_wait_only(self, store, hold_the_lock_file):
        """codex, #2159 round 1: a holder of cost-ledger.json.lock kept the call, and with it the lock file shared.

        After one second the call still waited and no cost writer could take
        the lock file. Now the beacon's lock ends at the call's own deadline:
        the call returns within its lock wait plus a small margin, nothing is
        written, and a cost writer takes the lock file right after.
        """
        _spool(store, _record())
        hold_the_lock_file(store, _beacon_lock(store))
        reporter = subprocess.Popen(
            [sys.executable, "-c", _REPORTER, str(_LIB), str(_ledger(store))], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, env=dict(os.environ, VNX_COST_LEDGER_LOCK_WAIT_SEC=str(LOCK_WAIT_SECONDS)))
        try:
            ended = _ended_within(reporter, LOCK_WAIT_SECONDS + TICK_MARGIN_SECONDS)
            writer = _a_writer_takes_the_lock_file(store)
        finally:
            out, err = _finish(reporter)

        assert (ended, writer) == (True, True), "the call still waits on the beacon lock and holds the lock file shared"
        state, took = out.split()
        assert state == "None" and float(took) < LOCK_WAIT_SECONDS + CALL_MARGIN_SECONDS, out
        assert "the cost-ledger beacon was not written this time" in err and "cost-ledger.json.lock" in err, err
        assert not (store / "health" / "cost-ledger.json").exists()

    def test_vnx_costs_replay_by_hand_keeps_its_result_and_exit_code_when_the_beacon_lock_is_held(
        self, store, hold_the_lock_file,
    ):
        """No watchdog bounds a replay a person starts; the beacon is skipped, the replay's result and exit code stay."""
        _spool(store, _record())
        _spool(store, _record(run_id=f"{PROJECT}:dispatch:20261021-kp-tick:2"))
        hold_the_lock_file(store, _beacon_lock(store))
        replay = _start_replay_cli(
            store, VNX_COST_LEDGER_REPLAY_BATCH="1", VNX_COST_LEDGER_LOCK_WAIT_SEC=str(LOCK_WAIT_SECONDS))
        try:
            ended = _ended_within(replay, LOCK_WAIT_SECONDS + TICK_MARGIN_SECONDS)
        finally:
            out, err = _finish(replay)

        assert ended, "vnx costs replay still waits on the beacon lock after its lock wait ran out"
        assert replay.returncode == 0, err
        result = json.loads(out)
        assert (result["files_replayed"], result["files_remaining"], result["stopped"]) == (1, 1, "batch")
        assert "the cost-ledger beacon was not written this time" in err, err
        assert len(_lines(store)) == 1 and not (store / "health" / "cost-ledger.json").exists()


class TestTheBeaconStaysFresh:
    """Both seats, #2159 round 1: an event-driven ok beacon aged to ``unknown`` on day 8 while the ledger was healthy.

    ``health_beacon.all_beacons`` calls an event-driven beacon older than 7
    days ``unknown``, ``hooks/sessionstart.sh`` lists it under NOT ok and
    ``health_check.py`` exits 1. An ok beacon older than a day is written
    again on an empty spool, so only a replay that stopped running ages it out.
    """

    def test_an_ok_beacon_of_8_days_is_written_again_on_an_empty_spool_and_reads_healthy(self, store):
        _an_ok_beacon(store, age_seconds=8 * 86400)
        assert _health(store) == "unknown"

        assert cost_ledger.report_spool_health(_ledger(store)) == "ok"

        beacon = _beacon(store)
        assert time.time() - beacon["last_run_ts"] < 60 and beacon["details"]["state"] == "ok"
        assert _health(store) == "ok"

    def test_a_replay_keeps_an_ok_beacon_of_25_hours_fresh(self, store):
        """A replay on an empty spool writes the ok beacon again once it is past a day."""
        (store / "events").mkdir()
        _an_ok_beacon(store, age_seconds=25 * 3600)

        done = _replay_cli(store)

        assert done.returncode == 0, done.stderr
        assert time.time() - _beacon(store)["last_run_ts"] < 60
        assert _health(store) == "ok"

    def test_an_ok_beacon_of_1_hour_is_left_as_it_is(self, store):
        """Fresh enough: nothing is written and no lock is taken, the store's events directory not even created."""
        before = _an_ok_beacon(store, age_seconds=3600)

        assert cost_ledger.report_spool_health(_ledger(store)) is None

        assert (store / "health" / "cost-ledger.json").read_bytes() == before
        assert not (store / "events").exists()
        assert _health(store) == "ok"

    def test_the_refresh_age_is_a_named_day_well_inside_the_readers_7_days(self):
        import health_beacon

        refresh = getattr(cost_ledger, "BEACON_REFRESH_SECONDS", None)
        assert refresh == 24 * 3600 and refresh < health_beacon._EVENT_DRIVEN_MAX_AGE_SECONDS

    def test_the_readers_7_day_rule_is_unchanged(self, store):
        """A replay that stopped running for a week still shows as unknown: that is true."""
        import health_beacon

        assert health_beacon._EVENT_DRIVEN_MAX_AGE_SECONDS == 7 * 86400
        _an_ok_beacon(store, age_seconds=8 * 86400)
        assert _health(store) == "unknown"
        _an_ok_beacon(store, age_seconds=6 * 86400)
        assert _health(store) == "ok"


# ---------------------------------------------------------------------------
# The cost ledger's own files: vnx doctor (both entrances) and the footprint probe
# ---------------------------------------------------------------------------


def _a_store_with_every_known_file(store: Path) -> Path:
    """The ledger, the lock file, a spool file, an interrupted spool write and a quarantined file."""
    events = store / "events"
    events.mkdir(parents=True, exist_ok=True)
    _ledger(store).write_bytes(b"{}\n")
    (events / "provider_costs.lock").touch()
    _spool(store, _record())
    (_spool_dir(store) / "tmpab12cd.tmp").write_text("[", encoding="utf-8")
    (_spool_dir(store) / "quarantine").mkdir()
    (_spool_dir(store) / "quarantine" / "x~0000000000000000.json").write_text("not json", encoding="utf-8")
    return events


def _doctor_paths(store: Path) -> dict:
    return {"VNX_DATA_DIR": str(store), "VNX_STATE_DIR": str(store / "state")}


class TestTheKnownFiles:
    def test_ledger_files_names_every_known_file_and_no_stray(self, store):
        events = _a_store_with_every_known_file(store)

        files = cost_ledger.ledger_files(_ledger(store))

        assert (files.ledger, files.lock_file) == (True, True)
        assert (files.spool_files, files.spool_temp_files, files.quarantined) == (1, 1, 1)
        assert (files.strays, files.unlistable) == ((), ())
        sizes = [_ledger(store).stat().st_size, (events / "provider_costs.lock").stat().st_size]
        sizes += [path.stat().st_size for path in _spool_dir(store).rglob("*") if path.is_file()]
        assert files.bytes == sum(sizes)

    def test_the_spool_scan_recognises_a_file_named_with_the_atomic_io_constants(self, store):
        import atomic_io

        _a_store_with_every_known_file(store)
        name = f"{atomic_io.TEMP_PREFIX}abc123{atomic_io.TEMP_SUFFIX}"
        (_spool_dir(store) / name).write_text("half", encoding="utf-8")

        files = cost_ledger.ledger_files(_ledger(store))

        assert files.spool_temp_files == 2
        assert name not in files.strays

    def test_an_entry_of_the_spool_that_is_none_of_its_own_is_a_stray(self, store):
        _a_store_with_every_known_file(store)
        (_spool_dir(store) / "notes.txt").write_text("hand-made", encoding="utf-8")
        (_spool_dir(store) / "subdir").mkdir()

        files = cost_ledger.ledger_files(_ledger(store))

        assert files.strays == ("notes.txt", "subdir")
        assert any("notes.txt" in finding for finding in files.findings())

    @pytest.mark.parametrize("count, phrases", [
        (1, ("1 spool file waits for the replay", "1 spool file is in quarantine", "spool 1 file,",
             "1 interrupted spool write;", "holds 1 file (1 run waiting")),
        (2, ("2 spool files wait for the replay", "2 spool files are in quarantine", "spool 2 files,",
             "2 interrupted spool writes;", "holds 2 files (2 runs waiting")),
    ])
    def test_one_reads_singular_and_two_read_plural(self, store, count, phrases):
        """deepseek, #2159 round 1: ``1 spool files wait for the replay`` and ``spool 1 files``."""
        quarantine = _spool_dir(store) / "quarantine"
        quarantine.mkdir(parents=True)
        for attempt in range(1, count + 1):
            _spool(store, _record(run_id=f"{PROJECT}:dispatch:20261021-kp-tick:{attempt}"))
            (_spool_dir(store) / f"tmp{attempt}.tmp").write_text("[", encoding="utf-8")
            (quarantine / f"x{attempt}~0000000000000000.json").write_text("not json", encoding="utf-8")
        files = cost_ledger.ledger_files(_ledger(store))
        assert cost_ledger.report_spool_health(_ledger(store)) == "degraded"

        reading = " | ".join([*files.findings(), files.summary(), _beacon(store)["details"]["reason"]])

        for phrase in phrases:
            assert phrase in reading, reading

    @pytest.mark.parametrize("size, ending", [(1, "; 1 byte"), (0, "; 0 bytes"), (2, "; 2 bytes")])
    def test_the_bytes_of_the_summary_read_singular_for_one(self, size, ending):
        files = cost_ledger.LedgerFiles(ledger=True, lock_file=False, spool_files=0, spool_temp_files=0,
                                        quarantined=0, bytes=size, strays=(), unlistable=())
        assert files.summary() == f"ledger; spool 0 files, quarantine 0{ending}"

    def test_reading_the_files_creates_nothing(self, store):
        """No lock file is created for a look: a store the doctor may not write stays as it was."""
        before = _tree(store)
        files = cost_ledger.ledger_files(_ledger(store))
        assert _tree(store) == before
        assert (files.ledger, files.lock_file, files.findings()) == (False, False, [])
        assert files.summary().startswith("no ledger yet")

    def test_the_fabric_doctor_knows_the_lock_file_and_warns_on_what_waits(self, store):
        from vnx_doctor import PASS, WARN, check_cost_ledger_files

        (store / "events").mkdir()
        _ledger(store).write_bytes(b"")
        (store / "events" / "provider_costs.lock").touch()
        (_spool_dir(store) / "quarantine").mkdir(parents=True)
        (passed,) = check_cost_ledger_files(_doctor_paths(store))
        assert (passed.name, passed.status) == ("cost_ledger", PASS)
        assert "lock file" in passed.message

        _spool(store, _record())
        (_spool_dir(store) / "notes.txt").write_text("", encoding="utf-8")
        (warned,) = check_cost_ledger_files(_doctor_paths(store))
        assert warned.status == WARN
        assert "1 spool file waits for the replay" in warned.message and "notes.txt" in warned.message
        assert "vnx costs replay" in warned.remediation

    def test_the_pip_doctor_tells_the_same_story(self, store):
        from vnx_cli.commands.doctor import PASS, WARN, _check_cost_ledger_files

        (store / "events").mkdir()
        (store / "events" / "provider_costs.lock").touch()
        passed = _check_cost_ledger_files(store)
        assert (passed.name, passed.status) == ("cost-ledger", PASS)
        assert "lock file" in passed.detail

        _a_store_with_every_known_file(store)
        warned = _check_cost_ledger_files(store)
        assert warned.status == WARN
        assert "1 spool file waits for the replay" in warned.detail
        assert "1 spool file is in quarantine" in warned.detail

    def test_the_footprint_probe_counts_them_as_known_and_keeps_its_verdict(self, store):
        import subsystem_health

        archive = store / "events" / "archive" / "T1" / "recent.ndjson"
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b"x" * 100)
        without = subsystem_health.aggregate(state_dir=store, subsystems=["vnx-data-footprint"])["vnx-data-footprint"]
        _a_store_with_every_known_file(store)

        result = subsystem_health.aggregate(state_dir=store, subsystems=["vnx-data-footprint"])["vnx-data-footprint"]

        assert result["status"] == without["status"]
        known = result["detail"]["cost_ledger"]
        assert (known["ledger"], known["lock_file"], known["strays"]) == (True, True, [])
        assert (known["spool_files"], known["spool_temp_files"], known["quarantined"]) == (1, 1, 1)
        assert known == cost_ledger.ledger_files(_ledger(store)).as_dict()
