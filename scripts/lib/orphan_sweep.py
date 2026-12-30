"""orphan_sweep.py — idempotent sweep for teardown leftovers (OI-1192).

Teardown in VNX is IN-PROCESS: the orchestrating wrapper reaps the worker's
worktree and promotes its ``dispatches/active/`` manifest — only while the
wrapper is still alive. A wrapper killed mid-dispatch (a terminal crash, an
OOM-kill, a ``kill -9``) leaves that teardown unrun, so two kinds of runtime
objects persist forever. (The tmux session kinds 1 and 1b were removed with the
tmux-spawn lane; the kind numbers below are kept so ledger and report
references stay stable.)

2. **git worktrees** ``<discovery root>/dispatch-<dispatch_id>`` — every
   lane's ephemeral trees (headless ``claude -p`` and the provider lanes all
   allocate through the same ``dispatch_worktree_isolation.
   create_dispatch_worktree``). An orphan is a worktree whose dispatch is not
   otherwise known to be in flight (OI-1427, below). Cleanup REUSES the exact
   in-process teardown path (``tmux_worktree.classify_path`` + ``reap``): a
   DIRTY worktree is MARKED (``git worktree lock`` with a reason) and NEVER
   deleted; clean/committed/pushed are removed exactly as teardown would,
   including process-group and leftover-process cleanup. Uncommitted work is
   never silently deleted.

   **No session is not "dead" (OI-1427).** A headless ``claude -p`` dispatch
   has no session to probe, so liveness comes from the dispatch REGISTER
   (``dispatch_register.ndjson``), which records a ``dispatch_created`` event
   at the door's commit-to-fire moment for EVERY lane, strictly before
   ``create_dispatch_worktree`` ever runs. A worktree whose dispatch id is
   KNOWN to the register and not yet provably terminal (no
   ``dispatch_completed`` register event, no terminal receipt per
   ``event_outcome_semantics.classify_event_outcome``) is preserved — see
   ``_dispatch_known_inflight``. Register-unmeasurable (the register itself
   could not be read this run) fails OPEN: every worktree is preserved this
   run rather than guessed dead, and the failure is recorded in ``errors``.

3. **``dispatches/active/<id>/manifest.json``** — the subprocess lane's active
   manifests. Delegated to :mod:`crash_recovery_sweep`, which already recovers
   dead-orchestrator orphans (dead_letter promotion + failed receipt) with a
   flood cap, idempotency, and PID liveness.

4. **dispatch TMPDIRs** ``<VNX_DISPATCH_TMP_ROOT>/{project}/<dispatch_id>`` (SV-4c), only when
   the key is set: the crash cleanup of :func:`_sweep_dispatch_tmp`. The normal cleanup runs at
   the lane's close (``worktree_location.close_dispatch_tmp``); this kind catches what a crashed
   close (OOM, ``kill -9``) left behind. A dir goes only when all of these hold: it is not the
   current dispatch nor the reviewers' shared scratch; the dispatch has an end receipt, or no
   receipt and the dir is older than 24 h (an unread receipt ledger keeps every dir);
   ``worktree_location.tmp_removal_refusal`` returns nothing (owner proven, inside the root,
   no symlink, no live, unknown or unmeasurable process group; without an end receipt also a
   process record whose groups are all dead). The reap of kind 2 removes that record, so it
   first notes the dispatches whose recorded groups are all dead (read before any kill); kind 4
   accepts that note, and one run removes both. Without an end receipt a dirty worktree that
   kind 2 preserves keeps the dir too. A record already gone keeps the dir. The decision and its evidence are appended to
   the register as ``dispatch_tmp_removed`` BEFORE the removal (ADR-005); a failed append keeps
   the dir. Every removal and every keep lands in ``tmp_removed`` / ``tmp_kept``.

**``v3`` dispatches (ADR-045 §7).** One ledger read per run decides every v3
dispatch (kind 2 and, via ``crash_recovery_sweep``, kind 3); a dispatch with no
start line is ``legacy`` and keeps every path below unchanged.

Safety:
  * **Idempotent** — every action is a no-op on a second run: reap on a missing
    worktree is a no-op; the crash-recovery path dedups by manifest promotion +
    receipt content hash.
  * **Safe concurrent with a live dispatch** — every liveness probe is
    fail-OPEN ("cannot measure" is never read as "dead"), and the sweep never
    touches the dispatch that invoked it. ``VNX_CURRENT_DISPATCH_ID`` (or
    ``--current-dispatch``) fences that id off from both kinds.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from lib_module import load_lib_module
from ledger_attempt_state import (KIND_ENDED, KIND_LIVE, KIND_UNKNOWN, LEDGER_FILENAME,
                                  AttemptVerdict, attempt_verdict, read_ledger)

from event_outcome_semantics import classify_event_outcome
from worktree_discovery import WorktreeLocationError, delete_refusal, discovery_roots, worktree_dirs

logger = logging.getLogger(__name__)

# The worktree name is pinned to the exact dispatch-id charset so a stray
# ``dispatch-...`` name that is not a VNX dispatch id is never mistaken for one.
_DISPATCH_ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
_WORKTREE_DIR_RE = re.compile(rf"^dispatch-(?P<id>{_DISPATCH_ID})$")

# Reuse the crash-recovery flood cap: the unified sweep inherits the same
# flood-safety guarantee for the active-manifest kind.
DEFAULT_MAX_ORPHANS = 10


class _LedgerView:
    """The one ledger read of a sweep (ADR-045 §7); ``verdict`` is ``None`` when it failed."""

    def __init__(self, state_dir: Path, project_id: str) -> None:
        self._state_dir, self._project_id = state_dir, project_id
        try:
            self.records, self.error = read_ledger(state_dir), None
        except OSError as exc:
            self.records, self.error = None, f"cannot read {LEDGER_FILENAME}: {exc}"

    def verdict(self, dispatch_id: str) -> "Optional[AttemptVerdict]":
        return None if self.error is not None else attempt_verdict(
            self._state_dir, self._project_id, dispatch_id, records=self.records)


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------

@dataclass
class OrphanSweepResult:
    """Outcome of one unified orphan-sweep run across its two kinds (worktrees, active manifests)."""

    dry_run: bool = False
    # kind 2 — worktrees
    worktrees_scanned: list = field(default_factory=list)
    worktrees_removed: list = field(default_factory=list)    # reaped (clean/committed/pushed)
    worktrees_preserved: list = field(default_factory=list)  # dirty -> locked/marked
    worktrees_skipped_live: list = field(default_factory=list)
    # kind 3 — active manifests (delegated to crash_recovery_sweep)
    active_scanned: int = 0
    active_recovered: list = field(default_factory=list)
    active_skipped_alive: list = field(default_factory=list)
    active_skipped_no_pid: list = field(default_factory=list)
    active_skipped_protected: list = field(default_factory=list)
    active_capped: bool = False
    active_v3: dict = field(default_factory=dict)  # kind 3's v3 counts (ADR-045 §7)
    tmp_removed: list = field(default_factory=list)  # kind 4, one evidence dict per dir
    tmp_kept: list = field(default_factory=list)
    dead_before_reap: set = field(default_factory=set)  # kind 2's proof for kind 4
    errors: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "worktrees_scanned": list(self.worktrees_scanned),
            "worktrees_removed": list(self.worktrees_removed),
            "worktrees_preserved": list(self.worktrees_preserved),
            "worktrees_skipped_live": list(self.worktrees_skipped_live),
            "active_scanned": self.active_scanned,
            "active_recovered": list(self.active_recovered),
            "active_skipped_alive": list(self.active_skipped_alive),
            "active_skipped_no_pid": list(self.active_skipped_no_pid),
            "active_skipped_protected": list(self.active_skipped_protected),
            "active_v3": {k: list(v) for k, v in self.active_v3.items()},
            "active_capped": self.active_capped,
            "tmp_removed": list(self.tmp_removed),
            "tmp_kept": list(self.tmp_kept),
            "errors": list(self.errors),
        }


def _load_register_and_receipts(
    state_dir: Path,
) -> "tuple[set[str] | None, set[str] | None, dict[str, list] | None, list[dict]]":
    """Load one project's register + receipts evidence.

    The one place that knows how to turn a state_dir into
    (known_ids, completed_ids, receipts_index). Returns ``(known_ids, completed_ids, receipts_index, errors)``; ``errors``
    entries use the same ``{"kind": "completed_check", "error": ...}`` shape
    ``sweep()`` appends to ``OrphanSweepResult.errors``.
    """
    errors: "list[dict]" = []
    try:
        import dispatch_register
        register_events = dispatch_register.read_events(state_dir=state_dir)
    except Exception as exc:
        register_events = None
        errors.append({
            "kind": "completed_check",
            "error": f"dispatch_register read failed ({state_dir}): {exc}",
        })
    if register_events is None:
        known_ids: "set[str] | None" = None
        completed_ids: "set[str] | None" = None
    else:
        known_ids = {ev.get("dispatch_id") for ev in register_events if ev.get("dispatch_id")}
        completed_ids = {
            ev.get("dispatch_id") for ev in register_events
            if ev.get("event") == "dispatch_completed" and ev.get("dispatch_id")
        }
    try:
        import dispatch_outcome_classifier
        receipts_index: "dict[str, list] | None" = (
            dispatch_outcome_classifier.load_receipts_index(state_dir)
        )
    except Exception as exc:
        receipts_index = None
        errors.append({
            "kind": "completed_check",
            "error": f"t0_receipts.ndjson read failed ({state_dir}): {exc}",
        })
    return known_ids, completed_ids, receipts_index, errors
# ---------------------------------------------------------------------------
# Kind 2 — register-derived liveness (OI-1427)
# ---------------------------------------------------------------------------

def _dispatch_known_inflight(
    dispatch_id: str,
    *,
    register_known_ids: "set[str] | None",
    register_completed_ids: "set[str] | None",
    receipts_index: "dict[str, list] | None",
    ledger: "Optional[_LedgerView]" = None,
) -> "bool | None":
    """Could ``dispatch_id`` still be a live (headless/provider)
    dispatch? The life-sign kind 2 decides on — see the OI-1427 paragraph in
    the module docstring.

    ``ledger`` (ADR-045 §7) comes first for a ``v3`` dispatch: ``ended`` is
    terminal (False), ``live``/``unknown`` are in flight (True) and a start
    without an end is neither; a ``legacy`` dispatch keeps the logic below.

    True  -> the register KNOWS this dispatch id and nothing PROVES it has
             reached a terminal outcome (no ``dispatch_completed`` register
             event, no terminal receipt — including when the receipts index
             itself could not be read: "can't prove it's dead" counts as "not
             provably dead", the same fail-open direction as everywhere else
             in this module).
    False -> the register has never heard of this dispatch id (an ordinary,
             pre-existing orphan — unaffected by this check), OR it has and a
             terminal outcome IS proven.
    None  -> unmeasurable: the register itself could not be read this run.
    """
    if ledger is not None:
        verdict = ledger.verdict(dispatch_id)
        if verdict is None:
            return True
        if not verdict.is_legacy:
            return verdict.kind in (KIND_LIVE, KIND_UNKNOWN)
    if register_known_ids is None:
        return None
    if dispatch_id not in register_known_ids:
        return False
    if register_completed_ids is not None and dispatch_id in register_completed_ids:
        return False
    if receipts_index is None:
        return True
    for rec in receipts_index.get(dispatch_id) or []:
        outcome = classify_event_outcome(rec.get("event_type"), rec.get("status"))
        if outcome is not None:
            return False
    return True


# ---------------------------------------------------------------------------
# Sweep orchestration
# ---------------------------------------------------------------------------

def _resolve_repo_root(repo_root: Optional[Path]) -> Path:
    if repo_root is not None:
        return repo_root.resolve()
    try:
        from tmux_worktree import _resolve_repo_root as _tw_root
        return _tw_root(None)
    except Exception:
        return Path.cwd().resolve()


def sweep(
    repo_root: Optional[Path] = None,
    data_dir: Optional[Path] = None,
    *,
    state_dir: Optional[Path] = None,
    project_id: str,
    current_dispatch_id: Optional[str] = None,
    max_orphans: int = DEFAULT_MAX_ORPHANS,
    dry_run: bool = False,
    pid_alive: Optional[Callable[[Optional[int]], bool]] = None,
) -> OrphanSweepResult:
    """Clean/mark orphaned teardown leftovers across its two kinds (worktrees, active manifests).

    Args:
        repo_root:          Main repo root whose discovery roots hold
                            the dispatch worktrees (defaults to the resolved
                            project root).
        data_dir:           ``.vnx-data`` directory for the register/receipts
                            (kind 2) and active-manifest (kind 3) reads.
                            When omitted (together with ``state_dir``), this
                            is resolved via the fabric's canonical resolver
                            (``vnx_paths.resolve_paths()["VNX_DATA_DIR"]``) —
                            almost always the CENTRAL store
                            (``~/.vnx-data/<project_id>``), never a
                            repo-local ``.vnx-data/``. Worktrees (kind 2)
                            live under ``repo_root`` regardless of this value
                            — the worktree roots are always derived from
                            ``repo_root``, never from ``data_dir``.
        state_dir:          Runtime state dir for the register/receipts reads
                            and crash-recovery. An explicit value always wins.
                            When omitted together with ``data_dir``, resolved
                            via the same fabric resolver
                            (``vnx_paths.resolve_paths()["VNX_STATE_DIR"]``).
                            When only ``data_dir`` is given explicitly,
                            defaults to ``data_dir / "state"`` (unchanged
                            operator/test override path).
        project_id:         Project id for the lease PID lookup.
        current_dispatch_id: Dispatch id to fence off — never touched by any
                            kind, even if its liveness signal reads dead.
                            Defaults to ``$VNX_CURRENT_DISPATCH_ID``.
        max_orphans:        Flood cap for the active-manifest kind.
        dry_run:            Classify everything; mutate nothing.
        pid_alive:          Injectable PID-liveness probe for the kind-3
                            delegation (defaults to
                            ``crash_recovery_sweep.is_pid_alive``). Tests
                            override it; production never does.

    A ``v3`` dispatch is decided on the ledger read once at the top (kind
    2 and the kind-3 delegation, ADR-045 §7); a ``legacy`` one keeps today's paths.

    Returns:
        :class:`OrphanSweepResult` — per-object failures are recorded in
        ``errors`` and never abort the run.
    """
    crash_recovery_sweep = load_lib_module("crash_recovery_sweep")

    root = _resolve_repo_root(repo_root)
    data_dir, state_dir, central_resolve_error = _sweep_resolve_stores(root, data_dir, state_dir)
    pid_fn = pid_alive if pid_alive is not None else crash_recovery_sweep.is_pid_alive

    if current_dispatch_id is None:
        current_dispatch_id = os.environ.get("VNX_CURRENT_DISPATCH_ID", "").strip() or None

    result = OrphanSweepResult(dry_run=dry_run)
    if central_resolve_error:
        # The central-store resolver failed and a fallback path was used
        # instead (see _resolve_central_paths). That fallback's register may
        # be a repo-local store that has never heard of this project's
        # dispatches — a resolver failure is a MEASUREMENT FAILURE and must
        # never be conflated with "this project's register genuinely names
        # zero dispatches" below.
        result.errors.append({"kind": "data_dir_resolution", "error": central_resolve_error})
        logger.warning("orphan_sweep: %s", central_resolve_error)
    protected: set[str] = {current_dispatch_id} if current_dispatch_id else set()

    # ── the ledger, read once for the whole run (ADR-045 §7) ────────────────
    ledger = _LedgerView(state_dir, project_id)
    if ledger.error is not None:
        result.errors.append({"kind": "ledger", "error": ledger.error})

    # ── kind 2 evidence, preloaded once (bounded — one file read each) ─────
    # register_known_ids / register_completed_ids: None means the register
    # itself could not be read this run (defensive — dispatch_register.
    # read_events is already documented to degrade to an empty list rather
    # than raise, so this branch is a belt-and-braces guard, not the expected
    # path). An empty (non-None) result is a real measurement — "this
    # project's register currently names zero dispatches" — PROVIDED state_dir
    # itself resolved correctly. When `central_resolve_error` is set above,
    # an empty result here is read from a fallback store instead and must be
    # cross-checked against that error, never trusted on its own as "zero
    # dispatches known" (this is exactly how the repo-local, never-populated
    # state directory next to the checkout used to read as a silent, valid
    # zero — OI-1353 follow-up).
    register_known_ids, register_completed_ids, receipts_index, load_errors = (
        _load_register_and_receipts(state_dir)
    )
    result.errors.extend(load_errors)

    # ── kind 2: worktrees whose dispatch is not provably in flight ───────────
    _sweep_orphan_worktrees(
        root,
        result=result,
        protected=protected,
        register_known_ids=register_known_ids,
        register_completed_ids=register_completed_ids,
        receipts_index=receipts_index,
        ledger=ledger,
        dry_run=dry_run,
    )

    # ── kind 3: active manifests (delegate to crash_recovery_sweep) ──────────
    active = crash_recovery_sweep.sweep(
        data_dir,
        state_dir=state_dir,
        project_id=project_id,
        max_orphans=max_orphans,
        dry_run=dry_run,
        pid_alive=pid_fn,
        exclude_ids=protected,
        ledger=ledger.records,
    )
    _absorb_active(result, active)
    _finish_sweep(root, project_id, state_dir, result=result, protected=protected, dry_run=dry_run)
    return result


def _sweep_resolve_stores(
    root: Path, data_dir: Optional[Path], state_dir: Optional[Path],
) -> "tuple[Optional[Path], Optional[Path], str | None]":
    """``sweep``'s data_dir/state_dir resolution: explicit values win, else central."""
    central_resolve_error: "str | None" = None
    if data_dir is None:
        # Neither data_dir nor (necessarily) state_dir was given — the CLI's
        # real no-flags invocation. Resolve BOTH via the fabric's canonical
        # resolver so the register/receipts/active-manifest reads land on the
        # CENTRAL store, never a repo-local `.vnx-data/` that may not exist
        # or may simply never have heard of this project's dispatches.
        data_dir, central_state_dir, central_resolve_error = _resolve_central_paths(root)
        if state_dir is None:
            state_dir = central_state_dir
    elif state_dir is None:
        # data_dir given explicitly, state_dir not — derive under it
        # (unchanged operator/test override path; explicit data_dir always
        # wins over central resolution).
        state_dir = data_dir / "state"
    return data_dir, state_dir, central_resolve_error


