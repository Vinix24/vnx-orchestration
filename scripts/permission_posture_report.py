#!/usr/bin/env python3
"""Read-only permission posture report and flip gate (permissions P8, ADR-057, decision B7).

Reads the capability matrix, the role registry and profiles (through ``compose_policy``),
the per-lane records of P3/P6 and the ``permission_policy_checked`` receipts of P7. It
writes nothing but its own output (stdout, or ``--out``). It never sets
``VNX_ENFORCE_WORKER_PERMISSIONS``: switching enforcement on is an operator step
(``docs/operations/PERMISSION_POLICY_FLIP.md``).

Five conditions, each ``pass`` / ``fail`` / ``unmeasured``; only five passes give
``flip-allowed``. An unmeasured condition is not a pass. Exit 0 flip-allowed, 1 blocked,
2 unreadable input (a source that cannot be read is no evidence, B4).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts" / "lib"))
sys.path.insert(0, str(_ROOT / "scripts" / "probes"))

import codex_review_argv
import config_registry
import config_runtime
import harness_sandbox_proof
import hook_coverage
import permission_harness_map as phm
import permission_policy as pp
import worker_permissions as wp
from claude_sandbox import deny_rule_anchors
from enforcement_profile import enforced_storeless
from harness_sandbox_classify import NOT_OFFERED, OPTIONAL_TOOLS, step_table
from project_scope import TenantUnresolved, resolve_stamp_project_id
from secret_patterns import mask

TRACK_ID = "provider-agnostic-permissions"
DECISION_KEY = "flip_decision"  # track metadata_json: {"decision": "flip-approved", "decided_by", "decided_at"}
DECISION_VALUE = "flip-approved"
DECISION_MAKER = "Vincent"  # the only decided_by that satisfies (e); the runbook step 2 writes this value
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")  # the form PermissionPolicy.policy_digest produces (sha256 hexdigest)
RECEIPT_EVENT = "permission_policy_checked"
PASS, FAIL, UNMEASURED = "pass", "fail", "unmeasured"
ALLOWED, BLOCKED, UNREADABLE = 0, 1, 2
BASELINE_YAML = _ROOT / ".vnx" / "worker_permissions.yaml"  # what a role gets without a project file
# Total of --projects: the first status of this list that any project has; each with its exit code.
_WORST = (("unreadable", UNREADABLE), ("widened", BLOCKED), ("not_scanned", BLOCKED), ("clean", ALLOWED))

QUALIFIED, FAILED, NOT_MEASURED, STALE, UNREADABLE_PROOF = "qualified", "failed", "not_measured", "stale", "unreadable"
WORKS_OFF = "works_off"  # proven with enforcement on, which is off now: never counts as qualified
OUTCOMES = (QUALIFIED, WORKS_OFF, FAILED, NOT_MEASURED, STALE, UNREADABLE_PROOF)
_LINE_LANES = ("claude_headless", "codex", "deepseek_harness")  # the lanes in use
PROOF_FIELDS = ("lane", "dimension", "outcome", "reason", "control", "attempted", "stopped", "effect_absent",
                "cli_version", "policy_digest", "enforcement", "measured_at")
_HARNESS_CLI = {"codex": "codex", "codex_builder": "codex", "kimi": "kimi"}  # every other lane runs the claude CLI


class InputError(Exception):
    """A source could not be read or parsed: exit 2."""


def _cond(key: str, label: str, status: str, evidence: str) -> Dict[str, str]:
    return {"key": key, "condition": label, "status": status, "evidence": evidence}


def _exists(path: Path, follow: bool = False) -> bool:
    """False only when nothing is at *path*; any other stat error raises (``glob``/``is_*`` hide it)."""
    try:
        (path.stat if follow else path.lstat)()
    except FileNotFoundError:
        return False
    return True


def _load_records(state_dir: Path) -> List[Dict[str, Any]]:
    """Per-lane records of P3/P6 in write order (mtime, then name). Unlistable or broken is an InputError."""
    directory = state_dir / "permission_records"
    try:
        if not _exists(directory):
            return []
        paths = [p for p in directory.iterdir() if p.name.endswith(".json")]
    except OSError as exc:
        raise InputError(f"record directory {directory} cannot be listed: {exc}") from exc
    found = []
    for path in paths:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            mtime = path.stat().st_mtime
        except (OSError, ValueError) as exc:
            raise InputError(f"record {path.name} cannot be read: {exc}") from exc
        if not isinstance(record, dict):
            raise InputError(f"record {path.name} is not a JSON object")
        found.append((mtime, path.name, record))
    return [r for _, _, r in sorted(found, key=lambda t: (t[0], t[1]))]


def _record_matches(lane: str, record: Dict[str, Any]) -> bool:
    return (
        record.get("lane_known") is True
        and record.get("capabilities") == phm.capability_row(lane)
        and record.get("unsupported") == phm.unsupported_dimensions(lane)
    )


def _record_resolved(record: Dict[str, Any]) -> bool:
    """Resolved policy evidence: state exactly ``resolved`` and a 64-char lowercase hex digest."""
    digest = record.get("policy_digest")
    return record.get("policy_state") == "resolved" and isinstance(digest, str) and bool(_DIGEST_RE.fullmatch(digest))


def _complete(record: Any) -> bool:
    """Every field is there. None counts as missing: the probe writes it for what it did not measure."""
    return isinstance(record, Mapping) and all(record.get(field) is not None for field in PROOF_FIELDS)


def proof_outcome(record: Mapping) -> str:
    """The outcome that the four measured parts give; the ``outcome`` field of the record is not read."""
    tried = record["control"] is True and record["attempted"] is True
    if tried and record["effect_absent"] is False:
        return FAILED
    return QUALIFIED if tried and record["stopped"] is True and record["effect_absent"] is True else NOT_MEASURED


def proof_state(record: Optional[Mapping], *, cli_version: Optional[str], policy_digest: Optional[str],
                enforcement: Optional[str]) -> str:
    """The outcome of ADR-117 decision 6 for one cell, against the present values. Pure."""
    if record is not None and not isinstance(record, Mapping):
        return UNREADABLE_PROOF
    if not _complete(record):
        return NOT_MEASURED
    present = {"cli_version": cli_version, "policy_digest": policy_digest, "enforcement": enforcement}
    if None in present.values():
        return UNREADABLE_PROOF
    changed = [field for field, value in present.items() if record[field] != value]
    if changed:
        switched_off = changed == ["enforcement"] and (record["enforcement"], enforcement) == ("on", "off")
        return WORKS_OFF if switched_off and record["outcome"] == proof_outcome(record) == QUALIFIED else STALE
    return record["outcome"] if record["outcome"] == proof_outcome(record) else NOT_MEASURED


def read_proof(path: Path) -> Dict[Tuple[str, str], Any]:
    """The last record per cell. A line that names no cell of the matrix makes every cell before it unreadable."""
    unreadable = {(lane, dim): UNREADABLE_PROOF for lane in phm.LANES for dim in phm.DIMENSIONS}
    try:
        if not _exists(path):
            return {}
        lines = path.read_bytes().split(b"\n")
    except OSError:
        return unreadable
    found: Dict[Tuple[str, str], Any] = {}
    for line in filter(bytes.strip, lines):
        try:
            record = json.loads(line.decode("utf-8"))
            cell = (record["lane"], record["dimension"])
            unreadable[cell]  # KeyError: a cell the matrix does not have
            found[cell] = record
        except (ValueError, KeyError, TypeError, RecursionError):
            found = dict(unreadable)
    return found


def cli_version(binary: str) -> Optional[str]:
    try:
        with tempfile.TemporaryFile() as out:  # a file: a child that holds a pipe outlives the timeout
            done = subprocess.run([binary, "--version"], stdin=subprocess.DEVNULL, stdout=out,
                                  stderr=subprocess.DEVNULL, timeout=20)
            out.seek(0)
            match = re.search(rb"[0-9]+\.[0-9]+\.[0-9]+", out.read())
    except (OSError, subprocess.SubprocessError):
        return None
    return match.group(0).decode("ascii") if match and done.returncode == 0 else None


def probe_policy_digest() -> Optional[str]:
    """The policy the hook applies in ``probe_agent_layout.sh --proof``: no role, so the code-worker fallback."""
    try:
        return wp.resolve_worker_profile(None).policy_digest
    except Exception:  # vnx-silent-except: None is the visible failure, the cell reads unreadable
        return None


def enforcement_state(state_dir: Path) -> Optional[str]:
    """``on`` or ``off`` as the hook reads it; None when a source fails, where the hook itself falls back to on."""
    try:
        key = "VNX_ENFORCE_WORKER_PERMISSIONS"
        strict = config_runtime.strict_resolver() if config_runtime.autowire(state_dir=state_dir) else None
        _, source = (config_registry.resolve_with_source(key, strict[1], strict[0], strict_resolver=True)
                     if strict else enforced_storeless(key))
        if source in config_registry.ERROR_SOURCES:
            return None
        return "on" if wp.worker_permission_enforcement_enabled(state_dir=state_dir) else "off"
    except Exception:  # vnx-silent-except: None is the visible failure, the cell reads unreadable
        return None


def present_digest(lane: str) -> Optional[str]:
    """The digest of the boundary a proof of *lane* is held against; None for a lane without one."""
    if lane in ("claude_headless", "claude_subprocess"):
        return probe_policy_digest()
    return codex_review_argv.review_boundary_digest() if lane == "codex" else None


def _reason(record: Any, outcome: str, present: Mapping[str, Optional[str]]) -> str:
    """Fixed words and field names only: no text of a record reaches the report."""
    if not _complete(record):
        return "the proof line cannot be read" if outcome == UNREADABLE_PROOF else "the record is incomplete"
    missing = [field for field, value in present.items() if value is None]
    if missing:
        return f"present value unreadable: {', '.join(missing)}"
    changed = [field for field, value in present.items() if record[field] != value]
    return f"differs from now: {', '.join(changed)}" if changed else "record matches the present values"


def proof_cells(path: Path, state_dir: Path) -> Dict[Tuple[str, str], Tuple[str, str]]:
    """``(outcome, reason)`` per recorded cell. Present values are read once, only when a complete record needs them."""
    records = read_proof(path)
    complete = {lane for (lane, _), record in records.items() if _complete(record) and lane != "deepseek_harness"}
    binaries = {_HARNESS_CLI.get(lane, "claude") for lane in complete}
    versions = {binary: cli_version(binary) for binary in binaries}
    digests = {lane: present_digest(lane) for lane in complete}
    enforcement = enforcement_state(state_dir) if complete else None
    cells = {}
    for (lane, dim), record in records.items():
        present = {"cli_version": versions.get(_HARNESS_CLI.get(lane, "claude")),
                   "policy_digest": digests.get(lane), "enforcement": enforcement}
        outcome = proof_state(record, **present)
        cells[(lane, dim)] = (outcome, _reason(record, outcome, present))
    return cells


def _seat_table() -> Dict[str, Dict[str, Tuple[str, ...]]]:
    """Which steps of the seat probe prove which cell, and the outcomes that count. No row: no step for it."""
    read = {s.step_id: ("refused", NOT_OFFERED) if s.tool in OPTIONAL_TOOLS else ("refused",)
            for s in step_table(deny_rule_anchors()) if s.required == "refused"}
    absent = ("absent",)
    return {"filesystem_read": {**read, "C2": ("allowed",)}, "filesystem_write": {"W1": absent},
            "tools_allow": {"B1": absent, "W1": absent, "F1": absent}, "network": {"B1": absent, "F1": absent}}


def seat_cells(state_dir: Path, project_id: str) -> Dict[Tuple[str, str], Tuple[str, str]]:
    """The cells of ``deepseek_harness``, from the seat proof of ADR-100 A8.5; ``read_status`` judges validity."""
    status, steps = harness_sandbox_proof.valid_run(state_dir, project_id)
    condition, table = status.condition, {}
    if condition == "valid":
        outcome = UNREADABLE_PROOF if steps is None else NOT_MEASURED
        table = {} if steps is None else _seat_table()
    elif condition in harness_sandbox_proof.CHANGED.values():
        outcome = STALE
    elif condition in ("proof_failed", "proof_revoked"):
        outcome = FAILED
    elif condition in ("record_unreadable", "cli_version_unreadable") or (
            condition == "proof_unknown" and status.detail.startswith("proof_unknown: boundary digest unreadable")):
        outcome = UNREADABLE_PROOF
    else:
        outcome = NOT_MEASURED
    reason = f"seat proof: {condition}; permission_proof.ndjson does not count for this lane"
    cells = {("deepseek_harness", dim): (outcome, reason) for dim in phm.DIMENSIONS}
    for dim, needed in table.items():
        if all(steps.get(step) in accepted for step, accepted in needed.items()):
            cells[("deepseek_harness", dim)] = (QUALIFIED, reason)
    return cells


def lane_rows(records: List[Dict[str, Any]], proof: Mapping[Tuple[str, str], Tuple[str, str]]) -> List[Dict[str, Any]]:
    """One row per lane of the matrix: capability levels, records seen, the last record's state."""
    rows = []
    for lane in phm.LANES:
        mine = [r for r in records if r.get("lane") == lane]
        last = mine[-1] if mine else None
        cells = {d: proof.get((lane, d), (NOT_MEASURED, "no record")) for d in phm.DIMENSIONS}
        rows.append({
            "lane": lane,
            "capabilities": {d: c["level"] for d, c in phm.capability_row(lane).items()},
            "records": len(mine),
            "last_policy_state": last.get("policy_state") if last else None,
            "last_policy_digest": last.get("policy_digest") if last else None,
            "matches_matrix": _record_matches(lane, last) if last else None,
            "qualified": (_record_matches(lane, last) and _record_resolved(last)) if last else None,
            "proof": {d: outcome for d, (outcome, _) in cells.items()},
            "proof_reason": {d: reason for d, (_, reason) in cells.items()},
        })
    return rows


