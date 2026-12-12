"""tests/test_daemon_register.py — the daemon register as an explicit table.

Covers scripts/lib/daemon_register.py:
- read_daemon_register() returns rows of an explicit table with a state each
  (active, parked, retired). It reads no file of the project it runs in.
- A malformed table or an empty selection raises ValueError, never an empty
  register.
- The table is held to the launchd templates: every active row is run by a
  KeepAlive plist in scripts/launchd/, and every KeepAlive plist that is not
  parked by decision runs an active row.
- measure_daemon_liveness() reports a tri-state per daemon (running/absent/
  unknown) -- "could not measure" must never collapse into "absent".
- Regression: matching must use exact argv-token basename equality, not a
  substring search over the joined command line. A `claude -p <prompt>`
  worker's own argv carries its full instruction text as one element, and
  that prose can literally contain a daemon's script filename.
"""
from __future__ import annotations

import plistlib
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Iterator, Set, Tuple

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_LIB = _ROOT / "scripts" / "lib"
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import beacon_register  # noqa: E402
import daemon_register as dr  # noqa: E402
import project_root  # noqa: E402

_EXPECTED_NAMES = {
    "receipt_processor",
    "dashboard",
}


def _spec(name: str, state: str = "active", scripts: Tuple[str, ...] = ("x.sh",)) -> dr.DaemonSpec:
    return dr.DaemonSpec(name=name, scripts=scripts, state=state)


