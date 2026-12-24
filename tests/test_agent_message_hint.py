import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))
import agent_message_hint, agent_message_roles, agent_messages  # noqa: E401, E402
from test_agent_messages import listener, put  # noqa: E402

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
    put(tmp_path / "ledger", listener(me, "s1", 1))
    line = agent_messages.read_fold(tmp_path / "ledger").listeners[me]
    return agent_message_hint.start_text(line, agent_message_roles.load_roles(), cross)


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
