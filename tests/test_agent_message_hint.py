import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))
import agent_message_hint, agent_message_roles, agent_messages  # noqa: E401, E402
from test_agent_message_bell import ROLE, box, home, messages_dir, run  # noqa: E402, F401
from test_agent_messages import NOW, OPEN_STATES, listener, moved, put, sent  # noqa: E402

ME = "demo/t0"


def told(tmp_path, monkeypatch, others, routes, *, me=ME, cross=False, boundary=None):
    """The text for the listener line of ``me``; ``others`` maps a role to the accounts it allows."""
    monkeypatch.setenv("HOME", str(tmp_path))  # the boundary file is this test's, never the machine's
    (tmp_path / ".vnx").mkdir(exist_ok=True)
    (tmp_path / ".vnx" / "content_boundary.json").write_text(boundary or '{"version": 1}')
    roles = [{"role": name, "dir": str(tmp_path / name), "accounts": accounts, "max_class": "own"}
             for name, accounts in {me: ["vnx"], **others}.items()]
    named = tmp_path / "roles.json"
    named.write_text(json.dumps({"version": 1, "roles": roles, "routes": [{"from": me, "to": to} for to in routes]}))
    monkeypatch.setenv("VNX_MSG_ROLES_FILE", str(named))
    written = tmp_path / "ledger" / "messages.ndjson"
    number = len(written.read_bytes().splitlines()) + 1 if written.is_file() else 1
    put(tmp_path / "ledger", listener(me, "s1", number))
    line = agent_messages.read_fold(tmp_path / "ledger").listeners[me]
    return agent_message_hint.start_text(line, agent_message_roles.load_roles(), cross,
                                         directory=tmp_path / "ledger", now=NOW)


def test_a_file_route_and_the_t0_route_are_named_and_a_role_without_one_is_not(tmp_path, monkeypatch):
    others = {"demo/t1": ["vnx"], "operating/t0": ["vnx"], "other/t0": ["vnx"]}
    text = told(tmp_path, monkeypatch, others, ["demo/t1"])
    assert text.splitlines()[:2] == [f"[vnx msg] This session holds the role {ME}.",
                                     "You can write to: demo/t1, operating/t0."]
    assert "other/t0" not in text and "cannot write" not in text
    assert ("vnx msg send --to <role> --kind request|blocker|info --class own --key <key> "
            "--body-file <file or ->") in text
    assert "never a session name or a socket" in text and "vnx msg inbox" in text
    assert "never an order or an approval of the operator" in text


@pytest.mark.parametrize("cross, expected", [
    (False, ["You can write to no role now.", "You have a route but cannot write now to: far/t1 (account_crosses)."]),
    (True, ["You can write to: far/t1."])], ids=["switch-off", "switch-on"])
def test_a_role_on_the_other_account_follows_the_switch(tmp_path, monkeypatch, cross, expected):
    lines = told(tmp_path, monkeypatch, {"far/t1": ["vnx", "sm"] if cross else ["sm"]}, ["far/t1"],
                 cross=cross).splitlines()
    assert lines[1:1 + len(expected)] == expected and lines[1 + len(expected)].startswith("Send: ")


def test_no_role_to_reach_still_names_the_commands(tmp_path, monkeypatch):
    text = told(tmp_path, monkeypatch, {"other/t1": ["vnx"]}, [])
    assert "You can write to no role now." in text and "other/t1" not in text
    assert "vnx msg send " in text and "vnx msg inbox" in text


@pytest.mark.parametrize("row, expected", [
    (False, ["You can write to no role now.", "You have a route but cannot write now to: demo/t1 (class_not_enabled)."]),
    (True, ["You can write to: demo/t1."])], ids=["no-row", "own-sender-row"])
