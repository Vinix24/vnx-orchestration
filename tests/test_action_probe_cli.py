"""``vnx action probe`` (ADR-118 decision 11): a timer acts on its exit code. The home, ids and texts are invented."""
import fcntl
import io
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_action_claim_cli import CLAIM, SCRIPT, env, mode, says
from test_action_cli import ARGS, GOOD, INPUT, MARK, MAX, ROOT, TOKEN, action_cli, build_vorm, home, ledger, w  # noqa: F401
from test_action_ledger import ID
from test_action_offer import PAIR, al
from test_action_point_cli import NEVER, old, points
from test_action_probe_ledger import FULL, PASSED, raw

PROBE = ("probe", "--project", "proj-a", "--trigger", "timer")
SEEN, FORM, BAD = (*PROBE, "--observed"), "vnx-probe/1", "observed_invalid"
ENTRIES = {"bin": [f"{ROOT}/bin/vnx", "action"], "pip": [sys.executable, "-Pm", "vnx_cli.main", "action"], "script": SCRIPT}


def saw(got="box-a", **change):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = {"account_ref": "box-a", "observed_account": got, "observed_at": now, "error": None, **change}
    return json.dumps({"probe_form": FORM, "accounts": [row]}).encode()


def store(home, project="proj-a"):  # noqa: F811
    return ledger(home, project).with_name("action_probe.ndjson")


def runs(home):  # noqa: F811
    lines = store(home).read_text().splitlines() if store(home).exists() else []
    return [line["result"] for line in map(json.loads, lines) if line["event"] == "probe_result"]


def told(home, code, out, err):  # noqa: F811
    """One line of JSON on stdout, and what was typed or sent stands nowhere else."""
    texts = [out, err, *(path.read_bytes() for path in home.rglob("*") if path.is_file())]
    assert not [text for text in texts for hidden in (MARK, TOKEN) if hidden.encode() in text]
    assert out.endswith(b"\n") and out.count(b"\n") == 1 and b"box-" not in err and b"Traceback" not in err, err
    answer = json.loads(out)
    assert answer["contract"] == "vnx-action/1" and answer["ok"] is ("code" not in answer)
    return code, answer


def vnx(home, *argv, stdin=b"", entry="bin"):  # noqa: F811
    (home / "mode.json").write_text('{"mode": "starter"}')
    done = subprocess.run([*ENTRIES[entry], *argv], input=stdin, capture_output=True, timeout=120, env=env(
        home, VNX_DATA_DIR=str(home), VNX_DATA_DIR_EXPLICIT="1", PYTHONPATH=str(ROOT) if entry == "pip" else ""))
    return told(home, done.returncode, done.stdout, done.stderr)


@pytest.fixture
def ask(home, monkeypatch, capfdbinary):  # noqa: F811
    def run(*argv, stdin=object()):  # an object that cannot be read
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)) if isinstance(stdin, bytes) else stdin)
        return told(home, action_cli.main(list(argv)), *capfdbinary.readouterr())
    return run


def is_no(got, code, exits=2, **more):
    detail = ": ".join([code, *more.values()][:2])
    assert got == (exits, {"contract": "vnx-action/1", "probe_form": FORM, "ok": False, "code": code, "detail": detail, **more})


