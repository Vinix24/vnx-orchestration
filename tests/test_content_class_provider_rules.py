"""The two message rules of the content boundary (ADR-115): who may read, who may send ``own``.

HOME and the boundary file point at tmp_path; no test reads the real ~/.vnx.
"""

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import content_class as cc  # noqa: E402
from content_boundary_pin import pin_boundary

DECISION = "B-20261222-0a1b2c3d"
RULE = {"provider": "claude", "classes": ["public", "own"], "projects": ["proj-a"], "decision": DECISION}


@pytest.fixture
def load(tmp_path, monkeypatch):
    """Write a boundary file with these extra keys and load it."""
    home = tmp_path / "home"
    for name in ("clients/op/sub", "clients/op2", "Personal/diary"):
        (home / name).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))

    def _load(**keys):
        path = tmp_path / "boundary.json"
        path.write_text(json.dumps({
            "version": 1, "client_roots": ["~/clients"], "personal_roots": ["~/Personal"],
            "client_project_ids": ["client-a"], "provider_exceptions": {"client-a": ["deepseek"]}, **keys}))
        return cc.load_boundary(path)

    _load.home = home
    return _load


def _sender(directory):
    return {"dir": str(directory), "decision": DECISION}


# --- provider_may_read -------------------------------------------------------------------------

@pytest.mark.parametrize("ask, allowed", [
    (("claude", "public", "proj-a"), True),
    (("claude", "own", "proj-a"), True),
    (("codex", "own", "proj-a"), False),
    (("Claude", "own", "proj-a"), False),
    (("claude", "client", "proj-a"), False),
    (("claude", "ow", "proj-a"), False),
    (("claude", "own", "proj-ab"), False),
    (("claude", "own", "proj"), False),
    (("claude", "own", "*"), False),
    ((None, "own", "proj-a"), False),
    (("claude", None, "proj-a"), False),
    (("claude", "own", None), False),
])
def test_only_the_named_combination_may_read(load, ask, allowed):
    assert cc.provider_may_read(*ask, boundary=load(provider_class_rules=[RULE])) is allowed


def test_two_rows_are_never_combined_and_a_star_is_no_wildcard(load):
    other = {**RULE, "provider": "codex", "classes": ["public"], "projects": ["proj-b"]}
    boundary = load(provider_class_rules=[RULE, other, {**other, "projects": ["*"]}])
    assert cc.provider_may_read("codex", "public", "proj-b", boundary=boundary) is True
    assert cc.provider_may_read("codex", "own", "proj-b", boundary=boundary) is False
    assert cc.provider_may_read("claude", "own", "proj-b", boundary=boundary) is False
    assert cc.provider_may_read("codex", "public", "proj-c", boundary=boundary) is False


def test_without_a_file_or_a_key_both_answers_are_no(load, tmp_path):
    broken = tmp_path / "broken.json"
    broken.write_text("{")
    old = tmp_path / "v2.json"
    old.write_text(json.dumps({"version": 2, "provider_class_rules": [RULE],
                               "own_message_senders": [_sender(load.home / "clients/op")]}))
    for boundary in (load(), *(cc.load_boundary(p) for p in (tmp_path / "none.json", broken, old))):
        assert cc.provider_may_read("claude", "own", "proj-a", boundary=boundary) is False
        assert cc.sender_may_declare_own(load.home / "clients/op", boundary=boundary) is False


def test_the_default_is_the_operator_file(load, tmp_path, monkeypatch):
    op = load.home / "clients/op"
    load(provider_class_rules=[RULE], own_message_senders=[_sender(op)])
    pin_boundary(monkeypatch, tmp_path / "boundary.json")
    assert cc.provider_may_read("claude", "own", "proj-a") is True
    assert cc.sender_may_declare_own(op) is True


# --- malformed keys ----------------------------------------------------------------------------

BAD_DECISIONS = [None, 7, "", "B-20261222-0A1B2C3D", "B-2026122-0a1b2c3d", DECISION + "\n", "x" + DECISION]
BAD_RULES = [None, "claude", [], {}, {**RULE, "note": "x"}, {k: v for k, v in RULE.items() if k != "projects"},
             *({**RULE, "provider": v} for v in (None, "glm", "Claude", ["claude"], "")),
             *({**RULE, "classes": v} for v in (None, [], "own", ["own", "secret"], [None], [["own"]])),
             *({**RULE, "projects": v} for v in (None, [], "proj-a", [""], [7])),
             *({**RULE, "decision": v} for v in BAD_DECISIONS)]