def _finish_sweep(root: Path, project_id: str, state_dir: Optional[Path], *,
                  result: "OrphanSweepResult", protected: "set[str]", dry_run: bool) -> None:
    """Kind 4, then the summary line."""
    _sweep_dispatch_tmp(root, project_id, state_dir, result=result, protected=protected, dry_run=dry_run)
    _log_sweep_summary(result)


def _log_sweep_summary(result: "OrphanSweepResult") -> None:
    """The one ``complete`` log line a sweep run ends with."""
    logger.info(
        "orphan_sweep: complete — worktrees removed=%d preserved=%d skipped_live=%d; "
        "active recovered=%d scanned=%d capped=%s; active v3 counts=%s; "
        "tmp removed=%d kept=%d; dry_run=%s; errors=%d",
        len(result.worktrees_removed),
        len(result.worktrees_preserved), len(result.worktrees_skipped_live),
        len(result.active_recovered), result.active_scanned, result.active_capped,
        result.active_v3, len(result.tmp_removed), len(result.tmp_kept), result.dry_run, len(result.errors),
    )


def _proven_dead(dispatch_id: str, repo_root: Path) -> bool:
    """True only when the process record holds at least one group and every group is dead."""
    from dispatch_process_registry import live_process_groups
    try:
        report = live_process_groups(dispatch_id, repo_root=repo_root)
    except OSError as exc:  # vnx-silent-except: no proof, so kind 4 keeps the dir; reason logged
        logger.warning("orphan_sweep: process record of %s unread: %s", dispatch_id, exc)
        return False
    return not report and bool(report.dead)


