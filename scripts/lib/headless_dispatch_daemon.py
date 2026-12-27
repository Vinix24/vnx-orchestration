#!/usr/bin/env python3
"""headless_dispatch_daemon.py — Watch dispatches/pending/ and auto-deliver to headless workers.

Closes the autonomous dispatch loop: polls pending/ every 5s, checks terminal availability
via t0_state.json, acquires lease, routes to subprocess_dispatch.py, and moves files through
their full lifecycle (pending → active → completed).

BILLING SAFETY: No Anthropic SDK. Only subprocess.Popen(["claude", ...]) via subprocess_dispatch.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

_LIB_DIR = str(Path(__file__).resolve().parent)
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from worker_registry import resolve_worker

logger = logging.getLogger(__name__)

_POLL_INTERVAL = 5.0       # seconds between pending/ scans
_LEASE_SECONDS = 600       # default lease TTL


# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------

def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_data_dir() -> Path:
    """Resolve the VNX data dir, failing loud on a read-only version store.

    OI-1172/OI-1179: the previous fallback walked ``_repo_root() / ".vnx-data"``
    when the canonical resolver returned None, which resolves the keystone
    (``~/.vnx-system/versions/<v>/.vnx-data``) in a central install — a
    read-only pinned version store the daemon then tried to write to. The
    shared resolver gives the receipts' answer (``vnx_paths.resolve_paths``,
    OI-1276: ``VNX_DATA_DIR`` only with ``VNX_DATA_DIR_EXPLICIT=1``) and raises
    ``DataDirResolutionError`` naming the chain instead of returning a path
    under ``~/.vnx-system/versions/``.
    """
    from data_dir_resolution import resolve_data_dir_fail_loud
    return resolve_data_dir_fail_loud()


def _default_state_dir() -> Path:
    env = os.environ.get("VNX_STATE_DIR", "")
    if env:
        return Path(env)
    return _default_data_dir() / "state"


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Dispatch metadata parser
# ---------------------------------------------------------------------------

@dataclass
class DispatchMeta:
    dispatch_id: str           # filename stem
    target_terminal: str       # "T1", "T2", "T3"
    track: Optional[str]       # "A", "B", "C"
    role: Optional[str]        # "backend-developer", etc.
    gate: Optional[str]        # "f48-pr1", etc.
    raw_instruction: str       # full .md body
    pr_id: Optional[str] = None  # PR identifier for Wave 5 intelligence injection (CFX-W5-2)


_TARGET_RE  = re.compile(r"\[\[TARGET:(T\d+)\]\]")
_TRACK_RE   = re.compile(r"^Track:\s*(\S+)", re.MULTILINE)
_ROLE_RE    = re.compile(r"^Role:\s*(\S+)", re.MULTILINE)
_GATE_RE    = re.compile(r"^Gate:\s*(\S+)", re.MULTILINE)
_FEATURE_RE = re.compile(r"^Feature:\s*(F\d+)", re.MULTILINE)
# PR-ID: explicit field; fallback: PR-<digits> or PR #<digits> anywhere in text
_PR_ID_RE   = re.compile(r"^PR-ID:\s*(\S+)", re.MULTILINE)
_PR_NUM_RE  = re.compile(r"PR[- ]#?(\d+)")


def _extract_pr_id(text: str) -> Optional[str]:
    """Extract PR identifier from dispatch text.

    Tries explicit 'PR-ID: <value>' header first, then falls back to the first
    'PR-<digits>' or 'PR #<digits>' pattern found in the body.
    """
    m = _PR_ID_RE.search(text)
    if m:
        return m.group(1)
    m = _PR_NUM_RE.search(text)
    if m:
        return m.group(1)
    return None


def _declared_base(text: str) -> Optional[str]:
    """None (the head of the PR) only under a ``PR-ID:`` header; a PR named in prose makes no round."""
    return None if _PR_ID_RE.search(text) else "origin/main"


def parse_dispatch_metadata(path: Path) -> Optional[DispatchMeta]:
    """Extract TARGET, Track, Role, Gate, PR-ID from dispatch .md header."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("Cannot read dispatch %s: %s", path, exc)
        return None

    target_m = _TARGET_RE.search(text)
    if not target_m:
        logger.debug("No [[TARGET:TX]] in %s — skipping", path.name)
        return None

    return DispatchMeta(
        dispatch_id=path.stem,
        target_terminal=target_m.group(1),
        track=(_m.group(1) if (_m := _TRACK_RE.search(text)) else None),
        role=(_m.group(1) if (_m := _ROLE_RE.search(text)) else None),
        gate=(_m.group(1) if (_m := _GATE_RE.search(text)) else None),
        raw_instruction=text,
        pr_id=_extract_pr_id(text),
    )


