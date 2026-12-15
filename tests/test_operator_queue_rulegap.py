"""ADR-107: a rulegap point reads back as open, accepted, rejected or expired."""
import pytest

import operator_queue as oq
import operator_queue_ask as qa
from scripts import inbox_cli

PROJECT = "rulegap-project"
REF = "rulegap:backend-developer:NSF:commit_before_audit_event"
OTHER = "rulegap:backend-developer:RACE:pending_ui_state_overwrite"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_AGENT_ID", "t1")
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path))
    return tmp_path, tmp_path / "state"


def ask(env, ref=REF, vraag="Add this rule to the role file?", **kw):
    return qa.ask(PROJECT, bron="besluit", ref=ref, vraag=vraag, sluit_bij="accept, reject or expiry",
                  opened_by="T0", state_dir=env[1], **kw)


def cli_answer(env, pid, quote):
    return inbox_cli.main(["--project-id", PROJECT, "--state-dir", str(env[1]), "--logdir", str(env[0] / "daily-log"),
                           "answer", pid, "--by", "vincent", "--quote", quote])


def settle(env):
    qa.read_asked(PROJECT, data_root=env[0], state_dir=env[1])


def status(env, ref=REF):
    return qa.rulegap_status(PROJECT, ref, state_dir=env[1])


def test_accept_and_reject_read_back(env):
    accept, reject = ask(env)["point_id"], ask(env, OTHER)["point_id"]
    assert status(env) == ("open", None)
    assert cli_answer(env, accept, "accept") == 0
    assert cli_answer(env, reject, "reject") == 0
    settle(env)
    (state, closed_at), (state2, _) = status(env), status(env, OTHER)
    assert (state, state2) == ("accepted", "rejected")
    assert oq.parse_ts(closed_at) is not None


def test_expired_reads_back(env):
    pid = ask(env)["point_id"]
    oq.close_point(PROJECT, pid, uitkomst="vervallen", bewijs="no answer in 30 days", state_dir=env[1])
    state, closed_at = status(env)
    assert state == "expired" and oq.parse_ts(closed_at) is not None


def test_no_point_reads_none(env):
    assert status(env) is None


@pytest.mark.parametrize("quote", ["yes", "Accept", "accept ", "", "reject, but later", None])
def test_other_answer_is_refused(env, quote):
    pid = ask(env)["point_id"]
    with pytest.raises(oq.QueueRefused):
        qa.answer(PROJECT, pid, quote=quote, vastgelegd_door="vincent", state_dir=env[1])
    assert oq.answers(PROJECT, state_dir=env[1]) == []
    assert status(env)[0] == "open"


def test_closed_without_a_valid_answer_fails_closed(env):
    pid = ask(env)["point_id"]
    oq.close_point(PROJECT, pid, uitkomst="beantwoord", bewijs="x", state_dir=env[1])
    with pytest.raises(oq.QueueUnreadable):
        status(env)
    oq.append_line(PROJECT, "answer", {"point_id": ask(env, OTHER)["point_id"], "citaat": "maybe",
                                       "vastgelegd_door": "v"}, state_dir=env[1])
    oq.close_point(PROJECT, oq.point_id(PROJECT, 2, OTHER, 1), uitkomst="beantwoord", bewijs="x", state_dir=env[1])
    with pytest.raises(oq.QueueUnreadable):
        status(env, OTHER)


def test_unreadable_ledger_raises(env):
    ask(env)
    (env[1] / oq.LEDGER_FILENAME).write_text("not json\n")
    with pytest.raises(oq.QueueUnreadable):
        status(env)


@pytest.mark.parametrize("ref", ["rulegap:", "rulegap:r:KC", "rulegap:r:XX:m", "rulegap:r:KC:Mech", "rulegap:r:KC:m:x",
                                 "rulegap:-r:KC:m", "rulegap:r:KC:m\n"])
def test_bad_ref_is_refused(env, ref):
    with pytest.raises(qa.RefRefused):
        ask(env, ref)
    with pytest.raises(qa.RefRefused):
        qa.rulegap_status(PROJECT, ref, state_dir=env[1])


def test_rulegap_opens_only_as_besluit(env):
    with pytest.raises(qa.RefRefused):
        qa.ask(PROJECT, bron="vraag", ref=REF, vraag="q", sluit_bij="s", opened_by="T0", state_dir=env[1])


def test_secret_in_a_rulegap_point_is_refused(env):
    with pytest.raises(oq.QueueRefused, match="secret pattern"):
        ask(env, vraag="Use sk-" + "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6")
    assert not (env[1] / oq.LEDGER_FILENAME).exists()


def test_other_points_read_as_before(env):
    pid = qa.ask(PROJECT, bron="vraag", ref="antwoord", vraag="Which one?", sluit_bij="an answer",
                 opened_by="T0", state_dir=env[1])["point_id"]
    assert cli_answer(env, pid, "the second") == 0
    settle(env)
    point = oq.read_state(PROJECT, state_dir=env[1])["points"][pid]
    assert point["state"] == "beantwoord" and point["bewijs"] is not None
    assert oq.OUTCOMES == ("beantwoord", "vervallen")