def _guarded_reap(reap, repo_root: Path, dead_before_reap: set):
    """``reap`` behind the SV-3b location checks; notes proven-dead dispatches before it."""
    from tmux_worktree import ReapResult

    def reap_fn(handle, classification):
        refusal = delete_refusal(handle.path, repo_root)
        if refusal:
            return ReapResult(removed=False, errors=[f"kept: {refusal}"])
        # OI-3740: the reap clears the process record kind 4 needs.
        if _proven_dead(handle.dispatch_id, repo_root):
            dead_before_reap.add(handle.dispatch_id)
        return reap(handle, classification)

    return reap_fn


def _sweep_orphan_worktrees(
    repo_root: Path,
    *,
    result: "OrphanSweepResult",
    protected: "set[str]",
    register_known_ids: "Optional[set[str]]",
    register_completed_ids: "Optional[set[str]]",
    receipts_index: "Optional[dict]",
    ledger: "_LedgerView",
    dry_run: bool,
) -> None:
    """Kind 2 — worktrees whose dispatch is not provably in flight (see the module docstring).

    Walks ``dispatch-<id>`` in every discovery root of *repo_root* (SV-3b) and hands every
    well-formed entry to :func:`_sweep_worktree_entry`. An entry that is not a
    directory or whose name is not a dispatch id is not a worktree of ours and
    is skipped silently. One that is a symlink, resolves outside the roots or is
    absent from ``git worktree list`` is kept and recorded in ``errors``; the
    same checks run again right before the reap. Unresolvable roots are recorded
    and nothing is reaped.
    """
    try:
        entries = worktree_dirs(discovery_roots(repo_root))
    except (WorktreeLocationError, OSError) as exc:
        result.errors.append({"kind": "worktree_location", "error": str(exc)})
        return
    if not entries:
        return
    from tmux_worktree import WorktreeHandle, classify_path, reap

    for entry in entries:
        m = _WORKTREE_DIR_RE.match(entry.name)
        if not m:
            continue
        refusal = delete_refusal(entry, repo_root)
        if refusal:
            result.errors.append({"kind": "worktree", "path": str(entry), "error": f"kept: {refusal}"})
            continue
        _sweep_worktree_entry(
            entry, m.group("id"),
            result=result,
            handle_cls=WorktreeHandle,
            classify=classify_path,
            reap_fn=_guarded_reap(reap, repo_root, result.dead_before_reap),
            protected=protected,
            register_known_ids=register_known_ids,
            register_completed_ids=register_completed_ids,
            receipts_index=receipts_index,
            ledger=ledger,
            dry_run=dry_run,
        )