# ---------------------------------------------------------------------------
# Governance pre-dispatch helpers
# ---------------------------------------------------------------------------

def _extract_feature_from_dispatch(path: Path) -> Optional[str]:
    """Parse 'Feature: F<N>' from dispatch header; return 'F<N>' or None."""
    try:
        text = path.read_text(encoding="utf-8")
        m = _FEATURE_RE.search(text)
        return m.group(1) if m else None
    except OSError:
        return None


def _get_current_branch() -> str:
    """Return current git branch name, or empty string on failure."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except Exception:
        return ""


def _find_previous_pr_number(gate_results_dir: Path) -> Optional[int]:
    """Return the highest PR number found in gate results dir, or None."""
    if not gate_results_dir.exists():
        return None
    pr_numbers: List[int] = []
    for f in gate_results_dir.glob("pr-*.json"):
        m = re.match(r"pr-(\d+)-", f.name)
        if m:
            pr_numbers.append(int(m.group(1)))
    return max(pr_numbers) if pr_numbers else None


def _run_governance_pre_check(
    meta: DispatchMeta,
    dispatch_path: Path,
    data_dir: Path,
) -> tuple:
    """Run governance pre-dispatch checks.

    Returns (is_blocked: bool, blocked_check_names: List[str], pr_number: Optional[int]).
    Never raises — governance errors are logged and treated as non-blocking.
    """
    try:
        scripts_lib = _repo_root() / "scripts" / "lib"
        sys.path.insert(0, str(scripts_lib))
        from governance_enforcer import GovernanceEnforcer, DEFAULT_CONFIG_PATH  # noqa: PLC0415
    except ImportError as exc:
        logger.warning("GovernanceEnforcer import failed: %s — skipping pre-check", exc)
        return False, [], None

    if not DEFAULT_CONFIG_PATH.exists():
        logger.debug("governance_enforcement.yaml not found — skipping pre-check")
        return False, [], None

    enforcer = GovernanceEnforcer()
    try:
        enforcer.load_config(DEFAULT_CONFIG_PATH)
    except Exception as exc:
        logger.warning("Failed to load governance config: %s — skipping pre-check", exc)
        return False, [], None

    gate_results_dir = data_dir / "state" / "review_gates" / "results"
    context: Dict[str, Any] = {
        "branch": _get_current_branch(),
        "feature": _extract_feature_from_dispatch(dispatch_path) or "",
        "dispatch_id": meta.dispatch_id,
    }
    pr_number = _find_previous_pr_number(gate_results_dir)
    if pr_number is not None:
        context["pr_number"] = pr_number

    results = [
        enforcer.check("gate_before_next_feature", context),
        enforcer.check("pr_must_exist_before_next_dispatch", context),
    ]

    # Log advisory warnings without blocking
    for r in results:
        if not r.passed and r.level == 1:
            logger.warning("Governance advisory [%s]: %s", r.check_name, r.message)

    is_blocked = enforcer.is_blocked(results) or enforcer.has_soft_failures(results)
    blocked_checks = [r.check_name for r in results if not r.passed and r.level >= 2]
    return is_blocked, blocked_checks, pr_number


# ---------------------------------------------------------------------------
# Terminal availability check
# ---------------------------------------------------------------------------

def _is_terminal_headless(terminal_id: str) -> bool:
    """Return True when the terminal delivers on the headless subprocess lane.

    T-G1: T1-T3 are always headless and their adapter variable is not read.
    T0 still opts in with ``VNX_ADAPTER_T0=subprocess``.
    """
    from terminal_lane import is_headless_terminal

    return is_headless_terminal(terminal_id)


def _load_t0_state(state_dir: Path) -> Dict[str, Any]:
    path = state_dir / "t0_state.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Cannot parse t0_state.json: %s", exc)
        return {}


def _is_terminal_available(terminal_id: str, state_dir: Path) -> bool:
    """Return True when terminal is not leased per t0_state.json."""
    state = _load_t0_state(state_dir)
    terminals = state.get("terminals", {})
    info = terminals.get(terminal_id, {})
    lease_state = info.get("lease_state", "idle")
    return lease_state != "leased"


# ---------------------------------------------------------------------------
# Lease operations via runtime_core_cli
# ---------------------------------------------------------------------------

def _runtime_core_cli(*args: str) -> Optional[Dict[str, Any]]:
    """Call runtime_core_cli.py with args; return parsed JSON or None on error."""
    script = _repo_root() / "scripts" / "runtime_core_cli.py"
    cmd = [sys.executable, str(script)] + list(args)
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=15,
            env={**os.environ},
        )
        if result.stdout.strip():
            return json.loads(result.stdout.strip())
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as exc:
        logger.warning("runtime_core_cli %s failed: %s", args[0] if args else "", exc)
    return None


def _acquire_lease(terminal_id: str, dispatch_id: str) -> Optional[int]:
    """Acquire lease; return generation on success, None on failure."""
    data = _runtime_core_cli(
        "acquire-lease",
        "--terminal", terminal_id,
        "--dispatch-id", dispatch_id,
        "--lease-seconds", str(_LEASE_SECONDS),
    )
    if data and data.get("acquired"):
        return data.get("generation")
    logger.warning("Lease acquire failed for %s/%s: %s", terminal_id, dispatch_id, data)
    return None


def _release_lease(terminal_id: str, generation: int) -> bool:
    """Release lease; return True on success."""
    data = _runtime_core_cli(
        "release-lease",
        "--terminal", terminal_id,
        "--generation", str(generation),
    )
    return bool(data and data.get("released"))


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

def _write_audit(data_dir: Path, record: Dict[str, Any]) -> None:
    audit_path = data_dir / "dispatch_audit.jsonl"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    with open(audit_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


# ---------------------------------------------------------------------------
# Lifecycle file moves
# ---------------------------------------------------------------------------

def _move_dispatch(src: Path, dest_dir: Path) -> Path:
    """Move dispatch file to dest_dir, return new path."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    shutil.move(str(src), str(dest))
    return dest


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------

