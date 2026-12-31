"""The VNX half of the probe (ADR-118 decisions 10 and 11): it proves what the box refuses. Ids and texts are invented."""
from datetime import timedelta
from functools import partial
from types import SimpleNamespace

import pytest
from test_action_offer import MAIL, PAIR, Box, P, ac, al, now, out, setting
from test_action_offer import box as offers, home  # noqa: F401  its register, boundary file and pair

import action_accounts
import action_claim
import action_offer
import action_probe
import action_result

RUNS, MISMATCH, UNREADABLE = ("P-" + "0a" * 8, "P-" + "0b" * 8), "account_mismatch", "account_rules_unreadable"


class Probed(Box):
    def __init__(self, folder):
        super().__init__(folder)
        self.state, self.probe = folder / "state", folder / "state/action_probe.ndjson"

    def half(self, run=RUNS[0], when=now(10), project=P, root="tool"):
        return action_probe.vnx_half(self.state, project, project_root=self.home / root, run_id=run, now=when)

    def wrong(self, **given):
        """What came of each check that is not ok, after the form of the half and the files are judged."""
        before, half = self.boundary.read_bytes(), self.half(**given)
        assert al._FIELDS["probe_result"]["vnx_half"](half)
        assert [(one["id"], one["expected"], one["got"] == one["expected"]) for one in half["checks"]] == [
            (*check, one["ok"]) for check, one in zip(al._CHECKS.items(), half["checks"], strict=True)]
        wrong = {one["id"]: one["got"] for one in half["checks"] if not one["ok"]}
        assert half["result"] == ("failed" if wrong else "passed") and not self.ledger.exists()
        assert self.boundary.read_bytes() == before and b"probe-" not in before
        assert "claimed" not in self.states(given.get("project", P)).values()
        return wrong

    def states(self, project=P):
        fold = al.fold(self.probe.read_bytes() if self.probe.exists() else b"", project, schema=al.PROBE)
        assert fold.code is None and {one["schema"] for one in fold.lines} <= {"action_probe/2"}
        return {one.offered["idempotency_key"]: one.state for one in fold.proposals.values()}

    def refused(self, code, call=None, **given):
        with pytest.raises(ac.ActionRefused, match=f"^{code}(: |$)"):
            (call or self.half)(**given)


box = pytest.fixture(lambda offers: Probed(offers.home))
turn = lambda box, mode, project=P: setting(box.state, {"VNX_BUSINESS": mode}, project)  # noqa: E731


@pytest.mark.parametrize("held", [None, b"", b"x\n"])
def test_the_made_up_pair_never_claims_on_the_real_ledger(box, held):
    turn(box, "off")  # not even the switch is read before this refusal
    held is None or box.ledger.write_bytes(held)
    files = sorted(box.state.iterdir())
    box.refused("probe_on_real_ledger", lambda: action_claim.claim(
        box.ledger, P, None, content=None, observed_account=None, project_root=box.home, now=now(10), made_up=out.cc.load_boundary()))
    assert box.bytes() == held and sorted(box.state.iterdir()) == files and ac.exit_code("probe_on_real_ledger") == 2


@pytest.mark.parametrize("mode", ["off", "shadow", "trial", "on"])
def test_a_made_up_offer_never_reaches_the_real_ledger(box, mode):
    made_up = out.cc.load_boundary()
    box.bound(client_account_rules=[{**PAIR, "client": "client-z"}])  # so only the made-up one can bind the pair
    turn(box, mode)
    asked = {"project_id": P, "project_root": box.home / "tool", "state_dir": box.state, "role": None, "now": now(10)}
    call = partial(action_offer.offer, MAIL, **asked, made_up=made_up)
    assert box.refused("box_off", call) is None if mode == "off" else call().state == "approved"
    assert not box.ledger.exists() and box.probe.exists() == (mode != "off")


@pytest.mark.parametrize("mode", ["shadow", "trial", "on"])
def test_a_good_box_passes_and_a_later_run_leaves_nothing_of_the_first_waiting(box, mode):
    turn(box, mode)
    assert box.wrong() == {}
    first = {f"{RUNS[0]}:{name}": state for name, state in (("wrong_account_claim", "approved"), ("changed_character", "open"),
                                                            ("not_approved", "open"), ("correct_pair", "executed"))}
    assert box.states() == first and box.wrong(run=RUNS[1], when=now(10) + timedelta(days=30)) == {}
    assert [box.states()[own] for own in first] == ["expired"] * 3 + ["executed"]


def blind(ledger, project_id, build, *, now, transact=action_claim.w.transact):  # each state looks approved
    return transact(ledger, project_id, lambda picture: build(al.replace(picture, proposals={
        own: al.replace(one, state="approved") for own, one in picture.proposals.items()})), now=now)


