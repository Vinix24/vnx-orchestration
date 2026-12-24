"""track_close_gate.py — `objective close` reads the closeout before it closes a track (CG-4).

``VNX_TRACK_CLOSEOUT_GATE`` is ``off`` (no closeout is run), ``warn`` (what is missing is named, the
track closes) or ``refuse`` (only a passing closeout closes). A value that is unknown or cannot be read
counts as ``refuse``. ``--attest`` is never refused here; its event records what was missing.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import config_registry
import config_store_db
import secret_patterns
import track_closeout

GATE_KEY = "VNX_TRACK_CLOSEOUT_GATE"
OFF, WARN, REFUSE = SETTINGS = ("off", "warn", "refuse")
_SELF = "closeout"  # stands in the list of missing checks when the closeout itself gave no usable result
_DUTCH = {"deliverables": "leveringen", "pull_requests": "pull requests", "ci_on_main": "CI op main",
          "open_items": "open punten", "done_when": "klaar-commando's", "track_review": "review van het geheel",
          _SELF: "de controle zelf lukte niet"}


class GateResult(NamedTuple):
    """``record`` goes into the audit event and the JSON output, ``lines`` to the operator."""
    go: bool
    lines: List[str]
    record: Dict[str, Any]


def read_setting(project_id: str, state_dir: Path) -> Tuple[str, Optional[str]]:
    """``(setting, problem)``; ``problem`` names a bad value and its source, and then the setting is ``refuse``."""
    try:
        value, source = config_registry.resolve_with_source(
            GATE_KEY, project_id, config_store_db.make_db_resolver(lambda _pid: state_dir, raise_on_error=True),
            use_default_resolver=False, strict_resolver=True)
    except Exception as exc:  # vnx-silent-except: an unreadable setting is `refuse`, and the reason is returned
        return REFUSE, f"{GATE_KEY} cannot be read ({type(exc).__name__}: {exc}); it counts as {REFUSE}"
    if value in SETTINGS:
        return value, None
    return REFUSE, f"{GATE_KEY} is {value!r} from {source}, not one of {', '.join(SETTINGS)}; it counts as {REFUSE}"


def _missing(outcome: Any) -> List[Tuple[str, str]]:
    """``(check, what is wrong)`` for everything that is not a proven pass; empty only for a clean closeout."""
    checks = outcome.get("checks") if isinstance(outcome, dict) else None
    if not isinstance(checks, list) or not checks or not all(isinstance(c, dict) for c in checks):
        return [(_SELF, "unmeasured: the closeout gave no checks")]
    found = []
    for check in checks:
        if check.get("status") != track_closeout.PASS:
            findings = check.get("findings") if isinstance(check.get("findings"), list) else []
            details = "; ".join(f"{f.get('id')} {f.get('detail')}" for f in findings
                                if isinstance(f, dict) and f.get("status") != track_closeout.PASS)
            found.append((str(check.get("name")), f"{check.get('status')}: {details or 'no detail'}"))
    code = outcome.get("exit_code")
    if not found and (type(code) is not int or code != track_closeout.EXIT_PASS):
        found.append((_SELF, f"unmeasured: every check passes but the exit code is {code!r}"))
    return found


def decide(outcome: Any, setting: str, *, attest: bool = False) -> GateResult:
    """Go or refuse on one ``run_closeout`` outcome; any other setting than ``off`` and ``warn`` refuses a miss."""
    if setting == OFF:
        return GateResult(True, [f"closeout gate off ({GATE_KEY}): no closeout was run"],
                          {"setting": OFF, "status": "not_run", "exit_code": None, "not_passed": []})
    missing = _missing(outcome)
    code = outcome.get("exit_code") if isinstance(outcome, dict) else None
    failed = type(code) is int and code == track_closeout.EXIT_FAIL
    status = "pass" if not missing else "fail" if failed else "unmeasured"
    lines = [f"closeout gate {setting}: closeout {status} (exit {code})"]
    lines += [f"  {name}  {secret_patterns.mask(why)}" for name, why in missing]
    return GateResult(not missing or setting == WARN or attest, lines, {
        "setting": setting, "status": status, "exit_code": code, "not_passed": [name for name, _ in missing]})


def check(state_dir: Path, project_id: str, track_id: str, *, repo_root: Optional[Path] = None,
          run_commands: bool = False, attest: bool = False) -> GateResult:
    """Read the setting, run the closeout unless it is ``off``, and decide. Never raises for a failed closeout."""
    setting, problem = read_setting(project_id, state_dir)
    outcome, error = None, None
    if setting != OFF:
        try:
            outcome = track_closeout.run_closeout(state_dir, project_id, track_id, repo_root=repo_root,
                                                  run_commands=run_commands)
        except Exception as exc:  # vnx-silent-except: it is the `closeout` entry of the result, never a pass
            error = secret_patterns.mask(f"{type(exc).__name__}: {exc}")
            outcome = {"exit_code": track_closeout.EXIT_UNMEASURED, "checks": [
                {"name": _SELF, "status": track_closeout.UNMEASURED, "findings": [{"id": "-", "detail": error}]}]}
    result = decide(outcome, setting, attest=attest)
    result.record.update({k: v for k, v in (("error", error), ("setting_problem", problem)) if v})
    return result._replace(lines=[problem, *result.lines] if problem else result.lines)


def way_out(track_id: str) -> str:
    return f'repair it (`vnx objective closeout {track_id}`), or close with --apply --attest "<reason>" --approval-id <id>'


def open_point(state_dir: Path, project_id: str, track_id: str, not_passed: List[str]) -> None:
    """One operator inbox point for a refused track; a failed write is an error on stderr, the refusal stands."""
    track = shlex.quote(track_id)
    names = ", ".join(_DUTCH.get(name, name) for name in not_passed)
    question, ways = f"Track {track_id} kan niet dicht. Nog niet in orde: {names}.", " Herstellen, of toch sluiten met een reden?"
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))  # else scripts/daily_metrics.py can shadow the package
        import operator_queue_ask
        operator_queue_ask.ask(
            project_id, bron="besluit", ref=f"track:{track_id}:done", vraag=question[:200 - len(ways)] + ways,
            sluit_bij="de track is afgesloten", opened_by="track-close-gate", state_dir=state_dir,
            kopieerblok=f"vnx objective closeout {track}\n"
                        f'vnx objective close {track} --apply --attest "<reden>" --approval-id <id>')
    except Exception as exc:  # vnx-silent-except: the refusal stands without its point, reason on stderr
        print(f"objective close: the operator inbox point for {track_id} could not be written: "
              f"{secret_patterns.mask(f'{type(exc).__name__}: {exc}')}", file=sys.stderr)