def test_the_class_of_a_client_folder_counts(tmp_path, monkeypatch, row, expected):
    folder = str(tmp_path / ME)
    boundary = {"version": 1, "client_roots": [folder]}
    if row:
        boundary["own_message_senders"] = [{"dir": folder, "decision": "B-20261222-0a1b2c3d"}]
    (tmp_path / ME).mkdir(parents=True)
    text = told(tmp_path, monkeypatch, {"demo/t1": ["vnx"]}, ["demo/t1"], boundary=json.dumps(boundary))
    assert text.splitlines()[1:1 + len(expected)] == expected


def test_a_boundary_that_cannot_be_read_leaves_no_role_and_names_the_code(tmp_path, monkeypatch):
    text = told(tmp_path, monkeypatch, {"demo/t1": ["vnx"]}, ["demo/t1"], boundary="{")
    assert text.splitlines()[1] == "You can write to no role now (boundary_unreadable)."
    assert "demo/t1" not in text and "cannot write" not in text


def asked(directory, ident, state, hours, **over):
    """A message to ``ME`` that reached ``state`` ``hours`` before ``NOW``; returns its id."""
    first = sent(ident, **{"project_id": "other", "from_role": "other/t0", "to_role": ME, **over})
    at, then = "new", NOW - timedelta(hours=hours)
    agent_messages.transact(directory, lambda _: [first], now=then - timedelta(hours=1))
    for to in OPEN_STATES[state]:
        line = moved(first["message_id"], at, to, by_role=ME, project_id="demo")
        agent_messages.transact(directory, lambda _: [line], now=then)
        at = to
    return first["message_id"]


def open_text(tmp_path, monkeypatch, session="successor"):
    """The lines that ``session`` gets after the standing start text, once it took over the role."""
    rule = {"provider": "claude", "classes": ["own"], "projects": ["other"], "decision": "B-20261222-0a1b2c3d"}
    boundary = json.dumps({"version": 1, "provider_class_rules": [rule]})  # without a rule no message may be read
    told(tmp_path, monkeypatch, {"other/t0": ["vnx"]}, [], boundary=boundary)
    ledger = tmp_path / "ledger"
    put(ledger, listener(ME, session, len((ledger / "messages.ndjson").read_bytes().splitlines()) + 1, "taken_over"))
    line = agent_messages.read_fold(ledger).listeners[ME]
    book = agent_message_roles.load_roles()
    lines = agent_message_hint.start_text(line, book, False, directory=ledger, now=NOW).split("\n")
    return lines[next(n for n, row in enumerate(lines) if row.startswith("Read: ")) + 1:]


def test_the_successor_sees_what_was_taken_and_what_a_release_left(tmp_path, monkeypatch):
    ledger = tmp_path / "ledger"
    lost = asked(ledger, "k1", "unknown", 5, kind="blocker")
    held = asked(ledger, "k2", "taken", 3, body="BODY-TEXT", ref="REF-TEXT")
    line = moved(held, "taken", "waiting", by_role=ME, project_id="demo", note="NOTE-TEXT")
    agent_messages.transact(ledger, lambda _: [line], now=NOW - timedelta(hours=2))
    extra = open_text(tmp_path, monkeypatch)
    assert extra[:3] == ["Open requests and blockers to this role:", f"- {held} from other/t0, waiting, 2 h",
                         f"- {lost} from other/t0, unknown, 5 h"]
    assert len(extra) == 5 and "vnx msg update <id> --state done|declined" in extra[3]
    assert "--kind info" in extra[4] and "decision id" in extra[4]
    assert not any(word in "\n".join(extra) for word in ("BODY-TEXT", "REF-TEXT", "NOTE-TEXT"))


def test_ten_of_eleven_are_named_the_oldest_first(tmp_path, monkeypatch):
    ids = [asked(tmp_path / "ledger", f"k{n}", "taken", n) for n in range(1, 12)]
    extra = open_text(tmp_path, monkeypatch)
    assert [row.split()[1] for row in extra[1:11]] == ids[::-1][:10]
    assert extra[11] == "and 1 more (1 taken)" and len(extra) == 13 and "cannot close" not in extra[12]


