"""``vnx action resolve`` and ``sweep`` (ADR-118 decisions 5, 8 and 12) with a stand-in for the terminal; a real one is in
``test_action_repair_cli``. The home, ids and texts are invented."""
import io
import json
import os
import shlex
import subprocess
import sys
import unicodedata
from types import SimpleNamespace

import pytest
from test_action_claim_cli import CLAIM, box, env, mode, says  # noqa: F401  box is a fixture
from test_action_cli import INPUT, ROOT, action_cli, answered, call, home, ledger, no, setting, w  # noqa: F401
from test_action_ledger import ID, NEXT, P, al
from test_action_ledger_write import trio  # noqa: F401  a fixture
from test_action_list import made
from test_action_offer import MAIL, OWN
from test_action_result_cli import RESULT, saw

import action_content
import action_operator
import action_screen as sc

ASK, HAND = "\nType the whole proposal id: ", ("--outcome", "done_by_hand", "--reason", "seen")
ACTOR, BODY, ENDED = action_operator.actor_class, MAIL["content"], (0, {"state": "done_by_hand", "repeated": False})
MARKS = ("VNX_AGENT_ID", "CLAUDE_ROLE", *ACTOR.DISPATCH_MARKERS, *ACTOR.TERMINAL_MARKERS)


def content(home, own, approved, back=None):  # noqa: F811
    """The folder of the consumer, beside the home, with the two files of a proposal."""
    folder = home.parent / "box"
    folder.mkdir(mode=0o700, exist_ok=True)
    setting(ledger(home).parent, {"VNX_ACTION_CONTENT_DIR": str(folder)}, P)
    for end, one in ((".json", approved), (".readback.json", back)):
        (folder / (own + end)).write_text(json.dumps(one))
        (folder / (own + end)).chmod(0o600)
    return folder


def waiting(home, text):  # noqa: F811
    """An ``unknown`` proposal with this text, in a year that is over: the command has the real clock."""
    body = {**BODY, "text": text}
    data = made("lost", action=MAIL["action"], content_sha256=action_content.sha256(body))
    ledger(home).write_bytes(data.replace(b"2027-", b"2020-"))
    return content(home, ID, body)


def ours(shown, width):
    """The rows without the bar on a terminal of ``width`` cells, which wraps a longer line itself."""
    out = []
    for line in shown.split("\n"):
        row, used = "", 0
        for one in line:
            # a real terminal has a newer width table than Python: from U+1100 up, count the wider one
            cells = 2 if ord(one) >= 0x1100 or unicodedata.east_asian_width(one) in "WFA" else 1
            if used + cells > width:
                out, row, used = [*out, row], "", 0
            row, used = row + one, used + cells
        out.append(row)
    return [row for row in out if not row.startswith("  | ")]


@pytest.fixture
def ask(home, monkeypatch, capfdbinary):  # noqa: F811
    for name in MARKS:
        monkeypatch.delenv(name, raising=False)

    def run(own=ID, *argv, command="resolve", typed=None, width=80, encoding="utf-8", tty=True):
        err = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="backslashreplace")
        keys = io.BytesIO(f"{own}\n".encode() if typed is None else typed)
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: tty, buffer=keys))
            patch.setattr(sys, "stderr", err)
            patch.setattr(action_operator, "_terminal", lambda stream: tty)
            patch.setattr(action_operator, "columns", lambda: width)
            code = action_cli.main([command, own, "--project", P, *(HAND if command == "resolve" else ()), *argv])
        err.flush()
        shown = err.buffer.getvalue()
        return *answered(home, code, capfdbinary.readouterr().out, shown), shown.decode()
    return run


@pytest.mark.parametrize("argv, mark, want", [
    *(([], mark, no("actor_not_operator")) for mark in (None, *MARKS)),
    (["--probe"], None, no(INPUT)), (["--yes"], None, no(INPUT)), (["--project", "proj-z"], None, no("project_unknown")),
    (["--reason", " "], None, no(INPUT, field="reason")), (["--outcome", "executed"], None, no(INPUT, field="outcome")),
    (["--final-sha256", "x"], None, no(INPUT, field="final_sha256"))], ids=str)
