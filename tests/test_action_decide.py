"""action_decide (ADR-118 decisions 4, 5, 8 and 12): a person decides, on what the screen showed. Ids and texts are invented."""
import importlib.util

import pytest
from test_action_claim import Claims, now, out, setting, sha
from test_action_ledger_schema2 import step
from test_action_ledger_write import refused, w
from test_action_offer import NOOP, OWN, REF, TOKEN, P, al, box as offers, home, json  # noqa: F401  two of them are fixtures
from test_action_resolve import ID, made

ad = importlib.import_module("action_decide") if importlib.util.find_spec("action_decide") else None
YES, NO, BACK = DECISIONS = ("approve", "reject", "withdraw")
AGAIN, STEP, DECIDED, OVER, NEW = "repeated", "transition_refused", "already_decided", "already_ended", "rejected"
TABLE = {  # each state by its road, and what the three decisions give there
    "offer": ("approved", NEW, NEW), "offer approve lapse": ("approved", NEW, NEW), "offer approve void": (STEP, NEW, NEW),
    "offer approve": (AGAIN, DECIDED, NEW), "offer reject": (DECIDED, DECIDED, AGAIN), "offer expire": (OVER,) * 3,
    **dict.fromkeys(("lost", "rule", "log", "rule void", "log void"), (STEP,) * 3),
    **{f"{first} claim{end}": (STEP,) * 3 for first in ("offer approve", "rule", "log") for end in ("", " differ", " lease")},
    **{f"{first} {end}": (OVER,) * 3 for first in ("offer approve", "rule", "log")
       for end in ("claim done", "claim fail", "claim differ dead", "expire", "hand")}}


class Desk(Claims):
    """An open proposal of minute 10 with its content file; an approval holds for one hour."""
    def __init__(self, folder):
        super().__init__(folder.resolve(), NOOP)
        self.ledger.write_bytes(self.bytes().splitlines(True)[0])
        setting(self.state, {"VNX_ACTION_APPROVAL_TTL_H": "1"}, P)
        self.folder, self.file = self.home / "box", self.home / f"box/{OWN}.json"
        self.folder.mkdir(0o700), self.file.touch(0o600), self.holds_note("nothing")

    def holds_note(self, note):  # as if ``offer`` had taken it, with the right hash in its line
        old, self.content["note"] = sha(self.content), note
        self.ledger.write_bytes(self.bytes().replace(old.encode(), sha(self.content).encode()))
        self.file.write_text(json.dumps(self.content))

    def plan(self, decision=YES, minute=11, follow="revise"):
        return ad.plan(self.ledger, P, self.own, decision=decision, follow_up=follow if decision == NO else None, now=now(minute))

    def screen(self, decision=YES):
        return ad.screen(self.plan(decision), decision=decision, folder=str(self.folder), project_id=P,
                         project_root=self.home / "tool", boundary=out.cc.load_boundary())

    def decide(self, decision=YES, minute=11, shown=None, reason="no", at=None, follow="revise"):
        return ad.decide(self.ledger, P, self.own, decision=decision, reason=None if decision == YES else reason,
                         follow_up=follow if decision == NO else None,
                         shown=shown or self.plan(decision, minute, follow), shown_at=at or now(minute), now=now(minute))

    def follows(self, key):
        self.own = self.offer({**NOOP, "idempotency_key": key, REF: self.own}).proposal_id

    def keeps(self, code, call, *args):
        before = self.bytes()
        refused(code, call, *args)
        assert self.bytes() == before


@pytest.fixture
def desk(offers):  # noqa: F811
    assert ad, "the operator cannot decide yet"  # without the module each test fails here, not on an import
    return Desk(offers.home)


@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize("road", TABLE)
def test_each_state_against_each_decision(desk, road, decision):
    want, minute = TABLE[road][DECISIONS.index(decision)], 41 if {"lapse", "lease", "expire"} & {*road.split()} else 10
    before, desk.own = made(desk.ledger, road), ID
    if want in (STEP, DECIDED, OVER):
        desk.keeps(want, desk.plan, decision, minute)
        return desk.keeps(want, desk.decide, decision, minute, "not the plan")  # that is the last check
    shown = desk.plan(decision, minute)
    assert shown == w.read(desk.ledger, P).proposals[ID] and desk.bytes() == before
    if want != AGAIN:
        desk.keeps("confirmation_differs", desk.decide, decision, minute, "not the plan")
        assert desk.decide(decision, minute, shown, f" no, see {TOKEN} ", now(minute - 1)) == ad.Decided(want, False)
        ts, shown_at, ends = (w._stamp(None, now(minute + more)) for more in (0, -1, 60))
        own = {"approval_expires_at": ends} if decision == YES else {
            "text": out.ao.masked(f"no, see {TOKEN}"), "follow_up": "revise" if decision == NO else None, "round": 1}
        written, before = json.loads(desk.bytes()[len(before):]), desk.bytes()
        assert {**written, "event": want, "ts": ts, "shown_at": shown_at, "key_id": None,
                "schema": "action_proposal/2", **own} == written and TOKEN not in str(written)
    assert desk.decide(decision, minute + 1, reason="another") == ad.Decided("approved" if decision == YES else NEW, True)
    assert desk.bytes() == before


