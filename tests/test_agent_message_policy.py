"""Send policy of agent messages (scripts/lib/agent_message_policy.py, ADR-115 decision 8)."""

import dataclasses
import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import agent_message_policy as policy  # noqa: E402
import content_class  # noqa: E402
from content_boundary_pin import pin_boundary  # noqa: E402

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
SENDER_TEXT = "zebra-text-of-the-sender"


def _check(*, sender=None, accounts=("vnx",), max_class="own", count=0, limit=20, cross=False, **fields):
    receiver = SimpleNamespace(accounts=frozenset(accounts), max_class=max_class)
    roles = dict.fromkeys(("vnx-dev/t0", "operating/t0", "mc/t0", "vnx-dev/helper"), receiver)
    book = SimpleNamespace(roles=roles, routes=frozenset({("vnx-dev/helper", "mc/t0")}))
    message = {"from_role": "vnx-dev/t0", "to_role": "operating/t0", "data_class": "own",
               "body": SENDER_TEXT, "ref": SENDER_TEXT, "idempotency_key": SENDER_TEXT, **fields}
    listener = {"role": message["from_role"], "account": "vnx", "harness": "claude_code", **(sender or {})}
    return policy.check_send(message, sender=SimpleNamespace(**listener), book=book, sent_last_hour=count,
                             rate_limit=limit, cross_account=cross)


@pytest.mark.parametrize("case, expected", [
    ({"data_class": "public", "max_class": "public"}, "allow"), ({"count": 19}, "allow"),
    ({"to_role": SENDER_TEXT}, "role_unknown"), ({"from_role": None}, "role_unknown"),
    *(({"sender": bad}, "sender_unknown") for bad in ({"account": "unknown"}, {"harness": None}, {"role": "mc/t0"})),
    *(({"data_class": name}, name) for name in ("boundary_unreadable", "class_unknown")),
    ({"data_class": None}, "class_unknown"), ({"data_class": "private"}, "private_refused"),
    ({"data_class": "client", "body": ""}, "class_not_enabled"), ({"accounts": (), "cross": True}, "account_crosses"),
    *(({"accounts": ("vnx", "sm"), "cross": cross}, answer) for cross, answer in (
        (True, "allow"), (False, "account_crosses"), (1, "account_crosses"))),
    *(({"max_class": name}, "class_exceeds_role") for name in ("public", None)),
    *((bad, "rate_limited") for bad in ({"count": 20}, {"count": None}, {"count": -1}, {"limit": "20"})),
    *(({name: []}, "policy_unavailable") for name in ("to_role", "data_class")),
    # Two reasons at once: the first one in the table of the ADR is the answer.
    ({"to_role": "gone/t0", "sender": {"account": "unknown"}}, "role_unknown"),
    ({"to_role": "mc/t0", "sender": {"account": "unknown"}}, "sender_unknown"),
    ({"to_role": "mc/t0", "data_class": "private"}, "route_denied"),
    ({"data_class": "client", "accounts": ("sm",)}, "class_not_enabled"),
    ({"accounts": ("sm",), "max_class": "public"}, "account_crosses"),
    ({"max_class": "public", "count": 20}, "class_exceeds_role"),
    # Routes: every t0 to operating and back, the rest only from the roles file and in one direction.
    ({}, "allow"), ({"from_role": "operating/t0", "to_role": "mc/t0"}, "allow"),
    ({"from_role": "vnx-dev/helper", "to_role": "mc/t0"}, "allow"),
    ({"from_role": "mc/t0", "to_role": "vnx-dev/helper"}, "route_denied"),
    ({"from_role": "vnx-dev/helper"}, "route_denied"), ({"from_role": "operating/t0"}, "route_denied"),
])
def test_one_answer_in_the_order_of_the_table(case, expected):
    assert _check(**case) == expected


def _fake_core_send(ledger, now):  # stand-in for the core: counts `sent` lines, then writes `sent` or `refused`
    recent = [line for line in map(json.loads, ledger.read_text().splitlines()) if line["event"] == "sent"
              and now - datetime.fromisoformat(line["ts"]) < timedelta(hours=1)]
    answer = _check(count=len(recent), limit=2)
    line = {"event": "sent", "body": SENDER_TEXT} if answer == "allow" else {"event": "refused", "reason": answer}
    ledger.write_text(ledger.read_text() + json.dumps({**line, "ts": now.isoformat()}) + "\n")
    return answer


def test_rate_limit_counts_sent_lines_and_an_hour_later_it_is_free_again(tmp_path):
    (ledger := tmp_path / "messages.ndjson").touch()
    assert [_fake_core_send(ledger, NOW) for _ in range(4)] == ["allow", "allow", "rate_limited", "rate_limited"]
    assert [ledger.read_text().count(word) for word in ('"refused"', SENDER_TEXT)] == [2, 2]  # text: only in `sent`
    assert _fake_core_send(ledger, NOW + timedelta(hours=1)) == "allow"


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = (tmp_path / "home").resolve()
    dirs = {"own": home / "notes", "fabric": home / "dev/proj", "client": home / "work/clients/acme",
            "operating": home / "work/clients/operating", "personal": home / "Personal"}
    for path in (*dirs.values(), *map(dirs["operating"].joinpath, ("sub.d", "customer", "customer acme", "tests"))):
        path.mkdir(parents=True)
    (dirs["fabric"] / ".vnx-project-id").write_text("proj\n")
    (dirs["operating"] / "broken").symlink_to("gone")
    (dirs["own"] / "link").symlink_to(dirs["client"])
    boundary = tmp_path / "boundary.json"
    boundary.write_text(json.dumps({
        "version": 1, "client_roots": [str(home / "work/clients")], "personal_roots": [str(home / "Personal")],
        "own_message_senders": [{"dir": str(dirs["operating"]), "decision": "B-20261222-0b0cc0eb"}]}))
    monkeypatch.setenv("HOME", str(home))
    pin_boundary(monkeypatch, boundary)
    return SimpleNamespace(home=home, boundary=boundary, link=dirs["own"] / "link", **dirs)