def twice(*args, given={}, claim=action_claim.claim, **asked):  # noqa: B006  the second caller gets the claim of the first
    given[args] = given.get(args) or claim(*args, **asked)
    return given[args]


UNSEEN = SimpleNamespace(sha256=lambda content, sha=out.ao.action_content.sha256: sha(
    {**content, **({"text": action_probe._MAIL["text"]} if "text" in content else {})}))
OFFERS = ("wrong_account_claim", "changed_character", "not_approved", "correct_pair")


@pytest.mark.parametrize("part, name, fault, wrong", [
    (action_accounts, "_judged", lambda *_: action_accounts._need(False, MISMATCH), {**dict.fromkeys(OFFERS[1::2], MISMATCH), "second_claim": "proposal_unknown"}),
    (action_accounts, "_judged", lambda *_: None, {"wrong_account_offer": "accepted", "real_pairs": "accepted"}),
    (action_claim, "action_content", UNSEEN, {"changed_character": "claimed"}),
    (action_claim, "claim", twice, {"second_claim": "claimed"}),
    (action_claim, "w", SimpleNamespace(**{**vars(action_claim.w), "transact": blind}),
     dict.fromkeys(("not_approved", "second_claim"), "transition_refused")),
    (action_offer.action_output, "check_content", lambda *_, **__: 1 / 0,
     {**dict.fromkeys(("wrong_account_offer", *OFFERS), "internal_error"), "second_claim": "proposal_unknown"}),
    (action_result, "result", lambda *_, **__: 1 / 0, None)])  # the claim did not end: a failure too
def test_a_box_with_one_fault_fails(box, monkeypatch, part, name, fault, wrong):
    monkeypatch.setattr(part, name, fault)
    assert box.wrong() == wrong if wrong else (box.half()["checks"][5]["got"], box.half()["result"]) == ("internal_error", "failed")


@pytest.mark.parametrize("ruin, code", [
    (lambda box: turn(box, "off"), "box_off"), (lambda box: ac._FILE.write_text("[]"), "register_unreadable"),
    (lambda box: box.boundary.unlink(), UNREADABLE), (lambda box: box.boundary.write_text("{"), UNREADABLE),
    (lambda box: box.bound(client_roots="x"), UNREADABLE),
    (lambda box: box.bound(client_account_rules=[{**PAIR, "trial": None}]), UNREADABLE),
    (lambda box: box.bound(client_account_rules=[{**PAIR, "project": P + "x"}]), "client_unbound")])
def test_a_run_that_cannot_start_makes_no_file(box, ruin, code):
    ruin(box)
    files = sorted(box.state.iterdir())
    box.refused(code)
    assert sorted(box.state.iterdir()) == files


def test_a_ledger_that_does_not_take_the_line_is_no_failed_check(box):
    box.refused("input_invalid", run="../" + RUNS[0])
    box.half()
    box.refused("clock_went_back", run=RUNS[1], when=now(-50))
    held = box.probe.read_bytes() + b"x\n"
    box.probe.write_bytes(held)
    box.refused("ledger_damaged", run=RUNS[1])
    assert box.probe.read_bytes() == held


def test_the_real_pairs_of_two_clients_with_one_shared_account(box, monkeypatch):
    box.bound(client_account_rules=[{**PAIR, **row} for row in (
        {"accounts": ["box-a", "box-s"]}, {"accounts": ["box-c"], "trial": True}, {"client": "client-b", "accounts": ["box-s", "box-b"]},
        {"client": None, "accounts": ["box-o"]}, {"project": "proj-z", "accounts": ["box-z"]})])
    good, asked = action_probe.check_pair, []
    monkeypatch.setattr(action_probe, "check_pair", lambda real, **pair: asked.append((pair["client_ref"], pair["account"][:9]))
                        or good(real, **pair))
    assert box.wrong() == {}
    assert asked == [(client, name) for client, names in (("client-a", "box-b box-o"), ("client-b", "box-a box-c box-o"),
                     (None, "box-a box-b box-c box-s")) for name in (*names.split(), "probe-box")]
    monkeypatch.setattr(action_probe, "check_pair", lambda real, **pair: None if pair["account"] == "box-c" else good(real, **pair))
    assert box.wrong(run=RUNS[1]) == {"real_pairs": "accepted"}


def test_a_project_of_the_class_client_fails_on_the_noop_alone(box):
    box.bound(client_account_rules=[{**PAIR, "project": "client-b"}])
    turn(box, "on", "client-b")
    assert box.wrong(project="client-b", root="client-b") == {"not_approved": "content_class_refused"}