def test_the_arguments_the_project_and_the_gate_come_before_the_first_read(ask, monkeypatch, argv, mark, want):
    for module, name in ((w, "_open"), (w, "_absent"), (sc, "_opened"), (action_cli.action_settings, "read")):
        monkeypatch.setattr(module, name, lambda *_, **__: 1 / 0)
    if mark:
        monkeypatch.setenv(mark, "x-1")
    assert ask(ID, *argv, tty=mark is not None) == (*want, "")


@pytest.mark.parametrize("typed", [b"", b"\n", ID.encode(), ID[:10].encode() + b"\n", f" {ID}\n".encode(), f"{NEXT}\n".encode()])
def test_another_text_or_the_end_of_input_writes_nothing(home, ask, typed):  # noqa: F811
    waiting(home, "Hi")
    before = ledger(home).read_bytes()
    code, answer, shown = ask(typed=typed)
    assert (code, answer) == no("confirmation_differs") and shown.endswith(ASK) and ledger(home).read_bytes() == before


def test_the_road_to_done_by_hand_with_the_box_off(box, call, ask):  # noqa: F811
    back = {**BODY, "text": "note=" + "cd2" * 15}
    assert call(*CLAIM, stdin=says())[0] == 0 and call(*RESULT, stdin=saw(read_back=back))[1]["differs_in"] == ["text"]
    content(box, OWN, BODY, back)
    mode(box, "off")
    code, answer, shown = ask(OWN, "--final-sha256", "a" * 64)
    assert (code, answer) == ENDED
    assert "\ntext, approved:\n  | Thursday is fine.\ntext, read back:\n  | note=<secret>\n" in shown
    assert shown.endswith(f"\n\nproposal_id: {OWN}\naction: {MAIL['action']}\nstate: unknown\nreason: readback_differs\n"
                          f"client_ref: client-a\naccount_ref: box-a\nfields that differ: text\noutcome: done_by_hand{ASK}")
    before = ledger(box).read_bytes()
    assert json.loads(before.splitlines()[-1])["final_sha256"] == "a" * 64
    assert ask(OWN, typed=b"") == (0, {**ENDED[1], "repeated": True}, "") and ledger(box).read_bytes() == before


@pytest.mark.parametrize("width", [80, 40])
@pytest.mark.parametrize("pad, encoding", [(" ", "utf-8"), ("\u4e00", "utf-8"), ("\u00a1", "utf-8"), ("\u4e00", "ascii"),
                                           ("\u2630", "utf-8"), ("\u4dc0", "utf-8")])
def test_no_part_of_the_content_starts_at_the_first_column(home, ask, width, pad, encoding):  # noqa: F811
    waiting(home, "Hi")
    plain = ours(ask(typed=b"")[2], width)
    waiting(home, "\n".join("." + pad * n + end for n in range(20, 400) for end in ("state: executed", ASK[1:])))
    code, answer, shown = ask(width=width, encoding=encoding)
    assert (code, answer) == ENDED and shown.count("state: executed") > 100 and ours(shown, width) == plain


def test_a_fold_keeps_every_character_and_the_width_is_never_a_variable(monkeypatch):
    assert sc.fold(["abcdefgh", "", "  | \u4e00\u4e00"], 7) == ("abcdefg", "  | h", "", "  | \u4e00", "  | \u4e00")
    assert sc.fold(["abcdefg\u4e00"], 0) == ("abcdef", "  | g", "  | \u4e00")
    assert sc.fold(["\u00f1" * 80], 80) == ("\u00f1" * 80,)  # narrow in the table: no early fold
    monkeypatch.setenv("COLUMNS", "33")
    for size, want in (((41, 9), 41), ((0, 0), 80), (None, 80)):  # the last one is no terminal
        monkeypatch.setattr(sys, "stderr", SimpleNamespace(fileno=lambda: 2) if size else None)
        monkeypatch.setattr(os, "get_terminal_size", lambda fd: os.terminal_size(size))
        assert action_operator.columns() == want