def _sweep_worktree_entry(
    entry: Path,
    wid: str,
    *,
    result: "OrphanSweepResult",
    handle_cls,
    classify,
    reap_fn,
    protected: "set[str]",
    register_known_ids: "Optional[set[str]]",
    register_completed_ids: "Optional[set[str]]",
    receipts_index: "Optional[dict]",
    ledger: "_LedgerView",
    dry_run: bool,
) -> None:
    """Decide one kind-2 worktree: skip, classify, then reap or report (dry-run)."""
    result.worktrees_scanned.append(str(entry))
    if wid in protected:
        result.worktrees_skipped_live.append(str(entry))
        return
    # OI-1427: a headless/provider dispatch has no session signal. True
    # (known, not provably terminal) or None (register unmeasurable) both mean
    # "never reap on doubt"; only a hard False (unknown to the register, or
    # provably terminal) falls through to the classify/reap path below.
    inflight = _dispatch_known_inflight(
        wid,
        register_known_ids=register_known_ids,
        register_completed_ids=register_completed_ids,
        receipts_index=receipts_index,
        ledger=ledger,
    )
    if inflight is not False:
        result.worktrees_skipped_live.append(str(entry))
        logger.info(
            "orphan_sweep: SKIP worktree %s — register %s",
            entry.name, "shows it in flight" if inflight else "was unmeasurable",
        )
        return
    branch = f"dispatch/{wid}"
    try:
        classification = classify(wt=entry, branch=branch, dispatch_id=wid, base_sha=None)
    except Exception as exc:
        result.errors.append(
            {"kind": "worktree", "path": str(entry), "error": f"classify: {exc}"}
        )
        return
    if dry_run:
        bucket = (
            result.worktrees_preserved if classification == "dirty"
            else result.worktrees_removed
        )
        bucket.append(str(entry))
        logger.info(
            "orphan_sweep: DRY-RUN worktree %s classified %s (no mutation)",
            entry.name, classification,
        )
        return
    try:
        handle = handle_cls(
            path=entry, branch=branch, base_sha="", base_ref="origin/main", dispatch_id=wid,
        )
        rr = reap_fn(handle, classification)
    except Exception as exc:
        result.errors.append({"kind": "worktree", "path": str(entry), "error": str(exc)})
        return
    if rr.removed:
        result.worktrees_removed.append(str(entry))
        logger.info("orphan_sweep: reaped orphan worktree %s", entry.name)
    elif rr.preserved_path is not None:
        result.worktrees_preserved.append(str(entry))
        logger.info("orphan_sweep: preserved (marked) dirty worktree %s", entry.name)
    for e in rr.errors:
        result.errors.append({"kind": "worktree", "path": str(entry), "error": e})


