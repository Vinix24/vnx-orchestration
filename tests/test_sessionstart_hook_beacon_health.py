#!/usr/bin/env python3
"""tests/test_sessionstart_hook_beacon_health.py — D3b (absence-is-loud): the
SessionStart hook surfaces component beacon health so a human sees it without
opening anything.

Defect this closes: `scripts/lib/health_beacon.all_beacons()` /
`beacon_summary()` already aggregate every component's heartbeat correctly,
but none of the five pre-existing readers
(scripts/build_t0_state.py, the dashboard server's health and subsystems
API modules (removed in O1b), vnx_cli/commands/subsystems.py,
vnx_cli/commands/doctor.py — plus scripts/health_check.py, a sixth this test
file's own measurement found the plan's table had missed) sit in a human's
path at the moment it matters. Two live behind a dashboard nobody has open,
two behind a CLI nobody is running, and the build_t0_state.py projection
(t0_state.json) is only as fresh as its own refresh hook — which is a
separate, unmerged concern (D1).

hooks/sessionstart.sh fires on every session, for every T0 terminal, without
the human doing anything extra. This test drives the REAL hook (bash) against
a fixture beacon store (never the live project store — the live store moves
under a test's feet, see the D3b dispatch's "rood-voor-tests draaien op een
FIXTURE-store" rule) and asserts a non-ok beacon is visible in the injected
additionalContext.

Isolation: VNX_DATA_HOME is redirected to a tmp_path, exactly like
tests/test_sessionstart_hook_central_store.py — the whole point is exercising
the same "no repo-local state, central-store resolution" path production
hits, without ever touching this repo's own .vnx-data or the developer's
live ~/.vnx-data/<project>/ store.

Regression guard included: the number of *.py files calling
health_beacon.all_beacons()/beacon_summary() outside tests/ must not grow —
this hook shells out to the EXISTING scripts/health_check.py CLI rather than
importing health_beacon() directly.

D3b2 fix-forward: `.claude/vnx-system/` is also excluded from that guard's
grep. CI's own VNX CI workflow rsyncs the whole repo into that directory
(`rsync -a --exclude '.git' --exclude '.claude' ./
"$GITHUB_WORKSPACE/.claude/vnx-system/"`) before running these tests, so on
CI it holds a full second copy of every caller in the baseline below. Those
are not additional call sites of the fabric -- they are copies of the ones
already counted at repo root -- so counting them would double the number on
every CI run while a local run (no rollout copy) still saw the true count.

OI-1594 fix-forward, two more defects in the same guard: (1) the grep matched
*mentions* of the function names — a docstring or comment referencing
`all_beacons()`/`beacon_summary()` counted the same as an actual call, which
is why landing scripts/lib/beacon_register.py (a docstring mention only)
turned this guard red on the very commit that introduced it. Replaced with
an AST scan for real `ast.Call` nodes. (2) the grep never excluded
`.vnx-data/` — a worktree nested inside the repo (this project's normal
local layout, see `.vnx-data/worktrees/`) doubled the count the same way
`.claude/vnx-system/` did on CI. Added to the exclusion set alongside
`tests` and `.claude`.

OI-1597 fix-forward, the same guard a third time: T0 measured 11 real call
sites against the actual repo tree (not a report) on the same commit that
added `.vnx-data` to the exclusion list — a fourth copy, `build/` (a local
`pip install -e`/`setup.py build` artifact, 658 .py files, gitignored at
`.gitignore:75`), was present on the machine that measured it and wasn't on
the namelist. The namelist is provably never complete: `.venv`, `dist`,
`node_modules`, a second worktree location all break it the same way. It is
replaced by a PROPERTY instead of a fourth name: only *git-tracked* .py
files are scanned (`git ls-files -- '*.py'`), plus the pre-existing `tests/`
carve-out (tests legitimately reference these functions in test code, which
is not a "call site" the fabric ships). `.claude/vnx-system/`, `.vnx-data/`
and `build/` all disappear from the count for the same underlying reason —
none of them is ever `git add`-ed — instead of three separate reasons that
each needed its own name on a list. A tree that is not a git work tree, or
a machine without `git`, fails CLOSED with a `RuntimeError` naming the
problem, rather than silently falling back to a namelist that reintroduces
the exact defect being fixed.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

import wheel_build_lock as wbl
from conftest import RepoPythonCensus, repo_python_census
from wheel_source_copy import copy_checkout

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "hooks" / "sessionstart.sh"
LIB = REPO / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import vnx_paths  # noqa: E402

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


def _run_hook(cwd: Path, env: dict) -> dict:
    r = subprocess.run(
        ["bash", str(HOOK)],
        capture_output=True, text=True, cwd=str(cwd), env=env, timeout=10,
    )
    assert r.returncode == 0, f"hook must exit 0: rc={r.returncode}\nstdout={r.stdout}\nstderr={r.stderr}"
    return json.loads(r.stdout)


def _write_beacon(data_dir: Path, component: str, status: str, age_seconds: float = 0.0,
                   expected_interval_seconds: float | None = 86400) -> None:
    health_dir = data_dir / "health"
    health_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    payload = {
        "component": component,
        "last_run_ts": int(now - age_seconds),
        "last_run_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - age_seconds)),
        "status": status,
        "details": {},
        "expected_interval_seconds": expected_interval_seconds,
    }
    (health_dir / f"{component}.json").write_text(json.dumps(payload), encoding="utf-8")


def _context_with_index(tmp_path: Path, monkeypatch, index_text: str) -> str:
    """Run the hook from a T0 terminal whose t0_index.json holds `index_text`."""
    _clean_env(monkeypatch)
    t0_dir = _make_terminal_project(tmp_path)
    data = tmp_path / "vnx-data"
    (data / "state").mkdir(parents=True)
    (data / "state" / "t0_index.json").write_text(index_text, encoding="utf-8")
    env = {**os.environ, "PROJECT_ROOT": str(tmp_path / "project"), "VNX_HOME": str(REPO),
           "VNX_DATA_DIR": str(data), "VNX_DATA_DIR_EXPLICIT": "1", "VNX_SKIP_PROJECT_HOOK": "0",
           "VNX_SILENT_DEGRADED": "1", "VNX_PROJECT_ID": "proj", "HOME": str(tmp_path / "home")}
    return _run_hook(t0_dir, env)["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(
    "status, shown", [("silent", True), ("off", True), ("unmeasured", True), ("ok", False), (None, False)]
)
def test_the_session_start_shows_the_review_silence_line(tmp_path, monkeypatch, status, shown):
    index = {"review_silence": {"status": status, "line": "reviews: invented line"}} if status else {}
    ctx = _context_with_index(tmp_path, monkeypatch, json.dumps(index))
    assert ("reviews: invented line" in ctx) is shown, ctx


@pytest.mark.parametrize("status, shown", [("ending", True), ("ended", True), ("good", False), ("unseen", False), (None, False)])
def test_the_session_start_shows_the_login_line(tmp_path, monkeypatch, status, shown):
    index = {"logins": {"status": status, "line": "logins: invented line"}} if status else {}
    ctx = _context_with_index(tmp_path, monkeypatch, json.dumps(index))
    assert ("logins: invented line" in ctx) is shown, ctx


def test_an_index_that_is_no_json_gives_no_review_line(tmp_path, monkeypatch):
    text = '{"review_silence": {"status": "silent", "line": "reviews: invented line"'
    assert "reviews: invented line" not in _context_with_index(tmp_path, monkeypatch, text)


def test_the_review_line_arrives_unchanged(tmp_path, monkeypatch):
    line = 'reviews: a "quoted" part, a back\\slash and $HOME'
    index = {"review_silence": {"status": "silent", "line": line}}
    assert line in _context_with_index(tmp_path, monkeypatch, json.dumps(index))


def _processor_context(tmp_path: Path, hook: Path = HOOK, pid: int | None = None) -> str:
    """The hook's text for a heartbeat of `pid` (None: no heartbeat), with times blanked."""
    t0 = tmp_path / "project" / ".claude" / "terminals" / "T0"
    t0.mkdir(parents=True, exist_ok=True)
    (tmp_path / "project" / ".vnx").mkdir(exist_ok=True)
    state = tmp_path / "vnx-data" / "state"
    state.mkdir(parents=True, exist_ok=True)
    heartbeat = state / "receipt_processor_heartbeat.json"
    heartbeat.unlink(missing_ok=True)
    if pid:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        heartbeat.write_text(json.dumps({"schema": 1, "pid": pid, "started_at": stamp,
                                         "updated_at": stamp, "last_progress_at": stamp}), encoding="utf-8")
    env = {**os.environ, "VNX_HOME": str(REPO), "VNX_DATA_DIR": str(state.parent), "VNX_STATE_DIR": str(state),
           "VNX_DATA_DIR_EXPLICIT": "1", "VNX_PROJECT_ID": "proj", "HOME": str(tmp_path / "home")}
    r = subprocess.run(["bash", str(hook)], capture_output=True, text=True, cwd=str(t0), env=env, timeout=30)
    assert r.returncode == 0, r.stderr
    return re.sub(r"age \d+\w*", "age N", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])