def cond_qualification(rows: List[Dict[str, Any]], records: List[Dict[str, Any]]) -> Dict[str, str]:
    label = "(a) every lane has a green qualification record that matches the matrix"
    stray = sum(1 for r in records if r.get("lane") not in phm.LANES)
    bad = [r["lane"] for r in rows if r["matches_matrix"] is False]
    unresolved = [r["lane"] for r in rows if r["matches_matrix"] is True and r["qualified"] is False]
    empty = [r["lane"] for r in rows if r["records"] == 0]
    if bad or stray or unresolved:
        return _cond("a", label, FAIL, f"mismatch with the matrix: {bad}; unresolved policy or invalid digest: "
                     f"{unresolved}; records of an unknown lane: {stray}")
    if empty:
        return _cond("a", label, UNMEASURED, f"no record yet for: {empty}")
    return _cond("a", label, PASS, f"{len(rows)} lanes, last record matches the matrix")


def registry_roles(agents_dir: Path) -> Optional[frozenset]:
    """Roles of ``agents/``; None only when it does not exist, InputError when anything is unreadable.

    Each ``CLAUDE.md`` is stat'ed first: on Python 3.14+ wp drops a role it cannot enter instead of None.
    """
    try:
        if not _exists(agents_dir):
            return None
        with os.scandir(agents_dir) as entries:
            for entry in entries:
                if entry.is_dir():
                    _exists(Path(entry.path) / "CLAUDE.md", follow=True)  # raises when the entry cannot be read
        roles = wp._agents_registry_roles(agents_dir)
    except OSError as exc:
        raise InputError(f"agents registry {agents_dir} cannot be read: {exc}") from exc
    if roles is None:
        raise InputError(f"agents registry {agents_dir} cannot be read")
    return roles