@pytest.mark.parametrize("change, differs", [({}, ["account"]), ({"text": "Friday."}, ["account", "text"]),
                                             ({"account": "box-c"}, ["account"])], ids=str)
def test_another_account_that_the_service_named(box, call, ask, change, differs):  # noqa: F811
    back, sentence = {**BODY, **change}, f"account, read back: {sc._OTHER_ACCOUNT}\n"
    assert call(*CLAIM, stdin=says())[0] == 0
    assert call(*RESULT, stdin=saw(read_back=back, observed_account="box-b"))[1]["differs_in"] == differs
    content(box, OWN, BODY, {**back, "subject": "Another"})  # a field that the ledger does not name
    shown = ask(OWN, typed=b"")[2]
    assert "refused: content_file_differs (read_back)" in shown and "Thursday" not in shown and sentence not in shown
    content(box, OWN, BODY, back)
    code, answer, shown = ask(OWN, width=100)
    assert (code, answer) == ENDED and "  | Thursday is fine." in shown and ("  | Friday." in shown) == ("text" in differs)
    read_back = "account, read back:\n  | box-c\n" if "account" in change else sentence
    assert f"account, approved:\n  | box-a\n{read_back}" in shown


def test_a_kind_without_an_account_shows_the_one_of_the_ledger():
    note = {"content_schema": "noop/1", "note": "x"}
    one = al.Proposal({**dict.fromkeys(al.OFFERED), **note, "account_ref": "box-a"}, "unknown", "", None, differs_in=("account",))
    assert sc.lines(one, note, note)[-3:] == ("account, approved:", "  | box-a", f"account, read back: {sc._OTHER_ACCOUNT}")


@pytest.mark.parametrize("outcome", ["done_by_hand", "dead_letter"])
def test_the_command_of_list_ends_a_proposal_also_with_an_unsafe_folder(home, ask, call, outcome):  # noqa: F811
    waiting(home, "Thursday").chmod(0o755)
    item, = call("list", "--project", P)[1]["items"]
    words = shlex.split(item["command"].replace("|".join(item["decisions"]), outcome).replace("<text>", "seen by me"))
    assert vars(action_cli._parser().parse_args(words[2:])).items() >= {"outcome": outcome, "reason": "seen by me"}.items()
    code, answer, shown = ask(words[3], *words[4:])
    assert (code, answer) == (0, {"state": outcome, "repeated": False})
    assert "\nrefused: content_unsafe (folder)\n" in shown and "Thursday" not in shown


@pytest.mark.parametrize("entry", [[f"{ROOT}/bin/vnx"], [sys.executable, "-Pm", "vnx_cli.main"]], ids=["bin", "pip"])
def test_the_sweep_through_both_entries(home, trio, entry):  # noqa: F811
    (home / "mode.json").write_text('{"mode": "starter"}')
    ledger(home).write_bytes(trio.read_bytes().replace(b"2027-", b"2020-"))
    shell = env(home, VNX_DATA_DIR=str(home), VNX_DATA_DIR_EXPLICIT="1", PYTHONPATH=str(ROOT) if entry[1:] else "")

    def sweep(*more):
        done = subprocess.run([*entry, "action", "sweep", "--project", P, *more], input=b"", capture_output=True, env=shell, timeout=60)
        return answered(home, done.returncode, done.stdout, done.stderr)
    assert sweep("--probe") == no(INPUT)
    third = al.proposal_id(P, "k-3")
    assert sweep() == (0, {"expired": [ID], "lapsed": [NEXT], "lease_passed": [third], "points": sorted([NEXT, third])})
    assert sweep() == (0, {"expired": [], "lapsed": [], "lease_passed": [], "points": []})