def test_a_dead_processor_adds_one_line_above_beacon_health(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    dead = _processor_context(tmp_path, pid=proc.pid)
    absent = _processor_context(tmp_path)
    fresh = _processor_context(tmp_path, pid=os.getpid())
    lines = dead.split("\n")
    (index,) = [i for i, text in enumerate(lines) if text.startswith("Receipt processor DEAD")]
    assert lines[index + 1].lower().startswith("beacon health"), dead
    assert "\n".join(lines[:index] + lines[index + 1:]) == fresh == absent
    assert "Receipt processor" not in fresh


@pytest.mark.parametrize("module", [
    None, "x = 1\n", "# --state-dir\nraise RuntimeError\n", "# --state-dir\nimport time\ntime.sleep(60)\n",
], ids=["missing", "without-command-line", "fails", "hangs"])
def test_a_module_that_cannot_answer_says_so_and_the_start_goes_on(tmp_path, monkeypatch, module):
    _clean_env(monkeypatch)
    fabric = tmp_path / "fabric"
    (fabric / "scripts" / "lib").mkdir(parents=True)
    (fabric / "hooks").mkdir()
    for source in (REPO / "scripts", LIB):
        for entry in source.iterdir():
            if entry.name not in ("lib", "processor_liveness.py"):
                (fabric / entry.relative_to(REPO)).symlink_to(entry)
    if module is not None:
        (fabric / "scripts" / "lib" / "processor_liveness.py").write_text(module, encoding="utf-8")
    hook = fabric / "hooks" / "sessionstart.sh"
    hook.write_text(HOOK.read_text(encoding="utf-8"), encoding="utf-8")
    ctx = _processor_context(tmp_path, hook=hook)
    assert ctx.count("Receipt processor: NOT MEASURED (code processor_liveness_unknown)") == 1, ctx
    assert "Producer freshness" in ctx or "PRODUCER FRESHNESS" in ctx, ctx


class TestBeaconHealthDigest:
    def test_fail_beacon_surfaces_in_sessionstart_context(self, tmp_path, monkeypatch):
        """The named consumer (Klaar-wanneer #1): a fail beacon must appear in
        the SessionStart additionalContext without the human opening anything."""
        _clean_env(monkeypatch)
        t0_dir = _make_terminal_project(tmp_path)
        monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "vnx-data-home"))
        env = dict(os.environ)

        data_dir = Path(vnx_paths.resolve_paths()["VNX_DATA_DIR"])
        _write_beacon(data_dir, "t0_state_builder", status="fail", age_seconds=3600)

        out = _run_hook(t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "[fail] t0_state_builder" in ctx, ctx
        assert "Beacon health:" in ctx, ctx
        assert "1 NOT ok" in ctx, ctx

    def test_stale_beacon_surfaces_even_though_it_self_reported_ok(self, tmp_path, monkeypatch):
        """A beacon older than its own expected_interval_seconds is
        classified 'stale' by all_beacons() regardless of the status it
        wrote — the hook must show the DERIVED health, not the self-reported
        one."""
        _clean_env(monkeypatch)
        t0_dir = _make_terminal_project(tmp_path)
        monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "vnx-data-home"))
        env = dict(os.environ)

        data_dir = Path(vnx_paths.resolve_paths()["VNX_DATA_DIR"])
        # Wrote "ok" 64.6 days ago with a 1-day expected interval — the exact
        # learning_loop scenario measured in the D3a/D3b plan.
        _write_beacon(
            data_dir, "learning_loop", status="ok",
            age_seconds=64.6 * 86400, expected_interval_seconds=86400,
        )

        out = _run_hook(t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "[stale] learning_loop" in ctx, ctx

    def test_all_ok_says_so_explicitly(self, tmp_path, monkeypatch):
        """A healthy fleet must say 'all ok', not stay silent — silence here
        would be indistinguishable from 'beacon health unavailable'."""
        _clean_env(monkeypatch)
        t0_dir = _make_terminal_project(tmp_path)
        monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "vnx-data-home"))
        env = dict(os.environ)

        data_dir = Path(vnx_paths.resolve_paths()["VNX_DATA_DIR"])
        _write_beacon(data_dir, "phantom_guard", status="ok", age_seconds=10)

        out = _run_hook(t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "Beacon health: 1 components, all ok" in ctx, ctx

    def test_not_enrolled_door_audit_gives_no_line(self, tmp_path, monkeypatch):
        """OI-3500: the audit's own `not_enrolled` answer replaces the old verdict the digest kept reporting."""
        _clean_env(monkeypatch)
        monkeypatch.syspath_prepend(str(REPO / "scripts"))
        import backfill_pr_merged_receipts as audit
        t0_dir = _make_terminal_project(tmp_path)
        monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "vnx-data-home"))
        data_dir = Path(vnx_paths.resolve_paths()["VNX_DATA_DIR"])
        _write_beacon(data_dir, "door_audit", status="fail", age_seconds=44 * 86400, expected_interval_seconds=172800)
        old = _run_hook(t0_dir, dict(os.environ))["hookSpecificOutput"]["additionalContext"]
        assert "[stale] door_audit" in old, old

        assert audit._answer_not_enrolled(data_dir.name, tmp_path, "no door check", False)[0] == "not_enrolled"
        ctx = _run_hook(t0_dir, dict(os.environ))["hookSpecificOutput"]["additionalContext"]
        assert "] door_audit" not in ctx and "Beacon health: 1 components, all ok" in ctx, ctx

    def test_zero_beacons_is_a_third_state_not_silent_ok(self, tmp_path, monkeypatch):
        """Niet-gemeten is een derde tak: zero beacons found must not read as
        'all ok' — it must say it cannot distinguish never-ran from
        nothing-to-report."""
        _clean_env(monkeypatch)
        t0_dir = _make_terminal_project(tmp_path)
        monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "vnx-data-home-empty"))
        env = dict(os.environ)

        out = _run_hook(t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "0 component beacons found" in ctx, ctx
        assert "all ok" not in ctx, ctx

    def test_hook_is_valid_bash(self):
        result = subprocess.run(["bash", "-n", str(HOOK)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


class TestBeaconHealthDigestExpectedAndParked:
    """C2a: hooks/sessionstart.sh now resolves beacon_register.py's
    expected_component_names()/parked_component_names() (in the SAME
    python subprocess that already resolves VNX_STATE_DIR/VNX_DATA_DIR
    above) and forwards them to health_check.py as --expected/--parked.

    That resolution is CWD-anchored (beacon_register.py's own
    project_root.resolve_project_root() is CWD-first, no __file__ anchor —
    see its docstring), so it only succeeds when the hook runs from inside
    a real git checkout. The other tests in this file run the hook from a
    synthetic tmp_path project with no .git at all (by design — they only
    need DATA isolation, not a real scripts/lib) which makes the try/except
    around that resolution swallow a RuntimeError and fall back to empty
    --expected/--parked, i.e. old behavior. These tests instead run the
    hook from THIS repo's own .claude/terminals/T0 (real git checkout, so
    project-root/beacon_register resolution succeeds) while still fully
    isolating DATA via VNX_DATA_HOME -- never touching this repo's own
    .vnx-data or the developer's live ~/.vnx-data/<project>/ store.
    """

    def test_parked_component_is_excluded_from_the_not_ok_list(self, tmp_path, monkeypatch):
        """The exact learning_loop/intelligence_daemon shape (golf C
        operator decision): stale-by-age but parked, so it must not surface
        as [stale] anymore."""
        _clean_env(monkeypatch)
        real_t0_dir = REPO / ".claude" / "terminals" / "T0"
        monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "vnx-data-home"))
        env = dict(os.environ)

        data_dir = Path(vnx_paths.resolve_paths()["VNX_DATA_DIR"])
        _write_beacon(
            data_dir, "learning_loop", status="ok",
            age_seconds=64.6 * 86400, expected_interval_seconds=86400,
        )

        out = _run_hook(real_t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "[stale] learning_loop" not in ctx, ctx
        assert "[parked] learning_loop" not in ctx, (
            "parked is excluded from the bad-list entirely, not relisted under a new label: " + ctx
        )

    def test_self_learning_loop_subsystem_beacon_is_excluded_from_the_not_ok_list(
        self, tmp_path, monkeypatch,
    ):
        """Operator decision 2026-09-24: intelligence-self-learning-loop (the
        subsystem beacon subsystem_health.aggregate() writes since #1903) measures
        the learning loop parked on 2026-09-09. Older than its one-day interval it
        must not surface as [stale]."""
        _clean_env(monkeypatch)
        real_t0_dir = REPO / ".claude" / "terminals" / "T0"
        monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "vnx-data-home"))
        env = dict(os.environ)

        data_dir = Path(vnx_paths.resolve_paths()["VNX_DATA_DIR"])
        _write_beacon(
            data_dir, "intelligence-self-learning-loop", status="ok",
            age_seconds=2 * 86400, expected_interval_seconds=86400,
        )

        out = _run_hook(real_t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "[stale] intelligence-self-learning-loop" not in ctx, ctx
        assert "intelligence-self-learning-loop" not in ctx, (
            "parked is excluded from the bad-list entirely, not relisted under a new label: " + ctx
        )

    def test_self_learning_loop_subsystem_beacon_that_fails_still_surfaces(
        self, tmp_path, monkeypatch,
    ):
        """Parking suppresses silence, not a defect: a fresh status=fail stays loud."""
        _clean_env(monkeypatch)
        real_t0_dir = REPO / ".claude" / "terminals" / "T0"
        monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "vnx-data-home"))
        env = dict(os.environ)

        data_dir = Path(vnx_paths.resolve_paths()["VNX_DATA_DIR"])
        _write_beacon(
            data_dir, "intelligence-self-learning-loop", status="fail",
            age_seconds=60, expected_interval_seconds=86400,
        )

        out = _run_hook(real_t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "[fail] intelligence-self-learning-loop" in ctx, ctx

    def test_expected_component_that_never_wrote_surfaces_as_absent(self, tmp_path, monkeypatch):
        """fleet_role_drift's real shape: an ast-registered writer that has
        never once produced a beacon file -- invisible before this PR's
        --expected wiring, now surfaces by name."""
        _clean_env(monkeypatch)
        real_t0_dir = REPO / ".claude" / "terminals" / "T0"
        monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "vnx-data-home"))
        env = dict(os.environ)

        out = _run_hook(real_t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "[absent] fleet_role_drift" in ctx, ctx

    def test_event_driven_component_that_never_wrote_is_not_absent(self, tmp_path, monkeypatch):
        """cleanup_worker_exit passes ``expected_interval_seconds=None``: it
        writes when a worker exits, so no beacon yet is not a finding. The
        periodic fleet_role_drift next to it stays absent."""
        _clean_env(monkeypatch)
        real_t0_dir = REPO / ".claude" / "terminals" / "T0"
        monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "vnx-data-home"))
        env = dict(os.environ)

        out = _run_hook(real_t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "[absent] cleanup_worker_exit" not in ctx, ctx
        assert "[absent] fleet_role_drift" in ctx, ctx

    def test_event_driven_component_with_a_failing_beacon_still_surfaces(self, tmp_path, monkeypatch):
        """Only the silence stops being an alarm; a real failure stays loud."""
        _clean_env(monkeypatch)
        real_t0_dir = REPO / ".claude" / "terminals" / "T0"
        monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "vnx-data-home"))
        env = dict(os.environ)

        data_dir = Path(vnx_paths.resolve_paths()["VNX_DATA_DIR"])
        _write_beacon(
            data_dir, "cleanup_worker_exit", status="fail", age_seconds=60,
            expected_interval_seconds=None,
        )

        out = _run_hook(real_t0_dir, env)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "[fail] cleanup_worker_exit" in ctx, ctx