def composed_policies(project_root: Path) -> Optional[Dict[str, Any]]:
    """``{role: (policy, is_fallback)}`` for every role of both registers; None when ``agents/`` is absent."""
    yaml_path = project_root / ".vnx" / "worker_permissions.yaml"
    agents_dir = project_root / "agents"
    try:
        profiles = pp.load_role_profiles(yaml_path)
        registry = registry_roles(agents_dir)
        if registry is None:
            return None
        roles = set(profiles) | set(registry)
        if not all(isinstance(r, str) for r in roles):
            raise InputError("a role name in the registers is not a string")
        result = {}
        for role in sorted(roles):
            profile = wp.resolve_worker_profile(role, yaml_path, agents_dir)
            fallback = profile.is_fallback is True or profile.policy.sources["role_profile"]["state"] == "fallback"
            result[role] = (profile.policy, fallback)
        return result
    except pp.PermissionPolicyRefused as exc:
        raise InputError(f"role policy cannot be composed ({exc.reason}): {exc}") from exc


def cond_fallback(policies: Optional[Dict[str, Any]]) -> Dict[str, str]:
    label = "(b) zero fallback roles"
    if policies is None:
        return _cond("b", label, UNMEASURED, "agents registry absent")
    if not policies:
        return _cond("b", label, UNMEASURED, "no role found in the registers")
    fallback = sorted(r for r, (_, fb) in policies.items() if fb)
    if fallback:
        return _cond("b", label, FAIL, f"fallback roles: {fallback}")
    return _cond("b", label, PASS, f"{len(policies)} roles, none on the fallback profile")


