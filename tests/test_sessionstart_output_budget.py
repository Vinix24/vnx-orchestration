"""Context diet PR 5: the T0 SessionStart output stays under a byte budget without hiding a failure.

Runs the real hooks/sessionstart.sh against a tmp state dir that holds a long open-items list, so the
caps have something to cut, and one with nothing at all, so the UNMEASURED messages must show."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "hooks" / "sessionstart.sh"
sys.path.insert(0, str(REPO / "scripts" / "lib"))
import producer_freshness as pf  # noqa: E402
import vnx_paths  # noqa: E402

MAX_BYTES = 7000
MAX_DIGEST_LINE = 160
_CLEAR = ("VNX_DATA_DIR", "VNX_STATE_DIR", "VNX_DATA_DIR_EXPLICIT", "VNX_PROJECT_ID", "VNX_HOME", "VNX_CANONICAL_ROOT",
          "VNX_PROJECT_ROOT", "CLAUDE_ROLE", "VNX_TERMINAL", "VNX_TERMINAL_ID", "VNX_DISPATCH_ID",
          "VNX_CURRENT_DISPATCH_ID")


def _run(tmp_path: Path, monkeypatch, *, open_items: int = 0, hook: Path = HOOK, home: Path = None,
         findings: int = 0, beacons: tuple = ()) -> str:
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
    if findings:
        report = {"run_id": "r1", "timestamp": "2026-12-04T00:00:00Z", "state_dir": str(state), "findings_count": findings,
                  "producers_evaluated": 1, "keys_evaluated": findings, "status": "stale", "producers": [],
                  "findings": [{"producer": "p", "key": f"k{i}", "kind": "stale", "silence_days": float(i + 1),
                                "silence_seconds": (i + 1) * 86400.0, "cadence_seconds": 3600} for i in range(findings)]}
        pf.append_report(state, report)
        pf.write_heartbeat(state, report)
    for name, status in beacons:
        health = Path(vnx_paths.resolve_paths()["VNX_DATA_DIR"]) / "health"
        health.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        (health / f"{name}.json").write_text(json.dumps({
            "component": name, "last_run_ts": now, "last_run_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "status": status, "details": {}, "expected_interval_seconds": 86400}), encoding="utf-8")
    env = {**os.environ, **({"HOME": str(home)} if home else {})}
    r = subprocess.run(["bash", str(hook)], capture_output=True, text=True, cwd=str(t0), env=env,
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



# ── copy blocks are never reflowed or cut ───────────────────────────────────

def _inbox_with_block(monkeypatch, block: str) -> str:
    import operator_queue as oq
    import sessionstart_t0_probe as probe
    summary = {"status": "ok", "reason": None, "open_total": 1, "more": 0, "generated_at": "2026-12-04T00:00:00Z",
               "points": [{"asked_at": "2026-12-03T00:00:00Z", "presented": 0,
                           "vraag": "a question  with   spaced words", "kopieerblok": block}]}
    monkeypatch.setattr(oq, "read_inbox_summary",
                        lambda project_id, state_dir=None: {"freshness": "current", "reason": None, "summary": summary})
    monkeypatch.setattr(vnx_paths, "project_id_from_state_dir", lambda p: "p")
    return probe.inbox_text("/tmp/state")


def test_a_two_line_copy_block_keeps_both_lines_in_order(monkeypatch):
    out = _inbox_with_block(monkeypatch, "vnx promote  A --x\nvnx grant B")
    lines = out.split("\n")
    assert lines[-2:] == ["vnx promote  A --x", "vnx grant B"]
    assert "a question with spaced words" in out  # the question text is still clipped and reflowed


def test_an_over_long_copy_block_becomes_a_pointer_never_a_cut_block(monkeypatch):
    block = "\n".join(f"vnx promote item-{i}" for i in range(20))
    out = _inbox_with_block(monkeypatch, block)
    assert "copy block: 20 lines, see vnx inbox --present" in out
    assert "vnx promote item-0" not in out


def test_an_over_long_single_line_copy_block_becomes_a_pointer(monkeypatch):
    out = _inbox_with_block(monkeypatch, "vnx promote " + "x" * 700)
    assert "copy block: 1 lines, see vnx inbox --present" in out and "xxxx" not in out


# ── the playbook body: exactly once, or missing and said so ─────────────────

def test_the_playbook_body_appears_exactly_once_when_it_resolves(tmp_path, monkeypatch):
    ctx = _run(tmp_path, monkeypatch, open_items=1)
    assert "T0 PLAYBOOK SOURCE MISSING" not in ctx
    assert ctx.count("\n# T0 Orchestrator\n") == 1


def test_a_missing_playbook_prints_the_missing_line_and_no_body(tmp_path, monkeypatch):
    # A fabric copy without skills/ and an empty HOME: every resolver step comes up empty.
    fab = tmp_path / "fab"
    shutil.copytree(REPO / "scripts", fab / "scripts", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".venv"))
    (fab / "hooks").mkdir()
    shutil.copy2(HOOK, fab / "hooks" / "sessionstart.sh")
    (tmp_path / "home").mkdir()
    ctx = _run(tmp_path, monkeypatch, open_items=1, hook=fab / "hooks" / "sessionstart.sh", home=tmp_path / "home")
    assert "T0 PLAYBOOK SOURCE MISSING" in ctx
    assert ctx.count("\n# T0 Orchestrator\n") == 0


# ── the producer-freshness and beacon caps: the "+N more" count is exact ────

def _pf_lines(ctx: str) -> list:
    return [ln for ln in ctx.split("\n") if ln.startswith("  - [stale] p/")]


def test_two_producer_findings_show_two_lines_and_no_more_pointer(tmp_path, monkeypatch):
    ctx = _run(tmp_path, monkeypatch, findings=2)
    assert "Producer freshness: 2 silent producer key(s)" in ctx
    assert len(_pf_lines(ctx)) == 2
    assert "more: producer_freshness_monitor.py" not in ctx


def test_five_producer_findings_show_three_lines_and_plus_two_more(tmp_path, monkeypatch):
    ctx = _run(tmp_path, monkeypatch, findings=5)
    assert "Producer freshness: 5 silent producer key(s)" in ctx
    lines = _pf_lines(ctx)
    assert [ln.split(": ")[0] for ln in lines] == ["  - [stale] p/k4", "  - [stale] p/k3", "  - [stale] p/k2"]  # longest silence first
    assert "(+2 more: producer_freshness_monitor.py" in ctx
    assert ctx.count("more: producer_freshness_monitor.py") == 1


def test_beacon_cap_holds_the_count_is_exact_and_failures_come_first(tmp_path, monkeypatch):
    beacons = [(f"ok_comp_{i}", "ok") for i in range(3)] + [(f"fail_comp_{i}", "fail") for i in range(7)]
    ctx = _run(tmp_path, monkeypatch, beacons=tuple(beacons))
    assert "Beacon health: 10 components, 7 NOT ok" in ctx
    shown = [ln for ln in ctx.split("\n") if ln.startswith("  - [fail] fail_comp_")]
    assert len(shown) == 5
    assert "(+2 more: health_check.py --json)" in ctx


def test_capped_lists_over_their_cap_add_a_bounded_number_of_bytes(tmp_path, monkeypatch):
    # The fixed playbook body already takes ~6.9 kB of the 7,000 byte budget with 12 open items, so the growth the
    # producer-freshness and beacon digests add over their caps is what this pins; measured 330 bytes.
    (tmp_path / "base").mkdir()
    (tmp_path / "full").mkdir()
    base = _run(tmp_path / "base", monkeypatch, open_items=12)
    beacons = tuple((f"fail_comp_{i}", "fail") for i in range(9))
    ctx = _run(tmp_path / "full", monkeypatch, open_items=12, findings=8, beacons=beacons)
    assert "(+5 more: producer_freshness_monitor.py" in ctx, ctx
    # 9 fail beacons plus the producer-freshness heartbeat (stale) = 10 NOT ok, 5 shown.
    assert "Beacon health: 10 components, 10 NOT ok" in ctx, ctx
    assert "(+5 more: health_check.py --json)" in ctx, ctx
    assert len(ctx.encode("utf-8")) - len(base.encode("utf-8")) <= 600
