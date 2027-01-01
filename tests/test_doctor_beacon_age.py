"""``vnx doctor`` row ``health:beacons``: every beacon whose producer stopped is named (OI-3398)."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VNX_ROOT))
sys.path.insert(0, str(VNX_ROOT / "scripts"))
sys.path.insert(0, str(VNX_ROOT / "scripts" / "lib"))  # before scripts/, which has a daily_metrics.py too

from daily_metrics.collect import BEACON_MAX_AGE_SECONDS  # noqa: E402
from health_beacon import HealthBeacon  # noqa: E402
from vnx_cli.commands import doctor  # noqa: E402

DAY = 86400


def _beacon(data: Path, name: str, status: str = "ok", age: float = 60, interval=DAY) -> None:
    """The real writer's file, moved back in time by ``age`` seconds."""
    writer = HealthBeacon(data, name, expected_interval_seconds=interval)
    writer.heartbeat_strict(status=status)
    payload = json.loads(writer.path.read_text())
    payload["last_run_ts"] = int(time.time() - age)
    writer.path.write_text(json.dumps(payload))


def _check(tmp_path: Path) -> doctor.Check:
    return doctor._check_beacon_age(tmp_path / "project", tmp_path / "data")


@pytest.mark.parametrize("folder,reason", [("elsewhere", "no health folder at "), ("health", "no beacon in ")])
def test_nothing_to_read_is_a_skip_with_the_reason(tmp_path, folder, reason):
    (tmp_path / "data" / folder).mkdir(parents=True)
    check = _check(tmp_path)
    assert check.status == doctor.WARN and check.detail.startswith(f"skipped: {reason}")


@pytest.mark.parametrize("name,age,interval,status,detail", [
    ("alpha", 60, DAY, "PASS", "none of 2 stopped"),
    ("alpha", 5 * DAY, DAY, "WARN", "1 of 2 stopped: alpha (stale, age 5.0d, expected every 24.0h)"),
    ("daily_metrics", 5 * DAY, BEACON_MAX_AGE_SECONDS, "WARN",
     "1 of 2 stopped: daily_metrics (stale, age 5.0d, expected every 36.0h)"),
    ("learning_loop", 90 * DAY, DAY, "PASS", "none of 2 stopped; 1 parked by operator decision"),
    ("on_event", 9 * DAY, None, "PASS", "none of 2 stopped; event-driven without a recent write: "
                                        "on_event (unknown, age 9.0d, expected every unknown)"),
])
def test_one_beacon_beside_a_fresh_one(tmp_path, name, age, interval, status, detail):
    _beacon(tmp_path / "data", "beta")
    _beacon(tmp_path / "data", name, age=age, interval=interval)
    assert _check(tmp_path)[1:3] == (status, detail)


@pytest.mark.parametrize("status", ["fail", None, "degraded"])
def test_fresh_beacon_that_does_not_say_ok_is_on_its_own_line(tmp_path, status):
    _beacon(tmp_path / "data", "alpha", status=status)
    _beacon(tmp_path / "data", "beta", age=5 * DAY)
    check = _check(tmp_path)
    first, second = check.detail.splitlines()
    assert check.status == doctor.WARN
    assert "beta (stale" in first and "alpha" not in first
    assert "fresh but reporting fail: alpha (fail" in second
    (tmp_path / "data" / "health" / "beta.json").unlink()
    assert _check(tmp_path).status == doctor.WARN


@pytest.mark.parametrize("content", ["{broken", "[]", '{"component": "alpha", "status": "ok"}',
                                     '{"component": "alpha", "status": "ok", "last_run_ts": null}'])
def test_corrupt_beacon_is_named(tmp_path, content):
    _beacon(tmp_path / "data", "beta")
    (tmp_path / "data" / "health" / "alpha.json").write_text(content)
    check = _check(tmp_path)
    assert check.status == doctor.WARN
    assert "1 of 2 stopped: alpha (corrupt, age unknown" in check.detail


def test_expected_beacon_that_was_never_written_is_named(tmp_path):
    scripts = tmp_path / "project" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "job.py").write_text('HealthBeacon(d, "nightly_job")\nHealthBeacon(d, "learning_loop")\n')
    _beacon(tmp_path / "data", "beta")
    check = _check(tmp_path)
    assert check.status == doctor.WARN
    assert check.detail == "1 of 3 stopped: nightly_job (absent, never written); 1 parked by operator decision"


def test_at_most_eight_names_then_the_count(tmp_path):
    for number in range(11):
        _beacon(tmp_path / "data", f"job_{number:02d}", age=5 * DAY)
    detail = _check(tmp_path).detail
    assert detail.count("(stale") == 8 and "job_07" in detail and "job_08" not in detail
    assert detail.endswith(" and 3 more")


def test_reader_that_raises_is_unmeasured(tmp_path, monkeypatch):
    import health_beacon
    _beacon(tmp_path / "data", "alpha")
    monkeypatch.setattr(health_beacon, "all_beacons", lambda *args: None)  # called with keywords: raises
    check = _check(tmp_path)
    assert check.status == doctor.WARN and check.detail.startswith("unmeasured: ")


def test_stale_ledger_health_is_reported_once_by_the_doctor(tmp_path, monkeypatch, capsys):
    project, data = tmp_path / "project", tmp_path / "data"
    project.mkdir()
    _beacon(data, "ledger_health", age=5 * DAY)
    _beacon(data, "alpha", age=5 * DAY)
    monkeypatch.setattr(doctor._engine, "resolve_data_root", lambda _project: data)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    doctor.vnx_doctor(argparse.Namespace(project_dir=str(project), json=True, strict=False))
    rows = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert rows["ledger:health"]["status"] == "WARN" and "beacon is stale" in rows["ledger:health"]["detail"]
    assert rows["health:beacons"]["status"] == "WARN"
    assert rows["health:beacons"]["detail"].startswith("1 of 1 stopped: alpha (stale")
    assert "ledger" not in rows["health:beacons"]["detail"]
