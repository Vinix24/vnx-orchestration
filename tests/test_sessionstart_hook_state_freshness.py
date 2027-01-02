#!/usr/bin/env python3
"""tests/test_sessionstart_hook_state_freshness.py — golf 3A ("absence-is-loud"
criterion 1, OI-1512 fix-forward): hooks/sessionstart.sh must make the age of
the artifacts it loads for T0 visible, and must refuse — via an unmissable
textual directive, the only mechanism a SessionStart hook has — to let T0
orchestrate on state older than one working session without saying so.

Defect this closes: on 2026-08-29 a T0 session orchestrated a merge against a
`t0_state.json` that was 22 days old (`dashboard_status.json` was 63 days)
and the SessionStart context said nothing about it — the age was invisible until the merge was attempted. Re-measured
directly against this hook (not trusted from the incident report, per this
project's own "een getal zonder herkomst is een claim" rule): before this
fix, hooks/sessionstart.sh does not read t0_state.json or dashboard_status.json
at all, and its ONLY per-terminal read
(`terminal_state_${_t}.json`) targets a filename `terminal_state_shadow.py`
never writes (it writes the singular `terminal_state.json`) — a second dead
read discovered by the same measurement discipline this dispatch demands.

Harness pattern (env isolation, `_run_hook`, `_make_terminal_project`) copied
from tests/test_sessionstart_hook_beacon_health.py, the sibling test for the
same hook's beacon-health section — same VNX_DATA_HOME redirection, same
"never touch this repo's own .vnx-data or the live ~/.vnx-data/<project>/
store" rule.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "hooks" / "sessionstart.sh"
LIB = REPO / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import vnx_paths  # noqa: E402
from session_state_freshness import SESSION_STALE_AFTER_HOURS  # noqa: E402

_VNX_ENV_VARS = (
    "VNX_DATA_DIR",
    "VNX_STATE_DIR",
    "VNX_DATA_DIR_EXPLICIT",
    "VNX_DATA_HOME",
    "VNX_PROJECT_ID",
    "VNX_HOME",
    "VNX_BIN",
    "VNX_EXECUTABLE",
    "VNX_CANONICAL_ROOT",
    "VNX_PROJECT_ROOT",
)


def _clean_env(monkeypatch) -> None:
    for var in _VNX_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def _make_terminal_project(tmp_path: Path, name: str = "project") -> Path:
    root = tmp_path / name
    (root / ".vnx").mkdir(parents=True)
    t0_dir = root / ".claude" / "terminals" / "T0"
    t0_dir.mkdir(parents=True)
    return t0_dir


def _stage_hook(tmp_path: Path, parked: dict) -> Path:
    """The real hook beside a scripts tree of symlinks. Only the register differs:
    ``parked`` replaces PARKED_ARTIFACTS, because no real artifact is parked today.
    session_state_freshness.py is copied, since Python resolves a symlinked script
    to its own directory and would import the real register."""
    engine = tmp_path / "engine"
    lib = engine / "scripts" / "lib"
    lib.mkdir(parents=True)
    for source, target in ((REPO / "scripts", engine / "scripts"), (LIB, lib)):
        for entry in source.iterdir():
            if entry.name not in ("lib", "__pycache__", "beacon_register.py", "session_state_freshness.py"):
                (target / entry.name).symlink_to(entry)
    shutil.copy(LIB / "session_state_freshness.py", lib)
    register = (LIB / "beacon_register.py").read_text(encoding="utf-8")
    (lib / "beacon_register.py").write_text(f"{register}\nPARKED_ARTIFACTS = {parked!r}\n", encoding="utf-8")
    (engine / "hooks").mkdir()
    return Path(shutil.copy(HOOK, engine / "hooks"))


def _run_hook(cwd: Path, env: dict, hook: Path = HOOK) -> dict:
    r = subprocess.run(
        ["bash", str(hook)],
        capture_output=True, text=True, cwd=str(cwd), env=env, timeout=10,
    )
    assert r.returncode == 0, f"hook must exit 0: rc={r.returncode}\nstdout={r.stdout}\nstderr={r.stderr}"
    return json.loads(r.stdout)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _state_dir(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "vnx-data-home"))
    return Path(vnx_paths.resolve_paths()["VNX_STATE_DIR"])


class TestStateFreshnessDigestSurfacesAge:
    """Klaar-wanneer: age is visible, and staleness is a directive T0 cannot
    scroll past, not a footnote."""

    def test_stale_t0_state_produces_a_blocked_directive(self, tmp_path, monkeypatch):
        """The exact incident shape: t0_state.json built 22 days ago (the
        measured 2026-08-29 figure). Must surface as STALE with an unmissable
        BLOCKED directive, not silence."""
        _clean_env(monkeypatch)
        t0_dir = _make_terminal_project(tmp_path)
        state_dir = _state_dir(tmp_path, monkeypatch)
        env = dict(os.environ)

        old_ts = datetime.now(timezone.utc) - timedelta(days=22)
        _write_json(state_dir / "t0_state.json", {"generated_at": _iso(old_ts), "schema_version": 1})

        out = _run_hook(t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "STATE FRESHNESS: BLOCKED" in ctx, ctx
        assert "[STALE] t0_state" in ctx, ctx
        assert "22 day" in ctx, ctx

    def test_fresh_state_says_young_and_not_that_the_values_are_true(self, tmp_path, monkeypatch):
        """A healthy fleet must say so explicitly — silence would be
        indistinguishable from 'freshness unavailable' (same discipline as
        the beacon digest's 'all ok' branch)."""
        _clean_env(monkeypatch)
        t0_dir = _make_terminal_project(tmp_path)
        state_dir = _state_dir(tmp_path, monkeypatch)
        env = dict(os.environ)

        now_ts = datetime.now(timezone.utc) - timedelta(minutes=5)
        _write_json(state_dir / "t0_state.json", {"generated_at": _iso(now_ts)})
        _write_json(state_dir / "open_items.json", {"last_updated": _iso(now_ts).replace("Z", "")})
        _write_json(state_dir / "dashboard_status.json", {"timestamp": _iso(now_ts)})

        out = _run_hook(t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert ("STATE FRESHNESS: young - every session-start file is within its own age limit; "
                "this says nothing about whether the values are true\n") in ctx, ctx
        assert "STATE FRESHNESS: ok" not in ctx and "BLOCKED" not in ctx, ctx

    def test_missing_artifact_is_a_third_branch_not_stale_not_fresh(self, tmp_path, monkeypatch):
        """Ontbrekend is niet hetzelfde als oud, en niet hetzelfde als vers —
        a project that never populated dashboard_status.json must not read as
        either 'the data says it's fine' or 'the data is dangerously old'."""
        _clean_env(monkeypatch)
        t0_dir = _make_terminal_project(tmp_path)
        state_dir = _state_dir(tmp_path, monkeypatch)
        env = dict(os.environ)

        now_ts = datetime.now(timezone.utc) - timedelta(minutes=1)
        _write_json(state_dir / "t0_state.json", {"generated_at": _iso(now_ts)})
        # dashboard_status.json, open_items.json,
        # terminal_state.json deliberately absent.

        out = _run_hook(t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "[missing] dashboard_status: not found" in ctx, ctx
        # A missing artifact alone (nothing genuinely stale) must not trip
        # the BLOCKED directive — that would conflate "never populated" with
        # "went stale under our feet".
        assert "STATE FRESHNESS: BLOCKED" not in ctx, ctx
        # Nor may the line claim that every file is within its limit.
        assert "STATE FRESHNESS: young where measured" in ctx and "every session-start" not in ctx, ctx

    def test_threshold_boundary_23h_fresh_25h_stale(self, tmp_path, monkeypatch):
        """SESSION_STALE_AFTER_HOURS = 24 is exercised at its own boundary for
        the artifacts that keep it; t0_state has its own 4h limit (OI-3056) and
        the banner shows each artifact's limit."""
        _clean_env(monkeypatch)
        t0_dir = _make_terminal_project(tmp_path)
        state_dir = _state_dir(tmp_path, monkeypatch)
        env = dict(os.environ)
        assert SESSION_STALE_AFTER_HOURS == 24.0  # guards the boundary picked below

        fresh_ts = datetime.now(timezone.utc) - timedelta(hours=23)
        stale_ts = datetime.now(timezone.utc) - timedelta(hours=25)
        _write_json(state_dir / "dashboard_status.json", {"timestamp": _iso(fresh_ts)})
        _write_json(state_dir / "open_items.json", {"last_updated": _iso(stale_ts).replace("Z", "")})

        out = _run_hook(t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "[fresh] dashboard_status" in ctx, ctx
        assert "[STALE] open_items" in ctx, ctx
        assert "limit 24h" in ctx, ctx

    def test_t0_state_has_its_own_four_hour_limit_in_the_banner(self, tmp_path, monkeypatch):
        _clean_env(monkeypatch)
        t0_dir = _make_terminal_project(tmp_path)
        state_dir = _state_dir(tmp_path, monkeypatch)
        env = dict(os.environ)

        _write_json(state_dir / "t0_state.json", {
            "generated_at": _iso(datetime.now(timezone.utc) - timedelta(hours=5))})

        out = _run_hook(t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "STATE FRESHNESS: BLOCKED" in ctx, ctx
        assert "[STALE] t0_state: age 5 hours, limit 4h" in ctx, ctx
        assert "their own limit" in ctx, ctx

    def test_terminal_state_is_neither_a_freshness_line_nor_a_terminals_block(self, tmp_path, monkeypatch):
        """OI-3058: terminal_state.json has no writer since T-G1. A 17-day-old file
        (or none) with every other artifact fresh gives no BLOCKED, no terminal_state
        line and no Terminals block."""
        for n, age in enumerate((timedelta(days=17), None)):
            _clean_env(monkeypatch)
            t0_dir = _make_terminal_project(tmp_path, name=f"project-{n}")
            state_dir = _state_dir(tmp_path / f"home-{n}", monkeypatch)
            now_ts = datetime.now(timezone.utc) - timedelta(minutes=5)
            _write_json(state_dir / "t0_state.json", {"generated_at": _iso(now_ts)})
            _write_json(state_dir / "open_items.json", {"last_updated": _iso(now_ts).replace("Z", ""), "items": []})
            _write_json(state_dir / "dashboard_status.json", {"timestamp": _iso(now_ts)})
            if age is not None:
                path = state_dir / "terminal_state.json"
                _write_json(path, {"terminals": {"T1": {"status": "busy", "last_activity": "2026-10-30T00:00:00+00:00"}}})
                old = (datetime.now(timezone.utc) - age).timestamp()
                os.utime(path, (old, old))

            ctx = _run_hook(t0_dir, dict(os.environ))["hookSpecificOutput"]["additionalContext"]
            assert "STATE FRESHNESS: young - every" in ctx, ctx
            assert "BLOCKED" not in ctx, ctx
            assert "] terminal_state" not in ctx, ctx
            assert "Terminals:" not in ctx and "T1: busy" not in ctx, ctx

    def test_hook_is_valid_bash(self):
        result = subprocess.run(["bash", "-n", str(HOOK)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


def _with_exclusions(tmp_path, monkeypatch, content: bytes) -> str:
    _clean_env(monkeypatch)
    t0_dir = _make_terminal_project(tmp_path)
    _state_dir(tmp_path, monkeypatch)
    ci = tmp_path / "project" / "scripts" / "ci"
    ci.mkdir(parents=True)
    (ci / "test_exclusions.txt").write_bytes(content)
    return _run_hook(t0_dir, dict(os.environ))["hookSpecificOutput"]["additionalContext"]


def test_expired_exclusions_show_five_lines_and_the_rest_as_a_number_without_blocking(tmp_path, monkeypatch):
    rows = "".join(f"t{n}.py oi=OI-100{n} until=2000-01-01 # r\n" for n in range(7))
    ctx = _with_exclusions(tmp_path, monkeypatch, rows.encode())
    assert ctx.count("[EXPIRED EXCLUSION]") == 5 and "(+2 more expired exclusions)" in ctx, ctx
    assert "[EXPIRED EXCLUSION] t0.py: ended 2000-01-01, " in ctx and "BLOCKED" not in ctx, ctx

    worker = tmp_path / "project" / ".claude" / "terminals" / "T1"
    worker.mkdir()
    assert "EXPIRED EXCLUSION" not in json.dumps(_run_hook(worker, dict(os.environ)))


def test_an_unreadable_exclusion_list_is_said_to_be_unknown(tmp_path, monkeypatch):
    ctx = _with_exclusions(tmp_path, monkeypatch, b"\xff\xfe")
    assert "[unknown] test exclusions: the list could not be read" in ctx, ctx


class TestParkedArtifactIsShownNotHiddenAndNotBlocking:
    """absence-is-loud, punt 2: the age of an artifact whose producer the operator
    parked is a decision. It must read as a PARKED line (age and reason both
    visible), not as STALE, and it must not put SessionStart on BLOCKED. The
    staged register parks dashboard_status for these cases."""

    PARKED = {"dashboard_status": "producer parked by operator decision"}

    def _fresh_state(self, state_dir: Path) -> None:
        now_ts = datetime.now(timezone.utc) - timedelta(minutes=5)
        _write_json(state_dir / "t0_state.json", {"generated_at": _iso(now_ts)})
        _write_json(state_dir / "open_items.json", {"last_updated": _iso(now_ts).replace("Z", "")})
        _write_json(state_dir / "dashboard_status.json", {"timestamp": _iso(now_ts)})
        _write_json(state_dir / "terminal_state.json", {"terminals": {}})

    def test_old_parked_artifact_reads_parked_with_age_and_reason_and_does_not_block(self, tmp_path, monkeypatch):
        _clean_env(monkeypatch)
        t0_dir = _make_terminal_project(tmp_path)
        state_dir = _state_dir(tmp_path, monkeypatch)
        self._fresh_state(state_dir)
        old_ts = datetime.now(timezone.utc) - timedelta(days=98)
        _write_json(state_dir / "dashboard_status.json", {"timestamp": _iso(old_ts)})

        ctx = _run_hook(t0_dir, dict(os.environ), _stage_hook(tmp_path, self.PARKED))["hookSpecificOutput"]["additionalContext"]

        assert "[PARKED] dashboard_status: age 98 days — " in ctx, ctx
        assert "producer parked by operator decision" in ctx, ctx
        assert "[STALE] dashboard_status" not in ctx, ctx
        assert "BLOCKED" not in ctx, ctx
        header = next(line for line in ctx.splitlines() if line.startswith("STATE FRESHNESS"))
        assert header.startswith("STATE FRESHNESS: young (PARKED"), header
        assert "PARKED" in header, "the header must say parked artifacts are excluded, not claim nothing is old"

    def test_missing_parked_artifact_reads_parked_not_missing(self, tmp_path, monkeypatch):
        _clean_env(monkeypatch)
        t0_dir = _make_terminal_project(tmp_path)
        state_dir = _state_dir(tmp_path, monkeypatch)
        self._fresh_state(state_dir)
        (state_dir / "dashboard_status.json").unlink()

        ctx = _run_hook(t0_dir, dict(os.environ), _stage_hook(tmp_path, self.PARKED))["hookSpecificOutput"]["additionalContext"]

        assert "[PARKED] dashboard_status: not found — " in ctx, ctx
        assert "[missing] dashboard_status" not in ctx, ctx
        assert "BLOCKED" not in ctx, ctx

    def test_parked_does_not_hide_a_real_stale_artifact(self, tmp_path, monkeypatch):
        """open_items.json is NOT parked: 88 days old must still be STALE
        and must still block, with the parked line shown beside it."""
        _clean_env(monkeypatch)
        t0_dir = _make_terminal_project(tmp_path)
        state_dir = _state_dir(tmp_path, monkeypatch)
        self._fresh_state(state_dir)
        _write_json(
            state_dir / "open_items.json",
            {"last_updated": _iso(datetime.now(timezone.utc) - timedelta(days=88))},
        )
        _write_json(
            state_dir / "dashboard_status.json",
            {"timestamp": _iso(datetime.now(timezone.utc) - timedelta(days=98))},
        )

        ctx = _run_hook(t0_dir, dict(os.environ), _stage_hook(tmp_path, self.PARKED))["hookSpecificOutput"]["additionalContext"]

        assert "STATE FRESHNESS: BLOCKED" in ctx, ctx
        assert "[STALE] open_items: age 88 days" in ctx, ctx
        assert "[PARKED] dashboard_status: age 98 days" in ctx, ctx


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
