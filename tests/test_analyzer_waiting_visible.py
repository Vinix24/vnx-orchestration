"""Sessions that keep waiting and a digest mail that does not go out are visible the same morning."""

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_analyzer_inhoudsgrens import OTHER_TENANT, TENANT, _run, world  # noqa: E402,F401
from test_analyzer_refusals import _beacon, digests  # noqa: E402,F401
from test_conversation_analyzer_nightly_fail_loud import LIMIT, WINDOW, run_script  # noqa: E402,F401

import send_digest_email  # noqa: E402

LINE = "Sessions waiting too long"
ADDRESS, SECRET = "ops@example.test", "pw-fixture-value"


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
    monkeypatch.setitem(send_digest_email.PATHS, "VNX_DATA_DIR", str(world["tmp"] / "data"))
    monkeypatch.setattr("project_scope.resolve_stamp_project_id", lambda **_: TENANT)
    monkeypatch.setattr(send_digest_email, "_read_smtp_pass_from_keychain", lambda: "")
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
    ("budget", False, {"transcript_gone": 1}, "ok"),
    ("client_refused", False, {"client_refused": 1}, "ok"),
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


def test_a_gone_transcript_beside_another_wait_degrades(world, digests, monkeypatch):
    _store(world, "s-gone", 5, transcript=False)
    _store(world, "s-budget", 5)
    written = _beacon(world, monkeypatch)
    assert written["details"]["waiting_too_long"] == {"budget": 1, "transcript_gone": 1}
    assert (written["status"], written["details"]["reason"]) == ("degraded", "sessions_waiting_too_long")


@pytest.mark.parametrize("broken,step", [("connect", "connect"), ("login", "login"),
                                         ("send_message", "send"), ("quit", ""), (None, ""),
                                         ("password", "settings")])
def test_the_mail_beacon_names_the_failed_step(mail_world, monkeypatch, capsys, broken, step):
    def fail(at):
        if broken == at:
            raise OSError(f"server answer for {ADDRESS} {SECRET}")

    class Server:
        def __init__(self, *args, **kwargs):
            fail("connect")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            fail("quit")

        def login(self, *args):
            fail("login")

        def send_message(self, msg):
            fail("send_message")

        def ehlo(self):
            pass

        starttls = ehlo

    monkeypatch.setattr(send_digest_email.smtplib, "SMTP", Server)
    monkeypatch.setenv("VNX_DIGEST_EMAIL", ADDRESS)
    monkeypatch.setenv("VNX_SMTP_PASS", "" if broken == "password" else SECRET)
    beacon = mail_world["tmp"] / "data" / "health" / "digest_email.json"
    sent = send_digest_email.send_email("s", "b")
    written = json.loads(beacon.read_text())
    assert sent is (not step)
    assert (written["status"], written["details"].get("step", "")) == ("fail" if step else "ok", step)
    captured = capsys.readouterr()
    for text in (captured.out, captured.err, beacon.read_text()):
        assert ADDRESS not in text and SECRET not in text
    beacon.unlink()
    send_digest_email.send_email("s", "b", dry_run=True)
    assert not beacon.exists()


def test_a_digest_that_cannot_be_built_is_not_left_ok(mail_world, monkeypatch):
    def broken():
        raise ValueError("unreadable brief")

    monkeypatch.setattr(send_digest_email, "build_digest", broken)
    monkeypatch.setattr(sys, "argv", ["send_digest_email.py"])
    with pytest.raises(ValueError):
        send_digest_email.main()
    written = json.loads((mail_world["tmp"] / "data" / "health" / "digest_email.json").read_text())
    assert (written["status"], written["details"]) == ("fail", {"step": "build", "error": "ValueError"})


@pytest.mark.parametrize("blocked", ["health", "health/digest_email.json.tmp"])
def test_a_beacon_that_cannot_be_written_is_said(mail_world, capsys, blocked):
    path = mail_world["tmp"] / "data" / blocked
    path.parent.mkdir(parents=True, exist_ok=True)
    if blocked == "health":
        path.write_text("a file")
    else:
        path.mkdir()
    assert send_digest_email._record_mail("login", "OSError") == "login"
    assert "digest_email beacon not written" in capsys.readouterr().err


@pytest.mark.parametrize("env,ending", [
    ({"STUB_EXIT_send_digest_email": "4"}, "complete with failed steps: Phase 4 (login) ==="),
    ({"STUB_EXIT_generate_suggested_edits": "1", "STUB_EXIT_send_digest_email": "2"},
     "complete with failed steps: Phase 3, Phase 4 (settings) ==="),
    ({"STUB_EXIT_send_digest_email": "1"}, "complete with failed steps: Phase 4 ==="),
    ({"VNX_DIGEST_EMAIL": ""}, "complete (analyzer_exit=0) ==="),
    ({}, "complete (analyzer_exit=0) ==="),
])
def test_the_last_line_of_the_pipeline_names_failed_steps(run_script, env, ending):
    run = run_script(**{"VNX_DIGEST_EMAIL": ADDRESS, **env})
    assert run.finish(WINDOW) == 0, run.stderr
    assert run.log.strip().splitlines()[-1].endswith(f"Nightly analysis pipeline {ending}")
    assert ADDRESS not in run.log


def test_an_overrun_stands_in_the_last_line_beside_the_other_steps(run_script):
    run = run_script(VNX_DIGEST_EMAIL=ADDRESS, STUB_MODE_send_digest_email="block",
                     STUB_EXIT_generate_suggested_edits="1", VNX_ANALYZER_PHASE_TIMEOUT=str(LIMIT))
    assert run.finish(WINDOW) == 124, run.stderr
    last = run.log.strip().splitlines()[-1]
    assert "pipeline FAILED" in last and f"Phase 4 timed out after {LIMIT}s" in last
    assert last.endswith("failed steps: Phase 3, Phase 4 ===")
