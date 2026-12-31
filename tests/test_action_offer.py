"""action_offer (ADR-118 decisions 2 to 5, 9 and 12): an offer is one line or nothing. Ids and texts are invented."""
import pytest
import test_action_output as out
from test_action_ledger import json, lines, raw
from test_action_output import INPUT, INVALID, REFUSED, SECRET, ac, home, traceback  # noqa: F401  its home is ours
from test_action_repair import ID, P, al, at, line, now, put, r
from test_action_settings import row as setting

import action_offer

REF, KNOWN, TOKEN, FILE = "revision_of", "known_proposal_id", out.GITHUB, (REFUSED, "boundary_file")
MAIL = {"idempotency_key": "k-9", "action": out.MAIL, "data_class": "client", "client_ref": "client-a",
        "account_ref": "box-a", "content_ref": "item-1", "trigger_ref": "t-1", "revision_of": None, KNOWN: None,
        "producer": {"provider": "claude", "model": "opus", "account": "vnx"}, "content": out.CONTENT["mail/1"]}
NOOP = {**MAIL, "action": out.NOOP, "data_class": "own", "client_ref": None, "account_ref": None,
        "content": out.CONTENT["noop/1"]}
PAIR = {"project": P, "client": "client-a", "accounts": ["box-a"], "trial": False, "decision": "B-20261223-0a1b2c3d"}
OWN, NONE, CONFLICT = al.proposal_id(P, "k-9"), "A-" + "0" * 16, ("idempotency_conflict", None)


class Box:
    def __init__(self, folder):
        self.home, self.minute, self.role, self.data = folder, 10, None, json.loads(json.dumps(MAIL))
        self.ledger, self.boundary = folder / "state/action_proposals.ndjson", folder / "boundary.json"

    def bound(self, **keys):
        self.boundary.write_text(json.dumps({**json.loads(self.boundary.read_text()), **keys}))

    def row(self, old, new):  # the first row of the register is the one of a draft
        ac._FILE.write_text(ac._FILE.read_text().replace(old, new, 1))

    def holds(self, road, **last):
        self.ledger.write_bytes(b"".join(map(raw, lines(road, **last))))

    def bytes(self):
        return self.ledger.read_bytes() if self.ledger.exists() else None

    def offer(self, base=None, **change):
        data = {**(base or self.data), **change} if isinstance(base or {}, dict) else base
        return action_offer.offer(data, project_id=P, project_root=self.home / "tool", state_dir=self.home / "state",
                                  role=self.role, now=now(self.minute))

    def refused(self, *args, **change):
        before = self.bytes()  # None while there is no ledger
        with pytest.raises(ac.ActionRefused) as caught:
            self.offer(*args, **change)
        assert self.bytes() == before and TOKEN not in "".join(traceback.format_exception(caught.value))
        return caught.value.code, caught.value.field


@pytest.fixture
def box(home, monkeypatch):  # noqa: F811
    (home / "rows.json").write_bytes(ac._FILE.read_bytes())
    monkeypatch.setattr(ac, "_FILE", home / "rows.json")
    (home / "state").mkdir()
    setting(home / "state", {"VNX_BUSINESS": "shadow"}, P)
    Box(home).bound(client_account_rules=[PAIR])
    return Box(home)


def has(**keys):  # the pair in the boundary file, the offer or its content: whichever has these fields
    if keys.keys() <= PAIR.keys():
        return lambda box: box.bound(client_account_rules=[{**PAIR, **keys}])
    return lambda box: (box.data if keys.keys() <= MAIL.keys() else box.data["content"]).update(keys)


