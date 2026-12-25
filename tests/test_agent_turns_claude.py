"""ADR-121 part 2: the Claude Code adapter on invented sessions with the measured shapes. Invented content only."""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import agent_turns as at  # noqa: E402
import agent_turns_claude as claude  # noqa: E402
from agent_turn_contract import check_adapter  # noqa: E402

HUMAN, PEER, NOTICE = ({"origin": {"kind": k}} for k in ("human", "peer", "task-notification"))
TYPED = {**HUMAN, "promptSource": "typed"}
AGENT, OPENING, PLANTED = "desk/t0", "[invented timer]", "invented-peer-value"
ROTATION = "<command-message>kickoff</command-message>\n<command-name>/kickoff</command-name>\n<command-args>{}</command-args>"
START = "Fri Dec 25 08:00:00 2026"
END = {"type": "system", "subtype": "turn_duration"}
HEAD = [{"type": "mode"}, {"type": "session-owner", "accountUuid": "u-1"}, {"type": "system", "cwd": "/work/desk"}]


def user(content="a question", **marks):
    return {"type": "user", "message": {"role": "user", "content": content}, **marks}


def said(*texts, **block):
    blocks = [{"type": "text", "text": text} for text in texts] + ([block] if block else [])
    return {"type": "assistant", "message": {"role": "assistant", "content": blocks}}


def absorbed(kind="human", prompt="one more thing"):
    return {"type": "attachment", "attachment": {
        "type": "queued_command", "commandMode": "prompt", "origin": {"kind": kind}, "prompt": prompt}}


CHOICE = said(type="tool_use", name="AskUserQuestion", id="t-1")
RESULT = user([{"type": "tool_result", "tool_use_id": "t-1", "content": "x"}])


def put(folder, lines, name="s-1", head=HEAD, slug="-work-desk"):
    file = folder / ".claude" / "projects" / slug / f"{name}.jsonl"
    file.parent.mkdir(parents=True, exist_ok=True)
    stamped = [{"uuid": f"{name}-{n}", "timestamp": f"2026-12-25T08:{n // 60:02d}:{n % 60:02d}.000Z", **line}
               for n, line in enumerate([*head, *lines], 1)]
    file.write_text("".join(json.dumps(line) + "\n" for line in stamped))
    return file


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = Path(os.path.realpath(tmp_path))
    for name, value in (("HOME", root), ("VNX_ACCOUNT_DIRS", "[]"), ("VNX_OVERRIDE_MSG_ROLES_FILE", root / "roles.json")):
        monkeypatch.setenv(name, str(value))
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "VNX_GLOBAL_CONFIG_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(at, "turns_dir", lambda: root / "turns")
    role = {"role": AGENT, "dir": "/work/desk", "accounts": ["vnx"], "max_class": "own"}
    (root / "roles.json").write_text(json.dumps({"version": 1, "routes": [], "roles": [role]}))
    (root / ".claude.json").write_text('{"oauthAccount": {"accountUuid": "u-1"}}')
    return root


def openings(home, text=json.dumps([OPENING])):
    at.turns_dir().mkdir(parents=True, exist_ok=True)
    (at.turns_dir() / claude.OPENINGS_FILE).write_text(text)


def process(home, status="idle", pid=4242, session="s-1", started=START):
    folder = home / ".claude" / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{pid}.json").write_text(json.dumps(
        {"pid": pid, "procStart": started, "sessionId": session, "status": status, "peerToken": PLANTED}))


def read(home, *lines, **kw):
    put(home, lines, **kw)
    (session,) = claude.discover()
    return claude.read_turns(session, None).turns


def test_the_contract(home, monkeypatch):
    monkeypatch.setattr(claude, "LEAVE_OUT_WORKERS", False)
    openings(home)

    def write_session(folder):
        put(folder, [user("review this", promptSource="sdk", entrypoint="sdk-cli"), said("fine"), END], "gate",
            slug="-x-vnx-data-worktrees-dlv-1")
        return put(folder, [
            user("caveat", isMeta=True), user(**TYPED), said("half"), RESULT, said("the whole", "answer"), END,
            user("from another session", isMeta=True, **PEER), said("ok"), END,
            user("done", promptSource="system", **NOTICE), said("ok"), END,
            user("time", isMeta=True, turnOrigin="scheduled"), said("ok"), END, user("so far", isCompactSummary=True),
            user(ROTATION.format("rotatie r-1"), **HUMAN), said("ok"), END,
            user(f"{OPENING} wake up", **TYPED), said("ok"), END,
            absorbed(), said("first line\nsecond line"), said(type="tool_use", name="Read", id="t-2"), END])

    check_adapter(claude, write_session, home)


