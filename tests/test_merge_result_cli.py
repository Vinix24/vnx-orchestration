"""ADR-109 MR-2c: ``vnx merge-result`` with a stand-in runner and a real store in tmp_path."""
import json, os, runpy, signal, socket, subprocess, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts" / "lib"), str(ROOT / "scripts"), str(ROOT / "tests")]

import merge_result_cli as cli  # noqa: E402
import merge_result_gate as mrg  # noqa: E402
from merge_result_store import MergeResultStore  # noqa: E402
from test_msg_cli import machine  # noqa: E402, F401
HEAD, BASE, PRIVATE = "a" * 40, "b" * 40, "echo very-private-command"

@pytest.fixture
def box(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "resolve_project_id", lambda: "alpha")
    monkeypatch.setattr(cli, "resolve_project_root", lambda: tmp_path.resolve())
    monkeypatch.setattr(cli.oq, "state_dir_for", lambda project: tmp_path / "state")
    for name, value in (("COMMAND", ""), ("TIMEOUT_S", "3600"), ("HEARTBEAT_S", "30"), ("HEARTBEAT_TTL_S", "120")):
        monkeypatch.setenv(f"VNX_OVERRIDE_MERGE_RESULT_{name}", value)

    def run(*argv):
        code = cli.main(list(argv))
        return (code, *capsys.readouterr())
    run.store = lambda: MergeResultStore(tmp_path / "state", "alpha", lambda: datetime.now(timezone.utc),
                                         timedelta(seconds=120), os.getpid(), socket.gethostname())
    return run

def _ended(store, state, reason=None):
    run_id = store.create(1, HEAD, BASE)
    passed = dict(result_tree=HEAD, command_digest="d", live_head=HEAD) if state == "pass" else {}
    store.finish(run_id, store.claim(run_id), state, reason=reason, **passed)
    return run_id

@pytest.mark.parametrize("state, code", [("pass", 0), ("fail", 1), ("timeout", 1), ("runner_error", 1)])
def test_run_gives_the_exit_code_and_last_line_of_the_outcome(box, monkeypatch, state, code):
    monkeypatch.setenv("VNX_OVERRIDE_MERGE_RESULT_COMMAND", PRIVATE)
    monkeypatch.setenv("VNX_OVERRIDE_MERGE_RESULT_TIMEOUT_S", "soon-ish")
    seen, why = {}, None if state == "pass" else "why"
    monkeypatch.setattr(cli.gate, "run_merge_result", lambda **kw: seen.update(kw) or mrg.Evidence(state, "r1", None, why))
    got, out, err = box("run", "1")
    assert (got, out.splitlines()[-1]) == (code, f"r1 {state}" + (f" {why}" if why else ""))
    assert (seen["command"], seen["timeout_s"], seen["project_id"]) == (PRIVATE, 3600, "alpha")
    assert "VNX_MERGE_RESULT_TIMEOUT_S" in err and "soon-ish" not in out + err
    assert "command from: VNX_MERGE_RESULT_COMMAND" in out and PRIVATE not in out + err

@pytest.mark.parametrize("argv, ttl", [(("run", "1"), "89"), (("run", "1", "--force"), "120"), (("run", "0"), "120")])
def test_a_wrong_call_or_refused_setting_starts_nothing(box, monkeypatch, argv, ttl):
    monkeypatch.setenv("VNX_OVERRIDE_MERGE_RESULT_HEARTBEAT_TTL_S", ttl)
    monkeypatch.setattr(cli.gate, "run_merge_result", lambda **kwargs: pytest.fail("started"))
    try:
        code = box(*argv)[0]
    except SystemExit as exc:
        code = exc.code
    assert code == 2

@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_interrupts_the_run_and_the_handlers_come_back(box, monkeypatch, signum):
    before = signal.getsignal(signum)
    monkeypatch.setattr(cli.gate, "run_merge_result", lambda **kwargs: os.kill(os.getpid(), signum) or time.sleep(5))
    code, _, err = box("run", "1")
    assert (code, err.split(":")[0]) == (1, "interrupted") and signal.getsignal(signum) == before

def test_status_without_a_store_with_runs_and_damaged(box, tmp_path):
    assert box("status", "1")[0] == 1 and not (tmp_path / "state").exists()
    failed = _ended(box.store(), "fail", "boom")
    (tmp_path / "state" / mrg.LOG_DIR).mkdir()
    (log := tmp_path / "state" / mrg.LOG_DIR / f"{failed}.log").write_text("boom\n")
    open_id = box.store().create(1, HEAD, BASE)
    code, out, _ = box("status", "1")
    assert code == 0 and str(log) in out and "heartbeat_age_s=" in out and "GitHub is not asked" in out
    assert out.index(open_id) < out.index(failed) and out.splitlines()[-1].endswith("no pass")
    data = json.loads(box("status", "1", "--json")[1])
    assert [one["run_id"] for one in data["runs"]] == [open_id, failed] and data["newest_pair_pass"] is False
    assert "claim_id" not in data["runs"][0] and data["runs"][0]["heartbeat_age_s"] >= 0
    _ended(box.store(), "pass")
    assert box("status", "1")[1].splitlines()[-1].endswith(": pass")
    (tmp_path / "state" / "runtime_coordination.db").write_bytes(b"not a database" * 100)
    code, out, err = box("status", "1")
    assert (code, out, err.split()[0]) == (1, "", "unreadable")

@pytest.mark.parametrize("lines, reason", [
    (["", "boom", mrg.RED_TAIL, " "], "boom"), ([mrg.RED_TAIL], mrg.RED_TAIL), (["boom"], "boom"), ([], "no output")])
def test_the_reason_of_a_red_run_is_the_line_before_the_fixed_text(lines, reason):
    assert mrg._red_line(lines) == reason
    assert runpy.run_path(str(mrg._CHECK))["RED_TAIL"] == mrg.RED_TAIL

def test_status_through_bin_vnx(machine):  # noqa: F811
    (store := machine.home / ".vnx-data/alpha").mkdir(parents=True)
    (store / "mode.json").write_text(json.dumps({"mode": "operator"}))
    done = subprocess.run([str(machine.root / "system/bin/vnx"), "merge-result", "status", "1"], cwd=machine.root / "alpha",
                          capture_output=True, text=True, timeout=60, env={"PATH": os.environ["PATH"], "HOME": str(machine.home)})
    assert (done.returncode, done.stdout) == (1, "no runs for PR #1\n"), done.stdout + done.stderr
