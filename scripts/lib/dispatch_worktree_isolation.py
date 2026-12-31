"""dispatch_worktree_isolation.py — per-dispatch ephemeral git worktree.

Always active (default-on since OI-1090, 2026-08-10).
Each dispatch gets a fresh worktree, rooted at the caller's explicit base_ref
(``origin/main`` when none is given), under .vnx-data/worktrees/dispatch-{safe_id}/.
The worktree is removed (success OR failure) so no state leaks between dispatches.

Dispatch-identity binding (OI-861):
A worktree's path is derived from the dispatch id, but the path alone does
not prove identity.  Two dispatches fired back-to-back on the same lane can
cross: one worker ends up in the other's worktree and — worst case — one
completion reaps the other's still-live worktree.  Every worktree created
here is therefore STAMPED with an atomic dispatch-id claim (O_EXCL), keyed on
the SAFE dispatch id, mirroring ``dispatch_process_registry``.
``verify_worktree_identity()`` is the hard refusal a worker must call before
doing any work in an offered worktree: a stamped id that differs from the
worker's own dispatch id fails loud instead of running for 25 minutes on the
wrong identity.

The claim REGISTRY lives under the canonical state root resolved by
``vnx_paths.resolve_data_root(project_root) / "state"`` — the ADR-026 SSOT, not
a per-checkout ``<repo>/.vnx-data/state``.  A claim map that must serialize two
concurrent dispatches has to be visible from BOTH racing contexts (the main
checkout and the dispatch worktree); a repo-local pin would fork the registry
exactly as far apart as the racing worktrees are, and the OI-861 race would
run straight through it (PR #1274 review).
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Optional
from rescue_git import rescue_argv

log = logging.getLogger(__name__)

# Collapse any char that is not alphanumeric, hyphen, or underscore.
_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_-]")
_MAX_SAFE_ID_LEN = 60
_CLAIM_JSON_FORMAT = {"indent": 2, "sort_keys": True}

# A full commit object id (SHA-1 40 hex, SHA-256 64 hex), never a ref name.
_FULL_COMMIT_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")

# The shared VNX central-install tree (e.g. ~/.vnx-system/versions/<v>/). A
# dispatch worktree must NEVER be created here — see CentralInstallWorktreeError.
_CENTRAL_INSTALL_ROOT = Path.home() / ".vnx-system"


class CentralInstallWorktreeError(RuntimeError):
    """Raised when dispatch-worktree resolution would land inside the shared
    VNX central install tree (``~/.vnx-system/...``) instead of a consumer
    project.

    A dispatch worktree must NEVER be created there: ``git worktree add``
    against the shared fabric checkout that every central-install consumer
    (SC/MC/SEO/...) reads from causes cross-consumer branch/worktree
    collisions (P0 provider-worktree-root-fix). Callers must resolve and pass
    an explicit consumer ``project_root`` instead of relying on the
    ``__file__``-based fallback — see ``resolve_consumer_project_root()``.
    """


class WorktreeClaimError(RuntimeError):
    """Base class for dispatch-worktree identity/claim failures (OI-861)."""


class WorktreeIdentityConflict(WorktreeClaimError):
    """The worktree is already claimed by a DIFFERENT dispatch id.

    This is the OI-861 crossing: a worker being offered a worktree that is
    stamped for another dispatch.  The worker MUST stop — running on the wrong
    identity delivers nothing and can have its worktree reaped mid-flight by
    the other dispatch's completion.
    """


class WorktreeIdentityMissing(WorktreeClaimError):
    """The worktree carries no dispatch-id claim at all.

    Identity cannot be verified, so a worker must not operate in it.  A missing
    claim means the worktree predates the stamping mechanism or was created by
    a lane that does not stamp — either way it is not provably this dispatch's.
    """


class WorktreeOccupied(WorktreeClaimError):
    """A SIBLING live process already holds the occupancy lock for this worktree.

    OI-1232 (2026-08-15): three dispatches collided in ONE worktree and a
    sibling's operation reset another's branch pointer, wiping committed files
    from disk.  The identity-claim system above already refuses two DIFFERENT
    dispatch ids racing for one slot (``WorktreeIdentityConflict``).  The gap
    it leaves open is the SAME dispatch id claimed twice by two live
    processes at once: ``create_dispatch_worktree``'s idempotent re-entry
    ("same id → hand back the existing path") cannot tell a legitimate
    sequential retry (the earlier call already finished) apart from a second
    live process claiming the same worktree WHILE the first is still running
    — both get the same path with no signal, and whichever runs a
    destructive git operation first (e.g. a "clean start" reset on a
    presumed-dead retry) can wipe the other's work.  See ``_acquire_occupancy``
    for how the lock is held and released.
    """


def _is_central_install_path(path: Path) -> bool:
    try:
        path.resolve().relative_to(_CENTRAL_INSTALL_ROOT.resolve())
        return True
    except (OSError, ValueError):
        return False


def _sanitize_dispatch_id(dispatch_id: str) -> str:
    """Return a filesystem- and git-branch-safe version of dispatch_id."""
    return _UNSAFE_RE.sub("-", dispatch_id)[:_MAX_SAFE_ID_LEN]


def _dispatch_worktree_dir(project_root: Path, dispatch_id: str) -> Path:
    safe_id = _sanitize_dispatch_id(dispatch_id)
    # VNX_BENCH_WORKTREE_ROOT: place worktrees OUTSIDE the main repo so an UNSANDBOXED
    # worker (claude -p, deepseek-harness) cannot reach the main checkout via repo-relative
    # navigation and leak its output into the committed seed. From-scratch / introspection
    # tasks (t3 07/08/09, t4) triggered exactly this when worktrees lived under
    # <repo>/.vnx-data/worktrees/. The GLM agentic runner is sandboxed and is unaffected.
    # Default (unset): the in-repo path — production dispatch behaviour is unchanged.
    root_override = os.environ.get("VNX_BENCH_WORKTREE_ROOT", "").strip()
    if root_override:
        import worktree_location  # deferred: keeps config_runtime off module load
        return worktree_location.worktree_dir_for_override(root_override, f"dispatch-{safe_id}")
    import worktree_location  # deferred: keeps config_runtime off module load
    return worktree_location.create_root_for(project_root) / f"dispatch-{safe_id}"


# ---------------------------------------------------------------------------
# Dispatch-id claim registry (OI-861)
#
# A worktree's identity is its CLAIM, not its path.  One JSON entry per
# sanitized dispatch id under the canonical state root
# (``vnx_paths.resolve_data_root(project_root) / "state"`` /
# ``dispatch_worktree_claims``) — the ADR-026 SSOT, shared by every checkout
# and worktree of a project.  The claim is created with O_EXCL so exactly one
# dispatch ever wins a given slot; every later reader compares the stamped
# dispatch_id against its own before operating in or removing the worktree.
# The registry must live OUTSIDE any single repo root: two racing dispatches
# resolve their project roots to DIFFERENT checkouts, and a per-checkout claim
# map serializes nothing between them — that fork is exactly the OI-861
# crossing (PR #1274 review).  Anchoring on the project root via vnx_paths
# keeps the claim map at the project's central state dir in production while
# letting tests pin it to one shared temp dir with VNX_DATA_DIR_EXPLICIT=1.
# ---------------------------------------------------------------------------

def _claim_dir(project_root: Path, data_dir: Optional[Path] = None) -> Path:
    """Return the SHARED dispatch-worktree claim registry directory.

    Resolved via ``vnx_paths.resolve_data_root(project_root)`` — the canonical
    state-root resolver anchored on the given project root (ADR-026 SSOT), not
    a hardcoded ``<repo>/.vnx-data/state``.  Honors ``VNX_DATA_DIR_EXPLICIT=1``
    + ``VNX_DATA_DIR`` for tests and CI, so two simulated worktrees can share
    one temp claim map.

    An explicit *data_dir* wins over that ambient resolution: a parent that
    pinned its child to ``VNX_DATA_DIR=<data_dir>`` + ``VNX_DATA_DIR_EXPLICIT=1``
    passes the same dir here, so it reads the registry the child wrote — the
    child's ``resolve_data_root`` returns ``Path(VNX_DATA_DIR).expanduser().resolve()``
    on that pin, which is exactly what this resolves *data_dir* to.
    """
    if data_dir is not None:
        return claims_dir_for_state_dir(Path(data_dir).expanduser().resolve() / "state")
    from vnx_paths import resolve_data_root  # noqa: PLC0415
    resolved_data_dir = Path(resolve_data_root(project_root))
    return claims_dir_for_state_dir(resolved_data_dir / "state")


def claims_dir_for_state_dir(state_dir: Path) -> Path:
    """The claim registry inside one project's state dir.

    The single derivation shared by the writer (``_claim_dir``) and readers
    that already hold a state dir (build_t0_state live_work). A state dir
    belongs to exactly one project (``resolve_data_root`` never collapses two
    project_ids onto one root), so a lock found here is this project's lock.
    """
    return Path(state_dir) / "dispatch_worktree_claims"


def _claim_path(safe_id: str, project_root: Path, data_dir: Optional[Path] = None) -> Path:
    return _claim_dir(project_root, data_dir) / f"{safe_id}.json"


def _read_claim_entry(
    safe_id: str, project_root: Path, data_dir: Optional[Path] = None
) -> "dict | None":
    """Read the claim for *safe_id*; None when absent or corrupt (never raises)."""
    path = _claim_path(safe_id, project_root, data_dir)
    try:
        raw = path.read_text(encoding="utf-8")
        entry = json.loads(raw)
        if not isinstance(entry, dict):
            return None
        return entry
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        log.warning(
            "dispatch_worktree_isolation: unreadable claim %s: %s — "
            "treating as absent",
            path,
            exc,
        )
        return None


def _read_claim(
    dispatch_id: str, project_root: Path, data_dir: Optional[Path] = None
) -> "dict | None":
    return _read_claim_entry(_sanitize_dispatch_id(dispatch_id), project_root, data_dir)


def _publish_claim_exclusive(path: Path, claim: dict, dispatch_id: str) -> None:
    """Make *claim* appear at *path* complete and only if *path* does not exist (SV-3d, OI-3335).

    A temp file in the same directory is written in full, then ``os.link`` publishes it under the
    claim name (fails when the name exists, like ``O_EXCL``), then the temp file goes. A reader
    therefore never sees an empty or partial claim.
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "x", encoding="utf-8") as fh:
            json.dump(claim, fh, **_CLAIM_JSON_FORMAT)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, path)
    except FileExistsError:
        raise WorktreeClaimError(
            f"claim already exists for dispatch {dispatch_id!r} ({path})"
        ) from None
    finally:
        tmp.unlink(missing_ok=True)