def _classify_dispatch(meta: DispatchMeta) -> set:
    """Return the set of Capabilities required to handle this dispatch.

    Track A (backend-developer, frontend-developer, frontend-architect) → CODE
    Track B (test-engineer) → CODE
    Track C (reviewer, architect, code-reviewer, security-engineer) → REVIEW
    Gate field containing "review" or "gate" → adds REVIEW

    Defaults to {CODE} when no role/track hints are present.
    """
    scripts_lib = _repo_root() / "scripts" / "lib"
    sys.path.insert(0, str(scripts_lib))
    from provider_adapter import Capability  # noqa: PLC0415

    code_roles = {
        "backend-developer", "frontend-developer", "frontend-architect",
        "backend-architect", "test-engineer", "python-expert",
    }
    review_roles = {
        "reviewer", "architect", "code-reviewer",
        "security-engineer", "quality-engineer",
    }

    role = (meta.role or "").lower()
    track = (meta.track or "").upper()
    gate  = (meta.gate  or "").lower()

    if role in review_roles or track == "C":
        caps: set = {Capability.REVIEW}
    elif role in code_roles or track in ("A", "B"):
        caps = {Capability.CODE}
    else:
        caps = {Capability.CODE}

    if "review" in gate or "gate" in gate:
        caps.add(Capability.REVIEW)

    return caps