TMP_NO_RECEIPT_AGE_SECONDS = 24 * 3600


def _tmp_receipts(state_dir: Optional[Path]) -> "tuple[Optional[dict], Optional[str]]":
    """The receipt index for kind 4, or ``(None, why)``: a missing or unreadable ledger is unread.

    Read strictly and apart from kinds 2 and 3, which keep their own best-effort index.
    """
    if state_dir is None:
        return None, "no state dir resolved"
    import dispatch_outcome_classifier
    try:
        return dispatch_outcome_classifier.load_receipts_index(state_dir, strict=True), None
    except OSError as exc:
        return None, f"t0_receipts.ndjson unread ({state_dir}): {exc}"


def _tmp_end_evidence(dispatch_id: str, receipts: "Optional[dict]", unread: "Optional[str]",
                      age: float) -> "tuple[Optional[str], str]":
    """``(evidence, "")`` on an end receipt or 24 h without any receipt; ``(None, why)`` otherwise."""
    if receipts is None:
        return None, f"receipt ledger unread: {unread}"
    records = receipts.get(dispatch_id) or []
    if any(classify_event_outcome(r.get("event_type"), r.get("status")) is not None for r in records):
        return "end_receipt", ""
    if records:
        return None, "receipts but no end receipt"
    if age > TMP_NO_RECEIPT_AGE_SECONDS:
        return "older_than_24h_no_receipt", ""
    return None, "no end receipt and younger than 24 h"


