"""ADR-109 MR-2c: ``vnx merge-result`` with a stand-in runner and a real store in tmp_path."""
import json, os, runpy, signal, socket, sqlite3, subprocess, sys, time
from contextlib import closing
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

def _rows(tmp_path):
    with closing(sqlite3.connect(tmp_path / "state" / "runtime_coordination.db")) as conn:
        return conn.execute("SELECT * FROM merge_result_runs").fetchall()

def test_cancel_ends_an_open_run_once_and_masks_the_reason(box, tmp_path):
    store, invented = box.store(), "ghp_" + "a1B2" * 9
    store.claim(run_id := store.create(1, HEAD, BASE))
    code, out, err = box("cancel", run_id, "--reason", f"hangs {invented}")
    assert (code, out.splitlines()[0]) == (0, f"{run_id} cancelled") and f"process {os.getpid()}," in out
    assert store.find(run_id)["state"] == "cancelled" and store.find(run_id)["reason"].startswith("hangs ")
    stored = b"".join(path.read_bytes() for path in (tmp_path / "state").rglob("*") if path.is_file())
    assert invented.encode() not in stored and invented not in out + err
    assert box("cancel", run_id, "--reason", "again")[:2] == (1, "nothing to cancel: cancelled\n")

@pytest.mark.parametrize("state", ["pass", "fail", "timeout", "cancelled", "runner_error", "merge_conflict", "superseded"])
def test_cancel_leaves_an_ended_run_as_it_is(box, tmp_path, state):
    run_id = _ended(box.store(), state, None if state == "pass" else "why")
    before = _rows(tmp_path)
    assert box("cancel", run_id, "--reason", "no")[:2] == (1, f"nothing to cancel: {state}\n")
    assert _rows(tmp_path) == before

def test_cancel_finds_nothing_without_a_store_or_in_another_project(box, tmp_path, monkeypatch):
    assert box("cancel", "f" * 32, "--reason", "why")[:2] == (1, "no run found\n") and not (tmp_path / "state").exists()
    run_id = box.store().create(1, HEAD, BASE)
    monkeypatch.setattr(cli, "resolve_project_id", lambda: "beta")
    assert box("cancel", run_id, "--reason", "why")[:2] == (1, "no run found\n")
    assert box.store().find(run_id)["state"] == "pending"
    (tmp_path / "state" / "runtime_coordination.db").write_bytes(b"not a database" * 100)
    code, out, err = box("cancel", run_id, "--reason", "why")
    assert (code, out, err.split()[0]) == (1, "", "unreadable")

@pytest.mark.parametrize("reason", ["", "  "])
def test_cancel_refuses_an_empty_reason(box, reason):
    run_id = box.store().create(1, HEAD, BASE)
    code, _, err = box("cancel", run_id, "--reason", reason)
    assert code == 2 and "--reason must say why" in err and box.store().find(run_id)["state"] == "pending"

def test_cancel_names_the_end_that_a_run_got_between_look_and_write(box, monkeypatch):
    store = box.store()
    claim = store.claim(run_id := store.create(1, HEAD, BASE))
    cancel = MergeResultStore.cancel
    monkeypatch.setattr(MergeResultStore, "cancel", lambda self, *args:
                        store.finish(run_id, claim, "fail", reason="red") and cancel(self, *args))
    assert box("cancel", run_id, "--reason", "why")[:2] == (1, "nothing to cancel: fail\n")
    assert store.find(run_id)["state"] == "fail"

@pytest.mark.parametrize("lines, reason", [
    (["", "boom", mrg.RED_TAIL, " "], "boom"), ([mrg.RED_TAIL], mrg.RED_TAIL), (["boom"], "boom"), ([], "no output")])
def test_the_reason_of_a_red_run_is_the_line_before_the_fixed_text(lines, reason):
    assert mrg._red_line(lines) == reason
    assert runpy.run_path(str(mrg._CHECK))["RED_TAIL"] == mrg.RED_TAIL

@pytest.mark.parametrize("argv, said", [(("status", "1"), "no runs for PR #1\n"),
                                        (("cancel", "f" * 32, "--reason", "why"), "no run found\n")])
def test_status_and_cancel_through_bin_vnx(machine, argv, said):  # noqa: F811
    (store := machine.home / ".vnx-data/alpha").mkdir(parents=True)
    (store / "mode.json").write_text(json.dumps({"mode": "operator"}))
    done = subprocess.run([str(machine.root / "system/bin/vnx"), "merge-result", *argv], cwd=machine.root / "alpha",
                          capture_output=True, text=True, timeout=60, env={"PATH": os.environ["PATH"], "HOME": str(machine.home)})
    assert (done.returncode, done.stdout) == (1, said), done.stdout + done.stderr
