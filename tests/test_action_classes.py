"""action_classes (ADR-118 decision 2): the exact register and refusal of any doubt in it."""

import copy
import hashlib
import json
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import action_classes as ac
import action_content
import pr_size_policy
import smart_router

REL = "scripts/lib/action_classes.json"
REAL = json.loads((ROOT / REL).read_text(encoding="utf-8"))
MARK, ALL = "zqmarker", ("client", "own", "fabric")
GATES = {"internal_reversible": "log", "internal_consequence": "rule", "outward": "operator", "code": "dispatch_door"}
# action: class, open, account_check, data_classes, content_schema
ROWS = {
    "mail.draft.place": ("internal_consequence", True, True, ALL, "mail/1"),
    "probe.noop": ("outward", True, False, ("own", "fabric"), "noop/1"),
    "mail.send": ("outward", False, True, ALL, "mail/1"),
    "calendar.invite": ("outward", False, True, ALL, None),
    "post.publish": ("outward", False, True, ALL, None),
    "calendar.block.own": ("internal_consequence", False, True, ALL, None),
}


def refusal(call, *args):
    """The code of the refusal; no text on it or on what it came from holds the marker."""
    with pytest.raises(ac.ActionRefused) as caught:
        call(*args)
    chain = [caught.value]
    for error in chain:  # grows while it runs
        chain += [other for other in (error.__cause__, error.__context__) if other is not None]
        assert MARK not in f"{error} {error!r} {vars(error)}"
    return caught.value.code


@pytest.fixture
def load(monkeypatch, tmp_path):
    def _load(data):
        (tmp_path / "register").write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
        monkeypatch.setattr(ac, "_FILE", tmp_path / "register")
        return ac.load()
    return _load


def test_the_real_file_has_the_exact_rows_of_the_adr_and_is_frozen():
    register = ac.load()
    assert (register.version, register.sha256) == (1, hashlib.sha256((ROOT / REL).read_bytes()).hexdigest())
    assert register.classes == GATES and len(register.outside) == 4
    assert {name: (row.action_class, row.open, row.account_check, row.data_classes, row.content_schema)
            for name, row in register.actions.items()} == ROWS
    assert {(row.action == name, row.decision) for name, row in register.actions.items()} == {(True, None)}
    assert action_content.ActionRefused is ac.ActionRefused and set(ac.CONTENT_SCHEMAS) == set(action_content._KINDS)
    for change in (lambda: setattr(register, "version", 2), lambda: setattr(register.actions["mail.send"], "open", 1),
                   lambda: register.actions.update({}), lambda: register.classes.update({})):
        with pytest.raises((AttributeError, TypeError)):
            change()


GONE = object()
WRONG = [GONE, None, 5, 1, 0, 1.0, True, "true", "", MARK, [], [5], [None], [[]], {}, {"a": 1}]
ROW_WRONG = {
    "action": ["Mail.draft.place", "mail.draft.place ", "mail.draft.place\n", "mail.send"],
    "class": ["Outward", "outward ", "outwards", ["outward"]],
    "data_classes": ["client", ["Client"], ["client "], ["clientt", "own"], ["own", "own"], ["unknown"]],
    "open": ["false"], "account_check": ["false"], "content_schema": ["Mail/1", "mail/1 ", "mail/2"],
    "description": ["Place a draft ", " Place a draft", "Place\na draft"],
    "decision": ["b-20270101-0a1b2c3d", "B-20270101-0A1B2C3D", "B-20270101-0a1b2c3d ", "B-20270101-0a1b2c3"],
}
TOP_WRONG = {
    "classes": [{**GATES, "extra": "log"}, {**GATES, "extra": "other"}, {**GATES, "code": None},
                {**GATES, "code": "Dispatch_door"}, {**GATES, "code": "dispatch_door "}, {**GATES, "code": "rule"},
                *(dict(zip([*list(GATES)[:3], name], GATES.values())) for name in ("Code", "code ")),
                {k: v for k, v in GATES.items() if k != "code"}],
    "actions": [REAL["actions"] + [REAL["actions"][0]], REAL["actions"] + [None]],
    "version": [2, "1"], "outside": [["Newsletter"], ["newsletter "], ["newsletter", "newsletter"], "newsletter"],
}
# What is right in WRONG: true is a flag, null is no decision, any plain sentence is a description, 1 is the version.
RIGHT = {"open": [True], "account_check": [True], "decision": [None], "description": ["true", MARK], "version": [1]}


