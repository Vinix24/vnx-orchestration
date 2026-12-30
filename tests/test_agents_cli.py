"""ADR-121 part 4: ``vnx agents`` through ``main``, on a stand-in home with invented sessions."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "scripts" / "lib")]

import agent_turns as at  # noqa: E402
import agents_cli as cli  # noqa: E402
import operator_queue  # noqa: E402
import secret_patterns  # noqa: E402

PLANTED, SLUG = "the lighthouse keeps a purple ledger", "purple-ledger-planted"
SECRET = "ghp_" + "a1B2" * 9  # put together here: no line of this file has the shape of a secret
NOW: datetime  # set for each test


@pytest.fixture(autouse=True)
def _clock():
    global NOW
    NOW = datetime.now(timezone.utc).replace(microsecond=0)


def stamp(minutes):
    return (NOW - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = Path(os.path.realpath(tmp_path))
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setattr(at, "turns_dir", lambda: root / "turns")
    put(root / "turns" / "enabled", "")
    return root


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if isinstance(text, str) else json.dumps(text))
    return path


def turn(home, question="a question", answer="an answer", agent="desk/t0", session="s-1", folder=None, ago=60,
         origin="typed", state=None, project=None, harness="claude_code"):
    file = home / "sessions" / f"{session}.jsonl"
    if not file.exists():
        put(file, json.dumps({"type": "system", "cwd": str(folder or home / "work")}) + "\n")
    rows = [{"type": "user", "message": {"content": question}}]
    rows += [{"type": "assistant", "message": {"content": [{"type": "text", "text": answer}]}}] if answer else []
    first = len(file.read_text().splitlines()) + 1
    raws = [json.dumps(row) for row in rows]
    with file.open("a") as handle:
        handle.write("".join(raw + "\n" for raw in raws))
    refs = [at.make_ref(file, first + n, raw) for n, raw in enumerate(raws)]
    record = at.Turn(harness, session, f"q-{first}", "unknown", agent, project, stamp(ago),
                     stamp(ago - 1) if answer else None, origin, state or ("answered" if answer else "busy"),
                     refs[0], refs[1] if answer else None)
    with at.writer(home / "turns", wait_s=0) as held:
        held.batch(at.Session(harness, session, file, None, "unknown"),
                   at.Batch((record,), at.Position(first, first, "0" * 64)), now=NOW)
    return file


def run(capsys, monkeypatch, *argv, terminal=True):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal)
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def overview(capsys, monkeypatch):
    code, out, _err = run(capsys, monkeypatch, "--json")
    assert code == 0
    return json.loads(out)


def copies(home):
    return [p for p in home.rglob("*") if p.is_file() and p.parent.name != "sessions" and PLANTED in p.read_text()]


def names_file(own=(), **opaque):
    return json.dumps({"version": 1, "own": list(own), "opaque": {f"{key}/t0": v for key, v in opaque.items()}})


@pytest.mark.parametrize("content, said", [
    (names_file(["a/t0"]), "ok"), (None, "absent"), ("{", "invalid"), ("directory", "invalid"),
    (names_file(a="Bad Name"), "invalid"), (names_file(a="x", b="x"), "invalid"), (names_file(a=SLUG), "invalid")])
def test_the_planted_sentence_never_leaves(home, capsys, monkeypatch, content, said):
    turn(home, PLANTED, PLANTED, agent=f"{SLUG}/t0", folder=home / PLANTED)
    path = home / ".vnx" / "agent_names.json"
    if content == "directory":
        path.mkdir(parents=True)
    elif content is not None:
        put(path, content)
    code, out, err = run(capsys, monkeypatch, "--json")
    assert code == 0 and json.loads(out)["names"] == said
    assert [a["name"] for a in json.loads(out)["agents"]] == ["unnamed"]
    assert PLANTED not in out + err and SLUG not in out + err


def test_json_fields_and_names(home, capsys, monkeypatch):
    for n, agent in enumerate(("aa/t0", "bb/t0", "cc/t0", "dd/t0", None)):
        turn(home, agent=agent, session=f"s-{n}")
    put(home / ".vnx" / "agent_names.json", names_file(["aa/t0"], bb="lantern"))
    data = overview(capsys, monkeypatch)
    assert sorted(a["name"] for a in data["agents"]) == ["aa/t0", "lantern", "role_unknown", "unnamed", "unnamed"]
    assert set(data["agents"][0]) == {"name", "state", "asked_at", "answered_at", "unread", "last_read", "not_read",
        "live_dispatches", "live_work_not_read", "open_points", "inbox_not_read"}
    assert data["schema"] == "agents_overview/1"


def test_a_secret_is_masked_also_across_the_cut(home, capsys, monkeypatch):
    turn(home, "x" * 100 + " " + SECRET, "the answer " + SECRET)
    for argv in ((), ("show", "desk/t0")):
        code, out, _err = run(capsys, monkeypatch, *argv)
        assert code == 0 and "ghp_" not in out and "a question" not in out
        assert "xxxx" in out
    for argv in ((), ("show", "desk/t0")):
        code, out, err = run(capsys, monkeypatch, *argv, terminal=False)
        assert "xxxx" not in out + err and "ghp_" not in out + err and "the answer" not in out + err
        assert (code, cli.NO_TERMINAL in out) == ((3, False) if argv else (0, True))


def test_a_free_folder_control_characters_and_a_failing_mask(home, capsys, monkeypatch):
    boundary(home)
    turn(home, session="s-0", folder=home / "work", ago=90).unlink()
    turn(home, PLANTED, "red \x1b[31m text\rover", folder=home / "work")
    assert PLANTED in run(capsys, monkeypatch)[1] and copies(home) == []
    _code, out, _err = run(capsys, monkeypatch, "show", "desk/t0")
    assert PLANTED in out and "| gone" in out and copies(home) == []
    assert "\x1b" not in out and "\r" not in out and "\\x1b[31m" in out
    def broken(_text):
        raise RuntimeError(PLANTED)
    monkeypatch.setattr(secret_patterns, "mask", broken)
    code, out, err = run(capsys, monkeypatch, "show", "desk/t0")
    assert code == 0 and "not shown" in out and PLANTED not in out + err


def boundary(home):
    put(home / ".vnx" / "content_boundary.json", {"version": 1, "client_roots": [str(home / "clients")],
        "personal_roots": [str(home / "private")], "client_project_ids": ["invented-client"]})


@pytest.mark.parametrize("form", ("client_root", "personal_root", "client_id", "unknown_folder", "unusable",
                                  "one_of_two", "beside_a_removed_one"))
def test_no_text_of_a_restricted_folder(home, capsys, monkeypatch, form):
    folder = home / {"personal_root": "private", "client_id": "work"}.get(form, "clients") / "x"
    if form == "client_id":
        put(folder / ".vnx-project-id", "invented-client\n")
    boundary(home)
    if form == "unusable":
        put(home / ".vnx" / "content_boundary.json", "{")
        folder = home / "work"
    file = turn(home, PLANTED, folder=folder)
    if form == "beside_a_removed_one":
        turn(home, session="s-0", folder=home / "work", ago=90).unlink()
    if form == "unknown_folder":
        file.write_text(file.read_text().replace('"cwd"', '"other"'))
    if form == "one_of_two":
        turn(home, PLANTED + " again", session="s-2", folder=home / "work", ago=10)
    code, out, err = run(capsys, monkeypatch, "show", "desk/t0")
    assert code == 3 and PLANTED not in out + err and cli.RESTRICTED in err
    code, out, err = run(capsys, monkeypatch)
    assert code == 0 and PLANTED not in out + err and cli.RESTRICTED in out
    assert copies(home) == []
    (home / ".vnx" / "content_boundary.json").unlink()
    code, out, _err = run(capsys, monkeypatch, "show", "desk/t0")
    assert code == 0 and PLANTED in out


def test_gone_changed_and_an_absent_adapter(home, capsys, monkeypatch):
    gone = turn(home, PLANTED, session="s-1", ago=30)
    changed = turn(home, PLANTED, session="s-2", ago=20)
    turn(home, PLANTED, session="s-3", harness="codex", ago=10)
    gone.unlink()
    changed.write_text(changed.read_text().replace("lighthouse", "windmill"))
    code, out, err = run(capsys, monkeypatch, "show", "desk/t0")
    assert code == 0 and "| gone" in out and "| changed" in out and "| not shown" in out
    assert "windmill" not in out and PLANTED not in out + err


def test_unread_seen_and_unread_again(home, capsys, monkeypatch):
    given, real = [], at.is_read
    monkeypatch.setattr(at, "is_read", lambda fold, t: given.append(len(fold.turns)) or real(fold, t))
    turn(home, ago=60)
    turn(home, "rotate", origin="automatic", ago=30)
    agent = overview(capsys, monkeypatch)["agents"][0]
    assert (agent["unread"], agent["state"], agent["asked_at"]) == (1, "answered", stamp(60))
    code, out, _err = run(capsys, monkeypatch, "seen", "desk/t0", terminal=False)
    assert code == 0 and f"asked {stamp(60)}, answered {stamp(59)}" in out
    assert overview(capsys, monkeypatch)["agents"][0]["unread"] == 0
    assert run(capsys, monkeypatch, "seen", "desk/t0")[0] == 3
    turn(home, session="s-2", ago=10)
    given.clear()
    assert overview(capsys, monkeypatch)["agents"][0]["unread"] == 1
    assert sorted(given) == [1, 2]  # is_read gets the turns of the one session, never the whole fold


def test_seen_while_the_lock_is_taken(home, capsys, monkeypatch):
    turn(home)
    monkeypatch.setattr(cli, "WAIT_S", 0.1)
    before = (home / "turns" / at.LEDGER).read_bytes()
    lock = "import fcntl,sys; f=open(sys.argv[1]); fcntl.flock(f,fcntl.LOCK_EX); print(1,flush=True); input()"
    holder = subprocess.Popen([sys.executable, "-c", lock, str(home / "turns" / at.LOCK)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline() == "1\n"
        assert run(capsys, monkeypatch, "seen", "desk/t0")[0] == 4
    finally:
        holder.communicate("\n")
    assert (home / "turns" / at.LEDGER).read_bytes() == before


def test_order_of_the_list(home, capsys, monkeypatch):
    turn(home, agent="read/t0", session="s-1")
    turn(home, agent="busy/t0", session="s-2", answer=None)
    turn(home, agent="waits/t0", session="s-3", answer=None, state="waiting_for_operator")
    turn(home, agent="unread/t0", session="s-4")
    turn(home, agent="lost/t0", session="s-5", answer=None, state="unknown", origin="unknown")
    run(capsys, monkeypatch, "seen", "read/t0")
    _code, out, _err = run(capsys, monkeypatch)
    listed = [line.split()[0] for line in out.splitlines() if "  unread " in line]
    assert listed == ["waits/t0", "unread/t0", "busy/t0", "lost/t0", "read/t0"] and "(origin unknown)" in out


def test_what_is_not_known_is_said(home, capsys, monkeypatch):
    turn(home)
    assert "never been a sweep" in run(capsys, monkeypatch)[1]
    with at.writer(home / "turns", wait_s=0) as held:
        held.sweep([], {"agent_turns_codex": "adapter_absent", "only/t0": "file_gone"}, now=NOW - timedelta(minutes=16))
    (home / "turns" / "enabled").unlink()
    out = run(capsys, monkeypatch)[1]
    assert "older than 15 minutes" in out and "sweep is off" in out
    assert "not read: agent_turns_codex: adapter_absent" in out and "not read: file_gone" in out
    data = overview(capsys, monkeypatch)
    assert data["stale"] is True and data["enabled"] is False and len(data["agents"]) == 2
    assert data["adapters_not_read"] == {"agent_turns_codex": "adapter_absent"}


def blockers(capsys, monkeypatch, *fields):
    agent = overview(capsys, monkeypatch)["agents"][0]
    return tuple(agent[name] for name in fields)


def test_each_code_of_the_live_work(home, capsys, monkeypatch):
    turn(home, project="garden")
    index = home / ".vnx-data" / "garden" / "state" / "t0_index.json"
    good = {"available": True, "counts": {"live": 2, "starting": 1, "unmeasured": 0}}
    def got(work, ago=0):
        put(index, {"schema": "t0_index/1.6", "timestamp": stamp(ago), "live_work": work})
        return blockers(capsys, monkeypatch, "live_dispatches", "live_work_not_read")
    assert blockers(capsys, monkeypatch, "live_dispatches", "live_work_not_read") == (None, "live_work_absent")
    assert got(good) == (3, None)
    assert got(good, ago=241) == (None, "live_work_stale")
    for work in ({"available": False}, None, {"available": True, "counts": {}},
                 {"available": True, "counts": {"live": 0, "starting": 0, "unmeasured": 1}}):
        assert got(work) == (None, "live_work_unreadable")
    put(index, "{")
    assert blockers(capsys, monkeypatch, "live_dispatches", "live_work_not_read") == (None, "live_work_unreadable")


def test_each_code_of_the_inbox_and_no_write_in_it(home, capsys, monkeypatch):
    turn(home, project="garden")
    state = home / ".vnx-data" / "garden" / "state"
    good = dict(schema=operator_queue.SUMMARY_SCHEMA, project_id="garden", generated_at=stamp(0), ledger_bytes=0,
                status="ok", open_total=4, more=0, points=[])
    def got(summary):
        if summary is not None:
            put(state / "operator_inbox_summary.json", summary)
        before = {p.name: p.read_bytes() for p in state.glob("*")}
        found = blockers(capsys, monkeypatch, "open_points", "inbox_not_read")
        assert {p.name: p.read_bytes() for p in state.glob("*")} == before
        return found
    assert got(None) == (None, "inbox_absent")
    assert got(good) == (4, None)
    assert got({**good, "ledger_bytes": 9}) == (None, "inbox_stale")
    assert got("{") == (None, "inbox_unreadable")
    assert got({**good, "status": "unknown"}) == (None, "inbox_unreadable")


def test_refusals_and_a_damaged_ledger(home, capsys, monkeypatch):
    turn(home, PLANTED)
    for argv in (("show", "desk/t0", "--json"), ("seen", "desk/t0", "--json"), ("--json", "seen", "desk/t0"),
                 ("show", "desk/t0", "--last", "0")):
        assert run(capsys, monkeypatch, *argv)[0] == 2
    assert run(capsys, monkeypatch, "show", "no/t0")[0] == 3
    with (home / "turns" / at.LEDGER).open("a") as handle:
        handle.write("damaged\n")
    for argv in ((), ("--json",), ("show", "desk/t0"), ("seen", "desk/t0")):
        code, out, err = run(capsys, monkeypatch, *argv)
        assert (code, out) == (5, "") and PLANTED not in err and str(home) not in err


@pytest.mark.parametrize("command", (
    [str(REPO / "bin" / "vnx")], [sys.executable, "-c", "from vnx_cli.main import main; main()"]))
def test_both_entries_in_a_real_process(home, command):
    turn(home)
    put(home / ".vnx-data" / "_agent_turns" / at.LEDGER, (home / "turns" / at.LEDGER).read_text())
    data = put(home / "data" / "mode.json", {"mode": "starter"}).parent  # bin/vnx refuses by the mode in this file
    env = dict(os.environ, HOME=str(home), PYTHONPATH=str(REPO), VNX_DATA_DIR=str(data), VNX_DATA_DIR_EXPLICIT="1")
    done = subprocess.run([*command, "agents", "--json"], capture_output=True, text=True, env=env, cwd=REPO)
    assert done.returncode == 0, done.stderr
    assert [a["name"] for a in json.loads(done.stdout)["agents"]] == ["unnamed"]