ASKED = ((YES, None), (BACK, None), (NO, "revise"), (NO, "drop"))
SAID = {**dict.fromkeys(("first", BACK), (DECIDED, AGAIN, DECIDED, DECIDED)), "revise": (DECIDED, DECIDED, AGAIN, NEW),
        "revise next": (DECIDED, DECIDED, AGAIN, DECIDED), "drop": (DECIDED, DECIDED, DECIDED, AGAIN)}


@pytest.mark.parametrize("asked", ASKED)
@pytest.mark.parametrize("said", SAID)
def test_what_is_asked_on_a_rejection(desk, said, asked):
    made(desk.ledger, "offer reject" if said == "first" else "offer")
    want, desk.own = SAID[said][ASKED.index(asked)], ID
    if said != "first":
        desk.decide(BACK if said == BACK else NO, follow=said.split()[0])
    if "next" in said:
        desk.follows("k-10")
    before, desk.own, (decision, follow) = desk.bytes(), ID, asked
    if want == DECIDED:
        desk.keeps(want, desk.plan, decision, 11, follow)
        return desk.keeps(want, desk.decide, decision, 11, "not the plan", "no", None, follow)
    assert desk.decide(decision, 12, reason="other", follow=follow) == ad.Decided(NEW, want == AGAIN)
    new = [json.loads(one) for one in desk.bytes()[len(before):].splitlines()]
    assert [(one["follow_up"], one["round"], one["text"]) for one in new] == [("drop", 1, "other")] * (want == NEW)


def test_the_third_revise_in_a_chain(desk, monkeypatch):
    rounds, real = lambda most: setting(desk.state, {"VNX_ACTION_REVISION_ROUNDS": most}, P), w._lock
    for key in ("k-10", "k-11"):
        assert desk.decide(NO).state == NEW
        desk.follows(key)
    desk.keeps("revision_limit", desk.plan, NO), desk.keeps("revision_limit", desk.decide, NO, 11, "not the plan")
    rounds("3")
    shown, before = desk.plan(NO), desk.bytes()
    with monkeypatch.context() as patch:
        patch.setattr(w, "_lock", lambda *args: rounds("2") or real(*args))  # lower while the question stands
        desk.keeps("revision_limit", desk.decide, NO, 11, shown)
    assert desk.decide(NO, follow="drop").state == NEW and json.loads(desk.bytes()[len(before):])["round"] == 3
    desk.ledger.write_bytes(before), rounds("3")
    assert not desk.decide(NO).repeated and rounds("1") is None and desk.decide(NO).repeated


def test_a_lost_offer_in_the_chain_does_not_close_the_second_choice(desk):
    desk.ledger.write_bytes(
        step(1, "offer") + step(2, "reject", follow_up="revise") + step(3, "offer", 2, of=1)
        + step(4, "reject", 2, follow_up="revise", round=2) + step(5, "offer", 3, of=1, state="unknown", reason="offer_lost"))
    desk.own = al.proposal_id(P, "k-2")  # its round is 2, and the chain now counts three offers
    assert desk.decide(NO, follow="drop") == ad.Decided(NEW, False)
    last = json.loads(desk.bytes().splitlines()[-1])
    assert (last["proposal_id"], last["follow_up"], last["round"]) == (desk.own, "drop", 2)
    assert desk.decide(NO, follow="drop").repeated


def test_the_road_to_one_claim_and_the_end_of_an_approval(desk):
    assert "  | nothing" in desk.screen() and desk.decide(minute=12, at=now(500)) == ad.Decided("approved", False)
    before, desk.minute = desk.bytes(), 71 + 59 / 60  # one second before the limit
    assert json.loads(before.splitlines()[1])["shown_at"] == w._stamp(None, now(12))  # never later than the line
    assert desk.decide(minute=50).repeated and desk.bytes() == before and desk.claim().claim == 3
    desk.ledger.write_bytes(before)
    desk.minute = 72
    assert desk.no(more=1) == "approval_lapsed" and desk.decide(minute=72) == ad.Decided("approved", False)
    desk.content["note"] = "nothinh"
    assert desk.no(more=1) == "content_changed"
    desk.keeps(STEP, desk.plan, YES, 72)
    assert desk.decide(NO, 72).state == NEW


@pytest.mark.parametrize("decision", DECISIONS)
def test_the_switch(desk, monkeypatch, decision):
    before, shown, real = desk.bytes(), desk.plan(decision), w._lock
    for mode in ("shadow", "trial", "on"):
        desk.mode(mode)
        assert not desk.decide(decision).repeated
        desk.ledger.write_bytes(before)
    monkeypatch.setattr(w, "_lock", lambda *args: desk.mode("off") or real(*args))  # turned while the call waits
    for held in (before, before + b"x\n"):  # the second time it is off from the start, with a damaged ledger
        desk.ledger.write_bytes(held)
        desk.keeps("box_off", desk.decide, decision, 11, shown)
    desk.keeps("box_off", desk.plan, decision)


