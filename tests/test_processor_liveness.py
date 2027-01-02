"""tests/test_processor_liveness.py -- the five heartbeat states (ledger PR 1).

``processor_liveness`` is imported inside each test so that, on a tree where
the module does not exist yet, the failure is the assertion on the state and
not a collection-time ImportError.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from unittest import mock

import pytest

_LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

NOW = datetime(2026, 11, 7, 12, 0, 0, tzinfo=timezone.utc)
FILE = "receipt_processor_heartbeat.json"


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _heartbeat(pid: int, age_seconds: float = 5.0, **overrides: Any) -> Dict[str, Any]:
    stamp = _iso(NOW - timedelta(seconds=age_seconds))
    body: Dict[str, Any] = {
        "schema": 1, "pid": pid, "cycle": 7, "started_at": stamp, "updated_at": stamp,
        "last_progress_at": stamp, "last_cycle_seconds": 0.4, "watermark_hash": "",
        "converter": {"rejected": 0, "malformed": 0, "errors": 0},
    }
    body.update(overrides)
    return body


def _write(state_dir: Path, body: Any) -> None:
    text = body if isinstance(body, str) else json.dumps(body)
    (state_dir / FILE).write_text(text, encoding="utf-8")


def _read(state_dir: Path) -> Dict[str, Any]:
    from processor_liveness import read_processor_liveness
    return read_processor_liveness(state_dir, now=NOW)


@pytest.fixture
def dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_stalled_when_heartbeat_older_than_window_with_live_pid(tmp_path: Path) -> None:
    from processor_liveness import WINDOW_SECONDS
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=WINDOW_SECONDS + 30))
    result = _read(tmp_path)
    assert result["state"] == "stalled"
    assert result["overall"] == "fail"


def test_dead_pid_is_dead_even_with_a_fresh_heartbeat(tmp_path: Path, dead_pid: int) -> None:
    _write(tmp_path, _heartbeat(dead_pid, age_seconds=1))
    assert _read(tmp_path)["state"] == "dead"


def test_dead_pid_is_dead_regardless_of_age(tmp_path: Path, dead_pid: int) -> None:
    _write(tmp_path, _heartbeat(dead_pid, age_seconds=3600))
    result = _read(tmp_path)
    assert (result["state"], result["overall"]) == ("dead", "fail")


def test_fresh_with_live_pid(tmp_path: Path) -> None:
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=10))
    result = _read(tmp_path)
    assert (result["state"], result["overall"]) == ("fresh", "ok")


def test_window_boundary_is_inclusive(tmp_path: Path) -> None:
    from processor_liveness import WINDOW_SECONDS
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=WINDOW_SECONDS))
    assert _read(tmp_path)["state"] == "fresh"
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=WINDOW_SECONDS + 1))
    assert _read(tmp_path)["state"] == "stalled"


def test_measured_longest_cycle_reads_fresh_and_past_the_window_reads_stalled(tmp_path: Path) -> None:
    # Measured on PID 75922, 2026-11-08 21:29Z to 2026-11-09 08:51Z: max cycle 350 s, p99 314 s.
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=350))
    assert _read(tmp_path)["state"] == "fresh"
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=943))
    assert _read(tmp_path)["state"] == "stalled"


@pytest.mark.parametrize("raw", [b"\xff\xfe{\"schema\": 1", b"\x80\x81\x82", b"{\"schema\": 1, \"pid\": \"\xc3\x28\"}"])
def test_invalid_utf8_heartbeat_reads_unknown_without_raising(tmp_path: Path, raw: bytes) -> None:
    (tmp_path / FILE).write_bytes(raw)
    result = _read(tmp_path)
    assert (result["state"], result["overall"]) == ("unknown", "unknown")
    assert "UTF-8" in result["reason"]


def test_absent_without_file(tmp_path: Path) -> None:
    result = _read(tmp_path)
    assert (result["state"], result["overall"]) == ("absent", "unknown")


def test_permission_error_on_kill_means_alive(tmp_path: Path) -> None:
    _write(tmp_path, _heartbeat(4242, age_seconds=5))
    with mock.patch("processor_liveness.os.kill", side_effect=PermissionError):
        assert _read(tmp_path)["state"] == "fresh"
    from processor_liveness import WINDOW_SECONDS
    _write(tmp_path, _heartbeat(4242, age_seconds=WINDOW_SECONDS + 1))
    with mock.patch("processor_liveness.os.kill", side_effect=PermissionError):
        assert _read(tmp_path)["state"] == "stalled"


def test_clock_skew_more_than_30s_ahead_is_unknown(tmp_path: Path) -> None:
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=-31))
    result = _read(tmp_path)
    assert (result["state"], result["overall"]) == ("unknown", "unknown")


def test_small_future_drift_within_30s_is_still_fresh(tmp_path: Path) -> None:
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=-20))
    assert _read(tmp_path)["state"] == "fresh"


def test_clock_skew_wins_over_a_dead_pid(tmp_path: Path, dead_pid: int) -> None:
    _write(tmp_path, _heartbeat(dead_pid, age_seconds=-600))
    assert _read(tmp_path)["state"] == "unknown"


@pytest.mark.parametrize("field", ["started_at", "updated_at", "last_progress_at"])
@pytest.mark.parametrize("bad", [None, "", "not a time", 12345])
def test_unparseable_or_missing_time_field_is_unknown(tmp_path: Path, field: str, bad: Any) -> None:
    body = _heartbeat(os.getpid())
    body[field] = bad
    _write(tmp_path, body)
    assert _read(tmp_path)["state"] == "unknown"


@pytest.mark.parametrize("field", ["started_at", "updated_at", "last_progress_at"])
def test_deleted_time_field_is_unknown(tmp_path: Path, field: str) -> None:
    body = _heartbeat(os.getpid())
    del body[field]
    _write(tmp_path, body)
    assert _read(tmp_path)["state"] == "unknown"


@pytest.mark.parametrize("schema", [None, 0, 2, "1", True])
def test_unknown_schema_is_unknown(tmp_path: Path, schema: Any) -> None:
    _write(tmp_path, _heartbeat(os.getpid(), schema=schema))
    assert _read(tmp_path)["state"] == "unknown"


@pytest.mark.parametrize("pid", [None, 0, -5, "123", 1.5, True])
def test_bad_pid_is_unknown(tmp_path: Path, pid: Any) -> None:
    body = _heartbeat(os.getpid())
    body["pid"] = pid
    _write(tmp_path, body)
    assert _read(tmp_path)["state"] == "unknown"


@pytest.mark.parametrize("raw", ["", "{not json", "[]", "null", '"text"', "42"])
def test_garbage_content_is_unknown(tmp_path: Path, raw: str) -> None:
    _write(tmp_path, raw)
    assert _read(tmp_path)["state"] == "unknown"


def test_unreadable_file_is_unknown(tmp_path: Path) -> None:
    (tmp_path / FILE).mkdir()  # a directory in place of the file: read raises OSError
    assert _read(tmp_path)["state"] == "unknown"


def test_naive_timestamp_is_read_as_utc(tmp_path: Path) -> None:
    naive = (NOW - timedelta(seconds=5)).replace(tzinfo=None).isoformat()
    _write(tmp_path, _heartbeat(os.getpid(), updated_at=naive))
    assert _read(tmp_path)["state"] == "fresh"


def test_freshness_comes_from_the_field_not_the_mtime(tmp_path: Path) -> None:
    from processor_liveness import WINDOW_SECONDS
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=WINDOW_SECONDS + 60))
    os.utime(tmp_path / FILE, (NOW.timestamp(), NOW.timestamp()))  # mtime says "just now"
    assert _read(tmp_path)["state"] == "stalled"


def test_default_now_is_the_wall_clock(tmp_path: Path) -> None:
    from processor_liveness import read_processor_liveness
    stamp = _iso(datetime.now(timezone.utc))
    _write(tmp_path, _heartbeat(os.getpid(), started_at=stamp, updated_at=stamp, last_progress_at=stamp))
    assert read_processor_liveness(tmp_path)["state"] == "fresh"


def test_state_dir_is_explicit_not_ambient(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = tmp_path / "other"
    other.mkdir()
    _write(other, _heartbeat(os.getpid()))
    monkeypatch.setenv("VNX_STATE_DIR", str(other))
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _read(empty)["state"] == "absent"


def test_custom_window_is_honoured(tmp_path: Path) -> None:
    from processor_liveness import read_processor_liveness
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=20))
    assert read_processor_liveness(tmp_path, now=NOW, window_seconds=10)["state"] == "stalled"
    assert read_processor_liveness(tmp_path, now=NOW, window_seconds=30)["state"] == "fresh"


def test_flood_lock_file_with_fresh_heartbeat_is_blocked(tmp_path: Path) -> None:
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=1))
    (tmp_path / "receipt_flood.lock").write_text("", encoding="utf-8")
    result = _read(tmp_path)
    assert result["state"] == "blocked"
    assert result["overall"] == "fail"
    assert "flood" in result["reason"]


def test_heartbeat_flood_lock_true_is_blocked_without_the_file(tmp_path: Path) -> None:
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=1, flood_lock=True))
    assert _read(tmp_path)["state"] == "blocked"


def test_flood_lock_false_and_no_file_is_fresh(tmp_path: Path) -> None:
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=1, flood_lock=False))
    assert _read(tmp_path)["state"] == "fresh"


@pytest.mark.parametrize("bad", [None, "yes", 1, 0, [], {}])
def test_non_boolean_flood_lock_is_unknown(tmp_path: Path, bad: Any) -> None:
    _write(tmp_path, _heartbeat(os.getpid(), age_seconds=1, flood_lock=bad))
    result = _read(tmp_path)
    assert result["state"] == "unknown"
    assert result["overall"] == "unknown"


def test_dead_pid_wins_over_the_flood_lock(tmp_path: Path, dead_pid: int) -> None:
    _write(tmp_path, _heartbeat(dead_pid, age_seconds=1, flood_lock=True))
    (tmp_path / "receipt_flood.lock").write_text("", encoding="utf-8")
    assert _read(tmp_path)["state"] == "dead"


def _cli(state_dir: Path) -> str:
    script = _LIB / "processor_liveness.py"
    r = subprocess.run([sys.executable, str(script), "--state-dir", str(state_dir)],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.mark.parametrize("state, age, flood", [
    ("fresh", 5, False), ("stalled", 7500, False), ("blocked", 7500 - 7200, True), ("dead", 7500, False),
])
def test_command_line_for_a_real_process(tmp_path: Path, state: str, age: int, flood: bool) -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        if state == "dead":
            proc.communicate(timeout=30)
        stamp = _iso(datetime.now(timezone.utc) - timedelta(seconds=age))
        _write(tmp_path, _heartbeat(proc.pid, started_at=stamp, updated_at=stamp,
                                    last_progress_at=stamp, flood_lock=flood))
        out = _cli(tmp_path)
    finally:
        proc.communicate(timeout=30)
    if state == "fresh":
        assert out == ""
        return
    assert out.count("\n") == 1 and f"Receipt processor {state.upper()}" in out
    assert f"{age // 3600}h {age % 3600 // 60}m ago" in out
    assert "get no receipt until it runs" in out and "receipt_processing.log" in out


def test_command_line_is_silent_without_a_heartbeat(tmp_path: Path) -> None:
    assert _cli(tmp_path) == ""


@pytest.mark.parametrize("field", [
    "schema", "pid", "started_at", "updated_at", "last_progress_at", "flood_lock",
    "watermark_hash", "converter", "cycle", None,
])
def test_command_line_never_repeats_text_from_the_file(tmp_path: Path, field: Optional[str]) -> None:
    planted = "planted-fake-value-do-not-print"
    body = _heartbeat(os.getpid())
    _write(tmp_path, {**body, field: planted} if field else planted)
    out = _cli(tmp_path)
    assert planted not in out
    if field in ("watermark_hash", "converter", "cycle"):
        assert "NOT MEASURED" not in out
    else:
        assert "NOT MEASURED (code processor_liveness_unknown)" in out