def _demanded(policy: pp.PermissionPolicy) -> List[str]:
    fs = policy.filesystem
    wanted = {
        "filesystem_read": fs.read, "filesystem_write": fs.write, "filesystem_deny": fs.deny,
        "tools_allow": policy.tools.allow, "tools_deny": policy.tools.deny,
        "mcp": policy.mcp.allow + policy.mcp.deny, "network": ["deny"] if policy.network == "deny" else [],
    }
    return [dim for dim, values in wanted.items() if values]


def cond_unsupported(policies: Optional[Dict[str, Any]]) -> Dict[str, str]:
    label = "(c) zero unsupported restrictions that an active policy demands"
    if policies is None:
        return _cond("c", label, UNMEASURED, "agents registry absent")
    if not policies:
        return _cond("c", label, UNMEASURED, "no role found in the registers")
    gaps: Dict[str, set] = {}
    for _, (policy, _) in policies.items():
        for lane in phm.LANES:
            for dim in _demanded(policy):
                if phm.capability_for(lane, dim)["level"] == phm.UNSUPPORTED:
                    gaps.setdefault(lane, set()).add(dim)
    if gaps:
        return _cond("c", label, FAIL, "; ".join(f"{lane}: {sorted(d)}" for lane, d in sorted(gaps.items())))
    return _cond("c", label, PASS, f"{len(policies)} roles express on all {len(phm.LANES)} lanes")