@pytest.mark.parametrize("field, value", [
    (field, value) for field, extra in [*ROW_WRONG.items(), *TOP_WRONG.items()] for value in WRONG + extra
    if repr(value) not in map(repr, RIGHT.get(field, []))])  # repr, because 1, 1.0 and True are equal
def test_any_wrong_value_makes_the_whole_register_unreadable(load, field, value):
    register = copy.deepcopy(REAL)
    target = register if field in TOP_WRONG else register["actions"][0]  # the first row is open
    target.pop(field) if value is GONE else target.update({field: value})
    assert refusal(load, register) == "register_unreadable"


def _double(field):
    pair = f"{json.dumps(field)}: {json.dumps((REAL if field in TOP_WRONG else REAL['actions'][0])[field])}"
    assert pair in json.dumps(REAL)
    return json.dumps(REAL).replace(pair, f"{pair}, {pair}", 1).encode()


@pytest.mark.parametrize("data", [
    *map(_double, [*ROW_WRONG, *TOP_WRONG]), {**REAL, MARK: 1}, {**REAL, "actions": [{**REAL["actions"][0], MARK: 1}]},
    [REAL], b"", b"\xff{}", json.dumps(REAL).encode() + MARK.encode(), b"[" * 200_000,
], ids=lambda data: type(data).__name__)
def test_a_double_key_an_extra_key_or_broken_json_is_unreadable(load, data):
    assert refusal(load, data) == "register_unreadable"


@pytest.mark.parametrize("make", [lambda path: path.symlink_to(ROOT / REL), Path.mkdir, os.mkfifo, lambda path: None],
                         ids=["symlink", "directory", "pipe", "missing"])
def test_a_file_that_is_no_regular_file_is_unreadable(monkeypatch, tmp_path, make):
    make(tmp_path / MARK)
    monkeypatch.setattr(ac, "_FILE", tmp_path / MARK)
    assert refusal(ac.load) == "register_unreadable"


def test_row_gives_only_an_open_action(load):
    register = load({**REAL, "actions": [{**row, "decision": "B-20270101-0a1b2c3d"} for row in REAL["actions"]]})
    assert {ac.row(register, name).decision for name in ("mail.draft.place", "probe.noop")} == {"B-20270101-0a1b2c3d"}
    for name in ("mail.send", "calendar.invite", "post.publish", "calendar.block.own"):
        assert refusal(ac.row, register, name) == "action_not_open"
    for name in [*REAL["outside"], MARK, "Mail.send", "mail.send ", "", None, 1, ["mail.send"]]:
        assert refusal(ac.row, register, name) == "action_unknown"


@pytest.mark.parametrize("path, kind", [
    (REL, "action-box"), ("scripts/lib/action_classes.py", "action-box"), ("scripts/action_cli.py", "action-box"),
    ("scripts/lib/standing_grants.py", "standing-grant"), ("scripts/grant_cli.py", "standing-grant"),
    ("scripts/lib/actions.py", None), ("scripts/lib/standing.py", None)])
def test_the_security_paths(path, kind):
    assert smart_router.security_path_kind(path) == kind
    assert pr_size_policy.is_security_path(path, ()) is (kind is not None)


def test_the_exit_table_is_the_one_of_the_adr():
    text = (ROOT / "docs/governance/decisions/ADR-118-approval-box.md").read_text(encoding="utf-8")
    claim = text.split("**`claim` tests in this order", 1)[1].split("\n", 1)[0]
    expected = {}
    tables = ("| Exit | Codes |\n|---|---|\n", "| Exit | Meaning | Codes |\n|---|---|---|\n")  # decisions 12 and 11
    for line in [row for head in tables for row in text.split(head, 1)[1].split("\n\n", 1)[0].splitlines()]:
        number, cell = re.fullmatch(r"\| (\d+)[^|]*\|(.*)\|", line).groups()
        # Every code has an underscore; a state, a mode or a command in the same text has none.
        for code in re.findall(r"`([a-z]+(?:_[a-z]+)+)`", claim if "the list of decision 6" in cell else cell):
            assert expected.setdefault(code, int(number)) == int(number)
    expected.update(dict.fromkeys(("revision_limit", "key_withdrawn", "day_not_open", "already_checked", "day_not_broken"), 2))  # of ADR-123, "Settings and codes"
    assert len(expected) > 40 and ac.EXIT_CODES == expected
    assert {code: ac.exit_code(code) for code in expected} == expected
    assert [ac.exit_code(code) for code in ("invented_code", "", None, 0, ["box_off"])] == [1] * 5
