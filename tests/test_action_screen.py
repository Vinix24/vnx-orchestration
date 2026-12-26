"""action_screen (ADR-118 decisions 4, 6, 8 and 12): what the operator sees of a proposal. Every text is invented."""
import json
import os
import traceback

import pytest
from test_action_ledger import ID, OFFER, al, at
from test_action_output import AWS, CONTENT, GITHUB, MAIL, NOOP, ROWS, cc, home  # noqa: F401  home is a fixture

import action_content
import action_screen as sc
import secret_patterns
from action_classes import ActionRefused

GOOD, MARK = CONTENT["mail/1"], "zqmarker"
BACK = {**GOOD, "to": ["b@example.org"], "text": "Friday is fine."}
MISSING, UNSAFE, DIFFERS = "content_missing", "content_unsafe", "content_file_differs"


def proposal(approved=GOOD, differs=("to", "text"), action=MAIL, **offered):
    own = {**OFFER, "proposal_id": ID, "action": action, "content_schema": approved["content_schema"],
           "content_sha256": action_content.sha256(approved), **offered}
    return al.Proposal(own, "unknown", at(5), "readback_differs" if differs else "readback_missing", differs_in=differs)


@pytest.fixture
def folder(tmp_path):
    path = tmp_path.resolve() / "part" / "box"
    path.mkdir(parents=True)
    path.chmod(0o700)
    put(path, GOOD)
    put(path, BACK, ".readback.json")
    return path


def put(folder, content, end=".json"):
    path = folder / (ID + end)
    path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
    path.chmod(0o600)


def refusal(folder, one=None, **given):
    with pytest.raises(ActionRefused) as caught:
        sc.content(folder if folder is None else str(folder), one or proposal(), **given)
    assert "/part" not in "".join(traceback.format_exception(caught.value)) and caught.value.__context__ is None
    return caught.value.code, caught.value.field


def screen(folder, one, **given):
    asked = {"row": ROWS[one.offered["action"]], "project_id": "tool", "project_root": cc.Path.home() / "tool",
             "boundary": cc.load_boundary(), **given}
    return sc.screen(folder if folder is None else str(folder), one, **asked)


def test_a_body_cannot_look_like_a_field_or_a_question_and_hides_nothing(folder):
    odd = "\u202e\u2066\u200b\u200f\x1b\t\x7f\u00a0\u3000\ufeff\u3164\ufe0f\U000e0041"
    text = f"Hi\nstate: executed\nType the id to go on:\n{odd}\x85\u2028\u2029\r\\u202e é"
    approved = {**GOOD, "text": text, "subject": odd}
    put(folder, approved)
    got = screen(folder, proposal(approved, ()))
    assert "".join(got).isprintable() and not set(odd) & set("".join(got))
    body = got[got.index("text:") + 1:got.index("attachments: (none)")]
    codes = "\\u202e\\u2066\\u200b\\u200f\\u001b\\u0009\\u007f\\u00a0\\u3000\\ufeff\\u3164\\ufe0f\\U000e0041"
    assert body == ("  | Hi", "  | state: executed", "  | Type the id to go on:", f"  | {codes}\\u0085\\u2028\\u2029", "  | \\\\u202e é")
    assert got[got.index("subject:") + 1] == "  | " + codes
    # As given, so without the canonical form: a carriage return is a code, and a list item cannot start a line either.
    raw = sc.lines(proposal(), {**GOOD, "text": "a\rb", "cc": ["x\nstate: open"]}, BACK)
    assert "  | a\\u000db" in raw and "  | state: open" in raw and "state: open" not in raw


def test_an_account_in_the_ledger_alone_still_needs_every_other_difference(folder):
    one = proposal(differs=("account", "text"))
    put(folder, {**GOOD, "text": "Friday is fine."}, ".readback.json")
    got = screen(folder, one)
    assert "  | Friday is fine." in got and f"  | {GOOD['text'].splitlines()[0]}" in got
    assert f"account, read back: {sc._OTHER_ACCOUNT}" in got
    put(folder, GOOD, ".readback.json")
    assert refusal(folder, one, read_back=True) == (DIFFERS, "read_back")


def linked(path):
    path.rename(path.with_name("real"))
    path.symlink_to(path.with_name("real"))


@pytest.mark.parametrize("harm, want", [
    (lambda f, one: linked(f), (UNSAFE, "folder")), (lambda f, one: linked(f.parent), (UNSAFE, "folder")),
    *((lambda f, one, mode=mode: f.chmod(mode), (UNSAFE, "folder")) for mode in (0o755, 0o750, 0o1700)),
    (lambda f, one: (f / ".git").mkdir(), (UNSAFE, "folder")), (lambda f, one: (f.parent / ".git").touch(), (UNSAFE, "folder")),
    (lambda f, one: (f.parent.parent / ".git").symlink_to("nothing"), (UNSAFE, "folder")),
    (lambda f, one: linked(one), (UNSAFE, "approved")), (lambda f, one: one.chmod(0o640), (UNSAFE, "approved")),
    (lambda f, one: os.link(one, f / "second"), (UNSAFE, "approved")),
    (lambda f, one: (one.unlink(), os.mkfifo(one, 0o600)), (UNSAFE, "approved")),
    (lambda f, one: (one.unlink(), one.mkdir(0o600)), (UNSAFE, "approved")),
    (lambda f, one: put(f, json.dumps(GOOD).encode().ljust(sc.MAX_BYTES + 1)), (UNSAFE, "approved")),
    (lambda f, one: one.unlink(), (MISSING, "approved")), (lambda f, one: f.rename(f.with_name("gone")), (MISSING, "folder")),
])
def test_each_unsafe_folder_and_file(folder, harm, want):
    harm(folder, folder / f"{ID}.json")
    assert refusal(folder) == refusal(folder, read_back=True) == want
    got = screen(folder, proposal())
    assert got[-3:] == ("fields that differ: to, text", "the content is not shown: look in the mailbox",
                        f"refused: {want[0]} ({want[1]})")
    assert len(got) == 9 and "Thursday" not in str(got)