@pytest.fixture()
def empty_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the project root at a directory without any script."""
    monkeypatch.setattr(project_root, "resolve_project_root", lambda *_a, **_k: tmp_path)
    return tmp_path


class TestReadDaemonRegisterIsATable:
    def test_default_register_is_the_expected_daemons(self) -> None:
        reg = dr.read_daemon_register()
        assert {spec.name for spec in reg} == _EXPECTED_NAMES
        assert all(spec.state == "active" for spec in reg)

    def test_register_does_not_depend_on_the_project_it_runs_in(self, empty_project: Path) -> None:
        assert {spec.name for spec in dr.read_daemon_register()} == _EXPECTED_NAMES

    def test_liveness_does_not_depend_on_the_project_it_runs_in(self, empty_project: Path) -> None:
        result = dr.measure_daemon_liveness()
        assert "register unreadable" not in result.get("reason", "")
        assert set(result["daemons"]) == {"receipt_processor"}

    def test_shell_variable_row_resolved(self) -> None:
        by_name = {spec.name: spec for spec in dr.read_daemon_register()}
        assert by_name["receipt_processor"].scripts == ("receipt_processor.sh",)

    def test_queue_watcher_row_is_parked_with_only_auto_accept(self) -> None:
        parked = {spec.name: spec for spec in dr.read_daemon_register(("parked",))}
        qw = parked["queue_watcher"]
        assert qw.scripts == ("queue_auto_accept.sh",)
        assert qw.conditional is False
        assert qw.expected is False

    def test_intelligence_daemon_row_is_parked(self) -> None:
        parked = {spec.name: spec for spec in dr.read_daemon_register(("parked",))}
        assert parked["intelligence_daemon"].scripts == ("intelligence_daemon.py",)
        assert parked["intelligence_daemon"].expected is False

    def test_every_row_cites_its_own_line_in_the_table(self) -> None:
        source = (_LIB / "daemon_register.py").read_text(encoding="utf-8").splitlines()
        for spec in dr.read_daemon_register():
            assert spec.line, spec.name
            assert f'_row("{spec.name}"' in source[spec.line - 1], spec.name

    def test_not_expected_daemons_follow_the_table(self) -> None:
        reg = dr.read_daemon_register(("active", "parked"))
        assert dr.NOT_EXPECTED_DAEMONS == {s.name for s in reg if not s.expected}
        assert "receipt_processor" not in dr.NOT_EXPECTED_DAEMONS


class TestRegisterStates:
    def test_default_selects_only_active_rows(self) -> None:
        table = (_spec("a"), _spec("b", "parked"), _spec("c", "retired"))
        assert [s.name for s in dr.read_daemon_register(table=table)] == ["a"]

    def test_states_argument_selects_parked_and_retired(self) -> None:
        table = (_spec("a"), _spec("b", "parked"), _spec("c", "retired"))
        assert [s.name for s in dr.read_daemon_register(("parked",), table=table)] == ["b"]
        both = dr.read_daemon_register(("parked", "retired"), table=table)
        assert [s.name for s in both] == ["b", "c"]

    def test_parked_row_is_not_measured_by_liveness(self, monkeypatch: pytest.MonkeyPatch) -> None:
        table = (_spec("a", scripts=("a_no_such_script.sh",)), _spec("b", "parked"))
        reg = dr.read_daemon_register(table=table)
        result = dr.measure_daemon_liveness(reg)
        assert set(result["daemons"]) == {"a"}

    def test_unknown_state_raises(self) -> None:
        with pytest.raises(ValueError, match="unknown state"):
            dr.read_daemon_register(table=(_spec("a", "paused"),))

    def test_unknown_requested_state_raises(self) -> None:
        with pytest.raises(ValueError, match="unknown daemon register state"):
            dr.read_daemon_register(("paused",), table=(_spec("a"),))

    def test_state_none_raises_not_active(self) -> None:
        with pytest.raises(ValueError, match="unknown state"):
            dr.read_daemon_register(table=(_spec("a", None),))  # type: ignore[arg-type]

    def test_duplicate_name_raises(self) -> None:
        with pytest.raises(ValueError, match="twice"):
            dr.read_daemon_register(table=(_spec("a"), _spec("a")))

    def test_row_without_script_raises(self) -> None:
        with pytest.raises(ValueError, match="no script"):
            dr.read_daemon_register(table=(_spec("a", scripts=()),))
        with pytest.raises(ValueError, match="no script"):
            dr.read_daemon_register(table=(_spec("a", scripts=("",)),))

    def test_empty_table_raises_not_empty_tuple(self) -> None:
        with pytest.raises(ValueError, match="no row in state"):
            dr.read_daemon_register(table=())

    def test_no_active_row_raises_not_empty_tuple(self) -> None:
        with pytest.raises(ValueError, match="no row in state"):
            dr.read_daemon_register(table=(_spec("a", "parked"),))


# ---------------------------------------------------------------------------
# The table is held to the KeepAlive templates in scripts/launchd/
# ---------------------------------------------------------------------------

_LAUNCHD = _ROOT / "scripts" / "launchd"
_SCRIPT_ARG_RE = re.compile(r"(?:^|\s)scripts/([\w./-]+\.(?:sh|py))(?=\s|$)")


def _started_by(script: str) -> Set[str]:
    """``script`` plus the sibling it restarts: ``X="$SCRIPT_DIR/y.sh"`` with ``bash "$X"``."""
    text = (_ROOT / "scripts" / script).read_text(encoding="utf-8")
    siblings = dict(re.findall(r'^(\w+)="\$SCRIPT_DIR/([\w.-]+)"', text, re.M))
    run = re.findall(r'^\s*bash "\$(\w+)"', text, re.M)
    return {script} | {siblings[var] for var in run if var in siblings}


def _keepalive_jobs() -> Dict[str, Set[str]]:
    """Label -> scripts it keeps alive, for every KeepAlive template not parked by decision."""
    jobs: Dict[str, Set[str]] = {}
    for path in sorted(_LAUNCHD.glob("*.plist")):
        job = plistlib.loads(path.read_bytes())
        if not job.get("KeepAlive") or beacon_register.parked_launchd_reason(job["Label"]):
            continue
        named = [m for arg in job["ProgramArguments"] for m in _SCRIPT_ARG_RE.findall(arg)]
        jobs[job["Label"]] = set().union(*(_started_by(s) for s in named))
    return jobs


class TestTableMatchesLaunchd:
    def test_every_active_row_is_run_by_a_keepalive_job(self) -> None:
        kept_alive = set().union(*_keepalive_jobs().values())
        missing = [s.name for s in dr.read_daemon_register() if not set(s.scripts) & kept_alive]
        assert missing == [], "active rows that no KeepAlive job runs"

    def test_every_keepalive_job_runs_an_active_row(self) -> None:
        rows = {script for spec in dr.read_daemon_register() for script in spec.scripts}
        jobs = _keepalive_jobs()
        assert jobs, "no KeepAlive template found"
        assert [label for label, scripts in jobs.items() if not scripts & rows] == []


# ---------------------------------------------------------------------------
# measure_daemon_liveness — tri-state
# ---------------------------------------------------------------------------

class TestMeasureDaemonLivenessAbsence:
    def test_all_absent_when_nothing_matches(self) -> None:
        register = (dr.DaemonSpec(name="nope", scripts=("definitely_not_a_real_script_xyz.sh",)),)
        result = dr.measure_daemon_liveness(register)
        assert result["overall"] == "fail"
        assert result["daemons"]["nope"]["state"] == "absent"
        assert result["daemons"]["nope"]["expected"] is True
        assert result["daemons"]["nope"]["pid"] is None
        assert result["daemons"]["nope"]["since"] is None

    def test_all_ok_when_register_empty(self) -> None:
        # An EXPLICIT empty register, handed in by the caller, is a
        # legitimate "zero daemons expected" -- distinct from D2b's failed-
        # internal-parse case below, which must NOT reach this outcome.
        result = dr.measure_daemon_liveness(())
        assert result["overall"] == "ok"
        assert result["daemons"] == {}


class TestMeasureDaemonLivenessRunning:
    @pytest.fixture()
    def running_child(self, tmp_path: Path) -> Iterator[subprocess.Popen]:
        script = tmp_path / "fake_daemon_xyz123.py"
        script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
        proc = subprocess.Popen([sys.executable, str(script)])
        try:
            time.sleep(0.3)  # let psutil see a stable cmdline
            yield proc
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    def test_running_process_detected_by_basename(self, running_child: subprocess.Popen) -> None:
        register = (dr.DaemonSpec(name="fake_daemon", scripts=("fake_daemon_xyz123.py",)),)
        result = dr.measure_daemon_liveness(register)
        entry = result["daemons"]["fake_daemon"]
        assert entry["state"] == "running"
        assert entry["pid"] == running_child.pid
        assert entry["since"] is not None
        assert result["overall"] == "ok"

    def test_substring_in_unrelated_process_does_not_false_match(
        self, running_child: subprocess.Popen
    ) -> None:
        """Regression: a script name that is merely a SUBSTRING of some other
        process's argv (e.g. this test file's own long tmp_path) must not
        register as a match -- only an exact argv-token basename counts."""
        register = (dr.DaemonSpec(name="fake_daemon", scripts=("xyz123",)),)
        result = dr.measure_daemon_liveness(register)
        # "xyz123" is a substring of fake_daemon_xyz123.py but not a full
        # basename of any argv token -- must NOT match.
        assert result["daemons"]["fake_daemon"]["state"] == "absent"


class TestMeasureDaemonLivenessUnknown:
    def test_psutil_import_failure_yields_unknown_not_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import builtins

        real_import = builtins.__import__

        def _blocked_import(name, *args, **kwargs):
            if name == "psutil":
                raise ImportError("psutil not installed (simulated)")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _blocked_import)

        register = (dr.DaemonSpec(name="whatever", scripts=("whatever.sh",)),)
        result = dr.measure_daemon_liveness(register)
        assert result["overall"] == "unknown"
        assert result["daemons"]["whatever"]["state"] == "unknown"
        assert result["daemons"]["whatever"]["state"] not in ("absent", "running")

    def test_process_iter_failure_yields_unknown_not_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import psutil

        def _boom(*_a, **_k):
            raise RuntimeError("enumeration exploded (simulated)")

        monkeypatch.setattr(psutil, "process_iter", _boom)

        register = (dr.DaemonSpec(name="whatever", scripts=("whatever.sh",)),)
        result = dr.measure_daemon_liveness(register)
        assert result["overall"] == "unknown"
        assert result["daemons"]["whatever"]["state"] == "unknown"

    def test_malformed_register_yields_unknown_empty_daemons(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _broken(*_a, **_k):
            raise ValueError("table is malformed (simulated)")

        monkeypatch.setattr(dr, "read_daemon_register", _broken)
        result = dr.measure_daemon_liveness()
        assert result["overall"] == "unknown"
        assert result["daemons"] == {}
        assert "table is malformed" in result["reason"]