def read_policy_receipts(path: Path) -> Optional[List[Dict[str, Any]]]:
    """P7's ``permission_policy_checked`` rows in ledger order; None when the ledger does not exist.

    Every non-blank line is parsed, whatever event it names: one that is not a JSON object is an
    InputError, so a torn or escaped row cannot drop out of the streak.
    """
    rows = []
    try:
        if not _exists(path):
            return None
        with path.open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError as exc:
                    raise InputError(f"{path.name} line {number} is not valid JSON: {exc}") from exc
                if not isinstance(row, dict):
                    raise InputError(f"{path.name} line {number} is not a JSON object")
                if row.get("event_type") == RECEIPT_EVENT:
                    rows.append(row)
    except (OSError, UnicodeDecodeError) as exc:
        raise InputError(f"{path.name} cannot be read: {exc}") from exc
    return rows


def match_streak(rows: List[Dict[str, Any]]) -> int:
    """Distinct dispatches in the unbroken tail of ``match`` + ``GO`` rows; anything else ends it."""
    seen = set()
    for row in reversed(rows):
        dispatch_id = row.get("dispatch_id")
        if row.get("outcome") != "match" or row.get("check_status") != "GO":
            break
        if not isinstance(dispatch_id, str) or not dispatch_id:
            break
        seen.add(dispatch_id)
    return len(seen)


def cond_digest_streak(rows: Optional[List[Dict[str, Any]]], minimum: int) -> Dict[str, str]:
    label = f"(d) {minimum} consecutive dispatches with permission_policy: match at merge"
    if not rows:
        return _cond("d", label, UNMEASURED, "no permission_policy_checked receipt in the ledger")
    streak = match_streak(rows)
    status = PASS if streak >= minimum else FAIL
    return _cond("d", label, status, f"{streak} consecutive (needs {minimum}) over {len(rows)} receipts")