def _find_capable_terminal(
    required: set,
    state_dir: Path,
    exclude: Optional[set] = None,
) -> Optional[str]:
    """Find the first idle headless terminal whose adapter supports all required Capabilities.

    Iterates T1–T3 in order.  Skips non-headless, leased, or excluded terminals.
    Returns the terminal ID string (e.g. 'T2') or None if no match.
    """
    scripts_lib = _repo_root() / "scripts" / "lib"
    sys.path.insert(0, str(scripts_lib))

    exclude = exclude or set()
    for terminal_id in ("T1", "T2", "T3"):
        if terminal_id in exclude:
            continue
        if not _is_terminal_headless(terminal_id):
            continue
        if not _is_terminal_available(terminal_id, state_dir):
            continue
        try:
            from adapters import resolve_adapter  # noqa: PLC0415
            pair = resolve_worker(terminal_id)
            adapter = resolve_adapter(terminal_id, provider=pair["provider"])
            if required.issubset(adapter.capabilities()):
                return terminal_id
        except (ValueError, OSError, yaml.YAMLError, ImportError) as exc:
            logger.error("Cannot resolve adapter for %s: %s", terminal_id, exc)
            raise
    return None


def _start_refusal(provider: str, model: str, instruction: str, state_dir: Path) -> Optional[str]:
    """The content check (ADR-117) on what the adapter gets."""
    from content_class import start_refusal  # noqa: PLC0415
    from vnx_paths import project_id_from_state_dir  # noqa: PLC0415

    if provider == "claude":  # follows ANTHROPIC_BASE_URL
        from dispatch_envelope import _prompt_receiver  # noqa: PLC0415
        provider = _prompt_receiver("claude-subprocess", model)
    return start_refusal(provider, instruction, project_id=project_id_from_state_dir(state_dir))


def _execute_adapter(adapter, meta, terminal, model, state_dir):
    context = {
        "terminal_id": terminal,
        "dispatch_id": meta.dispatch_id,
        "model": model,
        "role": meta.role,
        "gate": meta.gate or "",
        "max_retries": 1,
        "pr_id": meta.pr_id,  # CFX-W5-2: forward pr_id so prior_round_finding fires
    }
    refusal = _start_refusal(adapter.name(), model, meta.raw_instruction, state_dir)
    if refusal is not None:
        logger.error("Dispatch %s not started: %s", meta.dispatch_id, refusal)
        return False
    result = adapter.execute(meta.raw_instruction, context)
    return result.status == "done"


