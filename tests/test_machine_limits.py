"""machine_limits (ADR-130 decisions 8 and 9): not readable is not allowed."""
import importlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE = "scripts/lib/machine_limits.py"
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
GB = 1024 ** 3
BASE = {"max_builders": 1, "max_load_5m": 12, "min_free_memory_gb": 4, "min_free_disk_gb": 20, "quiet_hours": []}


def _ml():
    assert (ROOT / MODULE).is_file(), f"{MODULE} is missing"
    return importlib.import_module("machine_limits")


@pytest.fixture(autouse=True)
def _fixed_zone_and_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _at(text):
    return datetime.fromisoformat(text).astimezone()


def _read(tmp_path, monkeypatch, content, now="2027-01-04T12:00", project="example", mode=0o644):
    path = tmp_path / "machine-limits.json"
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    path.chmod(mode)
    monkeypatch.setattr(_ml(), "PATH", path)
    return _ml().read(project, _at(now))


def _doc(other=None, **default):
    return json.dumps({"default": {**BASE, **default}, "projects": {"other": other or {}}})


def _win(start="09:00", end="17:00", first="2027-01-04", last="2027-01-08", **extra):
    return {"first_day": first, "last_day": last, "start": start, "end": end, **extra}


REFUSED = {"limits_unreadable": ["{", "", b"\xff", "[" * 60000, " " * 65537], "limits_unknown_key": [
        _doc(max_lod=1), _doc(other={"max_lod": 1}), _doc(quiet_hours=[_win(extra=1)]),
        json.dumps({"default": BASE, "projects": {}, "extra": 1})], "limits_key_missing": [
        *(json.dumps({"default": {k: v for k, v in BASE.items() if k != gone}}) for gone in BASE),
        _doc(quiet_hours=[{"first_day": "2027-01-04"}])], "limits_bad_value": [
        "[]", '{"default": []}', '{"projects": []}',
        _doc(max_load_5m=True), _doc(max_load_5m="12"), _doc(min_free_disk_gb=-1),
        _doc(max_builders=2), _doc(max_builders=True), _doc(max_builders=1.0),
        _doc(other={"max_load_5m": None}), _doc(quiet_hours={}),
        *(_doc().replace('"max_load_5m": 12', f'"max_load_5m": {text}')
          for text in ("NaN", "Infinity", "1e999", "1" + "0" * 400, '1, "max_load_5m": 2')),
        *(_doc(quiet_hours=[window]) for window in (
            _win(first="2027-02-30"), _win(first="20270104"), _win(start="24:00"),
            _win(end="9:00"), _win(start=900), _win(last="2027-01-03"), _win(end="09:00"),
            _win(last="9999-12-31"), _win(reason=1)))], "limits_window_conflict": [
        _doc(quiet_hours=[_win(), _win("16:59", "18:00")]), _doc(quiet_hours=[_win(), _win()]),
        _doc(other={"quiet_hours": [_win("22:00", "06:00", last="2027-01-04"),
                                    _win("05:00", "07:00", "2027-01-05")]})], }


@pytest.mark.parametrize("reason,content", [(r, c) for r, many in REFUSED.items() for c in many])
def test_a_bad_file_is_refused(tmp_path, monkeypatch, reason, content):
    assert _read(tmp_path, monkeypatch, content).reason == reason


def test_missing_link_writable_and_pipe(tmp_path, monkeypatch):
    for mode in (0o664, 0o646):
        assert _read(tmp_path, monkeypatch, _doc(), mode=mode).reason == "limits_unreadable"
    link, pipe = tmp_path / "link.json", tmp_path / "pipe.json"
    link.symlink_to(tmp_path / "machine-limits.json")
    (tmp_path / "machine-limits.json").chmod(0o644)
    os.mkfifo(pipe)
    for path, reason in ((link, "limits_unreadable"), (pipe, "limits_unreadable"),
                         (tmp_path / "none", "limits_missing"), (None, "limits_missing")):
        monkeypatch.setattr(_ml(), "PATH", path)
        assert _ml().read("example", _at("2027-01-04T12:00")).reason == reason


def test_the_detail_the_path_and_a_naive_now(tmp_path, monkeypatch):
    refused = _read(tmp_path, monkeypatch, _doc(max_load_5m="value-in-file"))
    assert "default.max_load_5m" in refused.detail and "value-in-file" not in refused.detail
    monkeypatch.undo()
    host = importlib.import_module("slot.host_paths").default_paths()[1]
    assert importlib.reload(_ml()).PATH == host.parent / "machine-limits.json"
    with pytest.raises(ValueError):
        _ml().read("example", datetime(2027, 1, 4))


def test_the_example_of_the_adr(tmp_path, monkeypatch):
    adr = (ROOT / "docs/governance/decisions/ADR-130-one-worker-daemon.md").read_text()
    example = re.search(r"```json\n(.*?)```", adr, re.S)[1]
    for project, load in (("example", 8.0), ("another", 12.0)):
        got = _read(tmp_path, monkeypatch, example, project=project)
        assert got == _ml().Limits(1, load, 4.0, 20.0, _at("2027-01-04T17:00"))


