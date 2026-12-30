"""Which account belongs to which client (ADR-118 decision 9). The boundary is a real file in tmp_path; ids are invented."""

import json
import sys
import traceback
from dataclasses import replace
from itertools import product
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import content_class as cc  # noqa: E402
from action_classes import EXIT_CODES, ActionRefused  # noqa: E402

DECISION = "B-20261223-0a1b2c3d"
ASK = {"project_id": "proj-a", "client_ref": "client-a", "account": "mailbox-a"}
UNREADABLE, UNBOUND, UNSEEN = "account_rules_unreadable", "client_unbound", "account_not_observed"
MISMATCH, MODE = "account_mismatch", "pair_not_for_mode"
FIELD = {UNREADABLE: None, UNBOUND: "client_ref", UNSEEN: "account_ref", MISMATCH: "account_ref", MODE: "account_ref"}


def row(**change):
    return {"project": "proj-a", "client": "client-a", "accounts": ["mailbox-a"], "trial": False,
            "decision": DECISION, **change}


@pytest.fixture
def load(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def _load(*rows, **keys):
        """A file with these rows; without rows the file has no such key."""
        rules = {"client_account_rules": list(rows)} if rows else {}
        path = tmp_path / "boundary.json"
        path.write_text(json.dumps({
            "version": 1, "client_roots": ["~/clients"], "personal_roots": ["~/Personal"],
            "client_project_ids": ["client-a"], "provider_exceptions": {"client-a": ["deepseek"]},
            "provider_class_rules": [{"provider": "claude", "classes": ["own"], "projects": ["proj-a"],
                                      "decision": DECISION}],
            "provider_work_rules": [{"provider": "codex", "classes": ["own"], "decision": DECISION}],
            "own_message_senders": [{"dir": "~/sender", "decision": DECISION}], **rules, **keys}))
        return cc.load_boundary(path)
    return _load


def check(boundary, ask):
    from action_accounts import check_pair
    return check_pair(boundary, **{**ASK, **ask})


def no_value(text):
    """No id of this file, no decision and no path of the test stands in the text."""
    return not [part for part in ("proj-", "client-", "mailbox-", DECISION.lower(), "boundary.json", "home") if part in text.lower()]


def refused(boundary, ask):
    """The code of the refusal, after a look at everything that it tells."""
    with pytest.raises(ActionRefused) as caught:
        check(boundary, ask)
    error = caught.value
    assert type(error) is ActionRefused and error.__cause__ is None and error.__context__ is None
    frames = traceback.extract_tb(error.__traceback__)
    lines = "".join(traceback.format_exception_only(type(error), error)) + "".join(f"{f.name} {f.line}" for f in frames)
    assert no_value(str(error) + repr(error) + lines)
    assert error.field == FIELD[error.code] and EXIT_CODES[error.code] == 2
    return error.code


class Loud:
    @property
    def configured(self):
        raise RuntimeError("client-a mailbox-a")


BAD = row(trial=1)
STRANGER = "client-z"


@pytest.mark.parametrize("rows, ask, code", [
    ([BAD], {}, UNREADABLE),
    ([row()], {"client_ref": STRANGER}, UNBOUND),
    ([row()], {"account": None}, UNSEEN),
    ([row()], {"account": "mailbox-b"}, MISMATCH),
    ([row()], {"mode": "trial"}, MODE),
    # two neighbours in the order apply at once: the first one is the answer
    ([row(), BAD], {"client_ref": STRANGER}, UNREADABLE),
    ([row()], {"client_ref": STRANGER, "account": None}, UNBOUND),
    ([row(trial=True)], {"account": "", "mode": "on"}, UNSEEN),
    ([row()], {"account": "mailbox-b", "mode": "trial"}, MISMATCH),
    # a good file without the key, and each odd project or client
    ([], {}, UNBOUND),
    *[([row(), row(client=None)], {"project_id": odd}, UNBOUND)
      for odd in (None, "", 5, ["proj-a"], "Proj-a", "proj-", "proj-ab", "proj-a ", "proj-b")],
    *[([row(), row(project="proj-b", client=None)], {"client_ref": odd}, UNBOUND)
      for odd in (None, "", False, 5, ["client-a"], "Client-A", "client-", "client-ab", " client-a", "null")],
    ([row(client=None)], {}, UNBOUND),
    *[([row()], {"account": odd}, MISMATCH)
      for odd in (0, False, [], ["mailbox-a"], b"mailbox-a", " ", "Mailbox-A", "mailbox-", "mailbox-ab", "mailbox-a\n", "a@b")],
])
def test_each_code_in_its_order(load, rows, ask, code):
    assert refused(load(*rows), ask) == code


def test_exactly_the_bound_pairs_pass(load):
    """2 projects x 4 clients (None is the project itself) x 8 accounts = 64 combinations, of which 8 are bound."""
    bound = [("proj-a", None, "mailbox-a"), ("proj-a", "client-a", "mailbox-b"), ("proj-a", "client-b", "mailbox-c"),
             ("proj-a", "client-c", "mailbox-d"), ("proj-b", None, "mailbox-e"), ("proj-b", "client-a", "mailbox-f"),
             ("proj-b", "client-b", "mailbox-g"), ("proj-b", "client-c", "mailbox-h")]
    boundary = load(*[row(project=p, client=c, accounts=[a]) for p, c, a in bound])
    passed, codes = [], []
    for pair in product(("proj-a", "proj-b"), (None, "client-a", "client-b", "client-c"), [f"mailbox-{x}" for x in "abcdefgh"]):
        ask = dict(zip(("project_id", "client_ref", "account"), pair))
        if pair in bound:
            assert check(boundary, ask) == cc.ClientAccountRule(pair[0], pair[1], (pair[2],), False)
            passed.append(pair)
        else:
            codes.append(refused(boundary, ask))
    assert passed == bound and len(passed) == 8 and codes == [MISMATCH] * 56


def without(name):
    return {key: value for key, value in row(accounts=["mailbox-b"]).items() if key != name}


ODD_IDS = ("", 5, False, ["client-a"], "-a", "a b", "a@b", "client-a\n", "a" * 65, "\u00e9")


@pytest.mark.parametrize("bad", [
    "text", None, [], row(note="x"), *[without(name) for name in row()],
    *[row(project=odd) for odd in (None, *ODD_IDS)], *[row(client=odd) for odd in ODD_IDS],
    *[row(accounts=["mailbox-b", odd]) for odd in (None, *ODD_IDS)],
    *[row(accounts=odd) for odd in ([], None, "mailbox-b", {"mailbox-b": 1}, ["mailbox-b", "mailbox-b"])],
    *[row(trial=odd) for odd in (1, 0, None, "true", 1.0)],
    *[row(decision=odd) for odd in (None, "", "B-1", DECISION + "\n", DECISION.lower())],
])
def test_a_malformed_row_closes_the_box_and_nothing_else(load, bad):
    before = load()
    assert before.file_state == "good" and before.client_account_rules == () and before.client_account_rules_error == ""
    boundary = load(row(), bad, row(accounts=["mailbox-c"]))
    assert boundary.client_account_rules_error == "client_account_rules is malformed: row 2"
    assert replace(boundary, client_account_rules_error="") == before
    assert refused(boundary, {}) == UNREADABLE


@pytest.mark.parametrize("raw", [None, [], {}, "text", True])
def test_a_key_that_is_no_list_of_rows(load, raw):
    before, boundary = load(), load(client_account_rules=raw)
    assert boundary.client_account_rules_error and replace(boundary, client_account_rules_error="") == before
    assert refused(boundary, {}) == UNREADABLE


@pytest.mark.parametrize("trial", [True, False])
@pytest.mark.parametrize("client", ["client-a", None])
def test_one_pair_in_two_rows_is_malformed(load, client, trial):
    before = load()
    boundary = load(row(client=client), row(client="client-b"),
                    row(client=client, accounts=["mailbox-b", "mailbox-a"], trial=trial))
    assert boundary.client_account_rules_error == "client_account_rules is malformed: rows 1 and 3 bind the same account"
    assert replace(boundary, client_account_rules_error="") == before
    assert refused(boundary, {"client_ref": client}) == UNREADABLE


def test_a_trial_row_beside_a_normal_one(load):
    boundary = load(row(), row(accounts=["mailbox-t", "mailbox-u"], trial=True))
    trial = {"account": "mailbox-u"}
    assert check(boundary, {}).trial is False and check(boundary, trial).trial is True
    assert check(boundary, {"mode": "on"}) == boundary.client_account_rules[0]
    assert check(boundary, {**trial, "mode": "trial"}) == boundary.client_account_rules[1]
    assert refused(boundary, {"mode": "trial"}) == refused(boundary, {**trial, "mode": "on"}) == MODE
    for mode, pair in product(("shadow", "off", "", "ON", "on ", "word", True, False, 1, ["on"]), ({}, trial)):
        assert refused(boundary, {**pair, "mode": mode}) == MODE


def test_a_file_that_cannot_be_used(load, tmp_path):
    folder, text = tmp_path / "folder", tmp_path / "text"
    folder.mkdir()
    text.write_text("client-a")
    for boundary in (cc.load_boundary(tmp_path / "none"), cc.load_boundary(folder), cc.load_boundary(text),
                     load(row(), version=2), load(row(), client_roots="x"), cc.UNCONFIGURED, None, Loud(),
                     replace(load(row()), configured=1), replace(load(row()), client_account_rules_error=None),
                     replace(load(row()), client_account_rules=None)):
        assert refused(boundary, {}) == UNREADABLE
