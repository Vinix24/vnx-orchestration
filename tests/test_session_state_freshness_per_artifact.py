"""t0_state has its own, shorter staleness limit (OI-3056); every artifact entry
carries the limit it was judged by."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import session_state_freshness as ssf  # noqa: E402

NOW = datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc)


def _write(state: Path, name: str, field: str, age_hours: float) -> None:
    ts = (NOW - timedelta(hours=age_hours)).isoformat()
    (state / name).write_text(json.dumps({field: ts}), encoding="utf-8")


def _populate(state: Path, age_hours: float) -> None:
    _write(state, "t0_state.json", "generated_at", age_hours)
    _write(state, "open_items.json", "last_updated", age_hours)
    _write(state, "dashboard_status.json", "timestamp", age_hours)


def test_t0_state_limit_is_four_hours_and_the_rest_stay_24() -> None:
    assert ssf.T0_STATE_STALE_AFTER_HOURS == 4.0
    assert ssf.SESSION_STALE_AFTER_HOURS == 24.0


def test_t0_state_at_five_hours_is_stale_while_open_items_is_fresh(tmp_path: Path) -> None:
    _populate(tmp_path, 5.0)
    result = ssf.assess_artifact_freshness(tmp_path, now=NOW)
    assert result["artifacts"]["t0_state"]["status"] == "stale"
    assert result["artifacts"]["open_items"]["status"] == "fresh"
    assert result["any_stale"] is True


def test_t0_state_at_three_hours_is_fresh(tmp_path: Path) -> None:
    _populate(tmp_path, 3.0)
    result = ssf.assess_artifact_freshness(tmp_path, now=NOW)
    assert result["artifacts"]["t0_state"]["status"] == "fresh"
    assert result["any_stale"] is False


def test_every_entry_carries_its_own_threshold(tmp_path: Path) -> None:
    _write(tmp_path, "t0_state.json", "generated_at", 1.0)
    (tmp_path / "open_items.json").write_text("not json", encoding="utf-8")
    # dashboard_status.json absent
    result = ssf.assess_artifact_freshness(tmp_path, now=NOW)
    assert set(result["artifacts"]) == set(ssf.ARTIFACTS)
    for name, entry in result["artifacts"].items():
        assert isinstance(entry["threshold_hours"], float), (name, entry)
    assert result["artifacts"]["t0_state"]["threshold_hours"] == 4.0
    assert result["artifacts"]["open_items"]["threshold_hours"] == 24.0
    assert result["threshold_hours"] == 24.0


def test_cli_text_shows_each_limit(tmp_path: Path, capsys) -> None:
    _populate(tmp_path, 5.0)
    ssf.main(["--state-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "limit 4h" in out and "limit 24h" in out


def test_terminal_state_is_not_an_artifact_and_never_blocks(tmp_path: Path) -> None:
    """OI-3058: no writer since T-G1; a 17-day-old file or none gives no entry and no block."""
    assert "terminal_state" not in ssf.ARTIFACTS
    _populate(tmp_path, 1.0)
    for old in (False, True):
        path = tmp_path / "terminal_state.json"
        if old:
            path.write_text("{}", encoding="utf-8")
            stamp = NOW.timestamp() - 17 * 86400
            os.utime(path, (stamp, stamp))
        result = ssf.assess_artifact_freshness(tmp_path, now=NOW)
        assert "terminal_state" not in result["artifacts"]
        assert result["any_stale"] is False


def _exclusions(tmp_path: Path, capsys, text, *extra: str):
    if text is not None:
        (tmp_path / "scripts" / "ci").mkdir(parents=True, exist_ok=True)
        (tmp_path / "scripts" / "ci" / "test_exclusions.txt").write_bytes(text)
    ssf.main(["--state-dir", str(tmp_path), "--json", "--today", "2026-11-22", *extra])
    return json.loads(capsys.readouterr().out)["expired_exclusions"]


def test_only_a_row_that_ended_before_today_is_expired(tmp_path: Path, capsys) -> None:
    text = b"a.py oi=OI-1000 until=2026-11-21 # r\nb.py oi=OI-1001 until=2026-11-22 # r\nc.py runs-in=w:s # r\n"
    root = ("--project-root", str(tmp_path))
    assert _exclusions(tmp_path, capsys, text, *root) == [
        {"row": "a.py", "oi": "OI-1000", "until": "2026-11-21", "days": 1}]
    assert _exclusions(tmp_path, capsys, text) == []  # no --project-root
    assert _exclusions(tmp_path / "none", capsys, None, "--project-root", str(tmp_path / "none")) == []


@pytest.mark.parametrize("text", [
    b"\xff\xfe", b"a.py oi=OI-1000 # r", b"a.py until= # r", b"a.py until=soon # r",
    b"a.py until=2026-13-01 # r", b"a.py untill=2026-11-01 # r", b"a.py runs-in= # r",
])
def test_a_list_or_an_end_that_cannot_be_read_is_null(tmp_path: Path, capsys, text: bytes) -> None:
    assert _exclusions(tmp_path, capsys, text, "--project-root", str(tmp_path)) is None