def _sweep_dispatch_tmp(root: Path, project_id: str, state_dir: Optional[Path], *,
                        result: "OrphanSweepResult", protected: "set[str]", dry_run: bool) -> None:
    """Kind 4: remove a dispatch TMPDIR only when every condition of the module docstring holds."""
    import worktree_location
    try:
        tmp_root = worktree_location.dispatch_tmp_root(project_id)
        entries = sorted(tmp_root.iterdir()) if tmp_root is not None and tmp_root.is_dir() else []
    except (WorktreeLocationError, OSError) as exc:
        result.errors.append({"kind": "tmp", "error": f"tmp root unresolved: {exc}"})
        return
    entries = [e for e in entries if re.fullmatch(_DISPATCH_ID, e.name)]
    if not entries:
        return
    receipts, unread = _tmp_receipts(state_dir)
    if unread:
        result.errors.append({"kind": "tmp", "error": f"{unread}; every tmp dir kept"})
    for entry in entries:
        _sweep_tmp_entry(entry, tmp_root, root, receipts, unread, state_dir, result=result,
                         project_id=project_id, protected=protected, dry_run=dry_run)


def _tmp_decide(entry: Path, tmp_root: Path, root: Path, receipts: "Optional[dict]",
                unread: "Optional[str]", ev: dict, *, project_id: str, protected: "set[str]",
                result: "OrphanSweepResult") -> None:
    """Fill *ev* with the removal evidence, or raise :class:`_TmpKept` naming the condition that fails."""
    import time
    import worktree_location
    did = entry.name
    if did in protected:
        raise _TmpKept("current dispatch, fenced off")
    if did == worktree_location.REVIEW_SCRATCH_ID:
        raise _TmpKept("the reviewers' shared scratch, not a dispatch")
    ev["age_seconds"] = round(time.time() - entry.lstat().st_mtime, 1)
    ev["end"], why = _tmp_end_evidence(did, receipts, unread, ev["age_seconds"])
    if ev["end"] is None:
        raise _TmpKept(why)
    with_record = ev["end"] != "end_receipt"
    if with_record and any(Path(p).name == f"dispatch-{did}" for p in result.worktrees_preserved):
        raise _TmpKept("no end receipt and its dirty worktree is kept")
    refusal = worktree_location.tmp_removal_refusal(
        entry, tmp_root, did, project_id=project_id, repo_root=root,
        require_process_record=with_record and did not in result.dead_before_reap)
    if refusal:
        raise _TmpKept(refusal)
    ev.update(inside_tmp_root=True, owner=project_id,
              process_groups="recorded_all_dead" if with_record else "none_live")


