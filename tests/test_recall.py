"""``vnx recall``: real ledgers in tmp_path, written by their own writers; roles and read policy are the fakes of ``World``."""
from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest
from test_agent_messages import FAKES, World, am, put, sent, tear
from test_msg_cli import ROOT  # puts scripts and scripts/lib on the path
from test_vnx_cli_msg import _process

import besluiten_adapter as ba
import operator_queue_ask as qa
import recall
import recall_cli
import secret_patterns
from vnx_cli import _engine
from vnx_cli.commands import recall as pip_recall

PLANTED = "ghp_" + "a1" * 12
ROWS = """The gate waits for the newest build|Backups of the database run every night|A builder never merges its own work
Invoices leave on the first Monday|The mailbox stays closed in the weekend|Drempel voor wijzigingen is 450 regels
Passwords rotate each quarter|The website moves to another provider|Screenshots belong in the report
Translations follow the English source|The cache expires after ten minutes|Customers see prices without tax
Holiday planning closes in March|The printer on floor two is retired|Logs older than ninety days are removed
Meetings start at nine|The crawler skips images|Interns get a laptop on day one|The fallback model is switched off
Reviewers answer within a day|The parser rejects tabs|Discounts need approval|The queue drains before a restart
Fonts are served locally|The sandbox hides credentials|Contracts are signed on paper|The timer fires at dawn
Budgets close in December|The index is rebuilt weekly|Labels are printed in colour"""
ASKED = {"how many changed lines: welke drempel geldt": "450", "when do we make a backup at night": "Backups",
         "may a builder merge": "never merges", "which day do invoices go out": "first Monday", "how long is the cache valid": "expires",
         "who approves a discount": "Discounts", "when are old logs deleted": "ninety", "does the crawler fetch images": "skips",
         "how fast must reviewers respond": "within a day", "where do screenshots go": "Screenshots"}

@pytest.fixture
def desk(tmp_path, monkeypatch, capsys):
    world = World(tmp_path.resolve(), monkeypatch)
    world.fake("agent_message_roles", FAKES["agent_message_roles"].replace('"gamma"', '"alphb"'))
    world.start()
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)
    for name in ("alpha", "alphb"):
        (world.root / name / "daily-log").mkdir(parents=True)
        (world.root / name / ".vnx-project-id").write_text(name)
    def run(*argv, at="alpha"):
        monkeypatch.chdir(world.at("alpha").parent / at)
        return (recall_cli.main(list(argv)), *capsys.readouterr())
    run.world, run.file = world, world.root / "notes.md"
    run.paths = {"decisions": world.root / "alpha/daily-log/besluiten.ndjson", "messages": world.box / am.LEDGER,
                 "questions": world.root / "home/.vnx-data/alpha/state/operator_queue.ndjson", "also": run.file}
    return run

def add(desk, source, text, who="alpha", **over):
    if source == "decisions":
        fields = {**ba._velden(who, text[:90], {"citaat": text, "ts": "2026-01-05", "point_id": "pt"}), **over}
        return ba.Register(desk.world.root / who / "daily-log").schrijf(fields).besluit_id
    if source == "questions": return qa.ask(who, bron="vraag", ref="antwoord", vraag=text, sluit_bij="x", opened_by="T0")["point_id"]
    if source == "messages": return put(desk.world.box, sent("".join(filter(str.isalnum, text)), body=text, project_id=who, from_role=f"{who}/t0"))[1][0]["message_id"]
    desk.file.write_text(f"# Notes\n\n## {text}\n")

def test_other_words_find_the_row_in_the_first_ten(desk):
    for i, text in enumerate(ROWS.replace("\n", "|").split("|")):
        add(desk, ("decisions", "questions", "messages")[i % 3], text)
    found = [want in str([hit["text"] for hit in json.loads(desk(ask, "--json")[1])["hits"]]) for ask, want in ASKED.items()]
    assert sum(found) >= 9, found  # the rate measured on the real data was 36 of 40
    assert desk("crawler images")[1].startswith("Rows that match:")
    assert (out := desk("crawler paper", "--limit", "1")[1]).startswith("No row holds every word") and "\n1 more;" in out

def test_every_way_to_name_a_number(desk):
    old = add(desk, "decisions", "The limit of 463 lines")
    new = add(desk, "decisions", "Follow-up after pr 3979", vervangt=old)
    add(desk, "questions", "Is 4630 or 1.463 enough?")
    add(desk, "also", "463. The number itself (2026-12-31)")
    for ask in ("463", "#463", "besluit 463"):
        lines = desk(ask, "--also", str(desk.file))[1].split("\n")
        assert lines[1] == f"also {desk.file} 463 2026-12-31 -" and lines[3].startswith(f"decisions {old} ") and "4630" not in "".join(lines)
    assert desk("#3979")[1].split("\n")[1].startswith(f"decisions {new} 2026-01-05 valid")
    assert desk(old)[1].split("\n")[1:4:2] == [f"decisions {old} 2026-01-05 replaced by {new}", f"decisions {new} 2026-01-05 valid"]

