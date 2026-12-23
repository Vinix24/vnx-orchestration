"""Send policy of agent messages (scripts/lib/agent_message_policy.py, ADR-115 decision 8)."""

import dataclasses
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import agent_message_policy as policy  # noqa: E402
import content_class  # noqa: E402
from content_boundary_pin import pin_boundary  # noqa: E402

ODD = "it's [a], b"


def _check(*, sender=None, accounts=("vnx",), max_class="own", count=0, limit=20, cross=False, **fields):
    receiver = SimpleNamespace(accounts=frozenset(accounts), max_class=max_class)
    roles = dict.fromkeys(("vnx-dev/t0", "operating/t0", "mc/t0", "vnx-dev/helper"), receiver)
    book = SimpleNamespace(roles=roles, routes=frozenset({("vnx-dev/helper", "mc/t0")}))
    message = {"from_role": "vnx-dev/t0", "to_role": "operating/t0", "data_class": "own", **fields}
    listener = {"role": message["from_role"], "account": "vnx", "harness": "claude_code", **(sender or {})}
    return policy.check_send(message, sender=SimpleNamespace(**listener), book=book, sent_last_hour=count,
                             rate_limit=limit, cross_account=cross)


@pytest.mark.parametrize("case, expected", [
    # Routes: every t0 to operating and back, the rest only from the roles file and in one direction.
    *((case, "allow") for case in ({}, {"data_class": "public", "max_class": "public"}, {"count": 19},
      {"accounts": ("vnx", "sm"), "cross": True}, {"from_role": "operating/t0", "to_role": "mc/t0"},
      {"from_role": "vnx-dev/helper", "to_role": "mc/t0"})),
    *((case, "route_denied") for case in ({"from_role": "mc/t0", "to_role": "vnx-dev/helper"},
      {"from_role": "vnx-dev/helper"}, {"from_role": "operating/t0"})),
    ({"to_role": "gone"}, "role_unknown"), ({"from_role": None}, "role_unknown"),
    *(({"sender": bad}, "sender_unknown") for bad in ({"account": "unknown"}, {"harness": None}, {"role": "mc/t0"})),
    *(({"data_class": name}, name or "class_unknown") for name in ("boundary_unreadable", "class_unknown", None)),
    ({"data_class": "private"}, "private_refused"), ({"data_class": "client", "body": ""}, "class_not_enabled"),
    *(({"accounts": accounts, "cross": cross}, "account_crosses") for accounts, cross in (
      ((), True), (("vnx", "sm"), False), (("vnx", "sm"), 1))),
    *(({"max_class": name}, "class_exceeds_role") for name in ("public", None)),
    *((bad, "rate_limited") for bad in ({"count": 20}, {"count": None}, {"count": -1}, {"limit": "20"})),
    *(({name: []}, "policy_unavailable") for name in ("to_role", "data_class")),
    # Two reasons at once: the first one in the table of the ADR is the answer.
    *(({"to_role": f"{name}/t0", "sender": {"account": "unknown"}}, answer) for name, answer in (
      ("gone", "role_unknown"), ("mc", "sender_unknown"))),
    ({"to_role": "mc/t0", "data_class": "private"}, "route_denied"),
    *(({"accounts": ("sm",), **more}, answer) for more, answer in (
      ({"data_class": "client"}, "class_not_enabled"), ({"max_class": "public"}, "account_crosses"))),
    ({"max_class": "public", "count": 20}, "class_exceeds_role"),
])
def test_one_answer_in_the_order_of_the_table(case, expected):
    assert _check(**case) == expected


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = (tmp_path / "home").resolve()
    dirs = {"own": home / "notes", "fabric": home / "dev/proj", "client": home / "work/clients/acme",
            "operating": home / "work/clients/operating", "personal": home / "Personal"}
    inside = (dirs["operating"] / name for name in ("sub.d", "customer", "customer acme", "tests", ODD))
    for path in (*dirs.values(), dirs["own"] / "sub", *inside):
        path.mkdir(parents=True)
    (dirs["fabric"] / ".vnx-project-id").write_text("proj\n")
    (dirs["operating"] / "broken").symlink_to("gone")
    (dirs["own"] / "file.md").touch()
    for link in ("notes/link", "notes/my link", "notes/sub/my link", "my clients"):
        (home / link).symlink_to(dirs["client"].parent if link == "my clients" else dirs["client"])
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
      "(file://{home}/work/clients)", "../work/clients/acme/plan.md", "link/plan.md", "link", "see my link/x.",
      "sub/my link", 'sub/"my link"', "../my clients/acme/x", "~/my clients/acme/x")),
    *(("own", "own", text, "private") for text in ("--file=${HOME}/Personal", "**{home}/Personal**")),
    *(("own", "own", text, "class_unknown") for text in ("see /nowhere/x", "bad /a\0b", 7)),
    *(("own", "own", text, "own") for text in ("{home}/dev/proj/a.py", "and/or https://example.com/a/b, yes / no",
      "yes / no", "/* a */", "file.md/other.md", "{home}/new dir/x")),
    # The operator's exception covers the folder of the sender, never a path in the text.
    *(("operating", "own", text, "client") for text in (
        "drafts/customer-plan.md", "customer-plan.md", "customer-plan.md#goal", "customer-plan.md...", "sub.d/plan",
        "x/../sub.d", "scripts/pr_merge.py", "./broken", "../acme/plan", "..", "~/work/clients/operating/x", "customer",
        " customer ", "customer acme", "broken", '"customer acme/report"', "see customer acme/report now",
        "customer\\ acme/report", "(customer acme/new thing)", "[x](customer%20acme/report.md)", "customer%20acme/r",
        "and/or customer acme/r", "\u201ccustomer acme/r\u201d", f"see {ODD}/r", "see it\\'s\\ \\[a\\]\\,\\ b/r")),
    # A bare word in a sentence stays prose, or every message about "tests" or "scripts" would be refused.
    *(("operating", "own", text, "own") for text in (
        "origin/main", "and/or", "version 1.13.0", "{home}/dev/proj/a.py", "the tests are green", "customer first",
        "customer first and/or later", "the tests are green / red", "50%/50%", "absent", "", "\u00e9" * 200)),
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