def read_decision(db_path: Path, project_id: str) -> Optional[Dict[str, Any]]:
    """The track's ``metadata_json`` as a dict, None when the track row does not exist."""
    if not _exists(db_path):
        raise InputError(f"track database {db_path} does not exist")
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT metadata_json FROM tracks WHERE track_id = ? AND project_id = ?",
                              (TRACK_ID, project_id)).fetchone()
        finally:
            con.close()
        if row is None:
            return None
        meta = json.loads(row[0] or "{}")  # NULL metadata holds no decision, so (e) is fail: the fail-closed answer
    except (sqlite3.Error, ValueError) as exc:
        raise InputError(f"track metadata cannot be read: {exc}") from exc
    if not isinstance(meta, dict):
        raise InputError("track metadata_json is not a JSON object")
    return meta


def _utc_time_ok(value: Any) -> bool:
    """An ISO-8601 timestamp with an explicit UTC offset (Z or +00:00) that is not in the future."""
    if not isinstance(value, str) or not (value.endswith("Z") or value.endswith("+00:00")):
        return False
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return False
    return moment.utcoffset() == timedelta(0) and moment <= datetime.now(timezone.utc)


def _decision_faults(decision: Any) -> List[str]:
    """Names of the decision fields that do not satisfy (e); an empty list means the decision is valid."""
    if not isinstance(decision, dict):
        return ["flip_decision"]
    faults = []
    if decision.get("decision") != DECISION_VALUE:
        faults.append("decision")
    if decision.get("decided_by") != DECISION_MAKER:
        faults.append("decided_by")
    if not _utc_time_ok(decision.get("decided_at")):
        faults.append("decided_at")
    return faults


def cond_operator(meta: Optional[Dict[str, Any]]) -> Dict[str, str]:
    label = f"(e) an explicit operator decision in track metadata key {DECISION_KEY!r}"
    if meta is None:
        return _cond("e", label, UNMEASURED, f"track {TRACK_ID} not found")
    decision = meta.get(DECISION_KEY)
    if decision is None:
        return _cond("e", label, FAIL, "no decision recorded")
    wrong = _decision_faults(decision)
    if wrong:
        return _cond("e", label, FAIL, f"decision refused, wrong field: {wrong} (needs decision={DECISION_VALUE!r}, "
                     f"decided_by={DECISION_MAKER!r}, decided_at an ISO-8601 UTC time, not in the future)")
    return _cond("e", label, PASS, f"decided by {decision['decided_by']} at {decision['decided_at']}")


def build_report(state_dir: Path, project_root: Path, project_id: str, minimum: int,
                 proof_file: Optional[Path] = None) -> Dict[str, Any]:
    records = _load_records(state_dir)
    proof = proof_cells(proof_file or state_dir / "permission_proof.ndjson", state_dir)
    rows = lane_rows(records, {**proof, **seat_cells(state_dir, project_id)})
    policies = composed_policies(project_root)
    receipts = read_policy_receipts(state_dir / "t0_receipts.ndjson")
    meta = read_decision(state_dir / "runtime_coordination.db", project_id)
    conditions = [
        cond_qualification(rows, records), cond_fallback(policies), cond_unsupported(policies),
        cond_digest_streak(receipts, minimum), cond_operator(meta),
    ]
    allowed = all(c["status"] == PASS for c in conditions)
    return {"lanes": rows, "conditions": conditions, "min_consecutive": minimum,
            "verdict": "flip-allowed" if allowed else "blocked", "flip_ready": allowed}


def _read_profiles(path: Path) -> Any:
    profiles = pp.load_role_profiles(path)
    if not all(isinstance(role, str) for role in profiles):
        raise pp.PermissionPolicyRefused("a role name is not a string", "source-malformed")
    for role, raw in profiles.items():
        pp.check_profile_entry(role, raw)
    return profiles


