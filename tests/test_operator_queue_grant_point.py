"""ADR-116 SG-2: the ``grant:`` point in the operator inbox, with invented content in tmp_path and the real writers."""
import shlex
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(_ROOT / "scripts" / "lib"), str(_ROOT / "scripts"), str(_ROOT / "tests")]

import actor_class  # noqa: E402
import inbox_cli  # noqa: E402
import morning_agenda  # noqa: E402
import operator_queue as oq  # noqa: E402
import operator_queue_ask as qa  # noqa: E402
import standing_grants as sg  # noqa: E402
from test_standing_grants_accept import BLOCK, BODY, OTHER_SHA, PID, POINT, QUESTION, REF, SHA, accept, add  # noqa: E402

T0, WORKER = {"CLAUDE_ROLE": "orchestrator"}, {"VNX_DISPATCH_ID": "dlv-x"}
IN_TIME, LAST, AT_END = "2026-12-23T12:55:00Z", "2027-01-06T11:59:59Z", "2027-01-06T12:00:00Z"
ANSWERED = ("beantwoord", IN_TIME)


@pytest.fixture()
def box(tmp_path):
    add(tmp_path, "proposed", proposal=BODY, proposal_sha256=SHA, proposed_by="operating/t0")
    return tmp_path


def inbox(box):
    path = box / oq.LEDGER_FILENAME
    return path.read_bytes() if path.exists() else b""


def ask(box, **over):
    return qa.ask(PID, **{"bron": "besluit", "ref": REF, "vraag": QUESTION, "kopieerblok": BLOCK, "sluit_bij": "x",
                          "opened_by": "T0", "now": "2026-12-23T12:30:00Z", "state_dir": box, **over})


def opened(box, *channels):
    assert ask(box)["point_id"] == POINT
    for channel in channels:
        oq.append_line(PID, "presented", {"point_id": POINT, "kanaal": channel, "sessie": "s1"},
                       now="2026-12-23T12:50:00Z", state_dir=box)


def answer(box, quote=BLOCK, env=T0, now=IN_TIME, **over):
    return qa.answer(PID, POINT, quote=quote, vastgelegd_door="T0", now=now, state_dir=box, env=env, isatty=False, **over)


def read(box, now):
    """``(state, evidence)`` of the point after the reader ran at ``now``; an open point has its reason as evidence."""
    qa.read_asked(PID, data_root=box, now=now, state_dir=box)
    point = oq.read_state(PID, state_dir=box)["points"][POINT]
    return point["state"], point["bewijs"] or point["unknown_reden"]


def refused(box, kind, match, call):
    before = inbox(box)
    with pytest.raises(kind, match=match) as caught:
        call()
    assert inbox(box) == before and str(box) not in str(caught.value) and "operating" not in str(caught.value)


def test_asked_presented_answered_and_closed_gives_the_grant(box, monkeypatch, capsys):
    monkeypatch.setenv(actor_class.ROLE_MARKER, "orchestrator")
    monkeypatch.setattr(oq, "_now", lambda: IN_TIME)
    opened(box, "kickoff")
    assert read(box, IN_TIME) == ("open", None)
    command = shlex.split(morning_agenda.decide_command("decision", POINT, REF))
    assert command == ["vnx", "inbox", "answer", POINT, "--quote", BLOCK]
    assert inbox_cli.main(["--project-id", PID, "--state-dir", str(box), "--logdir", str(box / "log"), *command[2:]]) == 0
    assert "decision B-" in capsys.readouterr().out  # the register takes this answer like every other
    assert read(box, IN_TIME) == ANSWERED and b'"beantwoord_door": "t0_namens_operator"' in inbox(box)
    assert accept(box).proposal_sha256 == SHA


@pytest.mark.parametrize("match, over", [
    ("bron promote", {"bron": "promote"}), ("only with bron besluit", {"bron": "vraag"}),
    *(("grant:<proposal_sha256>", {"ref": ref}) for ref in (
        "grant:", REF[:-1], REF + "a", f"grant:{SHA.upper()}", REF + "\n", " " + REF)),
    ("does not know", {"ref": f"grant:{OTHER_SHA}"}), ("only for a pr:<n>", {"ceiling": 5}),
    *(("are not the ones", {"vraag": text}) for text in (QUESTION.replace("most 3", "most 2"), QUESTION + " ", None)),
    *(("are not the ones", {"kopieerblok": text}) for text in (BLOCK.replace("accept", "accepT"), BLOCK + "\n", "", None))])
def test_only_the_exact_point_of_a_known_proposal_opens(box, match, over):
    refused(box, qa.RefRefused, match, lambda: ask(box, **over))
    assert inbox(box) == b"" and ask(box)["point_id"] == POINT  # the refused try did not block the real one
    before = inbox(box)
    assert ask(box) is None and inbox(box) == before