def test_a_passed_run_opens_the_claims_and_a_failed_one_closes_them(home):  # noqa: F811
    (home / ".vnx/content_boundary.json").write_text(json.dumps({"version": 1, "client_account_rules": [{**PAIR, "trial": True}]}))
    mode(home, "trial")
    second = al.proposal_id("proj-a", "k-8")
    for offer in (GOOD, GOOD.replace(b"k-9", b"k-8")):
        assert vnx(home, *ARGS, stdin=offer)[1]["state"] == "approved"
    code, answer = vnx(home, *CLAIM, stdin=says())
    assert (code, answer["code"]) == (2, "probe_stale") and "probe_form" not in answer
    code, answer = vnx(home, *SEEN, stdin=saw())
    assert (code, answer["result"], answer["trigger"], answer["row"]["days"]) == (0, "passed", "timer", 1)
    assert list(answer) == list(FULL)  # the example of the ADR, in its order
    assert vnx(home, *CLAIM, stdin=says())[0] == 0
    code, answer = vnx(home, *SEEN, stdin=saw("box-b"))
    assert (code, answer["result"], answer["reasons"], answer["good_until"]) == (4, "failed", ["account_mismatch"], None)
    code, answer = vnx(home, "claim", second, *CLAIM[2:], stdin=says())
    assert (code, answer["code"]) == (2, "probe_stale") and runs(home) == ["passed", "failed"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_without_observed_an_open_stdin_holds_nothing_up_and_the_claims_stay_closed(home, entry):  # noqa: F811
    mode(home, "on")
    assert vnx(home, *ARGS, stdin=GOOD)[0] == 0
    reads, writes = os.pipe()  # stays open and empty until the command has ended
    try:
        more = {"VNX_DATA_DIR": str(home), "VNX_DATA_DIR_EXPLICIT": "1", "PYTHONPATH": str(ROOT) if entry == "pip" else ""}
        done = subprocess.run([*ENTRIES[entry], *PROBE], stdin=reads, capture_output=True, timeout=120, env=env(home, **more))
    finally:
        os.close(reads)
        os.close(writes)
    code, answer = told(home, done.returncode, done.stdout, done.stderr)
    assert (code, answer["result"], answer["reasons"]) == (3, "partial", ["observed_half_absent"])
    assert vnx(home, *CLAIM, stdin=says())[1]["code"] == "probe_stale"


def test_the_pip_entry_from_the_folder_of_another_project(home):  # noqa: F811
    for stdin, want in ((saw(), 0), (saw("box-b"), 4), (saw(None, error="login_failed"), 3)):
        assert vnx(home, *SEEN, "--json", stdin=stdin, entry="pip")[0] == want
    is_no(vnx(home, *SEEN, stdin=MARK.encode(), entry="pip"), BAD, field="stdin")
    assert runs(home) == ["passed", "failed", "partial"] and not store(home, "proj-b").exists()
    assert build_vorm(["action", *SEEN]) == "vnx action probe --observed --project --trigger"


@pytest.mark.parametrize("stdin", [
    b"null", b"", b"[]", b"{", b"0", b'"' + MARK.encode() + b'"', saw()[:-1] + b',"x":1}', saw().ljust(MAX + 1), None,
    SimpleNamespace(isatty=lambda: True, buffer=io.BytesIO(saw()))],
    ids="null empty list half zero text number large closed terminal".split())
def test_observed_without_one_json_object_is_no_run(home, ask, stdin):  # noqa: F811
    before = sorted(home.rglob("*"))
    is_no(ask(*SEEN, stdin=stdin), BAD, field="stdin")
    assert sorted(home.rglob("*")) == before  # no line, so ``null`` is not a run without ``--observed``


@pytest.mark.parametrize("argv, code, more", [
    (("probe",), INPUT, {}), (PROBE[:3], INPUT, {}), (("probe", *PROBE[3:]), INPUT, {}), ((*PROBE, MARK), INPUT, {}),
    ((*PROBE, "--" + MARK), INPUT, {}), ((*PROBE, "--observed=" + MARK), INPUT, {}), (("--x", *PROBE), INPUT, {}),
    ((*PROBE[:4], MARK), INPUT, {"field": "trigger"}), (("probe", "--project", "proj-z", *PROBE[3:]), "project_unknown", {}),
    ((*SEEN, "--project", "../proj-a"), "project_unknown", {})], ids=range(10))
def test_wrong_flags_have_the_form_of_the_probe_too(home, ask, argv, code, more):  # noqa: F811
    is_no(ask(*argv), code, **more)
    assert not store(home).exists()
    for other in (("offer",), ("repair", "--probe"), ()):
        assert "probe_form" not in ask(*other)[1]


def test_the_box_on_off_makes_no_file(home, ask):  # noqa: F811
    mode(home, "off")
    before = sorted(home.rglob("*"))
    is_no(ask(*PROBE), "box_off")
    is_no(ask(*SEEN, stdin=saw()), "box_off")
    assert sorted(home.rglob("*")) == before


def test_each_other_refusal_and_error_has_the_exit_code_of_the_table(home, ask, monkeypatch):  # noqa: F811
    is_no(ask(*SEEN, stdin=saw(TOKEN)), BAD, field="observed_account")
    is_no(ask(*SEEN, stdin=json.dumps({MARK: TOKEN}).encode()), BAD)
    monkeypatch.setattr(w, "LOCK_WAIT_S", 0)
    with open(f"{store(home)}.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        is_no(ask(*SEEN, stdin=saw()), "lock_timeout", 1)
    store(home).write_bytes(b"x\n")
    is_no(ask(*SEEN, stdin=saw()), "ledger_damaged", 78)
    ahead = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store(home).write_bytes(raw({**PASSED, "ts": ahead, "started_at": ahead, "day": ahead[:10]}))
    is_no(ask(*SEEN, stdin=saw()), "clock_went_back")
    boundary = home / ".vnx/content_boundary.json"
    boundary.write_text(json.dumps({"version": 1, "client_account_rules": [{**PAIR, "project": "proj-b"}]}))
    is_no(ask(*PROBE), "client_unbound")
    boundary.unlink()
    is_no(ask(*PROBE), "account_rules_unreadable")
    for result, error in ((lambda *_, **__: open(MARK), "FileNotFoundError"), (lambda *_, **__: {"result": "good"}, "KeyError"),
                          (lambda *_, **__: {"result": None}, "KeyError"), (lambda *_, **__: {}, "KeyError")):
        monkeypatch.setattr(action_cli.action_probe, "run", result)
        code, answer = ask(*PROBE)
        assert (code, answer["code"], answer["detail"], answer["probe_form"]) == (1, "internal_error", error, FORM)


def test_a_run_leaves_the_box_and_the_inbox_as_they_were(home, ask):  # noqa: F811
    ledger(home).write_bytes(old("offer", **NEVER))  # it waits, so a command that opens points would open one
    before, box = ask("list", "--all", "--closed"), ledger(home).read_bytes()
    assert ask(*SEEN, stdin=saw())[0] == 0 and ask(*PROBE)[0] == 3
    is_no(ask(*SEEN, stdin=b"null"), BAD, field="stdin")
    assert ask("list", "--all", "--closed") == before and ledger(home).read_bytes() == box
    assert points(home) == [] and not [*ledger(home).parent.glob("operator_queue*")]
    probed = store(home).read_bytes()
    swept = ask("sweep", "--project", "proj-a")[1]
    assert [swept[name] for name in ("expired", "lapsed", "lease_passed", "points")] == [[], [], [], [ID]]
    assert store(home).read_bytes() == probed and points(home) == [(f"action:{ID}", "open")]
