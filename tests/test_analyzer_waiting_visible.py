"""Sessions that keep waiting are visible the same morning."""

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_analyzer_inhoudsgrens import OTHER_TENANT, TENANT, _run, world  # noqa: E402,F401
from test_analyzer_refusals import _beacon, digests  # noqa: E402,F401

import send_digest_email  # noqa: E402

LINE = "Sessions waiting too long"


def _store(world, sid, nights, reason="budget", project=TENANT, result=None, transcript=True):
    conn = sqlite3.connect(world["db"])
    conn.execute(
        "INSERT INTO session_analytics (session_id, project_id, project_path, session_date, "
        "deep_deferred_reason, deep_analysis_json, analyzed_at) "
        "VALUES (?, ?, '/w', '2026-01-01', ?, ?, datetime('now', ?))",
        (sid, project, reason, result, f"-{nights} days"))
    conn.commit()
    conn.close()
    if transcript:
        folder = world["projects"] / "-w"
        folder.mkdir(exist_ok=True)
        (folder / f"{sid}.jsonl").write_text("")


@pytest.fixture
def mail_world(world, monkeypatch):
    monkeypatch.setattr(send_digest_email, "DB_PATH", world["db"], raising=False)
    monkeypatch.setattr("project_scope.resolve_stamp_project_id", lambda **_: TENANT)
    return world


def test_old_sessions_stand_in_digest_mail_and_beacon(mail_world, digests, monkeypatch):
    for nights, reason in ((1, "budget"), (3, "budget"), (4, "budget"), (10, "no_account_row")):
        _store(mail_world, f"s-{nights}", nights, reason)
    _store(mail_world, "s-other", 9, project=OTHER_TENANT)
    _store(mail_world, "s-done", 9, result="{}")
    _store(mail_world, "s-plain", 9, reason=None)
    written = _beacon(mail_world, monkeypatch)
    line = f"- **{LINE}**: 2 (budget: 1, no_account_row: 1)"
    assert written["details"]["waiting_too_long"] == {"budget": 1, "no_account_row": 1}
    assert (written["status"], written["details"]["reason"]) == ("degraded", "sessions_waiting_too_long")
    assert f"## Samenvatting\n{line}\n" in digests()
    assert send_digest_email.build_digest()[1].startswith(line + "\n")


@pytest.mark.parametrize("reason,transcript,expected,status", [
    ("budget", False, {"transcript_gone": 1}, "degraded"),
    ("client_refused", True, {"client_refused": 1}, "ok"),
])
def test_gone_transcript_and_client_refusal(world, digests, monkeypatch, reason, transcript, expected, status):
    _store(world, "s-old", 5, reason, transcript=transcript)
    written = _beacon(world, monkeypatch)
    assert written["details"]["waiting_too_long"] == expected
    assert written["status"] == status
    assert LINE in digests()


def test_another_reason_of_the_beacon_stays(world, digests, monkeypatch):
    _store(world, "s-old", 5)
    world["boundary_file"].write_text(json.dumps(
        json.loads(world["boundary_file"].read_text()) | {"client_refusal_list": "relative.yaml"}))
    written = _beacon(world, monkeypatch)
    assert written["details"]["reason"] == "refusal_list_unusable"
    assert written["details"]["waiting_too_long"] == {"budget": 1}


@pytest.mark.parametrize("value,count", [("5", 1), ("0", 2), ("abc", 2), ("", 2)])
def test_the_setting_changes_the_count(world, digests, monkeypatch, value, count):
    monkeypatch.setenv("VNX_ANALYZER_WAIT_ALERT_NIGHTS", value)
    _store(world, "s-4", 4)
    _store(world, "s-10", 10)
    assert _run(world).waiting_too_long == {"budget": count}


def test_a_count_that_fails_is_named_in_the_mail(mail_world, monkeypatch):
    monkeypatch.setattr(send_digest_email, "DB_PATH", mail_world["tmp"] / "absent.db")
    assert f"{LINE}**: not counted (OperationalError)" in send_digest_email.build_digest()[1]
