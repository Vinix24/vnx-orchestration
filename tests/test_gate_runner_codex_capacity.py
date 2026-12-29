"""A codex model that is full is an outside limit, not a stall (OI-3736)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import gate_outcome  # noqa: E402
import gate_run_guard  # noqa: E402
import gate_runner  # noqa: E402
from gate_request_handler import GateRequestHandlerMixin  # noqa: E402
from gate_runner import GateRunner  # noqa: E402

SENTENCE = "Selected model is at capacity. Please try a different model."
FULL = json.dumps({"type": "error", "message": f"Reconnecting... 1/5 ({SENTENCE})"})
FAILED = json.dumps({"type": "turn.failed", "error": {"message": SENTENCE}})
ORDINARY = json.dumps({"type": "turn.started"})
QUOTED = [json.dumps({"type": "item.completed", "item": {"type": kind, "text": SENTENCE}})
          for kind in ("agent_message", "command_execution")]
OTHER_TYPE = json.dumps({"type": "item.completed", "message": SENTENCE})


@pytest.fixture()
def codex(tmp_path, monkeypatch):
    """A small program in codex's place: it prints ``out`` and ``err``, waits ``sleep`` and exits ``code``."""
    program, launches = tmp_path / "codex.py", tmp_path / "launches"

    def make(out=(), err=(), sleep=30.0, code=0, later=()):
        program.write_text(
            "import sys, time\n"
            f"open({str(launches)!r}, 'a').write('x')\n"
            f"for line in {list(out)!r}: print(line, flush=True)\n"
            f"for line in {list(err)!r}: print(line, file=sys.stderr, flush=True)\n"
            f"time.sleep(0.1)\nfor line in {list(later)!r}: print(line, flush=True)\n"
            f"time.sleep({sleep})\nsys.exit({code})\n")
        return launches

    monkeypatch.setattr(gate_runner, "CODEX_CAPACITY_QUIET_S", 0.2, raising=False)
    monkeypatch.setattr(GateRunner, "_build_gate_cmd", lambda self, *a, **kw: [sys.executable, str(program)])
    monkeypatch.setattr(gate_runner, "closed_review_argv", lambda cmd, *a: cmd)
    monkeypatch.setattr(gate_runner.review_content_check, "require", lambda *a, **kw: None)
    monkeypatch.setattr(gate_runner, "_run_interpreter", lambda *a: (None, 0))
    return make


def _run(tmp_path, stall=1):
    runner = GateRunner(state_dir=tmp_path / "state", reports_dir=tmp_path / "reports")
    return runner._run_with_stall_detection(
        gate="codex_gate", binary="codex", prompt="", timeout=20, stall_threshold=stall, request_payload={})


@pytest.mark.parametrize("script", [
    {"out": [FULL]},
    {"err": [f"stream error: {SENTENCE}"]},
    {"out": [FULL, FAILED], "sleep": 0, "code": 1},
])
def test_full_model_has_its_own_reason(codex, tmp_path, script):
    codex(**script)
    result = _run(tmp_path, stall=10)
    assert result["reason"] == "model_at_capacity"
    assert SENTENCE in result["reason_detail"] and "run took" in result["reason_detail"]
    assert result["duration_seconds"] < 2


@pytest.mark.parametrize("script,quiet", [
    ({"later": [ORDINARY], "sleep": 1.2}, 0.2),
    ({"sleep": 0}, 30.0),  # ends well with the report still standing; no quiet kill can race the exit
], ids=["later_record", "exit_zero"])
def test_a_run_that_recovers_or_ends_well_keeps_its_result(codex, tmp_path, monkeypatch, script, quiet):
    codex(out=[FULL], **script)
    monkeypatch.setattr(gate_runner, "CODEX_CAPACITY_QUIET_S", quiet, raising=False)
    assert _run(tmp_path, stall=10)["status"] == "completed"


@pytest.mark.parametrize("script", [
    {}, {"out": QUOTED}, {"err": [json.dumps({"type": "error", "message": SENTENCE})]},
    {"out": [OTHER_TYPE]}, {"out": [SENTENCE]},
])
def test_silence_without_codex_reporting_it_stays_a_stall(codex, tmp_path, script):
    codex(**script)
    assert _run(tmp_path)["reason"] == "stall"


def test_the_same_request_launches_the_reviewer_again(codex, tmp_path, monkeypatch):
    launches = codex(out=[FULL])
    monkeypatch.setattr(gate_runner.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(gate_runner, "create_gate_worktree", lambda **kw: tmp_path)
    monkeypatch.setattr(gate_runner, "remove_gate_worktree", lambda *a, **kw: None)
    monkeypatch.setattr(gate_runner, "make_review_scratch", lambda *a, **kw: None)
    runner = GateRunner(state_dir=tmp_path / "state", reports_dir=tmp_path / "reports")
    payload = {"gate": "codex_gate", "status": "requested", "pr_number": 7, "branch": "b",
               "commit_sha": "abc1234", "prompt": "review"}

    first = runner.run(gate="codex_gate", request_payload=payload, pr_number=7)
    assert (first["status"], first["reason"]) == ("unavailable", "model_at_capacity")
    assert GateRequestHandlerMixin._classify_review_seat_failure(None, first) == "no_response"
    assert not gate_run_guard.reviewer_ran(first)
    assert gate_outcome._never_started(first)
    runner.run(gate="codex_gate", request_payload=payload, pr_number=7)
    assert launches.read_text() == "xx"
    assert gate_runner.CODEX_CAPACITY_QUIET_S < gate_runner.gate_stall_threshold("codex_gate")