BAD_SENDERS = [None, "/secret", {}, {"dir": "/secret"}, {**_sender("/secret"), "note": "x"},
               *(_sender(v) for v in ("", "secret/relative", "/secret\0", "/secret\ud800")),
               *({"dir": v, "decision": DECISION} for v in (None, 7, ["/secret"])),
               *({"dir": "/secret", "decision": v} for v in BAD_DECISIONS)]
CASES = [("provider_class_rules", value, "") for value in (None, {}, "x", 0, [])]
CASES += [("own_message_senders", value, "") for value in (None, {}, "x", 0, [])]
CASES += [("provider_class_rules", [RULE, row], "row 2") for row in BAD_RULES]
CASES += [("own_message_senders", [_sender("/good"), row], "row 2") for row in BAD_SENDERS]


@pytest.mark.parametrize("key, value, row", CASES)
def test_a_malformed_key_closes_that_key_and_nothing_else(load, key, value, row):
    op = load.home / "clients/op"
    good = {"provider_class_rules": [RULE], "own_message_senders": [_sender(op)]}
    clean, boundary = load(), load(**{**good, key: value})
    asks = {"provider_class_rules": lambda: cc.provider_may_read("claude", "own", "proj-a", boundary=boundary),
            "own_message_senders": lambda: cc.sender_may_declare_own(op, boundary=boundary)}
    with pytest.raises(cc.BoundaryRuleError) as caught:
        asks.pop(key)()
    text = str(caught.value)
    assert key in text and row in text
    assert not any(leak in text for leak in ("/", "secret", "proj-a", "glm", DECISION))
    assert asks.popitem()[1]() is True
    for name in ("configured", "client_roots", "personal_roots", "client_project_ids", "provider_exceptions"):
        assert getattr(boundary, name) == getattr(clean, name)
    assert boundary.configured is True and boundary.client_roots == (op.parent.resolve(),)


@pytest.mark.parametrize("roots", [None, "~/Personal", ["~/Personal", 7], {}])
def test_unreadable_personal_roots_close_the_sender_rule(load, roots):
    diary = load.home / "Personal/diary"
    boundary = load(personal_roots=roots, own_message_senders=[_sender(diary)])
    with pytest.raises(cc.BoundaryRuleError, match="personal_roots is malformed"):
        cc.sender_may_declare_own(diary, boundary=boundary)


# --- sender_may_declare_own --------------------------------------------------------------------

def test_only_the_exact_resolved_directory_may_declare_own(load):
    op = load.home / "clients/op"
    link = load.home / "link"
    link.symlink_to(op)
    for listed in ("~/clients/op", op, link):
        boundary = load(own_message_senders=[_sender(listed)])
        for same in (op, link, op / "sub" / ".."):
            assert cc.sender_may_declare_own(same, boundary=boundary) is True
        for other in (op.parent, op / "sub", link / "sub", load.home / "clients/op2", None, "", str(op)):
            assert cc.sender_may_declare_own(other, boundary=boundary) is False


def test_a_personal_folder_never_declares_own_also_when_listed(load):
    link = load.home / "clients/link"
    link.symlink_to(load.home / "Personal/diary")
    # The other spelling is the same folder on a case-insensitive volume.
    listed = [load.home / name for name in ("Personal", "Personal/diary", "clients/link", "personal/diary")]
    boundary = load(own_message_senders=[_sender(d) for d in listed])
    assert [cc.sender_may_declare_own(d, boundary=boundary) for d in listed] == [False] * 4


def test_the_rules_change_no_existing_decision(load, tmp_path):
    op = load.home / "clients/op"
    origins = []
    for boundary in (load(), load(provider_class_rules=[RULE], own_message_senders=[_sender(op)])):
        by_id = cc.Origin(cc.CLIENT, "client-a", cc.SRC_CLIENT_PROJECT_ID)
        origins.append((cc.classify_path(op, boundary, tmp_path / "none"), cc.classify_text(f"see {op}/x", boundary),
                        cc.allowed_exception_providers("client-a", boundary),
                        cc.exception_applies(by_id, "deepseek", boundary), cc.exception_applies(by_id, "glm", boundary)))
    assert origins[0] == origins[1]
    assert origins[0][0].cls == cc.CLIENT and origins[0][2:] == (frozenset({"deepseek"}), True, False)