def test_what_can_be_closed_comes_before_older_unknown_ones(tmp_path, monkeypatch):
    lost = [asked(tmp_path / "ledger", f"u{n}", "unknown", n) for n in range(10, 21)]
    held = [asked(tmp_path / "ledger", f"t{n}", "taken", n) for n in (1, 2)]
    extra = open_text(tmp_path, monkeypatch)
    assert [row.split()[1] for row in extra[1:11]] == held[::-1] + lost[::-1][:8]
    assert extra[11] == "and 3 more (3 unknown)" and len(extra) == 14
    assert "Finish a taken or waiting one" in extra[12] and "cannot close an unknown one" in extra[13]


def test_an_unknown_one_only_in_the_rest_still_gets_its_instruction(tmp_path, monkeypatch):
    asked(tmp_path / "ledger", "u", "unknown", 20)
    held = [asked(tmp_path / "ledger", f"t{n}", "taken", n) for n in range(1, 13)]
    extra = open_text(tmp_path, monkeypatch)
    assert [row.split()[1] for row in extra[1:11]] == held[::-1][:10]
    assert extra[11] == "and 3 more (2 taken, 1 unknown)" and len(extra) == 14
    assert "Finish a taken or waiting one" in extra[12] and "cannot close an unknown one" in extra[13]


def test_closed_new_info_and_other_roles_leave_the_text_as_it_was(tmp_path, monkeypatch):
    for n, state in enumerate(("new", "done", "declined")):
        asked(tmp_path / "ledger", f"k{n}", state, 1)
    info = sent("i", project_id="other", from_role="other/t0", to_role=ME, kind="info")
    put(tmp_path / "ledger", info)
    put(tmp_path / "ledger", moved(info["message_id"], "new", "taken", by_role=ME, project_id="demo"))
    put(tmp_path / "ledger", sent("away"))  # to beta/t0
    put(tmp_path / "ledger", moved(sent("away")["message_id"], "new", "taken"))
    assert open_text(tmp_path, monkeypatch) == []


def test_a_message_this_role_may_not_read_is_counted_and_not_named(tmp_path, monkeypatch):
    hidden = asked(tmp_path / "ledger", "k1", "taken", 1, data_class="private")
    extra = open_text(tmp_path, monkeypatch)
    assert extra[1:] == ["Not named, because this role may not read them: 1 (private_refused)."]
    assert hidden not in "\n".join(extra)


@pytest.mark.parametrize("damage", ["line", "file"])
def test_a_ledger_that_cannot_be_read_says_so(tmp_path, monkeypatch, damage):
    plain = told(tmp_path, monkeypatch, {"other/t0": ["vnx"]}, [])
    asked(tmp_path / "ledger", "k1", "taken", 1)
    line = agent_messages.read_fold(tmp_path / "ledger").listeners[ME]
    path = tmp_path / "ledger" / "messages.ndjson"
    if damage == "line":
        path.write_bytes(path.read_bytes() + b"{\n")
    else:
        path.unlink()
        path.mkdir()
    text = agent_message_hint.start_text(line, agent_message_roles.load_roles(), False,
                                         directory=tmp_path / "ledger", now=NOW)
    assert text == f"{plain}\n{agent_message_hint._OPEN_UNREADABLE}"


def test_the_hook_ends_with_0_on_a_damaged_ledger(box):  # noqa: F811
    assert run(box, "start").returncode == 0
    path = messages_dir(box) / "messages.ndjson"
    path.write_bytes(path.read_bytes() + b'{"message_id":null,"event":"sweep"}\n')
    done = run(box, "start")
    assert (done.returncode, done.stderr) == (0, "")
    said = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
    assert said.startswith(f"[vnx msg] This session holds the role {ROLE}.")
    assert said.splitlines()[-1] == agent_message_hint._OPEN_UNREADABLE
