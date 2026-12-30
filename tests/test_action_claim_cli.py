"""``vnx action claim`` (ADR-118 decisions 6 and 12): exit 0 comes at most once. The home, ids and texts are invented."""
import io
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from test_action_cli import (ARGS, GOOD, INPUT, MARK, ROOT, action_cli, action_offer, answered, build_vorm, call,  # noqa: F401
                             home, ledger, no, setting, w)
from test_action_offer import MAIL, OWN, TOKEN, al
from test_action_probe_ledger import PASSED, raw

CLAIM = ("claim", OWN, "--project", "proj-a", "--observed-account", "box-a")
SCRIPT, SHA = [sys.executable, str(ROOT / "scripts/action_cli.py")], action_offer.action_content.sha256


def says(**change):
    return json.dumps({"content": {**MAIL["content"], **change}}).encode()


def mode(home, value, **more):
    setting(ledger(home).parent, {"VNX_BUSINESS": value, **more}, "proj-a")


@pytest.fixture
def box(home, call):  # noqa: F811
    """An approved proposal and a passed probe of this moment: the command has no other clock than that of the machine."""
    assert call(*ARGS)[1]["state"] == "approved"
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ledger(home).with_name("action_probe.ndjson").write_bytes(
        raw({**PASSED, "ts": stamp, "started_at": stamp, "day": stamp[:10]}))
    mode(home, "on")
    return home


def env(home, **more):  # noqa: F811
    return {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(home), **more}


def claimed(home):  # noqa: F811
    lines = [json.loads(line) for line in ledger(home).read_text().splitlines()]
    return [line for line in lines if line["event"] == "claimed"]


@pytest.mark.parametrize("entry", [[f"{ROOT}/bin/vnx"], [sys.executable, "-Pm", "vnx_cli.main"]], ids=["bin", "pip"])
def test_both_entries_claim_in_the_ledger_of_the_named_project(box, entry):
    (box / "mode.json").write_text('{"mode": "starter"}')
    done = subprocess.run([*entry, "action", *CLAIM], input=says(), capture_output=True, env=env(
        box, VNX_DATA_DIR=str(box), VNX_DATA_DIR_EXPLICIT="1", PYTHONPATH=str(ROOT) if entry[1:] else ""))
    code, answer = answered(box, done.returncode, done.stdout, done.stderr)
    (line,) = claimed(box)
    assert (code, answer) == (0, {"claim": line["seq"], "lease_until": line["lease_until"]})
    assert line["observed_account"] == "box-a" and not ledger(box, "proj-b").exists()
    assert build_vorm(["action", *CLAIM]).startswith("vnx action claim ")


def test_twenty_processes_at_once_give_one_claim(box):
    pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
    calls = [subprocess.Popen([*SCRIPT, *CLAIM], env=env(box), **pipes) for _ in range(20)]
    for one in calls:  # each waits for its stdin, so they go on together
        one.stdin.write(says())
        one.stdin.flush()
    for one in calls:
        one.stdin.close()
        one.stdin = None  # else communicate() flushes it
    results = [(one, *one.communicate()) for one in calls]
    got = [answered(box, one.returncode, out, err) for one, out, err in results]
    (line,) = claimed(box)
    good = [answer for code, answer in got if code == 0]
    assert good == [{"claim": line["seq"], "lease_until": line["lease_until"]}]
    assert [one for one in got if one[0] != 0] == [no("already_claimed")] * 19


def test_a_lost_answer_is_exit_1_and_never_comes_again(box, call):  # noqa: F811
    reads, writes = os.pipe()
    os.close(reads)
    with open(writes, "wb", buffering=0) as gone:
        assert subprocess.run([*SCRIPT, *CLAIM], input=says(), stdout=gone, env=env(box)).returncode == 1
    before = ledger(box).read_bytes()
    assert len(claimed(box)) == 1
    assert call(*CLAIM, stdin=says()) == no("already_claimed") and ledger(box).read_bytes() == before


def waits(monkeypatch, turn):
    """The operator does ``turn`` while the call waits: after its first checks, before it holds the lock."""
    real = w._lock

    def lock(path, kind):
        if path.name == "action_proposals.ndjson":
            turn()
        return real(path, kind)
    monkeypatch.setattr(w, "_lock", lock)