_CALL_SITE_TARGETS = frozenset({"all_beacons", "beacon_summary"})
_CALL_SITE_EXCLUDE_DIRS = frozenset({"tests"})


def _find_call_sites(
    root: Path, exclude_dirs: frozenset[str] = _CALL_SITE_EXCLUDE_DIRS,
    *, census: RepoPythonCensus | None = None,
) -> set[str]:
    """AST scan for real `ast.Call` nodes targeting `all_beacons`/
    `beacon_summary`, over the git-tracked `.py` files rooted at `root`.

    A name that only appears in a docstring or a comment is not a call
    site — the grep this replaces could not tell the two apart (OI-1594).
    Matches on the bare function name, whether called directly
    (`all_beacons(...)`) or via attribute access
    (`health_beacon.all_beacons(...)`), which is exactly what the
    dispatch's literal `beacon_summary\\|all_beacons` grep pattern matched
    too — this only narrows *which* matches count, not what they match on.

    The tree of each tracked file comes from the shared `repo_python_census`
    (the session fixture's census when the caller passes one, else a fresh
    census over `root`); an unparseable or non-UTF-8 file still raises a clean
    `AssertionError` naming it (OI-1597 advisory).
    """
    census = census if census is not None else repo_python_census(root)
    found: set[str] = set()
    for rel, entry in census.entries().items():
        if any(part in exclude_dirs for part in Path(rel).parts[:-1]):
            continue
        try:
            tree = entry.tree
        except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
            raise AssertionError(
                f"cannot parse {rel} while scanning for beacon call sites: {exc}"
            ) from exc
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            else:
                continue
            if name in _CALL_SITE_TARGETS:
                found.add("./" + str(rel))
    return found


