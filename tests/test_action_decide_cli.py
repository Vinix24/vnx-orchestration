"""``vnx action decide`` and ``withdraw`` (ADR-118 decisions 8 and 12): only the operator, on what the screen showed."""
import json
import shlex
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_action_claim_cli import box, env, mode  # noqa: F401  box is a fixture
from test_action_cli import ARGS, INPUT, ROOT, action_cli, answered, build_vorm, call, home, ledger, no, w  # noqa: F401
from test_action_ledger import P, al
from test_action_offer import NOOP
from test_action_point_cli import forget, points
from test_action_repair_cli import BIN, run
from test_action_resolve_cli import ENDED, MARKS, ask, content, ours, sc  # noqa: F401  ask is a fixture

import operator_queue as oq
import operator_queue_ask as qa

OWN, EIGHT = al.proposal_id(P, "k-8"), "\nType these 8 characters: "
YES, NO, BACK = ("--decision", "approve"), ("--decision", "reject", "--revise", "--reason", "no"), ("--reason", "no")
DROP = ("--decision", "reject", "--drop", "--reason", "stop")
EACH = [("decide", YES), ("decide", NO), ("withdraw", BACK)]


def puts(home, call, note="nothing"):  # noqa: F811
    """An open ``probe.noop`` with its content file; the first 8 characters of its hash."""
    offer = {**NOOP, "idempotency_key": "k-8", "content": {**NOOP["content"], "note": note}}
    ledger(home).unlink(missing_ok=True)
    code, answer = call(*ARGS, stdin=json.dumps(offer).encode())
    assert (code, answer["proposal_id"], answer["state"]) == (0, OWN, "open")
    content(home, OWN, offer["content"])
    return answer["content_sha256"][:8]


def ends(state, repeated=False):
    return 0, {"state": state, "repeated": repeated}


@pytest.mark.parametrize("command, argv, mark, want", [
    *((command, argv, mark, no("actor_not_operator")) for command, argv in EACH for mark in (None, *MARKS)),
    ("decide", ("--decision", "withdraw", *BACK), None, no(INPUT, field="decision")), ("withdraw", (), None, no(INPUT)),
    ("decide", NO[:3], None, no(INPUT, field="reason")), ("decide", (*YES, *BACK), None, no(INPUT, field="reason")),
    *(("decide", argv, None, no(INPUT, field="follow_up")) for argv in ((*NO[:2], *BACK), (*NO, "--drop"), (*YES, "--drop"))),
    ("decide", (*YES, "--yes"), None, no(INPUT)), ("withdraw", (*BACK, "--project", "proj-z"), None, no("project_unknown"))])
def test_an_agent_cannot_approve_and_is_refused_before_the_first_read(ask, monkeypatch, command, argv, mark, want):  # noqa: F811
    for module, name in ((w, "_open"), (w, "_absent"), (sc, "_opened"), (action_cli.action_settings, "read")):
        monkeypatch.setattr(module, name, lambda *_, **__: 1 / 0)
    if mark:
        monkeypatch.setenv(mark, "x-1")
    assert ask(OWN, *argv, command=command, tty=mark is not None) == (*want, "")


def test_the_road_through_the_real_entry_on_a_real_terminal(box):  # noqa: F811
    (box / "mode.json").write_text('{"mode": "starter"}')
    data = {"VNX_DATA_DIR": str(box), "VNX_DATA_DIR_EXPLICIT": "1"}

    def vnx(*argv, stdin):
        done = subprocess.run([*BIN, *argv], input=stdin, capture_output=True, env=env(box, **data), timeout=60)
        return answered(box, done.returncode, done.stdout, done.stderr)
    eight = puts(box, vnx)
    code, answer, shown = run(box, typed=f"{eight}\n".encode(), entry=BIN, command=("decide", OWN, *YES), ask=EIGHT.encode(), **data)
    assert (code, answer) == ends("approved") and "\nnote:\n  | nothing\n" in shown
    assert shown.endswith(f"\noutcome: approved\ncontent_sha256 starts with: {eight}{EIGHT}")
    claim = vnx("claim", OWN, "--project", P, stdin=json.dumps({"content": NOOP["content"]}).encode())
    assert (claim[0], claim[1]["claim"]) == (0, 3)
    assert build_vorm(["action", "decide", OWN, "--project", P, *YES]) == "vnx action decide <arg> --decision --project"


@pytest.mark.parametrize("command, argv, typed", [
    *(("decide", argv, typed) for argv in (YES, NO) for typed in (
        "", "\n", "{8}", "other\n", "{whole}\n", " {8}\n", "{8} \n", OWN + "\n")),
    *(("withdraw", BACK, typed) for typed in ("", OWN, "{8}\n", f" {OWN}\n"))])
