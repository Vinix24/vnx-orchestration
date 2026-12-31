"""dispatch_spec.py — DispatchSpec: the typed input surface for the single-entry dispatch gate.

Pure types + one validate() function. The only side effect is reading the instruction
file — never the filesystem beyond that, and never the network.

ADR-006: provider constraint enum enforces legal routing strings.
ADR-007: not triggered here — no new table, pure in-process types only.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, Mapping, Optional

import gate_lane_rows  # stdlib-only; the Gate members of the harness-lane gates come from its rows

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class Provider(str, Enum):
    """CLOSED set — the ONLY legal provider strings. Mirrors scripts/benchmark/models.yaml ids."""
    AUTO              = "auto"             # capability-seam fills provider+model before planning
    CLAUDE            = "claude"
    CODEX             = "codex"
    KIMI              = "kimi"             # CLI OAuth (kimi-via-cli-only)
    GEMINI            = "gemini"
    LITELLM_DEEPSEEK  = "litellm:deepseek"
    LITELLM_ZAI       = "litellm:zai"      # BENCHMARK-BASELINE ONLY (prod GLM uses Provider.GLM_HARNESS; glm-via-harness-only)
    LITELLM_MOONSHOT  = "litellm:moonshot"  # BENCHMARK-BASELINE ONLY (prod kimi uses Provider.KIMI)
    DEEPSEEK_HARNESS  = "deepseek-harness"
    GLM_HARNESS       = "glm-harness"      # GLM via claude-CLI harness → local :4141 litellm proxy → OpenRouter (prod GLM lane)
    LOCAL_GEMMA       = "local-gemma"


# Gates that are enum members without a harness-lane row. They run through
# another provider kind, so no row in ``gate_lane_rows.GATE_LANE_ROWS`` names them.
# Order is the member order of ``Gate``; the lane-row gates follow.
_NON_LANE_GATES = (
    ("CODEX_GATE", "codex_gate"),
    ("CLAUDE_GITHUB_OPTIONAL", "claude_github_optional"),
    ("CI_GATE", "ci_gate"),
    ("WIRING_GATE", "wiring_gate"),
)


def gate_members(rows: Iterable[gate_lane_rows.GateLaneRow]) -> Dict[str, str]:
    """Member name -> value of ``Gate``: the non-lane gates, then one per lane row.

    The member name is the upper-cased gate (``kimi_gate`` -> ``KIMI_GATE``).
    A row whose gate is already a non-lane member is refused.
    """
    members = dict(_NON_LANE_GATES)
    for row in rows:
        name = row.gate.upper()
        if name in members:
            raise ValueError(
                f"gate lane row {row.gate!r} collides with the existing Gate member {name}"
            )
        members[name] = row.gate
    return members


# Built with the functional API so a gate lane row is a member without a second
# hand-written line. Attribute access (``Gate.KIMI_GATE``), ``Gate("kimi_gate")``
# and ``Gate("")`` failing like any unknown value behave as the class form did.
Gate = Enum("Gate", gate_members(gate_lane_rows.GATE_LANE_ROWS), type=str, module=__name__)
Gate.__doc__ = """CLOSED set of the review-gate names the closure verifier reasons about (OI-845).

    The full set of LEGAL gate names is ``REGISTERED_GATE_NAMES`` below: this
    enum plus ``GATES_OUTSIDE_ENUM``. Read that, not this enum, to decide
    whether a name may be declared.

    Members: the gates without a harness-lane row (``_NON_LANE_GATES``) and one
    member per row of ``gate_lane_rows.GATE_LANE_ROWS`` (review-lane P2b), so a new
    row is a member with no second line here. An empty string means "no gate
    assigned" and is handled separately by callers: it is not a member, so
    ``Gate("")`` fails the same as any other unknown value.

    Every member needs a ``gate_request_handler`` dispatch branch and a
    ``closure_verifier._GATE_HANDLERS`` entry, pinned by
    ``test_closure_verifier_gate_enum_drift.py``. Extending the enum without
    both is what OI-1094 exists to catch: see that test module before adding
    another member.
    """


# Review gates that are registered and runnable but deliberately NOT members of
# the closed ``Gate`` enum. Empty since OI-1984: deepseek_gate, the last one,
# joined the enum together with its closure_verifier._GATE_HANDLERS entry (the
# discipline test_closure_verifier_gate_enum_drift pins, OI-1094). A gate that is
# runnable but has no handler would go here again; membership says "this name
# exists and may be declared, staged and requested", not that the closure
# verifier can attest it.
GATES_OUTSIDE_ENUM: frozenset = frozenset()

# THE answer to "which gate names exist". Every reader that has to decide
# whether a gate name is legal reads this one set: dispatch_spec.validate()
# Rule 16, dispatch_bridge._canonical_gate, the takeover-chain parser in
# gate_request_handler and smart_router._primary_review_gate. Each of them used
# to build its own copy from the bare enum, and the copies disagreed: a stack
# naming deepseek_gate was refused by the router and by the staging bridge while
# ``vnx gate --only deepseek_gate`` ran it. A gate is added HERE (or to the enum)
# once, and test_gate_name_registry pins the set against the runnable registry
# (gate_recorder.GATE_PROVIDERS) so it cannot drift from what actually runs.
REGISTERED_GATE_NAMES = frozenset(g.value for g in Gate) | GATES_OUTSIDE_ENUM

# Gate names that are RETIRED: no longer a reviewer, never selectable. Absent from
# REGISTERED_GATE_NAMES on purpose, so every reader of that set (Rule 16 below, the
# staging bridge, the takeover-chain parser, smart_router's primary-seat pick)
# refuses the name without a per-site check. The name survives so history stays
# readable: the closure verifier still interprets an existing result for it.
# gemini_review: operator decision 2026-09-26, after one record ever and no verdict.
# Gemini as a provider lane for non-review work is not touched.
RETIRED_GATE_NAMES = frozenset({"gemini_review"})


def retired_gate_hint(name: Optional[str]) -> str:
    """Suffix for a refusal message when ``name`` is a retired gate, else ``""``."""
    if (name or "").strip() in RETIRED_GATE_NAMES:
        return f" ({name.strip()} is a retired gate, no longer a reviewer)"
    return ""


class ReviewGateConfigError(RuntimeError):
    """VNX_DEFAULT_REVIEW_STACK could not be read, or names no gate that exists.

    Raised instead of falling back to a hardcoded gate. A silent fallback is
    exactly what produced the 2026-09-19 mismatch: mission-control had
    ``VNX_DEFAULT_REVIEW_STACK=glm_gate,claude_github_optional`` in its project
    config while every new obligation declared ``codex_gate``, so five PRs sat
    blocked for hours on codex quota behind a gate the operator never asked for.
    An unreadable stack is amber, never green: the door refuses the dispatch and
    names the key, the value and the underlying error.

    Defined here, next to the gate-name registry, and not in smart_router: the
    door has to catch it, and it must be able to do so even when smart_router
    cannot be imported (that import failure is fail-open, see
    dispatch_cli._resolve_gate_via_router). smart_router re-exports the name.
    """


# Legacy lifecycle PHASE names that leak into the spec ``gate`` field but are not
# review gates. "planning" (the removed markdown dispatcher) and "implementation"
# (pr_queue_manager.py) come from legacy code as no-gate markers; no
# gate runner has ever matched on either string. They are admitted as the same
# "no gate assigned" sentinel that an empty value carries, NOT as enum members —
# adding them to the closed ``Gate`` enum would legitimise gates no runner
# implements. Single source of truth: dispatch_bridge._canonical_gate imports this
# set so the bridge path and this module's validate() Rule 16 can never drift (OI-845).
LEGACY_GATE_SENTINELS = frozenset({"planning", "implementation"})


class Isolation(str, Enum):
    WORKTREE = "worktree"  # the ONLY legal value in 1.0 — every worker spawn is isolated, fail-loud


class PathAccess(str, Enum):
    READ       = "read"
    WRITE      = "write"
    READ_WRITE = "read_write"
    CREATE     = "create"


# OI-1196: which PathAccess values grant WRITE capability on a DispatchPath.
# WRITE, READ_WRITE, and CREATE all denote intent to mutate the path; READ is
# the one value that withholds it. This governs WRITE scope only — the fabric
# has no separate read-scope enforcement gate (Read/Grep are unrestricted for
# any worker with those tools allowed), so a READ-access path is honestly
# "excluded from write scope", not "reads are additionally restricted".
# Single source of truth: scripts/lib/worker_permissions.py imports this
# rather than redeclaring which access values mean "write".
WRITE_GRANTING_PATH_ACCESS = frozenset({PathAccess.WRITE, PathAccess.READ_WRITE, PathAccess.CREATE})


# ---------------------------------------------------------------------------
# Deadline bounds — single source of truth (deadline-passthrough)
# ---------------------------------------------------------------------------

# The consumer door (`vnx dispatch-agent --deadline-seconds N`) documents and
# enforces [300, 14400]. validate() Rule 11 and the bridge's trust boundary
# (dispatch_bridge.stage_spec_bundle + its --deadline-seconds CLI) use these
# constants so the ranges can never drift again — validate() previously allowed
# [60, 14400] while the door enforced [300, 14400], and two ranges without an
# explanation is the next drift source.
DEADLINE_SECONDS_MIN = 300
DEADLINE_SECONDS_MAX = 14400


# ---------------------------------------------------------------------------
# Path type
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DispatchPath:
    path: PurePosixPath
    access: PathAccess = PathAccess.READ_WRITE
    materialize_at_cwd: bool = False


def write_paths(paths: "tuple[DispatchPath, ...]") -> list[str]:
    """Return the POSIX path strings among *paths* whose access grants write.

    OI-1196: this is the first place ``DispatchPath.access`` is actually
    consulted for a decision. Before this change, ``validate()`` accepted
    and carried the field through into ``ValidatedSpec.normalized_paths``
    untouched, but nothing ever read it back — ``access`` was decoration
    that suggested a rights model with no enforcement behind it. A
    ``PathAccess.READ`` entry is excluded (see WRITE_GRANTING_PATH_ACCESS);
    everything else is included.

    This function's own caller is door-time classification, not wire
    encoding: ``dispatch_cli._spec_is_writing`` calls ``write_paths()`` to
    decide whether a dispatch is "writing" (and therefore needs a review
    gate) — it only needs to know whether the write-granting subset is
    non-empty, so the filtered, stripped-to-bare-string return shape is
    exactly what it wants.
    """
    return [str(dp.path) for dp in paths if dp.access in WRITE_GRANTING_PATH_ACCESS]


def dispatch_paths_raw(paths: "tuple[DispatchPath, ...]") -> list[str]:
    """Serialize every declared ``DispatchPath`` into its raw ``path:access`` wire form.

    OI-1886: this is the ``ExecutionPlan.dispatch_paths`` -> ``VNX_DISPATCH_PATHS``
    bridge for the envelope lanes (headless claude + provider), which carry
    paths as typed ``DispatchPath`` objects rather than the CLI's raw
    comma-separated strings. Feed the result to
    ``worker_permissions.dispatch_paths_env_value`` for the actual env-var
    JSON encoding — never re-encode here.

    Unlike :func:`write_paths`, no access filtering happens here: every entry
    (including ``read``) is kept, because that decision belongs solely to
    ``worker_permissions.resolve_dispatch_write_scope`` (the one place
    ``WRITE_GRANTING_PATH_ACCESS`` is consulted for enforcement). Each path
    carries its access explicitly rather than relying on the bare-path default
    (``_parse_dispatch_path_entry`` defaults to ``READ_WRITE``), so a declared
    ``read`` entry is never silently upgraded.
    """
    return [f"{dp.path}:{dp.access.value}" for dp in paths]


# ---------------------------------------------------------------------------
# Core spec
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DispatchSpec:
    """Immutable, typed dispatch input. Produced by callers, consumed by validate()."""
    schema_version: int
    project_id: str
    dispatch_id: str
    staging_id: str
    instruction_file: Path   # absolute path to the instruction file — NEVER inline text
    role: str
    target_slot: str         # "T0" | "T1" | "T2" | "T3"
    gate: str
    dispatch_paths: tuple[DispatchPath, ...]
    provider: Provider = Provider.AUTO
    model: Optional[str] = None
    skill: Optional[str] = None
    task_class: Optional[str] = None
    # Operator-declared irreversibility (plan-gate weight ladder, 2026-08-15):
    # a deletion/rename or a big architecture refactor cannot be walked back, so
    # it forces the strictest governance variant. Path-derivable irreversible
    # categories (schema migrations, fleet defaults, the receipt/ledger format)
    # need no flag; this field covers the two that are NOT path-derivable. It is
    # a declaration by the caller, never derived from instruction text or role.
    irreversible: bool = False
    pr_id: Optional[str] = None
    # OI-1137: explicit work-ref — the branch a fix-forward dispatch delivers onto, so the
    # phantom-guard can weigh the pushed branch diff when the own worktree reads empty.
    # Optional; None for a normal dispatch. A bare branch name (dispatch/<id>) or an
    # origin/-prefixed form is accepted; the resolver normalizes the prefix away.
    work_ref: Optional[str] = None
    track_id: Optional[str] = None  # structural link to a tracks-table row (TL-D1); validated at the door
    # Chain-link (dispatch-20260802-model-ssot-en-ketenlink): the predecessor
    # this dispatch continues (retry / fix-forward / escalation), the tier
    # escalation signal (tier_from = parent's tier, tier_to = this tier), and
    # the smart_router task class. All advisory — carried onto the plan and the
    # receipt, never part of the permit fingerprint.
    parent_dispatch: Optional[str] = None
    tier_from: Optional[str] = None
    tier_to: Optional[str] = None
    # Staged dispatch difficulty (herwerk-per-model-en-reviewer): recorded at staging,
    # carried to dispatch_metadata.difficulty_json at lane start. None = staged before it existed.
    difficulty: Optional[Mapping[str, Any]] = None
    deadline_seconds: int = 3600
    base_ref: str = "origin/main"
    isolation: Isolation = Isolation.WORKTREE
    requires_mcp: bool = False
    target_id_override: Optional[str] = None
    tags: tuple[str, ...] = ()
    instruction_sha256: Optional[str] = None  # P0-3: caller may pre-bind hash; validate() verifies
    brief_base_sha: Optional[str] = None  # ADR-130 d.11: origin/main at staging; never in the plan or permit
    # claude_headless is the ONLY claude lane (see dispatch_plan.resolve_claude_lane).
    # allow_headless=True is therefore redundant with the default, but it stays a
    # meaningful explicit statement: validate() Rule 12 requires a reason for it, and
    # the plan carries a "HEADLESS lane opted-in" audit line. Kept for the specs that
    # already carry it, and for a caller that wants the choice on the record rather
    # than implied. It gates no access to the lane.
    allow_headless: bool = False              # PR-5: explicit opt-in to the claude_headless lane
    headless_reason: Optional[str] = None    # PR-5: mandatory non-empty reason when allow_headless=True
    # OI-1214: a post-merge-verification dispatch measures the CURRENT checkout
    # (proof that a just-merged PR is actually live), so it is only meaningful
    # when the local main checkout is current. This is a typed boolean declared by
    # the caller — the simplest form that fits the spec's existing declared fields
    # (mirrors `irreversible` / `allow_headless` / `requires_mcp`) and cannot
    # collide with the free-form `tags`/intelligence vocabulary the way a magic tag
    # string would. Default False means a normal build dispatch carries NO burden:
    # the door logs the lag number for every dispatch but only REFUSES when this
    # flag is set AND the checkout is behind — a door that blocked everything on
    # lag would be worse than the problem it fixes. Like `irreversible`, it is a
    # caller declaration, never derived from instruction text or role.
    post_merge_verification: bool = False
    # Permissions P4: sha256 of the composed PermissionPolicy this dispatch runs under
    # (permission_policy.policy_digest). Optional: a spec staged before P5 carries none and
    # keeps today's plan digest. When present it IS part of the plan digest, so the permit
    # binds the policy. Filled at stage time (P5), format-checked here (Rule 18).
    permission_policy_digest: Optional[str] = None
    # DERIVED-not-declared (deliberately absent): lane, billing, serialization_class
    # — compile_plan owns them. Do not add here.


# ---------------------------------------------------------------------------
# Validation result types
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Reject:
    code: str     # e.g. "ADR-006", "bad-provider", "instruction-unreadable"
    reason: str


@dataclass(frozen=True)
class ValidatedSpec:
    spec: DispatchSpec
    instruction_text: str                    # loaded from instruction_file during validate()
    normalized_paths: tuple[DispatchPath, ...]
    instruction_sha256: str                  # sha256 of instruction_text, computed in validate()


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")

# OI-1137: git-ref shape validation for an explicit work_ref. Branch names (which is what
# work_ref carries) disallow whitespace, "..", "@{", and a set of reserved chars; they may
# contain "/" (unlike _ID_RE) and may not start with "-", end with "/" or ".", or be "@".
_GIT_REF_INVALID = re.compile(r"[\s~^:?*\[\]\\]|\.\.|@\{")


def _validate_branch_ref(raw: str) -> "str | None":
    """Return an error string if raw is not a valid git branch name, else None."""
    if not raw or raw != raw.strip():
        return "empty or has leading/trailing whitespace"
    if len(raw) > 255:
        return "exceeds 255 chars"
    if raw == "@":
        return "reserved name '@'"
    if raw.startswith("-"):
        return "may not start with '-'"
    if raw.startswith("/") or raw.endswith("/") or raw.endswith("."):
        return "may not start with '/', end with '/', or end with '.'"
    if _GIT_REF_INVALID.search(raw):
        return "contains a character git forbids in a branch name"
    return None


_POLICY_DIGEST_RE = re.compile(r"[0-9a-f]{64}")  # fullmatch: permission_policy.policy_digest is a sha256 hexdigest


def _policy_digest_reject(value: object) -> "Reject | None":
    """Rule 18 — reject a present-but-malformed ``permission_policy_digest``.

    ``None`` (absent) is valid: a spec staged before permissions P5 carries none.
    A present value fails closed: an empty string, a non-string, uppercase or a wrong
    length is refused, never read as "no policy".
    """
    if value is None:
        return None
    if not isinstance(value, str) or not _POLICY_DIGEST_RE.fullmatch(value):
        return Reject(
            "bad-permission-policy-digest",
            "permission_policy_digest must be a 64-char lowercase sha256 hex string "
            f"(the format of permission_policy.policy_digest), got {value!r}",
        )
    return None


def _gate_reject(spec: DispatchSpec) -> "Reject | None":
    """Rule 16 — review gate must be a registered gate name (OI-845 / fix-1588 advisory).

    Empty means "no gate assigned" (the smart router derives one later); any non-empty
    value outside REGISTERED_GATE_NAMES is a typo (e.g. "codex_gat") and is refused at the
    door, not discovered later as a silently-unknown gate that passes on file presence
    alone. Legacy lifecycle phase names (LEGACY_GATE_SENTINELS) are admitted as the
    no-gate sentinel, mirroring dispatch_bridge._canonical_gate.
    """
    name = (spec.gate or "").strip()
    if name and name not in REGISTERED_GATE_NAMES and name.lower() not in LEGACY_GATE_SENTINELS:
        return Reject(
            "bad-gate",
            f"gate {spec.gate!r} is not a known review gate{retired_gate_hint(name)}; "
            f"valid gates: {', '.join(sorted(REGISTERED_GATE_NAMES))}",
        )
    return None


def _validate_skill_slug(raw: str) -> "str | None":
    """Return an error string if *raw* is not a valid skill slug, else None.

    A slug names exactly ONE folder directly under a skill tree (``skills/<name>/``
    or ``.claude/skills/<name>/``), so it is the id convention plus an explicit ban
    on ``..``: a slug can never be a path. Existence of the folder is not this
    function's concern (see validate() Rule 17).
    """
    if ".." in raw:
        return "'..' is not allowed in a skill name"
    if not _ID_RE.match(raw):
        return "must start with a letter or digit and contain only [A-Za-z0-9_.-] (max 128)"
    return None

_BLOCKED_FIRST_COMPONENTS = frozenset({".git", ".vnx-data"})

_VALID_TARGET_SLOTS = frozenset({"T0", "T1", "T2", "T3"})

# Cost-tier vocabulary — the escalation signal on receipts must come from this
# closed set. It spans the four classifier scope buckets (mirrors
# providers.smart_router.cost_tier) PLUS the three escalation-only rungs of the
# cost ladder (OI-1229): a model-named rung is reachable only by climbing, never
# by classification, but it is a legal tier_from/tier_to value on an escalation
# dispatch, so it must pass the door's Rule 14 tier check.
_VALID_TIERS = frozenset({
    "tier-zero",
    "tier-low",
    "tier-mid",
    "tier-high",
    "kimi-k3",
    "gpt-5.5",
    "fable-5",
})


def _validate_dispatch_path(dp: DispatchPath) -> Optional[str]:
    """Return an error string if the DispatchPath is invalid, else None."""
    raw = str(dp.path)
    if not raw or raw.strip() == "":
        return "empty path"

    p = PurePosixPath(raw)

    # Reject absolute paths
    if p.is_absolute():
        return f"absolute path not allowed: {raw}"

    parts = p.parts
    if not parts:
        return "empty path after normalization"

    # Reject .. components anywhere
    if ".." in parts:
        return f"'..' component not allowed: {raw}"

    # Reject blocked first-component names
    if parts[0] in _BLOCKED_FIRST_COMPONENTS:
        return f"path may not start with '{parts[0]}': {raw}"

    return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def validate(
    spec: DispatchSpec,
    *,
    project_id: str,
    repo_root: Path,
) -> ValidatedSpec | Reject:
    """Validate a DispatchSpec. Returns ValidatedSpec on success, Reject on first failure.

    Never raises — all errors are returned as typed Reject values.
    Existence-at-base_ref, registry validation for model, and skill presence
    are compile_plan rules, not validated here.
    """

    # Rule 1 — schema version
    if spec.schema_version != 1:
        return Reject("bad-schema", f"schema_version must be 1, got {spec.schema_version!r}")

    # Rule 2 — project_id must match the AUTHORITATIVE project_id the caller
    # (run_dispatch) derived from the PHYSICAL staged-bundle store — never from
    # ambient CWD/env. A bundle physically living in project X's store may not
    # declare a different project_id (ADR-007 anti-redirect). The old code re-
    # resolved from env with a hardcoded 'vnx-dev' default, which in a central
    # install (CWD = shared engine tree with a stray .vnx-project-id) rejected
    # every legitimate non-vnx-dev consumer dispatch as a "project-mismatch".
    if spec.project_id != project_id:
        return Reject(
            "project-mismatch",
            f"spec.project_id={spec.project_id!r} != authoritative project_id={project_id!r}; "
            "caller cannot redirect state to another project",
        )

    # Rule 3 — dispatch_id format
    if not _ID_RE.match(spec.dispatch_id):
        return Reject("bad-dispatch-id", f"dispatch_id {spec.dispatch_id!r} does not match id regex")

    # Rule 4 — staging_id format (presence + format only; promotion check is a plan rule)
    if not _ID_RE.match(spec.staging_id):
        return Reject("bad-staging-id", f"staging_id {spec.staging_id!r} does not match id regex")

    # Rule 5 — instruction_file must be absolute, regular, non-symlink, readable
    instruction_text = _read_instruction_file(spec)
    if isinstance(instruction_text, Reject):
        return instruction_text

    # P0-3: compute sha256 over instruction content; verify against DispatchSpec field if set
    computed_sha256 = hashlib.sha256(instruction_text.encode("utf-8")).hexdigest()
    if spec.instruction_sha256 is not None and spec.instruction_sha256 != computed_sha256:
        return Reject(
            "instruction-hash-mismatch",
            f"instruction_file sha256 mismatch: spec declared {spec.instruction_sha256[:12]}…, "
            f"computed {computed_sha256[:12]}…",
        )

    # Rule 6 — DO NOT scan instruction_text for spawn tokens (claude -p, codex exec, etc.).
    # The file-reference design already neutralizes prompt injection; a content scan would
    # falsely reject legitimate instructions that discuss CLI invocation patterns.

    # Rule 7 — role non-empty.
    # Tight role/skill validation (against the agents/ registry) is deferred to
    # compile_plan (OI-921: compile_plan enforces membership against
    # RuntimeSnapshot.valid_roles, discovered from the agents/ dir by the door's
    # build_runtime_snapshot). Here we only require non-empty — an unset role is
    # itself a Reject, so a dispatch MUST carry an explicit role.
    if not spec.role or not spec.role.strip():
        return Reject("bad-role", "role must be a non-empty string")

    # Rule 8 — target_slot
    if spec.target_slot not in _VALID_TARGET_SLOTS:
        return Reject("bad-target-slot", f"target_slot must be one of {sorted(_VALID_TARGET_SLOTS)}, got {spec.target_slot!r}")

    # Rule 9 — provider is valid by type (it's an enum member); model format if set
    if spec.model is not None and not spec.model.strip():
        return Reject("bad-model", "model must be a non-empty string when set")

    # Rule 10 — dispatch_paths structural validation
    normalized: list[DispatchPath] = []
    for dp in spec.dispatch_paths:
        err = _validate_dispatch_path(dp)
        if err is not None:
            return Reject("bad-path", f"invalid dispatch_path ({err}): {dp.path}")
        norm_p = PurePosixPath(str(dp.path))
        normalized.append(DispatchPath(norm_p, dp.access, dp.materialize_at_cwd))

    # Rule 11 — deadline bounds. [300, 14400] is the consumer-door contract
    # (vnx dispatch-agent); validate() enforces the SAME range the bridge's trust
    # boundary enforces at staging time, so the two gates can never disagree.
    if not (DEADLINE_SECONDS_MIN <= spec.deadline_seconds <= DEADLINE_SECONDS_MAX):
        return Reject(
            "bad-deadline",
            f"deadline_seconds must be in [{DEADLINE_SECONDS_MIN}, {DEADLINE_SECONDS_MAX}], "
            f"got {spec.deadline_seconds}",
        )

    # Rule 12 — explicit headless opt-in requires a non-empty reason (PR-5).
    # Headless is the only claude lane, so this does not gate ACCESS — it gates the
    # audit-trail statement "I explicitly chose this" for the specs (and any future
    # caller) that set allow_headless=True by name. Requiring a reason for silence
    # (the default) would be nonsense; requiring one for a stated choice is still
    # the point.
    if spec.allow_headless:
        reason = (spec.headless_reason or "").strip()
        if not reason:
            return Reject(
                "headless-reason-required",
                "allow_headless=True requires a non-empty headless_reason explaining "
                "the headless-lane opt-in; set headless_reason to a human-readable justification",
            )
        # MED: headless is only valid for claude (or auto that could resolve to claude)
        if spec.provider not in (Provider.CLAUDE, Provider.AUTO):
            return Reject(
                "headless-claude-only",
                f"allow_headless is only valid for provider=claude, got provider={spec.provider.value!r}; "
                "headless is a claude-only lane",
            )

    # Rule 13 — track_id format (presence + format only; existence against the tracks
    # DB is deferred to dispatch_cli's door validation, which has DB access — mirrors
    # how role/skill existence is deferred to compile_plan per the module docstring)
    if spec.track_id is not None:
        _track_id = spec.track_id.strip()
        if not _track_id or not _ID_RE.match(_track_id):
            return Reject("bad-track-id", f"track_id {spec.track_id!r} does not match id regex")

    # Rule 14 — chain-link format (dispatch-20260802-model-ssot-en-ketenlink).
    # parent_dispatch must be a well-formed dispatch id when present; tier values
    # must come from the cost-tier vocabulary so the receipt's escalation signal
    # is joinable (never free-text).
    if spec.parent_dispatch is not None:
        _parent = spec.parent_dispatch.strip()
        if not _parent or not _ID_RE.match(_parent):
            return Reject("bad-parent-dispatch", f"parent_dispatch {spec.parent_dispatch!r} does not match id regex")
    for _tier_field, _tier_val in (("tier_from", spec.tier_from), ("tier_to", spec.tier_to)):
        if _tier_val is not None and _tier_val.strip() not in _VALID_TIERS:
            return Reject("bad-tier-value", f"{_tier_field} {_tier_val!r} is not one of {sorted(_VALID_TIERS)}")

    # Rule 15 — work_ref format (OI-1137). An explicit work-ref is a git branch name (may
    # contain "/"), validated with git's own ref rules. Strip a leading origin/ or refs/heads/
    # prefix before validating, since the resolver normalizes those away at use time.
    _work_ref_err = _work_ref_reject(spec)
    if _work_ref_err is not None:
        return _work_ref_err

    # Rule 16 — review gate must be a registered gate name (see _gate_reject).
    _gate_err = _gate_reject(spec)
    if _gate_err is not None:
        return _gate_err

    # Rule 17 — skill slug format (RS-1). A staged skill names ONE folder under
    # ``skills/`` or ``.claude/skills/``, so the slug is the id convention plus a
    # ban on ``..``. EXISTENCE is deliberately not checked here: it is a staging
    # rule (stage_spec_bundle refuses an unknown skill at the trust boundary) and
    # a compile-time rule (dispatch_plan._skill_reject, RS-2), exactly as the
    # docstring above states for skill presence.
    if spec.skill is not None:
        _skill_err = _validate_skill_slug(spec.skill.strip())
        if _skill_err is not None:
            return Reject("bad-skill", f"skill {spec.skill!r} is not a valid skill slug ({_skill_err})")

    # Rule 18 — permission policy digest (permissions P4): absent is fine, present must be a digest.
    _digest_err = _policy_digest_reject(spec.permission_policy_digest)
    if _digest_err is not None:
        return _digest_err

    return ValidatedSpec(
        spec=spec,
        instruction_text=instruction_text,
        normalized_paths=tuple(normalized),
        instruction_sha256=computed_sha256,
    )


def _read_instruction_file(spec: DispatchSpec) -> "str | Reject":
    """Rule 5: instruction_file must be absolute, regular, non-symlink and UTF-8 readable."""
    ifile = spec.instruction_file
    if not ifile.is_absolute():
        return Reject("instruction-unreadable", f"instruction_file must be absolute, got {ifile}")
    try:
        stat = ifile.stat()
    except OSError as exc:
        return Reject("instruction-unreadable", f"instruction_file not accessible: {exc}")
    import stat as stat_mod
    if not stat_mod.S_ISREG(stat.st_mode):
        return Reject("instruction-unreadable", f"instruction_file is not a regular file: {ifile}")
    if ifile.is_symlink():
        return Reject("instruction-unreadable", f"instruction_file must not be a symlink: {ifile}")
    try:
        instruction_text = ifile.read_text(encoding="utf-8")
    except OSError as exc:
        return Reject("instruction-unreadable", f"instruction_file not readable: {exc}")
    except UnicodeDecodeError as exc:
        # P1 (PR-4c): a non-UTF-8 instruction must Reject, not raise out of the door.
        # The "door never panics" invariant must cover validation, not just runtime.
        return Reject("instruction-unreadable", f"instruction_file is not valid UTF-8: {exc}")
    return instruction_text


def _work_ref_reject(spec: DispatchSpec) -> "Reject | None":
    """Rule 15: an explicit work_ref must be a valid git branch name (OI-1137)."""
    if spec.work_ref is not None:
        _work_ref = spec.work_ref.strip()
        for _prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
            if _work_ref.startswith(_prefix):
                _work_ref = _work_ref[len(_prefix):]
                break
        _err = _validate_branch_ref(_work_ref)
        if _err is not None:
            return Reject(
                "bad-work-ref",
                f"work_ref {spec.work_ref!r} is not a valid branch name ({_err})",
            )
    return None