def _write_claim_atomic(
    dispatch_id: str,
    *,
    worktree_path: Path,
    project_root: Path,
    base_sha: str = "",
    base_ref: str = "",
    branch: str = "",
    main_head_sha: str = "",
    fabric_version: str = "",
    unpushed_local_commits: "dict | None" = None,
) -> dict:
    """Claim *worktree_path* for *dispatch_id* with an O_EXCL write.

    This is the load-bearing atomicity of the identity binding: if the claim
    file already exists the write fails and the caller must decide whether the
    existing claim is the same dispatch (idempotent re-entry) or a different
    one (OI-861 crossing → WorktreeIdentityConflict).

    *base_sha*, *base_ref*, and *branch* are stored for teardown classification
    (L3 provider-lane reap): the claim carries enough metadata to construct a
    ``WorktreeHandle`` for ``tmux_worktree.classify()`` without re-deriving
    values that may have shifted since the worktree was created.

    *main_head_sha* is the main checkout's HEAD captured before worktree
    creation (OI-975): compared against the current HEAD at teardown to detect
    unexpected checkout jumps during a dispatch.

    *fabric_version* freezes the ``~/.vnx-system/current`` symlink target at
    creation time (OI-1149/OI-1061): compared against the live marker at
    teardown to detect a ``vnx update`` that ran mid-dispatch.

    *unpushed_local_commits* records local-vs-``origin/main`` divergence
    detected at creation time (OI-1149/OI-1061), or None when there was
    nothing to warn about — see ``_check_unpushed_local_commits``.
    """
    safe_id = _sanitize_dispatch_id(dispatch_id)
    path = _claim_path(safe_id, project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    claim = {
        "dispatch_id": dispatch_id,
        "safe_id": safe_id,
        "worktree_path": str(Path(worktree_path).resolve()),
        "claimed_at": time.time(),
        "base_sha": base_sha,
        "base_ref": base_ref,
        "branch": branch,
        "main_head_sha": main_head_sha,
        "fabric_version": fabric_version,
        "unpushed_local_commits": unpushed_local_commits,
    }
    _publish_claim_exclusive(path, claim, dispatch_id)
    log.info(
        "dispatch worktree claimed: %s -> dispatch %s",
        claim["worktree_path"],
        dispatch_id,
    )
    return claim


def _clear_claim(
    dispatch_id: str, project_root: Path, data_dir: Optional[Path] = None
) -> None:
    """Remove the claim for *dispatch_id*.  Idempotent, never raises."""
    try:
        _claim_path(_sanitize_dispatch_id(dispatch_id), project_root, data_dir).unlink(
            missing_ok=True
        )
    except OSError as exc:
        log.debug(
            "dispatch_worktree_isolation: clear claim failed for %s: %s",
            dispatch_id,
            exc,
        )


def _claim_belongs_to_or_raise(
    dispatch_id: str,
    claim: dict,
    worktree_path: Path,
) -> None:
    """Raise WorktreeIdentityConflict when *claim* is not *dispatch_id*'s.

    The single canonical OI-861 refusal: a worktree already claimed by another
    dispatch identity must never be reused — not by a second create, not by a
    worker's verification, not by a teardown.
    """
    stamped_id = claim.get("dispatch_id")
    if stamped_id != dispatch_id:
        raise WorktreeIdentityConflict(
            f"worktree {worktree_path} is already claimed by dispatch "
            f"{stamped_id!r}, not {dispatch_id!r}; refusing — a worktree must "
            f"never be shared by two dispatch identities"
        )
    recorded_path = claim.get("worktree_path")
    if recorded_path:
        recorded = Path(recorded_path).resolve()
        if recorded != Path(worktree_path).resolve():
            raise WorktreeClaimError(
                f"worktree {worktree_path} is claimed by {dispatch_id!r} but "
                f"the claim points at {recorded}; refusing"
            )


def _repo_root_from_worktree_path(worktree_path: Path) -> Path:
    """Derive the project root of a dispatch worktree through git (SV-1c).

    Works for a worktree under any root (``VNX_WORKTREE_ROOT``,
    ``VNX_BENCH_WORKTREE_ROOT``). A path git cannot classify (removed, git
    unreachable) keeps the repo-default layout answer
    ``<root>/.vnx-data/worktrees/<name>`` → ``<root>``; anything else raises.
    """
    import worktree_location  # deferred: keeps config_runtime off module load

    resolved = Path(worktree_path).resolve()
    root = worktree_location.repo_root_of_worktree(resolved)
    if root is not None:
        return root
    raise WorktreeClaimError(
        f"cannot derive the project root from worktree path {resolved}: git "
        f"does not classify it as a linked worktree; pass project_root explicitly"
    )


def verify_worktree_identity(
    dispatch_id: str,
    worktree_path: Path,
    *,
    project_root: "Optional[Path]" = None,
) -> dict:
    """Verify that *worktree_path* is stamped for *dispatch_id*.  Fail-loud.

    A worker that is offered a worktree MUST call this before doing any work.
    Operating in a worktree whose stamped dispatch id differs from its own is
    the exact OI-861 failure that ran for 25 minutes and delivered nothing.

    The claim is looked up by the safe id carved out of the WORKTREE'S OWN NAME
    (``dispatch-<safe>``), not the caller's dispatch id — so a worker offered
    the wrong worktree reads the owner's claim and gets a truthful
    ``WorktreeIdentityConflict`` instead of a misleading "no claim".

    Args:
        project_root: the project root to anchor the claim-dir resolution on.
            Defaults to the root derived from a standard dispatch-worktree
            path (``<root>/.vnx-data/worktrees/dispatch-<safe>``).  Either way
            the registry resolves to the project's canonical state dir, so a
            worker in the worktree reads the same map the dispatcher wrote.

    Raises:
        WorktreeIdentityMissing: the worktree carries no dispatch-id claim.
        WorktreeIdentityConflict: the worktree is stamped for a different
            dispatch id (or the offered path is not a dispatch worktree).
        WorktreeClaimError: the claim is corrupt or points at another path.

    Returns the claim dict on success.
    """
    resolved_wt = Path(worktree_path).resolve()
    if project_root is not None:
        root = _resolve_project_root(project_root)
    else:
        root = _repo_root_from_worktree_path(resolved_wt)

    name = resolved_wt.name
    path_safe_id = (
        name[len("dispatch-"):] if name.startswith("dispatch-") else ""
    )
    claim = (
        _read_claim_entry(path_safe_id, root)
        if path_safe_id
        else _read_claim(dispatch_id, root)
    )

    if claim is None:
        raise WorktreeIdentityMissing(
            f"worktree {resolved_wt} carries no dispatch-id claim; refusing to "
            f"operate in an unclaimed worktree (expected dispatch "
            f"{dispatch_id!r})"
        )

    stamped_id = claim.get("dispatch_id")
    if stamped_id != dispatch_id:
        raise WorktreeIdentityConflict(
            f"worktree {resolved_wt} is stamped for dispatch {stamped_id!r}, "
            f"not {dispatch_id!r}; refusing to operate on the wrong identity"
        )

    recorded_path = claim.get("worktree_path")
    if recorded_path:
        recorded = Path(recorded_path).resolve()
        if recorded != resolved_wt:
            raise WorktreeClaimError(
                f"worktree {resolved_wt} is claimed by {dispatch_id!r} but the "
                f"claim points at {recorded}; refusing"
            )
    return claim


def _resolve_project_root(project_root: Optional[Path]) -> Path:
    if project_root is not None:
        root = project_root.resolve()
    else:
        try:
            from project_root import resolve_project_root  # type: ignore[attr-defined]
            root = Path(resolve_project_root(__file__)).resolve()
        except Exception:
            root = Path(__file__).resolve().parents[2]

    if _is_central_install_path(root):
        raise CentralInstallWorktreeError(
            f"dispatch-worktree root resolved to the shared VNX central install "
            f"({root}) instead of a consumer project; refusing to create/remove a "
            f"worktree there. Pass an explicit consumer project_root — see "
            f"resolve_consumer_project_root()."
        )
    return root


def resolve_consumer_project_root() -> Path:
    """Resolve the CONSUMER project root a dispatch worktree must be created in.

    Delegates to ``vnx_paths.resolve_paths()["PROJECT_ROOT"]`` — the canonical
    resolver that already threads ``VNX_PROJECT_ROOT`` (exported by the
    central-install shim) and CWD-git-toplevel resolution ahead of any
    ``__file__``-based fallback. This is the same resolver ``gate_executor``
    passes into ``create_gate_worktree`` (OI-708) and that the tmux lane's
    ``_resolve_invocation_project_root`` mirrors, so a consumer running the
    central install (SC/MC/SEO/...) resolves to ITS OWN project instead of the
    shared ``~/.vnx-system`` checkout — the root cause of cross-consumer
    dispatch-worktree collisions (P0 provider-worktree-root-fix).

    Callers MUST pass the result explicitly:
    ``create_dispatch_worktree(..., project_root=resolve_consumer_project_root())``.
    Relying on ``create_dispatch_worktree``'s own zero-arg ``__file__`` fallback
    resolves the shared fabric install in a central-install consumer.
    """
    from vnx_paths import resolve_paths  # noqa: PLC0415
    return Path(resolve_paths()["PROJECT_ROOT"]).resolve()


def read_worktree_base_sha(
    dispatch_id: str, *, project_root: Optional[Path] = None
) -> "tuple[str | None, str]":
    """Return the (base_sha, base_ref) ``create_dispatch_worktree`` actually used.

    This is the ONE authoritative source for "the commit the dispatch worktree
    was based on" — read from the O_EXCL claim the worktree allocator writes,
    NOT re-derived from a lane's own ``plan.base_ref`` (which can name a
    different ref than the allocator's ``origin/main`` / ``VNX_BENCH_WORKTREE_BASE_REF``,
    e.g. a stale local ``main`` behind ``origin/main``, or a PR merge-commit
    checkout). Re-deriving is the root cause of OI-1106: the envelope lanes
    resolved ``base_sha`` from ``plan.base_ref`` while the worktree was based
    on ``origin/main``; when the two refs disagreed, a commit-less worktree was
    misclassified ``committed``/``pushed`` and the push+PR guard rejected a
    real success with ``status="failure"`` — a guard that flips a different
    test each run teaches the operator to ignore red CI.

    Mirrors ``remove_dispatch_worktree``'s own claim read (the L3 reap path),
    so the allocator's recorded base is the single classification input for
    every lane, never a second independently-drifting resolution.

    Returns ``(None, "<reason>")`` when no claim exists (the allocator never
    wrote one, or it predates the base_sha field): the caller degrades to a
    conservative ``classify_path`` result (clean-safe when base_sha is None)
    and the degradation is surfaced, never guessed into a false ``committed``.
    Never raises.
    """
    try:
        root = _resolve_project_root(project_root)
        claim = _read_claim(dispatch_id, root)
    except Exception as exc:  # noqa: BLE001 — claim read must never break enforcement
        return None, f"claim read raised: {exc}"
    if claim is None:
        return None, "no claim (worktree not created via create_dispatch_worktree)"
    base_sha = (claim.get("base_sha") or "").strip() or None
    base_ref = (claim.get("base_ref") or "").strip() or "origin/main"
    if base_sha is None:
        return None, f"claim has no base_sha (base_ref={base_ref!r})"
    return base_sha, base_ref


@contextmanager
def _worktree_lock(root: Path):
    """Serialize `git worktree` add/remove via an exclusive fcntl lock.

    Uses the SAME lock path as tmux_worktree._flock_context and
    gate_worktree._worktree_lock
    (``<git-common-dir>/worktrees/.vnx-lock``) so the provider lane, the tmux
    lane and the gate lane never run concurrent ``git worktree add/remove``
    against one repo. The common dir is resolved via
    ``git rev-parse --git-common-dir`` (see ``git_common.git_common_dir``) so
    this works from a linked worktree where ``.git`` is a file, not a directory
    — the bug fixed in OI-1713: the previous ``(root / ".git").resolve() /
    "worktrees"`` raised ``NotADirectoryError`` in every linked worktree, which
    meant the serialisation guarantee below did not hold there either (the
    provider lane and the tmux lane would have picked different lock paths).
    Concurrent adds contend on git's internal index/HEAD locks and fail in
    ~0.8s, which under VNX_BENCH_REQUIRE_ISOLATION=1 cascades into spurious
    isolation DNFs (observed 2026-06-18 at --parallel 8: every provider cell
    DNF'd at 0.8s).
    """
    from git_common import git_common_dir  # deferred import keeps module-load cost off consumers that never lock
    lock_dir = git_common_dir(root) / "worktrees"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / ".vnx-lock"
    with open(lock_path, "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# Occupancy lock (OI-1232) — held for the dispatch's FULL create -> ... ->
# remove lifetime, not just the brief git-porcelain window _worktree_lock
# covers above.  Scoped per safe-id, one lock file per worktree slot, kept
# under the same canonical claim registry as the identity claims.
#
# Held via an flock on an OPEN file description, so a crashed holder's lock
# is released by the KERNEL the instant its process exits — no manual
# cleanup, no stale-lock timeout logic, and a lock nobody ever heals is
# impossible by construction (the task's own warning: "een lock die niet
# vrijgegeven wordt bij een crash is erger dan geen lock").
#
# Same-PROCESS re-entry (the idempotent-retry contract already exercised by
# test_dispatch_worktree_identity_race.py::test_same_dispatch_second_create_is_idempotent)
# is preserved by the _OCCUPANCY_LOCKS short-circuit below: POSIX advisory
# locks are per-OPEN-FILE-DESCRIPTION, not per-process, so a second open() +
# flock() from the very same process that already holds the lock would
# itself be treated as a conflicting request and must never be attempted.
# ---------------------------------------------------------------------------

_OCCUPANCY_LOCKS: "dict[str, object]" = {}


def _occupancy_lock_path(
    safe_id: str, project_root: Path, data_dir: Optional[Path] = None
) -> Path:
    return _claim_dir(project_root, data_dir) / f"{safe_id}.occupancy"


def _flock_exclusive_nonblocking(fh) -> bool:
    """Take ``LOCK_EX | LOCK_NB`` on *fh*; False when another description holds it.

    The one exclusive-occupancy primitive, shared by ``_acquire_occupancy``
    (creation) and ``_hold_occupancy_for_reap`` (parent-side teardown).  A
    holder is any other open file description: a sibling process, or this
    very process through a second ``open()`` — flock locks belong to the
    description, not the process.  Any OSError other than a held lock
    propagates: an unmeasurable lock is never treated as a free one.
    """
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _acquire_occupancy(dispatch_id: str, wt_path: Path, project_root: Path) -> None:
    """Claim exclusive occupancy of *wt_path* for the calling process.

    No-op when this SAME process already holds it (idempotent re-entry).
    Raises WorktreeOccupied when a DIFFERENT live process holds it — the
    OI-1232 shape: a sibling dispatch must never be handed a worktree another
    dispatch is still actively using.
    """
    key = str(Path(wt_path).resolve())
    if key in _OCCUPANCY_LOCKS:
        return
    safe_id = _sanitize_dispatch_id(dispatch_id)
    lock_path = _occupancy_lock_path(safe_id, project_root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a")
    try:
        locked = _flock_exclusive_nonblocking(fh)
    except OSError:
        fh.close()
        raise
    if not locked:
        fh.close()
        raise WorktreeOccupied(
            f"worktree for dispatch {dispatch_id!r} ({wt_path}) is already "
            f"occupied by another live process; refusing to hand out the same "
            f"worktree to a second concurrent claim (OI-1232) — a sibling "
            f"dispatch must never mutate a branch that another dispatch is "
            f"still using"
        )
    _OCCUPANCY_LOCKS[key] = fh


def _release_occupancy(wt_path: Path) -> None:
    """Release this process's occupancy lock on *wt_path*.  Idempotent, never raises.

    A no-op when this process never held it — e.g. teardown running in a
    different process than the one that created the worktree.  That is safe:
    if the creator process is still alive it keeps its own hold; if it is
    dead the kernel already released the lock when it exited.
    """
    key = str(Path(wt_path).resolve())
    fh = _OCCUPANCY_LOCKS.pop(key, None)
    if fh is None:
        return
    _unlock_and_close(fh, wt_path)


LOCATION_UNRESOLVED = "location_unresolved"


def _worktree_location():
    import worktree_location  # deferred: keeps config_runtime off module load
    return worktree_location


def _release_occupancy_by_dispatch(dispatch_id: str) -> None:
    """Release this process's occupancy lock for *dispatch_id* without a resolved root.

    Matches the registered entries by the ``dispatch-<safe_id>`` directory name
    of the key.  Idempotent, never raises.
    """
    name = f"dispatch-{_sanitize_dispatch_id(dispatch_id)}"
    for key in [k for k in _OCCUPANCY_LOCKS if Path(k).name == name]:
        fh = _OCCUPANCY_LOCKS.pop(key, None)
        if fh is not None:
            _unlock_and_close(fh, Path(key))


def _unlock_and_close(fh, wt_path: Optional[Path]) -> None:
    """Drop the flock on *fh* and close it.  Never raises."""
    try:
        fcntl.flock(fh, fcntl.LOCK_UN)
    except OSError as exc:
        log.debug("dispatch_worktree_isolation: occupancy unlock failed for %s: %s", wt_path, exc)
    finally:
        fh.close()


def probe_occupancy(claims_dir: Path, dispatch_id: str) -> str:
    """Whether a live process holds the occupancy lock for *dispatch_id*.

    Returns ``"held"`` (a live holder), ``"released"`` (the file exists and
    nobody holds it: the run ended or its holder died), or ``"absent"`` (no
    worktree was ever claimed under this id). The test is "lock held", never
    "file exists": released lock files are never cleaned up.

    Opens its OWN file description and asks LOCK_SH | LOCK_NB, which a
    holder's LOCK_EX blocks, so it never measures its own lock. The file is
    never created: a probe that fabricates it would turn "absent" into
    "released". An OSError other than a blocked lock propagates; the caller
    decides what an unmeasurable lock means.
    """
    lock_path = Path(claims_dir) / f"{_sanitize_dispatch_id(dispatch_id)}.occupancy"
    if not lock_path.exists():
        return "absent"
    with open(lock_path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return "held"
        fcntl.flock(fh, fcntl.LOCK_UN)
    return "released"


def _resolve_fabric_version_marker() -> str:
    """Return the fabric version the ``~/.vnx-system/current`` symlink names.

    Empty string when there is no central install (a from-source dev
    checkout, or the marker is unreadable) — callers must treat that as "not
    applicable", never as evidence of a version change.
    """
    marker = _CENTRAL_INSTALL_ROOT / "current"
    try:
        target = marker.resolve(strict=True)
    except OSError:
        return ""
    return target.name


def _check_unpushed_local_commits(
    root: Path, resolved_base_ref: str, base_sha: str
) -> "dict | None":
    """Warn loudly when the local tracking branch is ahead of *base_sha*.

    OI-1149/OI-1061: the worktree always branches from *resolved_base_ref*
    (``origin/main`` by default), silently ignoring commits the operator has
    made locally but not yet pushed — the worker then builds on a base the
    operator does not see in their own checkout.  This never blocks (a
    best-effort git probe must not gate a dispatch on its own failure), but a
    real divergence must be LOUD: printed to stderr (the dispatch's own
    output) and returned so the caller can stamp it on the claim — the one
    place that survives into the receipt.

    Returns None when there is nothing to warn about (no local branch of
    that name, local matches the remote, or local has DIVERGED rather than
    simply being ahead — a divergence is a rebase/merge situation this probe
    must not guess about).
    """
    if not resolved_base_ref.startswith("origin/"):
        return None
    local_branch = resolved_base_ref[len("origin/") :]
    local_sha_result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "-q", local_branch],
        capture_output=True, text=True,
    )
    if local_sha_result.returncode != 0:
        return None
    local_sha = local_sha_result.stdout.strip()
    if not local_sha or local_sha == base_sha:
        return None
    is_ancestor = subprocess.run(
        ["git", "-C", str(root), "merge-base", "--is-ancestor", base_sha, local_sha],
        capture_output=True, text=True,
    )
    if is_ancestor.returncode != 0:
        return None
    ahead_result = subprocess.run(
        ["git", "-C", str(root), "rev-list", "--count", f"{base_sha}..{local_sha}"],
        capture_output=True, text=True,
    )
    if ahead_result.returncode != 0:
        return None
    try:
        ahead_count = int(ahead_result.stdout.strip())
    except ValueError:
        return None
    if ahead_count <= 0:
        return None
    warning = (
        f"WARN: worktree branches from {resolved_base_ref!r} (base {base_sha[:8]}) "
        f"but local {local_branch!r} is {ahead_count} commit(s) ahead "
        f"({local_sha[:8]}) — those unpushed commits are NOT in this worktree "
        f"(OI-1149/OI-1061)"
    )
    print(warning, file=sys.stderr)
    log.warning("create_dispatch_worktree: %s", warning)
    return {
        "local_branch": local_branch,
        "local_sha": local_sha,
        "ahead_count": ahead_count,
    }


def _is_full_commit_sha(value: str) -> bool:
    """True when *value* is a full commit object id, not a ref name.

    The door resolves the base ONCE and hands the immutable sha down (ADR-045
    K-4b / OI-2510 p. 5). A sha is used verbatim: re-resolving it would let a
    moved ``origin/main`` (or a fetch racing the dispatch) put the worktree on
    a different commit than the start line names.
    """
    return bool(_FULL_COMMIT_SHA_RE.match(value))


def fetch_remote_base(root: Path, resolved_base_ref: str) -> bool:
    """Best-effort ``git fetch origin <branch>`` for an ``origin/<branch>`` base.

    The ONE fetch implementation for a remote base ref. ``create_dispatch_worktree``
    has always run it before resolving ``origin/...`` (a stale local
    ``origin/main`` would otherwise start the worker on an old commit, and a
    branch that exists upstream but was never fetched would not resolve at all);
    the door now resolves the base BEFORE handing the worktree a sha, so it must
    run the same fetch in the consumer repo first — same command, same
    best-effort semantics, one implementation (K-4b round 2 / codex finding on
    ``dispatch_cli._resolve_start_base_sha``).

    A failed fetch never raises: it is logged and the caller resolves whatever
    is there, exactly the behaviour ``create_dispatch_worktree`` always had.
    A non-``origin/`` ref (a local branch or a full commit sha) is not fetched
    and returns False; the worktree path never re-resolves a full sha anyway.
    """
    if not resolved_base_ref.startswith("origin/"):
        return False
    branch = resolved_base_ref[len("origin/"):]
    try:
        subprocess.run(
            ["git", "fetch", "origin", branch],
            cwd=str(root),
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        log.warning(
            "git fetch %s failed (continuing): %s",
            resolved_base_ref, (exc.stderr or "").strip(),
        )
    return True


def _resolve_worktree_base_sha(root: Path, base_ref: str, dispatch_id: str) -> str:
    """``git -C root rev-parse base_ref``; loud RuntimeError when it does not resolve."""
    try:
        sha_result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", base_ref],
            check=True, capture_output=True, text=True,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"create_dispatch_worktree: cannot resolve base_ref {base_ref!r} "
            f"for dispatch {dispatch_id!r}: {(exc.stderr or '').strip()}"
        ) from exc
    return sha_result.stdout.strip()


def create_dispatch_worktree(
    dispatch_id: str,
    *,
    project_root: Optional[Path] = None,
    base_ref: Optional[str] = None,
) -> Path:
    """Create an ephemeral git worktree for one dispatch, based on *base_ref*.

    Steps:
      1. git fetch origin <ref>  (best-effort — warns on failure; remote refs only)
      2. git worktree add <path> -b dispatch/<safe_id> <resolved base ref>

    The base ref actually used is resolved by precedence (highest wins):
      1. the explicit *base_ref* argument — the caller's real intent (e.g. the
         dispatch spec's ``plan.base_ref``, mirroring ``tmux_worktree.allocate()``).
      2. ``VNX_BENCH_WORKTREE_BASE_REF`` — a FALLBACK for callers that never pass
         an explicit ref at all (the provider-lane benchmark harness), so a bench
         run can redirect every worktree at the bench checkout's HEAD without
         threading a base_ref through that call site. It never overrides an
         explicit *base_ref*: silently redirecting a caller's own explicit
         request would reproduce the exact silent-wrong-base defect this
         parameter exists to fix, just from a different source.
      3. ``"origin/main"`` — the default when neither is given.

    When *base_ref* is a full commit sha it is used verbatim — no fetch and no
    ``rev-parse`` (see ``_is_full_commit_sha``): the door resolved that commit
    once in the consumer repo and every later consumer must build on exactly it.

    An unresolvable base ref (bad ref, deleted dispatch branch, etc.) fails
    LOUD — both the ``rev-parse`` and the ``git worktree add`` step below raise
    with the requested ref named in the message. There is no fallback to
    origin/main on failure: a silent fallback is the one thing worse than a
    loud error here — it would put a worker's changes on the wrong tree with
    no signal until a human reviews an empty or conflicting diff.

    OI-1232: once this dispatch id is confirmed to own the slot (either as
    the fresh creator, or via same-id idempotent re-entry) it claims an
    OCCUPANCY lock for the resolved worktree path (see ``_acquire_occupancy``)
    that is held for the dispatch's full lifetime, released only by
    ``remove_dispatch_worktree``. A sibling process that already holds it
    gets ``WorktreeOccupied`` instead of the silent shared-worktree hand-out
    this function used to give a same-id double-fire while the original was
    still running.

    Returns the resolved worktree Path.
    Raises RuntimeError when the base ref is unresolvable or worktree creation fails.
    Raises WorktreeOccupied when a sibling live process already occupies this slot.
    """
    root = _resolve_project_root(project_root)
    wt_path = _dispatch_worktree_dir(root, dispatch_id)
    safe_id = _sanitize_dispatch_id(dispatch_id)
    branch_name = f"dispatch/{safe_id}"

    try:
        # VNX_BENCH_WORKTREE_BASE_REF: see precedence note in the docstring above.
        # The benchmark sets this to the bench checkout's HEAD so worktrees carry the bench
        # branch's committed task seeds (e.g. the t4_02 SWE-bench seed) without merging WIP
        # benchmark tasks to main. Default (unset) keeps origin/main — production unchanged.
        bench_override = os.environ.get("VNX_BENCH_WORKTREE_BASE_REF", "").strip()
        resolved_base_ref = (base_ref or "").strip() or bench_override or "origin/main"
        wt_path.parent.mkdir(parents=True, exist_ok=True)

        # Best-effort fetch of an origin/<branch> base (no-op for a local ref or
        # the full sha the door resolved once). Same helper the door uses before
        # it resolves the base, so both paths stay on one implementation.
        fetch_remote_base(root, resolved_base_ref)

        # Resolve base_sha BEFORE adding the worktree — needed for teardown
        # classification (L3 provider-lane reap).  Mirrors tmux_worktree.allocate().
        # A full sha is already the answer: never re-resolve it through a ref.
        base_sha = (
            resolved_base_ref if _is_full_commit_sha(resolved_base_ref)
            else _resolve_worktree_base_sha(root, resolved_base_ref, dispatch_id)
        )

        # OI-975: capture the main checkout HEAD BEFORE worktree creation so
        # teardown can detect unexpected checkout jumps during the dispatch.
        # Best-effort — a failed capture logs a warning and the field defaults
        # to "" in the claim, which skips the comparison at teardown.
        _main_head_sha = ""
        try:
            _main_head_result = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            )
            _main_head_sha = _main_head_result.stdout.strip()
        except subprocess.CalledProcessError:
            log.warning(
                "create_dispatch_worktree: cannot resolve HEAD for %s; "
                "HEAD-jump detection skipped (OI-975)",
                dispatch_id,
            )

        # OI-1149/OI-1061: warn loudly when local main is ahead of what this
        # worktree is about to branch from, and freeze the fabric version so
        # teardown can detect a mid-dispatch `vnx update`.
        _unpushed = _check_unpushed_local_commits(root, resolved_base_ref, base_sha)
        _fabric_version = _resolve_fabric_version_marker()

        with _worktree_lock(root):
            # OI-861 identity check BEFORE creating: if this worktree already exists
            # and is claimed by a DIFFERENT dispatch id, refuse immediately.  A
            # same-id re-entry (double-fire/retry) is idempotent and returns the
            # existing, correctly-stamped worktree.
            existing = _read_claim(dispatch_id, root)
            if existing is not None:
                _claim_belongs_to_or_raise(dispatch_id, existing, wt_path)
                # OI-1232: the claim says this IS the same dispatch id, but a
                # matching claim alone cannot tell "the earlier call already
                # finished" apart from "a sibling process is still actively
                # using it right now".  Occupancy is the signal that closes
                # that gap — a live holder makes this raise WorktreeOccupied
                # instead of silently handing out a worktree two processes
                # then mutate at once.
                _acquire_occupancy(dispatch_id, wt_path, root)
                log.info(
                    "dispatch worktree already exists (claimed by %s): %s",
                    dispatch_id, wt_path,
                )
                return wt_path.resolve()

            try:
                subprocess.run(
                    [
                        "git", "worktree", "add",
                        str(wt_path),
                        "-b", branch_name,
                        resolved_base_ref,
                    ],
                    cwd=str(root),
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except subprocess.CalledProcessError as exc:
                # A concurrent dispatch collided on this slot between our identity
                # check and the git add.  Re-read the claim: a different stamped id
                # is the OI-861 crossing — fail loud with the identity error.
                raced = _read_claim(dispatch_id, root)
                if raced is not None:
                    _claim_belongs_to_or_raise(dispatch_id, raced, wt_path)
                raise RuntimeError(
                    f"create_dispatch_worktree failed for {dispatch_id!r} "
                    f"(base_ref={resolved_base_ref!r}): {(exc.stderr or '').strip()}"
                ) from exc

            # Claim the freshly-created worktree atomically (O_EXCL).  From here on
            # the worktree's identity is bound to dispatch_id and no other dispatch
            # may reuse it.  The claim carries base_sha + base_ref + branch so
            # teardown (L3 provider-lane reap) can construct a WorktreeHandle for
            # classification without re-deriving values that may have shifted.
            # main_head_sha is the OI-975 pre-dispatch HEAD snapshot; fabric_version
            # and unpushed_local_commits are the OI-1149/OI-1061 freeze + warning.
            try:
                _write_claim_atomic(
                    dispatch_id,
                    worktree_path=wt_path,
                    project_root=root,
                    base_sha=base_sha,
                    base_ref=resolved_base_ref,
                    branch=branch_name,
                    main_head_sha=_main_head_sha,
                    fabric_version=_fabric_version,
                    unpushed_local_commits=_unpushed,
                )
            except WorktreeClaimError:
                raced = _read_claim(dispatch_id, root)
                if raced is not None:
                    _claim_belongs_to_or_raise(dispatch_id, raced, wt_path)
                raise

            # We just won the O_EXCL claim write — nobody else can hold
            # occupancy on this brand-new slot yet, so this always succeeds.
            # From here on this process is the one a sibling's occupancy
            # check above will find.
            _acquire_occupancy(dispatch_id, wt_path, root)
    except Exception:
        # Creation never completed — this process must not keep holding the
        # slot occupied.  A future retry (this process or another) needs a
        # clean shot at the lock, not a phantom "still occupied".
        _release_occupancy(wt_path)
        raise

    log.info("dispatch worktree created: %s (branch %s)", wt_path, branch_name)
    return wt_path.resolve()


def _keep_unpublished_head(wt_path: Path, classification: str) -> str:
    """OI-2811: a "committed" worktree whose HEAD no remote branch contains,
    whoever made the commit, holds the only copy of that work, so it is kept
    (reap "dirty" locks it) instead of removed."""
    if classification != "committed":
        return classification
    from pr_enforcement import head_commit_subject, unpublished_head_commit  # noqa: PLC0415
    sha = unpublished_head_commit(wt_path)
    if not sha:
        return classification
    log.warning(
        "remove_dispatch_worktree: keeping %s — HEAD commit %s (%r) is not on origin (OI-2811)",
        wt_path, sha[:12], head_commit_subject(wt_path),
    )
    return "dirty"


def _release_and_resolve_worktree_dir(root: Path, dispatch_id: str) -> Optional[Path]:
    """Resolve the dispatch worktree dir and release this process's occupancy lock.

    Returns None when the root cannot be resolved (``WorktreeLocationError``,
    e.g. the scratch volume is unmounted): absence is not proven, so the claim
    is kept, only the occupancy lock for the dispatch is released, and a
    warning is logged.
    """
    try:
        wt_path = _dispatch_worktree_dir(root, dispatch_id)
    except _worktree_location().WorktreeLocationError as exc:
        _release_occupancy_by_dispatch(dispatch_id)
        log.warning(
            "remove_dispatch_worktree: worktree location unresolved for dispatch %s: %s "
            "— claim kept, tree not touched",
            dispatch_id, exc,
        )
        return None
    _release_occupancy(wt_path)
    return wt_path


def _teardown_path(root: Path, dispatch_id: str, claim: "dict | None") -> Path:
    """The tree a teardown is about: the claim's ``worktree_path`` when it names another one than
    the root of now gives (OI-3738), else the path of now.  Unchecked: see the refusal below."""
    wt_now = _dispatch_worktree_dir(root, dispatch_id)
    recorded = (claim or {}).get("worktree_path")
    if not isinstance(recorded, str) or not recorded or Path(recorded).resolve() == wt_now.resolve():
        return wt_now
    path = Path(recorded)
    if path.name != wt_now.name and wt_now.exists():
        return wt_now  # a claim that disagrees with the tree of now is refused as an identity
    return path


def _parent_teardown_path(root: Path, dispatch_id: str, data_dir: Optional[Path]) -> Path:
    """``_teardown_path`` for a parent-side reap.  Without *data_dir* the claim registry is not
    read: finding it costs git calls, and an absent tree must cost none."""
    claim = None if data_dir is None else _read_claim(dispatch_id, root, data_dir)
    return _teardown_path(root, dispatch_id, claim)


def _moved_tree(root: Path, dispatch_id: str, wt_path: Path) -> dict:
    """The event field that names a tree that is not where the root of now puts it."""
    return {} if wt_path == _dispatch_worktree_dir(root, dispatch_id) else {"worktree_path": str(wt_path)}


def _claimed_path_refusal(path: Path, root: Path, dispatch_id: str) -> str:
    """Why a teardown may not delete *path*, read from a claim and outside the root of now; ``""`` when it may."""
    if not path.is_absolute() or path.name != f"dispatch-{_sanitize_dispatch_id(dispatch_id)}":
        return f"the claim names {path}, which is not a worktree of this dispatch"
    from worktree_discovery import delete_refusal  # noqa: PLC0415
    return delete_refusal(path, root)


def _absence_unproven(path: Path) -> str:
    """Why a claimed *path* that does not show is no proof that its tree is gone; ``""`` when it is."""
    try:
        os.stat(str(path.parent))
        os.lstat(str(path))
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) and exc.filename == str(path):
            return ""
        return f"{path} cannot be looked up, its volume may not be mounted ({exc})"
    return f"{path} appeared during the look"


def _resolve_teardown_target(
    root: Path, dispatch_id: str, data_dir: Optional[Path]
) -> "tuple[Optional[Path], Optional[str]]":
    """``(tree, None)`` to tear down, else ``(None, outcome)`` for the caller to return.

    The claim is cleared only when the path it names is gone; outside the root of now that takes
    a readable parent folder.  A refused or unproven path keeps the claim and answers
    ``LOCATION_UNRESOLVED``.  A claim of another dispatch raises.  An old root that was removed for
    good therefore keeps its claim, and the warning returns at every teardown.
    """
    if (wt_now := _release_and_resolve_worktree_dir(root, dispatch_id)) is None:
        return None, LOCATION_UNRESOLVED
    claim = _read_claim(dispatch_id, root, data_dir)
    wt_path = _teardown_path(root, dispatch_id, claim)
    if wt_path != wt_now:
        _claim_belongs_to_or_raise(dispatch_id, claim, wt_path)
        _release_occupancy(wt_path)
    if wt_path.is_absolute() and not os.path.lexists(wt_path):
        if wt_path != wt_now and (unproven := _absence_unproven(wt_path)):
            log.warning("remove_dispatch_worktree: tree and claim of dispatch %s kept: %s", dispatch_id, unproven)
            return None, LOCATION_UNRESOLVED
        _clear_claim(dispatch_id, root, data_dir)
        log.debug("remove_dispatch_worktree: already absent: %s", wt_path)
        return None, None
    if wt_path != wt_now and (refusal := _claimed_path_refusal(wt_path, root, dispatch_id)):
        log.warning("remove_dispatch_worktree: tree and claim of dispatch %s kept: %s", dispatch_id, refusal)
        return None, LOCATION_UNRESOLVED
    return wt_path, None


def remove_dispatch_worktree(
    dispatch_id: str,
    *,
    project_root: Optional[Path] = None,
    terminal_id: str = "",
    review_only: bool = False, data_dir: Optional[Path] = None, keep: str = "",
) -> Optional[str]:
    """Remove the ephemeral dispatch worktree.  Idempotent.

    **L3 provider-lane reap (2026-08-08):** the worktree is CLASSIFIED before
    removal using the shared ``tmux_worktree.classify()`` — the same single
    implementation the tmux lane uses.  The classification determines whether
    the branch must be preserved (``committed`` → local branch kept, ``dirty``
    → entire worktree locked).  A failed remote check (ls-remote timeout,
    network error) is fail-closed: the classification falls back to
    ``committed`` and the branch survives.

    **OI-1629b (review-gate teardown):** when *review_only* is True, the
    worktree's index and working tree are reset to the recorded base BEFORE
    classification.  A review-gate worker may materialize the PR diff into
    the worktree (``git checkout origin/<branch> -- <file>``) to run tests
    against the checked-out tree; that staged reproduction is disposable —
    the gate's verdict is captured as an inline report, not as files, and the
    worker is dispatched with ``--no-auto-commit``.  The reset only fires
    when HEAD still equals the recorded base (no local commits were made),
    so real work is never discarded: if the worker committed anything, or the
    base is unresolvable, teardown degrades to normal classification and the
    worktree is preserved exactly as a normal dirty/committed dispatch would
    be.  The default ``review_only=False`` keeps the normal build-dispatch
    salvage rule (dirty → lock forever) untouched.

    When *terminal_id* is provided, a ``provider_teardown_worktree`` event is
    emitted via ``EventStore`` with the same metadata fields
    (``worktree_state``, ``branch_kept_local``, ``branch_kept_remote``,
    ``preserved_path``) as the tmux lane's ``interactive_teardown_worktree``.

    OI-1232: releases this process's occupancy lock (see ``_acquire_occupancy``)
    unconditionally, before anything else — the calling process is done with
    the worktree the moment teardown starts, regardless of what classification
    or reap decide to do with it.  It never TAKES the occupancy lock, so a
    caller that holds the lock through its own description
    (``remove_dispatch_worktree_if_present``) keeps holding it here.

    *data_dir* pins the claim registry and the event store to one explicit
    data dir (``<data_dir>/state/dispatch_worktree_claims``,
    ``<data_dir>/events``) instead of this process's ambient resolution — for
    a parent tearing down the worktree of a child it pinned to that dir.  It
    pins the lane file archive (``<data_dir>/salvage/lane-files``) too.

    OI-3507: files in ``.vnx/report`` and ``.vnx/pr`` that are not in
    ``unified_reports`` are archived before anything deletes them.  When that
    fails the tree is kept like a ``dirty`` one: locked, claim kept, ``"dirty"``
    returned, the reason in the WARN and in the events' ``preserved_reason``.

    Returns the classification the worktree was reaped under, or None when it
    was already absent.  Returns ``"location_unresolved"`` when the worktree
    root cannot be resolved (``WorktreeLocationError``, e.g. the scratch volume
    is unmounted): absence is not proven, so the claim is kept and only this
    process's occupancy lock for the dispatch is released.  The same value is
    returned when the claim names a tree outside the root of now that may not
    be deleted: tree and claim are kept.
    Called on both success and failure paths.
    Best-effort — never raises on an unresolvable location.
    """
    root = _resolve_project_root(project_root)
    wt_path, outcome = _resolve_teardown_target(root, dispatch_id, data_dir)
    if wt_path is None:
        return outcome

    # OI-861 hard refusal on teardown: never reap a worktree that is stamped
    # for a DIFFERENT dispatch id.
    claim = _read_claim(dispatch_id, root, data_dir)
    if claim is not None:
        _claim_belongs_to_or_raise(dispatch_id, claim, wt_path)

    # ── OI-975: detect HEAD jumps in the main checkout ─────────────────────
    # Compare the main checkout HEAD captured at worktree creation against the
    # current HEAD.  A difference means something (or someone) ran `git checkout`
    # in the main checkout during this dispatch — a governance break because the
    # main checkout's checked-out branch no longer matches what the dispatch was
    # launched against.  This check is DEFAULT-PATH (no flag), best-effort
    # (never raises), and namedrops the dispatch_id so the warning is traceable.
    _claim_main_head = (claim or {}).get("main_head_sha", "")
    if _claim_main_head:
        _warn_main_head_jump(root, dispatch_id, _claim_main_head)

    # ── OI-1149/OI-1061: detect fabric-version drift during the dispatch ───
    # The worktree's fabric version was frozen at creation time (the
    # ~/.vnx-system/current symlink target).  If it differs now, a `vnx
    # update` (or equivalent) ran WHILE this dispatch was in flight — the
    # fabric the worker actually ran under moved out from under it mid-run.
    # Best-effort, never raises: an unreadable marker on either side degrades
    # to "no comparison", never a false drift.
    _claim_fabric_version = (claim or {}).get("fabric_version", "")
    _current_fabric_version = _resolve_fabric_version_marker()
    if _claim_fabric_version and _current_fabric_version and _current_fabric_version != _claim_fabric_version:
        log.warning(
            "OI-1149/OI-1061 FABRIC VERSION DRIFT: dispatch %s was created "
            "against fabric %r but the fabric is now %r — the shared install "
            "moved (e.g. `vnx update`) while this dispatch was in flight",
            dispatch_id, _claim_fabric_version, _current_fabric_version,
        )

    # ── L3: classify before removing ──────────────────────────────────────
    # Build a WorktreeHandle from the claim so we can call the single
    # canonical classify() in tmux_worktree — no duplicate classification.
    # Fall back to safe defaults when the claim predates the L3 fields.
    safe_id = _sanitize_dispatch_id(dispatch_id)
    _claim_base_sha = (claim or {}).get("base_sha", "")
    _claim_branch = (claim or {}).get("branch", "") or f"dispatch/{safe_id}"
    _claim_base_ref = (claim or {}).get("base_ref", "") or "origin/main"

    # If the claim is missing base_sha (pre-L3 claim), derive it from the
    # base ref at teardown time.  This is a fallback: the base ref may have
    # advanced since the worktree was created, but a stale base_sha is still
    # safer than skipping classification entirely.
    if not _claim_base_sha:
        _claim_base_sha = _resolve_teardown_base_sha(root, dispatch_id, _claim_base_ref)

    # ── OI-1629b: review-gate teardown resets the disposable PR reproduction ─
    # A review-gate worker may have materialized the PR diff into the worktree
    # (``git checkout origin/<branch> -- <file>`` stages the PR's file content)
    # so it can run tests against the checked-out tree.  That staged state is
    # not real work — the gate's verdict is captured inline, and the worker is
    # dispatched with --no-auto-commit — so teardown discards it before
    # classification.  The reset only fires when HEAD still equals the recorded
    # base: a local commit means the worker produced real work, and teardown
    # degrades to normal classification (which preserves it).  Best-effort:
    # any git failure also degrades to normal classification.
    keep_reason = keep or (_review_only_reset(wt_path, dispatch_id, _claim_base_sha, root, data_dir)
                           if review_only and _claim_base_sha else "")

    from tmux_worktree import WorktreeHandle, classify, reap  # noqa: PLC0415

    handle = WorktreeHandle(
        path=wt_path, branch=_claim_branch, base_sha=_claim_base_sha,
        base_ref=_claim_base_ref, dispatch_id=safe_id, repo_root=root,
    )

    classification = "dirty" if keep_reason else _keep_unpublished_head(wt_path, classify(handle))
    log.info(
        "remove_dispatch_worktree: classified %s as %s (branch=%s base_sha=%s)",
        dispatch_id, classification, _claim_branch,
        _claim_base_sha[:8] if _claim_base_sha else "?",
    )

    # ── OI-873 / OI-877: process cleanup ─────────────────────────────────
    # Kill processes still running inside this worktree BEFORE removal.
    # Only needed when the worktree WILL be removed (clean/pushed/committed);
    # dirty worktrees are preserved — their processes may still be useful.
    if classification in ("clean", "pushed", "committed"):
        try:
            from worktree_process_cleanup import kill_worktree_processes  # noqa: PLC0415
            kill_worktree_processes(wt_path)
        except Exception as _proc_exc:
            log.warning(
                "remove_dispatch_worktree: process cleanup failed for %s: %s — "
                "continuing with worktree removal",
                dispatch_id, _proc_exc,
            )
        try:
            from dispatch_process_registry import (  # noqa: PLC0415
                kill_dispatch_pgids,
                release_dispatch_pgids,
            )
            kill_dispatch_pgids(dispatch_id, repo_root=root)
            release_dispatch_pgids(dispatch_id, repo_root=root)
        except Exception as _pgid_exc:
            log.warning(
                "remove_dispatch_worktree: pgid-based process cleanup failed for "
                "%s: %s — continuing with worktree removal",
                dispatch_id, _pgid_exc,
            )
        # OI-3507: after the kills, so nothing writes a lane file behind the archive.
        if keep_reason := _archive_lane_files(wt_path, dispatch_id, root, data_dir):
            classification = "dirty"

    # ── L3: reap per classification ───────────────────────────────────────
    reap_result = reap(handle, classification)

    # Clear the claim when the worktree was removed (clean/pushed/committed).
    # A dirty worktree stays claimed so a later dispatch mapping to the same
    # safe id knows this slot is occupied.
    if reap_result.removed:
        _clear_claim(dispatch_id, root, data_dir)

    # ── L3: emit worktree_state event ─────────────────────────────────────
    if terminal_id:
        _emit_provider_teardown_events(
            terminal_id, dispatch_id, classification, reap_result, claim,
            fabric_versions=(_claim_fabric_version, _current_fabric_version),
            data_dir=data_dir, keep_reason=keep_reason, moved=_moved_tree(root, dispatch_id, wt_path),
        )
    return classification


def _warn_main_head_jump(root: Path, dispatch_id: str, _claim_main_head: str) -> None:
    """OI-975 HEAD-jump warning, extracted from remove_dispatch_worktree (golf schoon R34)."""
    try:
        _current_head_result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        )
        _current_head = _current_head_result.stdout.strip()
        if _current_head and _current_head != _claim_main_head:
            log.warning(
                "OI-975 HEAD-JUMP DETECTED: main checkout HEAD changed "
                "during dispatch %s (was %s, now %s) — the checkout no longer "
                "matches what this dispatch was launched against, so any "
                "post-dispatch verification on this checkout may measure "
                "different code than the dispatch actually built",
                dispatch_id,
                _claim_main_head[:12],
                _current_head[:12],
            )
    except subprocess.CalledProcessError:
        log.debug(
            "remove_dispatch_worktree: cannot resolve current HEAD for %s; "
            "HEAD-jump check skipped",
            dispatch_id,
        )