# In the order of the tests: what breaks a good offer, and the answer.
ORDER = [
    (lambda box: setting(box.home / "state", {"VNX_BUSINESS": "off"}, P), "box_off", None),
    (has(trigger_ref=None), INPUT, "trigger_ref"), (lambda box: setattr(box, "role", "tool"), INPUT, "role"),
    (has(revision_of=OWN), INPUT, REF), (has(known_proposal_id=NONE), INPUT, KNOWN),
    (lambda box: ac._FILE.write_text("[]"), "register_unreadable", "file"),
    (lambda box: box.ledger.write_bytes((box.bytes() or b"") + b"x\n"), "ledger_damaged", None),
    (lambda box: (box.holds("offer"), setattr(box, "minute", -50)), "clock_went_back", None),
    (has(action="mail.other"), "action_unknown", None),
    (lambda box: box.row('"open": true', '"open": false'), "action_not_open", None),
    (lambda box: box.row('"internal_consequence", "open"', '"code", "open"'), "use_dispatch_door", None),
    (has(account_ref=None), INPUT, "account_ref"), (has(content=NOOP["content"]), INVALID, "content_schema"),
    (has(account="box-b"), INVALID, "account"), (has(subject="a\nb"), INVALID, "subject"),
    (has(attachments=["x"]), "attachments_not_allowed", "attachments"),
    (lambda box: box.boundary.unlink(), *FILE), (lambda box: box.boundary.write_text("{"), *FILE),
    (has(data_class="personal"), REFUSED, "data_class"), (has(text=TOKEN), SECRET, "text"),
    (has(trial=1), "account_rules_unreadable", None), (has(client_ref="client-z"), "client_unbound", "client_ref"),
    (has(accounts=["box-c"]), "account_mismatch", "account_ref"),
    (lambda box: (box.holds("offer"), box.data.update({"idempotency_key": "k-1"})), *CONFLICT),
    (has(revision_of=NONE), "proposal_unknown", REF),
    (lambda box: (box.holds("offer approve claim next", state="unknown", reason="offer_lost"),
                  has(revision_of=ID)(box)), "revision_refused", REF),  # claimed, and with a successor
    (lambda box: (box.holds("offer next"), has(revision_of=ID)(box)), "already_revised", REF)]


@pytest.mark.parametrize("both", [0, 1])
@pytest.mark.parametrize("first", range(len(ORDER)))
def test_each_code_alone_and_before_its_neighbour_leaves_no_line(box, first, both):
    for ruin, *_ in reversed(ORDER[first:first + 1 + both]):
        ruin(box)
    assert box.refused() == ORDER[first][1:]


def test_each_field_missing_extra_null_and_of_another_type(box):
    for part, name in [(part, name) for part in (MAIL, MAIL["producer"]) for name in part]:
        bad = (5, ["x"], "a b\n") + (() if name in ("client_ref", "account_ref", REF, KNOWN) else (None,))
        for case in ({key: part[key] for key in part if key != name}, *({**part, name: value} for value in bad)):
            want = (INVALID, None) if name == "content" and name in case else (INPUT, name)
            assert box.refused(case if part is MAIL else {**MAIL, "producer": case}) == want
    for whole in (["x"], "x", 5, {**MAIL, TOKEN: 1}):
        assert box.refused(whole) == (INPUT, None)
    assert box.refused(producer={**MAIL["producer"], TOKEN: 1}) == (INPUT, "producer")


@pytest.mark.parametrize("base, state, gate, ends", [(MAIL, "approved", "rule", None),
                                                     (NOOP, "open", "operator", "2027-01-04T09:10:00Z")])
def test_the_whole_line_and_the_same_offer_again(box, base, state, gate, ends):
    box.role, register, row = "tool/builder", ac.load(), ac.load().actions[base["action"]]
    got, before = box.offer(base), box.bytes()
    want = {**base, "proposal_id": OWN, "event": "offered", "seq": 1, "schema": "action_proposal/2", "project_id": P,
            "ts": at(10), "state": state, "reason": None, "chain_id": OWN, "class": row.action_class, "gate": gate,
            "register_version": 1, "register_sha256": register.sha256, "content_schema": row.content_schema,
            "content_sha256": out.ao.action_content.sha256(base["content"]), "description": row.description,
            "expires_at": ends, "producer": {"role": box.role, **base["producer"]}}
    del want["content"], want[KNOWN]
    assert json.loads(before) == want and al.fold(before, P).proposals == {OWN: al.Proposal(want, state, at(10), None)}
    assert got == action_offer.Offered(OWN, want["content_sha256"], state, None, False)
    again = box.offer(base, known_proposal_id=OWN, content_ref="item-2", trigger_ref="t-2")
    assert (again.state, again.repeated, box.bytes()) == (state, True, before)