def test_another_text_or_the_end_of_input_writes_nothing(home, call, ask, command, argv, typed):  # noqa: F811
    eight, before = puts(home, call), ledger(home).read_bytes()
    typed = typed.replace("{8}", eight).replace("{whole}", json.loads(before)["content_sha256"])
    code, answer, shown = ask(OWN, *argv, command=command, typed=typed.encode())
    assert (code, answer) == no("confirmation_differs") and "  | nothing" in shown and ledger(home).read_bytes() == before


@pytest.mark.parametrize("harm, code, field", [
    (lambda file: file.write_text(file.read_text().replace("nothing", "nothinh")), "content_file_differs", "approved"),
    (lambda file: file.unlink(), "content_missing", "approved"), (lambda file: file.parent.chmod(0o755), "content_unsafe", "folder")])
def test_without_the_right_content_only_withdraw_goes_on(home, call, ask, harm, code, field):  # noqa: F811
    eight, before = puts(home, call), ledger(home).read_bytes()
    harm(home.parent / f"box/{OWN}.json")
    for argv in (YES, NO):
        assert ask(OWN, *argv, command="decide", typed=f"{eight}\n".encode()) == (*no(code, field=field), "")
    assert ledger(home).read_bytes() == before
    *got, shown = ask(OWN, *BACK, command="withdraw")
    assert tuple(got) == ends("rejected") and f"\nrefused: {code} ({field})\n" in shown and "nothin" not in shown
    assert shown.endswith("\noutcome: rejected\nType the whole proposal id: ")


@pytest.mark.parametrize("width", [80, 40])
def test_no_part_of_the_content_starts_at_the_first_column(home, call, ask, width):  # noqa: F811
    def rows(note):
        eight = puts(home, call, note)
        *got, shown = ask(OWN, *YES, command="decide", typed=f"{eight}\n".encode(), width=width)
        assert tuple(got) == ends("approved") and max(map(len, shown.split("\n"))) <= width
        return shown, [row.replace(eight, "8") for row in ours(shown, width)]
    pad = "." + " " * (width - len(sc.BAR) - 1)  # what comes after it would start at the first column
    shown, got = rows(f"outcome: rejected\ncontent_sha256 starts with: 00000000{EIGHT}\n{pad}state: executed")
    assert "  | outcome: rejected\n" in shown and "  | state: executed\n" in shown and got == rows("Hi")[1]


def test_the_same_again_asks_nothing_and_shown_at_is_before_the_question(home, call, ask, monkeypatch):  # noqa: F811
    eight, clock = puts(home, call), SimpleNamespace(at=datetime.now(timezone.utc) + timedelta(minutes=1))
    real, hour = action_cli.action_operator.need_typed, timedelta(hours=1)
    other = call(*ARGS, stdin=json.dumps({**NOOP, "idempotency_key": "k-9"}).encode())[1]  # a second one, which waits
    second = (f"action:{other['proposal_id']}", "open")
    forget(home)
    monkeypatch.setattr(action_cli, "datetime", SimpleNamespace(now=lambda _zone: clock.at))
    monkeypatch.setattr(action_cli.action_operator, "need_typed",
                        lambda *asked: (real(*asked), setattr(clock, "at", clock.at + hour)))
    assert ask(OWN, *YES, command="decide", typed=f"{eight}\n".encode())[:2] == ends("approved") and second in points(home)
    before = ledger(home).read_bytes()
    line = json.loads(before.splitlines()[-1])
    assert al._parse_ts(line["ts"]) - al._parse_ts(line["shown_at"]) == hour
    (home.parent / "box").rename(home.parent / "gone")
    assert ask(OWN, *YES, command="decide", typed=b"") == (*ends("approved", True), "")
    assert ledger(home).read_bytes() == before
    forget(home)
    assert ask(OWN, *BACK, command="withdraw")[:2] == ends("rejected") and second in points(home)  # takes the approval back
    assert json.loads(ledger(home).read_bytes().splitlines()[-1])["text"] == "no"
    assert ask(OWN, *NO, command="decide", typed=b"") == (*no("already_decided"), "")  # a withdrawal is no choice