def _except_sender(monkeypatch, answer):
    fake = Mock(return_value=answer, side_effect=answer if isinstance(answer, Exception) else None)
    monkeypatch.setattr(content_class, "sender_may_declare_own", fake, raising=False)


@pytest.mark.parametrize("folder, declared, text, expected", [
    ("own", "own", None, "own"), ("fabric", "public", "hi", "public"), ("own", "client", "hi", "client"),
    ("client", "own", "hi", "client"), ("client", "private", "hi", "private"), ("personal", "public", "hi", "private"),
    ("own", "secret", "hi", "class_unknown"), ("own", None, "hi", "class_unknown"), ("link", "own", "hi", "client"),
    *(("own", "own", text, "client") for text in ("see ~/work/clients/acme/x.md", "see $HOME/work/clients.",
      "(file://{home}/work/clients)", "../work/clients/acme/plan.md", "link/plan.md", "link")),
    *(("own", "own", text, "private") for text in ("--file=${HOME}/Personal", "**{home}/Personal**")),
    *(("own", "own", text, "class_unknown") for text in ("see /nowhere/x", "bad /a\0b", 7)),
    *(("own", "own", text, "own") for text in ("{home}/dev/proj/a.py", "and/or https://example.com/a/b, yes / no")),
    # The operator's exception covers the folder of the sender, never a path in the text.
    *(("operating", "own", text, "client") for text in (
        "drafts/customer-plan.md", "customer-plan.md", "customer-plan.md#goal", "customer-plan.md...", "sub.d/plan",
        "x/../sub.d", "scripts/pr_merge.py", "./broken", "../acme/plan", "..", "~/work/clients/operating/x",
        "customer", " customer ", "customer acme", "broken")),
    *(("operating", "own", text, "own") for text in ("origin/main", "and/or", "version 1.13.0", "{home}/dev/proj/a.py",
        # A bare word in a sentence stays prose, or every message about "tests" or "scripts" would be refused.
        "the tests are green", "customer first", "absent", "", "\u00e9" * 200)),
    *(pytest.param("operating", "own", body, "own", id=f"long{len(body)}") for body in ("x" * 5000, "a line\n" * 800)),
    ("operating", "client", "hi", "client"), ("operating", "own", "~/Personal/x", "private"),
    *(("operating", "own", text, "class_unknown") for text in ("x" * 300 + "/y", "a\0b")),  # the check itself fails
])
def test_effective_class(world, monkeypatch, folder, declared, text, expected):
    _except_sender(monkeypatch, folder == "operating")
    text = text.replace("{home}", str(world.home)) if isinstance(text, str) else text
    for texts in ([text], ["fine", text]):
        assert policy.effective_class(declared, getattr(world, folder), texts) == expected


@pytest.mark.parametrize("answer", [False, 1, None, RuntimeError("x"), "absent"])
def test_only_an_exact_true_excepts_the_sender(world, monkeypatch, answer):
    _except_sender(monkeypatch, answer)
    if answer == "absent":
        monkeypatch.delattr(content_class, "sender_may_declare_own")
    assert policy.effective_class("own", world.operating, []) == "client"


def test_a_boundary_or_classifier_that_fails_refuses(world, monkeypatch):
    _except_sender(monkeypatch, True)
    for content in ("{broken", '{"version": 2}', None):
        world.boundary.unlink() if content is None else world.boundary.write_text(content)
        assert policy.effective_class("own", world.operating, []) == "boundary_unreadable"
    monkeypatch.setattr(content_class, "load_boundary", lambda: SimpleNamespace(configured=True))
    assert policy.effective_class("own", world.own, []) == "class_unknown"
    monkeypatch.setitem(sys.modules, "content_class", None)
    assert policy.effective_class("own", world.own, []) == "boundary_unreadable"


@pytest.mark.skipif(not hasattr(content_class, "sender_may_declare_own"), reason="MSG-2d is not merged")
def test_real_exception_rows(world):
    assert [policy.effective_class("own", who, []) for who in (world.operating, world.client)] == ["own", "client"]


@pytest.mark.skipif(not all(map(importlib.util.find_spec, ("agent_messages", "agent_message_roles"))),
                    reason="agent_messages (MSG-1) or agent_message_roles (MSG-2a) is not merged")
def test_real_records():
    from agent_message_roles import Role, RoleBook
    from agent_messages import Listener
    message = {"from_role": "vnx-dev/t0", "to_role": "operating/t0", "data_class": "own"}
    empty = dict.fromkeys(field.name for field in dataclasses.fields(Listener))
    sender = Listener(**{**empty, "role": message["from_role"], "account": "vnx", "harness": "claude_code"})
    roles = {name: Role(name, Path("/x"), frozenset({"vnx"}), "own") for name in ("vnx-dev/t0", "operating/t0")}
    assert policy.check_send(message, sender=sender, book=RoleBook(roles=roles, routes=frozenset()),
                             sent_last_hour=0, rate_limit=20, cross_account=False) == "allow"