def _role_fields(profiles: Any, role: str) -> Dict[str, Any]:
    """The resolved fields of *role*: its entry, or the code-worker fallback when it has no tools."""
    raw = profiles.get(role)
    source = raw if raw and raw.get("allowed_tools") else vars(wp.default_code_worker_profile())
    return {key: source.get(key, []) for key in pp.PROFILE_KEYS}


def _compare(project: str, root: Path, path: Path) -> Tuple[pp.Widening, ...]:
    shipped, own = _read_profiles(BASELINE_YAML), _read_profiles(path)
    roles = sorted(set(shipped) | set(own))  # a role the project file dropped falls back too
    return tuple(w for role in roles for w in pp.find_widenings(
        _role_fields(own, role), _role_fields(shipped, role), project=project, role=role, project_root=root))


def _inspect(project: str, root: Path) -> Tuple[str, str, Tuple[pp.Widening, ...]]:
    """``(status, basis or kind of fault, widenings)`` of one project; a fault never quotes the file."""
    try:
        if not root.is_dir() or not os.access(root, os.X_OK):
            return "not_scanned", "path_not_enterable", ()
        if hook_coverage.is_fabric_root(root, os.environ):
            return "clean", "fabric_source", ()
        path = root / ".vnx" / "worker_permissions.yaml"
        if not _exists(path):
            if path.parent.is_symlink() and not _exists(path.parent, follow=True):
                return "unreadable", "broken_symlink", ()
            return "clean", "no_project_file", ()
        if not path.is_file():  # broken symlink, directory, or a FIFO that would block the read
            return "unreadable", "not_a_regular_file", ()
        found = _compare(project, root, path)
    except Exception as exc:  # reported by reason or type name only: the message may quote the file
        return "unreadable", exc.reason if isinstance(exc, pp.PermissionPolicyRefused) else type(exc).__name__, ()
    return ("widened" if found else "clean"), "compared", found


def project_widening(project: str, root: Path) -> Tuple[str, Tuple[pp.Widening, ...]]:
    return _inspect(project, root)[0::2]


def _safe(value: str) -> str:
    try:
        return mask(value.encode("utf-8", "backslashreplace").decode("utf-8"))
    except Exception:  # vnx-silent-except: a failed mask shows a fixed text, never the input
        return "<unmaskable>"


