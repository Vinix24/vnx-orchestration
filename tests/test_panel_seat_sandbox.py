"""ADR-100 S4c-2: the claude panel seat starts sandboxed, writes only its scratch dir, the lane collects the report."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import claude_sandbox
import dispatch_govern
import envelope_adapters_claude as eac
import plan_gate_panel as pgp
from envelope_types import EnvelopeSpec
from subprocess_adapter import SubprocessAdapter

GOVERN, DID = dispatch_govern.govern, "plan-gate-feat-sbx-opus-aaaa1111"
REPORT = "---\nverdict: PASS\n---\n## Summary\nseat verdict body long enough to count as a report\n## Open Items\nNone\n"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: True)
    monkeypatch.setattr(dispatch_govern, "govern", lambda *a, **k: None)
    monkeypatch.setattr(pgp, "_seat_checkout", lambda: tmp_path)


def _seat(tmp_path):
    return pgp._make_default_dispatcher(str(tmp_path), 60)("claude", "opus", "PLAN BODY\n", DID)


def _adapter_run(fn):
    return patch.object(eac.ClaudeSubprocessAdapter, "run", fn)


_OK = SimpleNamespace(returncode=0, completion_text="", status="success", error=None)


def test_allow_write_is_the_whole_write_boundary(tmp_path):
    block = claude_sandbox.build_sandbox(tmp_path, "d", allow_write=[tmp_path])
    assert block.settings["sandbox"]["filesystem"]["allowWrite"] == [str(tmp_path.resolve())]
    with pytest.raises(claude_sandbox.LaneUnsandboxed):
        claude_sandbox.build_sandbox(tmp_path, "d", allow_write=[])


def test_a_panel_seat_gets_the_deny_write_of_a_builder(tmp_path, monkeypatch):
    shared = tmp_path.resolve() / "shared"
    (shared / "-work-other").mkdir(parents=True)
    monkeypatch.setattr(claude_sandbox, "shared_temp_dir", lambda: shared)
    seat, builder = (claude_sandbox.build_sandbox(tmp_path, "d", project_id="p", **kw)
                     for kw in ({"allow_write": [tmp_path]}, {}))
    denied = [b.settings["sandbox"]["filesystem"]["denyWrite"] for b in (seat, builder)]
    assert denied == [[str(shared / "-work-other"), str(shared / "s")]] * 2


def _seat_argv(tmp_path):
    seen, real_popen = {}, subprocess.Popen

    def fake_popen(cmd, **kwargs):
        if cmd[0] != "claude":
            return real_popen(cmd, **kwargs)
        seen.update(cmd=list(cmd), env=kwargs.get("env") or {})
        return MagicMock(pid=4242, stdout=io.BytesIO(b""))

    with patch("subprocess_adapter.subprocess.Popen", side_effect=fake_popen), \
            patch.object(SubprocessAdapter, "_get_event_store", lambda self: None), \
            patch("dispatch_govern.govern", GOVERN):
        seen["report"] = _seat(tmp_path)
    return seen


def test_seat_argv_is_sandboxed_to_the_scratch_dir(tmp_path):
    seen = _seat_argv(tmp_path)
    cmd = seen["cmd"]
    assert cmd.count("--settings") == 1
    allow = json.loads(cmd[cmd.index("--settings") + 1])["sandbox"]["filesystem"]["allowWrite"]
    assert len(allow) == 1 and Path(allow[0]).name.startswith(f"vnx-seat-{DID}-")
    assert cmd[-2] == "--disallowedTools" and f"Read(/{Path.home() / '.ssh'}/**)" in cmd[-1]
    assert seen["env"]["VNX_REPORT_PATH"] == f"{allow[0]}/{DID}.md"


def test_instruction_names_report_and_plan_in_scratch(tmp_path):
    calls = []

    def _run(self, spec, event_writer=None, cwd=None, sandbox_allow_write=None):
        scratch = Path(sandbox_allow_write[0])
        calls.append((spec.instruction, scratch, (scratch / "plan_review.vnx_plan_review.md").read_text()))
        (scratch / f"{DID}.md").write_text(REPORT)
        return _OK

    with _adapter_run(_run):
        _seat(tmp_path)
    instruction, scratch, plan = calls[0]
    assert f"{scratch}/{DID}.md" in instruction and str(scratch / "plan_review.vnx_plan_review.md") in instruction
    assert plan == "PLAN BODY\n"


@pytest.mark.parametrize("case", ["copied", "symlink", "existing", "wrong_name", "raises"])
def test_collection(tmp_path, case):
    store = tmp_path / "unified_reports"
    store.mkdir()
    (tmp_path / "secret.md").write_text("SECRET")
    (store / f"{DID}.md").write_text("EXISTING") if case == "existing" else None
    seen = []

    def _run(self, spec, event_writer=None, cwd=None, sandbox_allow_write=None):
        seen.append(scratch := Path(sandbox_allow_write[0]))
        if case == "raises":
            raise BrokenPipeError("boom")
        if case == "symlink":
            os.symlink(tmp_path / "secret.md", scratch / f"{DID}.md")
        else:
            (scratch / ("other-name.md" if case == "wrong_name" else f"{DID}.md")).write_text(REPORT)
        return _OK

    with _adapter_run(_run):
        if case in ("symlink", "wrong_name", "raises"):
            with pytest.raises((RuntimeError, BrokenPipeError)):
                _seat(tmp_path)
        else:
            _seat(tmp_path)
    dest = store / f"{DID}.md"
    assert (dest.read_text() if dest.exists() else None) == {"copied": REPORT, "existing": "EXISTING"}.get(case)
    assert not (store / "other-name.md").exists() and not seen[0].exists()


def test_unsandboxable_host_fails_the_seat_without_a_process(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: False)
    seen = _seat_argv(tmp_path)
    assert "cmd" not in seen
    assert pgp.SYNTHESIZED_REPORT_MARKER in seen["report"]


def test_builder_argv_is_unchanged_by_the_new_keyword(tmp_path):
    seen = {}
    fake = MagicMock(side_effect=lambda **k: seen.update(k) or (_ for _ in ()).throw(BrokenPipeError("stop")))
    spec = EnvelopeSpec(dispatch_id="d-9", terminal_id="T1", provider="claude", model="sonnet", instruction="x",
                        role="plan-reviewer", pr_id=None, state_dir=tmp_path / "s", data_dir=tmp_path / "d")
    with patch("provider_spawns.claude_spawn.spawn_claude", fake):
        eac.ClaudeSubprocessAdapter().run(spec, cwd=tmp_path, report_in_worktree=True)
    assert seen["sandbox"] is True and "sandbox_allow_write" not in seen
    default = claude_sandbox.build_sandbox(tmp_path, "d-9", project_id="p")
    assert str(tmp_path.resolve()) in default.settings["sandbox"]["filesystem"]["allowWrite"]
