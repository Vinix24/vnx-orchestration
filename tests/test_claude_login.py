"""OI-3664: the door starts no claude builder on a login that has ended. The CLI is a stand-in script."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import claude_login  # noqa: E402
import dispatch_cli  # noqa: E402

from test_dispatch_cli import _clean_snapshot, _make_spec_file  # noqa: E402

_NOW = datetime(2030, 5, 1, 12, 0, tzinfo=timezone.utc)
_PRIVATE = ("someone@example.invalid", "Invented Organisation", "org-invented-id")


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _answer(logged_in=True, ends_at=None) -> str:
    return json.dumps({"loggedIn": logged_in, "loginExpiresAt": ends_at, "email": _PRIVATE[0],
                       "orgName": _PRIVATE[1], "orgId": _PRIVATE[2]})


@pytest.fixture
def cli(tmp_path, monkeypatch, real_claude_login):
    """A stand-in ``claude`` first on PATH; it notes its arguments, env, cwd and stdin."""
    bin_dir = tmp_path / "standin"
    bin_dir.mkdir()
    out, seen = tmp_path / "answer.txt", tmp_path / "seen.json"
    folders, log = tmp_path / "folders.json", tmp_path / "calls.ndjson"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    def install(text="", *, code=0, sleep=0, per_folder=None):
        """``per_folder`` answers by CLAUDE_CONFIG_DIR ("" for a call without it)."""
        out.write_text(text, encoding="utf-8")
        folders.write_text(json.dumps(per_folder or {}), encoding="utf-8")
        script = bin_dir / "claude"
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys, time\n"
            "note = {'argv': sys.argv[1:], 'env': dict(os.environ), 'cwd': os.getcwd(), 'stdin': sys.stdin.read()}\n"
            f"json.dump(note, open({str(seen)!r}, 'w'))\n"
            f"open({str(log)!r}, 'a').write(json.dumps(note) + '\\n')\n"
            f"time.sleep({sleep})\n"
            f"per = json.load(open({str(folders)!r}, encoding='utf-8'))\n"
            "asked = os.environ.get('CLAUDE_CONFIG_DIR', '')\n"
            f"sys.stdout.write(per[asked] if asked in per else open({str(out)!r}, encoding='utf-8').read())\n"
            f"sys.exit({code})\n",
            encoding="utf-8",
        )
        script.chmod(0o755)

    def calls():
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    return NS(install=install, seen=lambda: json.loads(seen.read_text(encoding="utf-8")), calls=calls, bin=bin_dir)


def _read(now=_NOW):
    return claude_login.read(dict(os.environ), now=now)


def _door(capsys):
    verdict = dispatch_cli._check_reachability(
        NS(provider=NS(value="claude"), lane="claude_headless"), NS(dispatch_id="d-login"))
    return verdict, capsys.readouterr()


@pytest.mark.parametrize("offset,state", [
    (timedelta(seconds=-1), "ended"),
    (timedelta(0), "ended"),
    (timedelta(seconds=1), "ending"),
    (timedelta(days=3, seconds=-1), "ending"),
    (timedelta(days=3), "good"),
    (timedelta(days=3, seconds=1), "good"),
])
def test_the_end_date_decides_the_state(cli, offset, state):
    cli.install(_answer(ends_at=_iso(_NOW + offset)))
    assert _read() == claude_login.Login(state, _NOW + offset, "")


def test_the_call_is_the_status_command_in_the_home_folder_without_stdin(cli, monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    cli.install(_answer())
    assert _read().state == "good"
    seen = cli.seen()
    assert seen["argv"] == ["auth", "status", "--json"] and seen["stdin"] == ""
    assert Path(seen["cwd"]).resolve() == home.resolve()


def test_an_ending_login_starts_with_a_warning(cli, capsys):
    # A day from the real clock: the door takes its own "now", and a day is well inside the window.
    ends = datetime.now(timezone.utc) + timedelta(days=1)
    cli.install(_answer(ends_at=_iso(ends)))
    verdict, out = _door(capsys)
    assert verdict.block is False
    assert "[WARN]" in out.err and ends.strftime("%Y-%m-%d %H:%M UTC") in out.err
    assert "claude auth login" in out.err


@pytest.mark.parametrize("answer,says", [
    (_answer(ends_at="2999-01-01T00:00:00Z"), "end date 2999-01-01 00:00 UTC"),
    (_answer(), "the CLI gives no end date"),
    ('{"loggedIn": true}', "the CLI gives no end date"),
    ('{"loggedIn": true, "authMethod": "api_key"}', "the CLI gives no end date"),
])
def test_a_good_login_is_one_line(cli, capsys, answer, says):
    cli.install(answer)
    verdict, out = _door(capsys)
    assert verdict.block is False and says in out.err and out.err.count("\n") == 1


@pytest.mark.parametrize("answer,code,says", [
    (_answer(False), 1, "no login is visible for"),
    (_answer(False, "not a date"), 1, "no login is visible for"),
    (_answer(ends_at="2020-01-02T03:04:00Z"), 0, "ended on 2020-01-02 03:04 UTC"),
])
def test_a_login_that_is_over_is_refused(cli, capsys, answer, code, says):
    cli.install(answer, code=code)
    verdict, _ = _door(capsys)
    assert (verdict.block, verdict.code) == (True, "claude-login-ended")
    assert says in verdict.reason and "the default claude login" in verdict.reason
    assert verdict.reason.endswith("Renew it with: claude auth login")


def test_the_config_folder_is_asked_and_named(cli, capsys, monkeypatch, tmp_path):
    folder = str(tmp_path / "second login")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", folder)
    cli.install(_answer(False), code=1)
    verdict, _ = _door(capsys)
    assert cli.seen()["env"]["CLAUDE_CONFIG_DIR"] == folder
    assert f"config folder {folder}" in verdict.reason
    assert verdict.reason.endswith(f"CLAUDE_CONFIG_DIR='{folder}' claude auth login")


def test_a_key_the_lane_scrubs_does_not_reach_the_check(cli, capsys, monkeypatch):
    names = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
    for name in names:
        monkeypatch.setenv(name, "invented")
    cli.install(_answer())
    _door(capsys)
    assert not set(names) & set(cli.seen()["env"])


@pytest.mark.parametrize("answer,code,why", [
    ("", 2, "no output"),
    ("error: unknown command 'auth'", 1, "no JSON in the answer"),
    ('["loggedIn"]', 0, "the answer is not a JSON object"),
    ("{}", 0, "no loggedIn boolean"),
    ('{"loggedIn": null}', 0, "no loggedIn boolean"),
    ('{"loggedIn": "false"}', 0, "no loggedIn boolean"),
    ('{"loggedIn": 0}', 0, "no loggedIn boolean"),
    (_answer(ends_at="soon"), 0, "unreadable end date"),
    (_answer(ends_at=1900000000), 0, "unreadable end date"),
    (_answer(ends_at="2030-01-01T00:00:00"), 0, "unreadable end date"),
])
def test_an_unreadable_answer_starts_and_says_why(cli, capsys, answer, code, why):
    cli.install(answer, code=code)
    verdict, out = _door(capsys)
    assert verdict.block is False
    assert "not checkable" in out.err and why in out.err


def test_no_binary_starts_and_says_why(cli, capsys, monkeypatch):
    monkeypatch.setenv("PATH", str(cli.bin))  # empty: nothing is installed
    verdict, out = _door(capsys)
    assert verdict.block is False and "no claude binary" in out.err


def test_a_binary_that_cannot_run_starts_and_says_why(cli, capsys, monkeypatch):
    monkeypatch.setenv("PATH", str(cli.bin))
    (cli.bin / "claude").write_text("not executable", encoding="utf-8")
    verdict, out = _door(capsys)
    assert verdict.block is False and "the command could not run" in out.err


def test_a_timeout_starts_and_says_why(cli, capsys, monkeypatch):
    monkeypatch.setattr(claude_login, "_TIMEOUT_SECONDS", 0.2)
    cli.install(_answer(False), sleep=5)
    verdict, out = _door(capsys)
    assert verdict.block is False and "no answer within" in out.err


@pytest.mark.parametrize("answer", [
    _answer(), _answer(False), _answer(ends_at="2020-01-01T00:00:00Z"), _answer(ends_at=_PRIVATE[0]),
    _answer()[:-7], json.dumps([_PRIVATE]),
])
def test_nothing_else_of_the_answer_leaves(cli, capsys, caplog, answer):
    cli.install(answer)
    caplog.set_level("DEBUG")
    verdict, out = _door(capsys)
    everything = out.out + out.err + caplog.text + verdict.reason + repr(_read())
    assert not [word for word in _PRIVATE if word in everything]


@pytest.mark.parametrize("provider", ["codex", "kimi", "glm-harness"])
def test_other_lanes_never_run_the_check(monkeypatch, provider):
    def refuse(env, *, now):
        raise AssertionError("the login check ran for another lane")

    monkeypatch.setattr(claude_login, "read", refuse)
    plan = NS(provider=NS(value=provider), lane="provider")
    assert dispatch_cli._check_reachability(plan, NS(dispatch_id="d")).block is False


@pytest.fixture
def pending(temp_lock_home, tmp_path, monkeypatch):
    """A claude dispatch in pending under a temp data dir and a temp home."""
    data_dir = tmp_path / "vnx-data"
    monkeypatch.setenv("VNX_DATA_DIR", str(data_dir))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    monkeypatch.setenv("VNX_LEDGER_LIFECYCLE", "0")
    monkeypatch.delenv("VNX_OVERRIDE_WORKER_CLAUDE", raising=False)
    folder = data_dir / "dispatches" / "pending" / "test-stage"
    folder.mkdir(parents=True)
    return NS(spec=_make_spec_file(folder), state=data_dir / "state")


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_door_refuses_an_ended_login_and_starts_after_the_renewal(cli, pending, capsys, dry_run):
    cli.install(_answer(ends_at="2020-01-01T00:00:00Z"))
    with patch("dispatch_cli.build_runtime_snapshot", return_value=_clean_snapshot()), \
            patch("dispatch_cli._execute_claude_headless", return_value=0) as execute:
        assert dispatch_cli.run_dispatch(pending.spec, dry_run=dry_run) == 1
        assert "claude-login-ended" in capsys.readouterr().err
        execute.assert_not_called()
        assert pending.spec.exists()
        assert (pending.state / "t0_receipts.ndjson").exists() is not dry_run  # a refused fire is booked
        register = pending.state / "dispatch_register.ndjson"
        assert not register.exists() or "provider_lane_exhausted" not in register.read_text(encoding="utf-8")

        cli.install(_answer(ends_at="2999-01-01T00:00:00Z"))
        assert dispatch_cli.run_dispatch(pending.spec, dry_run=dry_run) == 0
        assert execute.call_count == (0 if dry_run else 1)