class TestCallSiteCountDoesNotGrow:
    """D3b Klaar-wanneer #2: "Het aantal wachters is niet gegroeid" has a
    count rule — originally the dispatch's own prescribed command, run
    verbatim:

        grep -rn "beacon_summary\\|all_beacons" --include='*.py' . \\
            --exclude-dir=tests | cut -d: -f1 | sort -u

    The dispatch states this measured 5 files before this PR. Re-measured
    here rather than trusted (per this fase's own working rule: a number
    from a handoff is a claim, not a measurement) — it is actually 10, not
    5: the dispatch's own count (and the D3a plan table it draws from) only
    counted real `all_beacons(...)`/`beacon_summary(...)` call sites (and
    even then missed scripts/health_check.py — 6 real callers, not 5).
    scripts/lib/effectiveness_probe.py and
    scripts/lib/report_to_receipt_converter.py mention the function names in
    a docstring/comment with no call, and scripts/ledger_health.py and
    scripts/lib/health_beacon.py (the aggregator's own definition) round out
    the other 4. The literal command the dispatch gives counts all of them.

    This PR must not add a file to that set. It doesn't: the beacon digest
    lives in hooks/sessionstart.sh, a .sh file the --include='*.py' filter
    never sees, regardless of what it shells out to.

    D3b2 fix-forward: `--exclude-dir=.claude` is added to the dispatch's
    literal command. `.claude/vnx-system/` is a rolled-out COPY of this
    repo's fabric (see the module docstring), not a second source tree.
    VNX CI's own workflow rsyncs the whole repo into it before the test
    suite runs, so on CI every path in _BASELINE below also exists a second
    time under `./.claude/vnx-system/...`, doubling the matched set to 20
    without a single new caller. A run on a checkout that never had that
    rollout (a plain local clone) would still see 10 and pass, which is
    exactly why this only broke on CI and not locally: the grep's answer
    depended on which environment it ran in, not on the code it counted.
    Excluding `.claude` makes both environments agree.

    OI-1594 fix-forward, replacing the grep with `_find_call_sites`: the
    grep-based guard went red on the very commit that introduced it
    (scripts/lib/beacon_register.py, landed one commit earlier), for a name
    it only mentions in two docstrings, never calls. Text-matching cannot
    tell "the name appears" from "the name is called" apart; an AST scan
    for `ast.Call` nodes can. Re-running that scan drops the baseline from
    10 to 7: scripts/lib/beacon_register.py,
    scripts/lib/effectiveness_probe.py,
    scripts/lib/report_to_receipt_converter.py, and
    scripts/ledger_health.py all mention `all_beacons`/`beacon_summary` in
    a docstring or comment with zero real calls, and drop out. The
    remaining 7 (the dashboard server's health and subsystems API modules,
    scripts/build_t0_state.py, scripts/health_check.py,
    scripts/lib/health_beacon.py — its own `beacon_summary()` calls
    `all_beacons()` internally — vnx_cli/commands/doctor.py,
    vnx_cli/commands/subsystems.py) each contain a genuine
    `all_beacons(...)`/`beacon_summary(...)` call. O1b (dlv-67c83d4cb2dd)
    removed the dashboard server and with it the first two: the baseline is
    5.

    Second defect fixed at the time: the exclusion set gained `.vnx-data`,
    alongside `tests` and `.claude`. A worktree nested under
    `.vnx-data/worktrees/` is this project's normal local layout (this
    file's own worktree is one), not an exception — the same class of
    double-count `.claude/vnx-system/` caused on CI, just triggered locally
    instead.

    That earlier fix-forward left an open design question for the operator,
    deliberately not decided there: keep the guard a fixed namelist, or
    make it a property. OI-1597 answers it. T0 measured 11 call sites
    against the real repo tree with a fourth copy present — `build/`, a
    local `pip install -e`/`setup.py build` artifact (658 .py files,
    gitignored) — that the namelist didn't cover. A namelist is provably
    never complete: `.venv`, `dist`, `node_modules`, a second worktree
    location all break it the same way `build/` did. The exclusion set is
    now just `{"tests"}` (tests legitimately reference these functions in
    test code, which isn't a "call site" the fabric ships); everything else
    is decided by `git ls-files` — `.claude/vnx-system/`, `.vnx-data/` and
    `build/` all drop out because none of them is ever `git add`-ed, not
    because a name matched.
    """

    _BASELINE = {
        "./scripts/analysis/state_truth_audit.py",
        "./scripts/build_t0_state.py",
        "./scripts/health_check.py",
        "./scripts/lib/health_beacon.py",
        "./vnx_cli/commands/doctor.py",
        "./vnx_cli/commands/subsystems.py",
    }

    def test_call_site_count_matches_baseline(self, repo_python_census):
        matched = _find_call_sites(REPO, census=repo_python_census)
        assert matched == self._BASELINE, (
            f"caller set changed: added={matched - self._BASELINE}, "
            f"removed={self._BASELINE - matched}"
        )

    def test_call_site_count_is_unchanged_with_a_build_artifact_present(self, tmp_path, monkeypatch):
        """The artifact goes into a copy of the tracked files, never into this checkout."""
        root = copy_checkout(tmp_path / "copy", "*.py")
        _git_init(root)
        _git_add(root, ".")
        monkeypatch.setattr(sys.modules[__name__], "REPO", root)
        monkeypatch.setattr(wbl, "DEFAULT_LOCK_PATH", root / "build" / ".wheel-build.lock")
        self._assert_build_artifact_ignored(repo_python_census(root))

    def _assert_build_artifact_ignored(self, census):
        """OI-1597: `build/` is a local `pip install -e`/`setup.py build`
        artifact — gitignored (`.gitignore:75`), absent on CI and on a
        fresh clone, but present on any machine that ever built the
        package, where it mirrors this repo's own source tree 1:1. Proves
        the property directly on the real repo: a genuine call site placed
        under `build/` must not move the count, because `build/` is never
        git-tracked.
        """
        # Serialize the entire artifact window with wheel builds. The lock creates
        # build/ and owns its persistent lock file; only our marker is ours to remove.
        with wbl.wheel_build_lock():
            marker = REPO / "build" / "oi1597_build_artifact_marker.py"
            try:
                marker.write_text(
                    "from health_beacon import all_beacons\nall_beacons(x)\n", encoding="utf-8",
                )
                matched = _find_call_sites(REPO, census=census)
                assert matched == self._BASELINE, (
                    f"a build/ artifact changed the caller set: "
                    f"added={matched - self._BASELINE}, removed={self._BASELINE - matched}"
                )
            finally:
                marker.unlink(missing_ok=True)