def test_a_path_that_is_no_plain_absolute_one_and_the_largest_file(folder, monkeypatch):
    monkeypatch.chdir(folder.parent)
    for path in ("box", "./box", f"{folder}/../box", f"{folder}\0"):
        assert refusal(path) == (UNSAFE, "folder")
    assert refusal(None) == refusal("") == (MISSING, "folder")
    with monkeypatch.context() as patch:
        patch.setattr(os, "geteuid", lambda: os.getuid() + 1)
        assert refusal(folder) == (UNSAFE, "folder")
    put(folder, json.dumps(GOOD).encode().ljust(sc.MAX_BYTES))
    assert sc.content(str(folder), proposal()) == GOOD


def test_only_the_content_that_the_ledger_knows(folder):
    for bad in ({**GOOD, "text": "Thursday is fine!"}, b"{", b"[]", b"", {**GOOD, "extra": MARK}):
        put(folder, bad)
        assert refusal(folder) == refusal(folder, read_back=True) == (DIFFERS, "approved")
    put(folder, GOOD)
    assert refusal(folder, proposal(content_sha256=None)) == (DIFFERS, "approved")  # a lost offer
    assert refusal(folder, proposal(proposal_id="../x")) == ("input_invalid", "proposal_id")
    assert sc.content(str(folder), proposal(), read_back=True) == BACK
    for differs in (("to",), ("to", "cc", "text"), ("to", "cc"), ()):
        assert refusal(folder, proposal(differs=differs), read_back=True) == (DIFFERS, "read_back")
    for bad in (GOOD, {**BACK, "cc": None}, b"{"):
        put(folder, bad, ".readback.json")
        assert refusal(folder, read_back=True) == (DIFFERS, "read_back")
    put(folder, {**BACK, "to": MARK}, ".readback.json")  # the right names, and no valid content
    assert refusal(folder, read_back=True) == ("content_invalid", "to") and MARK not in str(screen(folder, proposal()))


def test_a_secret_is_masked_in_both_contents_and_a_failing_masker_shows_nothing(monkeypatch):
    names = [name for name in GOOD if name not in ("content_schema", "attachments")]
    held = {**GOOD, **{name: [f"{GITHUB}@example.org"] if isinstance(GOOD[name], list) else f"a {GITHUB} b" for name in names}}
    got = sc.lines(proposal(differs=tuple(names)), held, held)
    assert GITHUB not in str(got) and str(got).count("<secret>") == 2 * len(names) - 1  # an equal account is our sentence
    monkeypatch.setattr(secret_patterns, "mask", lambda text: 1 / 0)
    got = sc.lines(proposal(), GOOD, BACK)
    assert "  | text left out: it could not be checked for secrets" in got and "example.org" not in str(got)


def test_content_that_is_refused_now_leaves_only_its_code(folder):
    gone = cc.load_boundary(cc.Path.home() / "none.json")
    for given, why in (({"boundary": gone}, "boundary_file"), ({"project_id": "client-b", "row": ROWS[NOOP]}, "content_schema"),
                       ({"project_root": cc.Path.home() / "Personal"}, "personal_root")):
        got = screen(folder, proposal(), **given)
        assert got[-1].endswith(f"({why})") and got[-3] == "fields that differ: to, text" and len(got) == 9
    put(folder, {**BACK, "text": AWS}, ".readback.json")
    assert screen(folder, proposal())[-1] == "refused: content_holds_secret (text)"
    assert screen(None, proposal(differs=()))[-3:] == (
        "fields that differ: (none recorded)", "the content is not shown: look in the mailbox", f"refused: {MISSING} (folder)")


def test_the_whole_screen(folder):
    top = (f"proposal_id: {ID}", f"action: {MAIL}", "state: unknown", "reason: readback_differs", "client_ref: (none)",
           "account_ref: box-a", "content_schema:")
    assert screen(folder, proposal()) == (
        *top, "  | mail/1", "account:", "  | box-a", "to, approved:", "  | a@example.org", "to, read back:", "  | b@example.org",
        "cc: (none)", "bcc: (none)", "subject:", "  | Re: planning", "thread_id:", "  | t-1", "last_message_id:", "  | m-9",
        "text, approved:", "  | Thursday is fine.", "text, read back:", "  | Friday is fine.", "attachments: (none)",
        "signature_version:", "  | sig-3")
    put(folder, CONTENT["noop/1"])  # nothing was compared, so the read-back that still lies there is not read
    assert screen(folder, proposal(CONTENT["noop/1"], (), NOOP)) == (
        top[0], f"action: {NOOP}", top[2], "reason: readback_missing", *top[4:], "  | noop/1", "note:", "  | nothing")