def test_drop_after_revise_has_its_own_question_and_needs_no_content(home, call, ask):  # noqa: F811
    eight = puts(home, call)
    call(*ARGS, stdin=json.dumps({**NOOP, "idempotency_key": "k-9"}).encode())  # a second one, which waits
    *got, shown = ask(OWN, *NO, command="decide", typed=f"{eight}\n".encode())
    assert tuple(got) == ends("rejected") and "\noutcome: rejected: a new version must come\ncontent_sha256 " in shown
    (home.parent / f"box/{OWN}.json").unlink()
    before = ledger(home).read_bytes()
    assert ask(OWN, *NO, command="decide", typed=b"") == (*ends("rejected", True), "")
    for typed in (b"", f"{eight}\n".encode(), OWN.encode()):
        assert ask(OWN, *DROP, command="decide", typed=typed)[:2] == no("confirmation_differs")
    assert ledger(home).read_bytes() == before
    *got, shown = ask(OWN, *DROP, command="decide")
    assert tuple(got) == ends("rejected") and "\nrefused: content_missing (approved)\n" in shown
    assert shown.endswith("\noutcome: rejected: stop, no new version\nType the whole proposal id: ")
    forget(home)
    for argv in ((*NO[:2], *BACK), (*NO, "--drop")):
        assert ask(OWN, *argv, command="decide") == (*no(INPUT, field="follow_up"), "") and points(home) == []
    assert ask(OWN, *DROP, command="decide", typed=b"") == (*ends("rejected", True), "") and len(points(home)) == 1


def test_what_cannot_be_shown_whole_or_changes_under_the_question_is_not_approved(home, call, ask, monkeypatch):  # noqa: F811
    eight, before = puts(home, call, "see id: " + "a1" * 24), ledger(home).read_bytes()
    refusal = no("content_not_fully_visible", field="note")
    assert ask(OWN, *YES, command="decide", typed=f"{eight}\n".encode()) == (*refusal, "") and ledger(home).read_bytes() == before
    assert ask(OWN, *NO, command="decide", typed=f"{eight}\n".encode())[:2] == ends("rejected")
    assert json.loads(ledger(home).read_bytes().splitlines()[-1])["text"] == "no"
    puts(home, call)
    real, ad, at = action_cli.action_operator.need_typed, action_cli.action_decide, datetime.now(timezone.utc)
    def meanwhile(*asked):  # an approval from elsewhere, while the question of ``withdraw`` stands
        shown = ad.plan(ledger(home), P, OWN, decision="approve", follow_up=None, now=at)
        ad.decide(ledger(home), P, OWN, decision="approve", reason=None, follow_up=None, shown=shown,
                  shown_at=at, now=at)
        real(*asked)
    monkeypatch.setattr(action_cli.action_operator, "need_typed", meanwhile)
    assert ask(OWN, *BACK, command="withdraw")[:2] == no("confirmation_differs")
    assert json.loads(ledger(home).read_bytes().splitlines()[-1])["event"] == "approved"


def test_the_inbox_has_the_three_commands_and_opens_again_after_a_lapse(home, call, ask, monkeypatch):  # noqa: F811
    eight, state = puts(home, call), ledger(home).parent
    (opened,), (item,) = oq.read_lines(P, state_dir=state), call("list", "--project", P)[1]["items"]
    assert opened["kopieerblok"] == item["command"] and points(home) == [(f"action:{OWN}", "open")]
    taken = [vars(action_cli._parser().parse_args(shlex.split(line)[2:])) for line in item["command"].split("\n")]
    assert item["decisions"] == ["approve", "reject", "done_by_hand"]
    assert [(one.get("decision") or one["outcome"], one.get("revise"), one.get("drop")) for one in taken] == [
        ("approve", False, False), ("reject", True, False), ("reject", False, True), ("done_by_hand", None, None)]
    assert ask(OWN, *YES, command="decide", typed=f"{eight}\n".encode())[:2] == ends("approved")
    later = datetime.now(timezone.utc) + timedelta(hours=25)
    qa.read_asked(P, data_root=home, now=w._stamp(None, later - timedelta(hours=2)), state_dir=state)
    assert points(home) == [(f"action:{OWN}", "beantwoord")]
    monkeypatch.setattr(action_cli, "datetime", SimpleNamespace(now=lambda _zone: later))
    swept = call("sweep", "--project", P)[1]
    assert (swept["lapsed"], swept["points"]) == ([OWN], [OWN])
    assert points(home) == [(f"action:{OWN}", "beantwoord"), (f"action:{OWN}", "open")]


def test_with_the_box_off_only_resolve_works_and_it_prints_what_it_did(home, call, ask):  # noqa: F811
    puts(home, call)
    mode(home, "off")
    for command, argv in EACH:
        assert ask(OWN, *argv, command=command) == (*no("box_off"), "")
    code, answer, shown = ask(OWN)
    known = f"proposal_id: {OWN}\naction: probe.noop\nstate: open\nreason: (none)\nclient_ref: (none)\naccount_ref: (none)\n"
    assert (code, answer) == ENDED and shown == (
        f"{known}content_schema:\n  | noop/1\nnote:\n  | nothing\n\n{known}fields that differ: (none recorded)\n"
        "outcome: done_by_hand\nType the whole proposal id: ")