@pytest.mark.parametrize("argv, stdin, value, code", [
    (CLAIM, says(), "off", "box_off"), (CLAIM, says(), "shadow", "claims_closed"),
    (CLAIM, says(), "trial", "pair_not_for_mode"), (ARGS, GOOD, "off", "box_off"),
    (ARGS, GOOD.replace(b"k-9", b"k-8"), "off", "box_off")], ids=range(5))
def test_the_switch_that_turns_while_the_call_waits(box, call, monkeypatch, argv, stdin, value, code):  # noqa: F811
    before = ledger(box).read_bytes()
    waits(monkeypatch, lambda: mode(box, value))
    exits, answer = call(*argv, stdin=stdin)
    assert (exits, answer["code"]) == (2, code) and ledger(box).read_bytes() == before


def test_the_numbers_are_those_under_the_lock(box, call, monkeypatch):  # noqa: F811
    waits(monkeypatch, lambda: mode(box, "on", VNX_ACTION_CLAIM_LEASE_S="60", VNX_ACTION_EXPIRY_H="1"))
    offer = {**MAIL, "idempotency_key": "k-8", "action": "probe.noop", "data_class": "own", "client_ref": None,
             "account_ref": None, "content": {"content_schema": "noop/1", "note": "x"}}
    assert call(*CLAIM, stdin=says())[0] == call(*ARGS, stdin=json.dumps(offer).encode())[0] == 0
    _, claim, offered = [json.loads(line) for line in ledger(box).read_text().splitlines()]
    for line, end, seconds in ((claim, "lease_until", 60), (offered, "expires_at", 3600)):
        assert (al._parse_ts(line[end]) - al._parse_ts(line["ts"])).total_seconds() == seconds


def test_another_content_ends_the_approval(box, call):  # noqa: F811
    assert call(*CLAIM, stdin=says(text=f"{MARK} {TOKEN}")) == no("content_changed")
    assert call(*CLAIM, stdin=says()) == no("content_changed") and not claimed(box)


def test_a_secret_that_was_approved_is_told_nowhere(box, call):  # noqa: F811
    text = f"{MARK} {TOKEN}"  # ``offer`` refuses it today, so its hash is planted
    old, new = SHA(MAIL["content"]), SHA({**MAIL["content"], "text": text})
    ledger(box).write_text(ledger(box).read_text().replace(old, new))
    before = ledger(box).read_bytes()
    assert call(*CLAIM, stdin=says(text=text)) == no("content_holds_secret", field="text", pattern="github_token")
    assert ledger(box).read_bytes() == before


@pytest.mark.parametrize("stdin, field", [
    (b"", "stdin"), (b"[]", "stdin"), (b"{}", "content"), (says()[:-1] + b',"' + MARK.encode() + b'":"x"}', None),
    (SimpleNamespace(isatty=lambda: True, buffer=io.BytesIO(says())), "stdin")], ids=range(5))
def test_stdin_that_is_not_exactly_the_content(box, call, stdin, field):  # noqa: F811
    before = ledger(box).read_bytes()
    assert call(*CLAIM, stdin=stdin) == no(INPUT, **({"field": field} if field else {}))
    assert ledger(box).read_bytes() == before


@pytest.mark.parametrize("argv, want", [
    (CLAIM[:4], no("account_not_observed", field="account_ref")),
    ((*CLAIM[:5], ""), no(INPUT, field="observed_account")), ((*CLAIM[:5], TOKEN), no(INPUT, field="observed_account")),
    (("claim", MARK, *CLAIM[2:]), no(INPUT, field="proposal_id")),
    *((argv, no(INPUT)) for argv in ((*CLAIM, MARK), (*CLAIM, "--probe"), CLAIM[:5], CLAIM[:2], CLAIM[:1] + CLAIM[2:]))],
    ids=range(9))
def test_wrong_arguments(box, call, argv, want):  # noqa: F811
    before = ledger(box).read_bytes()
    assert call(*argv, stdin=says()) == want and ledger(box).read_bytes() == before