def _rmdir_naming_foreign_entries(directory: Path) -> None:
    """``rmdir`` that names whatever else wrote into the directory when it is not empty.

    CI Profile A failed with ``[Errno 39] Directory not empty: .../build``: a
    writer other than this test put an entry into ``build/`` between its ``mkdir``
    and its ``rmdir``. Nothing is deleted here (the entry is not ours); the
    failure lists the entries so the writer can be traced.
    """
    try:
        directory.rmdir()
    except OSError as exc:
        foreign = sorted(entry.name for entry in directory.iterdir()) if directory.is_dir() else []
        raise AssertionError(
            f"could not remove {directory} ({exc}); entries written by something other "
            f"than this test: {foreign}"
        ) from exc


class TestBuildArtifactWheelLock:
    @pytest.mark.parametrize("pre_existing", [False, True])
    @pytest.mark.parametrize("count_matches", [True, False])
    def test_lock_file_arriving_during_the_scan_is_kept(
        self, tmp_path, monkeypatch, pre_existing, count_matches,
    ):
        """Reproduce the mkdir/scan/rmdir interleaving without timing sleeps."""
        _git_init(tmp_path)
        caller = tmp_path / "caller.py"
        caller.write_text("all_beacons(x)\n", encoding="utf-8")
        _git_add(tmp_path, caller.name)
        census = repo_python_census(tmp_path)
        lock_path = tmp_path / "build" / ".wheel-build.lock"
        foreign = lock_path.parent / "bdist.linux-x86_64"
        if pre_existing:
            foreign.mkdir(parents=True)
            (foreign / "caller.py").write_bytes(caller.read_bytes())
        original_scan = _find_call_sites
        lock_inodes = []
        probes = []

        def scan_with_lock_file(root, *, census):
            assert (root / "build" / "oi1597_build_artifact_marker.py").is_file()
            # A wheel worker opens this file before trying to acquire its flock.
            with lock_path.open("a+"):
                lock_inodes.append(lock_path.stat().st_ino)
                probes.append(subprocess.run(
                    [sys.executable, "-c",
                     "import fcntl, sys; "
                     "handle = open(sys.argv[1], 'a+'); "
                     "fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)",
                     str(lock_path)],
                    capture_output=True, text=True, timeout=15,
                ))
                return original_scan(root, census=census)

        monkeypatch.setattr(sys.modules[__name__], "REPO", tmp_path)
        monkeypatch.setattr(sys.modules[__name__], "_find_call_sites", scan_with_lock_file)
        monkeypatch.setattr(wbl, "DEFAULT_LOCK_PATH", lock_path)
        guard = TestCallSiteCountDoesNotGrow()
        monkeypatch.setattr(guard, "_BASELINE", {"./caller.py"} if count_matches else set())
        if count_matches:
            guard._assert_build_artifact_ignored(census)
        else:
            with pytest.raises(AssertionError, match="a build/ artifact changed the caller set"):
                guard._assert_build_artifact_ignored(census)

        assert lock_inodes == [lock_path.stat().st_ino]
        assert len(probes) == 1
        assert probes[0].returncode == 1, probes[0].stdout + probes[0].stderr
        assert "BlockingIOError" in probes[0].stderr
        expected = {lock_path, foreign} if pre_existing else {lock_path}
        assert set(lock_path.parent.iterdir()) == expected
        if pre_existing:
            assert (foreign / "caller.py").read_bytes() == caller.read_bytes()
        with wbl.wheel_build_lock(lock_path, timeout=0):
            assert lock_path.stat().st_ino == lock_inodes[0]