ROW, CLASS = '"probe.noop", "class": "outward", "open": true, "account_check": false', "content_class_refused"
HARM = [  # what breaks a good screen, the refusal, and the last line of ``withdraw``
    *((lambda desk, old=old, new=new: desk.row(ROW, ROW.replace(old, new)), "register_changed", "  | nothing")
      for old, new in (("true", "false"), ("outward", "internal_consequence"), ("false", "true"))),
    (lambda desk: desk.row('["own", ', "["), "register_changed", f"refused: {CLASS} (data_class)"),
    (lambda desk: desk.row("probe.noop", "probe.other"), "register_changed", f"refused: {CLASS}"),
    (lambda desk: desk.folder.chmod(0o755), "content_unsafe: folder", "refused: content_unsafe (folder)"),
    (lambda desk: desk.file.unlink(), "content_missing: approved", "refused: content_missing (approved)"),
    (lambda desk: desk.file.write_text("{}"), "content_file_differs: approved", "refused: content_file_differs (approved)"),
    (lambda desk: desk.boundary.unlink(), f"{CLASS}: boundary_file", f"refused: {CLASS} (boundary_file)"),
    (lambda desk: desk.holds_note(TOKEN), "content_holds_secret: note", "refused: content_holds_secret (note)")]


@pytest.mark.parametrize("harm, code, last", HARM)
def test_each_refusal_of_the_screen_and_withdraw_goes_on(desk, harm, code, last):
    harm(desk), desk.keeps(code, desk.screen, YES), desk.keeps(code, desk.screen, NO)
    assert desk.screen(BACK)[-1] == last and TOKEN not in str(desk.screen(BACK)) and desk.decide(BACK).state == NEW


def test_a_masked_place_and_the_order_of_the_screen(desk):
    desk.holds_note("see id: " + "a1" * 24)  # the box takes this pattern in, and masks it on the way out
    desk.keeps("content_not_fully_visible: note", desk.screen)
    desk.ledger.write_bytes(desk.bytes().replace(b'"account_ref":null', f'"account_ref":"{TOKEN}"'.encode()))
    desk.keeps("content_not_fully_visible: account_ref", desk.screen)
    shown = desk.screen(NO)
    assert {"account_ref: <secret>", "  | see id: <secret>"} <= {*shown} and not {TOKEN, "a1" * 24} & {*" ".join(shown).split()}
    for harm, code, _ in (HARM[8], HARM[7], HARM[0]):  # each goes before the ones that stand already
        harm(desk)
        desk.keeps(code, desk.screen)


@pytest.mark.parametrize("decision, between, minute, code", [
    (NO, "", 10 + 72 * 60, OVER), (BACK, "claim", 12, STEP), (YES, "next", 12, OVER), (BACK, YES, 12, "confirmation_differs")])
def test_a_change_between_plan_and_decide_leaves_no_line_of_the_decision(desk, decision, between, minute, code):
    if between == "claim":
        desk.decide()
    shown = desk.plan(decision)
    {"": desk.bytes, "claim": desk.claim, YES: desk.decide,
     "next": lambda: desk.offer({**NOOP, "idempotency_key": "k-10", REF: OWN})}[between]()
    before = desk.bytes()
    refused(code, desk.decide, decision, minute, shown)
    assert [json.loads(one)["event"] for one in desk.bytes()[len(before):].splitlines()] == ([] if between else ["expired"])


@pytest.mark.parametrize("own, decision, reason, follow, field", [
    *((OWN, NO, reason, "drop", "reason") for reason in (None, 5, "", " \n", "x" * 501)), (OWN, YES, "", None, "reason"),
    ("A-1", NO, "no", "drop", "proposal_id"), (OWN, None, "no", None, "decision"), (OWN, [YES], "no", None, "decision"),
    *((OWN, NO, "no", follow, "follow_up") for follow in (None, "", "again", True, ["revise"])),
    (OWN, YES, None, "drop", "follow_up"), (OWN, BACK, "no", "revise", "follow_up")])
def test_what_is_asked(desk, own, decision, reason, follow, field):
    refused(f"input_invalid: {field}", ad.asked, own, decision, reason, follow)
    if field != "reason":
        desk.keeps(f"input_invalid: {field}", lambda: ad.plan(desk.ledger, P, own, decision=decision, follow_up=follow, now=now(11)))
    desk.keeps(f"input_invalid: {field}", lambda: ad.decide(desk.ledger, P, own, decision=decision, reason=reason, shown=None,
                                                            follow_up=follow, shown_at=now(11), now=now(11)))
    assert ad.asked(OWN, YES, None, None) is None and ad.asked(OWN, BACK, f" {'x' * 500}\n", None) == "x" * 500