def _sweep_tmp_entry(entry: Path, tmp_root: Path, root: Path, receipts: "Optional[dict]",
                     unread: "Optional[str]", state_dir: Optional[Path], *, result: "OrphanSweepResult",
                     project_id: str, protected: "set[str]", dry_run: bool) -> None:
    """Decide one kind-4 dir; record a removal on the register before ``rmtree`` (ADR-005)."""
    import shutil
    import dispatch_register
    ev = {"path": str(entry), "dispatch_id": entry.name, "symlink": entry.is_symlink(), "dry_run": dry_run}
    try:
        _tmp_decide(entry, tmp_root, root, receipts, unread, ev, project_id=project_id, protected=protected,
                    result=result)
        if not dry_run:
            if not dispatch_register.append_event("dispatch_tmp_removed", dispatch_id=entry.name,
                                                  extra=dict(ev), project_id=project_id, state_dir=state_dir):
                raise _TmpKept("decision not recorded")
            shutil.rmtree(entry)
    except _TmpKept as kept:
        result.tmp_kept.append({**ev, "reason": str(kept)})
        return
    except OSError as exc:
        result.tmp_kept.append({**ev, "reason": f"error: {exc}"})
        result.errors.append({"kind": "tmp", "path": str(entry), "error": str(exc)})
        return
    result.tmp_removed.append(ev)
    logger.info("orphan_sweep: %s dispatch tmp dir %s (%s)",
                "DRY-RUN would remove" if dry_run else "removed", entry, ev["end"])


