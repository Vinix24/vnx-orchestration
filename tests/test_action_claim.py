"""action_claim and action_probe (ADR-118 decisions 6 and 10): one claim or one code. Ids and texts are invented."""
import pytest
from test_action_ledger_write import stopping
from test_action_offer import MAIL, NONE, NOOP, OWN, TOKEN, Box, P, ac, al, at, json, line, now, out, put, r, setting, traceback
from test_action_offer import box as offers, has as pair, home  # noqa: F401  its register, boundary file and pair
from test_action_probe_ledger import FAILED, PARTIAL, PASSED, raw

import action_claim
import action_probe

HELD, sha = {**NOOP, "account_ref": "box-a"}, out.ao.action_content.sha256


def runs(state, *found):  # a result and the minute of its start per line, all written at minute 8
    (state / "action_probe.ndjson").write_bytes(b"".join(
        raw({**{"passed": PASSED, "partial": PARTIAL, "failed": FAILED}[name], "seq": seq, "ts": at(8),
             "started_at": at(int(start)), "day": at(8)[:10]}) for seq, (name, start) in enumerate(map(str.split, found), 1)))


class Claims(Box):
    """An approved proposal of minute 10 and a good claim on it at minute 11."""
    def __init__(self, folder, base=MAIL):
        super().__init__(folder)
        self.state, self.content, self.observed, self.own = folder / "state", {**base["content"]}, base["account_ref"], OWN
        self.mode("on")
        runs(self.state, "passed 5")
        if self.offer(base).state == "open":
            put(self.ledger, 10, line("approve", 9, content_sha256=sha(self.content)))
        self.minute = 11

    def mode(self, value):
        setting(self.state, {"VNX_BUSINESS": value}, P)

    def planted(self, text):  # a content that ``offer`` would refuse today, with the right hash in its line
        old, self.content["text"] = sha(self.content), text
        self.ledger.write_bytes(self.bytes().replace(old.encode(), sha(self.content).encode()))

    def claim(self):
        return action_claim.claim(self.ledger, P, self.own, content=self.content, observed_account=self.observed,
                                  project_root=self.home / "tool", now=now(self.minute))

    def no(self, more=0):
        """The code and the field; the ledger has ``more`` lines more, and no planted text shows anywhere."""
        before = self.bytes()
        with pytest.raises(ac.ActionRefused) as caught:
            self.claim()
        new, shown = self.bytes()[len(before):], "".join(traceback.format_exception(caught.value))
        assert self.bytes() == before + new and new.count(b"\n") == more and bool(new) == bool(more)
        assert not [text for text in (TOKEN, out.MARK) if text in shown + self.bytes().decode()]
        return str(caught.value)


box = pytest.fixture(lambda offers: Claims(offers.home))


def has(**keys):  # fields of the content, or what the executor states
    return lambda box: (box.content if keys.keys() <= box.content.keys() else vars(box)).update(keys)


# In the order of decision 6: what breaks a good claim, and the answer.
ORDER = [
    (lambda box: box.mode("off"), "box_off"), (lambda box: box.mode("shadow"), "claims_closed"),
    (has(own="A-1"), "input_invalid: proposal_id"), (has(observed="a@example.org"), "input_invalid: observed_account"),
    (lambda box: box.ledger.write_bytes(box.bytes() + b"x\n"), "ledger_damaged"),
    (has(minute=-50), "clock_went_back"), (has(own=NONE), "proposal_unknown"),
    (lambda box: put(box.ledger, 11, line("claim", 9, content_sha256=sha(box.content))), "already_claimed"),
    (lambda box: ac._FILE.write_text("[]"), "register_unreadable: file"),
    (lambda box: box.row('"open": true', '"open": false'), "register_changed"),
    (lambda box: box.boundary.unlink(), "account_rules_unreadable"), (pair(client="client-z"), "client_unbound: client_ref"),
    (has(observed=None), "account_not_observed: account_ref"), (has(observed="box-b"), "account_mismatch: account_ref"),
    (pair(trial=True), "pair_not_for_mode: account_ref"), (lambda box: runs(box.state), "probe_stale"),
    (has(subject="a\nb"), "content_invalid: subject"),
    (has(attachments=["x"]), "attachments_not_allowed: attachments"), (has(text="Friday"), "content_changed"),
    (lambda box: box.bound(personal_roots=[str(box.home / "tool")]), "content_class_refused: personal_root"),
    (lambda box: box.planted(TOKEN), "content_holds_secret: text")]


@pytest.mark.parametrize("first, end", [(n, n + more) for n in range(len(ORDER)) for more in (1, 2)])
def test_each_code_alone_and_before_its_neighbour(box, first, end):
    for ruin, _ in reversed(ORDER[first:end]):
        ruin(box)
    assert box.no(more=ORDER[first][1] == "content_changed") == ORDER[first][1]


@pytest.mark.parametrize("probe", [0, 1])
@pytest.mark.parametrize("base, ruin, code", [
    *((base, lambda box, old=old, new=new: box.row(old, new), "register_changed") for base, old, new in (
        (MAIL, "draft.place", "draft.other"), (MAIL, '"internal_consequence", "open"', '"outward", "open"'),
        (MAIL, '["client", ', "["), (NOOP, '"account_check": false', '"account_check": true'))),
    (MAIL, lambda box: (pair(accounts=["box-a", "box-b"])(box), has(observed="box-b")(box)), "account_mismatch: account_ref"),
    (HELD, has(observed="box-b"), "account_mismatch: account_ref"), (HELD, has(observed=TOKEN), "input_invalid: observed_account"),
    (HELD, has(observed=None), "account_not_observed: account_ref"), (NOOP, lambda box: runs(box.state), "probe_stale"),
    (MAIL, lambda box: box.planted(f"see ~/Personal/{out.MARK}"), "content_class_refused: text_path"),
    (MAIL, lambda box: box.mode("trial"), "pair_not_for_mode: account_ref")])