def test_a_project_replaces_the_window_list_and_touching_windows_are_one_row(tmp_path, monkeypatch):
    windows = [_win(), _win("17:00", "22:00"), _win("22:00", "01:00", last="2027-01-04"),
               _win("01:00", "02:00", "2027-01-05")]
    content = json.dumps({"default": {**BASE, "quiet_hours": windows},
                          "projects": {"example": {"quiet_hours": []}}})
    assert _read(tmp_path, monkeypatch, content).quiet_until is None
    got = _read(tmp_path, monkeypatch, content, project="another")
    assert got.quiet_until == _at("2027-01-05T02:00")


@pytest.mark.parametrize("now,until", [("2027-01-04T21:59", None), ("2027-01-04T22:00", "2027-01-05T06:00"),
    ("2027-01-05T03:00", "2027-01-05T06:00"), ("2027-01-09T05:59", "2027-01-09T06:00"),
    ("2027-01-09T06:00", None), ("2027-01-09T23:00", None)])
def test_a_window_past_midnight(tmp_path, monkeypatch, now, until):
    got = _read(tmp_path, monkeypatch, _doc(quiet_hours=[_win("22:00", "06:00")]), now=now)
    assert got.quiet_until == (until and _at(until))


@pytest.mark.parametrize("day,offset", [("2027-03-28", 2), ("2027-10-31", 1)])
def test_summer_time_does_not_shift_a_window(tmp_path, monkeypatch, day, offset):
    content = _doc(quiet_hours=[_win(first=day, last=day)])
    zone = timezone(timedelta(hours=offset))
    opening = datetime.fromisoformat(f"{day}T09:00").replace(tzinfo=zone)
    before = _read(tmp_path, monkeypatch, content, now=(opening - timedelta(minutes=1)).isoformat())
    during = _read(tmp_path, monkeypatch, content, now=opening.isoformat())
    assert before.quiet_until is None
    assert during.quiet_until == opening + timedelta(hours=8)


def _machine(monkeypatch, load=12.0, percent="25", free=20 * GB):
    """A darwin machine with 16 GB, so 25 percent free is exactly 4 GB."""
    def run(command, **kwargs):
        assert kwargs["timeout"] == 5 and kwargs["check"]
        if percent is None:
            raise subprocess.TimeoutExpired(command, 5)
        return SimpleNamespace(stdout=percent if "level" in command[-1] else str(16 * GB))

    ml, probe = _ml(), lambda v: v if v is not None else os.stat("/not/measured")
    monkeypatch.setattr(ml, "_PLATFORM", "darwin")
    monkeypatch.setattr(ml.subprocess, "run", run)
    monkeypatch.setattr(ml.shutil, "disk_usage", lambda _: SimpleNamespace(free=probe(free)))
    monkeypatch.setattr(ml.os, "getloadavg", lambda: (0.0, probe(load), 0.0))
    return ml.measure(ml.Limits(1, 12.0, 4.0, 20.0, None))


@pytest.mark.parametrize("machine,reason", [({}, None),  # every value exactly at its limit
    ({"load": 12.01}, "load_too_high"), ({"percent": "24"}, "memory_too_low"),
    ({"free": 20 * GB - 1}, "disk_too_low"), ({"load": None}, "load_unmeasured"),
    ({"percent": None}, "memory_unmeasured"), ({"percent": ""}, "memory_unmeasured"),
    ({"percent": "101"}, "memory_unmeasured"), ({"free": None}, "disk_unmeasured"),
    ({"load": 13.0, "percent": None}, "load_too_high"), ({"percent": "1", "free": None}, "memory_too_low")])
def test_measure(monkeypatch, machine, reason):
    refused = _machine(monkeypatch, **machine)
    assert (refused and refused.reason) == reason


@pytest.mark.parametrize("platform,meminfo,reason", [("linux", "MemAvailable:    4194304 kB\n", None),
    ("linux", "MemAvailable:    4194303 kB\n", "memory_too_low"),
    ("linux", "MemFree: 4194304 kB\n", "memory_unmeasured"),
    ("linux", None, "memory_unmeasured"), ("win32", None, "memory_unmeasured")])
def test_memory_on_other_platforms(tmp_path, monkeypatch, platform, meminfo, reason):
    _machine(monkeypatch)
    ml = _ml()
    if meminfo:
        (tmp_path / "meminfo").write_text(meminfo)
    monkeypatch.setattr(ml, "MEMINFO", tmp_path / "meminfo")
    monkeypatch.setattr(ml, "_PLATFORM", platform)
    refused = ml.measure(ml.Limits(1, 12.0, 4.0, 20.0, None))
    assert (refused and refused.reason) == reason


def test_nothing_calls_the_module_yet():
    """Part A of ADR-130 has no caller. Part B (the loop) changes this test."""
    command = ["git", "grep", "-l", "--untracked", "machine_limits", "--", ".", ":!tests", ":!docs", ":!.vnx"]
    assert subprocess.run(command, cwd=ROOT, capture_output=True, text=True).stdout.split() == [MODULE]
