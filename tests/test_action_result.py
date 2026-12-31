"""action_result (ADR-118 decisions 5, 6 and 12): only an equal read-back ends as executed. Ids and texts are invented."""
import pytest
from test_action_claim import HELD, Claims, has, sha
from test_action_ledger_write import stopping
from test_action_offer import MAIL, NONE, OWN, TOKEN, P, ac, al, at, json, line, now, out, put, r
from test_action_offer import box as offers, home  # noqa: F401  its register, boundary file and home

import action_result as ar

GONE, UNSURE = "service_refused", "executor_unsure"
NOTHING = dict.fromkeys(("claimed", "read_back", "observed_account", "result_ref", "reason"))
MISSING, DIFFERS = ("unknown", "readback_missing", ()), ("unknown", "readback_differs", ("subject",))


class Results(Claims):
    """A claimed proposal with the box switched off since; ``no`` of ``Claims`` now judges the result."""
    def __init__(self, folder, base=MAIL):
        super().__init__(folder, base)
        self.number, self.outcome, self.minute = super().claim().claim, "executed", 12
        self.mode("off")
        whole = {**NOTHING, "claimed": self.content, "read_back": self.content, "observed_account": "box-a", "result_ref": "r-1"}
        self.good = {"executed": whole, "not_started": {**NOTHING, "reason": GONE}, "unknown": {**NOTHING, "reason": UNSURE},
                     "observed": {**NOTHING, "read_back": {**self.content, "subject": "sent"}}}
        self.said = {**whole}

    def claim(self):
        return ar.result(self.ledger, P, self.own, claim=self.number, outcome=self.outcome, data=self.said, now=now(self.minute))

    def says(self, outcome="executed", **change):
        self.outcome, self.said = outcome, {**self.good[outcome], **change}
        return self

    def gives(self, state, reason, differs, repeated=False):
        """The answer and its one line, or none when it is the same result again."""
        before = self.bytes()
        assert self.claim() == ar.Result(state, reason, differs, repeated)
        assert self.bytes().startswith(before) and self.bytes().count(b"\n") == before.count(b"\n") + (not repeated)
        assert not [text for text in (TOKEN, out.MARK) if text in self.bytes().decode()]


box = pytest.fixture(lambda offers: Results(offers.home))


def told(**fields):
    return lambda box: box.said.update(fields)


@pytest.mark.parametrize("base", [MAIL, HELD])
def test_a_read_back_that_differs_in_any_one_field_is_never_executed(offers, base):  # noqa: F811
    box = Results(offers.home, base)
    before, good = box.bytes(), box.content
    cases = [(name, {**good, name: [out.MARK + "@example.org"] if isinstance(value, list) else out.MARK + value})
             for name, value in good.items()] + [(name, {k: v for k, v in good.items() if k != name}) for name in good]
    for name, read_back in [*cases, ("content_schema", {**good, TOKEN: "x"})]:
        box.ledger.write_bytes(before)
        box.says(read_back=read_back).gives("unknown", "readback_differs", (name,))
        assert box.says().no() == "difference_seen"
        assert box.says(read_back={}).no() == "difference_seen"  # another difference than the recorded one
    box.ledger.write_bytes(before)
    box.says(observed_account="box-b").gives("unknown", "readback_differs", ("account",))
    assert box.says().no() == "difference_seen"


def test_the_names_stand_in_the_order_of_the_kind_and_none_twice(box):
    changed = {**box.content, "account": "box-b", "subject": "x", "text": "x"}
    box.says(read_back=changed, observed_account="box-b").gives("unknown", "readback_differs", ("account", "subject", "text"))


@pytest.mark.parametrize("change, want", [
    ({"read_back": None}, MISSING), ({"observed_account": None}, MISSING), ({"read_back": 5, "observed_account": None}, MISSING),
    *(({"read_back": bad}, ("unknown", "readback_unreadable", ())) for bad in ("", out.MARK, 5, [], [TOKEN], False))])
def test_without_a_readable_read_back_it_is_unknown_and_a_later_equal_one_ends_it(box, change, want):
    box.says(**change).gives(*want)
    box.gives(*want, repeated=True)
    box.says().gives("executed", None, ())


def test_a_result_after_the_lease(box):
    box.minute = 26
    assert box.says("not_started").no(more=1) == "transition_refused"  # the one line is of the sweep
    assert box.says("unknown").no() == box.says(read_back=None).no() == "transition_refused"
    before = box.bytes()
    box.says().gives("executed", None, ())
    box.ledger.write_bytes(before)
    box.says(read_back={**box.content, "subject": "x"}).gives(*DIFFERS)


@pytest.mark.parametrize("outcome, bad", [
    ("executed", {"claimed": [None], "read_back": [], "result_ref": [None, 5, "a b", TOKEN], "observed_account": [5, "a@example.org", TOKEN],
                  "reason": [GONE, 5]}),
    ("not_started", {**dict.fromkeys(NOTHING, ["x", {}, 0]), "reason": [None, 5, [GONE], UNSURE, "x"]}),
    ("unknown", {"claimed": ["x", {}], "read_back": ["x", {}], "observed_account": [5, f"see {out.MARK}", TOKEN],
                 "result_ref": [5, f"see {out.MARK}", TOKEN], "reason": [None, 5, "readback_differs", GONE, "lease_passed"]}),
    ("observed", {**dict.fromkeys(NOTHING, ["x", {}, 0]), "read_back": [None, "x", {}, {**MAIL["content"], "subject": 5}]})])
