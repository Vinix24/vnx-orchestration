"""agent_message_read_policy: the check on every read and the secret scan (ADR-115, MSG-2c)."""

import hashlib
import importlib.util
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import agent_message_read_policy as rp
import content_class
import secret_patterns

SENDER, READER = "vnx-dev/t0", "operating/t0"
SECRET = "gh" + "p_" + "aB3" * 8  # built at run time: this file holds no secret
BAD = (None, "", "unknown", "Codex", 7, ["own"])


@dataclass(frozen=True)
class Message:
    message_id: object = "M-1f0c9a7b2d3e4f56"
    project_id: object = "vnx-dev"
    from_role: object = SENDER
    to_role: object = READER
    from_account: object = "vnx"
    data_class: object = "own"
    body: str = "sender-text"
    ref: str = "sender-text"


@dataclass(frozen=True)
class Listener:
    role: object = READER
    harness: object = "claude_code"
    account: object = "vnx"


def _book(max_class="private", accounts=("vnx", "sm"), roles=(SENDER, READER, "mc/t0")):
    role = SimpleNamespace(accounts=frozenset(accounts), max_class=max_class)
    return SimpleNamespace(roles=dict.fromkeys(roles, role))


@pytest.fixture
def asked(monkeypatch):  # stand-in for content_class.provider_may_read (MSG-2d) that opens everything
    calls = []
    monkeypatch.setattr(content_class, "provider_may_read", lambda *a: calls.append(a) or True, raising=False)
    return calls


def _check(message=Message(), reader=Listener(), book=None, cross_account=False):
    return rp.check_read(message, reader=reader, book=book or _book(), cross_account=cross_account)


@pytest.mark.parametrize("harness,provider,allowed", [
    ("claude_code", "claude", {"public", "own"}), ("codex", "codex", {"public", "own"}),
    ("deepseek_harness", "deepseek", {"public"})])
def test_each_harness_against_each_class(asked, harness, provider, allowed):
    refusal = {"own": "class_exceeds_role", "client": "class_not_enabled", "private": "private_refused"}
    for cls in ("public", "own", "client", "private"):
        expected = "allow" if cls in allowed else refusal[cls]
        assert _check(Message(data_class=cls), Listener(harness=harness)) == expected, cls
    assert set(asked) == {(provider, cls, "vnx-dev") for cls in allowed}


def test_role_class_is_a_ceiling_too(asked):
    assert _check(book=_book("public")) == "class_exceeds_role"
    assert _check(Message(data_class="public"), book=_book("public")) == "allow"
    for bad in BAD:
        assert _check(book=_book(bad)) == "class_exceeds_role"


def test_account_switched_between_send_and_read(asked):
    assert _check(reader=Listener(account="vnx")) == "allow"
    switched = Listener(account="sm")
    assert _check(reader=switched, cross_account=True) == "allow"
    for not_true in (False, None, 1, "1"):
        assert _check(reader=switched, cross_account=not_true) == "account_crosses"
    for bad in BAD:
        assert _check(Message(from_account=bad), cross_account=True) == "account_crosses"
    assert _check(reader=switched, book=_book(accounts=("vnx",)), cross_account=True) == "reader_unknown"


def test_no_listener_or_unknown_reader_sees_nothing(asked):
    assert _check(reader=None) == _check(reader=SimpleNamespace()) == "reader_unknown"
    for bad in BAD:
        assert _check(reader=Listener(harness=bad)) == "reader_unknown"
        assert _check(reader=Listener(account=bad), book=_book(accounts=("vnx", "unknown", ""))) == "reader_unknown"
    assert _check(book=_book(roles=(SENDER,))) == "reader_unknown"
    assert asked == []


def test_only_the_two_parties_read(asked):
    assert _check(reader=Listener(role=SENDER)) == "allow"
    assert _check(reader=Listener(role="mc/t0")) == "not_party"
    assert _check(Message(to_role="operating/t01")) == _check(Message(to_role=None)) == "not_party"


def test_unknown_class_or_project_is_never_read(asked):
    for bad in BAD:
        assert _check(Message(data_class=bad)) == "class_not_enabled"
    # The provider rule is asked for the project of the sender, so another id there is no evidence.
    for bad in (*BAD, "vnx", "operating"):
        assert _check(Message(project_id=bad)) == "provider_closed"
    assert asked == []


def test_provider_rule_absent_not_true_or_raising_refuses(monkeypatch):
    monkeypatch.delattr(content_class, "provider_may_read", raising=False)
    assert _check() == "provider_closed"
    for answer in (False, None, 1, "allow"):
        monkeypatch.setattr(content_class, "provider_may_read", lambda *a, _r=answer: _r, raising=False)
        assert _check() == "provider_closed"
    monkeypatch.setattr(content_class, "provider_may_read", lambda: True)  # called with three arguments: TypeError
    assert _check() == "boundary_unreadable"
    monkeypatch.setitem(sys.modules, "content_class", None)
    assert _check() == "provider_closed"