class TestRmdirNamingForeignEntries:
    def test_an_empty_directory_is_removed(self, tmp_path):
        target = tmp_path / "build"
        target.mkdir()
        _rmdir_naming_foreign_entries(target)
        assert not target.exists()

    def test_a_foreign_entry_is_named_and_kept(self, tmp_path):
        target = tmp_path / "build"
        target.mkdir()
        (target / "bdist.linux-x86_64").mkdir()
        with pytest.raises(AssertionError, match=r"bdist\.linux-x86_64"):
            _rmdir_naming_foreign_entries(target)
        assert (target / "bdist.linux-x86_64").is_dir()

    def test_a_missing_directory_stays_a_failure(self, tmp_path):
        with pytest.raises(AssertionError, match=r"could not remove"):
            _rmdir_naming_foreign_entries(tmp_path / "absent")

    def test_the_lock_file_does_not_hide_a_foreign_entry(self, tmp_path):
        target = tmp_path / "build"
        with wbl.wheel_build_lock(target / ".wheel-build.lock") as lock_path:
            foreign = target / "bdist.linux-x86_64"
            foreign.mkdir()
            with pytest.raises(AssertionError, match=r"bdist\.linux-x86_64"):
                _rmdir_naming_foreign_entries(target)
            assert set(target.iterdir()) == {lock_path, foreign}