def test_each_field_missing_null_filled_and_of_another_type(box, outcome, bad):
    for name in NOTHING:
        box.says(outcome).said.pop(name)
        assert box.no() == f"input_invalid: {name}"
        for value in bad[name]:
            assert box.says(outcome, **{name: value}).no() == f"input_invalid: {name}", value
    assert box.says(outcome, **{TOKEN: 1}).no() == "input_invalid"
    for box.said in (None, "x", [TOKEN]):
        assert box.no() == "input_invalid"


# In the order of the codes: what breaks a good result, and the answer.
ORDER = [
    (has(own="A-1"), "input_invalid: proposal_id"), *((has(number=bad), "input_invalid: claim") for bad in (None, True, "2", 0)),
    *((has(outcome=bad), "input_invalid: outcome") for bad in (None, "done", ["executed"])),
    (told(reason=GONE), "input_invalid: reason"), (lambda box: box.ledger.write_bytes(box.bytes() + b"x\n"), "ledger_damaged"),
    (has(minute=-50), "clock_went_back"), (has(own=NONE), "proposal_unknown"), (has(number=1), "claim_mismatch"),
    *((told(claimed=bad), "claimed_content_differs") for bad in ({**MAIL["content"], "text": out.MARK + TOKEN}, {}, "x")),
    (lambda box: (box.says(read_back={}).claim(), box.says()), "difference_seen")]


@pytest.mark.parametrize("first, end", [(n, n + more) for n in range(len(ORDER)) for more in (1, 2)])
def test_each_code_alone_and_before_its_neighbour(box, first, end):
    for ruin, _ in reversed(ORDER[first:end]):
        ruin(box)
    assert box.no() == ORDER[first][1]


HAND, SENT = "hand", ("observed", {})
DONE, OTHER, FAIL, DIFFER = ("executed", {}), ("executed", {"result_ref": "r-2"}), ("not_started", {}), ("executed", {"read_back": {}})


@pytest.mark.parametrize("road, last, code", [
    ([DIFFER, HAND], DONE, "difference_seen"), ([DIFFER], FAIL, "transition_refused"), ([DONE], OTHER, "already_ended"),
    ([DONE], FAIL, "already_ended"), ([DONE, SENT], DIFFER, "already_ended"), ([FAIL], DONE, "already_ended"),
    ([FAIL], ("not_started", {"reason": "thread_gone"}), "already_ended"), ([("unknown", {}), HAND], ("unknown", {}), "already_ended"),
    ([("unknown", {})], FAIL, "transition_refused"), *((road, SENT, "transition_refused") for road in ([], [FAIL], [DIFFER]))])
def test_each_state_that_the_result_does_not_fit(box, road, last, code):
    for step in road:
        put(box.ledger, 12, line(HAND, 9)) if step == HAND else box.says(step[0], **step[1]).claim()
    assert box.says(last[0], **last[1]).no() == code


def test_the_same_result_again_gives_no_line_for_each_outcome(box):
    before = box.bytes()
    for outcome, change, want in (("not_started", {}, ("dead_letter", GONE, ())), ("unknown", {}, ("unknown", UNSURE, ())),
                                  ("executed", {"read_back": {**box.content, "subject": "x"}}, DIFFERS),
                                  ("executed", {}, ("executed", None, ()))):
        box.ledger.write_bytes(before)
        box.says(outcome, **change).gives(*want)
        box.gives(*want, repeated=True)
    assert json.loads(box.bytes()[len(before):]) == {
        **line("done", 9), "revision_of": None, "seq": 3, "schema": "action_proposal/2", "project_id": P, "ts": at(12), "claim": 2,
        "readback_sha256": sha(box.content), "observed_account": "box-a", "result_ref": "r-1"}
    for subject in ("sent", "edited"):
        box.says("observed", read_back={**box.content, "subject": subject}).gives("executed", None, ())
        box.gives("executed", None, (), repeated=True)
        one = al.fold(box.bytes(), P).proposals[OWN]
        assert (one.result_ref, one.final_sha256) == ("r-1", sha(box.said["read_back"]))
    box.says().gives("executed", None, (), repeated=True)


def test_a_stop_at_each_byte_of_the_line_is_never_executed(box, monkeypatch):
    before = box.bytes()
    box.gives("executed", None, ())
    for stop in range(len(box.bytes()) - len(before)):
        box.ledger.write_bytes(before)
        with monkeypatch.context() as patch, pytest.raises(ac.ActionRefused, match="write_failed"):
            stopping(patch, stop)
            box.claim()
        if stop:
            assert box.no() == "ledger_damaged"
            r.repair(box.ledger, P, basis="damaged", expected=(OWN,), now=now(12))
            assert box.no() == "claim_mismatch"
        assert al.fold(box.bytes(), P).proposals[OWN].state == ("unknown" if stop else "claimed")