def test_a_folder_boundary_or_classifier_that_fails_refuses(world, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(policy.os, "lstat", Mock(side_effect=PermissionError))
        assert policy.effective_class("own", world.own, ["sub/x"]) == "class_unknown"
    _except_sender(monkeypatch, True)
    for content in ("{broken", '{"version": 2}', None):
        world.boundary.unlink() if content is None else world.boundary.write_text(content)
        assert policy.effective_class("own", world.operating, []) == "boundary_unreadable"
    world.boundary.write_text('{"version": 1}')
    monkeypatch.setattr(content_class, "load_boundary", lambda: SimpleNamespace(configured=True))
    assert policy.effective_class("own", world.own, []) == "class_unknown"
    monkeypatch.setitem(sys.modules, "content_class", None)
    assert policy.effective_class("own", world.own, []) == "boundary_unreadable"


@pytest.mark.parametrize("key", ["client_roots", "personal_roots", "client_project_ids"])
@pytest.mark.parametrize("value", ["shape", ["shape", ""], ["shape", 7], None])
def test_a_malformed_list_in_the_boundary_refuses_every_message(world, key, value):
    world.boundary.write_text(json.dumps({**json.loads(world.boundary.read_text()), key: value}))
    for text in ("hi", "see ~/work/clients/acme/x.md"):
        assert policy.effective_class("own", world.own, [text]) == "boundary_unreadable"


def test_an_absent_key_is_allowed(world):
    world.boundary.write_text('{"version": 1}')
    assert policy.effective_class("own", world.own, ["see ~/work/clients/acme/x.md"]) == "own"


def test_a_check_of_the_boundary_that_fails_refuses(world, monkeypatch):
    monkeypatch.setitem(sys.modules, "review_read_deny", None)
    assert policy.effective_class("own", world.own, []) == "boundary_unreadable"


@pytest.mark.skipif(not hasattr(content_class, "sender_may_declare_own"), reason="MSG-2d is not merged")
def test_real_exception_rows(world):
    assert [policy.effective_class("own", who, []) for who in (world.operating, world.client)] == ["own", "client"]


@pytest.mark.parametrize("prefix", ["/System/Volumes/Data", "/system/volumes/DATA"])
def test_the_second_macos_spelling_is_refused_as_the_first(world, monkeypatch, prefix):
    monkeypatch.setattr(content_class, "_MACOS", True, raising=False)
    for spelled in ("", prefix):
        for name, expected in (("client", "client"), ("personal", "private"), ("own", "own"), ("operating", "own")):
            folder = Path(f"{spelled}{getattr(world, name)}")
            assert policy.effective_class("own", folder, ["hi"]) == expected
            for text, named in ((world.client, "client"), (world.personal, "private")):
                worst = "private" if "private" in (expected, named) else named
                for body in (f"see {spelled}{text}/plan.md", f"{spelled}{text}"):
                    assert policy.effective_class("own", folder, [body]) == worst


def test_real_records():
    records, core = map(pytest.importorskip, ("agent_message_roles", "agent_messages"))  # MSG-2a and MSG-1
    message = {"from_role": "vnx-dev/t0", "to_role": "operating/t0", "data_class": "own"}
    known = {"role": message["from_role"], "account": "vnx", "harness": "claude_code"}
    sender = core.Listener(**{**dict.fromkeys(field.name for field in dataclasses.fields(core.Listener)), **known})
    roles = {name: records.Role(name, Path("/x"), frozenset({"vnx"}), "own") for name in ("vnx-dev/t0", "operating/t0")}
    assert policy.check_send(message, sender=sender, book=records.RoleBook(roles=roles, routes=frozenset()),
                             sent_last_hour=0, rate_limit=20, cross_account=False) == "allow"