def test_unexpected_exception_in_check_read_refuses(asked, caplog):
    caplog.set_level("DEBUG")
    assert _check(book=SimpleNamespace(roles=SimpleNamespace(get={}.__getitem__))) == "policy_unavailable"
    assert "KeyError" in caplog.text and READER not in caplog.text


def test_refused_view_holds_no_text_of_the_sender():
    view = rp.refused_view(Message(), "provider_closed")
    assert view == {"message_id": "M-1f0c9a7b2d3e4f56", "from_role": SENDER, "reason": "provider_closed"}
    odd = Message(message_id="sender-text", from_role="vnx-dev/t0\nsender-text")
    for reason in ("sender-text", "allow", None, ["x"]):
        assert list(rp.refused_view(odd, reason).values()) == [None, None, "policy_unavailable"]


@pytest.mark.parametrize("field", ["body", "ref", "idempotency_key", "note"])
def test_secret_in_each_field_is_refused_without_its_value(field, caplog):
    caplog.set_level("DEBUG")
    fields = {"body": "Please check the timer.", "ref": None, "idempotency_key": "timer-1", "note": None}
    assert rp.scan_secret(fields) == "allow"
    assert rp.scan_secret({**fields, field: f"see {SECRET} now"}) == "secret_detected"
    assert "github_token" in caplog.text and SECRET not in caplog.text


def test_scan_that_cannot_judge_refuses(monkeypatch, caplog):
    caplog.set_level("DEBUG")
    for bad in (None, {}, [], "text", {"body": 7}, {"body": b"x"}):
        assert rp.scan_secret(bad) == "secret_detected"
    for broken in ({}.__getitem__, lambda _t: None):  # the first raises KeyError with the text in it
        monkeypatch.setattr(secret_patterns, "find", broken)
        assert rp.scan_secret({"body": SECRET}) == "secret_detected"
    monkeypatch.setitem(sys.modules, "secret_patterns", None)
    assert rp.scan_secret({"body": "x"}) == "secret_detected"
    assert SECRET not in caplog.text


@pytest.mark.skipif(importlib.util.find_spec("agent_messages") is None, reason="agent_messages (MSG-1) is absent")
def test_with_the_real_ledger_records(asked, tmp_path):
    import agent_messages
    message_id = "M-" + hashlib.sha256(f'["{SENDER}","timer-1"]'.encode()).hexdigest()[:16]
    head = '"schema":"agent_message/1","event_id":"E-000000000000000%d","ts":"2026-12-22T15:00:00Z","project_id":"%s"'
    listener = ('{"message_id":null,"event":"listener",' + head + ',"role":"%s","action":"registered","session":"s%d",'
                '"harness":"claude_code","account":"vnx","pid":4242,"pid_started":"Tue Dec 22 14:58:51 2026",'
                '"generation":%d,"run_id":null,"decision":null}\n')
    sent = ('{"message_id":"%s","event":"sent",' + head + ',"from_role":"%s","to_role":"%s","from_session":"s1",'
            '"from_account":"vnx","from_harness":"claude_code","generation":1,"idempotency_key":"timer-1",'
            '"kind":"request","data_class":"own","body":"Check.","ref":null,"reply_to":null}\n')
    ledger = tmp_path / "messages.ndjson"
    ledger.write_text(listener % (1, "vnx-dev", SENDER, 1, 1) + listener % (2, "operating", READER, 2, 2)
                      + sent % (message_id, 3, "vnx-dev", SENDER, READER), encoding="utf-8")
    ledger.chmod(0o600)
    fold = agent_messages.read_fold(tmp_path)
    assert _check(fold.messages[message_id], fold.listeners[READER]) == "allow"


@pytest.mark.skipif(not hasattr(content_class, "provider_may_read"),
                    reason="content_class.provider_may_read (MSG-2d) is absent")
def test_with_the_real_provider_rule(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert _check() in ("boundary_unreadable", "provider_closed")
    (tmp_path / ".vnx").mkdir()
    (tmp_path / ".vnx" / "content_boundary.json").write_text(json.dumps({"version": 1, "provider_class_rules": [
        {"provider": "claude", "classes": ["public", "own"], "projects": ["vnx-dev"],
         "decision": "B-20261222-9b71eea2"}]}), encoding="utf-8")
    assert _check() == "allow"
    assert _check(reader=Listener(harness="codex")) == "provider_closed"