@pytest.mark.parametrize("line, origin", [
    (user(**TYPED), "typed"), (user([{"type": "text", "text": "q"}], **{**TYPED, "promptSource": "queued"}), "typed"),
    (user([{"type": "image"}], **TYPED), "typed"), (user(**HUMAN), "unknown"), (user(promptSource="typed"), "unknown"),
    (user(**{**TYPED, "origin": {"kind": "new"}}), "unknown"), (user(**{**TYPED, "origin": None}), "unknown"),
    (user(None, **TYPED), "unknown"), (user(isMeta=True, **TYPED), "unknown"),
    (user(**{**HUMAN, "promptSource": "system"}), "unknown"), (user(turnOrigin="scheduled", **TYPED), "automatic"),
    (user(ROTATION.format("rotatie r-1"), **HUMAN), "automatic"), (user(ROTATION.format("other"), **TYPED), "unknown"),
    (user("/kickoff rotatie r-1", **TYPED), "automatic"), (user(f"{OPENING} go", **TYPED), "automatic"),
    (user("<bash-input>ls</bash-input>", **TYPED), "unknown"), (user("<system-reminder>x", **TYPED), "automatic"),
    (user(**PEER), "automatic"), (user(**NOTICE), "automatic"), (absorbed(), "typed"), (absorbed("peer"), "automatic"),
    (absorbed("task-notification"), "automatic"), (absorbed(prompt=None), "unknown"), (absorbed("new"), "unknown"),
    (user(promptSource="sdk", entrypoint="sdk-cli"), "worker"), (user(isMeta=True), None), (RESULT, None),
    (user(isCompactSummary=True, **TYPED), None), (user("<local-command-stdout>x", **HUMAN), None),
    (user(isSidechain=True, **TYPED), None), ({"type": "attachment", "attachment": {"type": "file"}}, None)])
def test_the_origin_of_a_line(home, line, origin):
    openings(home)
    assert [turn.origin for turn in read(home, line, said("x"), END)] == ([origin] if origin else [])


@pytest.mark.parametrize("text", ["{", '{"a": 1}', '["abc"]', '[4444]', '["%s"]' % ("x" * 81), json.dumps(["abcd"] * 51)])
def test_a_damaged_list_of_openings_proves_nothing_typed_and_warns_without_its_content(home, capsys, monkeypatch, text):
    monkeypatch.setattr(claude, "_WARNED", set())
    openings(home, text)
    assert [t.origin for t in read(home, user(**TYPED), said("x"), END, absorbed(), said("x"), END)] == ["unknown"] * 2
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and claude.OPENINGS_FILE in err and text not in err


def test_a_question_from_the_queue_leaves_the_answer_it_did_not_see_unread(home, tmp_path):
    eight = int(datetime(2026, 12, 25, 8, tzinfo=timezone.utc).timestamp()) * 1000
    queued = {**HUMAN, "promptSource": "queued"}  # the first answer stands on line 5, so at second 5
    for second, is_read in ((4, False), (5, True)):
        asked = user(sentAtMs=eight + second * 1000 + 250, **queued)
        first, later = read(home, user(**TYPED), said("answer"), END, asked, said("x"), END)
        assert later.asked_at == f"2026-12-25T08:00:0{second}.250Z" and later.origin == "typed"
        with at.writer(tmp_path / f"ledger-{second}", wait_s=0) as held:
            held.batch(next(claude.discover()), at.Batch((first, later), at.Position()), now=datetime.now(timezone.utc))
            assert at.is_read(held.fold(), first) is is_read
    with pytest.raises(at.NotRead, match="format_unknown"):
        read(home, user(sentAtMs="soon", **queued))


def test_questions_of_one_turn_share_the_last_text_and_a_turn_without_text_has_no_answer(home):
    one, two, three, four = read(
        home, user(**TYPED), said("early"), absorbed(), said("last"), {**said("aside"), "isSidechain": True}, END,
        user(**TYPED), said(" "), END, user(**TYPED), said("part"), user("[Request interrupted by user]"))
    assert (one.question_ref.line, two.question_id, one.answer_ref) == (4, "s-1-6", two.answer_ref)
    assert (one.answer_ref.line, one.answered_at, one.state) == (7, "2026-12-25T08:00:07.000Z", "answered")
    assert (three.state, three.answer_ref, three.answered_at) == ("unknown", None, None)
    assert (four.state, four.answer_ref.line) == ("answered", 14)
    assert (one.account, one.agent, one.harness) == ("vnx", AGENT, "claude_code")


@pytest.mark.parametrize("probe, status, lines, state", [
    (("alive", START), "busy", [], "busy"), (("alive", START), "waiting", [], "waiting_for_operator"),
    (("dead", None), "waiting", [], "unknown"), (("alive", "Fri Dec 25 09:30:00 2026"), "waiting", [], "unknown"),
    (("unknown", None), "busy", [], "unknown"), (("dead", None), "idle", [CHOICE], "waiting_for_operator"),
    (("alive", START), "busy", [CHOICE, RESULT], "busy")])