def _deliver(
    meta: DispatchMeta,
    active_path: Path,
    state_dir: Path,
    original_terminal: Optional[str] = None,
    original_generation: Optional[int] = None,
) -> Tuple[bool, str, int]:
    """Deliver dispatch via the ProviderAdapter layer.

    Resolves the adapter for the target terminal via resolve_adapter(), checks
    that the adapter supports the required capabilities, then delegates to
    adapter.execute().  Falls back to direct subprocess_dispatch when the
    adapter layer cannot be imported.

    When rerouting to an alternate terminal and original_generation is provided,
    acquires the alternate's lease before releasing the original — ensuring no
    dispatch runs on an unleased terminal and no two dispatches share one worker.

    Returns (success, effective_terminal, effective_generation) so callers can
    release the correct lease and write accurate audit records.
    """
    # Track effective lease target — updated if reroute + lease swap occurs
    eff_terminal = original_terminal if original_terminal is not None else meta.target_terminal
    eff_generation = original_generation if original_generation is not None else 0

    try:
        pair = resolve_worker(meta.target_terminal)
    except (ValueError, OSError, yaml.YAMLError, ImportError) as exc:
        logger.error("Worker resolution refused for %s: %s", meta.target_terminal, exc)
        return False, eff_terminal, eff_generation

    # Attempt adapter-layer delivery
    try:
        from adapters import resolve_adapter  # noqa: PLC0415

        terminal = meta.target_terminal
        adapter  = resolve_adapter(terminal, provider=pair["provider"])

        # Capability gate: find alternative terminal when provider lacks required caps
        required_caps = _classify_dispatch(meta)
        if not required_caps.issubset(adapter.capabilities()):
            alt = _find_capable_terminal(required_caps, state_dir, exclude={terminal})
            if alt is None:
                logger.warning(
                    "No capable terminal for %s (required=%s, %s lacks them) — dispatch %s skipped",
                    terminal,
                    {c.value for c in required_caps},
                    adapter.name(),
                    meta.dispatch_id,
                )
                return False, eff_terminal, eff_generation
            logger.info(
                "Rerouting %s from %s (%s) to %s (required=%s)",
                meta.dispatch_id, terminal, adapter.name(), alt,
                {c.value for c in required_caps},
            )

            pair = resolve_worker(alt)
            alternate_adapter = resolve_adapter(alt, provider=pair["provider"])

            # Acquire alt lease BEFORE releasing original — no window where both are free
            if original_generation is not None:
                alt_generation = _acquire_lease(alt, meta.dispatch_id)
                if alt_generation is None:
                    logger.warning(
                        "Cannot acquire lease for alt terminal %s — dispatch %s not reroutable",
                        alt, meta.dispatch_id,
                    )
                    return False, eff_terminal, eff_generation
                _release_lease(original_terminal, original_generation)  # type: ignore[arg-type]
                eff_terminal = alt
                eff_generation = alt_generation

            terminal, adapter = alt, alternate_adapter

        return _execute_adapter(adapter, meta, terminal, pair["model"], state_dir), eff_terminal, eff_generation

    except (ValueError, OSError, yaml.YAMLError) as exc:
        logger.error("Worker resolution/delivery refused for %s: %s", meta.dispatch_id, exc)
        return False, eff_terminal, eff_generation
    except ImportError as exc:
        logger.warning(
            "adapter layer unavailable (%s) — falling back to subprocess_dispatch", exc
        )

    # The legacy transport can only execute Claude; never change a resolved provider.
    if pair["provider"] != "claude":
        logger.error("Adapter unavailable for resolved provider %s", pair["provider"])
        return False, eff_terminal, eff_generation
    model = pair["model"]
    # Fallback: direct subprocess_dispatch (backward-compatible)
    try:
        from subprocess_dispatch import deliver_with_recovery  # noqa: PLC0415
    except ImportError as exc:
        logger.error("Cannot import subprocess_dispatch: %s", exc)
        return False, eff_terminal, eff_generation

    try:
        # PR-12: route through the single-entry door (the only route since ADR-106); the
        # lambda is the delivery the door's plan executes.
        import dispatch_bridge  # noqa: PLC0415
        success = dispatch_bridge.deliver_via_door(
            lambda: deliver_with_recovery(
                terminal_id=meta.target_terminal,
                instruction=meta.raw_instruction,
                model=model,
                dispatch_id=meta.dispatch_id,
                role=meta.role,
                max_retries=1,
                pr_id=meta.pr_id,  # CFX-W5-2: forward pr_id so prior_round_finding fires
            ),
            instruction_text=meta.raw_instruction, dispatch_id=meta.dispatch_id,
            role=meta.role, target_slot=meta.target_terminal, provider="claude",
            model=model, pr_id=meta.pr_id, base_ref=_declared_base(meta.raw_instruction),
        )
        return bool(success), eff_terminal, eff_generation
    except Exception as exc:
        logger.error("Delivery exception for %s: %s", meta.dispatch_id, exc)
        return False, eff_terminal, eff_generation


# ---------------------------------------------------------------------------
# Core daemon
# ---------------------------------------------------------------------------