def damage(box, how):
    path = box / sg.LEDGER
    whole = path.read_bytes()
    path.unlink()
    if how == "folder":
        path.mkdir()
    elif how != "gone":
        path.write_bytes(whole + how)
    return lambda: (path.rmdir() if how == "folder" else path.unlink(missing_ok=True), path.write_bytes(whole))


DAMAGE = [("gone", "does not know"), ("folder", "ledger_unreadable"), (b"{\n", "ledger_unreadable")]


@pytest.mark.parametrize("how, why", DAMAGE)
def test_without_a_readable_ledger_nothing_opens_or_closes_until_the_repair(box, how, why):
    repair = damage(box, how)
    refused(box, qa.RefRefused, why, lambda: ask(box))
    repair()
    opened(box)
    repair = damage(box, how)
    state, reason = read(box, AT_END)
    assert state == "open" and why in reason and str(box) not in reason
    before = inbox(box)
    assert read(box, AT_END) == (state, reason) and inbox(box) == before  # the same reason is written once
    repair()
    assert read(box, LAST)[0] == "open"
    assert read(box, AT_END) == ("vervallen", f"expired {AT_END}")


@pytest.mark.parametrize("who", ["worker", "automation", "unknown", "", None])
def test_only_operator_and_t0_answer(box, monkeypatch, who):
    opened(box, "kickoff")
    if who not in ("worker", "unknown"):  # `derive` gives these for no environment
        monkeypatch.setattr(actor_class, "derive", lambda *_: who)
    refused(box, oq.QueueRefused, f"^answer: actor class {who} may not grant",
            lambda: answer(box, env=WORKER if who == "worker" else {}))
    assert read(box, IN_TIME) == ("open", None)


def test_the_operator_answers_at_a_terminal(box):
    opened(box, "mc")
    assert qa.answer(PID, POINT, quote=BLOCK, vastgelegd_door="T0", now=IN_TIME, state_dir=box, env={}, isatty=True)


@pytest.mark.parametrize("channels, match, over", [
    ((), "other than cli", {}), (("cli",), "other than cli", {}), (("kickoff",), "--grant needs a pr:<n>", {"grant": True}),
    (("kickoff",), "quote is empty", {"quote": " "}), (("kickoff",), "quote is empty", {"quote": None})])
def test_a_refused_answer_leaves_the_point_open(box, channels, match, over):
    opened(box, *channels)
    refused(box, oq.QueueRefused, match, lambda: answer(box, **over))
    assert read(box, IN_TIME) == ("open", None)


def test_the_presentation_is_looked_up_again_under_the_lock(box, monkeypatch):
    opened(box, "kickoff")
    real, first = oq.append_line, inbox(box).splitlines(keepends=True)[0]

    def later(*args, **kw):  # another writer replaced the file after the first check
        (box / oq.LEDGER_FILENAME).write_bytes(first)
        return real(*args, **kw)
    monkeypatch.setattr(oq, "append_line", later)
    with pytest.raises(oq.QueueRefused, match="other than cli"):
        answer(box)
    assert inbox(box) == first


@pytest.mark.parametrize("quote", ["yes", BLOCK + " ", BLOCK.upper()])
def test_another_text_is_recorded_and_closes_but_grants_nothing(box, quote):
    opened(box, "kickoff")
    assert answer(box, quote)["citaat"] == quote
    refused(box, oq.QueueRefused, "already answered", lambda: answer(box))
    assert read(box, AT_END) == ANSWERED  # given in time, read later
    refused(box, oq.QueueRefused, "the point is closed", lambda: answer(box))
    with pytest.raises(sg.InputRefused, match="answer_differs"):
        accept(box)


@pytest.mark.parametrize("now", [None, "", "x", "2027-01-07T12:00:00", 7])
def test_a_reader_without_a_clock_closes_nothing(box, now):
    opened(box)
    assert qa._eval_grant(qa._Source(PID, box, now=now, state_dir=box), SHA, {"point_id": POINT})[0] == "unknown"


def test_a_malformed_reference_from_another_writer_is_neither_answered_nor_closed(box):
    bad = oq.open_point(PID, bron=2, ref=REF[:-1], vraag="q", sluit_bij="x", opened_by="t", state_dir=box)["point_id"]
    refused(box, oq.QueueRefused, "the source decides", lambda: qa.answer(
        PID, bad, quote=BLOCK, vastgelegd_door="T0", state_dir=box, env=T0, isatty=False))
    qa.read_asked(PID, data_root=box, now=AT_END, state_dir=box)
    assert oq.read_state(PID, state_dir=box)["points"][bad]["state"] == "open"
    assert morning_agenda.decide_command("decision", bad, REF[:-1]) is None