class _TmpKept(Exception):
    """Internal: one kind-4 condition does not hold; the message is the keep reason."""


def _absorb_active(result: "OrphanSweepResult", active) -> None:
    """Fold the delegated active sweep in, kind 3's ``v3`` counts included."""
    result.active_scanned = active.scanned
    result.active_recovered = list(active.recovered)
    result.active_skipped_alive = list(active.skipped_alive)
    result.active_skipped_no_pid = list(active.skipped_no_pid)
    result.active_skipped_protected = list(active.skipped_protected)
    result.active_capped = active.capped
    result.active_v3 = {k: v for k, v in active.to_dict().items() if k.startswith("v3_")}
    result.errors.extend({"kind": "active", **error} for error in active.errors)


def _resolve_central_paths(repo_root: Path) -> "tuple[Path, Path, str | None]":
    """Resolve the register/receipts/active-manifest store via the fabric's
    canonical path resolver (mirrors ``dispatch_register._register_path``'s
    own resolution chain), NOT this repo's own ``.vnx-data/``.

    Kind 2 reads ``dispatch_register.ndjson`` and
    ``t0_receipts.ndjson``, and kind 3 (delegated to ``crash_recovery_sweep``)
    reads ``dispatches/active/`` — all three live in the CENTRAL store
    (``vnx_paths.resolve_paths()["VNX_DATA_DIR"]``, typically
    ``~/.vnx-data/<project_id>``), never in a repo-local ``.vnx-data/``.
    That repo-local directory holds only this repo's own dispatch
    WORKTREES — see :func:`_sweep_orphan_worktrees`, whose roots are deliberately
    derived from ``repo_root`` directly and never passes through here.

    Measured on main 4b7d7b2f (OI-1353 follow-up): invoking this module
    without ``--state-dir`` read a repo-local, EMPTY register and silently
    treated every completed dispatch as unknown to the register — the
    fabric's own resolver, run against the same repo with no flags, found
    1651 register events at the correct central path.

    Returns ``(data_dir, state_dir, error)``. ``error`` is ``None`` on a
    successful resolve. A resolver failure (no ``vnx_paths`` importable, or
    it raises) is a genuine MEASUREMENT FAILURE — the caller records it in
    ``errors`` rather than silently trusting the repo-relative fallback below
    as though it were a valid "zero dispatches known".
    """
    try:
        from vnx_paths import resolve_paths
        paths = resolve_paths()
        return Path(paths["VNX_DATA_DIR"]), Path(paths["VNX_STATE_DIR"]), None
    except Exception as exc:
        env = os.environ.get("VNX_DATA_DIR", "").strip()
        if env:
            fallback = Path(env).expanduser()
            chain = "$VNX_DATA_DIR"
        else:
            fallback = repo_root / ".vnx-data"
            chain = "repo-relative .vnx-data"
        return (
            fallback,
            fallback / "state",
            f"central path resolver (vnx_paths.resolve_paths) unavailable "
            f"({exc}); fell back to {chain} — register/receipts/"
            "active-manifest reads below may be scoped to the wrong store",
        )