def _resolve_teardown_base_sha(root: Path, dispatch_id: str, _claim_base_ref: str) -> str:
    """Pre-L3 claim fallback: base_sha from the base ref at teardown (golf schoon R34)."""
    try:
        sha_result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", _claim_base_ref],
            check=True, capture_output=True, text=True,
        )
    except subprocess.CalledProcessError:
        log.warning(
            "remove_dispatch_worktree: cannot resolve base_ref %r for %s; "
            "treating as dirty (fail-closed)",
            _claim_base_ref, dispatch_id,
        )
        return ""
    return sha_result.stdout.strip()


def _archive_lane_files(wt_path: Path, dispatch_id: str, root: Path, data_dir: Optional[Path]) -> str:
    """OI-3507: archive the lane files of a tree that is about to lose them.
    ``""`` when nothing is lost, else the reason the tree must stay (logged).  Never raises."""
    try:
        from worktree_lane_files import archive_before_teardown  # noqa: PLC0415
        refusal, folder = archive_before_teardown(wt_path, root, data_dir)
    except Exception as exc:
        refusal, folder = f"lane_archive_failed: {type(exc).__name__}: {exc}", None
    if folder is not None:
        log.info("remove_dispatch_worktree: lane files of %s archived in %s", dispatch_id, folder)
    if refusal:
        log.warning("remove_dispatch_worktree: keeping %s of dispatch %s — %s (OI-3507)",
                    wt_path, dispatch_id, refusal)
    return refusal