def test_the_same_key_after_a_claim_with_one_value_changed_and_after_a_repair(box):
    put(box.ledger, 10, line("claim", 9, content_sha256=box.offer().content_sha256))
    assert (box.offer().state, box.offer().repeated) == ("claimed", True)
    for change in ({"content": {**MAIL["content"], "text": "x"}}, {"data_class": "own"}, {REF: NONE}, NOOP):
        assert box.refused(**change) == CONFLICT
    box.offer({**NOOP, "idempotency_key": "k-2"})  # no account check, so these two can change alone
    for change in ({"client_ref": "client-a"}, {"account_ref": "box-a"}):
        assert box.refused({**NOOP, "idempotency_key": "k-2"}, **change) == CONFLICT
    box.ledger.write_bytes(box.bytes().splitlines(True)[0].replace(b'"seq":1', b'"seq":x'))
    r.repair(box.ledger, P, basis="damaged", expected=(OWN,), now=now(10))
    assert box.refused() == box.refused(known_proposal_id=OWN) == CONFLICT


@pytest.mark.parametrize("base, ref", [(MAIL, None), (MAIL, NONE), (NOOP, None), (NOOP, NONE)])
def test_a_lost_offer_is_unknown_and_cannot_be_claimed(box, base, ref):
    for again in (False, True):
        got = box.offer(base, revision_of=ref, known_proposal_id=OWN)
        assert (got.state, got.reason, got.repeated) == ("unknown", "offer_lost", again)
    with pytest.raises(ac.ActionRefused, match="transition_refused"):
        put(box.ledger, 10, line("claim", 9, content_sha256=got.content_sha256))


@pytest.mark.parametrize("road, after", [
    ("offer", "expired"), ("rule", "expired"), ("offer reject", "rejected"), ("rule claim fail", "dead_letter"),
    ("offer expire", "expired"), *((f"rule {x}", None) for x in ("claim", "claim differ", "claim done", "hand"))])
def test_a_revision_of_each_state(box, road, after):
    box.holds(road)
    box.minute, want = 40 if "expire" in road else 10, "already_revised" if after else "revision_refused"
    if after:
        new, seen = box.offer(revision_of=ID).proposal_id, al.fold(box.bytes(), P).proposals
        assert (seen[new].offered["chain_id"], seen[ID].successor, seen[ID].state) == (ID, new, after)
    assert box.refused({**MAIL, "idempotency_key": "k-3"}, revision_of=ID) == (want, REF)


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("said", [None, "revise", "drop"])
def test_a_successor_after_each_follow_up(box, said, lost):
    box.holds("offer")
    put(box.ledger, 10, line("reject", follow_up=said))
    change = {"idempotency_key": "k-3", REF: ID, KNOWN: al.proposal_id(P, "k-3") if lost else None}
    want = ("revision_refused", REF) if said == "drop" else "unknown" if lost else "approved"
    assert (box.refused(**change) if said == "drop" else box.offer(**change).state) == want


def test_the_two_holes_in_the_content_check(box):
    assert box.refused(NOOP, content=MAIL["content"], account_ref="box-a") == (INVALID, "content_schema")
    producer = {**MAIL["producer"], "provider": "codex"}
    for exceptions in ({}, {"proj-b": ["codex"]}, {P: ["kimi"]}):
        box.bound(provider_exceptions=exceptions)
        assert box.refused(producer=producer) == (REFUSED, "provider")
    box.bound(provider_exceptions={P: ["codex"]})
    assert box.offer(producer=producer).state == "approved"


def test_a_secret_in_each_text_field_is_refused_and_told_nowhere(box):
    for name in MAIL["content"].keys() - {"content_schema", "attachments"}:
        value = [TOKEN + "@example.org"] if name in ("to", "cc", "bcc") else TOKEN
        ref = TOKEN if name == "account" else "box-a"
        assert box.refused(content={**MAIL["content"], name: value}, account_ref=ref) == (SECRET, name)
    for name in ("idempotency_key", "client_ref", "content_ref", "trigger_ref", "model", "account"):
        change = {"producer": {**MAIL["producer"], name: TOKEN}} if name in MAIL["producer"] else {name: TOKEN}
        assert box.refused(**change) == (SECRET, name)