def test_the_real_ledger_and_that_of_the_probe(offers, base, ruin, code, probe):  # noqa: F811
    box = Claims(offers.home, base)
    ruin(box)
    if probe:  # the same proposal there, with the box off and without any run
        held, box.ledger = box.bytes().replace(b"action_proposal/", b"action_probe/"), box.state / "action_probe.ndjson"
        box.ledger.write_bytes(held)
        box.mode("off")
    free = probe and code.startswith(("pair_not_for_mode", "probe_stale"))
    assert box.claim().lease_until == at(26) if free else box.no() == code


@pytest.mark.parametrize("road, code", [
    ("offer", "not_approved"), ("offer approve void", "content_changed"), ("offer approve lapse", "approval_lapsed"),
    ("lost", "state_unknown"), *(("offer " + end, "already_ended") for end in ("reject", "hand", "approve claim fail"))])
def test_each_state_that_is_not_approved(box, road, code):
    box.holds(road)
    box.ledger.write_bytes(box.bytes().replace(f'"expires_at":"{at(30)}"'.encode(), b'"expires_at":null'))
    box.own, box.minute = al.proposal_id(P, "k-1"), 40 if "lapse" in road else 10
    assert box.no() == code


def test_a_claim_after_a_withdrawn_key_says_so(box):
    box.holds("offer approve")
    put(box.ledger, 10, line("void", offered_sha256=None, reason="key_withdrawn"))  # nothing else writes it yet
    box.own = al.proposal_id(P, "k-1")
    assert box.no() == "key_withdrawn" and ac.exit_code("key_withdrawn") == 2


@pytest.mark.parametrize("minute, ts, ends", [(11, 11, 26), (9, 10, 25)])
def test_the_whole_line_and_a_stop_at_each_byte_of_it(box, monkeypatch, minute, ts, ends):
    loads, load, before, box.minute = [], out.cc.load_boundary, box.bytes(), minute
    monkeypatch.setattr(out.cc, "load_boundary", lambda *args: loads.append(1) or load(*args))
    assert box.offer().repeated and loads == [1]  # judged whole, and no line
    box.row("Place a draft", "Put a draft")  # so the register is another one than at the offer
    assert box.claim() == action_claim.Claim(2, at(ends)) and loads == [1, 1]
    new = box.bytes()[len(before):]
    assert json.loads(new) == {**line("claim", 9), "revision_of": None, "seq": 2, "schema": "action_proposal/2", "project_id": P,
                               "ts": at(ts), "content_sha256": sha(MAIL["content"]), "lease_until": at(ends),
                               "register_sha256": ac.load().sha256}
    assert box.no() == "already_claimed"
    box.minute = ends
    assert box.no(more=1) == box.no() == "state_unknown"  # the one line is of the sweep
    box.minute += 26 * 60  # the approval of a rule has no time limit
    for stop in range(len(new)):
        box.ledger.write_bytes(before)
        with monkeypatch.context() as patch, pytest.raises(ac.ActionRefused, match="write_failed"):
            stopping(patch, stop)
            box.claim()
        if stop:
            assert box.no() == "ledger_damaged"
            r.repair(box.ledger, P, basis="damaged", expected=(OWN,), now=now(box.minute))
        assert box.no() == "state_unknown" if stop else box.bytes() == before and box.claim().claim == 2


def test_each_changed_character_of_a_mail(box):
    before, good = box.bytes(), box.content
    for name, text in {**good, "to": good["to"][0], "cc": "", "bcc": "", "attachments": ""}.items():
        for place, char in enumerate(text):
            new = text[:place] + ("q" if char != "q" else "z") + text[place + 1:]
            box.content = {**good, name: [new] if name == "to" else new}
            if name == "content_schema" or (name, char) == ("to", "@"):
                assert box.no() == f"content_invalid: {name}"
                continue
            assert box.no(more=1) == "content_changed"
            assert json.loads(box.bytes()[len(before):]).items() >= {"offered_sha256": sha(box.content), "reason": "content_changed"}.items()
            box.content = good
            assert box.no() == "content_changed"
            box.ledger.write_bytes(before)


@pytest.mark.parametrize("found, when, want", [
    ("partial 5", (9,), None), ("passed 5,partial 6", (9,), 5), ("passed 5,failed 6", (9,), None), ("passed 5", (65,), None),
    ("failed 5,passed 6", (9,), 6), ("failed 7,passed 6", (9,), None), ("passed 6,failed 5", (9,), None),
    ("passed 5", (65, -1), 5), ("passed 5", (3,), 5), ("passed 5", (3, -1), None)])
def test_the_newest_good_run(tmp_path, found, when, want):
    newest, ledger = lambda: action_probe.newest_good(tmp_path, P, now(*when), 1), tmp_path / "action_probe.ndjson"
    assert newest() is None and not list(tmp_path.glob("action_*"))  # no file
    runs(tmp_path, *found.split(","))
    assert newest() == (None if want is None else now(want))
    ledger.write_bytes(ledger.read_bytes() + b"x\n")
    assert newest() is None