def _review_only_reset(
    wt_path: Path, dispatch_id: str, _claim_base_sha: str, root: Path, data_dir: Optional[Path]
) -> str:
    """OI-1629b review-gate reset, extracted from remove_dispatch_worktree (golf schoon R34).

    The reset deletes lane files that are staged or not ignored, so they are archived first.
    Returns the reason the tree must stay when that fails (no reset then), else ``""``."""
    try:
        _head_result = subprocess.run(
            ["git", "-C", str(wt_path), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        )
        _wt_head = _head_result.stdout.strip()
    except subprocess.CalledProcessError:
        _wt_head = ""

    if _wt_head and _wt_head == _claim_base_sha:
        if keep_reason := _archive_lane_files(wt_path, dispatch_id, root, data_dir):
            return keep_reason
        try:
            subprocess.run(
                rescue_argv(wt_path, "reset", "--hard", _claim_base_sha),
                check=True, capture_output=True, text=True,
            )
            subprocess.run(
                rescue_argv(wt_path, "clean", "-fd"),
                check=True, capture_output=True, text=True,
            )
            log.info(
                "remove_dispatch_worktree: review_only reset %s to base %s "
                "(no local commits — disposable PR reproduction discarded)",
                dispatch_id, _claim_base_sha[:8],
            )
        except subprocess.CalledProcessError as _reset_exc:
            log.warning(
                "remove_dispatch_worktree: review_only reset failed for %s: %s — "
                "degrading to normal classification (worktree may be preserved)",
                dispatch_id, _reset_exc,
            )
    else:
        log.info(
            "remove_dispatch_worktree: review_only skip reset for %s "
            "(HEAD=%s base=%s) — local commits present, degrading to normal "
            "classification so real work is never discarded",
            dispatch_id, (_wt_head or "?")[:8], _claim_base_sha[:8],
        )
    return ""


def _emit_provider_teardown_events(
    terminal_id: str,
    dispatch_id: str,
    classification: str,
    reap_result,
    claim: "dict | None",
    *,
    fabric_versions: "tuple[str, str]",
    data_dir: Optional[Path],
    keep_reason: str = "",
    moved: "dict | None" = None,
) -> None:
    """Emit ``provider_teardown_worktree`` (+ ``provider_teardown_preserved``
    for a dirty tree) under *terminal_id*.  Never raises.

    The event store is ``<data_dir>/events`` when *data_dir* is given, else
    the ambient ``EventStore()`` resolution — the same dir the claim registry
    was read from in ``remove_dispatch_worktree``.
    """
    fabric_at_create, fabric_at_teardown = fabric_versions
    preserved_path = str(reap_result.preserved_path) if reap_result.preserved_path else None
    kept = {"preserved_reason": keep_reason} if keep_reason else {}
    try:
        from event_store import EventStore  # noqa: PLC0415
        store = EventStore(events_dir=Path(data_dir) / "events" if data_dir is not None else None)
        store.append(
            terminal_id,
            {
                "type": "provider_teardown_worktree",
                "dispatch_id": dispatch_id,
                "data": {
                    "worktree_state": classification,
                    "branch_kept_local": reap_result.branch_kept_local,
                    "branch_kept_remote": reap_result.branch_kept_remote,
                    "preserved_path": preserved_path, **kept, **(moved or {}),
                    "fabric_version_at_create": fabric_at_create or None,
                    "fabric_version_at_teardown": fabric_at_teardown or None,
                    "unpushed_local_commits_at_create": (claim or {}).get(
                        "unpushed_local_commits"
                    ),
                },
            },
        )
        if classification == "dirty":
            store.append(
                terminal_id,
                {
                    "type": "provider_teardown_preserved",
                    "dispatch_id": dispatch_id,
                    "data": {"preserved_path": preserved_path, **kept},
                },
            )
        log.info(
            "remove_dispatch_worktree: emitted provider_teardown_worktree "
            "state=%s for %s",
            classification, dispatch_id,
        )
    except Exception as _event_exc:
        log.warning(
            "remove_dispatch_worktree: event emission failed for %s: %s",
            dispatch_id, _event_exc,
        )


def _hold_occupancy_for_reap(
    dispatch_id: str, wt_path: Path, root: Path, data_dir: Optional[Path]
) -> "tuple[object | None, str]":
    """Take *wt_path*'s occupancy lock exclusively for a parent-side reap.

    Returns ``(fh, "")`` with ``LOCK_EX`` held on *fh*, or ``(None, reason)``
    when the reap must be skipped.  The lock is taken NON-blocking: a live
    holder (a sibling dispatch still running in the tree, or this very
    process) means hands off, never a wait.

    *fh* is deliberately NOT registered in ``_OCCUPANCY_LOCKS``:
    ``remove_dispatch_worktree`` opens with ``_release_occupancy(wt_path)``,
    which would drop a registered lock the instant teardown starts.  Kept out
    of that map, the lock stays held through the whole teardown and a sibling
    ``create_dispatch_worktree`` re-entry gets ``WorktreeOccupied`` meanwhile.
    The caller releases it with ``_unlock_and_close``.

    A reap is destructive, so it proceeds on positive evidence only: the lock
    file must exist under the registry of *data_dir* (it is opened, never
    created — a tree created under another registry is not provably this
    run's), and the claim must name *dispatch_id* for exactly this path.
    Anything else is a skip with the reason named.
    """
    if str(Path(wt_path).resolve()) in _OCCUPANCY_LOCKS:
        return None, "this process itself occupies the worktree"
    lock_path = _occupancy_lock_path(_sanitize_dispatch_id(dispatch_id), root, data_dir)
    try:
        fh = open(lock_path, "r")
    except FileNotFoundError:
        return None, (
            f"no occupancy record at {lock_path}; the tree was not created under "
            f"this data dir, so it is not provably this run's"
        )
    try:
        locked = _flock_exclusive_nonblocking(fh)
    except OSError:
        fh.close()
        raise
    if not locked:
        fh.close()
        return None, f"occupancy lock {lock_path} is held by a live process"
    claim = _read_claim(dispatch_id, root, data_dir)
    reason = ""
    if claim is None:
        reason = f"no claim for this dispatch under {_claim_dir(root, data_dir)}"
    else:
        try:
            _claim_belongs_to_or_raise(dispatch_id, claim, wt_path)
        except WorktreeClaimError as exc:
            reason = f"the claim refuses this identity: {exc}"
    if reason:
        _unlock_and_close(fh, wt_path)
        return None, reason
    return fh, ""


def _call_on_reaped(
    on_reaped: Optional[Callable[[Path], None]], classification: str, wt_path: Path, root: Path
) -> None:
    """Call *on_reaped* only for a classification that removes, with the tree really gone."""
    if on_reaped and classification in ("clean", "pushed", "committed") and not wt_path.exists():
        on_reaped(root)


def remove_dispatch_worktree_if_present(
    dispatch_id: str,
    *,
    project_root: Optional[Path] = None,
    review_only: bool = True,
    data_dir: Optional[Path] = None,
    terminal_id: str = "",
    on_reaped: Optional[Callable[[Path], None]] = None,
) -> bool:
    """Reap a dispatch worktree that may have outlived its lane.  Never raises.

    A provider-lane child (``provider_dispatch.py``) creates its isolated
    worktree itself and removes it in its own ``finally``.  When the parent
    kills that child for exceeding ``subprocess.run(timeout=...)`` (SIGKILL),
    the child's ``finally`` never runs and the parent holds no handle to the
    tree — measured 2026-10-24: eleven ``dispatch-{glm,kimi,deepseek}-gate-*``
    worktrees left behind under ``.vnx-data/worktrees/``.  This is the
    parent-side safety net; ``reap_child_worktree_on_exit`` is the wrapper a
    caller puts around the child.

    The project root is resolved exactly the way the child resolved it —
    ``resolve_consumer_project_root()``, the ``vnx_paths`` PROJECT_ROOT
    resolution ``provider_dispatch`` passes into ``create_dispatch_worktree``
    — never a hard-coded path.  The path comes from the same
    ``_dispatch_worktree_dir`` the allocator used, so a
    ``VNX_BENCH_WORKTREE_ROOT`` relocation is honored too.

    The tree is touched only while this call holds its occupancy lock
    exclusively (``_hold_occupancy_for_reap``): a duplicate dispatch that
    exited on ``WorktreeOccupied`` must never reap the tree its live sibling
    is still working in.  The lock is held through ``remove_dispatch_worktree``
    — which releases only locks registered in ``_OCCUPANCY_LOCKS`` and never
    takes one, so it cannot deadlock on it — and released in a ``finally``.

    *data_dir* is the data dir the child was pinned to: the claim registry,
    the occupancy lock and the teardown event are read from and written to
    that dir, not this process's ambient one.  *terminal_id* is forwarded so
    ``remove_dispatch_worktree`` emits its ``provider_teardown_worktree`` event.

    *review_only* (default True) discards a gate seat's disposable PR
    reproduction, only while HEAD still equals the recorded base.
    *on_reaped* gets the project root, under the lock, once the tree is gone.

    Every decision is logged at INFO with the dispatch id and the path: the
    classification the tree was reaped under, or the reason it was not.
    Returns True when the teardown ran, False when the tree was absent (no git
    call is made), the reap was skipped, or the teardown raised.  Any exception
    is logged and swallowed — this runs from a caller's ``finally`` and must
    never replace the exception propagating there.  Raises nothing.
    """
    wt_path: Optional[Path] = None
    lock_fh = None
    try:
        root = (
            Path(project_root).resolve()
            if project_root is not None
            else resolve_consumer_project_root()
        )
        wt_path = _parent_teardown_path(root, dispatch_id, data_dir)
        if not wt_path.exists():
            log.info(
                "parent-side reap skipped for dispatch %s (worktree %s): already absent",
                dispatch_id, wt_path,
            )
            return False
        lock_fh, skip_reason = _hold_occupancy_for_reap(dispatch_id, wt_path, root, data_dir)
        if lock_fh is None:
            log.info(
                "parent-side reap skipped for dispatch %s (worktree %s): %s",
                dispatch_id, wt_path, skip_reason,
            )
            return False
        classification = remove_dispatch_worktree(
            dispatch_id, project_root=root, terminal_id=terminal_id,
            review_only=review_only, data_dir=data_dir,
        )
        if classification == LOCATION_UNRESOLVED:
            log.warning(
                "parent-side reap of dispatch %s (worktree %s): location unresolved, "
                "tree not reaped", dispatch_id, wt_path,
            )
            return False
        log.info(
            "parent-side reap of dispatch %s (worktree %s): classified %s",
            dispatch_id, wt_path, classification,
        )
        _call_on_reaped(on_reaped, classification, wt_path, root)
        return True
    except Exception as exc:  # vnx-silent-except: a caller's finally must not be replaced
        log.warning(
            "remove_dispatch_worktree_if_present: teardown failed for dispatch %s "
            "(worktree %s): %s",
            dispatch_id,
            wt_path if wt_path is not None else "<unresolved>",
            exc,
        )
        return False
    finally:
        if lock_fh is not None:
            _unlock_and_close(lock_fh, wt_path)


@contextmanager
def reap_child_worktree_on_exit(
    dispatch_id: str,
    *,
    data_dir: Path,
    terminal_id: str,
    review_only: bool = True,
    on_reaped: Optional[Callable[[Path], None]] = None,
):
    """Wrap a child that creates its own dispatch worktree; reap it on exit.

    Records BEFORE the child runs whether the worktree path already exists.
    A tree that existed before was not created by this child run — a live
    sibling's, or one preserved by an earlier run — and is never reaped,
    whatever the lock says.  A path that cannot be measured before the run
    counts the same way: an unmeasured tree is never reaped.  Only a tree that
    appeared during the run goes to ``remove_dispatch_worktree_if_present``
    on exit, which still demands the exclusive occupancy lock (a sibling may
    have created it concurrently and still hold it).

    The body's outcome is never altered: an exception raised in it (for
    example ``subprocess.TimeoutExpired``) propagates after the reap.
    """
    root: Optional[Path] = None
    wt_path: Optional[Path] = None
    skip_reason = ""
    try:
        root = resolve_consumer_project_root()
        wt_path = _parent_teardown_path(root, dispatch_id, data_dir)
        if wt_path.exists():
            skip_reason = "the worktree existed before the run, so this run did not create it"
    except Exception as exc:  # vnx-silent-except: the reason is logged at exit and the reap is skipped
        skip_reason = f"the worktree path could not be measured before the run ({exc})"
    try:
        yield
    finally:
        if skip_reason:
            log.info(
                "parent-side reap skipped for dispatch %s (worktree %s): %s",
                dispatch_id, wt_path if wt_path is not None else "<unresolved>", skip_reason,
            )
        else:
            remove_dispatch_worktree_if_present(
                dispatch_id, project_root=root, review_only=review_only,
                data_dir=data_dir, terminal_id=terminal_id, on_reaped=on_reaped,
            )
            from event_store import EventStore  # noqa: PLC0415 -- no later step archives; never raises
            EventStore(events_dir=Path(data_dir) / "events").archive_completed_stream(terminal_id, dispatch_id)
