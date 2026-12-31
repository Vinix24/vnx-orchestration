"""dispatch_bridge.py — legacy-caller → single-entry door bridge (PR-12).

Three legacy callers (pool_worker_runner.py,
headless_dispatch_daemon.py, claude_adapter.py) historically delivered work
WITHOUT going through the door (dispatch_cli.run_dispatch). This module is the
ONE shared bridge that turns each caller's legacy inputs into a genuinely-staged
door spec-bundle, then drives it through run_dispatch — so every dispatch path
funnels through the same validate → snapshot → compile_plan → permit → execute
gate.

SECURITY (the surface codex reviews hardest): `stage_spec_bundle` is the FIRST
writer of a `dispatch-spec.json` bundle, so it is the trust boundary. It is
non-forgeable by construction:
  * staging_id is DERIVED from dispatch_id (never caller free-text) and validated
    against dispatch_spec._ID_RE BEFORE any path join — kills path traversal.
  * the data root is resolved via the SAME helper the door uses
    (dispatch_cli._resolve_data_dir) — bridge and door never disagree on root.
  * the pending root is anchored (must resolve inside data_dir) BEFORE writing —
    a pre-planted symlinked pending/ is refused at write time, not just at read.
  * instruction + spec are written as fresh regular files (atomic_io) inside the
    bundle dir; instruction_file is the literal absolute child path (no symlink).
  * instruction_sha256 is pre-bound over the exact written bytes, so the door's
    TOCTOU re-read matches.
The door re-checks all of this (P0-2 containment) — this is defense-in-depth on
both write and read, not a loosening of any check.

BILLING SAFETY: this module spawns nothing itself; it calls run_dispatch, which
owns lane selection (claude→headless). No Anthropic SDK import.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import sys
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

_LIB_DIR = str(Path(__file__).resolve().parent)
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from atomic_io import atomic_write_json, atomic_write_text  # noqa: E402
from project_scope import TenantUnresolved
from permission_policy import PermissionPolicyRefused  # noqa: E402
from worker_permissions import resolve_worker_profile  # noqa: E402
from dispatch_spec import (  # noqa: E402
    _ID_RE,
    _validate_skill_slug,
    DEADLINE_SECONDS_MAX,
    DEADLINE_SECONDS_MIN,
    LEGACY_GATE_SENTINELS,
    Provider,
    REGISTERED_GATE_NAMES,
    retired_gate_hint,
)
from skill_prefix import resolve_skill_dir, skill_search_paths  # noqa: E402
from stage_origin import origin_main_sha, record_declared_edge, resolve_round_base  # noqa: E402
from rework_attribution import ROUND_CAUSES  # noqa: E402

# Legacy provider/mode strings → the closed Provider enum value. Legacy callers
# emit tmux-mode strings (e.g. "codex_cli"); normalize them here so the door's
# Provider() construction never rejects a legitimate dispatch.
_PROVIDER_ALIASES = {
    "claude": "claude",
    "claude_cli": "claude",
    # 'claude_code' is the tmux-domain string for claude terminals (panes.json, VNX_T*_PROVIDER). Without this alias the door-flip provider
    # propagation would canonicalize 'claude_code' -> Provider('claude_code') -> ValueError ->
    # bridge REJECT on every claude subprocess-routed worker. Map it to the closed enum value.
    "claude_code": "claude",
    "codex": "codex",
    "codex_cli": "codex",
    "kimi": "kimi",
    "kimi_cli": "kimi",
    "gemini": "gemini",
    "gemini_cli": "gemini",
    "litellm:deepseek": "litellm:deepseek",
    # glm-via-harness-only: GLM ALWAYS runs via the claude-CLI harness (glm-harness), never the
    # plain single-shot litellm runner. Any legacy caller emitting litellm:zai / zai / glm is
    # normalized to glm-harness AT THE DOOR. The benchmark does NOT go through this bridge (it
    # dispatches via provider_dispatch directly), so its litellm:zai baselines are untouched.
    "litellm:zai": "glm-harness",
    "zai": "glm-harness",
    "glm": "glm-harness",
    "glm-harness": "glm-harness",
    "litellm:moonshot": "litellm:moonshot",
    "deepseek-harness": "deepseek-harness",
    "local-gemma": "local-gemma",
    "auto": "auto",
    # OI-962: empty/None provider must resolve to AUTO so the smart router can
    # fill in provider+model BEFORE validation.  Previously this resolved to
    # "claude", which meant the router never saw the dispatch and kimi-pinned
    # workers rejected provider=claude + model=kimi-k3 on constraint violation.
    "": "auto",
}


def _canonical_provider(raw: Optional[str]) -> Provider:
    """Map a legacy provider/mode string to a Provider enum member.

    Raises ValueError on an unknown string (caught by the caller → clean reject).
    """
    key = (raw or "").strip().lower()
    canonical = _PROVIDER_ALIASES.get(key, key)
    return Provider(canonical)


# Legacy lifecycle PHASE names that leak into the gate field — not review gates.
# The sentinel set itself lives in dispatch_spec.LEGACY_GATE_SENTINELS (next to
# the closed ``Gate`` enum) so the two validation paths — this bridge and the
# door's dispatch_spec.validate() Rule 16 — can never drift apart (OI-845).
def _canonical_gate(raw: Optional[str]) -> str:
    """Validate a gate name against ``REGISTERED_GATE_NAMES`` (OI-845).

    An empty/blank value means "no gate assigned" and passes through as ``""`` —
    the same "unset" convention ``stage_spec_bundle`` already uses for ``gate``.
    Any non-empty value that is not a registered gate name raises ValueError
    naming the invalid value and listing the valid ones, instead of silently
    writing an unenforceable gate into the spec (a dispatch staged with
    ``gate="codex"`` previously wrote that string through unchecked and the gate
    simply never ran).

    The registry is the same one the door's Rule 16 reads, so a gate this bridge
    stages is a gate the door will accept at fire time. Reading the bare ``Gate``
    enum here refused ``deepseek_gate`` while ``vnx gate --only deepseek_gate``
    ran it.

    Members of ``LEGACY_GATE_SENTINELS`` are special-cased to the same
    empty-gate sentinel — see that constant's docstring for why they normalise
    instead of raising or joining the registry.
    """
    key = (raw or "").strip()
    if not key or key.lower() in LEGACY_GATE_SENTINELS:
        return ""
    if key not in REGISTERED_GATE_NAMES:
        valid = ", ".join(sorted(REGISTERED_GATE_NAMES))
        raise ValueError(
            f"gate {key!r} is not a recognized gate name{retired_gate_hint(key)}; "
            f"valid gates are: {valid}"
        )
    return key


def _data_dir(project_id: "Optional[str]" = None) -> Path:
    """Resolve the data root EXACTLY as the door does (no divergence).

    ``project_id`` (when given) is the authoritative tenant, so the bundle stages into
    THAT project's central store instead of the ambient ``vnx-dev`` default. This keeps
    the physical staging location coherent with the spec's declared ``project_id`` — the
    invariant the door's ADR-007 guard now validates against.
    """
    from dispatch_cli import _resolve_data_dir  # noqa: PLC0415
    return _resolve_data_dir(project_id)


def _project_id() -> str:
    from dispatch_cli import _resolve_project_id  # noqa: PLC0415
    return _resolve_project_id()


# Ref prefixes a work_ref may carry (mirrors phantom_guard._normalize_branch_name
# and dispatch_spec.validate Rule 15 — the same three-prefix strip, so all three
# readers agree on what "the branch name" is).
_WORK_REF_PREFIXES = ("refs/heads/", "refs/remotes/origin/", "origin/")


def resolve_parent_dispatch(
    dispatch_id: str,
    work_ref: Optional[str],
    parent_dispatch: Optional[str],
) -> Optional[str]:
    """Derive ``parent_dispatch`` from ``work_ref`` when the caller left it unset.

    The measured gap (D2, dlv-e5bdf6c502cf): only 2.7% of receipts since 21-09
    carried ``parent_dispatch``, even though a fix-forward/rebase dispatch already
    declares its lineage via ``work_ref="dispatch/<X>"`` (the branch of the
    dispatch it continues) — nothing folded that into ``parent_dispatch``, so
    rework and first-pass yield stayed unmeasurable.

    Rule (the distinction comes from the BRANCH, never from whether ``pr_id`` is
    set):
      * ``work_ref`` names a DIFFERENT dispatch's branch (``dispatch/<X>`` with
        ``X != dispatch_id``, after stripping a leading ref/remote prefix): this is
        a continuation of X.
          - no explicit ``parent_dispatch``: derive it as X (logged).
          - explicit ``parent_dispatch == X``: pass through unchanged.
          - explicit ``parent_dispatch`` set to anything else: refused — two
            different lineages for one bundle is always a caller bug, never a
            legitimate override.
      * no ``work_ref``, or ``work_ref`` names this dispatch's OWN branch, or
        ``work_ref`` doesn't have the ``dispatch/<id>`` shape at all: first
        dispatch, no lineage to enforce — whatever ``parent_dispatch`` the caller
        passed (including ``None``) is returned unchanged. This also covers the
        escalation route (``stage_escalation_bundle``), which sets
        ``parent_dispatch`` explicitly and never sets ``work_ref``.
    """
    ref = (work_ref or "").strip()
    for _prefix in _WORK_REF_PREFIXES:
        if ref.startswith(_prefix):
            ref = ref[len(_prefix):]
            break
    explicit = (parent_dispatch or "").strip() or None

    predecessor: Optional[str] = None
    if ref.startswith("dispatch/"):
        candidate = ref[len("dispatch/"):]
        if candidate and candidate != dispatch_id:
            predecessor = candidate

    if predecessor is None:
        return explicit

    if explicit is None:
        logger.info(
            "resolve_parent_dispatch: derived parent_dispatch=%s from work_ref=%s "
            "for dispatch_id=%s",
            predecessor, ref, dispatch_id,
        )
        return predecessor

    if explicit != predecessor:
        raise ValueError(
            f"parent_dispatch {explicit!r} conflicts with the predecessor "
            f"{predecessor!r} derived from work_ref {work_ref!r} for dispatch_id "
            f"{dispatch_id!r} — refusing to stage a bundle with two different lineages"
        )

    return explicit


def _require_round_cause(raw: Optional[str]) -> Optional[str]:
    """The round cause (ADR-071), stripped and lowercased; a value outside ROUND_CAUSES is refused."""
    cause = (raw or "").strip().lower()
    if not cause:
        return None
    if cause not in ROUND_CAUSES:
        raise ValueError(f"round_cause {raw!r} is not one of {', '.join(ROUND_CAUSES)}")
    return cause


def _stage_lineage(
    dispatch_id: str,
    work_ref: Optional[str],
    parent_dispatch: Optional[str],
    origin_oi: Optional[str],
    origin_pr: Optional[int],
    root: Path,
    round_cause: Optional[str] = None,
) -> "tuple[Optional[str], Optional[str], dict, Optional[str]]":
    """``(parent_dispatch, edge_kind, evidence, edge_parent)``: the named origin (ADR-071 besluit 3) first,
    then ``resolve_parent_dispatch``'s one rule against ``work_ref``. ``edge_kind`` is None without an origin.
    ``evidence`` carries the validated ``round_cause``. ``edge_parent`` is the spec's parent, else the
    delivery of a round or split id (the spec itself keeps no parent then)."""
    from rework_metrics import delivery_of
    from stage_origin import merge_origin_into_parent, resolve_origin  # noqa: PLC0415

    cause = _require_round_cause(round_cause)

    origin, kind, evidence = resolve_origin(
        origin_oi, origin_pr, state_dir=root / "state", project_root=_project_root(),
    )
    explicit = merge_origin_into_parent(dispatch_id, origin, parent_dispatch)
    parent = resolve_parent_dispatch(dispatch_id, work_ref, explicit)
    if parent and not evidence:
        evidence = {"parent_dispatch": parent} if explicit else {"work_ref": (work_ref or "").strip()}
    delivery = delivery_of(dispatch_id)
    edge_parent = parent or (delivery if delivery != dispatch_id else None)
    if edge_parent and not evidence:
        evidence = {"delivery": edge_parent}
    return parent, kind, ({**evidence, "round_cause": cause} if cause else evidence), edge_parent


def _spec_origin_fields(origin_oi: Optional[str], origin_pr: Optional[int], round_cause: Optional[str],
                        difficulty: Optional[dict] = None) -> dict:
    """The optional origin and round-cause keys of the spec (each only when set), and its ``difficulty`` block."""
    return {"difficulty": difficulty, **({"origin_oi": origin_oi.strip()} if origin_oi else {}),
            **({"origin_pr": origin_pr} if origin_pr else {}),
            **({"round_cause": round_cause} if round_cause else {})}


DIFFICULTY_KEYS = ("line_budget", "plan_complexity", "route_reason", "file_count")
PLAN_COMPLEXITIES = ("low", "medium", "high")
ROUTE_REASON_MAX = 200


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_difficulty(difficulty: Optional[Mapping[str, Any]], path_count: int, deadline_seconds: int) -> dict:
    """The spec's ``difficulty`` block (herwerk ADR-071, decision rule part b), validated.

    Every key is present (``None`` for a value not given); ``file_count`` defaults to the number of
    dispatch paths. An unknown key, a wrong type or a value out of range is refused, never dropped.
    """
    _require_deadline_in_range(deadline_seconds)
    given = dict(difficulty) if difficulty is not None else {}
    unknown = sorted(str(k) for k in given if k not in DIFFICULTY_KEYS)
    if unknown:
        raise ValueError(f"difficulty has unknown keys {unknown}; allowed: {', '.join(DIFFICULTY_KEYS)}")
    budget, cx = given.get("line_budget"), given.get("plan_complexity")
    reason, count = given.get("route_reason"), given.get("file_count", path_count)
    if budget is not None and not (_is_int(budget) and budget > 0):
        raise ValueError(f"difficulty.line_budget must be an int > 0, got {budget!r}")
    if cx is not None and cx not in PLAN_COMPLEXITIES:
        raise ValueError(f"difficulty.plan_complexity must be one of {', '.join(PLAN_COMPLEXITIES)}, got {cx!r}")
    if reason is not None and not (isinstance(reason, str) and reason.strip() and len(reason) <= ROUTE_REASON_MAX):
        raise ValueError(f"difficulty.route_reason must be a non-empty str of at most {ROUTE_REASON_MAX} chars")
    if count is None:
        count = path_count
    if not (_is_int(count) and count >= 0):
        raise ValueError(f"difficulty.file_count must be an int >= 0, got {count!r}")
    return {"schema": 1, "line_budget": budget, "plan_complexity": cx,
            "route_reason": reason, "file_count": count}


class UnknownSkillError(ValueError):
    """A staged spec named a skill that exists in neither of the two skill trees.

    Raised at the trust boundary (``stage_spec_bundle``, the first writer of a
    ``dispatch-spec.json``) so an unknown skill fails loud at staging with both
    searched paths in the message, instead of being carried downstream to a lane
    that would silently inject nothing.
    """


def _project_root() -> Path:
    """Checkout whose skill trees a staged skill must exist in.

    Delegates to the door's own repo-root resolver (``dispatch_cli``) — the same
    delegation pattern ``_data_dir`` / ``_project_id`` already use — so the bridge
    never hardcodes a path and never disagrees with the door on the checkout.
    """
    from dispatch_cli import _resolve_repo_root  # noqa: PLC0415
    return _resolve_repo_root()


def _require_deadline_in_range(deadline_seconds: int) -> None:
    """Refuse an out-of-range deadline at the trust boundary (validate() Rule 11's range)."""
    if not (DEADLINE_SECONDS_MIN <= int(deadline_seconds) <= DEADLINE_SECONDS_MAX):
        raise ValueError(
            f"deadline_seconds must be in [{DEADLINE_SECONDS_MIN}, {DEADLINE_SECONDS_MAX}], "
            f"got {deadline_seconds}"
        )


def _require_known_skill(raw: Optional[str]) -> Optional[str]:
    """Normalize a staged skill name and require it to exist; return the slug or None.

    Format first (the slug rule lives beside ``_ID_RE`` in dispatch_spec, and the
    door applies the identical rule at validate() Rule 17), then existence via
    ``skill_prefix.resolve_skill_dir`` — the ONE resolver staging and the door's
    compile_plan rule (RS-2) share. The slug is checked BEFORE any path join.
    """
    slug = (raw or "").strip()
    if not slug:
        return None
    slug_err = _validate_skill_slug(slug)
    if slug_err is not None:
        raise ValueError(
            f"skill {raw!r} is not a valid skill slug ({slug_err}); a skill names one "
            "folder under skills/ or .claude/skills/"
        )
    root = _project_root()
    if resolve_skill_dir(root, slug) is None:
        searched = " and ".join(str(c) for c in skill_search_paths(root, slug))
        raise UnknownSkillError(f"skill {slug!r} not found; looked for {searched}")
    return slug


def _spec_dispatch_paths(dispatch_paths: tuple[dict, ...]) -> list[dict]:
    """The ``dispatch_paths`` entries as the spec file carries them."""
    return [
        {
            "path": str(PurePosixPath(str(p["path"]))),
            "access": p.get("access", "read_write"),
            "materialize_at_cwd": p.get("materialize_at_cwd") is True,
        }
        for p in dispatch_paths
    ]


def _warn_metadata_paths(dispatch_id: str, reason: str) -> None:
    """One stderr line for deliverable metadata staging could not use (never raises)."""
    print(
        f"[dispatch_bridge] dispatch {dispatch_id}: ignoring deliverable metadata "
        f"dispatch_paths ({reason}); staging without paths",
        file=sys.stderr,
    )


def _deliverable_metadata_paths(
    root: Path, project_id: str, dispatch_id: str,
) -> "Optional[list[dict]]":
    """The ``dispatch_paths`` the deliverable row of EXACTLY this dispatch carries (B10).

    The door's blast-radius check (ADR-096 B4b) and ``vnx deliverable fireable`` (B5)
    read the paths of a fire from its staged spec, while a deliverable already stores
    its scope in ``metadata_json.dispatch_paths`` (``vnx deliverable add|set
    --dispatch-paths``). A caller that passes no paths used to stage a spec without
    any, so the door saw ``scope_incomplete`` even though the deliverable knew them.

    The store is read READ-ONLY (``mode=ro``). This is fail-open BY DESIGN: a missing
    store, a missing row, unreadable/malformed metadata or a malformed path list all
    mean "no metadata paths" (``None``) — staging then proceeds exactly as before.
    Malformed paths are reported on stderr naming the dispatch and why; a deliverable
    row is never a precondition for staging, so this never raises.

    Only a DELIVERABLE row counts (``"deliverable": true``). The match is exact: a
    round/part id (``<id>-r2``, ``<id>-c``) has its own row and never inherits the
    base deliverable's paths.
    """
    db = root / "state" / "runtime_coordination.db"
    if not db.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error as exc:  # unreadable store: no metadata paths, never a staging failure
        logger.warning("dispatch_bridge: cannot open %s read-only (%s)", db, type(exc).__name__)
        return None
    try:
        row = conn.execute(
            "SELECT metadata_json FROM dispatches WHERE project_id = ? AND dispatch_id = ?",
            (project_id, dispatch_id),
        ).fetchone()
    except sqlite3.Error as exc:  # no dispatches table / unreadable row set: no metadata paths
        logger.warning(
            "dispatch_bridge: cannot read dispatches for %s (%s); no metadata paths",
            dispatch_id, type(exc).__name__,
        )
        return None
    finally:
        conn.close()
    if row is None:
        return None
    paths, malformed = parse_metadata_paths(row[0])
    if malformed:
        _warn_metadata_paths(dispatch_id, malformed)
    return paths


def parse_metadata_paths(raw_json: "Optional[str]") -> "tuple[Optional[list[dict]], Optional[str]]":
    """(path entries, why the blob is malformed) of one deliverable's ``metadata_json``.

    ``(None, None)``: no deliverable or no scope stated. ``(None, reason)``: malformed.
    Shared by staging (B10) and ``vnx deliverable fireable``, so both read one shape.
    """
    if not raw_json:
        return None, None
    try:
        metadata = json.loads(raw_json)
    except (TypeError, ValueError):
        return None, "metadata_json is not valid JSON"
    if not isinstance(metadata, dict):
        return None, "metadata_json is not a JSON object"
    if metadata.get("deliverable") is not True:
        return None, None
    raw_paths = metadata.get("dispatch_paths")
    if raw_paths is None or raw_paths == []:
        return None, None  # no scope stated is not malformed metadata
    if not isinstance(raw_paths, list):
        return None, f"dispatch_paths is not a list (got {type(raw_paths).__name__})"
    for path in raw_paths:
        if not isinstance(path, str) or not path.strip():
            return None, f"dispatch_paths is not a list of non-empty strings (got {path!r})"
    return [{"path": p, "access": "read_write", "materialize_at_cwd": False} for p in raw_paths], None


def _dispatch_paths_with_source(
    dispatch_paths: tuple[dict, ...], root: Path, project_id: str, dispatch_id: str,
) -> "tuple[tuple[dict, ...], str]":
    """The paths staging carries and where they came from (B10, ADR-096).

    ``dispatch_paths``: the caller's non-empty paths always win (source ``caller``). An
    empty tuple falls back to the deliverable row's ``metadata_json.dispatch_paths`` for
    EXACTLY this dispatch and project (source ``deliverable_metadata``); the metadata
    read never raises, so a missing or unreadable store, row or metadata is never an
    error — staging just carries no paths (source ``none``). ``dispatch_paths_source``
    on the spec records which of the three applied.
    """
    if dispatch_paths:
        return dispatch_paths, "caller"
    metadata_paths = _deliverable_metadata_paths(root, project_id, dispatch_id)
    if metadata_paths:
        return tuple(metadata_paths), "deliverable_metadata"
    return dispatch_paths, "none"


def _write_instruction_file(bundle_dir: Path, instruction_text: str) -> "tuple[Path, str]":
    """Write ``instruction.md`` into the bundle and pre-bind the hash of its exact bytes.

    The file is a fresh regular file and the hash is taken from the same text that
    was written, BEFORE the door reads the bundle — nothing can swap the file
    between the write and the door's TOCTOU check.
    """
    instruction_file = bundle_dir / "instruction.md"
    atomic_write_text(instruction_file, instruction_text)
    return instruction_file, hashlib.sha256(instruction_text.encode("utf-8")).hexdigest()


def policy_digest_for_role(role: str) -> Optional[str]:
    """The ``policy_digest`` of the permission policy composed for *role* (permissions P5).

    One composition for every spec creation site: ``resolve_worker_profile`` composes the
    policy through ``permission_policy.compose_policy``; this never computes a second digest.
    Evidence is fail-closed: an unreadable source, broken YAML, an unknown source key or a
    role in no register raises :class:`PermissionPolicyRefused` naming the reason. A fallback
    role, ``isolation: {}`` and an absent governance profile are degradations, not refusals.
    An empty role has no policy to prove: the door's validate() Rule 7 rejects it loud.
    """
    role = (role or "").strip()
    if not role:
        return None
    try:
        return resolve_worker_profile(role).policy_digest
    except PermissionPolicyRefused as exc:
        raise PermissionPolicyRefused(
            f"permission policy for role {role!r} cannot be proven [{exc.reason}]: {exc}; "
            "no spec staged",
            exc.reason,
        ) from exc


def _require_contained(root: Path, bundle_dir: Path) -> None:
    """ValueError when ``pending`` resolves outside *root*, or *bundle_dir* outside ``pending``.

    Runs before any mutation under ``pending``. ``resolve`` also follows a dangling symlink.
    """
    pending = root / "dispatches" / "pending"
    if not pending.resolve().is_relative_to(root):
        raise ValueError(
            f"refusing to stage: pending root {pending} resolves outside data root "
            f"{root} (symlink escape) — possible forged-promotion attempt"
        )
    if not bundle_dir.resolve().is_relative_to(pending.resolve()):
        raise ValueError(
            f"refusing to stage: bundle dir {bundle_dir} escapes pending root"
        )


def _make_bundle_dir(root: Path, staging_id: str) -> Path:
    """Create ``<root>/dispatches/pending/<staging_id>``, refusing any symlink escape."""
    bundle_dir = root / "dispatches" / "pending" / staging_id
    _require_contained(root, bundle_dir)
    bundle_dir.mkdir(parents=True, exist_ok=True)
    _require_contained(root, bundle_dir)
    return bundle_dir


def _require_staging_id(dispatch_id: str) -> str:
    """The staging id (= the dispatch id) when it is a safe directory name, else ValueError."""
    if not _ID_RE.match(dispatch_id or ""):
        raise ValueError(
            f"dispatch_id {dispatch_id!r} does not match the id regex; refusing to "
            "stage a bundle with an unsafe directory name"
        )
    return dispatch_id


_CLAIM_MARK = ".claim"


def claim_dispatch_id(dispatch_id: str, project_id: str) -> Path:
    """Claim a caller-chosen dispatch id: the pending bundle dir, created exclusively (OI-3197).

    Of two overlapping calls exactly one gets the dir; ``stage_spec_bundle`` then fills the SAME
    dir. ValueError when the id is unsafe, pending, used (receipt or row) or unreadable.
    """
    import dispatch_id_use  # noqa: PLC0415

    root = _data_dir(project_id).resolve()
    bundle_dir = root / "dispatches" / "pending" / _require_staging_id(dispatch_id)
    _require_contained(root, bundle_dir)
    _require_contained(root, _claim_lock_path(bundle_dir))
    bundle_dir.parent.mkdir(parents=True, exist_ok=True)
    _claim_dir(root, bundle_dir, dispatch_id)
    try:
        used = dispatch_id_use.use_of(root / "state", project_id, dispatch_id)
        problem = f"dispatch id {dispatch_id} was already used ({used}); pick another id" if used else None
    except (OSError, sqlite3.Error) as exc:
        problem = f"cannot tell whether dispatch id {dispatch_id} was used: {exc}"
    if problem:
        release_unstaged_claim(bundle_dir)
        raise ValueError(problem)
    return bundle_dir


def _claimer_is_dead(bundle_dir: Path) -> bool:
    """True when the claim marker names a gone process (unmarked: after 60 s)."""
    try:
        pid = int((bundle_dir / _CLAIM_MARK).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return time.time() - bundle_dir.stat().st_mtime > 60
    except (OSError, ValueError):
        return False  # an unreadable marker is not proof of death
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _claim_lock_path(bundle_dir: Path) -> Path:
    return bundle_dir.with_name(f".{bundle_dir.name}.claim.lock")


@contextlib.contextmanager
def _claim_lock(bundle_dir: Path):
    """Exclusive ``flock`` on ``.<id>.claim.lock`` beside the bundle dir, never renamed or deleted.

    The lock lives next to the dir, not inside it: the takeover renames the dir away, so a lock
    inside would follow the rename and a second caller would lock a different inode.
    """
    fd = os.open(_claim_lock_path(bundle_dir), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the flock; the file stays


def _claim_dir(root: Path, bundle_dir: Path, dispatch_id: str) -> None:
    """Create the claim dir exclusively, or take over a dead claimer's dir that has no spec.

    The whole sequence (check, rename, ``mkdir``, marker) runs under ``_claim_lock``, so of two
    overlapping calls exactly one gets the dir and a live claimer's dir is never renamed.
    """
    claimed = ValueError(f"dispatch id {dispatch_id} already has a pending bundle ({bundle_dir}); it is claimed")
    with _claim_lock(bundle_dir):
        for _ in range(2):
            try:
                bundle_dir.mkdir()
            except FileExistsError:
                if (
                    bundle_dir.is_symlink()  # never rename or delete a link
                    or (bundle_dir / "dispatch-spec.json").exists()
                    or not _claimer_is_dead(bundle_dir)
                ):
                    raise claimed from None
                stale = bundle_dir.with_name(f".stale-{bundle_dir.name}-{uuid.uuid4().hex[:8]}")
                _require_contained(root, bundle_dir)
                try:
                    bundle_dir.rename(stale)
                except OSError:
                    raise claimed from None
                shutil.rmtree(stale)
                continue
            (bundle_dir / _CLAIM_MARK).write_text(str(os.getpid()), encoding="utf-8")
            return
    raise claimed


def release_unstaged_claim(bundle_dir: Path) -> None:
    """Remove a claimed bundle dir that never got its ``dispatch-spec.json``; else only drop the marker.

    A symlinked or escaping dir is left alone with a warning, not raised: the caller releases after delivery.
    """
    if not bundle_dir.is_dir():
        return
    try:
        if bundle_dir.is_symlink():
            raise ValueError(f"bundle dir {bundle_dir} is a symlink")
        _require_contained(bundle_dir.parents[2], bundle_dir)  # <root>/dispatches/pending/<id>
    except ValueError as exc:
        logger.warning("claim not released, nothing deleted: %s", exc)
        return
    if (bundle_dir / "dispatch-spec.json").exists():
        (bundle_dir / _CLAIM_MARK).unlink(missing_ok=True)
    else:
        shutil.rmtree(bundle_dir)


_DOC_STYLE_KEY = "VNX_DOC_STYLE_FILE"
_DOC_STYLE_HEADING = "## Writing style (VNX_DOC_STYLE_FILE)"
_DOC_TASK_CLASSES = frozenset({"04_documentation", "06_design"})


def _norm_dispatch_path(entry: dict) -> str:
    """A dispatch-path entry as a plain posix string without a leading ``./``."""
    text = str(PurePosixPath(str(entry["path"])))
    return text[2:] if text.startswith("./") else text


def is_docs_dispatch(task_class: Optional[str], dispatch_paths: tuple[dict, ...]) -> bool:
    """True when a dispatch is documentation work, so staging appends the style file.

    The task class ``04_documentation`` or ``06_design`` decides on its own. Otherwise at
    least one path must lie outside ``changelog.d/`` and every such path must match
    ``docs/**`` or ``*.md``: a changelog fragment alone never makes a dispatch a docs
    dispatch, because every code dispatch carries one.
    """
    if (task_class or "").strip() in _DOC_TASK_CLASSES:
        return True
    paths = [_norm_dispatch_path(p) for p in dispatch_paths]
    outside = [p for p in paths if not p.startswith("changelog.d/")]
    return bool(outside) and all(p.startswith("docs/") or p.endswith(".md") for p in outside)


def _read_doc_style(raw: str) -> tuple[str, str]:
    """``(resolved path, content)`` of the configured style file; ValueError when unusable."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{_DOC_STYLE_KEY} must be an absolute or ~-relative path, got {raw!r}; no spec staged")
    try:
        resolved = path.resolve()
        content = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{_DOC_STYLE_KEY} {str(path)!r} cannot be read ({type(exc).__name__}); no spec staged") from exc
    if not content.strip():
        raise ValueError(f"{_DOC_STYLE_KEY} {str(resolved)!r} is empty; no spec staged")
    return str(resolved), content


def _doc_style_setting(project_id: str, root: Path) -> str:
    """The key's value for the dispatch's project, read from its own store; error is refusal."""
    import config_registry
    import config_store_db

    resolver = config_store_db.make_db_resolver(lambda _pid: root / "state", raise_on_error=True)
    value, source = config_registry.resolve_with_source(
        _DOC_STYLE_KEY, project_id, resolver, use_default_resolver=False, strict_resolver=True,
    )
    if source in config_registry.ERROR_SOURCES:  # unknown state is not "off" for a docs dispatch
        raise ValueError(f"{_DOC_STYLE_KEY} cannot be read ({source}); no spec staged")
    return (value or "").strip()


def _apply_doc_style(
    instruction_text: str, task_class: Optional[str], dispatch_paths: tuple[dict, ...],
    project_id: str, root: Path,
) -> tuple[str, dict]:
    """Append the style file to a docs dispatch's instruction; ``(text, extra spec fields)``.

    Unchanged (and no extra fields) when the dispatch is no docs dispatch or the key is
    empty. A set key whose file cannot be used refuses staging with a ValueError.
    """
    if not is_docs_dispatch(task_class, dispatch_paths):
        return instruction_text, {}
    raw = _doc_style_setting(project_id, root)
    if not raw:
        return instruction_text, {}
    path, content = _read_doc_style(raw)
    lead = "" if instruction_text.endswith("\n\n") else ("\n" if instruction_text.endswith("\n") else "\n\n")
    appended = f"{lead}{_DOC_STYLE_HEADING}\n\n{content}"
    digest = hashlib.sha256(appended.encode("utf-8")).hexdigest()
    return instruction_text + appended, {"doc_style_file": {"path": path, "sha256": digest}}


def stage_spec_bundle(
    *,
    instruction_text: str,
    dispatch_id: str,
    role: str,
    target_slot: str,
    project_id: Optional[str] = None,
    provider: str = "claude",
    model: Optional[str] = None,
    # RS-1: a skill the lane should inject. The spec declared + parsed it, but until
    # now no caller could write it; the name is verified at staging (below) and
    # carried onto the spec, where the envelope lanes read it.
    skill: Optional[str] = None,
    gate: str = "",
    dispatch_paths: tuple[dict, ...] = (),
    deadline_seconds: int = 3600,
    base_ref: Optional[str] = None,  # omitted: stage_origin.resolve_round_base
    target_id_override: Optional[str] = None,
    requires_mcp: bool = False,
    allow_headless: bool = False,
    headless_reason: Optional[str] = None,
    post_merge_verification: bool = False,
    irreversible: bool = False,
    pr_id: Optional[str] = None,
    # OI-1137: explicit work-ref — the branch a fix-forward dispatch delivers onto, so the
    # phantom-guard weighs the pushed branch diff when the own worktree reads empty.
    work_ref: Optional[str] = None,
    tags: tuple[str, ...] = (),
    data_dir: Optional[Path] = None,
    # Chain-link (dispatch-20260802-model-ssot-en-ketenlink): the predecessor
    # this dispatch continues, the tier escalation, and the smart_router task
    # class. Carried verbatim onto the spec; the door passes them to the receipt.
    parent_dispatch: Optional[str] = None,
    task_class: Optional[str] = None,
    tier_from: Optional[str] = None,
    tier_to: Optional[str] = None,
    # OI-1632: the structural link to a tracks-table row (TL-D1, dispatch_spec.py's
    # DispatchSpec.track_id). Was silently absent from every bridge-staged spec —
    # this bridge is the ONLY writer for the three legacy callers (
    # pool_worker_runner.py, headless_dispatch_daemon.py, claude_adapter.py), so a
    # missing param here meant zero of those dispatches could ever carry a track,
    # regardless of what the door itself already supports. Carrying it through here
    # does NOT make a track required for every dispatch — VNX_REQUIRE_DISPATCH_TRACK
    # stays default OFF (advisory-only absence) at the door; this parameter only
    # fixes the OVERDRACHT (transfer) so a caller who HAS a track_id can hand it off.
    track_id: Optional[str] = None,
    origin_oi: Optional[str] = None,
    origin_pr: Optional[int] = None,
    round_cause: Optional[str] = None,
    difficulty: Optional[Mapping[str, Any]] = None,
) -> Path:
    """Write a non-forgeable staged spec bundle; return the dispatch-spec.json path.
    ``difficulty`` is validated and recorded on the spec; staging writes no ``dispatch_metadata`` row (ADR-071 besluit 2: the lane start births it).

    Bundle layout: <data_dir>/dispatches/pending/<dispatch_id>/{instruction.md,
    dispatch-spec.json}. The bundle is genuinely promoted (physically under
    pending/), so the door's D11 staging gate is satisfied honestly.

    ``dispatch_paths``: caller paths win, else the deliverable's metadata, else none —
    see ``_dispatch_paths_with_source`` (B10, ADR-096).
    """
    # 1. staging_id is DERIVED from dispatch_id and validated BEFORE any path join.
    staging_id = _require_staging_id(dispatch_id)

    # 2. resolve the effective tenant ONCE: the door derives the tenant from the bundle's
    # physical location, so the staging store and the spec's project_id must be the SAME.
    effective_project_id = project_id or _project_id()

    # 3. resolve the data root the SAME way the door does — anchored on the tenant.
    root = (data_dir or _data_dir(effective_project_id)).resolve()

    # 4. B10: a caller that names no paths takes them from the deliverable's own metadata,
    # so the door's blast-radius check sees the scope the deliverable already knows.
    dispatch_paths, dispatch_paths_source = _dispatch_paths_with_source(
        dispatch_paths, root, effective_project_id, dispatch_id)

    # 5. deadline and difficulty validated at the trust boundary (the FIRST writer of a dispatch-spec.json).
    # Runs on the FINAL paths: an absent file_count defaults to their count.
    difficulty_block = _require_difficulty(difficulty, len(dispatch_paths), deadline_seconds)
    # 6. a named skill must exist in a skill tree BEFORE the bundle is written.
    skill = _require_known_skill(skill)
    permission_policy_digest, given_ref, (base_ref, work_ref) = policy_digest_for_role(role), work_ref, resolve_round_base(base_ref, work_ref, pr_id)  # BEFORE any write

    # 7. a docs dispatch carries the configured style file (refused unreadable, BEFORE any write).
    # Also sees the FINAL paths: docs-only metadata paths make this a docs dispatch.
    instruction_text, style_fields = _apply_doc_style(
        instruction_text, task_class, dispatch_paths, effective_project_id, root)

    # 8. resolve the lineage BEFORE any write (D2, ADR-071 besluit 3): work_ref or a named origin fills parent_dispatch.
    parent_dispatch, edge_kind, edge_evidence, edge_parent = _stage_lineage(
        dispatch_id, given_ref if (parent_dispatch or "").strip() or origin_oi or origin_pr else work_ref, parent_dispatch, origin_oi, origin_pr, root, round_cause)

    # 9. anchor the pending root and create the bundle dir (symlink-escape guards).
    bundle_dir = _make_bundle_dir(root, staging_id)

    # 10. write the instruction as a fresh regular file and pre-bind its hash (closes TOCTOU pre-door).
    instruction_file, instruction_sha256 = _write_instruction_file(bundle_dir, instruction_text)

    # 11. assemble + write the spec atomically; instruction_file is the literal absolute child path.
    spec_payload = {
        "schema_version": 1,
        "project_id": effective_project_id,
        "dispatch_id": dispatch_id,
        "staging_id": staging_id,
        "instruction_file": str(instruction_file.resolve()),
        # OI-921: never silently fill the backend-developer sentinel. An empty role
        # is staged as an explicit "" so the door's validate() Rule 7 rejects it
        # loud (bad-role) — the caller MUST choose a real role. The distinction
        # between "no role chosen" (empty) and a conscious "backend-developer"
        # (a valid agents/ role) is preserved on the spec.
        "role": (role or "").strip(),
        "target_slot": target_slot,
        "gate": _canonical_gate(gate),
        "dispatch_paths": _spec_dispatch_paths(dispatch_paths),
        # B10: where the paths above came from ("caller" | "deliverable_metadata" | "none").
        # An extra key dispatch_cli.load_spec ignores — not a schema change.
        "dispatch_paths_source": dispatch_paths_source,
        "provider": _canonical_provider(provider).value,
        "model": model or None,
        # RS-1: the verified skill slug (or null). dispatch_spec.DispatchSpec.skill
        # already parsed this key; nothing could write it before this parameter.
        "skill": skill,
        "pr_id": pr_id or None,
        # OI-1137: explicit work-ref, stripped of an origin//refs/ prefix (no double-prefixing).
        "work_ref": (work_ref or "").strip() or None,
        # Chain-link fields (dispatch-20260802-model-ssot-en-ketenlink).
        "task_class": (task_class or "").strip() or None,
        "parent_dispatch": (parent_dispatch or "").strip() or None,
        "tier_from": (tier_from or "").strip() or None,
        "tier_to": (tier_to or "").strip() or None,
        # OI-1632: track_id — read by dispatch_spec.DispatchSpec.from_dict
        # (raw.get("track_id")) exactly like the other chain-link fields above.
        "track_id": (track_id or "").strip() or None,
        "deadline_seconds": int(deadline_seconds),
        "base_ref": base_ref,
        "isolation": "worktree",
        "requires_mcp": bool(requires_mcp),
        "target_id_override": target_id_override or None,
        "tags": list(tags),
        "instruction_sha256": instruction_sha256,
        "allow_headless": bool(allow_headless),
        "headless_reason": (headless_reason or "").strip() or None,
        "post_merge_verification": bool(post_merge_verification),
        "irreversible": bool(irreversible),
        "permission_policy_digest": permission_policy_digest,
        **_spec_origin_fields(origin_oi, origin_pr, edge_evidence.get("round_cause"), difficulty_block),
        **style_fields, "brief_base_sha": origin_main_sha(),  # ADR-130 decision 11
    }
    spec_file = bundle_dir / "dispatch-spec.json"
    atomic_write_json(spec_file, spec_payload)
    record_declared_edge(
        data_root=root, project_id=effective_project_id, dispatch_id=dispatch_id,
        predecessor=edge_parent, kind=edge_kind, evidence=edge_evidence,
    )
    return spec_file


# Why a known failure class does not climb, one explanation per class (OI-2783): the
# refusal used to carry the auth_rejected sentence for every one of them.
_NO_CLIMB_REASONS = {
    "auth_rejected": "auth_rejected — a higher tier has the same auth problem",
    "tool_missing": "tool_missing — the provider CLI is missing on this host, "
    "another model on the same host does not fix that",
    "local_key_missing": "local_key_missing — the own provider key is absent on this "
    "host, a local config error another model does not fix",
    "provider_switched_off": "provider_switched_off — the operator switched this "
    "provider family off, a climb would route around that decision",
    "paid_lane_budget_exceeded": "paid_lane_budget_exceeded — the daily budget of the "
    "paid lane is spent: restage on a subscription lane, or refire after 00:00Z UTC",
    "login_ended": "login_ended — the claude login is over, which no higher tier changes: "
    "the operator renews it with `claude auth login`, then the dispatch is started again",
}


def stage_escalation_bundle(
    *,
    rejected_dispatch_id: str,
    tier_from: str,
    failure_class: str,
    instruction_text: str,
    dispatch_id: str,
    role: str,
    target_slot: str,
    project_id: Optional[str] = None,
    gate: str = "",
    dispatch_paths: tuple[dict, ...] = (),
    deadline_seconds: int = 3600,
    base_ref: str = "origin/main",
    task_class: Optional[str] = None,
    env: Optional[dict] = None,
    state_dir: Optional[Path] = None,
    now: Optional[float] = None,
    data_dir: Optional[Path] = None,
    retried: bool = False,
    # OI-1632: an escalation continues the SAME dispatch chain as the rejected
    # attempt, so it carries the same track_id (the caller's responsibility to
    # supply — this function never guesses one from rejected_dispatch_id).
    track_id: Optional[str] = None,
) -> Path:
    """Stage a QUALITY-escalation followup bundle (OI-1221, wired OI-1229).

    This is the CALLER that was missing: ``escalate_tier``/``next_tier`` already
    computed the climb (tier_to = tier_from + 1, parent_dispatch = the rejected
    attempt) but no call site ever fired a followup, so ``tier_from``/``tier_to``
    stayed empty on 0 of 761 filled specs. Here the climb is resolved from the
    cost ladder by ``failure_class`` (dispatch 20260816-p6-escalate-tier-ds), the
    target rung's route is resolved through ``resolve_tier_route`` (so the
    followup actually runs on the escalated model, not re-classified back to the
    same cheap tier), and the three chain-link fields are written into the staged
    ``dispatch-spec.json`` — the same bytes the door carries onto the receipt.

    A failure class the table does not climb (``auth_rejected``, ``unknown``)
    raises ValueError here — the caller must report it, never stage a silent
    no-op. ``retried`` is passed through to ``escalate_tier`` so a
    timeout/empty_completion that has already been retried once climbs instead.

    This STAGES ONLY; it never fires the dispatch (no automatic re-dispatch
    loop). The operator promotes the returned bundle through the single-entry
    door, so escalation stays human-in-the-loop.
    """
    from providers.smart_router.tier_routing import (  # noqa: PLC0415
        escalate_tier,
        resolve_tier_route,
    )

    escalation = escalate_tier(
        tier_from,
        parent_dispatch=rejected_dispatch_id,
        failure_class=failure_class,
        retried=retried,
    )
    if escalation.action == "no_climb":
        if escalation.unknown_class:
            raise ValueError(
                f"refusing to stage escalation: failure_class={failure_class!r} is "
                "UNKNOWN — the table does not know this class, and it must be "
                "reported to the operator loudly, never silently absorbed"
            )
        raise ValueError(
            f"refusing to stage escalation: failure_class={failure_class!r} does "
            f"not climb ({_NO_CLIMB_REASONS.get(failure_class, failure_class)})"
        )
    if escalation.tier_to is None:
        raise ValueError(
            f"cannot escalate: {tier_from!r} is already the top rung of the "
            "cost ladder (no rung above it)"
        )
    if escalation.notify_operator:
        print(
            f"[dispatch_bridge] OPERATOR NOTICE: failure_class={failure_class!r} "
            f"on {tier_from!r}; escalation to {escalation.tier_to!r} staged — "
            "notify the operator (e.g. credit_exhausted)",
            file=sys.stderr,
        )
    route = resolve_tier_route(
        escalation.tier_to, env=env, state_dir=state_dir, now=now,
    )
    return stage_spec_bundle(
        instruction_text=instruction_text,
        dispatch_id=dispatch_id,
        role=role,
        target_slot=target_slot,
        project_id=project_id,
        provider=route.provider,
        model=route.model,
        gate=gate,
        dispatch_paths=dispatch_paths,
        deadline_seconds=deadline_seconds,
        base_ref=base_ref,
        data_dir=data_dir,
        parent_dispatch=escalation.parent_dispatch,
        task_class=task_class,
        tier_from=escalation.tier_from,
        tier_to=escalation.tier_to,
        track_id=track_id,
    )


def bridge_dispatch(*, dry_run: bool = False, **stage_kwargs) -> int:
    """Stage a spec bundle, then drive it through the ONLY door (run_dispatch).

    Returns run_dispatch's exit code (0 success, 1 reject/failure). Any staging
    error (e.g. unsafe dispatch_id, symlink escape) is surfaced as a clean 1 so a
    caller never falls back to a side-door delivery.
    """
    if stage_kwargs.get("allow_headless"):
        from routing_policy import is_claude_headless_blocked, load_lane_safety  # noqa: PLC0415
        lane_safety = load_lane_safety()
        if is_claude_headless_blocked(lane_safety):
            override_env = (lane_safety.get("headless_block") or {}).get(
                "override_env", "VNX_OVERRIDE_CLAUDE_HEADLESS"
            )
            print(
                "[dispatch_bridge] REJECT [headless-blocked]: claude_headless lane blocked by default "
                f"(lane_safety.headless_block, routing_policy.yaml); set {override_env}=1 to opt in",
                file=sys.stderr,
            )
            return 1
    try:
        spec_file = stage_spec_bundle(**stage_kwargs)
    except (ValueError, OSError, TenantUnresolved) as exc:
        print(f"[dispatch_bridge] REJECT [staging-error]: {exc}", file=sys.stderr)
        return 1

    from dispatch_cli import run_dispatch  # noqa: PLC0415
    rc = run_dispatch(spec_file, dry_run=dry_run)

    _settle_bundle(spec_file.parent, rc)

    return rc


def _settle_bundle(bundle_dir: Path, rc: int) -> None:
    """Move a door-processed bundle out of pending/ into completed/ or failed/.

    OI-1072: the bridge must MOVE the staged bundle directory after the door
    processes it — never delete it. Consumers read dispatch-spec.json AFTER the
    dispatch returns (receipt processing, operator forensics, the deadline
    passthrough assertions), so removal breaks read-after-completion while
    leaving the bundle in pending/ re-creates the unbounded growth this cleanup
    exists to solve (the daemon only picks up flat .md files, not directory
    bundles). The destination mirrors the door's own lifecycle dirs and the
    `dispatch-cleanup` transition: completed/ on rc == 0, failed/ otherwise.
    Best-effort: a failure here must not change the dispatch's exit code.
    """
    try:
        if not bundle_dir.exists():
            return
        # bundle_dir is <data_dir>/dispatches/pending/<id> — anchored inside the
        # data root by stage_spec_bundle before anything was written.
        dispatches_dir = bundle_dir.parent.parent
        if dispatches_dir.name != "dispatches" or bundle_dir.parent.name != "pending":
            return
        outcome_dir = dispatches_dir / ("completed" if rc == 0 else "failed")
        outcome_dir.mkdir(parents=True, exist_ok=True)
        dest = outcome_dir / bundle_dir.name
        if dest.exists():
            # Re-dispatch of the same id: never overwrite or nest into the prior
            # bundle — pick the first free suffixed name instead.
            suffix = 2
            while (outcome_dir / f"{bundle_dir.name}-{suffix}").exists():
                suffix += 1
            dest = outcome_dir / f"{bundle_dir.name}-{suffix}"
        shutil.move(str(bundle_dir), str(dest))
    except OSError as exc:
        print(
            f"[dispatch_bridge] WARN bundle settle failed for {bundle_dir}: {exc}",
            file=sys.stderr,
        )


def deliver_via_door(
    legacy,
    *,
    instruction_text: str,
    dispatch_id: str,
    target_slot: str,
    role: Optional[str] = None,
    provider: str = "claude",
    model: Optional[str] = None,
    gate: str = "",
    pr_id: Optional[str] = None,
    work_ref: Optional[str] = None,
    base_ref: Optional[str] = None,
    project_id: Optional[str] = None,
    deadline_seconds: Optional[int] = None,
    skill: Optional[str] = None,
    allow_headless: bool = False,
    headless_reason: Optional[str] = None,
) -> bool:
    """Gated delivery for the in-process python callers (pool_worker_runner, claude_adapter,
    headless_dispatch_daemon). Always routes through the door (``bridge_dispatch``); the
    ``legacy`` callable is accepted for the callers' signature but no longer called: its
    rollback keys are retired (ADR-106). Returns True iff the bridge exits 0.

    ``project_id`` may be None: the door resolves + validates it fail-closed (ADR-007). Pass it
    explicitly when the caller already knows it (preferred).

    ``deadline_seconds`` may be None: resolves to the unchanged 3600s default (matches
    ``stage_spec_bundle``'s own default) so an omitted value reproduces byte-identical
    prior behavior. Pass an explicit value (validated by the caller, e.g. dispatch-agent's
    300-14400 range) to override the lane's receipt-wait deadline. ``stage_spec_bundle``
    re-enforces the same [300, 14400] bounds at the trust boundary, so an out-of-range
    value fails loud at staging (bridge_dispatch returns 1) even if a caller skips its own
    validation.

    ``allow_headless`` / ``headless_reason`` (OI-1174): threaded through to
    ``bridge_dispatch`` so the pip-CLI door (``vnx dispatch-agent``) reaches the
    claude_headless lane the same way the bridge's own ``--allow-headless`` CLI
    does. The door's validate() re-enforces the reason-required + claude-only
    rules, so a caller that skips its own check still fails loud. Defaults False /
    None reproduce byte-identical prior behavior. Headless is the only claude lane
    (the tmux lane was removed 2026-09-18), so these defaults mean "accept the
    default".

    ``pr_id`` / ``work_ref`` / ``base_ref`` (OI-1390): threaded through to
    ``bridge_dispatch`` -> ``stage_spec_bundle`` unchanged, so a consumer-door
    fix-forward onto an existing PR branch (``vnx dispatch-agent``) lands the
    same spec fields the internal callers already stage directly. All three
    default to None, which ``stage_spec_bundle`` resolves exactly like an
    omitted kwarg (``base_ref``/``work_ref`` -> ``stage_origin.resolve_round_base``, ``pr_id`` -> None).

    ``skill`` (OI-2372): the spec-bound skill the caller already knows (the pool
    worker reads it back from the claimed dispatch's ``dispatch-spec.json``). It is
    threaded to ``bridge_dispatch`` -> ``stage_spec_bundle`` unchanged, so the
    restaged spec carries the same skill the original staging carried and the
    lane's prompt seam injects it. Default None keeps every other caller's staged
    spec byte-identical (no skill key value), and staging re-validates the slug.
    """
    return bridge_dispatch(
        instruction_text=instruction_text,
        dispatch_id=dispatch_id,
        # OI-921: pass the caller's role through unchanged — never inject the
        # backend-developer sentinel here. stage_spec_bundle writes "" for an
        # unset role so the door rejects it loud instead of silently defaulting.
        role=role,
        target_slot=target_slot,
        provider=provider,
        model=model,
        gate=gate,
        pr_id=pr_id,
        work_ref=work_ref,
        base_ref=base_ref,
        project_id=project_id,
        deadline_seconds=deadline_seconds if deadline_seconds is not None else 3600,
        skill=skill,
        allow_headless=allow_headless,
        headless_reason=headless_reason,
    ) == 0


# ---------------------------------------------------------------------------
# Thin CLI — for the bash callers (commands/dispatch.sh `stage`,
# commands/dispatch-agent.sh). Instruction text arrives on stdin to avoid
# argv length/escaping limits.
# ---------------------------------------------------------------------------

def main(argv: Optional[list] = None) -> int:
    """Dispatch to the `stage` subcommand, or the legacy stage+fire bridge CLI (OI-1639).

    ``dispatch_bridge.py stage ...`` (recognized by a literal first token "stage") is a
    NEW, stage-ONLY entry point (_main_stage): it calls stage_spec_bundle directly and
    prints the spec file path — it never fires the dispatch, unlike the legacy CLI
    below (_main_legacy), which stages a bundle and then immediately drives it through
    run_dispatch via bridge_dispatch. Every other invocation — no args, or a first
    token that isn't "stage" — keeps the original legacy CLI, byte-identical (no
    existing caller passes a bare "stage" positional as its first token, so this
    dispatch is unambiguous).
    """
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    if raw_argv and raw_argv[0] == "stage":
        return _main_stage(raw_argv[1:])
    return _main_legacy(raw_argv)


def _add_ref_args(parser) -> None:
    """The ref flags of ``stage``; they reach the spec as ``base_ref`` / ``work_ref`` / ``pr_id``."""
    parser.add_argument("--base-ref", default=None, dest="base_ref", help="default: head branch of --work-ref or of PR --pr-id, else origin/main")
    parser.add_argument("--work-ref", default=None, dest="work_ref")
    parser.add_argument("--pr-id", default=None, dest="pr_id")


def _stage_instruction(args) -> tuple:
    """``(instruction_text, 0)``, or ``("", rc)`` after printing why ``stage`` refuses its inputs."""
    # Same trust-boundary bounds check the legacy CLI applies (single source of truth:
    # dispatch_spec.DEADLINE_SECONDS_MIN/MAX).
    if not (DEADLINE_SECONDS_MIN <= args.deadline_seconds <= DEADLINE_SECONDS_MAX):
        print(
            f"[dispatch_bridge stage] REJECT [bad-deadline]: --deadline "
            f"{args.deadline_seconds} is out of range "
            f"[{DEADLINE_SECONDS_MIN}, {DEADLINE_SECONDS_MAX}]",
            file=sys.stderr,
        )
        return "", 2
    try:
        instruction_text = args.instruction_path.read_text(encoding="utf-8")
    except OSError as exc:
        print(
            f"[dispatch_bridge stage] cannot read --instruction {args.instruction_path}: {exc}",
            file=sys.stderr,
        )
        return "", 2
    if not instruction_text.strip():
        print("[dispatch_bridge stage] empty instruction", file=sys.stderr)
        return "", 2
    return instruction_text, 0


def _main_stage(argv: list) -> int:
    """``dispatch_bridge.py stage`` — stage a dispatch-spec.json bundle WITHOUT firing
    it; prints the spec file's absolute path on success (OI-1639).

    Thin by design: parses flags and passes them straight to ``stage_spec_bundle`` — no
    new staging logic. The door (``dispatch_cli.py``, reached via
    ``vnx dispatch <printed-pending-id>`` or ``--spec-file <printed-path>``) still owns
    validation, gating, and lane execution; this command only produces the bundle an
    operator promotes into it.
    """
    import argparse  # noqa: PLC0415
    parser = argparse.ArgumentParser(
        prog="dispatch_bridge.py stage",
        description="Stage a dispatch-spec.json bundle without firing it (OI-1639).",
    )
    parser.add_argument(
        "--instruction", required=True, dest="instruction_path", type=Path,
        help="Path to a file containing the instruction text",
    )
    parser.add_argument("--dispatch-id", required=True, dest="dispatch_id")
    parser.add_argument("--role", required=True)
    parser.add_argument(
        "--slot", required=True, dest="target_slot", choices=("T0", "T1", "T2", "T3"),
    )
    parser.add_argument("--provider", default="claude")
    parser.add_argument("--model", default=None)
    parser.add_argument("--task-class", default=None, dest="task_class")
    parser.add_argument("--deadline", type=int, default=3600, dest="deadline_seconds")
    parser.add_argument(
        "--tag", action="append", default=[], dest="tags",
        help="Repeatable (pass multiple times for multiple tags)",
    )
    # OI-1639: the structural link to a tracks-table row (TL-D1) — optional, never
    # required by this command; the door's _check_track_link_verdict is the one place
    # that enforces existence/format, exactly as for a track_id staged any other way.
    parser.add_argument("--track", default=None, dest="track_id")
    parser.add_argument("--origin-oi", default=None, dest="origin_oi")
    parser.add_argument("--origin-pr", default=None, dest="origin_pr", type=int)
    parser.add_argument("--round-cause", default=None, dest="round_cause")
    parser.add_argument("--data-dir", default=None, dest="data_dir", type=Path)
    _add_ref_args(parser)
    args = parser.parse_args(argv)
    instruction_text, rc = _stage_instruction(args)
    if rc:
        return rc
    try:
        spec_file = stage_spec_bundle(
            instruction_text=instruction_text,
            dispatch_id=args.dispatch_id,
            role=args.role,
            target_slot=args.target_slot,
            provider=args.provider,
            model=args.model,
            task_class=args.task_class,
            deadline_seconds=args.deadline_seconds,
            tags=tuple(args.tags),
            track_id=args.track_id,
            origin_oi=args.origin_oi,
            origin_pr=args.origin_pr,
            round_cause=args.round_cause,
            data_dir=args.data_dir,
            base_ref=args.base_ref, work_ref=args.work_ref, pr_id=args.pr_id,
        )
    except (ValueError, OSError, TenantUnresolved) as exc:
        print(f"[dispatch_bridge stage] REJECT [staging-error]: {exc}", file=sys.stderr)
        return 1

    print(str(spec_file))
    return 0


def _main_legacy(argv: Optional[list] = None) -> int:
    import argparse  # noqa: PLC0415

    parser = argparse.ArgumentParser(description="VNX legacy→door dispatch bridge (PR-12)")
    parser.add_argument("--dispatch-id", required=True)
    parser.add_argument("--terminal", required=True, dest="target_slot")
    # OI-921: NO sentinel default — a caller that omits --role must fail loud at the
    # door (validate Rule 7) rather than silently dispatch as backend-developer.
    parser.add_argument("--role", default="")
    parser.add_argument("--provider", default="claude")
    parser.add_argument("--model", default=None)
    parser.add_argument("--gate", default="")
    parser.add_argument("--pr-id", default=None, dest="pr_id")
    parser.add_argument("--work-ref", default=None, dest="work_ref")
    # OI-1632: structural track link (TL-D1) — optional, never required (see the
    # track_id param comment on stage_spec_bundle for why absence stays advisory).
    parser.add_argument("--track-id", default=None, dest="track_id")
    parser.add_argument("--parent-dispatch", default=None, dest="parent_dispatch")
    parser.add_argument("--task-class", default=None, dest="task_class")
    parser.add_argument("--tier-from", default=None, dest="tier_from")
    parser.add_argument("--tier-to", default=None, dest="tier_to")
    parser.add_argument("--deadline-seconds", type=int, default=3600, dest="deadline_seconds")
    parser.add_argument("--requires-mcp", action="store_true", dest="requires_mcp")
    parser.add_argument("--allow-headless", action="store_true", dest="allow_headless")
    parser.add_argument("--headless-reason", default=None, dest="headless_reason")
    parser.add_argument(
        "--post-merge-verification", action="store_true", dest="post_merge_verification",
        help="Mark this dispatch as a post-merge verification: the door fails "
             "closed (refuses) while the local main checkout lags origin/main.",
    )
    parser.add_argument("--target-id-override", default=None, dest="target_id_override")
    parser.add_argument("--round-cause", default=None, dest="round_cause")
    parser.add_argument("--dry-run", action="store_true", dest="dry_run")
    parser.add_argument(
        "--instruction-stdin", action="store_true", dest="instruction_stdin",
        help="Read the instruction text from stdin (preferred — avoids argv limits).",
    )
    parser.add_argument("--instruction", default=None, help="Inline instruction text (fallback).")
    args = parser.parse_args(argv)

    # deadline bounds enforced on the CLI too (not just at stage_spec_bundle): the
    # bridge is the trust boundary for legacy callers, so an impossible
    # --deadline-seconds must fail loud here, not reach staging. Same constants as
    # stage_spec_bundle / dispatch_spec.validate (single source of truth).
    if not (DEADLINE_SECONDS_MIN <= args.deadline_seconds <= DEADLINE_SECONDS_MAX):
        print(
            f"[dispatch_bridge] REJECT [bad-deadline]: --deadline-seconds "
            f"{args.deadline_seconds} is out of range "
            f"[{DEADLINE_SECONDS_MIN}, {DEADLINE_SECONDS_MAX}]",
            file=sys.stderr,
        )
        return 2

    if args.instruction_stdin:
        instruction_text = sys.stdin.read()
    elif args.instruction is not None:
        instruction_text = args.instruction
    else:
        print("[dispatch_bridge] no instruction provided (--instruction-stdin or --instruction)", file=sys.stderr)
        return 2

    if not instruction_text.strip():
        print("[dispatch_bridge] empty instruction", file=sys.stderr)
        return 2

    return bridge_dispatch(
        instruction_text=instruction_text,
        dispatch_id=args.dispatch_id,
        role=args.role,
        target_slot=args.target_slot,
        provider=args.provider,
        model=args.model,
        gate=args.gate,
        pr_id=args.pr_id,
        work_ref=args.work_ref,
        track_id=args.track_id,
        parent_dispatch=args.parent_dispatch,
        task_class=args.task_class,
        tier_from=args.tier_from,
        tier_to=args.tier_to,
        deadline_seconds=args.deadline_seconds,
        requires_mcp=args.requires_mcp,
        allow_headless=args.allow_headless,
        headless_reason=args.headless_reason,
        post_merge_verification=args.post_merge_verification,
        target_id_override=args.target_id_override,
        round_cause=args.round_cause,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    raise SystemExit(main())
