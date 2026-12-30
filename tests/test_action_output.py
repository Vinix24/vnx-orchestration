"""action_output (ADR-118 decision 4): what may pass the approval box, and what a text looks like that leaves it.
The home, the boundary file, the registry and every text are invented; a fake secret is built at run time."""

import json
import sys
import traceback
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import action_classes as ac
import action_output as ao
import content_class as cc
import secret_patterns
from content_boundary_pin import pin_boundary

ROWS = {name: row for name, row in ac.load().actions.items() if row.open}
MAIL, NOOP = "mail.draft.place", "probe.noop"
MARK, CANARY = "zqmarker", "ZqK" + "x7" * 8
KELVIN, ACUTE = "\u212a", "\u0301"  # NFC turns the first into K and joins the second to the letter before it
AWS, GITHUB = "AK" + "IA" + "Z9" * 7 + "ZE", "gh" + "p_" + "a1" * 12
CONTENT = {
    "mail/1": {"content_schema": "mail/1", "account": "box-a", "to": ["a@example.org"], "cc": [], "bcc": [],
               "subject": "Re: planning", "thread_id": "t-1", "last_message_id": "m-9", "text": "Thursday is fine.",
               "attachments": [], "signature_version": "sig-3"},
    "noop/1": {"content_schema": "noop/1", "note": "nothing"},
}
RULE = {"provider": "codex", "classes": ["own", "fabric"], "decision": "B-20261222-0a1b2c3d"}
REFUSED, INPUT, INVALID, SECRET = "content_class_refused", "input_invalid", "content_invalid", "content_holds_secret"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for name in ("tool", "loose", "client-b", "clients", "Personal", ".vnx"):
        (tmp_path / name).mkdir()
        (tmp_path / name / ".vnx-project-id").write_text(name)
    (tmp_path / ".vnx/projects.json").write_text(json.dumps({"projects": [{"project_id": "tool", "path": str(tmp_path / "tool")}]}))
    (tmp_path / "canary").write_text(CANARY)
    (tmp_path / "boundary.json").write_text(json.dumps({
        "version": 1, "personal_roots": ["~/Personal"], "client_roots": ["~/clients"], "client_project_ids": ["client-b"],
        "canary_token_file": str(tmp_path / "canary"), "provider_work_rules": [RULE]}))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("VNX_GLOBAL_CONFIG_FILE", str(tmp_path / "global.json"))
    monkeypatch.setenv("VNX_CONTENT_CLASS_OWN", "refuse")
    pin_boundary(monkeypatch, tmp_path / "boundary.json")
    return tmp_path


def check(action=NOOP, *, content=None, root="tool", **given):
    """``content`` as a dict changes the good content of the action; ``root`` as a text is a folder in the home."""
    good = CONTENT[ROWS[action].content_schema]
    asked = {"data_class": "own", "project_id": "tool", "provider": "claude", "boundary": cc.load_boundary(), **given}
    return ao.check_content(ROWS[action], project_root=Path.home() / root if isinstance(root, str) else root,
                            content={**good, **(content or {})} if content is None or isinstance(content, dict) else content, **asked)


def refusal(home, *args, hidden=(), **given):
    """(code, field) of the refusal; neither the home nor a hidden text stands on it, and nothing stands behind it."""
    with pytest.raises(ac.ActionRefused) as caught:
        check(*args, **given)
    error = caught.value
    assert error.__cause__ is None and error.__context__ is None
    shown = "".join([str(error), repr(error), repr(vars(error)), *traceback.format_exception(error)])
    assert not [text for text in (str(home), MARK, CANARY, *hidden) if text in shown]
    return error.code, error.field


@pytest.mark.parametrize("given, want", [
    *(({"content": bad}, (INVALID, None)) for bad in ([MARK], MARK, 5, {MARK: "x"})),
    ({"content": {"content_schema": MARK}}, (INVALID, "content_schema")), ({"content": {"note": None}}, (INVALID, "note")),
    ({"action": MAIL, "content": {"attachments": [MARK]}}, ("attachments_not_allowed", "attachments")),
    *(({"data_class": bad}, (INPUT, "data_class")) for bad in ("clientt", MARK, "", "Client", None, 5, ["client"])),
    *(({"provider": bad}, (INPUT, "provider")) for bad in ("", " \n", None, 5, [MARK])),
    *(({"action": MAIL, "data_class": bad}, (REFUSED, "data_class")) for bad in ("personal", "unknown")),
    ({"data_class": "client"}, (REFUSED, "data_class")),
    # ``unknown`` never hides behind a stated ``client``
    *(({"action": MAIL, "data_class": "client", "project_id": bad}, (REFUSED, "project_id")) for bad in ("", None, 5, [MARK])),
    *(({"action": MAIL, "data_class": "client", "root": bad}, (REFUSED, "project_root")) for bad in (None, 5, Path("tool"), Path(""))),
    ({"action": MAIL, "data_class": "client", "root": Path("/")}, (REFUSED, "none")),
    ({"project_id": "client-b"}, (REFUSED, "client_project_id")), ({"root": "clients/a"}, (REFUSED, "client_root")),
    ({"action": MAIL, "root": "Personal"}, (REFUSED, "personal_root")),
    ({"content": {"note": f"see ~/clients/{MARK}"}}, (REFUSED, "text_path")),
    # Each form counts: an address loses its capitals, and only NFC gives the subject its K.
    ({"action": MAIL, "content": {"to": ["a@example.org", f"{CANARY}@example.org"]}}, (REFUSED, "canary")),
    ({"action": MAIL, "content": {"subject": CANARY.replace("K", KELVIN)}}, (REFUSED, "canary")),
    # The provider of the producer: no rule, not known, no client content.
    *(({"provider": bad}, (REFUSED, "provider")) for bad in ("kimi", MARK)),
    ({"action": MAIL, "provider": "codex", "content": {"text": "~/clients/a"}}, (REFUSED, "provider")),
    # The order of the codes.
    ({"content": [], "data_class": MARK}, (INVALID, None)), ({"data_class": MARK, "provider": ""}, (INPUT, "data_class")),
    ({"provider": "", "project_id": None}, (INPUT, "provider")),
    ({"project_id": "client-b", "content": {"note": AWS}}, (REFUSED, "client_project_id")),
    ({"provider": "kimi", "content": {"note": AWS}}, (REFUSED, "provider")),
])
def test_each_refusal_has_its_code_and_field_and_tells_nothing(home, given, want):
    assert refusal(home, hidden=(AWS,), **given) == want


