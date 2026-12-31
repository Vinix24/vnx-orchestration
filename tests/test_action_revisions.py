"""``vnx action revisions`` (ADR-123 decision 4): who may have the words of the operator. Ids and texts are invented."""
import importlib.util
import json
import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_action_cli import action_cli, home, ledger, setting  # noqa: F401  home is a fixture
from test_action_ledger import ID, P, al
from test_action_ledger_schema2 import step
from test_action_output import CANARY, GITHUB as TOKEN, KELVIN, RULE, ao, cc
from test_action_repair import NEWER, now

import operator_queue as oq

ar = importlib.import_module("action_revisions") if importlib.util.find_spec("action_revisions") else None
WORDS, SEVEN = "zqwords: say it in one line", al.proposal_id(P, "k-7")
CLIENT = {"client_project_ids": [P], "provider_exceptions": {P: ["deepseek"]}}


def bound(home, **keys):  # noqa: F811
    (home / "canary").write_text(CANARY)
    (home / ".vnx/content_boundary.json").write_text(json.dumps(
        {"version": 1, "provider_work_rules": [RULE], "canary_token_file": str(home / "canary"), **keys}))


@pytest.fixture(autouse=True)
def here(home, monkeypatch):  # noqa: F811
    assert ar and hasattr(ao, "may_have"), "the producer cannot ask yet"  # without them each test fails here
    monkeypatch.setenv("VNX_CONTENT_CLASS_OWN", "refuse")
    bound(home)
    return home


@pytest.fixture
def ask(here, monkeypatch, capfdbinary):
    """The exit code, the answer, and all that was printed. Each call leaves the ledger and the inbox alone."""
    def run(provider="claude", project=P, when=now(20), argv=None):
        path = ledger(here)
        before = path.read_bytes() if path.exists() else None
        monkeypatch.setattr(action_cli, "datetime", SimpleNamespace(now=lambda _zone: when))
        code = action_cli.main(argv or ["revisions", "--project", project, "--provider", provider, "--json"])
        out, err = capfdbinary.readouterr()
        answer = json.loads(out)
        assert (answer.pop("contract"), answer.pop("ok")) == ("vnx-action/1", code == 0)
        assert (path.read_bytes() if path.exists() else None) == before
        assert not (path.parent / oq.LEDGER_FILENAME).exists()
        return code, answer, (out + err).decode()
    return run


def again(text=WORDS, **offer):
    return step(1, "offer", **offer) + step(2, "reject", follow_up="revise", text=text)


@pytest.mark.parametrize("keys, data_class, provider, allowed", [
    ({}, "own", "claude", True), ({}, "own", "codex", True), ({}, "own", "kimi", False), ({}, "own", "zqmodel", False),
    ({}, "client", "claude", True), ({}, "client", "codex", False),  # only the rule for the stated class refuses this one
    (CLIENT, "client", "deepseek", True), (CLIENT, "client", "kimi", False), (CLIENT, "own", "codex", False)])
def test_only_a_provider_that_may_have_the_words_gets_them(here, ask, keys, data_class, provider, allowed):
    bound(here, **keys)
    ledger(here).write_bytes(again(data_class=data_class))
    code, answer, printed = ask(provider)
    item, = answer["items"]
    assert (code, item["text"], item["text_withheld"]) == (0, *((WORDS, None) if allowed else (None, "content_class_refused")))
    assert ("zqwords" in printed) is allowed
    assert ao.may_have(provider, text=WORDS, data_class=data_class, project_id=P, project_root=here / P,
                       boundary=cc.load_boundary()) is allowed


DOUBTS = [*(("provider", bad) for bad in (None, 5, "", " \n", ["codex"])), *(("text", bad) for bad in (None, 5, b"x", [WORDS])),
          *(("data_class", bad) for bad in (None, "", "unknown", "personal", "Own", 5, ["own"])),
          *(("project_id", bad) for bad in (None, 5)), *(("project_root", bad) for bad in (None, "/", 5, Path(P))),
          *(("boundary", bad) for bad in (None, {"configured": False}, {"file_state": "missing"}, {"file_state": "unusable"},
                                          {"file_state": None}))]


@pytest.mark.parametrize("name, bad", DOUBTS)
def test_each_doubt_is_a_no(here, name, bad):
    good = {"text": WORDS, "data_class": "own", "project_id": P, "project_root": here / P, "boundary": cc.load_boundary()}
    bad = replace(good["boundary"], **bad) if isinstance(bad, dict) else bad
    for provider in ("claude", "codex"):
        assert ao.may_have(provider, **good) is True
        assert ao.may_have(**{"provider": provider, **good, name: bad}) is False
    assert ao.may_have("codex", **{**good, "text": CANARY.replace("K", KELVIN)}) is False  # only NFC makes it the canary


