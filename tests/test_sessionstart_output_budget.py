"""Context diet PR 5: the T0 SessionStart output stays under a byte budget without hiding a failure.

Runs the real hooks/sessionstart.sh against a tmp state dir that holds a long open-items list, so the
caps have something to cut, and one with nothing at all, so the UNMEASURED messages must show."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "hooks" / "sessionstart.sh"
sys.path.insert(0, str(REPO / "scripts" / "lib"))
import vnx_paths  # noqa: E402

MAX_BYTES = 7000
MAX_DIGEST_LINE = 160
_CLEAR = ("VNX_DATA_DIR", "VNX_STATE_DIR", "VNX_DATA_DIR_EXPLICIT", "VNX_PROJECT_ID", "VNX_HOME", "VNX_CANONICAL_ROOT",
          "VNX_PROJECT_ROOT", "CLAUDE_ROLE", "VNX_TERMINAL", "VNX_TERMINAL_ID", "VNX_DISPATCH_ID",
          "VNX_CURRENT_DISPATCH_ID")


def _run(tmp_path: Path, monkeypatch, *, open_items: int = 0) -> str:
    t0 = tmp_path / "project" / ".claude" / "terminals" / "T0"
    t0.mkdir(parents=True)
    (tmp_path / "project" / ".vnx").mkdir()
    (t0 / "CLAUDE.md").write_text("@role-orchestrator.md\n", encoding="utf-8")
    for var in _CLEAR:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_ROLE", "orchestrator")  # a real T0: no role-warning line
    monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "home"))
    state = Path(vnx_paths.resolve_paths()["VNX_STATE_DIR"])
    state.mkdir(parents=True, exist_ok=True)
    if open_items:
        items = [{"id": f"OI-{i}", "status": "open", "severity": "blocker" if i % 2 else "warn",
                  "title": f"title {i} " + "long words " * 40} for i in range(open_items)]
        (state / "open_items.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    r = subprocess.run(["bash", str(HOOK)], capture_output=True, text=True, cwd=str(t0), env={**os.environ},
                       stdin=subprocess.DEVNULL, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]


def _digest_lines(ctx: str) -> list:
    return ctx.split("\n---\n", 1)[0].split("\n")


def test_output_stays_within_the_byte_budget(tmp_path, monkeypatch):
    ctx = _run(tmp_path, monkeypatch, open_items=12)
    assert len(ctx.encode("utf-8")) <= MAX_BYTES


def test_no_digest_line_exceeds_the_cap(tmp_path, monkeypatch):
    ctx = _run(tmp_path, monkeypatch, open_items=12)
    # The playbook line carries an absolute path, as long as the checkout it runs in.
    long_lines = [ln for ln in _digest_lines(ctx)
                  if len(ln) > MAX_DIGEST_LINE and not ln.startswith("Playbook file")]
    assert not long_lines, long_lines


def test_open_items_are_counted_before_the_cut_and_blockers_come_first(tmp_path, monkeypatch):
    ctx = _run(tmp_path, monkeypatch, open_items=12)
    assert "Open items: 12 (6 blocker, 6 warn)" in ctx
    listed = [ln for ln in ctx.split("\n") if ln.startswith("  - [blocker]") or ln.startswith("  - [warn]")]
    assert len([ln for ln in listed if "OI-" in ln]) == 3
    assert all(ln.startswith("  - [blocker]") for ln in listed if "OI-" in ln)


def test_the_playbook_body_appears_at_most_once(tmp_path, monkeypatch):
    ctx = _run(tmp_path, monkeypatch, open_items=1)
    assert ctx.count("\n# T0 Orchestrator\n") <= 1  # the heading line, not the pointer that names it


def test_an_unmeasured_input_still_says_so(tmp_path, monkeypatch):
    ctx = _run(tmp_path, monkeypatch)
    assert "UNMEASURED" in ctx
    assert "PRODUCER FRESHNESS UNAVAILABLE" in ctx or "Producer freshness" in ctx
    assert "STATE FRESHNESS" in ctx