def test_the_state_of_a_turn_without_its_end(home, monkeypatch, probe, status, lines, state):
    monkeypatch.setattr(claude, "probe_process_started_at", lambda pid: probe)
    process(home, status)
    (turn,) = read(home, user(**TYPED), said("so far"), *lines)
    assert (turn.state, turn.answer_ref, turn.answered_at) == (state, None, None)


def test_liveness_needs_the_same_start_and_takes_four_fields(home, monkeypatch, capsys):
    utc = time.asctime(time.gmtime(time.mktime(time.strptime(START))))
    answers = {3: ("dead", None), 5: ("unknown", None), 6: ("dead", None)}
    monkeypatch.setattr(claude, "probe_process_started_at", lambda pid: answers.get(pid, ("alive", START)))
    for pid, (session, started) in enumerate([("same", START), ("utc", utc), ("gone", START), (
            "reused", "Thu Dec 24 01:02:03 2026"), ("unmeasured", START), ("resumed", START), ("resumed", START)], 1):
        process(home, pid=pid, session=session, started=started)
    folder = home / ".claude" / "sessions"
    (folder / "8.json").write_text("{" + PLANTED)
    (folder / "9.json").write_text(json.dumps({"pid": None, "sessionId": "no-pid", "procStart": START}))
    (folder / "10.json").symlink_to(folder / "1.key")
    (folder / "1.key").mkdir()  # opening it would raise
    assert claude.liveness() == {"same": "alive", "utc": "alive", "gone": "dead", "reused": "unknown",
                                 "unmeasured": "unknown", "resumed": "alive", "no-pid": "unknown"}
    assert PLANTED not in repr(claude._processes()) + "".join(capsys.readouterr())


def test_discover_gives_recent_files_once_and_no_worker(home, monkeypatch):
    monkeypatch.setenv("VNX_ACCOUNT_DIRS", json.dumps([{"map": "~/second", "slot": "sm"}]))
    recent, old = put(home, [], "recent"), put(home, [], "old")
    put(home, [], "builder", slug="-x-vnx-data-worktrees-dlv-1")
    os.utime(old, (0, 0))
    (home / "second").mkdir()
    (home / "second" / "projects").symlink_to(home / ".claude" / "projects")
    (recent.parent / "sub").mkdir()
    (recent.parent / "sub" / "deeper.jsonl").write_text("{}\n")
    assert [(s.session_id, s.file, s.cwd, s.account) for s in claude.discover()] == [
        ("recent", recent, Path("/work/desk"), "vnx")]


def test_the_owner_is_found_at_the_end_and_a_folder_that_cannot_be_listed_raises_after_the_rest(home):
    put(home, [{"type": "mode"}] * 60 + [HEAD[1]], head=HEAD[2:])
    (home / ".claude" / "projects" / "-a-loop").symlink_to("-a-loop")
    found = claude.discover()
    assert next(found).account == "vnx"
    with pytest.raises(OSError):
        next(found)


def test_a_file_the_adapter_does_not_understand_is_format_unknown(home):
    file = put(home, [user(**TYPED), said("x"), END])
    file.write_text(file.read_text().replace('{"uuid": "s-1-5"', '{"uuid": s-1-5"'))
    late = put(home, [{"type": "mode"}] * 50 + [{"type": "mode", "cwd": "/work"}], "s-2", head=[])
    sessions = list(claude.discover())
    assert [s.file for s in sessions] == [file, late] and sessions[1].cwd is None
    for session in sessions:
        with pytest.raises(at.NotRead, match="format_unknown"):
            claude.read_turns(session, None)


@pytest.mark.parametrize("line, text", [
    (user("typed text"), "typed text"), (user([{"type": "text", "text": "in a block"}]), "in a block"),
    (absorbed(prompt="queued text"), "queued text"), (said("one", "two"), "one\ntwo"),
    (said("said", type="tool_use", name="x", text="not this"), "said"), (CHOICE, None), (RESULT, None), (END, None),
    (user("  "), None), ({"type": "mode"}, None)])
def test_line_text(line, text):
    assert claude.line_text(json.dumps(line).encode()) == text


def test_line_text_of_no_json_and_the_folder_of_a_session(tmp_path):
    assert claude.line_text(b"{half") is None is claude.line_text(b"[1]")
    assert claude.session_folder(put(tmp_path, [])) == Path("/work/desk")
    assert claude.session_folder(put(tmp_path, [], name="s-2", head=[])) is None
    assert claude.session_folder(tmp_path / "absent.jsonl") is None