@pytest.mark.parametrize("name", ["work_refusal", "allowed_exception_providers"])
def test_an_error_in_the_check_is_a_no_and_tells_nothing(here, ask, monkeypatch, caplog, name):
    caplog.set_level(logging.DEBUG)
    ledger(here).write_bytes(again(data_class="client"))
    bound(here, **CLIENT)
    monkeypatch.setattr(cc, name, lambda *_, **__: open(WORDS))  # an error that holds the words
    code, answer, printed = ask("deepseek")
    assert (code, answer["items"][0]["text_withheld"]) == (0, "content_class_refused")
    assert "zqwords" not in printed + caplog.text


NEXT_ONE = again() + step(3, "offer", 2, of=1)
ROADS = {"revise": (again(), [(ID, 1)]), "successor": (NEXT_ONE, []), "open": (step(1, "offer"), []),
         "revise twice": (NEXT_ONE + step(4, "reject", 2, follow_up="revise", round=2), [(al.proposal_id(P, "k-2"), 2)]),
         "drop": (step(1, "offer") + step(2, "reject", follow_up="drop"), []),
         "withdrawal": (step(1, "offer") + step(2, "reject"), []),
         "first form": (step(1, "offer", first=True) + step(2, "reject", first=True), []),
         "dropped after all": (again() + step(3, "reject", follow_up="drop"), [])}


@pytest.mark.parametrize("road", ROADS)
def test_what_stands_in_the_list(here, ask, road):
    data, want = ROADS[road]
    ledger(here).write_bytes(data)
    for mode in ("shadow", "off"):
        setting(ledger(here).parent, {"VNX_BUSINESS": mode}, P)
        code, answer, _ = ask()
        assert (code, [(one["proposal_id"], one["round"]) for one in answer["items"]]) == (0, want)


@pytest.mark.parametrize("hours, due", [(None, "2027-01-02T09:0{}:00Z"), ("3", "2027-01-01T12:0{}:00Z")])
def test_two_items_in_the_order_of_the_rejection_and_one_text_withheld(here, ask, hours, due):
    if hours:
        setting(ledger(here).parent, {"VNX_ACTION_REVISION_DUE_H": hours}, P)
    ledger(here).write_bytes(
        step(1, "offer") + step(2, "offer", 7, chain_id=SEVEN, data_class="client")
        + step(3, "reject", 7, follow_up="revise", text="zqhidden") + step(4, "reject", follow_up="revise", text=f"see {TOKEN}"))
    code, answer, printed = ask("codex")
    same = {"round": 1, "action": "probe.noop", "content_ref": "item-1", "trigger_ref": "t-1"}
    assert (code, answer) == (0, {"items": [
        {**same, "proposal_id": SEVEN, "chain_id": SEVEN, "data_class": "client", "rejected_at": "2027-01-01T09:03:00Z",
         "due_at": due.format(3), "text": None, "text_withheld": "content_class_refused"},
        {**same, "proposal_id": ID, "chain_id": ID, "data_class": "own", "rejected_at": "2027-01-01T09:04:00Z",
         "due_at": due.format(4), "text": "see <secret>", "text_withheld": None}]})
    assert "zqhidden" not in printed and TOKEN not in printed


def test_a_value_that_the_ledger_lost_is_null_and_a_lost_class_withholds_the_text(here, ask, monkeypatch):
    lost = dict.fromkeys(("chain_id", "round", "action", "data_class", "content_ref", "trigger_ref"))
    monkeypatch.setattr(ar, "waiting", lambda *_: (ar.Revision(proposal_id=ID, rejected_at="2027-01-01T09:02:00Z", text=WORDS, **lost),))
    code, answer, printed = ask()
    assert code == 0 and answer["items"][0].items() >= {**lost, "text": None, "text_withheld": "content_class_refused"}.items()
    assert len(answer["items"][0]) == 11 and "zqwords" not in printed


def test_no_ledger_is_empty_and_each_refusal_has_its_code(here, ask):
    assert ask()[:2] == (0, {"items": []}) and not ledger(here).exists()
    ledger(here).write_bytes(again())
    for want, given in (((2, "clock_went_back", None), {"when": now(-10)}), ((2, "project_unknown", None), {"project": "proj-z"}),
                        ((2, "input_invalid", "provider"), {"provider": ""}), ((2, "input_invalid", "provider"), {"provider": " "}),
                        ((2, "input_invalid", None), {"argv": ["revisions", "--project", P]})):
        code, answer, printed = ask(**given)
        assert (code, answer["code"], answer.get("field")) == want and "zqwords" not in printed
    for data, reason in ((again() + b"x\n", "ledger_damaged"), (NEWER, "ledger_newer")):
        ledger(here).write_bytes(data)
        code, answer, printed = ask()
        assert (code, answer["code"], "items" in answer) == (78, reason, False) and "zqwords" not in printed
