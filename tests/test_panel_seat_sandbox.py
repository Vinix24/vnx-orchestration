"""ADR-100 S4c-2: the claude panel seat starts sandboxed, writes only its scratch dir, the lane collects the report."""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from unittest import mock
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import claude_sandbox
import envelope_adapters_claude as eac
import plan_gate_panel as pgp
from envelope_types import EnvelopeSpec
from subprocess_adapter import SubprocessAdapter

DID = "plan-gate-feat-sbx-opus-aaaa1111"
REPORT = ("---\nverdict: PASS\n---\n## Summary\nseat verdict body that is long enough to count as a report\n"
          "## Changes\nnone\n## Verification\nread\n## Open Items\nNone\n")


@pytest.fixture(autouse=True)
def _sandbox_probe(monkeypatch):
    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: True)


@pytest.fixture
def no_govern(monkeypatch):
    """The collection tests look at the store before govern would synthesize or rewrite a body."""
    import dispatch_govern
    monkeypatch.setattr(dispatch_govern, "govern", lambda *a, **k: None)


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    co = tmp_path / "checkout"
    co.mkdir()
    monkeypatch.setattr(pgp, "_seat_checkout", lambda: co)
    return co


def _ok():
    return eac._AdapterResult(returncode=0, completion_text="", status="success")


def _spec(tmp_path: Path) -> EnvelopeSpec:
    return EnvelopeSpec(dispatch_id="d-9", terminal_id="T1", provider="claude", model="sonnet", instruction="x",
                        role="plan-reviewer", pr_id=None, state_dir=tmp_path / "state", data_dir=tmp_path / "data")