def test_the_state_of_a_decision_and_the_answer_of_a_question(desk):
    gone = add(desk, "decisions", "Alder rule")
    ba.Register(desk.paths["decisions"].parent).schrijf({"event": "ingetrokken", "betreft": gone, "reden": "no use", "context": "alpha",
        "besloten_op": "2026-01-06", "vastgelegd_door": "operator", "bron": {"soort": "pr", "ref": "1", "citaat": ""}})
    add(desk, "decisions", "Birch rule", herzien_op="2026-01-07")  # long past on every clock
    qa.answer("alpha", add(desk, "questions", "Which cedar?"), quote="The tall one", vastgelegd_door="T0")
    assert " withdrawn\n" in desk("alder")[1] and " review due\n" in desk("birch")[1]
    assert " answered\n    Which cedar? → The tall one" in desk("cedar")[1]

@pytest.mark.parametrize("source", ["decisions", "questions", "messages"])
def test_nothing_of_a_project_whose_name_differs_in_one_letter(desk, monkeypatch, source):
    add(desk, source, "maple theirs", who="alphb")
    assert desk("maple")[::2] == (0, "") and "alphb" not in (out := desk("maple")[1]) and out.count(" 0 rows") == 3
    add(desk, source, "maple ours")
    assert "theirs" not in (out := desk("maple")[1]) and f"source {source}: read, 1 rows" in out
    monkeypatch.setenv("VNX_PROJECT_ID", "alphb")  # in the folder of alpha: no decisions or messages of either
    code, out, _ = desk("maple")
    assert code == 5 and "ours" not in out and "messages: unreadable, unknown rows; refused: not_party" in out

@pytest.mark.parametrize("source, damage, state", [
    *((s, d, "empty") for s in ("decisions", "questions", "also") for d in ("empty", "absent") if (s, d) != ("also", "absent")),
    ("messages", "none", "empty"), ("messages", "absent", "unreadable"), ("also", "absent", "unreadable"),  # the role is in that ledger
    ("decisions", "{broken\n", "partly"), ("decisions", "{torn", "partly"), ("messages", "{", "partly"), ("also", "no heading", "partly"),
    ("questions", "{broken\n", "unreadable"), ("decisions", "package", "unreadable"),  # its reader refuses a ledger with one bad line
    *((s, "folder", "unreadable") for s in ("decisions", "questions", "messages", "also")),
    *((s, "dangling", "unreadable") for s in ("decisions", "questions", "messages", "also")),
    ("also", b"## 1\n\xff\xfe\n", "unreadable")])
def test_a_source_that_was_not_read_in_full_is_never_nothing_found(desk, monkeypatch, source, damage, state):
    path = desk.paths[source]
    path.parent.mkdir(parents=True, exist_ok=True)
    if damage in ("absent", "folder", "dangling"):
        path.unlink(missing_ok=True)
        if damage == "folder": path.mkdir()
        if damage == "dangling": path.symlink_to(desk.world.root / "gone")
    elif isinstance(damage, bytes):
        path.write_bytes(damage)
    elif source == "messages":
        tear(path.parent, f'{{"message_id":"{add(desk, source, "oak")}","event":"transition",') if damage != "none" else None
    else:
        monkeypatch.setitem(sys.modules, "besluiten_adapter", None) if damage == "package" else None
        path.write_text("" if damage == "empty" else damage)
    code, out, _ = desk("zebra", *(["--also", str(path)] if source == "also" else []))
    assert code == {"empty": 0, "partly": 3, "unreadable": 5}[state] and f"{state}, " in out.split(f"source {source}")[1].split("\n")[0]
    assert ("Nothing found" in out) == (code == 0) and "broken" not in out

def test_a_refused_message_and_a_caller_without_a_role(desk):
    add(desk, "decisions", "walnut decision")
    add(desk, "messages", "walnut message")
    assert desk("walnut")[0] == 0 and desk("walnut", at="alpha/daily-log")[0] == 5
    desk.world.fake("agent_message_read_policy", "def check_read(*a, **k): return 'provider_closed'")
    code, out, _ = desk("walnut")
    assert code == 3 and "walnut decision" in out and "walnut message" not in out and "1 withheld by the read check: provider_closed" in out
    assert desk("walnut", at="home")[0] == 2  # no identity