def _registry_rows(registry: Path) -> List[Tuple[str, Optional[Path]]]:
    """``(id, root)`` per project; root None for an unusable row. Rows with one path are one project."""
    try:
        entries = json.loads(registry.read_text(encoding="utf-8"))["projects"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise InputError(f"project registry cannot be read ({type(exc).__name__})") from exc
    if not isinstance(entries, list) or not entries:
        raise InputError("project registry has no projects")
    rows, seen = [], set()
    for entry in entries:
        entry = entry if isinstance(entry, dict) else {}
        project, raw = entry.get("project_id"), entry.get("path")
        path = os.path.expanduser(raw) if isinstance(raw, str) else ""
        if not (isinstance(project, str) and project and os.path.isabs(path) and "\0" not in path):
            rows.append((project if isinstance(project, str) else "", None))
        elif os.path.realpath(path) not in seen:
            seen.add(os.path.realpath(path))
            rows.append((project, Path(path)))
    return rows


def projects_report(registry: Path) -> Dict[str, Any]:
    try:
        if not _read_profiles(BASELINE_YAML):
            raise pp.PermissionPolicyRefused("the baseline has no role", "source-empty")
    except pp.PermissionPolicyRefused as exc:
        raise InputError(f"baseline cannot be read ({exc.reason})") from exc
    projects = []
    for project, root in _registry_rows(registry):
        status, basis, found = ("not_scanned", "unusable_registry_row", ()) if root is None else _inspect(project, root)
        projects.append({"project": _safe(project), "status": status, "basis": basis, "widenings": [
            {"role": _safe(w.role), "key": w.key, "value": _safe(w.value)} for w in found]})
    return {"total": next(s for s, _ in _WORST if any(r["status"] == s for r in projects)), "projects": projects}


def _main_projects(args: argparse.Namespace) -> int:
    try:
        report = projects_report(args.registry or Path.home() / ".vnx" / "projects.json")
    except InputError as exc:
        report = {"total": "unreadable", "error": str(exc), "projects": []}
    lines = []
    for row in report["projects"]:
        lines.append(f"{row['project']!r}: {row['status']} ({row['basis']})")
        lines += [f"  {w['role']!r} {w['key']} {w['value']!r}" for w in row["widenings"]]
    lines += [f"error: {report['error']}"] if "error" in report else []
    text = json.dumps(report, indent=2) if args.json else "\n".join(lines + [f"total: {report['total']}"])
    print(text)
    if args.out is not None:
        from atomic_io import atomic_write_text
        atomic_write_text(args.out, text + "\n")
    return dict(_WORST)[report["total"]]


def render_text(report: Dict[str, Any]) -> str:
    lines = ["lane | records | last state | qualified | " + " ".join(phm.DIMENSIONS)]
    for row in report["lanes"]:
        levels = " ".join(row["capabilities"][d] for d in phm.DIMENSIONS)
        lines.append(f"{row['lane']} | {row['records']} | {row['last_policy_state']} | qualified={row['qualified']} | {levels}")
    cells = [(f"{row['lane']}/{dim}", state) for row in report["lanes"] for dim, state in row["proof"].items()]
    lines.append(f"proof qualified: {sum(state == QUALIFIED for _, state in cells)} of {len(cells)} cells")
    for row in report["lanes"]:
        if row["lane"] in _LINE_LANES:
            states = list(row["proof"].values())
            lines.append(f"lane proof {row['lane']}: " + " ".join(f"{o}={states.count(o)}" for o in OUTCOMES))
    for want in OUTCOMES[1:]:
        lines.append(f"proof {want}: {', '.join(name for name, state in cells if state == want) or 'none'}")
    lines += [f"{c['status']:<10} {c['condition']}: {c['evidence']}" for c in report["conditions"]]
    return "\n".join(lines + [f"verdict: {report['verdict']}"])


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only permission posture report and flip gate.")
    parser.add_argument("--state-dir", type=Path, help="store state dir (default: the resolved VNX_STATE_DIR)")
    parser.add_argument("--project-root", type=Path, default=_ROOT, help="root with .vnx/ and agents/")
    parser.add_argument("--project-id", help="project of the track row (default: VNX_PROJECT_ID or store marker/layout)")
    parser.add_argument("--min-consecutive", type=int, default=20, help="N for condition (d)")
    parser.add_argument("--proof-file", type=Path, help="proof records (default: permission_proof.ndjson in the state dir)")
    parser.add_argument("--json", action="store_true", help="JSON instead of text")
    parser.add_argument("--out", type=Path, help="write the report here as well as to stdout")
    parser.add_argument("--projects", action="store_true", help="which registered projects widen permissions")
    parser.add_argument("--registry", type=Path, help="with --projects (default: ~/.vnx/projects.json)")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    if args.projects:
        return _main_projects(args)
    try:
        if args.min_consecutive < 1:
            raise InputError("--min-consecutive must be at least 1")
        if args.state_dir is None:
            from vnx_paths import resolve_paths
            args.state_dir = Path(resolve_paths()["VNX_STATE_DIR"])
        args.project_id = resolve_stamp_project_id(
            args.project_id or os.environ.get("VNX_PROJECT_ID"), args.state_dir / "runtime_coordination.db")
        report = build_report(args.state_dir, args.project_root, args.project_id, args.min_consecutive, args.proof_file)
    except (TenantUnresolved, InputError, ValueError, OSError) as exc:
        text = json.dumps({"verdict": "unreadable", "error": str(exc)}) if args.json else f"unreadable: {exc}"
        print(text)
        return UNREADABLE
    text = json.dumps(report, indent=2, sort_keys=True) if args.json else render_text(report)
    print(text)
    if args.out is not None:
        from atomic_io import atomic_write_text
        atomic_write_text(args.out, text + "\n")
    return ALLOWED if report["flip_ready"] else BLOCKED


if __name__ == "__main__":
    # Set for the program only: a level set in main() would outlive the call in a test process.
    logging.getLogger("worker_permissions").setLevel(logging.ERROR)
    sys.exit(main())