def _git_init(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=str(root), check=True)


def _git_add(root: Path, *relative_paths: str) -> None:
    subprocess.run(["git", "add", "--", *relative_paths], cwd=str(root), check=True)


class TestCallSiteGuardCanActuallyFail:
    """A wachter die niet kan falen, faalt stil. `_find_call_sites` is
    exercised directly against isolated fixture trees (never the real repo)
    so this guard's *mechanism* is proven, not just today's baseline.

    OI-1597: the mechanism is now git-trackedness, not a directory
    namelist, so each fixture tree is its own throwaway git repo
    (`_git_init`) and a file only counts as a call site once it's
    `git add`-ed (`_git_add`). A file left un-added models exactly what
    `.claude/vnx-system/`, `.vnx-data/` and `build/` are in the real repo:
    present on disk, never in the index.
    """

    def test_a_real_new_caller_turns_the_assertion_red(self, tmp_path):
        _git_init(tmp_path)
        (tmp_path / "existing.py").write_text(
            "from health_beacon import all_beacons\nall_beacons(x)\n", encoding="utf-8",
        )
        _git_add(tmp_path, "existing.py")
        baseline = _find_call_sites(tmp_path)

        (tmp_path / "new_caller.py").write_text(
            "from health_beacon import beacon_summary\nbeacon_summary(x)\n", encoding="utf-8",
        )
        _git_add(tmp_path, "new_caller.py")
        matched = _find_call_sites(tmp_path)

        assert matched != baseline
        with pytest.raises(AssertionError):
            assert matched == baseline

    def test_a_docstring_mention_in_a_new_file_does_not_trip_it(self, tmp_path):
        _git_init(tmp_path)
        (tmp_path / "existing.py").write_text(
            "from health_beacon import all_beacons\nall_beacons(x)\n", encoding="utf-8",
        )
        _git_add(tmp_path, "existing.py")
        baseline = _find_call_sites(tmp_path)

        (tmp_path / "mentions_only.py").write_text(
            '"""Eventually calls all_beacons() and beacon_summary()."""\n'
            "# see all_beacons for details\n",
            encoding="utf-8",
        )
        _git_add(tmp_path, "mentions_only.py")
        matched = _find_call_sites(tmp_path)

        assert matched == baseline

    def test_a_hit_under_vnx_data_does_not_trip_it(self, tmp_path):
        _git_init(tmp_path)
        (tmp_path / "existing.py").write_text(
            "from health_beacon import all_beacons\nall_beacons(x)\n", encoding="utf-8",
        )
        _git_add(tmp_path, "existing.py")
        baseline = _find_call_sites(tmp_path)

        nested = tmp_path / ".vnx-data" / "worktrees" / "dispatch-example" / "scripts"
        nested.mkdir(parents=True)
        (nested / "build_t0_state.py").write_text(
            "from health_beacon import beacon_summary\nbeacon_summary(x)\n", encoding="utf-8",
        )
        # Never git add-ed — .vnx-data/ is gitignored in the real repo.
        matched = _find_call_sites(tmp_path)

        assert matched == baseline

    def test_a_hit_under_claude_does_not_trip_it(self, tmp_path):
        _git_init(tmp_path)
        (tmp_path / "existing.py").write_text(
            "from health_beacon import all_beacons\nall_beacons(x)\n", encoding="utf-8",
        )
        _git_add(tmp_path, "existing.py")
        baseline = _find_call_sites(tmp_path)

        nested = tmp_path / ".claude" / "vnx-system" / "scripts"
        nested.mkdir(parents=True)
        (nested / "build_t0_state.py").write_text(
            "from health_beacon import beacon_summary\nbeacon_summary(x)\n", encoding="utf-8",
        )
        # Never git add-ed — CI's rsync rollout target is never committed.
        matched = _find_call_sites(tmp_path)

        assert matched == baseline

    def test_a_hit_under_build_does_not_trip_it(self, tmp_path):
        """OI-1597: the defect that started this fix-forward. `build/` is a
        local build artifact, gitignored, and reproduces real call sites
        1:1 when present — it must not trip the guard for the same reason
        `.vnx-data/` and `.claude/` don't: it's never in the index."""
        _git_init(tmp_path)
        (tmp_path / "existing.py").write_text(
            "from health_beacon import all_beacons\nall_beacons(x)\n", encoding="utf-8",
        )
        _git_add(tmp_path, "existing.py")
        baseline = _find_call_sites(tmp_path)

        nested = tmp_path / "build" / "lib" / "scripts"
        nested.mkdir(parents=True)
        (nested / "build_t0_state.py").write_text(
            "from health_beacon import beacon_summary\nbeacon_summary(x)\n", encoding="utf-8",
        )
        # Never git add-ed — build/ is gitignored (.gitignore:75).
        matched = _find_call_sites(tmp_path)

        assert matched == baseline

    def test_an_untracked_file_anywhere_does_not_trip_it(self, tmp_path):
        """The general property, not just the three known directories
        above: ANY untracked file is invisible to the guard, regardless of
        where it lives — that's the whole point of replacing a namelist
        with a property."""
        _git_init(tmp_path)
        (tmp_path / "existing.py").write_text(
            "from health_beacon import all_beacons\nall_beacons(x)\n", encoding="utf-8",
        )
        _git_add(tmp_path, "existing.py")
        baseline = _find_call_sites(tmp_path)

        nested = tmp_path / "some" / "arbitrary" / "unlisted" / "path"
        nested.mkdir(parents=True)
        (nested / "surprise_caller.py").write_text(
            "from health_beacon import beacon_summary\nbeacon_summary(x)\n", encoding="utf-8",
        )
        # Deliberately never git add-ed.
        matched = _find_call_sites(tmp_path)

        assert matched == baseline

    def test_an_unparseable_file_gives_a_clean_assertion_not_a_traceback(self, tmp_path):
        """OI-1597 advisory: a syntax error in a tracked .py file must raise
        a clean, file-naming AssertionError — the grep this guard replaced
        was crash-proof against bad source; the AST scan must be too."""
        _git_init(tmp_path)
        (tmp_path / "broken.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
        _git_add(tmp_path, "broken.py")

        with pytest.raises(AssertionError, match="broken.py"):
            _find_call_sites(tmp_path)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
