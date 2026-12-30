"""``vnx action result`` (ADR-118 decisions 6 and 12): exit 0 says that the line stands. The home, ids and texts are invented."""
import io
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from test_action_claim_cli import CLAIM, SCRIPT, SHA, box, env, mode, says  # noqa: F401
from test_action_cli import ARGS, GOOD, INPUT, MARK, ROOT, answered, build_vorm, call, home, ledger, no  # noqa: F401
from test_action_offer import MAIL, NONE, OWN, TOKEN

RESULT = ("result", OWN, "--project", "proj-a", "--claim", "2", "--outcome", "executed")
CONTENT, OTHER = MAIL["content"], {**MAIL["content"], "to": ["someone.else@example.org"]}


def saw(**change):
    return json.dumps({"claimed": CONTENT, "read_back": CONTENT, "observed_account": "box-a", "result_ref": "r-1",
                       "reason": None, **change}).encode()


def ends(state, reason=None, differs=(), repeated=False):
    return 0, {"state": state, "reason": reason, "differs_in": list(differs), "repeated": repeated}


def results(home):  # noqa: F811
    lines = [json.loads(line) for line in ledger(home).read_text().splitlines()]
    return [line["state"] for line in lines if line["event"] == "result"]


@pytest.fixture
def held(box, call):  # noqa: F811
    """The proposal of ``box``, claimed: the claim is line 2."""
    assert call(*CLAIM, stdin=says())[1]["claim"] == 2
    return box


@pytest.mark.parametrize("entry", [[f"{ROOT}/bin/vnx"], [sys.executable, "-Pm", "vnx_cli.main"]], ids=["bin", "pip"])
def test_the_whole_road_through_both_entries(box, entry):  # noqa: F811
    (box / "mode.json").write_text('{"mode": "starter"}')
    ledger(box).unlink()  # the offer goes through the entry too
    shell = env(box, VNX_DATA_DIR=str(box), VNX_DATA_DIR_EXPLICIT="1", PYTHONPATH=str(ROOT) if entry[1:] else "")

    def run(argv, stdin):
        done = subprocess.run([*entry, "action", *argv], input=stdin, capture_output=True, env=shell, timeout=60)
        return answered(box, done.returncode, done.stdout, done.stderr)
    assert run(ARGS, GOOD)[1]["state"] == "approved" and run(CLAIM, says())[1]["claim"] == 2
    assert run(RESULT, saw()) == ends("executed")
    before = ledger(box).read_bytes()
    assert run(RESULT, saw()) == ends("executed", repeated=True) and ledger(box).read_bytes() == before
    assert results(box) == ["executed"] and not ledger(box, "proj-b").exists()
    assert build_vorm(["action", *RESULT]) == "vnx action result <arg> --claim --outcome --project"


def test_another_recipient_is_exit_0_and_unknown_and_never_executed(held, call):  # noqa: F811
    assert call(*RESULT, stdin=saw(read_back=OTHER)) == ends("unknown", "readback_differs", ["to"])
    before = ledger(held).read_bytes()
    assert call(*RESULT, stdin=saw()) == no("difference_seen") and ledger(held).read_bytes() == before


def test_a_lost_answer_is_exit_1_and_the_same_call_again_is_repeated(held, call):  # noqa: F811
    reads, writes = os.pipe()
    os.close(reads)
    with open(writes, "wb", buffering=0) as gone:
        assert subprocess.run([*SCRIPT, *RESULT], input=saw(), stdout=gone, env=env(held)).returncode == 1
    before = ledger(held).read_bytes()
    assert results(held) == ["executed"]
    assert call(*RESULT, stdin=saw()) == ends("executed", repeated=True) and ledger(held).read_bytes() == before


def test_each_outcome_is_written_with_the_box_off(held, call):  # noqa: F811
    mode(held, "off")
    before, nothing = ledger(held).read_bytes(), dict.fromkeys(json.loads(saw()))
    for outcome, reason, state in (("not_started", "service_refused", "dead_letter"), ("unknown", "executor_unsure", "unknown")):
        ledger(held).write_bytes(before)
        assert call(*RESULT[:-1], outcome, stdin=saw(**{**nothing, "reason": reason})) == ends(state, reason)
        assert results(held) == [state]
    assert call(*RESULT, stdin=saw()) == ends("executed")
    assert call(*RESULT[:-1], "observed", stdin=saw(**{**nothing, "read_back": OTHER})) == ends("executed")
    assert json.loads(ledger(held).read_text().splitlines()[-1])["final_sha256"] == SHA(OTHER)


BAD = [*((("--claim", text), no(INPUT, field="claim")) for text in ("0", "-1", "1.0", "x", "", "+2", "2_0", "\u0662", "9" * 5000, "2\n")),
       (("--claim", "3"), no("claim_mismatch")), (("--outcome", MARK), no(INPUT, field="outcome")),
       (("--project", "proj-z"), no("project_unknown")), (("--probe",), no(INPUT)), ((MARK,), no(INPUT))]


@pytest.mark.parametrize("more, want", BAD, ids=range(len(BAD)))
def test_a_wrong_argument(held, call, more, want):  # noqa: F811
    before = ledger(held).read_bytes()  # the last one of a flag counts
    assert call(*RESULT, *more, stdin=saw()) == want and ledger(held).read_bytes() == before


def test_each_required_word_and_the_id(held, call):  # noqa: F811
    before = ledger(held).read_bytes()
    for argv in (RESULT[:1] + RESULT[2:], *(RESULT[:at] + RESULT[at + 2:] for at in (2, 4, 6))):
        assert call(*argv, stdin=saw()) == no(INPUT)
    assert call("result", MARK, *RESULT[2:], stdin=saw()) == no(INPUT, field="proposal_id")
    assert call("result", NONE, *RESULT[2:], stdin=saw()) == no("proposal_unknown")
    assert ledger(held).read_bytes() == before


@pytest.mark.parametrize("stdin, field", [
    (b"", "stdin"), (b"[]", "stdin"), (None, "stdin"), (b"{}", "claimed"), (saw(**{MARK: TOKEN}), None),
    (SimpleNamespace(isatty=lambda: True, buffer=io.BytesIO(saw())), "stdin")], ids=range(6))
def test_stdin_that_is_not_exactly_the_result(held, call, stdin, field):  # noqa: F811
    before = ledger(held).read_bytes()
    assert call(*RESULT, stdin=stdin) == no(INPUT, **({"field": field} if field else {}))
    assert ledger(held).read_bytes() == before


def test_a_marker_and_a_secret_are_told_nowhere(held, call):  # noqa: F811
    hidden = {**CONTENT, "text": f"{MARK} {TOKEN}"}
    before = ledger(held).read_bytes()
    assert call(*RESULT, stdin=saw(claimed=hidden, read_back=hidden)) == no("claimed_content_differs")
    assert call(*RESULT, stdin=saw(result_ref=TOKEN)) == no(INPUT, field="result_ref")
    assert ledger(held).read_bytes() == before
    for read_back, end in ((hidden, ends("unknown", "readback_differs", ["text"])),
                           (f"{MARK} {TOKEN}", ends("unknown", "readback_unreadable"))):
        ledger(held).write_bytes(before)
        assert call(*RESULT, stdin=saw(read_back=read_back)) == end
    ledger(held).write_bytes(before.replace(SHA(CONTENT).encode(), SHA(hidden).encode()))  # as if it was approved
    assert call(*RESULT, stdin=saw(claimed=hidden, read_back=hidden)) == ends("executed")
