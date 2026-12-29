"""A direct provider lane removes its dispatch TMPDIR after report and receipt, and only then."""
import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import dispatch_process_registry  # noqa: E402
import dispatch_worktree_isolation  # noqa: E402
import env_loader  # noqa: E402
import governance_emit  # noqa: E402
import provider_dispatch as pd  # noqa: E402
import worktree_location as wl  # noqa: E402
from provider_spawns import codex_spawn  # noqa: E402

DID = "dlv-ccc333"


@pytest.fixture
def lane(tmp_path, monkeypatch):
    """A codex run of ``main`` with a stand-in for the provider process; all stores in tmp_path."""
    data = tmp_path / "data"
    for key, value in (("HOME", str(tmp_path)), ("VNX_DATA_DIR", str(data)), ("VNX_STATE_DIR", str(data / "state")),
                       ("VNX_DATA_DIR_EXPLICIT", "1"), ("VNX_PROJECT_ID", "proj")):
        monkeypatch.setenv(key, value)
    for key in ("VNX_DISPATCH_TMPDIR", "VNX_UNIFIED_ENVELOPE", "VNX_CURRENT_DISPATCH_ID"):
        monkeypatch.delenv(key, raising=False)
    state = {"raw": f"{tmp_path}/vol/{{project}}", "outcome": {}, "seen": []}
    read_key = wl._read_key
    monkeypatch.setattr(wl, "_read_key",
                        lambda key: state["raw"] if key == wl.DISPATCH_TMP_ROOT_KEY else read_key(key))
    (tmp_path / "vol" / "proj" / "dlv-other").mkdir(parents=True)

    def spawn(**kwargs):
        state["seen"].append(kwargs["extra_env"].get("TMPDIR"))
        return codex_spawn.CodexSpawnResult(**{
            "returncode": 0, "completion_text": "done", "events_written": 0, "session_id": None,
            "timed_out": False, **state["outcome"]})

    monkeypatch.setattr(env_loader, "load_env", lambda: None)
    monkeypatch.setattr(codex_spawn, "spawn_codex", spawn)
    monkeypatch.setattr(pd, "_codex_model_or_record_failure", lambda args: "gpt-5-codex")
    monkeypatch.setattr(pd, "_enrich_instruction", lambda args: args.instruction)
    monkeypatch.setattr(pd, "_prepare_provider_workdir", lambda args: (None, tmp_path))
    monkeypatch.setattr(dispatch_worktree_isolation, "resolve_consumer_project_root", lambda: tmp_path)

    def run():
        code = pd.main(["--provider", "codex", "--terminal-id", "headless", "--dispatch-id", DID,
                        "--instruction", "read the file"])
        ledger = data / "state" / "t0_receipts.ndjson"
        rows = [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.exists() else []
        return code, [r["status"] for r in rows if r["dispatch_id"] == DID], sorted(data.rglob(f"{DID}.md"))

    state.update(run=run, tmp=tmp_path / "vol" / "proj" / DID, repo=tmp_path)
    return state


@pytest.mark.parametrize("outcome,code", [
    ({}, 0), ({"returncode": 1, "error": "boom"}, 1), ({"returncode": 1, "timed_out": True}, 1)])
def test_a_receipted_run_leaves_no_tmpdir(lane, outcome, code):
    lane["outcome"] = outcome
    exit_code, receipts, reports = lane["run"]()
    assert exit_code == code and len(receipts) == 1 and reports
    assert lane["seen"] == [str(lane["tmp"].resolve())]
    assert not lane["tmp"].exists()
    assert (lane["tmp"].parent / "dlv-other").is_dir()


@pytest.mark.parametrize("writer", ["emit_dispatch_receipt", "emit_unified_report"])
def test_without_receipt_or_report_the_tmpdir_stays(lane, monkeypatch, writer):
    reached = []

    def refuse(**kwargs):
        reached.append(writer)
        raise RuntimeError("refused")

    monkeypatch.setattr(governance_emit, writer, refuse)
    monkeypatch.setattr(pd, "_EMIT_RETRY_DELAY", 0)
    assert lane["run"]()[0] == 1
    assert reached, f"the run never reached {writer}"
    assert lane["tmp"].is_dir()


def test_a_live_process_group_keeps_the_tmpdir(lane, monkeypatch, caplog):
    # A sandbox may refuse `ps`; the child leads its own group, so its pid is the whole snapshot.
    monkeypatch.setattr(dispatch_process_registry, "_snapshot_group_members", lambda pgid: [pgid])
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        dispatch_process_registry.record_dispatch_pgids(DID, [proc.pid], repo_root=lane["repo"])
        assert lane["run"]()[0] == 0
        assert lane["tmp"].is_dir()
        assert "process group alive" in caplog.text
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_a_close_that_raises_changes_nothing(lane, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise OSError("close broke")

    monkeypatch.setattr(wl, "close_dispatch_tmp", broken)
    exit_code, receipts, reports = lane["run"]()
    assert (exit_code, receipts) == (0, ["success"]) and reports
    assert "done" in reports[0].read_text()
    assert lane["tmp"].is_dir() and "close broke" in caplog.text


def test_key_unset_removes_nothing_and_warns_nothing(lane, caplog):
    lane["raw"] = None
    lane["tmp"].mkdir()
    with caplog.at_level(logging.WARNING):
        assert lane["run"]()[0] == 0
    assert lane["tmp"].is_dir() and "dispatch tmp dir" not in caplog.text