@pytest.mark.parametrize("field", ["account", "subject", "thread_id", "last_message_id", "text", "signature_version", "note",
                                   "to", "cc", "bcc"])
def test_a_secret_in_any_field_and_in_either_form_is_refused_by_name(home, field):
    schema, listed = "noop/1" if field == "note" else "mail/1", field in ("to", "cc", "bcc")
    # plain, only as given, only in the canonical form
    texts = [(GITHUB, "github_token"), (AWS if listed else AWS + ACUTE, "aws_key_id"),
             (GITHUB.upper(), "github_token") if listed else (AWS.replace("K", KELVIN), "aws_key_id")]
    for text, pattern in texts:
        value = ["a@example.org", f"{text}@example.org"] if listed else text
        given = {"action": NOOP if schema == "noop/1" else MAIL, "content": {field: value}}
        assert refusal(home, hidden=(text, AWS, GITHUB), **given) == (SECRET, field)
        with pytest.raises(ao.SecretRefused) as caught:
            check(**given)
        assert caught.value.pattern == pattern


@pytest.mark.parametrize("provider", ["claude", "local-gemma", "codex", "kimi"])
def test_a_boundary_file_that_is_not_good_refuses_every_provider(home, provider):
    path = home / "boundary.json"
    for text in ("{", "[]", '{"version": 2}', '{"version": 1, "client_roots": null}', "[" * 10**5):
        path.write_text(text)
        assert refusal(home, provider=provider) == (REFUSED, "boundary_file"), text
    path.unlink()
    assert refusal(home, provider=provider) == (REFUSED, "boundary_file")
    path.symlink_to(home / "nothing")
    assert refusal(home, provider=provider) == (REFUSED, "boundary_file")
    path.unlink()
    path.mkdir()  # there, and it cannot be read
    assert refusal(home, provider=provider) == (REFUSED, "boundary_file")


@pytest.mark.parametrize("module, name", [(cc, "work_signals"), (cc, "work_refusal"),
                                          (secret_patterns, "find"), (ao.action_content, "canonical")])
def test_a_check_that_fails_is_a_refusal(home, monkeypatch, module, name):
    def fail(*_args, **_named):
        raise RuntimeError(f"{home} {MARK}")
    monkeypatch.setattr(module, name, fail)
    assert refusal(home) == (REFUSED, None)


def test_a_registry_that_cannot_be_read_refuses_claude_too(home):
    (home / ".vnx/projects.json").write_text("{" + MARK)
    assert refusal(home) == (REFUSED, None)


@pytest.mark.parametrize("given, want", [
    *(({"action": name, "data_class": cls, "provider": provider}, cls)
      for name in ROWS for cls in ("own", "fabric") for provider in ("claude", "codex")),
    ({"action": MAIL, "data_class": "client"}, "client"),
    ({"data_class": "fabric", "project_id": "loose"}, "own"),  # a signal raises what was stated
    *(({"action": MAIL, "data_class": cls, "content": {"text": "see ~/clients/a"}}, "client") for cls in ("client", "own", "fabric")),
])
def test_good_content_passes_with_the_strictest_class_and_one_read_of_the_file(monkeypatch, given, want):
    loads, load = [], cc.load_boundary
    monkeypatch.setattr(cc, "load_boundary", lambda *args: loads.append(1) or load(*args))
    assert check(**given) == want and loads == [1]


def test_work_signals_gives_every_signal_and_lets_an_error_through(home):
    def ask(texts):
        return cc.work_signals(texts, project_id="loose", project_root=home / "tool", boundary=cc.load_boundary())
    assert [o.cls for o in ask([])] == ["own", "fabric"]
    assert {(o.cls, o.source) for o in ask(["", "~/clients/a", CANARY])[2:]} == {("client", "text_path"), ("personal", "canary")}
    for bad in ("~/clients/a", b"~/clients/a", [None], [b"x"], None):  # one text is no list of texts
        with pytest.raises((TypeError, AttributeError)):
            ask(bad)


def test_masked_never_raises_and_never_shows_a_secret(monkeypatch):
    class Odd(str):
        def __str__(self):
            raise RuntimeError(MARK)
    assert ao.masked("Thursday") == "Thursday" and ao.masked("") == ""
    for text in (f"a {GITHUB} b", Odd(f"a {GITHUB} b")):
        assert ao.masked(text) == "a <secret> b"
    for value in (GITHUB.encode(), None, 5, [GITHUB], Odd):
        assert ao.masked(value) == "text left out: it could not be checked for secrets"
    for broken in (lambda text: 1 / 0, lambda text: None):
        monkeypatch.setattr(secret_patterns, "mask", broken)
        assert ao.masked(GITHUB) == "text left out: it could not be checked for secrets"