def test_allow_write_is_the_whole_write_boundary(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    block = claude_sandbox.build_sandbox(cwd, "d", allow_write=[scratch])
    assert block.settings["sandbox"]["filesystem"]["allowWrite"] == [str(scratch.resolve())]
    default = claude_sandbox.build_sandbox(cwd, "d", project_id="p")
    assert str(cwd.resolve()) in default.settings["sandbox"]["filesystem"]["allowWrite"]
    with pytest.raises(claude_sandbox.LaneUnsandboxed):
        claude_sandbox.build_sandbox(cwd, "d", allow_write=[])


def _seat_argv(tmp_path, checkout):
    """Run the seat through the real adapter and SubprocessAdapter; only Popen is patched."""
    seen = {}
    real_popen = __import__("subprocess").Popen

    def fake_popen(cmd, **kwargs):
        if cmd[0] != "claude":  # git lookups run for real; only the claude process is stood in
            return real_popen(cmd, **kwargs)
        seen["cmd"] = list(cmd)
        seen["env"] = kwargs.get("env") or {}
        proc = MagicMock()
        proc.pid = 4242
        proc.stdout = io.BytesIO(b"")
        return proc

    with patch("subprocess_adapter.subprocess.Popen", side_effect=fake_popen) as popen, \
            patch("subprocess_adapter.os.setsid", create=True), \
            patch.object(SubprocessAdapter, "_get_event_store", lambda self: None):
        report = pgp._make_default_dispatcher(str(tmp_path), 60)("claude", "opus", "PLAN BODY\n", DID)
    seen["report"] = report
    return seen, popen


def test_seat_argv_is_sandboxed_to_the_scratch_dir(tmp_path, checkout):
    seen, _ = _seat_argv(tmp_path, checkout)
    cmd = seen["cmd"]
    assert cmd.count("--settings") == 1
    block = json.loads(cmd[cmd.index("--settings") + 1])["sandbox"]
    assert block["enabled"] is True
    allow = block["filesystem"]["allowWrite"]
    assert len(allow) == 1 and Path(allow[0]).name.startswith(f"vnx-seat-{DID}-")
    assert str(checkout.resolve()) not in allow and str(tmp_path) not in " ".join(allow)
    assert str(Path.home() / ".vnx-data") not in allow
    assert cmd[-2] == "--disallowedTools" and f"Read(/{Path.home() / '.ssh'}/**)" in cmd[-1]
    assert seen["env"]["VNX_REPORT_PATH"] == f"{allow[0]}/{DID}.md"
    assert not Path(allow[0]).exists()  # cleaned up after a failed run


def test_instruction_names_report_and_plan_in_scratch(tmp_path, checkout, no_govern):
    calls = []

    def _run(self, spec, event_writer=None, cwd=None, sandbox_allow_write=None):
        scratch = Path(sandbox_allow_write[0])
        calls.append((spec.instruction, scratch, sorted(p.name for p in scratch.iterdir()),
                      [p for p in scratch.iterdir() if p.name.endswith(".vnx_plan_review.md")][0].read_text()))
        (scratch / f"{DID}.md").write_text(REPORT)
        return _ok()

    with mock.patch.object(eac.ClaudeSubprocessAdapter, "run", _run):
        report = pgp._make_default_dispatcher(str(tmp_path), 60)("claude", "opus", "PLAN BODY\n", DID)
    instruction, scratch, _, plan = calls[0]
    assert f"{scratch}/{DID}.md" in instruction and str(scratch / "plan_review.vnx_plan_review.md") in instruction
    assert plan == "PLAN BODY\n"
    assert "seat verdict body" in report                      # read_report returns the collected report
    assert (tmp_path / "unified_reports" / f"{DID}.md").read_text() == REPORT
    assert not scratch.exists()


def test_collection_refuses_symlink_and_keeps_existing_destination(tmp_path, checkout, no_govern):
    store = tmp_path / "unified_reports"
    secret = tmp_path / "secret.md"
    secret.write_text("SECRET")

    def _run(self, spec, event_writer=None, cwd=None, sandbox_allow_write=None):
        os.symlink(secret, Path(sandbox_allow_write[0]) / f"{DID}.md")
        return _ok()

    with mock.patch.object(eac.ClaudeSubprocessAdapter, "run", _run):
        with pytest.raises(RuntimeError):  # the symlink is refused, so no report reaches the store
            pgp._make_default_dispatcher(str(tmp_path), 60)("claude", "opus", "PLAN\n", DID)
    assert not (store / f"{DID}.md").exists()                   # the symlink target was not copied

    other = "plan-gate-feat-sbx-opus-bbbb2222"
    store.mkdir()
    (store / f"{other}.md").write_text("EXISTING")

    def _run2(self, spec, event_writer=None, cwd=None, sandbox_allow_write=None):
        (Path(sandbox_allow_write[0]) / f"{other}.md").write_text(REPORT)
        return _ok()

    with mock.patch.object(eac.ClaudeSubprocessAdapter, "run", _run2):
        pgp._make_default_dispatcher(str(tmp_path), 60)("claude", "opus", "PLAN\n", other)
    assert (store / f"{other}.md").read_text() == "EXISTING"    # existing destination never overwritten

    out_dir = tmp_path / "unified_reports"
    third = "plan-gate-feat-sbx-opus-cccc3333"

    def _run3(self, spec, event_writer=None, cwd=None, sandbox_allow_write=None):
        (Path(sandbox_allow_write[0]) / "other-name.md").write_text(REPORT)  # not the dispatch's own name
        return _ok()

    with mock.patch.object(eac.ClaudeSubprocessAdapter, "run", _run3):
        with pytest.raises(RuntimeError):
            pgp._make_default_dispatcher(str(tmp_path), 60)("claude", "opus", "PLAN\n", third)
    assert not (out_dir / "other-name.md").exists()


def test_scratch_removed_after_a_raising_run(tmp_path, checkout):
    seen = []

    def _run(self, spec, event_writer=None, cwd=None, sandbox_allow_write=None):
        seen.append(Path(sandbox_allow_write[0]))
        raise BrokenPipeError("boom")

    with mock.patch.object(eac.ClaudeSubprocessAdapter, "run", _run), pytest.raises(BrokenPipeError):
        pgp._make_default_dispatcher(str(tmp_path), 60)("claude", "opus", "PLAN\n", DID)
    assert seen and not seen[0].exists()


def test_unsandboxable_host_fails_the_seat_without_a_process(tmp_path, checkout, monkeypatch):
    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: False)
    seen, popen = _seat_argv(tmp_path, checkout)
    assert "cmd" not in seen  # no claude process was started
    # no unsandboxed fallback: the seat reads back as a synthesized body, which the panel books as no_verdict
    assert pgp.SYNTHESIZED_REPORT_MARKER in seen["report"] and pgp.VERDICT_FENCE not in seen["report"]


def test_builder_argv_is_unchanged_by_the_new_keyword(tmp_path):
    seen = {}
    fake = MagicMock(side_effect=lambda **k: seen.update(k) or (_ for _ in ()).throw(BrokenPipeError("stop")))
    wt = tmp_path / "wt"
    wt.mkdir()
    with patch("provider_spawns.claude_spawn.spawn_claude", fake):
        eac.ClaudeSubprocessAdapter().run(_spec(tmp_path), cwd=wt, report_in_worktree=True)
    assert seen["sandbox"] is True and "sandbox_allow_write" not in seen
    assert seen["extra_env"]["VNX_REPORT_PATH"] == str(wt / ".vnx" / "report" / "d-9.md")
    block = claude_sandbox.build_sandbox(wt, "d-9", project_id="p")
    assert str(wt.resolve()) in block.settings["sandbox"]["filesystem"]["allowWrite"]