class DispatchDaemon:
    """Watch dispatches/pending/ and auto-deliver to headless workers.

    Lifecycle per dispatch:
      1. Detect .md in pending/
      2. Parse metadata (TARGET, Track, Role, Gate)
      3. Check: is terminal headless AND available?
      4. Acquire lease
      5. Move pending/ → active/
      6. Enrich dispatch instruction (repo map, future layers)
      7. Deliver via subprocess_dispatch
      8. Move active/ → completed/ on success; a failed delivery stays in
         active/ as an open point for a T0 (fabric-state-herstel D4b2:
         dead_letter is only a T0 decision)
      9. Release lease
     10. Write audit record
    """

    def __init__(
        self,
        data_dir: Optional[Path] = None,
        state_dir: Optional[Path] = None,
        poll_interval: float = _POLL_INTERVAL,
        no_repo_map: bool = False,
    ) -> None:
        self.data_dir = data_dir or _default_data_dir()
        self.state_dir = state_dir or _default_state_dir()
        self.poll_interval = poll_interval
        self.no_repo_map = no_repo_map
        self.pending_dir = self.data_dir / "dispatches" / "pending"
        self.active_dir  = self.data_dir / "dispatches" / "active"
        self.completed_dir = self.data_dir / "dispatches" / "completed"

        self._shutdown = threading.Event()
        self._processed: set[str] = set()   # dispatch_id stems already handled

    # ------------------------------------------------------------------
    # Public control
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start daemon poll loop in background thread."""
        t = threading.Thread(target=self._run, daemon=True, name="dispatch-daemon")
        t.start()
        logger.info(
            "DispatchDaemon started (pending=%s poll=%.1fs)", self.pending_dir, self.poll_interval
        )

    def stop(self) -> None:
        self._shutdown.set()

    def run_once(self) -> int:
        """Single scan pass — returns count of dispatches processed."""
        return self._scan()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _run(self) -> None:
        while not self._shutdown.is_set():
            try:
                self._scan()
            except Exception as exc:
                logger.error("Daemon scan error: %s", exc)
            self._shutdown.wait(timeout=self.poll_interval)

    def _scan(self) -> int:
        if not self.pending_dir.exists():
            return 0

        dispatches = sorted(
            p for p in self.pending_dir.iterdir()
            if p.suffix == ".md" and p.stem not in self._processed
        )
        processed = 0
        for path in dispatches:
            self._handle(path)
            processed += 1
        return processed

    def _handle(self, path: Path) -> None:
        dispatch_id = path.stem
        self._processed.add(dispatch_id)

        meta = parse_dispatch_metadata(path)
        if meta is None:
            logger.info("Skipping non-parseable dispatch: %s", path.name)
            return

        terminal = meta.target_terminal

        # Skip non-headless terminals
        if not _is_terminal_headless(terminal):
            logger.info(
                "Terminal %s is not headless (VNX_ADAPTER_%s != subprocess) — skipping %s",
                terminal, terminal, dispatch_id,
            )
            return

        # Governance pre-dispatch gate check
        is_blocked, blocked_checks, gov_pr_number = _run_governance_pre_check(meta, path, self.data_dir)
        if is_blocked:
            logger.warning(
                "Dispatch %s BLOCKED by governance checks: %s — deferring",
                dispatch_id, blocked_checks,
            )
            _write_audit(self.data_dir, {
                "timestamp": _now_utc(),
                "dispatch_id": dispatch_id,
                "terminal": terminal,
                "gate": meta.gate,
                "reason": "governance_blocked",
                "blocked_checks": blocked_checks,
            })
            try:
                from governance_audit import log_dispatch_decision  # noqa: PLC0415
                log_dispatch_decision(
                    action="blocked",
                    dispatch_id=dispatch_id,
                    reasoning=f"Governance checks failed: {', '.join(blocked_checks)}",
                    pr_number=gov_pr_number,
                )
            except Exception:
                pass  # audit must never block dispatch flow
            self._processed.discard(dispatch_id)   # retry next cycle when gates pass
            return

        # Check availability
        if not _is_terminal_available(terminal, self.state_dir):
            logger.info("Terminal %s is leased — deferring %s", terminal, dispatch_id)
            self._processed.discard(dispatch_id)   # retry next cycle
            return

        # Acquire lease
        generation = _acquire_lease(terminal, dispatch_id)
        if generation is None:
            logger.warning("Could not acquire lease for %s — deferring", dispatch_id)
            self._processed.discard(dispatch_id)
            return

        # Move pending → active
        try:
            active_path = _move_dispatch(path, self.active_dir)
        except OSError as exc:
            logger.error("Cannot move %s to active/: %s", path.name, exc)
            _release_lease(terminal, generation)
            self._processed.discard(dispatch_id)
            return
        self._deliver_claimed(meta, dispatch_id, terminal, generation, active_path)

    def _deliver_claimed(
        self, meta: DispatchMeta, dispatch_id: str, terminal: str, generation: int, active_path: Path,
    ) -> None:
        """Enrich and deliver a dispatch that holds a lease and sits in active/."""
        # Enrich dispatch instruction before delivery (repo map + future layers)
        try:
            from dispatch_enricher import DispatchEnricher  # noqa: PLC0415
            enricher = DispatchEnricher()
            meta.raw_instruction = enricher.enrich(
                meta.raw_instruction,
                {
                    "role": meta.role,
                    "track": meta.track,
                    "gate": meta.gate,
                    "no_repo_map": self.no_repo_map,
                    "project_root": str(_repo_root()),
                },
            )
        except Exception as exc:
            logger.warning("Dispatch enrichment failed: %s — delivering unenriched", exc)

        logger.info("Delivering %s → %s (role=%s gate=%s)", dispatch_id, terminal, meta.role, meta.gate)

        start_ts = time.monotonic()
        outcome = "failed"
        eff_terminal = terminal
        eff_generation = generation
        try:
            success, eff_terminal, eff_generation = _deliver(
                meta, active_path, self.state_dir,
                original_terminal=terminal,
                original_generation=generation,
            )
            outcome = "done" if success else "failed"
        except Exception as exc:
            logger.error("Delivery error for %s: %s", dispatch_id, exc)
            outcome = "failed"
        finally:
            elapsed = time.monotonic() - start_ts
        self._finish_delivery(
            meta, dispatch_id, active_path, outcome, elapsed, eff_terminal, eff_generation,
        )

    def _finish_delivery(
        self, meta: DispatchMeta, dispatch_id: str, active_path: Path, outcome: str,
        elapsed: float, eff_terminal: str, eff_generation: int,
    ) -> None:
        """Move, release the lease, write the audit record and log the outcome."""
        # Move active → completed on success. A failure is no outcome a T0
        # decided: the file stays in active/, where active_dispatch_janitor
        # reads its receipts and a T0 reject moves it to dead_letter/.
        if outcome == "done":
            try:
                _move_dispatch(active_path, self.completed_dir)
            except OSError as exc:
                logger.warning("Cannot move %s to %s: %s", active_path.name, self.completed_dir.name, exc)
        else:
            logger.warning("Delivery of %s failed: left in active/ as an open point for a T0", dispatch_id)

        # Release lease — target the effective terminal (may differ after reroute)
        released = _release_lease(eff_terminal, eff_generation)
        if not released:
            logger.warning("Lease release failed for %s gen=%d", eff_terminal, eff_generation)

        # Audit record
        _write_audit(self.data_dir, {
            "timestamp": _now_utc(),
            "dispatch_id": dispatch_id,
            "terminal": eff_terminal,
            "track": meta.track,
            "role": meta.role,
            "gate": meta.gate,
            "outcome": outcome,
            "elapsed_seconds": round(elapsed, 2),
            "lease_generation": eff_generation,
            "lease_released": released,
        })

        logger.info("Dispatch %s finished: %s (%.1fs)", dispatch_id, outcome, elapsed)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    import argparse

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    parser = argparse.ArgumentParser(description="VNX Headless Dispatch Daemon")
    parser.add_argument("--data-dir", default=None, help="VNX_DATA_DIR override")
    parser.add_argument("--state-dir", default=None, help="VNX_STATE_DIR override")
    parser.add_argument("--poll-interval", type=float, default=_POLL_INTERVAL)
    parser.add_argument("--once", action="store_true", help="Single scan then exit")
    parser.add_argument(
        "--no-repo-map", action="store_true", dest="no_repo_map",
        help="Skip repo map injection for all dispatches (e.g. research/review batches)",
    )
    args = parser.parse_args()

    data_dir  = Path(args.data_dir)  if args.data_dir  else None
    state_dir = Path(args.state_dir) if args.state_dir else None

    daemon = DispatchDaemon(
        data_dir=data_dir,
        state_dir=state_dir,
        poll_interval=args.poll_interval,
        no_repo_map=args.no_repo_map,
    )

    if args.once:
        n = daemon.run_once()
        logger.info("Single scan: %d dispatch(es) processed", n)
        return 0

    def _on_signal(signum: int, _frame: Any) -> None:
        logger.info("Signal %d — stopping daemon", signum)
        daemon.stop()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    daemon.start()

    shutdown_ev = daemon._shutdown
    while not shutdown_ev.is_set():
        shutdown_ev.wait(timeout=1.0)

    logger.info("DispatchDaemon stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