@pytest.mark.parametrize("source", ["decisions", "questions", "messages", "also"])
def test_a_secret_never_leaves(desk, monkeypatch, source):
    monkeypatch.setattr("besluitenregister.schrijver.weiger_geheimen", lambda line: None)  # a row from before the writers refused it
    monkeypatch.setattr(qa.oq, "_secret_names", lambda line: [])
    add(desk, source, f"7 hazel {PLANTED}")
    for argv in (["hazel"], ["hazel", "--json"], [PLANTED], ["hazel", "--also", f"/{PLANTED}"]):
        code, out, err = desk(*argv, "--also", str(desk.file))
        assert PLANTED not in out + err and "hazel" not in out and "withheld" in out

@pytest.mark.parametrize("ask", ['"elm', 'elm OR "x" AND', "elm*", "elm -ash", "NEAR(elm ash)", "text:elm", "elm^2 {a}", "'elm'; --"])
def test_no_word_is_syntax(desk, ask):
    add(desk, "decisions", "elm")
    assert desk(ask)[0] == 0 and "decisions B-" in desk(ask)[1]

def test_both_commands_pass_arguments_and_exit_code(tmp_path):
    (tmp_path / ".vnx-project-id").write_text("alpha")
    for command in ([sys.executable, "-m", "vnx_cli.main"], ["bash", str(ROOT / "bin" / "vnx")]):
        done = _process(*command, "recall", "a b", "fir", "--also", "x y.md", "--json", home=tmp_path)
        assert done.returncode == 5 and json.loads(done.stdout)["sources"][3]["source"] == "also x y.md", done.stderr
    for argv in (["of"], ["fir", "--limit", "0"], ["fir", f"--{PLANTED}"]):
        done = _process(*command, "recall", *argv, home=tmp_path)
        assert done.returncode == 2 and "vnx recall: " in done.stderr and PLANTED not in done.stderr

def test_a_torn_last_line_of_the_question_ledger(desk):
    add(desk, "questions", "Which rowan?")
    with desk.paths["questions"].open("a") as ledger:
        ledger.write('{"kind":"opened",')
    code, out, _ = desk("rowan")
    assert code == 5 and "questions: unreadable, unknown rows; cannot be parsed: line 2" in out and "Nothing found" not in out

def test_the_same_path_twice_is_one_source(desk):
    add(desk, "also", "1 larch")
    data = json.loads(desk("larch", "--also", str(desk.file), "--also", str(desk.file), "--json")[1])
    assert len(data["sources"]) == 4 and len(data["hits"]) == 1

@pytest.mark.parametrize("text, half", [
    (f"{'x ' * 100}{PLANTED}{' y' * 20} hazel{' z' * 100}", "a1a1a1"),  # the excerpt begins inside the key
    (f"{'x ' * 100}hazel{' y' * 61} {PLANTED}{' z' * 100}", "ghp_a1"),  # the excerpt ends inside the key
], ids=["begin", "end"])
def test_a_key_that_the_excerpt_would_cut_in_half_never_leaves(desk, text, half):
    add(desk, "also", text)
    row = recall._also("also", desk.file)[0][0]
    cut = recall._hit(row._replace(withheld=False), row.text.index("hazel"))["excerpt"]
    assert half in cut and not secret_patterns.find(cut)  # without the row check the last check passes this
    for flags in ([], ["--json"]):
        code, out, err = desk("hazel", "--also", str(desk.file), *flags)
        assert code == 0 and "withheld" in out and half not in out + err

def test_the_pip_command_without_the_script(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(_engine, "engine_root", lambda: tmp_path)
    assert pip_recall.vnx_recall(SimpleNamespace(recall_args=[PLANTED])) == 69
    assert capsys.readouterr().err == "vnx recall: recall_cli.py is not installed\n"

@pytest.mark.parametrize("error", [OSError(7, "Argument list too long", PLANTED), subprocess.SubprocessError(PLANTED)])
def test_a_child_that_cannot_start_is_one_line_without_the_arguments(monkeypatch, capsys, error):
    def refuse(*a, **k):
        raise error
    monkeypatch.setattr(pip_recall.subprocess, "run", refuse)
    assert pip_recall.vnx_recall(SimpleNamespace(recall_args=[PLANTED])) == 1
    assert capsys.readouterr().err == f"vnx recall: could not start recall_cli.py: {type(error).__name__}\n"

def test_an_unexpected_error_names_its_type_only(desk, monkeypatch):
    def fail(*a, **k):
        raise KeyError(PLANTED)
    monkeypatch.setattr(recall, "recall", fail)
    assert desk("hazel") == (1, "", "vnx recall: unexpected error: KeyError\n")
