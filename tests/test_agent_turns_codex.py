"""ADR-121 part 3: the Codex adapter on invented sessions with the measured shapes. Invented content only."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import agent_turn_sweep as sweep  # noqa: E402
import agent_turns as at  # noqa: E402
import agent_turns_codex as codex  # noqa: E402
from agent_turn_contract import check_adapter  # noqa: E402

AGENT, PLANTED = "desk/t0", "invented-planted-value"
SUBAGENT = {"subagent": {"thread_spawn": {"parent_thread_id": "s-0"}}}
TAGGED, INSTRUCTIONS, ROTATION = "<environment_context>x", "# Instructions", "/kickoff rotatie r-1"


def event(kind, turn="t-1", **payload):
    return {"type": "event_msg", "payload": {"type": kind, "turn_id": turn, **payload}}


def start(turn="t-1", trigger="user"):
    return event("task_started", turn, turn_attribution={"turn_trigger": trigger})


def message(role, *parts, metadata=None, **payload):
    return {"type": "response_item", "metadata": metadata or {},
            "payload": {"type": "message", "role": role, "content": list(parts), **payload}}


def user(text="a question", metadata=None, **payload):
    given = {"user_input_order": 1} if metadata is None else metadata
    return message("user", {"type": "input_text", "text": text}, metadata=given, **payload)


def said(*texts):
    return message("assistant", *({"type": "output_text", "text": text} for text in texts))


IMAGE = {"type": "input_image", "image_url": "data:"}
END, ABORTED = event("task_complete", last_agent_message=PLANTED), event("turn_aborted", reason="interrupted")


def put(folder, lines, name="s-1", source="cli", meta=None, base=".codex"):
    file = folder / base / "sessions" / "2026" / "12" / "25" / f"rollout-{name}.jsonl"
    file.parent.mkdir(parents=True, exist_ok=True)
    payload = {"id": name, "session_id": name, "cwd": "/work/desk", "source": source, **(meta or {})}
    stamped = []
    for n, line in enumerate([{"type": "session_meta", "payload": payload}, *lines], 1):
        line = {"timestamp": f"2026-12-25T08:{n // 60:02d}:{n % 60:02d}.000Z", "ordinal": n, **line}
        if line["type"] == "response_item":
            line["payload"] = {"id": f"{name}-{n}", **line["payload"]}
        stamped.append(json.dumps(line) + "\n")
    file.write_text("".join(stamped))
    return file


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = Path(os.path.realpath(tmp_path))
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("VNX_ACCOUNT_DIRS", "[]")
    monkeypatch.setenv("VNX_OVERRIDE_MSG_ROLES_FILE", str(root / "roles.json"))
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "VNX_GLOBAL_CONFIG_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(at, "turns_dir", lambda: root / "turns")
    role = {"role": AGENT, "dir": "/work/desk", "accounts": ["vnx"], "max_class": "own"}
    (root / "roles.json").write_text(json.dumps({"version": 1, "routes": [], "roles": [role]}))
    return root


def read(home, *lines, **kw):
    file = put(home, lines, **kw)  # not through discover: that leaves out a worker
    return codex.read_turns(at.Session("codex", "s-1", file, codex.session_folder(file), "unknown"), None)


def test_the_contract(home, monkeypatch):
    monkeypatch.setattr(codex, "LEAVE_OUT_WORKERS", False)

    def write_session(folder):
        put(folder, [start(trigger="exec"), user("review this"), said("fine"), END], "gate", source="exec")
        return put(folder, [
            start(), message("developer", {"type": "input_text", "text": "rules"}), user(TAGGED, {}), user(),
            said("half"), {"type": "response_item", "payload": {"type": "function_call"}}, said("the whole", "answer"),
            END, start("t-2"), user(ROTATION), said("ok"), event("task_complete", "t-2"),
            start("t-3", "queue"), user("one more"), said("first line\nsecond line"), event("token_count", None),
            event("task_complete", "t-3")])

    check_adapter(codex, write_session, home)


@pytest.mark.parametrize("line, source, trigger, origin", [
    (user(), "cli", "user", "typed"), (user(), "vscode", "queue", "typed"),
    (message("user", IMAGE, metadata={"user_input_order": 0}), "cli", "user", "typed"),
    (user(), "exec", "user", "worker"), (user(), SUBAGENT, "user", "worker"), (user(), "cli", "exec", "worker"),
    (user(ROTATION), "cli", "user", "automatic"),
    (user(metadata={}), "cli", "user", None), (user(metadata={"user_input_order": None}), "cli", "user", None),
    (user(metadata=["user_input_order"]), "cli", "user", None), (user(metadata={}), "exec", "exec", None),
    *((user(text), "cli", "user", "unknown") for text in (TAGGED, INSTRUCTIONS, "\n <b>", "#")),
    *((user(text), source, "user", "worker") for text in (TAGGED, INSTRUCTIONS) for source in ("exec", SUBAGENT)),
    *((user(text, {}), source, "user", None)
      for text in (TAGGED, INSTRUCTIONS) for source in ("cli", "exec", SUBAGENT)),
    (user(TAGGED), "vscode", "queue", "unknown"), (user(TAGGED), "cli", "exec", "worker"),
    (user(TAGGED), None, "user", "unknown"),
    (message("developer", {"type": "input_text", "text": "x"}, metadata={"user_input_order": 1}), "cli", "user", None),
    (user(), "new", "user", "unknown"), (user(), None, "user", "unknown"), (user(), {}, "user", "unknown"),
    (user(), ["cli"], "user", "unknown"), (user(), "cli", "new", "unknown"), (user(), "cli", None, "unknown"),
    (user(), "cli", ["user"], "unknown"), (user(None), "cli", "user", "unknown"), (user(" "), "cli", "user", "unknown"),
    (message("user", metadata={"user_input_order": 1}), "cli", "user", "unknown"),
    (message("user", {"type": ["new"]}, metadata={"user_input_order": 1}), "cli", "user", "unknown")])
def test_the_origin_of_a_line(home, line, source, trigger, origin):
    turns = read(home, start(trigger=trigger), line, said("x"), END, source=source).turns
    assert [turn.origin for turn in turns] == ([origin] if origin else [])


def test_a_turn_points_to_its_question_and_its_last_answer(home):
    one, two, late = read(home, start(), user(), said("early"), user("and this"), said("last"), said(" "),
                          user("too late"), END).turns
    assert (one.question_id, one.asked_at, one.question_ref.line) == ("s-1-3", "2026-12-25T08:00:03.000Z", 3)
    assert (one.state, one.answered_at, one.answer_ref.line) == ("answered", "2026-12-25T08:00:06.000Z", 6)
    assert two.answer_ref == one.answer_ref and (one.harness, one.account, one.agent) == ("codex", "unknown", AGENT)
    assert (late.state, late.answered_at, late.answer_ref) == ("unknown", None, None)  # nobody answered that one


@pytest.mark.parametrize("lines", [
    [start(), user(), ABORTED], [start(), user(), said("so far"), ABORTED], [start(), user(), END],
    [start(), user(), said(), said("\n"), END], [start(), said("before it"), user(), END],
    [user(), said("outside a turn"), END, start("t-2")], [start(), user(), said("x"), start("t-2")]])
def test_a_turn_that_ended_without_an_answer_is_unknown(home, lines):
    batch = read(home, *lines)
    assert [(t.state, t.answer_ref, t.answered_at) for t in batch.turns] == [("unknown", None, None)]
    assert batch.position.line == 1 + len(lines) - (lines[-1]["payload"]["type"] == "task_started")


def test_a_turn_without_its_end_stays_open_and_the_next_read_finishes_it(home):
    done, still = [start(), user(), said("x"), END], [start("t-2"), user("more"), said("so far")]
    first = read(home, *done, *still, END)  # the end of another turn is not the end of this one
    assert [turn.state for turn in first.turns] == ["answered", "unknown"] and first.position.line == 5
    put(home, [*done, *still, END, said("all"), event("task_complete", "t-2")])
    (session,) = codex.discover()
    (turn,) = codex.read_turns(session, first.position).turns
    assert (turn.key, turn.origin, turn.state) == (first.turns[1].key, "typed", "answered")
    assert turn.answer_ref.line == 10
    put(home, [start("t-9")])  # a file that became shorter is read again from its start
    assert codex.read_turns(session, first.position).position.line == 1


@pytest.mark.parametrize("lines", [
    [start(), user(id=None), said("x"), END], [start(), user(id=""), END], [start(), user(id=7), END],
    [start(None), user(), END], [start(), user(), event("task_complete", None)], [event("turn_aborted", 7)]])
def test_a_line_without_its_id_is_format_unknown(home, lines):
    with pytest.raises(at.NotRead, match="format_unknown"):
        read(home, *lines)


@pytest.mark.parametrize("bad", ["{", "[]", "[" * 100000])
def test_a_line_that_is_no_json_object_is_format_unknown(home, bad):
    file = put(home, [start(), user(), said("x"), END])
    file.write_text(file.read_text() + bad + "\n")
    (session,) = codex.discover()
    with pytest.raises(at.NotRead, match="format_unknown"):
        codex.read_turns(session, None)


@pytest.mark.parametrize("first", ["{\n", '{"type": "event_msg", "payload": {"id": "s-1"}}\n',
                                   '{"type": "session_meta", "payload": null}\n',
                                   '{"type": "session_meta", "payload": {"cwd": "/work/desk"}}\n'])
def test_a_file_without_session_meta_is_no_session(home, first):
    file = put(home, [])
    file.write_text(first)
    assert list(codex.discover()) == [] and codex.session_folder(file) is None
    with pytest.raises(at.NotRead, match="format_unknown"):
        codex.read_turns(at.Session("codex", "s-1", file, Path("/work/desk"), "unknown"), None)


def test_a_first_line_that_is_not_whole_yet_waits(home):
    file = put(home, [])
    whole = file.read_text()
    for text in ("", whole[:-1]):
        file.write_text(text)
        assert list(codex.discover()) == [] and codex.session_folder(file) is None
        session = at.Session("codex", "s-1", file, Path("/work/desk"), "unknown")
        assert codex.read_turns(session, None) == at.Batch((), at.Position())


def test_the_folder_of_a_session(home):
    assert codex.session_folder(put(home, [])) == Path("/work/desk")
    with pytest.raises(at.NotRead, match="file_gone"):
        codex.session_folder(home / "absent.jsonl")
    for cwd in ("work/desk", None, 7):
        assert codex.session_folder(put(home, [], meta={"cwd": cwd})) is None
        with pytest.raises(at.NotRead, match="format_unknown"):  # a session without a folder is shown as not read
            codex.read_turns(next(codex.discover()), None)


def test_discover_gives_recent_files_of_the_codex_home(home, monkeypatch):
    assert list(codex.discover()) == []  # no Codex on this machine
    file = put(home, [])
    os.utime(put(home, [], "old"), (0, 0))
    file.with_name("other.jsonl").write_text(file.read_text())
    file.with_name("rollout-again.jsonl").symlink_to(file)
    file.with_name("rollout-gone.jsonl").symlink_to(home / "gone")
    assert list(codex.discover()) == [at.Session("codex", "s-1", file, Path("/work/desk"), "unknown")]
    assert codex.liveness() == {"s-1": "unknown"}
    put(home, [], "elsewhere", base="other")
    for value in (str(home / "other"), "~/other"):
        monkeypatch.setenv("CODEX_HOME", value)
        assert [session.session_id for session in codex.discover()] == ["elsewhere"]


@pytest.mark.parametrize("leave_out, found", [(None, {"typed", "new", "none", "list", "other"}), (False, {
    "typed", "new", "none", "list", "other", "gate", "builder"})])
def test_discover_leaves_out_workers_and_only_those(home, monkeypatch, leave_out, found):
    if leave_out is not None:  # None: the switch as it ships
        monkeypatch.setattr(codex, "LEAVE_OUT_WORKERS", leave_out)
    for name, source in (("typed", "cli"), ("gate", "exec"), ("builder", SUBAGENT), ("new", "executor"), ("none", None),
                         ("list", ["exec", "subagent"]), ("other", {"new": "subagent"})):
        put(home, [], name, source=source)
    assert {session.session_id for session in codex.discover()} == found == set(codex.liveness())


def test_discover_reads_the_first_line_once(home, monkeypatch):
    file, reads, read_lines = put(home, []), [], at.read_lines
    monkeypatch.setattr(at, "read_lines", lambda path, position: reads.append(path) or read_lines(path, position))
    assert [session.cwd for session in codex.discover()] == [Path("/work/desk")] and reads == [file]


def test_a_folder_or_file_that_cannot_be_read_raises_after_the_others(home, monkeypatch):
    day = put(home, [], "a").parent
    closed, real = day.parent / "24", os.scandir
    closed.mkdir()

    def scandir(path):
        if Path(path) == closed:
            raise PermissionError("closed")
        return real(path)
    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scandir)
        found = codex.discover()
        assert next(found).session_id == "a"
        with pytest.raises(PermissionError):
            next(found)
    put(home, [], "b")
    read_lines = at.read_lines

    def unreadable(file, position):
        if file.name == "rollout-a.jsonl":
            raise at.NotRead("file_unreadable")
        return read_lines(file, position)
    monkeypatch.setattr(at, "read_lines", unreadable)
    found = codex.discover()
    assert next(found).session_id == "b"
    with pytest.raises(at.NotRead, match="file_unreadable"):
        next(found)


def test_no_text_reaches_the_ledger_or_the_output(home, capsys):
    file = put(home, [start(), user(f"q {PLANTED}"), said(f"a {PLANTED}"), END, start("t-2"), user(PLANTED)])
    put(home, [start(), user(PLANTED, id=PLANTED + " x"), END], "refused")
    at.turns_dir().mkdir()
    (at.turns_dir() / sweep.SWITCH).touch()
    result = sweep.run(at.turns_dir(), now=datetime(2026, 12, 25, 9, tzinfo=timezone.utc))
    assert result == {"turns": 2, "not_read": 1, "busy": False, "enabled": True}
    session = next(s for s in codex.discover() if s.session_id == "s-1")
    ledger = (at.turns_dir() / at.LEDGER).read_text()
    assert PLANTED in file.read_text() and str(file) in ledger and '"format_unknown"' in ledger
    assert PLANTED not in ledger + repr(codex.read_turns(session, None)) + "".join(capsys.readouterr())


@pytest.mark.parametrize("line, text", [
    (user("one"), "one"), (said("one", "two"), "one\ntwo"), (said(), None), (said(" "), None), (END, None),
    (message("user", {"type": "input_text", "text": "see"}, IMAGE), "see"), (message("user", IMAGE), None),
    (message("developer", {"type": "input_text", "text": "x"}), None), (user(7), None), (["x"], None),
    (message("assistant", {"type": "input_text", "text": "x"}), None),
    ({"type": "response_item", "payload": None}, None)])
def test_the_text_of_a_raw_line(line, text):
    assert codex.line_text(json.dumps(line).encode()) == text
    assert codex.line_text(json.dumps(line).encode()[:-1]) is None
    assert codex.line_text(b"\xff") is None
