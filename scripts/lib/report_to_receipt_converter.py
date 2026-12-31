"""report_to_receipt_converter.py — generic unified_report -> governed receipt.

Scans unified_reports/*.md (and headless/) for reports not yet converted to
receipts. Parses YAML frontmatter (--- style) and falls back to filename-based
dispatch_id derivation.  Emits a governed receipt via append_receipt_payload()
so every report — regardless of who wrote it — enters the audit trail.

Part of the universal governance interface:
  report on disk -> receipt processor -> t0_receipts.ndjson

Idempotency layers:
  1. Permanent: SHA-256 of each report file in
     $VNX_STATE_DIR/report_to_receipt_processed.txt (survives restarts).
     This is the converter's OWN dedicated hash-set — it does NOT read or
     write the Bash receipt processor's processed_receipts.txt watermark
     (the two systems use separate dedup stores to avoid format conflation).
  2. Short-term: append_receipt_payload() rolling idempotency cache
     (receipt_idempotency_recent.ndjson, default 5-min window) guards against
     concurrent calls and same-cycle races.

Wired into receipt_processor.sh poll loop — NOT a competing daemon.
Called every ~30 s (every 6 poll cycles); non-fatal on any error. Past the Bash
lane's VNX_MAX_AGE_HOURS cutoff, only this converter's hash scan retries.

Report format support:
  - YAML frontmatter (--- key: value --- blocks) written by governance_emit.py
  - **Key**: value bold-field format written by human workers
  - Filename-derived dispatch_id as last-resort fallback
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ADR-045 (K-8b): one decision, in report_lifecycle_mode. Imported as a MODULE so
# `report_line` is not rebound here for other writers to reuse.
import report_lifecycle_mode
from atomic_io import atomic_write_text
from project_scope import TenantUnresolved, resolve_stamp_project_id
from project_id_refusals import record_project_id_refusal
from receipt_schema import REPORT_INGESTED_EVENT_TYPE
from dispatch_identity import _IDENTITY_UNRESOLVED  # single canonical sentinel (dispatch-20260804-190000)
# Canonical receipt status vocabulary (single generated source). The converter
# no longer carries its own hand-copied terminal-status sets; it resolves every
# declared status through resolve_status_category() below.
from event_outcome_semantics import UnknownStatusError, resolve_status_category
# Identity-block windows, value cleaning and the undeclared-status rule live
# with the report body contract so the converter and report_parser.py share one
# definition of each.
from vnx_ids import PROJECT_ID_RE
from report_body_contract import (
    DERIVED_STATUS_SOURCE,
    clean_identity_value,
    identity_windows,
    resolve_undeclared_status,
)
# Closed provider vocabulary (golf1a-provider-enum). _normalise_provider below
# is a thin wrapper around normalize_provider() — see provider_identity.py for
# the full reconciliation with governance_emit._PROVIDER_RE.
from provider_identity import ProviderIdentity, UnrecognizedProviderError, normalize_provider
# The rejection-alarm rule this beacon shares with receipt_conversion_rejections:
# both beacons judge the same accumulated history by the same window.
from receipt_conversion_rejection_beacon import (
    REJECTION_ALARM_WINDOW_SECONDS,
    _rejected_at_epoch,  # canonical stamp parse, never a second copy
    alarm_after_sighting, latest_rejected_entry,
    load_rejected_history,
    recent_rejections,
)

_LIB_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _LIB_DIR.parent  # scripts/ — append_receipt.py lives here
_WATERMARK_FILENAME = "report_to_receipt_processed.txt"
# OI-1102: the Bash receipt processor uses a separate watermark file
# (processed_receipts.txt). The Python converter must also write to it so
# the two processors share one dedup store — a report processed by the
# Python converter must be skipped by the Bash processor and vice versa.
_BASH_WATERMARK_FILENAME = "processed_receipts.txt"

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
# OI-1125: workers also write the colon INSIDE the closing markers
# (`**Dispatch-ID:** value`), not just after them (`**Dispatch-ID**: value`).
# Two alternatives, one per colon placement — Python's re has no branch-reset
# groups, so group 1/2 hold the outer-colon form and group 3/4 the
# inner-colon form; exactly one pair is non-None per match.
#
# OI-1132: BOTH alternatives carry the exact anchor _DISPATCH_PLAIN_RE got
# in #1445 — `^` with no leading `\s*`, then an optional list marker followed
# by exactly one literal space (`[-*] `). #1445 anchored the plain-text path
# precisely so quoted unified-diff removal lines (`-    Dispatch-ID:
# old-value`, arbitrary reindentation after the `-`) and indented code-block
# lines can never be adopted as identity, but left the bold branches loose:
# the inner-colon alternative accepted `^\s*` + `[-*]\s+` (so a diff-removal
# `-    **Dispatch-ID:** old-stale-value` and an indented
# `    **Dispatch-ID:** quoted-example` both matched — reproduced on the
# #1445 branch), and the outer-colon alternative had no anchor at all: a
# bare substring search that matched mid-line, mid-prose, and inside quoted
# diffs (it already produced a real corpus false positive — a report's OWN
# changelog prose quoting `` `**Dispatch-ID:**` labels `` matched as a field
# declaration, shadowing the report's genuine bare Dispatch-ID line via
# fields.setdefault order). The value's id-shape check (dispatch_spec._ID_RE)
# cannot save this: a stale foreign id is a perfectly legal id shape — only
# the line anchor separates a field declaration from quoted content.
#
# Blast radius measured across all 4230 reports in unified_reports/
# (2026-08-11, method as in #1445): 0 reports change dispatch_id under the
# anchored form; 1 report changes any consumed key at all
# (20260610-gate-kimi-pr836.md, whose old `status`="Active" was itself
# scraped from a quoted diff context line ` **Status**: Active` — dropping
# it is this very bug being fixed, not a regression). Neither alternative
# matches bold text with no colon at all (e.g. `**note** text`).
_BOLD_KV_RE = re.compile(
    r"^(?:[-*] )?\*\*([^*]+)\*\*:\s*(.+)|^(?:[-*] )?\*\*([^*]+):\*\*\s*(.+)",
    re.MULTILINE,
)
# OI-1120: the report contract tells workers to stamp the id "as a plain-text
# or bold field" — a markdown list item (`- Dispatch-ID: x`) is plainly within
# that instruction, so the optional leading marker must be tolerated. `+` is
# deliberately excluded from the marker class: it is also the unified-diff
# addition prefix, and reports routinely quote diffs in their body — e.g.
# `+        dispatch_id: str,` (a pasted function signature) matched with `+`
# included, which is not a real id stamp. `-`/`*` cover every genuine
# list-item occurrence observed in the corpus (grep across 4411 real reports:
# 5 genuine `- Dispatch-ID:` stamps, 0 false positives) with no such collision.
#
# OI-1120 round 2: `-` is ALSO the unified-diff REMOVAL prefix, and the first
# cut (leading `\s*` + `[-*]\s+`) treated it as symmetric with a genuine list
# item, so `-        dispatch_id: str,` (a pasted removed function signature)
# and `-    Dispatch-ID: old-value` (a pasted removed id stamp) both matched —
# the second one is dangerous: a report quoting a diff that REMOVES a
# Dispatch-ID line would adopt the OLD value as the receipt identity. Anchored
# at `^` with no leading `\s*`, and the marker is followed by exactly one
# literal space (`[-*] `, not `[-*]\s+`): a genuine list item is always
# "marker, single space, label" with nothing else preceding it on the line,
# while a diff-removal line has arbitrary reindentation whitespace after the
# `-` that no longer lines up with a single space. This also stops matching
# an indented line (the shape a fenced/indented code block produces),
# closing the "code block placeholder" gap the round-1 test recorded as a
# known pre-existing hole. Blast-radius re-measured across all 4015 reports
# in unified_reports/ (2026-08-10): 0 reports whose only Dispatch-ID form is
# indented — nothing regresses from dropping the leading `\s*`.
_DISPATCH_PLAIN_RE = re.compile(
    r"^(?:[-*] )?Dispatch-ID:\s*(\S+)\s*$", re.MULTILINE | re.IGNORECASE
)
_DISPATCH_ID_KEY_RE = re.compile(
    r"^(?:[-*] )?dispatch_id:\s*(\S+)\s*$", re.MULTILINE | re.IGNORECASE
)


# ---------------------------------------------------------------------------
# OI-1120: non-dispatch report classification — scope the register
# cross-check to dispatch reports only
# ---------------------------------------------------------------------------

# Producer-controlled: review_gate_manager.headless_reports_dir is set from
# VNX_HEADLESS_REPORTS_DIR, which defaults to <reports_dir>/headless
# (vnx_paths.py:543-544) and is the ONLY directory review_gate_manager writes
# HEADLESS-*.md reports into (review_gate_manager.py:61, :129-141). scan_and_
# convert() / main() already walk this directory as a dedicated scan target
# (this module, main()) alongside the top-level unified_reports/ — a report
# living there is, by construction, never a dispatch report.
_HEADLESS_REPORTS_DIRNAME = "headless"

# Producer-controlled: panel.py and worktree_release.py both write into the
# top-level unified_reports/ directory (same directory real dispatch reports
# land in), so directory placement cannot distinguish them. Each prefix below
# is the literal filename template the writer hardcodes for every report it
# produces — not a guessed shape:
#   scripts/panel.py:101           f"panel-{args.mode}-{uuid4().hex[:8]}.md"
#   scripts/lib/worktree_release.py:632  f"worktree-release-{ts}.md"
# Neither writer ever emits a Dispatch-ID/dispatch_id field or the dispatch
# report body-contract headings (## Summary/## Changes/## Verification/
# ## Open Items) — both are tool-output reports, not dispatch reports, and a
# filename prefix owned by the producer is the only signal available to key
# on. Measured against the live dead-letter directory (2026-08-10, 221
# files): 3 panel-*.md + 5 worktree-release-*.md, both prefixes fully
# disjoint from the 15 real dispatch report filenames present in that corpus.
_NON_DISPATCH_FILENAME_PREFIXES = (
    "panel-",
    "worktree-release-",
)


def _classify_non_dispatch_report(report_path: Path) -> Optional[str]:
    """Return a skip reason when *report_path* is a known non-dispatch report.

    Returns None when the report is a dispatch-report candidate and must go
    through the normal pipeline (including the register cross-check below).
    A non-None return means: this file was never a dispatch report to begin
    with, so it must never be judged against the dispatch register and must
    never be dead-lettered as ``unknown_dispatch``.
    """
    if report_path.parent.name == _HEADLESS_REPORTS_DIRNAME:
        return "headless_gate_report"
    from governance_emit import is_attempt_sidecar  # noqa: PLC0415
    if is_attempt_sidecar(report_path):
        return "earlier_attempt_sidecar"
    name = report_path.name
    for prefix in _NON_DISPATCH_FILENAME_PREFIXES:
        if name.startswith(prefix):
            return "non_dispatch_tool_output"
    return None


# ---------------------------------------------------------------------------
# OI-1102: dispatch-register cross-check + dead-letter quarantine
# ---------------------------------------------------------------------------

def _is_known_dispatch(dispatch_id: str, state_dir: Optional[Path] = None) -> bool:
    """Return True when *dispatch_id* exists in the dispatch register.

    Parses each line of the NDJSON dispatch register
    (``dispatch_register.ndjson``) as a JSON object and compares the
    ``dispatch_id`` field.  This is robust against ANY JSON formatting
    difference — spacing, key order, extra fields — unlike a raw substring
    search that ties the match to a specific serialisation.

    Fail-open: returns True when the register file is missing or unreadable,
    so a transient I/O error never causes a healthy report to be dead-lettered.

    OI-1105: the dispatch register is sparse as of 2026-08-09.  The last
    entry is dated 2026-08-08T21:41Z; only ``backfill_pr_merged_receipts.py``
    still writes to it.  No dispatch lane adds entries; the four lane types
    (tmux-spawn, provider, envelope, and the subprocess adapter) are all
    absent.  Of the nine dispatches that went through the door on 9 August,
    zero appear in the register.

    The register cross-check is only reached when the report carries no
    content-side dispatch_id (``not content_id_valid``), which is already a
    contract violation.  A false negative here dead-letters the report into
    ``receipt_deadletter/`` — quarantine, not deletion — so the direction is
    safe.  The fail-open paths (missing/unreadable file) are structurally
    permissive; when the register file exists and is readable, the check is
    structural — it confirms or denies the dispatch_id against every parsed
    record — and a reader should not assume the old fail-open label still
    applies to the match path.
    """
    if state_dir is None:
        try:
            state_dir = _resolve_state_dir()
        except Exception:
            return True  # fail-open
    register_path = state_dir / "dispatch_register.ndjson"
    if not register_path.exists():
        return True  # fail-open: no register means no cross-check is possible
    try:
        with register_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if record.get("dispatch_id") == dispatch_id:
                    return True
        return False
    except OSError:
        return True  # fail-open


def _deadletter_report(
    report_path: Path,
    reason_code: str,
    state_dir: Path,
) -> None:
    """Quarantine *report_path* into the dead-letter directory.

    Uses the same directory layout as ``rp_deadletter.sh`` so both the Bash
    and Python lanes share one quarantine store.  The report file is moved to
    ``<state_dir>/receipt_deadletter/<filename>`` and an entry is appended to
    ``INDEX.txt``.  Best-effort: a failed move logs a warning and leaves the
    file in place (the next scan retries it).

    Also records the file's SHA-256 hash in the Bash watermark so the Bash
    receipt processor skips the quarantined file.
    """
    deadletter_dir = state_dir / "receipt_deadletter"
    try:
        deadletter_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning(
            "report_to_receipt_converter: cannot create dead-letter dir %s: %s",
            deadletter_dir, exc,
        )
        return

    report_name = report_path.name
    target = deadletter_dir / report_name
    if target.exists():
        file_hash = _compute_sha256(report_path)
        target = deadletter_dir / f"{report_path.stem}.{file_hash[:8]}.md"

    try:
        shutil.move(str(report_path), str(target))
    except OSError as exc:
        logger.warning(
            "report_to_receipt_converter: cannot dead-letter %s: %s",
            report_path.name, exc,
        )
        return

    # Append to INDEX.txt (same format as rp_deadletter.sh).
    try:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        file_hash = _compute_sha256(target)
        index_line = f"{ts} {file_hash} {reason_code} {report_name}\n"
        with (deadletter_dir / "INDEX.txt").open("a", encoding="utf-8") as fh:
            fh.write(index_line)
    except OSError as exc:
        logger.warning(
            "report_to_receipt_converter: cannot write dead-letter INDEX: %s", exc,
        )

    # Record hash in the Bash watermark so the Bash processor also skips it.
    bash_watermark = state_dir / _BASH_WATERMARK_FILENAME
    try:
        with bash_watermark.open("a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(file_hash + "\n")
            fcntl.flock(fh, fcntl.LOCK_UN)
    except OSError as exc:
        logger.warning(
            "report_to_receipt_converter: cannot update Bash watermark for "
            "dead-lettered %s: %s", report_name, exc,
        )

    logger.warning(
        "report_to_receipt_converter: DEAD-LETTERED %s (reason=%s) -> %s",
        report_name, reason_code, target,
    )


# ---------------------------------------------------------------------------
# SHA-256 helper
# ---------------------------------------------------------------------------

def _compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Watermark helpers (fcntl-locked append for concurrent safety)
# ---------------------------------------------------------------------------

def _load_watermark(watermark_path: Path) -> set:
    """Load processed hashes from watermark file into a set."""
    if not watermark_path.exists():
        return set()
    try:
        return {
            line.strip()
            for line in watermark_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
    except OSError as exc:
        logger.warning("report_to_receipt_converter: cannot read watermark %s: %s", watermark_path, exc)
        return set()


def _mark_processed(file_hash: str, watermark_path: Path) -> None:
    """Append hash to watermark file with an exclusive lock."""
    try:
        with watermark_path.open("a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(file_hash + "\n")
            fcntl.flock(fh, fcntl.LOCK_UN)
        logger.info(
            "report_to_receipt_converter: watermark state mutation hash=%s watermark=%s",
            file_hash[:16], watermark_path.name,
        )
    except OSError as exc:
        logger.warning("report_to_receipt_converter: cannot update watermark %s: %s", watermark_path, exc)


# ---------------------------------------------------------------------------
# Report parsing
# ---------------------------------------------------------------------------

def parse_frontmatter(text: str) -> Dict[str, Any]:
    """Parse --- YAML frontmatter.  Returns {} if absent or malformed.

    Only handles simple ``key: value`` lines (no nested YAML).  This covers
    the output of ``yaml.dump()`` as used by governance_emit.emit_unified_report().

    Values that were quoted by a YAML emitter (e.g. timestamp-like strings)
    have one layer of surrounding matching quotes stripped so the caller
    receives the bare value.
    """
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}
    fm: Dict[str, Any] = {}
    for raw_line in m.group(1).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip().lower().replace("-", "_").replace(" ", "_")
        val = val.strip()
        # Strip one layer of surrounding matching quotes (yaml.safe_dump
        # quotes timestamp-like strings to avoid YAML-native date parsing).
        if len(val) >= 2:
            if (val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'"):
                val = val[1:-1]
        if key and val:
            fm[key] = val
    return fm


# The keys of a report's identity block. Only these are looked for outside the
# head of the report; every other body field stays head-only.
_IDENTITY_KEYS = ("dispatch_id", "model", "provider")


def _bold_fields(window: str, *, only: Optional[Tuple[str, ...]] = None) -> Dict[str, str]:
    """``**Key**: value`` / ``**Key:** value`` fields of ``window``, first one per key."""
    fields: Dict[str, str] = {}
    for m in _BOLD_KV_RE.finditer(window):
        raw_key, raw_val = (
            (m.group(1), m.group(2)) if m.group(1) is not None else (m.group(3), m.group(4))
        )
        key = raw_key.strip().lower().replace("-", "_").replace(" ", "_")
        if only is not None and key not in only:
            continue
        # A bold key whose value is whitespace-only (e.g. truncated at the
        # text[:3000] scan boundary, or genuinely empty in the source report)
        # strips down to "" — splitlines() on "" is [], so index [0] would
        # raise IndexError. Guard it: no non-empty first line means no value.
        value_lines = raw_val.strip().splitlines()
        val = value_lines[0].strip() if value_lines else ""
        if key and val:
            fields.setdefault(key, val)
    return fields


def _plain_dispatch_id(window: str) -> Optional[str]:
    """``Dispatch-ID: x`` / ``dispatch_id: x`` plain-text stamp in ``window``."""
    for pattern in (_DISPATCH_PLAIN_RE, _DISPATCH_ID_KEY_RE):
        m = pattern.search(window)
        if m:
            return m.group(1).strip()
    return None


def _extract_body_fields(text: str) -> Dict[str, Any]:
    """Extract **Key**: value fields + plain-text Dispatch-ID fallback from body.

    Every field is read from the head of the report (first 3000 characters).
    The identity block (Dispatch-ID, Model, Provider) is also looked for at the
    tail, but only for a key the head did not carry, so a report that stamps its
    identity on top resolves exactly as before. Before the tail was searched a
    report that closed with its identity block read as having none and was
    booked ``report_contract_invalid`` (``missing_content_dispatch_id``).

    Identity values come back without the markdown around them:
    ``Dispatch-ID: **x**`` and ``**Dispatch-ID:** x`` both yield ``x``.
    """
    fields: Dict[str, Any] = dict(_bold_fields(text[:3000]))
    if "dispatch_id" not in fields:
        plain = _plain_dispatch_id(text[:3000])
        if plain:
            fields["dispatch_id"] = plain
    for window in identity_windows(text)[1:]:
        for key, val in _bold_fields(window, only=_IDENTITY_KEYS).items():
            fields.setdefault(key, val)
        if "dispatch_id" not in fields:
            plain = _plain_dispatch_id(window)
            if plain:
                fields["dispatch_id"] = plain
    for key in _IDENTITY_KEYS:
        if key in fields:
            cleaned = clean_identity_value(fields[key])
            if cleaned:
                fields[key] = cleaned
            else:
                del fields[key]
    return fields


def _dispatch_id_from_filename(path: Path) -> Optional[str]:
    """Derive dispatch_id by stripping known suffixes from the stem."""
    stem = path.stem
    for suffix in ("_report",):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    stem = stem.strip()
    return None if stem.lower() in ("", "unknown", "none", "null") else stem


def _load_route_decision(dispatch_id: str, state_dir: Path) -> Optional[Dict[str, Any]]:
    """Load per-dispatch route decision JSON.

    Two writers, two shapes, live in the same directory:

    1. ``dispatch_cli._persist_route_decision`` (the door — the dominant shape):
       ``{"decision": {"provider": ..., "model": ..., ...}, "dispatch_id": ...}``.
       Measured 2026-09-22 on the vnx-dev store: 764 of 765 files carry this
       shape. ``decision.provider`` and ``decision.model`` are the lane's OWN
       canonical values (already the short lane form, e.g. ``glm-harness`` /
       ``glm-5.2``), so they need NO ``parse_route_model_id`` round-trip.
    2. ``smart_router.write_route_decision`` (the legacy smart-router writer):
       ``{"strategy": "smart_router", "selected_model": <model_id>, ...}``.
       1 of 765 files. ``selected_model`` is a routing-recommendation model_id
       that MUST go through ``parse_route_model_id`` to split provider/model.

    Returns the parsed dict (either shape) or None when the file does not
    exist or cannot be parsed.
    """
    path = state_dir / "route_decisions" / f"{dispatch_id}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning(
            "route_decision lookup failed for dispatch_id=%s: type=%s err=%s; falling back to default strategy",
            dispatch_id, type(exc).__name__, exc,
        )
        return None


# ---------------------------------------------------------------------------
# Route-decision identity extraction (OI-1546 / OI-1547)
# ---------------------------------------------------------------------------
#
# Three explicit outcomes, NOT a silent fall-through to the report body:
#
#   ("lane", provider, model)   — the route decision is the authoritative
#                                 identity (the lane's own record of what ran).
#   ("body", None, None)         — no usable route decision; the report body is
#                                 the ONLY source left (OI-1547: this used to be
#                                 a silent fall-through indistinguishable from
#                                 "no route-decision file at all", so a decision
#                                 that existed but carried no identity read as
#                                 "the lane said nothing" — letting the body's
#                                 false self-declaration win by default).
#   ("legacy", provider, model)  — the legacy ``selected_model`` shape (1 of 765);
#                                 the model_id needs ``parse_route_model_id``.
#
# The "geen bruikbaar route-besluit" case is the THIRD branch, made explicit so
# a caller can tell "the lane left no record" apart from "the lane left a
# record with no identity" (OI-1547). Before this, both fell through to the body
# the same way, so the body's self-declaration — which on a harness lane is a
# LIE the worker cannot know is wrong (it introspects as sonnet/claude while
# the lane runs glm-5.2) — won by default for 764 of 765 dispatches.
_ROUTE_SOURCE_LANE = "lane"
_ROUTE_SOURCE_LEGACY = "legacy"
_ROUTE_SOURCE_BODY = "body"


def _extract_route_identity(
    route_dec: Optional[Dict[str, Any]],
) -> Tuple[str, Optional[str], Optional[str]]:
    """Split a route-decision dict into (source, provider, model).

    Returns one of the three ``_ROUTE_SOURCE_*`` outcomes above. Never raises:
    a malformed/empty route decision returns ``("body", None, None)`` so the
    caller falls back to the report body — but EXPLICITLY, not silently.

    Shape A (764 of 765, the door's ``_persist_route_decision``):
        ``decision.provider`` + ``decision.model`` are already canonical lane
        values (``glm-harness`` / ``glm-5.2``). Provider is normalised through
        the closed vocabulary; model passes through verbatim. A provider the
        vocabulary does not recognise demotes this branch to ``("body", ...)``
        — a stale/malformed decision is an auxiliary hint, not the sole source
        of truth (mirrors the legacy-shape contract one branch down).
    Shape B (1 of 765, the legacy ``smart_router.write_route_decision``):
        ``selected_model`` is a routing-recommendation model_id, split into
        (provider, model) via ``parse_route_model_id``.
    """
    if not isinstance(route_dec, dict):
        return _ROUTE_SOURCE_BODY, None, None

    # Shape A: the door's per-dispatch record (764 of 765).
    decision = route_dec.get("decision")
    if isinstance(decision, dict):
        lane_provider_raw = decision.get("provider")
        lane_model = decision.get("model")
        if lane_provider_raw and lane_model:
            try:
                lane_provider = _normalise_provider(str(lane_provider_raw))
            except UnrecognizedProviderError as exc:
                logger.warning(
                    "report_to_receipt_converter: route decision carries "
                    "unrecognized provider %r (%s) -- falling back to the "
                    "report body",
                    lane_provider_raw, exc,
                )
                return _ROUTE_SOURCE_BODY, None, None
            return _ROUTE_SOURCE_LANE, lane_provider, str(lane_model)
        # decision block present but missing provider/model -> explicit body
        # fallback (OI-1547), NOT a silent pass-through.
        if lane_provider_raw is not None or lane_model is not None:
            logger.warning(
                "report_to_receipt_converter: route decision present but "
                "incomplete (provider=%r, model=%r) -- explicit body fallback",
                lane_provider_raw, lane_model,
            )
            return _ROUTE_SOURCE_BODY, None, None

    # Shape B: the legacy smart-router record (1 of 765).
    selected_model = route_dec.get("selected_model")
    if selected_model:
        model_id = str(selected_model)
        try:
            from smart_router import parse_route_model_id  # noqa: PLC0415
            lane_provider_raw, lane_model = parse_route_model_id(model_id)
        except Exception:
            logger.debug(
                "report_to_receipt_converter: legacy selected_model lane "
                "resolution failed for model_id=%s",
                model_id,
                exc_info=True,
            )
            return _ROUTE_SOURCE_BODY, None, None
        if lane_provider_raw:
            try:
                lane_provider = _normalise_provider(lane_provider_raw)
            except UnrecognizedProviderError as exc:
                logger.warning(
                    "report_to_receipt_converter: legacy route decision carries "
                    "unrecognized provider %r (%s) -- falling back to the "
                    "report body",
                    lane_provider_raw, exc,
                )
                return _ROUTE_SOURCE_BODY, None, None
            return _ROUTE_SOURCE_LEGACY, lane_provider, lane_model

    # No usable identity in either shape — the explicit third branch (OI-1547).
    return _ROUTE_SOURCE_BODY, None, None


def _named_project_id(merged: Dict[str, Any]) -> Optional[str]:
    """The project id the report names, else None: any other value is prose (OI-3840)."""
    raw = str(merged.get("project_id") or "").strip().strip("*`").strip()
    value = re.sub(r"^(['\"])(.*)\1$", r"\2", raw).strip()
    return value if PROJECT_ID_RE.fullmatch(value) else None


def _resolve_report_role(
    dispatch_id: str, merged: Dict[str, Any], state_dir: Optional[Path]
) -> str:
    """Resolve the dispatch's real role for the converter receipt.

    W7 fix: the shared resolver prefers the report's OWN stamped ``role``
    (frontmatter/body — the author's resolved identity) over the
    dispatch_metadata join, matching every other emit path. The metadata join
    remains the fallback for reports whose author never stamped a role.

    FAIL-OPEN contract (mirrors PR-1/PR-2): any resolution error, missing DB,
    missing row, null/empty role, or the fake ``backend-developer`` default
    degrades to ``identity_unresolved`` — never ``unknown``, never the fake
    literal, never raises.
    """
    role: Optional[str] = None
    try:
        from dispatch_identity import resolve_effective_role  # noqa: PLC0415
        project_id = _named_project_id(merged)
        if not project_id:
            # The report's role join still needs a tenant; reuse the door's
            # canonical resolver rather than the door's private wrapper.
            from project_root import resolve_project_id  # noqa: PLC0415
            project_id = resolve_project_id()
        role = resolve_effective_role(
            merged.get("role"), dispatch_id, project_id, state_dir=state_dir,
        )
    except Exception:  # noqa: BLE001 — identity join is fail-open
        logger.debug(
            "report_to_receipt_converter: role resolution failed open dispatch=%s",
            dispatch_id,
            exc_info=True,
        )
        role = None
    return role or _IDENTITY_UNRESOLVED


# ---------------------------------------------------------------------------
# Provider string normalization (OI-1111, golf1a-provider-enum)
# ---------------------------------------------------------------------------


def _normalise_provider(provider_raw: str) -> str:
    """Normalise a provider string to its closed ``ProviderIdentity`` value.

    Thin wrapper around ``provider_identity.normalize_provider`` — see that
    module for the full closed vocabulary and per-value provenance.

    Variants observed in the ledger as of 2026-08-09:
      deepseek-harness (294), deepseek (27), ``deepseek (harness, key-auth)``
      (one self-report), litellm:deepseek (43), kimi-k3, kimi-code/k3.

    Without normalisation every cost aggregation over provider counts these as
    separate providers. The canonical lane values are the short forms the
    dispatch door uses.

    Raises:
        UnrecognizedProviderError: when *provider_raw* matches nothing in the
        closed vocabulary. This replaces the old ``return p`` fail-open
        passthrough (the mechanism by which free-text fragments — a literal
        `` `. `` and a torn-off instruction sentence among them — reached
        t0_receipts.ndjson verbatim on 2026-08-09). Callers must not swallow
        this into an invented value; see
        ``_build_receipt_from_report_core``'s handling, which books it as an
        explicit ``"unrecognized_provider"`` contract violation instead.
    """
    return normalize_provider(provider_raw).value


def _resolve_report_provider_model(
    dispatch_id: str, merged: Dict[str, Any], state_dir: Optional[Path]
) -> Tuple[str, str]:
    """Resolve provider and model from the lane, falling back to the body.

    OI-1111: on harness lanes (GLM, DeepSeek) the worker introspects as
    sonnet/claude because the CLI around it thinks that is what it is.  The
    body therefore carries a false identity the worker cannot know is wrong.
    For model and provider the LANE wins — opposite precedence from
    ``_resolve_report_role``, where the body wins because the author's own
    role stamp is the authoritative source.

    Resolution order (OI-1546):
      1. Route decision JSON (``state_dir/route_decisions/<dispatch_id>.json``)
         — the lane's own record of which model was selected. Read in BOTH
         shapes: ``decision.provider``/``decision.model`` (the door's record,
         764 of 765) and the legacy ``selected_model`` (smart_router, 1 of 765).
         ``_extract_route_identity`` returns an explicit THIRD outcome
         (``_ROUTE_SOURCE_BODY``) when a decision file exists but carries no
         usable identity, so that case no longer reads as "the lane was silent"
         (OI-1547).
      2. Report body/frontmatter fields — fallback when the route decision
         yielded no identity (e.g. plan-gate seats that do not go through the
         smart router, or a decision file that exists but is incomplete).

    Raises:
        UnrecognizedProviderError: propagated from the body-fallback call to
        ``_normalise_provider`` (step 2) when NEITHER the lane nor the body
        yields a recognisable provider. A lane-side normalisation failure
        (step 1) is caught inside ``_extract_route_identity`` and demoted to a
        WARNING + explicit body fallback — a stale/malformed route-decision
        file is an auxiliary hint, not the sole source of truth, so it must
        not by itself refuse the receipt. Only exhausting BOTH sources raises.
    """
    provider: Optional[str] = None
    model: Optional[str] = None
    route_source: str = _ROUTE_SOURCE_BODY

    # Lane identity first: the route decision knows which model ran. Read it
    # in BOTH shapes (OI-1546) — the door's ``decision`` block (764 of 765)
    # AND the legacy ``selected_model`` (1 of 765). The old code only checked
    # ``selected_model``, so for 764 of 765 dispatches the lane never fired and
    # the converter silently fell back to the body's self-declaration — which
    # on a harness lane is a LIE the worker cannot know is wrong.
    if state_dir and dispatch_id:
        route_dec = _load_route_decision(dispatch_id, state_dir)
        route_source, lane_provider, lane_model = _extract_route_identity(route_dec)
        if route_source in (_ROUTE_SOURCE_LANE, _ROUTE_SOURCE_LEGACY) and lane_provider:
            provider = lane_provider
            model = lane_model
            logger.info(
                "report_to_receipt_converter: lane identity from route decision "
                "(source=%s) dispatch=%s provider=%s model=%s",
                route_source, dispatch_id, provider, model,
            )

    # Body fallback: only used when lane resolution produced nothing. Left
    # UNPROTECTED by design — an UnrecognizedProviderError here means both
    # sources are exhausted and must propagate (see docstring).
    if not provider:
        logger.info(
            "report_to_receipt_converter: no usable lane identity "
            "(route_source=%s) dispatch=%s -- using report body",
            route_source, dispatch_id,
        )
        provider = _normalise_provider(merged.get("provider", "unknown"))
    if not model:
        model = (merged.get("model") or "").strip()

    return provider, model


# Terminal-status classification is no longer a hand-copied pair of frozensets.
# build_receipt_from_report() resolves every declared status through
# event_outcome_semantics.resolve_status_category() — the single generated
# vocabulary — so the converter cannot drift from the canonical outcome sets.
#
#   "success"       -> fail-closed validation (OI-1035 et al.) must all pass
#   "failure"       -> task_failed receipt (OI-1130), never a task_complete
#   "ignorable"     -> no outcome signal, keeps pre-existing contract semantics
#   "no_signal"     -> status absent AND no usable exit_code fallback (OI-1408);
#                      the written receipt still stamps status="no_signal",
#                      never an empty string — see the receipt construction below
#   anything else   -> refused as task_failed with failure_reason="unknown_status"
#
# OI-1408: an absent status is resolved BEFORE the categorization above by
# falling back to the report's exit_code (required by schemas/unified_report_v1.
# json, unlike status): exit_code==0 -> "success", nonzero -> "failed". When
# exit_code is ALSO absent/unparseable, a report that satisfies the body
# contract is derived as "done" (report_body_contract.resolve_undeclared_status,
# the definition dispatch_govern applies too) and marked ``status_source:
# report_contract``. Only a report the contract gives no evidence for falls
# through to "no_signal" (in practice one that fails the contract lands as
# report_contract_invalid first). This derives the input to the one canonical
# mapping; it is not a second mapping.


def _check_branch_on_origin(dispatch_id: str) -> bool:
    """Return True when ``dispatch/<dispatch_id>`` exists on origin.

    Uses ``git ls-remote --heads`` so the check is a real measurement against
    the remote, not a local-ref assumption.  A branch that was committed
    locally but never pushed returns False — this is the OI-1011 signal.
    """
    branch = f"dispatch/{dispatch_id}"
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--heads", "origin", branch],
            capture_output=True, text=True, timeout=10,
        )
        return result.returncode == 0 and bool(result.stdout.strip())
    except Exception:
        return False


def _parse_pr_number(pr_ref: Optional[str]) -> Optional[int]:
    """Parse a PR reference (``#1234``, ``1234``) into an int; None when unparseable."""
    if not pr_ref:
        return None
    try:
        return int(str(pr_ref).strip().lstrip("#").strip())
    except (TypeError, ValueError):
        return None


def _verify_pr_exists(
    pr_number: int, *, timeout: int = 15, expected_head_ref: Optional[str] = None,
) -> bool:
    """Return True when *pr_number* resolves to a real PR on GitHub.

    Uses ``gh pr view <n> --json state,headRefName`` so existence is MEASURED
    against the remote — never taken from a report at face value (OI-1203: a
    number the worker types into its own report is a claim, not evidence).
    Returns False on any error (missing ``gh``, non-zero exit, unparseable
    output, timeout).

    ``expected_head_ref`` (OI-1599): when set, the PR must ALSO carry this
    exact ``headRefName`` or the check fails. Plain existence is not enough
    once the caller is about to bind this PR number to a SPECIFIC dispatch's
    gate obligation — a real PR that merely happens to share the typed number
    but belongs to a different branch must never be adopted, or the merge
    gate would later read gate evidence for the wrong PR.
    """
    gh = shutil.which("gh")
    if not gh:
        return False
    try:
        result = subprocess.run(
            [gh, "pr", "view", str(pr_number), "--json", "state,headRefName"],
            capture_output=True, text=True, timeout=timeout,
        )
        if result.returncode != 0:
            return False
        data = json.loads(result.stdout or "{}")
        if not isinstance(data, dict):
            return False
        if expected_head_ref is not None and data.get("headRefName") != expected_head_ref:
            return False
        return True
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return False


def _resolve_output_kind(merged: Optional[Dict[str, Any]]) -> str:
    """Resolve the dispatch's output_kind, defaulting to ``pr``.

    The report content (frontmatter/body) is the declared source.  A dispatch
    that never stamps one is assumed to be PR-producing — the same assumption
    the pre-OI-1203 branch-on-origin check made for every success claim.
    """
    kind = (merged or {}).get("output_kind") or ""
    kind = str(kind).strip().lower()
    return kind or "pr"


def _check_pr_delivery(dispatch_id: str, merged: Dict[str, Any]) -> List[str]:
    """Delivery check for an ``output_kind=pr`` success claim (OI-1203).

    A PR dispatch may only book success when work is demonstrably delivered:
    either a ``pr_ref`` that resolves to a real PR on GitHub (queried — a
    number the worker typed is a claim, not evidence), or a branch that is
    actually on origin.  Both failing means the work was left uncommitted or
    unpushed in a (possibly reaped) worktree, and the success claim is refused.
    """
    pr_ref = str(merged.get("pr_ref") or "").strip() if merged else ""
    pr_exists = False
    if pr_ref:
        pr_number = _parse_pr_number(pr_ref)
        if pr_number is not None:
            pr_exists = _verify_pr_exists(pr_number)

    if pr_exists:
        return []
    if _check_branch_on_origin(dispatch_id):
        return []

    if pr_ref:
        return [
            f"pr_ref_not_verified: pr_ref={pr_ref!r} resolves to no real PR and "
            f"branch dispatch/{dispatch_id} is not on origin"
        ]
    return [f"branch_not_on_origin: dispatch/{dispatch_id} not found on origin"]


def _run_fail_closed_checks(
    text: str,
    dispatch_id: str,
    body_result: Any,
    merged: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Run the fail-closed validation checks for terminal-success receipts.

    Returns a list of violation strings.  An empty list means all checks passed
    and the receipt may carry its claimed success status.

    Checks (OI-1035, OI-1011, OI-1002, OI-659, OI-1017, OI-1203):
      1. Frontmatter validates against ``schemas/unified_report_v1.json``.
      2. The four mandatory headings are present (body contract).
      3. For an ``output_kind=pr`` dispatch, work is demonstrably delivered —
         a verified PR or a branch on origin (OI-1203). Non-pr dispatches are
         untouched by this check (a document/analysis has no PR to deliver).
    """
    violations: List[str] = []

    # Check 1: v1 frontmatter validation
    # The import sits in its own try: an unbound SchemaViolation in the handler
    # below crashed the whole converter (OI-2975). A missing module is a named
    # violation, never a skip.
    try:
        from unified_report_schema import validate_frontmatter, SchemaViolation
    except ImportError as exc:
        violations.append(
            f"frontmatter_v1: schema module unavailable "
            f"({type(exc).__name__}: {str(exc)[:120]})"
        )
    else:
        try:
            validate_frontmatter(text)
        except SchemaViolation as exc:
            violations.append(f"frontmatter_v1: {exc}")

    # Check 2: body contract headings (re-verify via the existing validator)
    if not body_result.valid:
        violations.append(
            f"body_contract: missing required sections — "
            f"{', '.join(body_result.missing)}"
        )
        if body_result.placeholder:
            violations.append("body_contract: placeholder_summary")

    # Check 3 (OI-1203): delivery — only for output_kind=pr. A dispatch that
    # produces a document or analysis has no PR to deliver and must not be
    # blocked by the absence of a pushed branch.
    if _resolve_output_kind(merged) == "pr":
        violations.extend(_check_pr_delivery(dispatch_id, merged or {}))

    return violations


def _read_report_mtime(report_path: Path) -> Optional[float]:
    """When the worker WROTE the file this caller read — never the canonical path's.

    The receipt's own ``report_path`` can be a different file (codex round 2,
    advisory); a missing file yields ``None`` and the decision refuses instead.
    """
    try:
        return report_path.stat().st_mtime
    except OSError:
        return None


def _named_attempt(merged: Dict[str, Any]) -> Optional[int]:
    """The report's own ``attempt`` when it names a positive integer; else ``None``.

    THE one reader (K-8b round 3): ``report_parser.py`` imports this function
    instead of carrying a copy, so the two writers can never disagree about the
    same report. ``report_parser.extract_metadata`` reads frontmatter lines raw
    and keeps ``attempt: '1'`` quoted, while ``parse_frontmatter`` here strips
    the quotes; one layer of surrounding matching quotes is removed on both
    paths so ``1``, ``'1'``, ``"1"`` and `` 1 `` all mean 1. An unmatched quote
    (``'1``) or an empty value stays unparseable and names no attempt.

    ``report_lifecycle_mode`` reads an attempt off the receipt and refuses
    ``attempt_unknown`` for anything that is not a positive integer, so a
    report naming ``"x"`` / ``0`` hands over nothing and the decision
    attributes by write time as before (K-8b round 2, rule 3).
    """
    raw = merged.get("attempt")
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1]
    try:
        value = int(text)
    except (TypeError, ValueError):
        return None
    return value if value >= 1 else None


def report_hint_fields(text: str, receipt: Dict[str, Any]) -> Dict[str, Any]:
    """The hint fields the REPORT itself names — THE one hint builder (K-8b round 4)."""
    merged: Dict[str, Any] = {**_extract_body_fields(text), **parse_frontmatter(text)}
    named: Dict[str, Any] = {}
    tenant = _named_project_id(merged)
    if tenant and not receipt.get("project_id"):
        named["project_id"] = tenant
    attempt = _named_attempt(merged)
    if attempt is not None:
        named["attempt"] = attempt
    return named


def _log_refusal(exc: "report_lifecycle_mode.ReportPathRefused", report_path: Path) -> None:
    """Name the dispatch and the reason; the caller books nothing (K-8b rule 4)."""
    reason = f"ledger lifecycle {exc.code}: {exc.detail}"
    logger.warning(
        "report_to_receipt_converter: REFUSED (ledger lifecycle) dispatch=%s "
        "file=%s reason=%s",
        exc.dispatch_id, report_path.name, reason,
    )


def _lifecycle_refusal_outcome(exc: "report_lifecycle_mode.ReportPathRefused",
                               report_path: Path, state_dir: Optional[Path], dry_run: bool,
                               rejected_detail_sink: Optional[List[Dict[str, Any]]]) -> str:
    """``rejected`` for a permanent refusal the history carried for a CONTINUOUS day (OI-2542):
    it takes the model refusal's path. A transient or younger refusal is logged,
    stays ``error`` (booked nothing, retried) and is named in *rejected_detail_sink*
    as ``kind="lifecycle_refusal"`` either way.
    """
    reason = f"ledger lifecycle {exc.code}: {exc.detail}"
    entry = {"dispatch_id": str(exc.dispatch_id or ""), "file": report_path.name, "reason": reason,
             "kind": "lifecycle_refusal", "retried": True,
             "rejected_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if rejected_detail_sink is not None:
        rejected_detail_sink.append(entry)
    # Deadline on the REFUSAL (r3), not the report's mtime: an outage-returnee still waits a day.
    did, file_name = str(exc.dispatch_id or ""), report_path.name
    history = _load_prior_rejected_history(state_dir) if state_dir is not None else []
    alarm = alarm_after_sighting(latest_rejected_entry(history, did, file_name, reason),
                                 time.time(), _REJECTION_CONTINUITY_GAP_SECONDS)
    # A tenant mismatch against the report's own bytes can never change (OI-3840).
    final = exc.code in PERMANENT_LIFECYCLE_REFUSALS or (
        exc.code == "project_mismatch" and exc.tenant_from_report)
    if not (final and alarm > LIFECYCLE_REFUSAL_DEADLETTER_SECONDS):
        _log_refusal(exc, report_path)
        return "error"
    entry["retried"] = False  # quarantined: the alarm has to outlive the next scan
    logger.warning("report_to_receipt_converter: %sREJECTED (fail-closed) dispatch=%s file=%s reason=%s",
                   "[dry-run] " if dry_run else "", exc.dispatch_id, report_path.name, reason)
    if not dry_run and state_dir is not None:
        _deadletter_report(report_path, f"lifecycle_{exc.code}", state_dir)
    return "rejected"


def _same_booking(record: Dict[str, Any], receipt: Dict[str, Any]) -> bool:
    """True when *record* is the line *receipt* would book — attempt for attempt.

    K-8b rule 5: a ``report_ingested`` may only be suppressed by an earlier one
    with the same ``dispatch_id``, ``project_id`` and ``attempt``. Every legacy
    shape keeps the plain ``dispatch_id`` + ``receipt_kind`` match, byte for byte.
    """
    if record.get("dispatch_id") != receipt.get("dispatch_id"):
        return False
    if record.get("receipt_kind") != receipt.get("receipt_kind"):
        return False
    if str(receipt.get("event_type") or "").strip() != REPORT_INGESTED_EVENT_TYPE:
        return True
    return (
        str(record.get("event_type") or "").strip() == REPORT_INGESTED_EVENT_TYPE
        and record.get("project_id") == receipt.get("project_id")
        and record.get("attempt") == receipt.get("attempt")
    )


def _lifecycle_report_line(
    receipt: Dict[str, Any], text: str, *, state_dir: Optional[Path],
    report_path: Path,
) -> Dict[str, Any]:
    """The ONE shaping point: the line this dispatch's lifecycle mode asks for.

    A legacy dispatch gets its receipt object back untouched; a v3 dispatch gets
    one ``report_ingested`` copy. Only what the REPORT itself names goes on the
    hint copy — its tenant and its attempt — so a legacy booking never gains a
    field it did not have, and the tenant is resolved once, by K-8a.
    """
    named = report_hint_fields(text, receipt)
    hint = {**receipt, **named} if named else receipt
    try:
        line = report_lifecycle_mode.report_line(
            hint,
            state_dir=(state_dir if state_dir is not None
                       else report_lifecycle_mode.append_destination_state_dir()),
            report_written_at=_read_report_mtime(report_path),
        )
    except report_lifecycle_mode.ReportPathRefused as exc:
        exc.tenant_from_report = "project_id" in named
        raise
    return receipt if line is hint else line


def _reject_unknown_filename_id(
    dispatch_id: str, report_path: Path, state_dir: Optional[Path], *,
    content_id_valid: bool, dry_run: bool,
) -> bool:
    """OI-1102: reject a filename-only dispatch_id the register does not know.

    Returns True when the caller must stop: no receipt may be built for an
    identity the dispatch register has never seen. A content-side dispatch_id
    is authoritative and is never cross-checked; ``state_dir=None`` keeps the
    pre-existing "no store, no cross-check" behaviour. The register lookup
    itself fails open on a missing/unreadable register (``_is_known_dispatch``),
    so a transient I/O error never quarantines a healthy report.

    ``dry_run=True`` logs the would-be dead-letter instead of moving the file,
    so a measuring scan never mutates the store it reads (OI-1744).
    """
    if content_id_valid or state_dir is None:
        return False
    if _is_known_dispatch(dispatch_id, state_dir):
        return False
    if dry_run:
        logger.info(
            "report_to_receipt_converter: [dry-run] would dead-letter "
            "dispatch_id=%r (from filename %s) — not found in dispatch "
            "register; no file moved",
            dispatch_id, report_path.name,
        )
        return True
    logger.warning(
        "report_to_receipt_converter: dispatch_id=%r (from filename %s) "
        "not found in dispatch register — dead-lettering",
        dispatch_id, report_path.name,
    )
    _deadletter_report(report_path, "unknown_dispatch", state_dir)
    return True


def _resolve_lane_identity(
    dispatch_id: str, merged: Dict[str, Any], state_dir: Optional[Path],
    contract_violations: List[str],
) -> Tuple[str, str]:
    """Resolve ``(provider, model)`` from the lane, booking a refusal in place.

    ``_resolve_report_provider_model`` raises ``UnrecognizedProviderError``
    when NEITHER the lane nor the body yields a provider the closed
    ``ProviderIdentity`` vocabulary recognises. The core's contract is "never
    raises", so the refusal is appended to the caller's own
    ``contract_violations`` list (the same object, so the violation order is
    unchanged) and the receipt falls back to the closed ``UNKNOWN`` value with
    an empty model — never an invented provider string.
    """
    try:
        return _resolve_report_provider_model(dispatch_id, merged, state_dir)
    except UnrecognizedProviderError as exc:
        logger.warning(
            "report_to_receipt_converter: unrecognized provider for dispatch=%s: "
            "%s -- booking as report_contract_invalid instead of inventing a value",
            dispatch_id, exc,
        )
        provider, model = ProviderIdentity.UNKNOWN.value, ""
        contract_violations.append("unrecognized_provider")
        return provider, model


def _build_receipt_from_report_core(
    report_path: Path, text: str, *, state_dir: Optional[Path] = None,
    dry_run: bool = False,
) -> Optional[Dict[str, Any]]:
    """Build a minimal governed receipt dict from report content.

    Returns:
    - event_type="task_complete" when the report passes all validation gates.
    - event_type="task_failed" with status="failure" when the report claims
      a terminal success status but fails one or more fail-closed checks
      (v1 frontmatter, body contract, branch on origin).
    - event_type="report_contract_invalid" when a dispatch_id is resolvable
      but the report fails the body contract or lacks a content-side
      dispatch_id AND does NOT claim a terminal success status.
      Filename-only dispatch_id is a contract violation.
    - None when no dispatch_id can be determined at all (warning logged).

    ``dry_run=True``: the dead-letter quarantine move is suppressed (logged
    as a would-do instead) so a measuring scan never mutates the store it
    reads — the same "nothing on disk changes" contract scan_and_convert()'s
    dry-run documents. OI-1744: before this flag existed the dead-letter move
    fired even under --dry-run, so the documented measurement instrument
    could not be pointed at a live store safely.

    Never raises.
    """
    sys.path.insert(0, str(_LIB_DIR))
    from report_body_contract import validate_body
    from dispatch_spec import _ID_RE  # OI-1122: single shape definition, shared with staging
    from datetime import datetime, timezone

    fm = parse_frontmatter(text)
    body = _extract_body_fields(text)
    # Frontmatter takes priority over body fields
    merged: Dict[str, Any] = {**body, **fm}

    # Check if dispatch_id comes from report content (frontmatter or body fields).
    # A filename-derived dispatch_id is NOT authoritative and is treated as a
    # contract violation — it must not produce a clean task_complete receipt.
    # OI-1122: a growing deny-list ("unknown"/"none"/"null") never covers a
    # template placeholder echoed back verbatim (`Dispatch-ID: <dispatch_id>`)
    # — the literal string isn't in the list, so it was adopted as the real
    # receipt identity, starving the actual dispatch of a closing receipt.
    # Validate the shape instead: dispatch_spec._ID_RE is the SAME rule
    # staging already enforces for a legal id, so a value that fails it can
    # never have been a real dispatch_id to begin with. A shape failure is
    # treated identically to a missing id — it falls through to the filename
    # fallback and the existing OI-1102 register cross-check below, not a
    # new rejection path of its own. The body contract is validated and all
    # contract violations are collected before deciding the receipt type.
    content_dispatch_id, content_id_valid, body_result, contract_violations = (
        _report_contract_violations(merged, text, validate_body, _ID_RE)
    )

    # Resolve the best available dispatch_id.  For contract-invalid receipts
    # we fall back to the filename so the audit trail has a key.
    dispatch_id: Optional[str] = (
        content_dispatch_id if content_id_valid
        else _dispatch_id_from_filename(report_path)
    )
    if not dispatch_id or dispatch_id.lower() in ("unknown", "none", "null"):
        logger.warning(
            "report_to_receipt_converter: no dispatch_id for %s — skipping",
            report_path.name,
        )
        return None

    # OI-1102: when the dispatch_id comes from the filename alone (not from
    # report content), cross-check it against the dispatch register.  A
    # filename with a prefix (e.g. "dispatch-<id>.md") produces a phantom
    # dispatch identity that never existed — the register won't know it,
    # and it must not enter the grootboek.  Dead-letter the report so no
    # lane retries it.
    if _reject_unknown_filename_id(
        dispatch_id, report_path, state_dir,
        content_id_valid=content_id_valid, dry_run=dry_run,
    ):
        return None

    timestamp = (
        merged.get("timestamp")
        or merged.get("recorded_at")
        or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    # OI-989/OI-993: resolve the report path via the shared resolver instead
    # of blindly using the scanner's current path.  When the worker wrote
    # multiple files (e.g. <id>.md AND dispatch-<id>.md), the resolver picks
    # the canonical form and flags ambiguity — the receipt carries the
    # canonical path and logs the ambiguity for T0.
    from report_path import resolve_report_path
    resolved = resolve_report_path(dispatch_id)
    canonical_report_path = str(resolved.path) if resolved is not None else str(report_path)
    ambiguous_report = resolved.ambiguous if resolved is not None else False

    # OI-1111: provider and model come from the LANE (route decision), not
    # from the body. On harness lanes (GLM, DeepSeek) the worker introspects
    # as sonnet/claude; the body is a false identity the worker cannot know
    # is wrong. The lane's route decision holds the authoritative identity.
    # Provider strings are normalised to canonical lane values so every cost
    # aggregation counts one provider, not four variants of the same lane.
    #
    # golf1a-provider-enum: _resolve_report_provider_model raises
    # UnrecognizedProviderError when NEITHER the lane nor the body yields a
    # provider the closed ProviderIdentity vocabulary recognises. This is
    # booked as an explicit contract violation (event_type=
    # "report_contract_invalid" below) rather than left to propagate — this
    # function's contract is "never raises" (see the caller-hardening comment
    # in _convert_one_detailed), and inventing a provider string no source
    # ever reported would be exactly the fail-open passthrough this replaces.
    _resolved_provider, _resolved_model = _resolve_lane_identity(
        dispatch_id, merged, state_dir, contract_violations,
    )

    base = _report_receipt_base(
        dispatch_id, merged, state_dir, _resolved_provider, _resolved_model,
        timestamp, canonical_report_path,
    )
    # Receipt-quality PR-3: converter receipts are dispatch-lane outcomes
    # (closed-set receipt_kind; the emit-time lint raises on untagged).
    # Receipt-quality PR-4: real role from dispatch_metadata via the
    # resolver; fail-open to identity_unresolved (never unknown / fake).
    # OI-1408: task_id is NOT part of the receipt_kind="dispatch" field
    # contract (append_receipt_internals/validation.py::
    # _validate_dispatch_field_contract). Measured across every dispatch
    # receipt written since 16-08 (3903
    # receipts): 3352 never carried the key at all, 551 carried the literal
    # sentinel "unknown" this line used to stamp, and ZERO ever carried a
    # real value — no emitter has ever had a task concept distinct from
    # dispatch_id. Fabricating "unknown" every time is worse than omitting
    # the key: it reads as data. Carry the field through ONLY when the
    # report itself declares a real, non-sentinel value.

    # OI-1035 fail-closed gate: when the report claims a terminal success
    # status, all three validation checks must pass before a success receipt
    # is written.  Failure on any check produces an explicit failure receipt
    # with a queryable reason — never a silent skip and never the pre-existing
    # "contract_invalid" bucket (which received 96 hits in 7 days and is
    # invisible to any alarm).
    # OI-1408: schemas/unified_report_v1.json REQUIRES exit_code but never
    # required status — a schema-valid v1 report can carry no status field
    # at all (measured: 20260823-alpha-a1-ledger-health-cadans.md, exit_code:
    # 0, no status key). Falling straight through to "no_signal" ignored an
    # answer sitting two lines above the missing status. Derive the outcome
    # from exit_code before treating the report as signal-less — this feeds
    # the SAME canonical vocabulary below (resolve_status_category), not a
    # second mapping.
    # No status and no usable exit_code. The report still says something:
    # one that satisfies the body contract and declares no failure
    # delivered its deliverable (the definition dispatch_govern already
    # applies, OI-1202). Before this step such a report landed as
    # ``no_signal`` beside a same-shaped report that happened to carry an
    # exit_code, and the quality score excluded it. Derived, not declared:
    # the receipt says so (``status_source``). A DECLARED status, the
    # literal ``unknown`` included, is a claim and is never re-derived.
    status_raw, status_derived = _derive_report_status(merged, dispatch_id, body_result)
    try:
        status_category = resolve_status_category(status_raw)
    except UnknownStatusError:
        # Fail-closed on the vocabulary itself: a status literal outside the
        # canonical list is refused as a failure, never adopted as a quiet
        # no-signal receipt. A new literal must enter the canonical vocabulary
        # first; an unknown one is evidence of a typo or an unvetted emitter.
        return _unknown_status_receipt(
            base, dispatch_id, status_raw, ambiguous_report, resolved,
        )

    is_terminal_success = status_category == "success" and not status_derived

    if is_terminal_success:
        # A derived status is not a success CLAIM, so the claim checks (a
        # verified PR, a branch on origin) do not apply to it: the report
        # made no assertion for them to refute. Delivery stays the merge
        # gate's evidence.
        receipt_out = _fail_closed_receipt(
            base, text, dispatch_id, status_raw, body_result, merged,
            ambiguous_report, resolved,
        )
        if receipt_out is not None:
            return receipt_out

    # OI-1130: a report that declares an explicit terminal FAILURE status is
    # failure-shaped by construction.  Before this mapping, the heartbeat-kill
    # report (which passes the body contract on purpose so the audit trail is
    # complete) landed as task_complete with status="" — a kill dressed as
    # success, detectable only by reading the Summary prose.  Declared failure
    # outranks contract violations: an explicit failure signal must never
    # degrade into the low-visibility contract_invalid bucket.
    if status_category == "failure":
        receipt_out: Dict[str, Any] = {
            **base,
            "event_type": "task_failed",
            "status": "failed",
        }
        failure_reason = str(merged.get("failure_reason") or "").strip()
        if failure_reason:
            receipt_out["failure_reason"] = failure_reason
        _stamp_ambiguous_report(receipt_out, ambiguous_report, resolved)
        return receipt_out

    if contract_violations:
        logger.warning(
            "report_to_receipt_converter: contract violations in %s: %s"
            " — emitting as report_contract_invalid",
            report_path.name, contract_violations,
        )
        receipt_out: Dict[str, Any] = {
            **base,
            "event_type": "report_contract_invalid",
            "status": "contract_invalid",
            "contract_violations": contract_violations,
        }
        _stamp_ambiguous_report(receipt_out, ambiguous_report, resolved)
        return receipt_out

    # OI-1408: even with the exit_code fallback above, a report can still
    # carry neither status nor a parseable exit_code — genuinely no signal.
    # That residual case must still land with a readable outcome on the line
    # that hits disk, never an empty string (the OI-1382/1383 gap moved from
    # "no row" to "a row with no outcome"; this closes the second move).
    receipt: Dict[str, Any] = {
        **base,
        "event_type": "task_complete",
        "status": status_raw or "no_signal",
    }
    if status_derived:
        receipt["status_source"] = DERIVED_STATUS_SOURCE
    _stamp_ambiguous_report(receipt, ambiguous_report, resolved)
    if state_dir and dispatch_id:
        route_dec = _load_route_decision(dispatch_id, state_dir)
        if route_dec:
            receipt["route_decision"] = route_dec
    return receipt


def _report_contract_violations(
    merged: Dict[str, Any], text: str, validate_body: Any, id_re: Any,
) -> Tuple[Optional[str], bool, Any, List[str]]:
    """Content-side dispatch_id validity plus the body-contract violations.

    Returns ``(content_dispatch_id, content_id_valid, body_result,
    contract_violations)``; see the OI-1122 comment at the call site.
    """
    content_dispatch_id: Optional[str] = merged.get("dispatch_id") or None
    content_id_valid = bool(
        content_dispatch_id
        and content_dispatch_id.lower() not in ("unknown", "none", "null")
        and id_re.match(content_dispatch_id)
    )

    # Validate body against the report body contract.
    body_result = validate_body(text)

    # Collect all contract violations before deciding the receipt type.
    contract_violations: List[str] = []
    if not content_id_valid:
        contract_violations.append("missing_content_dispatch_id")
    if not body_result.valid:
        contract_violations.extend(body_result.missing)
        if body_result.placeholder:
            contract_violations.append("placeholder_summary")
    return content_dispatch_id, content_id_valid, body_result, contract_violations


def _report_receipt_base(
    dispatch_id: str, merged: Dict[str, Any], state_dir: Optional[Path],
    provider: str, model: str, timestamp: Any, canonical_report_path: str,
) -> Dict[str, Any]:
    """The shared receipt fields, plus ``task_id`` only when the report
    declares a real, non-sentinel value (OI-1408, see the call site)."""
    base: Dict[str, Any] = {
        "dispatch_id": dispatch_id,
        "receipt_kind": "dispatch",
        "role": _resolve_report_role(dispatch_id, merged, state_dir),
        "terminal": merged.get("terminal", "unknown"),
        "provider": provider,
        "model": model,
        "timestamp": timestamp,
        "report_path": canonical_report_path,
    }
    real_task_id = str(merged.get("task_id") or "").strip()
    if real_task_id and real_task_id.lower() not in {
        "unknown", "none", "null", "n/a", "na", "unset", "-",
    }:
        base["task_id"] = real_task_id
    return base


def _declared_success_vs_exit_code(
    status_raw: str, merged: Dict[str, Any], dispatch_id: str,
) -> str:
    """A declared success never overrides a non-zero exit: that stays ``failed``.

    One direction only: a declared failure is never touched here, and an absent
    or unparseable exit code leaves the declared status as it is.
    """
    try:
        if resolve_status_category(status_raw) != "success":
            return status_raw
    except UnknownStatusError:
        return status_raw  # refused later as unknown_status
    try:
        exit_code = int(str(merged.get("exit_code")).strip())
    except (TypeError, ValueError):
        return status_raw
    if exit_code == 0:
        return status_raw
    logger.warning(
        "report_to_receipt_converter: dispatch=%s declares status=%r but exit_code=%d — failed",
        dispatch_id, status_raw, exit_code,
    )
    return "failed"


def _derive_report_status(
    merged: Dict[str, Any], dispatch_id: str, body_result: Any,
) -> Tuple[str, bool]:
    """``(status_raw, status_derived)``: declared, else from exit_code, else from
    the report contract (only this sets ``status_derived``; see the call site)."""
    status_raw = (merged.get("status") or "").strip().lower()
    status_derived = False
    if status_raw:
        status_raw = _declared_success_vs_exit_code(status_raw, merged, dispatch_id)
    if not status_raw:
        exit_code_raw = merged.get("exit_code")
        if exit_code_raw is not None:
            try:
                exit_code = int(str(exit_code_raw).strip())
            except (TypeError, ValueError):
                exit_code = None
            if exit_code is not None:
                status_raw = "success" if exit_code == 0 else "failed"
                logger.info(
                    "report_to_receipt_converter: dispatch=%s no status field — "
                    "derived status=%r from exit_code=%d",
                    dispatch_id, status_raw, exit_code,
                )
    if not status_raw:
        derived = resolve_undeclared_status(status_raw, body_valid=body_result.valid)
        if derived is not None:
            status_raw = derived
            status_derived = True
            logger.info(
                "report_to_receipt_converter: dispatch=%s no status and no "
                "exit_code, derived status=%r from the report contract",
                dispatch_id, status_raw,
            )
    return status_raw, status_derived


def _stamp_ambiguous_report(
    receipt: Dict[str, Any], ambiguous_report: bool, resolved: Any,
) -> None:
    """OI-989/OI-993: stamp the ambiguity flag and every candidate path."""
    if ambiguous_report:
        receipt["ambiguous_report_path"] = True
        receipt["report_path_candidates"] = [
            {"path": str(c), "size": resolved.candidate_sizes[str(c)]}
            for c in resolved.candidates_found
        ] if resolved is not None else []


def _unknown_status_receipt(
    base: Dict[str, Any], dispatch_id: str, status_raw: str,
    ambiguous_report: bool, resolved: Any,
) -> Dict[str, Any]:
    """Refuse a status literal outside the canonical vocabulary as a failure."""
    logger.warning(
        "report_to_receipt_converter: unknown status dispatch=%s status=%r: refusing",
        dispatch_id, status_raw,
    )
    receipt_out: Dict[str, Any] = {
        **base,
        "event_type": "task_failed",
        "status": "failed",
        "failure_reason": "unknown_status",
        "unknown_status": status_raw,
    }
    _stamp_ambiguous_report(receipt_out, ambiguous_report, resolved)
    return receipt_out


def _fail_closed_receipt(
    base: Dict[str, Any], text: str, dispatch_id: str, status_raw: str,
    body_result: Any, merged: Dict[str, Any], ambiguous_report: bool,
    resolved: Any,
) -> Optional[Dict[str, Any]]:
    """OI-1035: the rejection receipt for a success claim that fails a
    fail-closed check, or None when every check passes."""
    fail_closed_violations = _run_fail_closed_checks(
        text, dispatch_id, body_result, merged=merged,
    )
    if not fail_closed_violations:
        return None
    logger.warning(
        "report_to_receipt_converter: fail-closed REJECTION dispatch=%s "
        "status=%s violations=%s",
        dispatch_id, status_raw, fail_closed_violations,
    )
    receipt_out: Dict[str, Any] = {
        **base,
        "event_type": "task_failed",
        "status": "failure",
        "fail_closed_violations": fail_closed_violations,
    }
    _stamp_ambiguous_report(receipt_out, ambiguous_report, resolved)
    return receipt_out


# ---------------------------------------------------------------------------
# Obligation PR-link (OI-1599)
# ---------------------------------------------------------------------------
#
# The dispatch door registers a review-gate obligation BEFORE the worker runs
# (gate_obligations.register_obligation, called from dispatch_cli.run_dispatch)
# — a dispatch that creates a NEW PR cannot know its PR number at that point,
# so the obligation lands with pr_number=None. pr_merge._resolve_declared_gate
# joins on pr_number and finds nothing for these obligations, so the merge
# gate refuses PRs that carry real, evidenced gate passes (OI-1508 / OI-1599,
# measured 2026-09-02: 286 of 591 obligations pr_number-less, all pending).
# scripts/gate_obligation_runner.py would close this gap later, but is not
# scheduled for every project (only mission-control's launchd label is
# loaded). This converter already resolves dispatch_id, state_dir and the
# report's own declared pr_ref for every report it processes — completing the
# link here needs no second channel, only asking the worker for the number
# (report_body_contract.build_directive) and reading what it wrote back.

_PR_LINK_LINKED = "linked"
_PR_LINK_UNREPORTED = "unreported"
_PR_LINK_REFUSED = "refused"


def _resolve_pr_link(
    dispatch_id: Optional[str], merged: Dict[str, Any], state_dir: Optional[Path],
    dry_run: bool = False,
) -> Tuple[str, Optional[str]]:
    """Best-effort: stamp this dispatch's PR number onto its gate obligation.

    Returns ``(pr_link, reason)``. ``pr_link`` is exactly one of
    ``"linked"``, ``"unreported"``, ``"refused"`` — never a boolean, and
    never a fourth value: a dispatch with no obligation record at all is not
    a failure of this mechanism (it is a dispatch that never declared a
    gate), so it is folded into ``"refused"`` with reason ``"no_obligation"``
    rather than invented as a distinct state. ``reason`` is populated only
    for ``"refused"``.

    The obligation is stamped (``pr_number`` + ``branch``) ONLY when all four
    hold:
      a. the report carries a ``pr_ref`` that parses to an integer;
      b. ``gh pr view`` confirms that PR exists;
      c. its ``headRefName`` is ``dispatch/<dispatch_id>`` — otherwise a
         mistyped or stale number would bind a stranger's PR to this
         obligation, and the merge gate would later read gate evidence for
         the WRONG PR;
      d. the obligation is still ``pending`` and carries no ``pr_number`` yet
         — an existing link is never overwritten and a terminal status is
         never reopened.

    ``dry_run=True``: every check still runs (the returned value is what a
    real run WOULD stamp) but the final ``update_obligation`` write is
    skipped — a measuring scan must not mutate gate-obligation state
    (OI-1744: same dry-run side-effect class as the dead-letter move).

    Never raises: obligation linking is best-effort relative to the receipt
    write path, the same contract ``register_obligation`` keeps at the door.
    """
    pr_ref = str(merged.get("pr_ref") or "").strip() if merged else ""
    if not pr_ref:
        return _PR_LINK_UNREPORTED, None
    if not dispatch_id or state_dir is None:
        return _PR_LINK_REFUSED, "no_dispatch_id_or_state_dir"

    try:
        sys.path.insert(0, str(_LIB_DIR))
        from gate_obligations import obligation_path, update_obligation, STATUS_PENDING

        path = obligation_path(state_dir, dispatch_id)
        if not path.exists():
            return _PR_LINK_REFUSED, "no_obligation"

        pr_number = _parse_pr_number(pr_ref)
        if pr_number is None:
            return _PR_LINK_REFUSED, f"unparseable_pr_ref:{pr_ref}"

        expected_branch = f"dispatch/{dispatch_id}"
        if not _verify_pr_exists(pr_number, expected_head_ref=expected_branch):
            return _PR_LINK_REFUSED, f"pr_not_verified_or_wrong_branch:{pr_number}"

        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return _PR_LINK_REFUSED, f"obligation_unreadable:{exc}"

        if record.get("status") != STATUS_PENDING:
            return _PR_LINK_REFUSED, f"obligation_not_pending:{record.get('status')}"
        if record.get("pr_number") is not None:
            return _PR_LINK_REFUSED, "obligation_already_linked"

        if dry_run:
            logger.info(
                "report_to_receipt_converter: [dry-run] would link obligation "
                "dispatch=%s pr_number=%d branch=%s — no write",
                dispatch_id, pr_number, expected_branch,
            )
            return _PR_LINK_LINKED, None

        update_obligation(path, pr_number=pr_number, branch=expected_branch)
        return _PR_LINK_LINKED, None
    except Exception as exc:  # noqa: BLE001 — best-effort, mirrors register_obligation
        logger.warning(
            "report_to_receipt_converter: obligation pr_link failed dispatch=%s pr_ref=%s: %s",
            dispatch_id, pr_ref, exc,
        )
        return _PR_LINK_REFUSED, f"exception:{type(exc).__name__}"


def build_receipt_from_report(
    report_path: Path, text: str, *, state_dir: Optional[Path] = None,
    dry_run: bool = False,
) -> Optional[Dict[str, Any]]:
    """Build a governed receipt dict from report content (see
    :func:`_build_receipt_from_report_core` for the full return-shape
    contract) and, best-effort, complete the OI-1599 obligation PR-link.

    Every receipt this returns (regardless of event_type — task_complete,
    task_failed, or report_contract_invalid all count, since a PR can exist
    independent of whether the report itself passed every check) carries a
    ``pr_link`` field: ``"linked"``, ``"unreported"``, or ``"refused"`` (see
    :func:`_resolve_pr_link`). ``None`` results (no dispatch_id resolvable at
    all) pass through untouched — there is nothing to link.
    ``dry_run=True`` is threaded into the core builder (dead-letter move
    suppressed) and into ``_resolve_pr_link`` (obligation write suppressed)
    so the function honours the scan-level dry-run contract "nothing on disk
    changes" end to end (OI-1744).

    ADR-045 (K-8b): a ``v3`` dispatch returns one ``report_ingested`` instead of
    a ``task_complete``; a legacy receipt passes through untouched. When the line
    cannot be established this RAISES ``report_lifecycle_mode.ReportPathRefused``
    (dispatch id + named reason) instead of returning a receipt: the caller must
    book nothing and keep the report retryable.
    """
    receipt = _build_receipt_from_report_core(report_path, text, state_dir=state_dir, dry_run=dry_run)
    if receipt is None:
        return receipt

    fm = parse_frontmatter(text)
    body = _extract_body_fields(text)
    merged: Dict[str, Any] = {**body, **fm}
    receipt = _lifecycle_report_line(receipt, text, state_dir=state_dir, report_path=report_path)
    pr_link, pr_link_reason = _resolve_pr_link(
        receipt.get("dispatch_id"), merged, state_dir, dry_run=dry_run,
    )
    receipt["pr_link"] = pr_link
    if pr_link_reason:
        receipt["pr_link_reason"] = pr_link_reason
    receipt.update(_report_cost_fields(text))
    return receipt


def _report_cost_fields(text: str) -> Dict[str, Any]:
    """The report's own ``cost_usd`` / ``cost_source``, copied unchanged to its receipt.

    A priced report hands over its number and source. An unknown price arrives
    as ``cost_usd: null`` next to its ``unavailable:`` source (ADR-040) and stays
    exactly that, never 0.0. Whether that pair is valid is decided once, by the
    schema in ``_run_fail_closed_checks``; this only carries what the report says.

    Read through the YAML parser of ``unified_report_schema``: the line parser
    above keeps every value as a string, so a null would arrive as ``"null"``.
    A value that is neither null nor a number is left off, so an aggregator never
    meets a string where a cost belongs. A report without ``cost_usd`` adds nothing.
    """
    try:
        from unified_report_schema import parse_frontmatter as parse_yaml_frontmatter
        fm = parse_yaml_frontmatter(text)
    except (ImportError, ValueError, RecursionError):
        return {}
    if "cost_usd" not in fm:
        return {}
    cost_usd = fm["cost_usd"]
    if isinstance(cost_usd, bool) or not (cost_usd is None or isinstance(cost_usd, (int, float))):
        return {}
    fields: Dict[str, Any] = {"cost_usd": cost_usd}
    cost_source = fm.get("cost_source")
    if isinstance(cost_source, str) and cost_source:
        fields["cost_source"] = cost_source
    return fields


# ---------------------------------------------------------------------------
# Single-report converter
# ---------------------------------------------------------------------------

# Outcome tags returned by _convert_one_detailed(), consumed by
# scan_and_convert() for per-scan counting (OI-998):
#   "appended"  — new receipt written.
#   "duplicate" — idempotent re-send, no new receipt.
#   "rejected"  — fail-closed refusal of the report's bytes: the model check in
#                 append_receipt_payload (MODEL_REFUSAL_CODES below), or a permanent
#                 ReportPathRefused code the refusal history carried unbroken for a day (OI-2542).
#                 A WARNING is logged here with dispatch_id + reason so the
#                 refusal is loud, not silent. The report is quarantined into
#                 receipt_deadletter/ (reason code = the refusal's own code)
#                 when the state dir is known, so no later scan retries it.
#   "malformed" — file unreadable, or no dispatch_id resolvable at all.
#   "error"     — anything else: a crash while parsing/building the receipt,
#                 or an append failure other than the fail-closed rejection.
#   "skipped_non_dispatch" — OI-1120: report classified as a known non-dispatch
#                 producer (HEADLESS gate report, panel output, worktree-release
#                 output) — never a receipt candidate, never dead-lettered.
#   "would_append" — OI-1383/OI-1382 (--dry-run): the receipt built cleanly,
#                 passed the SAME append-time fail-closed validation a real
#                 run applies (OI-1744: _validate_receipt runs under dry-run
#                 too — a receipt that would be REJECTED on a real run counts
#                 as "rejected", never as "would_append"), and would have
#                 been appended, but dry_run=True suppressed the actual
#                 append_receipt_payload() call — nothing was written and no
#                 watermark entry was made.

# The AppendReceiptError codes _validate_model_present raises
# (append_receipt_internals/validation.py): ``missing_model`` (no model, or a
# sentinel such as "unknown") and ``invalid_model_shape`` (a value that is not
# a model name: spaces, backticks, too long). Both are a verdict on the
# report's bytes, so both take the "rejected" outcome: counted as rejected,
# named in the rejection history, quarantined on the first refusal. This is the
# ONE place that decides which APPEND-VALIDATION codes take that path (lifecycle codes:
# PERMANENT_LIFECYCLE_REFUSALS in _lifecycle_refusal_outcome); the rest stay "error" and
# are retried. A test pins this set to what the validator raises.
MODEL_REFUSAL_CODES = frozenset({"missing_model", "invalid_model_shape"})

# The ReportPathRefused codes no later read of the append-only ledger can undo (OI-2542): a
# start line precedes its attempt's report and one end line per attempt is final. Only these are
# dead-lettered, once the refusal itself has lasted LIFECYCLE_REFUSAL_DEADLETTER_SECONDS.
PERMANENT_LIFECYCLE_REFUSALS = frozenset({"attempt_unknown", "attempt_ambiguous", "project_ambiguous",
                                          "missing_dispatch_id"})
# One exception: project_mismatch against a tenant the report's own text names ends like the above.
# Never dead-lettered: a readable ledger, a decidable mode or a later dispatch_finished for the
# same key resolves each; project_mismatch/project_unknown also hinge on resolve_project_id() (the
# env fallback in _resolve_tenant), so a misconfigured tenant must never move a report.
TRANSIENT_LIFECYCLE_REFUSALS = frozenset({"ledger_unreadable", "lifecycle_mode_undecidable",
                                          "end_outcome_id_missing", "project_mismatch",
                                          "project_unknown"})
LIFECYCLE_REFUSAL_DEADLETTER_SECONDS = 24 * 3600


def _sync_report_open_items(receipt: Dict[str, Any], text: str) -> None:
    """Best-effort: push *text*'s ``## Open Items`` entries into the ledger.

    OI-1289: runs at the point a report already has (or is confirmed to
    already have) a governed receipt — the hook point the dispatch calls
    for, not a second report scanner. Never raises: a sync failure must
    never turn a successful receipt append into a failed one.
    """
    dispatch_id = receipt.get("dispatch_id")
    if not dispatch_id:
        return
    try:
        from open_items_from_report import sync_open_items_from_report
        registered = sync_open_items_from_report(
            text,
            dispatch_id=str(dispatch_id),
            report_path=str(receipt.get("report_path") or ""),
        )
        if registered:
            logger.info(
                "report_to_receipt_converter: synced %d open item(s) from dispatch=%s",
                len(registered), dispatch_id,
            )
    except Exception as exc:
        logger.warning(
            "report_to_receipt_converter: open-items sync failed dispatch=%s: %s",
            dispatch_id, exc,
        )


def _report_project_id(report_path: Path, receipts_file: Optional[str], dry_run: bool) -> str:
    """Resolve against the destination; name/count a refusal and keep it retryable."""
    from append_receipt import _resolve_receipts_file
    target = _resolve_receipts_file(receipts_file)
    try:
        return resolve_stamp_project_id(db_path=target)
    except TenantUnresolved:
        if dry_run:
            logger.error("project_id_unresolved: report=%s", report_path)
        else:
            record_project_id_refusal("receipt_processor", target.parent,
                                      "project_id_unresolved", report=str(report_path))
        raise


def _convert_one_detailed(
    report_path: Path,
    *,
    receipts_file: Optional[str] = None,
    cache_window_seconds: int = 300,
    dry_run: bool = False,
    rejected_detail_sink: Optional[List[Dict[str, Any]]] = None,
    error_reason_sink: Optional[List[str]] = None,
) -> Tuple[Optional[Any], str]:  # (Optional[AppendResult], outcome_tag)
    """Convert one report file to a governed receipt; classify the outcome.

    Never raises — every failure mode (unreadable file, unparseable body,
    fail-closed model rejection, append failure) is caught here and turned
    into a (None, outcome_tag) result so a single poisoned report can never
    propagate an exception into a caller's batch loop.

    ``dry_run=True`` (OI-1383/OI-1382): builds the receipt exactly as normal
    (including the pre-existing-receipt duplicate guard below, which only
    reads the ledger) but never calls ``append_receipt_payload`` — nothing is
    written. Returns ``(receipt_dict, "would_append")`` instead of
    ``(AppendResult, "appended")`` so the caller can report intent without a
    write having happened.
    """
    # OI-1120: classify BEFORE any receipt-building work. A known non-dispatch
    # report (HEADLESS gate output, panel output, worktree-release output) is
    # never a receipt candidate — it must not reach the register cross-check
    # in build_receipt_from_report() and must not be dead-lettered.
    skip_reason = _classify_non_dispatch_report(report_path)
    if skip_reason is not None:
        logger.info(
            "report_to_receipt_converter: skipping non-dispatch report %s (reason=%s)",
            report_path.name, skip_reason,
        )
        return None, "skipped_non_dispatch"

    # Import through append_receipt.py (scripts/ root) so the facade is
    # registered before append_receipt_payload() is called.
    sys.path.insert(0, str(_SCRIPTS_DIR))
    sys.path.insert(0, str(_LIB_DIR))
    try:
        import append_receipt  # registers facade as side effect
    except Exception as exc:
        logger.warning("report_to_receipt_converter: cannot import append_receipt: %s", exc)
        return _error_outcome(error_reason_sink, f"append_receipt import failed: {type(exc).__name__}")

    try:
        text = report_path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("report_to_receipt_converter: cannot read %s: %s", report_path.name, exc)
        return None, "malformed"

    # The store the line is appended to (K-8b rule 2); a None state_dir is never "legacy".
    state_dir_for_route = Path(receipts_file).parent if receipts_file else None
    try:
        project_id = _report_project_id(report_path, receipts_file, dry_run)
        receipt = build_receipt_from_report(
            report_path, text, state_dir=state_dir_for_route, dry_run=dry_run,
        )
    except TenantUnresolved:
        return _error_outcome(error_reason_sink, "project_id_unresolved")
    except report_lifecycle_mode.ReportPathRefused as exc:
        # Named refusal (K-8b rule 4): book nothing — or dead-letter when permanent
        # and aged (OI-2542). Caught BEFORE the generic handler: never a crash.
        return _lifecycle_refusal_result(exc, report_path, state_dir_for_route, dry_run, rejected_detail_sink, error_reason_sink)
    except Exception as exc:
        # build_receipt_from_report() is documented "never raises" but a
        # single poisoned report must never be trusted to honor that on its
        # own (OI-997): one crashed report must not end the batch.
        logger.error(
            "report_to_receipt_converter: build_receipt_from_report crashed for %s: %s: %s",
            report_path.name, type(exc).__name__, exc,
        )
        return _error_outcome(error_reason_sink, f"build_receipt_from_report crashed: {type(exc).__name__}")
    if receipt is None:
        return None, "malformed"
    receipt["project_id"] = project_id

    _guard_matched = _completion_already_booked(receipt, receipts_file)

    # The sync call sits outside the OSError-scoped try of
    # _completion_already_booked and outside
    # any handler that reads a specific exception attribute (see the
    # append_receipt_payload try/except below): a sync-branch failure of
    # ANY shape must never be mistaken for — or swallowed alongside — an
    # NDJSON-read or booking failure. _sync_report_open_items() never raises
    # on its own (it self-guards and logs), so this call is a plain
    # statement, not a try body.
    if _guard_matched:
        if not dry_run:
            _sync_report_open_items(receipt, text)
        return append_receipt.AppendResult(
            status="duplicate",
            receipts_file=Path(receipts_file),
            idempotency_key=receipt["dispatch_id"],
        ), "duplicate"

    if dry_run:
        return _dry_run_outcome(
            receipt, report_path, append_receipt.AppendReceiptError,
            rejected_detail_sink, error_reason_sink,
        )

    # The booking call and its AppendReceiptError/.code handling are scoped
    # to this try alone. The open-items sync runs strictly AFTER this block
    # returns a result, never inside it — a sync-branch failure (of any
    # shape, with or without a .code attribute) must never be caught by a
    # handler that assumes every exception here is an AppendReceiptError.
    try:
        result = append_receipt.append_receipt_payload(
            receipt,
            receipts_file=receipts_file,
            cache_window_seconds=cache_window_seconds,
            # skip_enrichment covers the quality advisory hooks and the
            # provenance/session/cqs enrichment. The confidence update is an
            # outcome hook and runs regardless: a converter receipt is the
            # only outcome record a dispatch gets when the lane wrote none.
            skip_enrichment=True,
        )
    except append_receipt.AppendReceiptError as exc:
        if exc.code in MODEL_REFUSAL_CODES:
            # receipt_conversion_rejection_beacon.parse_rejections keys on the
            # exact "REJECTED (fail-closed) dispatch=... file=... reason=..."
            # shape of this line: every model refusal logs it, whatever its code.
            logger.warning(
                "report_to_receipt_converter: REJECTED (fail-closed) dispatch=%s file=%s reason=%s",
                receipt.get("dispatch_id"), report_path.name, exc.message,
            )
            _note_rejected_detail(rejected_detail_sink, receipt, report_path, exc.message)
            # A model refusal (no model, or a value that is not a model name)
            # is a verdict on the report's bytes: no later scan can turn it
            # into a receipt, so keeping the file in the scanned directory
            # only re-fails the beacon on every scan and buries the next new
            # refusal under an alarm that is already on.
            # Quarantine, not deletion: the report stays readable in
            # receipt_deadletter/ and an operator can put it back once the
            # model has been fixed (new bytes, new hash, so the watermark entry
            # _deadletter_report leaves does not shadow it). The INDEX line
            # carries the refusal's own code. Only when the state dir is
            # known, the same guard as the unknown_dispatch quarantine; a
            # caller without receipts_file leaves the report for the next
            # directory scan to quarantine.
            if state_dir_for_route is not None:
                _deadletter_report(report_path, exc.code, state_dir_for_route)
            return None, "rejected"
        logger.warning(
            "report_to_receipt_converter: append failed for %s: %s",
            report_path.name, exc,
        )
        return _error_outcome(error_reason_sink, f"append failed: {exc.code}")
    except Exception as exc:
        logger.warning(
            "report_to_receipt_converter: append failed for %s: %s",
            report_path.name, exc,
        )
        return _error_outcome(error_reason_sink, f"append failed: {type(exc).__name__}")

    return _booked_outcome(result, receipt, text, report_path, error_reason_sink)


def _completion_already_booked(receipt: Dict[str, Any], receipts_file: Optional[str]) -> bool:
    """True when *receipts_file* already holds the completion line *receipt* would book."""
    # OI-1017/OI-1048 guard: when the envelope hot-path already wrote a
    # receipt for this dispatch (binding body-contract enforcement landed
    # before the converter's periodic sweep), skip the append to avoid
    # redundant work.  The idempotency cache in append_receipt_payload would
    # catch the duplicate anyway, but this short-circuit saves reading/
    # parsing/hashing the mapper file and keeps the ScanStats.duplicate_count
    # honest (the converter didn't build this receipt — the hot-path did).
    #
    # The guard must fire ONLY on an existing COMPLETION record for this
    # dispatch, never on any line that merely carries the dispatch_id.
    # review_gate/state_mutation/sub_dispatch/... rows (dispatch_identity.
    # RECEIPT_KINDS — the closed set every emitter's receipt_kind is
    # validated against) reference the dispatch_id without ever recording
    # that the dispatch itself finished; matching on dispatch_id alone made
    # the guard refuse to book a real completion the moment ANY such row
    # existed, even when no completion row had ever been written. Every
    # emitter that DOES record the dispatch's own completion — the worker's
    # Completion Protocol, dispatch_govern.ensure_receipt's synthesized
    # fallback, phantom_guard, pr_enforcement, envelope_govern,
    # provider_dispatch, and this converter's own build_receipt_from_report
    # (receipt["receipt_kind"] set above) — stamps the same receipt_kind
    # this converter just built, so comparing against that field scopes the
    # guard to the record kind it actually needs to detect.
    #
    # Once scoped to a real completion row, the guard fires for ANY status
    # on that row (not only contract_invalid): the hot-path's
    # emit_dispatch_receipt writes richer data (token_usage, cost_usd,
    # session_id) than the converter can reconstruct from the report, so the
    # hot-path's receipt should always win. Checking only for
    # contract_invalid would miss cases where the converter's fail-closed
    # checks produce a different status (e.g. failure when the hot-path
    # wrote contract_invalid).
    _guard_did = receipt.get("dispatch_id")
    _guard_kind = receipt.get("receipt_kind")
    _guard_matched = False
    if _guard_did and _guard_kind and receipts_file and Path(receipts_file).exists():
        try:
            _text = Path(receipts_file).read_text(encoding="utf-8", errors="replace")
            # Parse NDJSON lines: compare the parsed dispatch_id field
            # instead of substring-matching against a specific JSON
            # serialisation (which differs between compact and
            # pretty-printed formats — OI-1110 needle-fix).
            for _line in _text.splitlines():
                _line = _line.strip()
                if not _line:
                    continue
                try:
                    _rec = json.loads(_line)
                except json.JSONDecodeError:
                    continue
                if _same_booking(_rec, receipt):
                    logger.info(
                        "report_to_receipt_converter: skipping dispatch=%s — "
                        "completion receipt already exists (hot-path wrote first)",
                        _guard_did,
                    )
                    _guard_matched = True
                    break
        except OSError:
            pass  # can't read NDJSON — fall through to normal append (idempotency will catch it)
    return _guard_matched


def _dry_run_outcome(
    receipt: Dict[str, Any], report_path: Path, AppendReceiptError: Any,
    rejected_detail_sink: Optional[List[Dict[str, Any]]],
    error_reason_sink: Optional[List[str]],
) -> Tuple[Optional[Any], str]:
    """The dry-run outcome of a built receipt: the append-time validation, no write."""
    # OI-1744: a dry run must measure what a real scan would WRITE — and
    # a report whose receipt fails the append-time fail-closed validation
    # (append_receipt_internals/validation.py::_validate_receipt →
    # _validate_model_present et al.) writes NOTHING on a real run.
    # Before this check, dry-run reported every buildable receipt as
    # "would_append", counting would-be REJECTED reports as future
    # bookings (measured on the vnx-dev backlog 2026-09-20: reports still
    # missing a real model — the 14 F1-3 could not restore — counted as
    # "would book"). Run the same PURE validation append_receipt_payload()
    # runs and mirror the real path's outcome mapping exactly
    # (missing_model -> "rejected", any other AppendReceiptError ->
    # "error"), so a dry-run count is a faithful preview, not an
    # overestimate. _validate_receipt writes nothing — it only raises.
    # (Model refusals are the codes in MODEL_REFUSAL_CODES.)
    try:
        from append_receipt_internals.validation import (  # noqa: PLC0415
            _validate_receipt,
        )
        _validate_receipt(receipt)
    except AppendReceiptError as exc:
        if exc.code in MODEL_REFUSAL_CODES:
            logger.warning(
                "report_to_receipt_converter: [dry-run] REJECTED (fail-closed) "
                "dispatch=%s file=%s reason=%s",
                receipt.get("dispatch_id"), report_path.name, exc.message,
            )
            _note_rejected_detail(rejected_detail_sink, receipt, report_path, exc.message)
            return None, "rejected"
        logger.warning(
            "report_to_receipt_converter: [dry-run] append validation failed "
            "for %s: %s",
            report_path.name, exc,
        )
        return _error_outcome(error_reason_sink, f"dry-run append validation failed: {exc.code}")
    except Exception as exc:
        logger.warning(
            "report_to_receipt_converter: [dry-run] append validation crashed "
            "for %s: %s: %s",
            report_path.name, type(exc).__name__, exc,
        )
        return _error_outcome(error_reason_sink, f"dry-run append validation crashed: {type(exc).__name__}")
    logger.info(
        "report_to_receipt_converter: [dry-run] would book dispatch=%s "
        "event_type=%s status=%s file=%s",
        receipt.get("dispatch_id"), receipt.get("event_type"),
        receipt.get("status"), report_path.name,
    )
    return receipt, "would_append"


def _booked_outcome(
    result: Any, receipt: Dict[str, Any], text: str, report_path: Path,
    error_reason_sink: Optional[List[str]],
) -> Tuple[Optional[Any], str]:
    """The outcome of a real append that returned; open items sync only on a booked row."""
    # append_receipt_payload's documented contract (payload.py's own OI-948
    # guard, and its mirror in scripts/append_receipt.py main()) is: return an
    # AppendResult or raise AppendReceiptError — never return None. Every real
    # branch of _write_receipt_under_lock honors that (confirmed by reading
    # idempotency.py:191-281: each path returns AppendResult or raises).
    # A None here is therefore not a legitimate "nothing was booked" outcome —
    # it means whatever object is bound to append_receipt_payload at call time
    # violated that contract (reproduced: pytest test-order pollution from
    # test_heartbeat_subprocess_cleanup.py's `sys.modules["append_receipt"]`
    # mutation can silently replace this symbol for the rest of the suite).
    # Fail loud instead of letting it crash one line down as an opaque
    # AttributeError, and never sync open items against a row that was never
    # booked.
    if result is None:
        logger.error(
            "report_to_receipt_converter: append_receipt_payload returned no "
            "result (contract violation — expected AppendResult) dispatch=%s file=%s",
            receipt.get("dispatch_id"), report_path.name,
        )
        return _error_outcome(error_reason_sink, "append_receipt_payload returned no result")

    if result.status in ("appended", "duplicate"):
        _sync_report_open_items(receipt, text)
    return result, result.status


def _note_rejected_detail(
    sink: Optional[List[Dict[str, Any]]], receipt: Dict[str, Any],
    report_path: Path, reason: str,
) -> None:
    """Name one model refusal in *sink*: dispatch, file, reason and the time of the refusal."""
    if sink is not None:
        sink.append({
            "dispatch_id": str(receipt.get("dispatch_id") or ""),
            "file": report_path.name,
            "reason": reason,
            "rejected_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })


def convert_report_to_receipt(
    report_path: Path,
    *,
    receipts_file: Optional[str] = None,
    cache_window_seconds: int = 300,
) -> Optional[Any]:  # Optional[AppendResult]
    """Convert one report file to a governed receipt.

    Returns AppendResult (status="appended" | "duplicate") on success,
    or None on unreadable / malformed / rejected / errored input (warning
    or error logged, no crash). Thin wrapper over _convert_one_detailed()
    that preserves this exact return contract for existing callers
    (direct-call tests) —
    scan_and_convert() calls _convert_one_detailed() directly for its richer
    per-outcome counts.
    """
    result, _outcome = _convert_one_detailed(
        report_path,
        receipts_file=receipts_file,
        cache_window_seconds=cache_window_seconds,
    )
    return result


# ---------------------------------------------------------------------------
# Directory scanner
# ---------------------------------------------------------------------------

_HEALTH_COMPONENT = "report_to_receipt_converter"
_HEALTH_EXPECTED_INTERVAL_SECONDS = 3600
# Twice the expected scan interval: a longer silence adds no alarm time (outage or sleeping host).
_REJECTION_CONTINUITY_GAP_SECONDS = 2 * _HEALTH_EXPECTED_INTERVAL_SECONDS
# F1-3: bound on details.rejected history carried on this beacon (below) —
# entries sighted in this scan stay on top of the cap; the rest is cut oldest first,
# so the file never grows without bound across an unattended fleet.
_HEALTH_REJECTED_HISTORY_MAX = 200


_HEALTH_ERRORS_LIST_MAX = 100
_HEALTH_ERRORS_FILENAME = "report_to_receipt_converter.errors.ndjson"


def _lifecycle_refusal_result(exc: "report_lifecycle_mode.ReportPathRefused",
                              report_path: Path, state_dir: Optional[Path], dry_run: bool,
                              rejected_detail_sink: Optional[List[Dict[str, Any]]],
                              error_reason_sink: Optional[List[str]]) -> Tuple[None, str]:
    """The ``(None, outcome)`` of a lifecycle refusal; an ``error`` outcome names its reason in *error_reason_sink*."""
    outcome = _lifecycle_refusal_outcome(exc, report_path, state_dir, dry_run, rejected_detail_sink)
    if outcome == "error":
        return _error_outcome(error_reason_sink, f"lifecycle refusal: {exc.code}")
    return None, outcome


def _error_outcome(sink: Optional[List[str]], reason: str) -> Tuple[None, str]:
    """The ``error`` outcome, with its reason named in *sink* (a path and a reason, never report content)."""
    if sink is not None:
        sink.append(reason)
    return None, "error"


def _note_error(details: List[Dict[str, str]], report_path: Path, base: Optional[Path],
                reasons: List[str], fallback: str) -> None:
    """Name one errored report: its path relative to *base* (else its name) and the reason."""
    try:
        name = str(report_path.relative_to(base)) if base is not None else report_path.name
    except ValueError:
        name = report_path.name
    details.append({"file": name, "reason": reasons[0] if reasons else fallback})


def _write_errors_sidefile(data_root: Path, errors: Tuple[Dict[str, str], ...]) -> None:
    """Rewrite ``health/<component>.errors.ndjson`` with this scan's full error list, atomically."""
    health_dir = data_root / "health"
    target = health_dir / _HEALTH_ERRORS_FILENAME
    try:
        atomic_write_text(target, "".join(json.dumps(e, sort_keys=True) + "\n" for e in errors))
    except OSError as exc:
        logger.warning("report_to_receipt_converter: cannot write %s: %s", _HEALTH_ERRORS_FILENAME, exc)


def _note_unreadable(details: List[Dict[str, str]], report_path: Path, base: Path, exc: OSError) -> int:
    """The error count of a report whose hash failed: 0 when it is gone, else 1 and named."""
    if isinstance(exc, FileNotFoundError):
        return 0
    logger.warning("report_to_receipt_converter: cannot read %s: %s", report_path.name, exc)
    _note_error(details, report_path, base, [f"cannot read: {type(exc).__name__}"], "")
    return 1


def _booked_before(report_path: Path, file_hash: str, read: List[str], *watermarks: set) -> bool:
    """True when a watermark holds *file_hash*; a booked report counts as *read* by this run."""
    booked = any(file_hash in watermark for watermark in watermarks)
    if booked:
        read.append(report_path.name)
    return booked


def _convert_noting_errors(report_path: Path, base: Optional[Path], error_details: List[Dict[str, str]],
                           stuck: List[str], read: List[str], **kwargs: Any) -> Tuple[Optional[Any], str]:
    """``_convert_one_detailed`` that names every errored report in *error_details*.

    *stuck* collects the malformed reports left in place (see ``retried_malformed_count``),
    *read* the names of the reports that were judged and not refused.

    An unhandled exception is named and re-raised for the caller's own handler. An
    outcome tag the callers do not book as appended/duplicate/skipped/rejected/malformed
    (``would_append`` only counts as booked under ``dry_run``) is an error: named with
    the reason ``_convert_one_detailed`` gave, else ``outcome: <tag>``.
    """
    reasons: List[str] = []
    try:
        result, outcome = _convert_one_detailed(report_path, error_reason_sink=reasons, **kwargs)
    except Exception as exc:
        _note_error(error_details, report_path, base, [f"unhandled exception: {type(exc).__name__}"], "")
        raise
    booked = {"appended", "duplicate", "skipped_non_dispatch", "rejected", "malformed"}
    if kwargs.get("dry_run"):
        booked.add("would_append")
    if outcome not in booked:
        _note_error(error_details, report_path, base, reasons, f"outcome: {outcome}")
    if outcome == "malformed" and report_path.is_file():
        stuck.append(report_path.name)
    if outcome in ("appended", "duplicate", "skipped_non_dispatch"):
        read.append(report_path.name)
    return result, outcome


@dataclass(frozen=True)
class ScanStats:
    """Per-scan outcome counts, returned by scan_and_convert() (OI-998).

    A scan that only tracked ``new_count`` could not distinguish "nothing to
    do" from "reports piled up and every single one was rejected" — both
    read as 0. The separate counters make that distinction visible to any
    caller, and scan_and_convert() also surfaces them via a HealthBeacon
    (see _write_scan_heartbeat) so "zero receipts" stops reading as healthy
    when reports were actually scanned and refused.
    """

    new_count: int = 0
    duplicate_count: int = 0
    rejected_count: int = 0
    malformed_count: int = 0
    error_count: int = 0
    # OI-1120: reports classified as known non-dispatch producer output
    # (HEADLESS gate, panel, worktree-release) — deliberately excluded from
    # attempted_count below. A scan cycle can legitimately see ONLY
    # non-dispatch reports (the headless/ directory is scanned every cycle),
    # and that must read as healthy, not as "attempted with zero success".
    skipped_non_dispatch_count: int = 0
    # OI-1383/OI-1382 (--dry-run): reports that WOULD have produced a new
    # receipt, counted separately from new_count because nothing was actually
    # written. Deliberately excluded from attempted_count for the same reason
    # skipped_non_dispatch_count is — a dry-run scan is never "attempted with
    # zero success", and _write_scan_heartbeat is skipped entirely for a
    # dry-run so this count never influences health status either way.
    would_append_count: int = 0
    # F1-3: per-rejection detail ({dispatch_id, file, reason, rejected_at})
    # for THIS scan's fail-closed refusals (MODEL_REFUSAL_CODES and lifecycle) — see _write_scan_heartbeat,
    # which merges this into the beacon's accumulated details.rejected
    # history. A tuple (not a list) so the frozen dataclass never exposes a
    # mutable default shared across instances.
    rejected: Tuple[Dict[str, Any], ...] = ()
    # One {"file", "reason"} per errored report of THIS scan (path relative to
    # the reports dir, no report content); see _write_scan_heartbeat.
    errors: Tuple[Dict[str, str], ...] = ()
    # Of malformed_count: reports still in the scanned directory, so without a
    # receipt and retried every scan (a dead-lettered one is gone and recorded).
    retried_malformed_count: int = 0
    # File names of the reports this scan read and did not refuse, or found booked.
    read: Tuple[str, ...] = ()

    @property
    def attempted_count(self) -> int:
        return (
            self.new_count
            + self.duplicate_count
            + self.rejected_count
            + self.malformed_count
            + self.error_count
        )


def _load_prior_rejected_history(state_dir: Path) -> List[Dict[str, Any]]:
    """Load this beacon's OWN accumulated ``details.rejected`` history.

    ``HealthBeacon.heartbeat()`` atomically REPLACES the whole payload on
    every call (tmp + os.replace) — it has no append mode. Without reading
    the prior history back first, each scan's heartbeat would overwrite the
    previous scan's rejection list instead of accumulating it, and a
    dispatch rejected once and never retried again (e.g. its report gets
    fixed by hand) would silently drop out of view on the very next scan.

    Best-effort: a missing, unreadable, or malformed health file yields an
    empty history rather than raising — a corrupt beacon must never block a
    scan from completing. The reader itself lives in
    receipt_conversion_rejection_beacon, which reads this same history to
    judge its own status.
    """
    return load_rejected_history(state_dir, _HEALTH_COMPONENT)


def _merge_rejected_history(prior: List[Dict[str, Any]],
                            fresh: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One entry per ``(dispatch_id, file, reason)``, oldest first (OI-2542 r3).

    Appended raw, ONE young refusal filled the 200-entry history in ~100 min and
    evicted every model rejection: dedupe BEFORE the cap. ``rejected_at`` = newest
    sighting; ``first_rejected_at`` = run start (informative); ``alarm_seconds`` = observed alarm.
    """
    merged: Dict[tuple, Dict[str, Any]] = {}
    for entry in [*prior, *fresh]:
        key = (entry.get("dispatch_id"), entry.get("file"), entry.get("reason"))
        held = merged.get(key, {**entry, "first_rejected_at": entry.get("rejected_at")})
        newest = max((held, entry), key=lambda held_or_new: held_or_new.get("rejected_at") or "")
        last = _rejected_at_epoch(held.get("rejected_at"))
        now = _rejected_at_epoch(entry.get("rejected_at"))
        alarm = alarm_after_sighting(held, now, _REJECTION_CONTINUITY_GAP_SECONDS)
        if last is not None and now is not None and now - last > _REJECTION_CONTINUITY_GAP_SECONDS:
            held = {**held, "first_rejected_at": entry.get("rejected_at")}
        first = min(held["first_rejected_at"],
                    entry.get("first_rejected_at") or entry.get("rejected_at"),
                    key=lambda stamp: stamp or "")
        merged[key] = {**newest, "first_rejected_at": first, "alarm_seconds": alarm}
        if "retried" in entry:  # the later sighting decides, also within one second
            merged[key]["retried"] = entry["retried"]
            merged[key]["resolved"] = entry.get("resolved", False)  # a new sighting reopens
    return sorted(merged.values(), key=lambda entry: entry.get("rejected_at") or "")


def _resolve_proven(entries: List[Dict[str, Any]], read: set) -> None:
    """Mark a retried refusal ``resolved`` when this run read its report; *entries* are unsighted."""
    for entry in entries:
        if entry.get("retried") is True and entry.get("file") in read:
            entry["resolved"] = True


def _scan_status(stats: ScanStats, recent_rejected: List[Dict[str, Any]]) -> str:
    """``fail`` or ``ok``; the cases are listed on ``_write_scan_heartbeat``."""
    nothing_landed = stats.attempted_count > 0 and stats.new_count == 0 and stats.duplicate_count == 0
    unbooked = stats.error_count > 0 or stats.retried_malformed_count > 0
    return "fail" if nothing_landed or unbooked or recent_rejected else "ok"


def _write_scan_heartbeat(state_dir: Path, stats: ScanStats) -> None:
    """Surface this scan's counts via the existing HealthBeacon channel.

    Writes <state_dir.parent>/health/report_to_receipt_converter.json — the
    same mechanism producer_freshness_monitor.py, ledger_health.py, and
    cleanup_worker_exit.py all use for their own heartbeats
    (scripts/lib/health_beacon.py), auto-discovered by
    health_beacon.all_beacons() / beacon_summary() (consumed by
    scripts/health_check.py, vnx_cli subsystems).
    Reusing this channel means no new monitoring surface is invented (OI-998).

    ``state_dir`` here is $VNX_STATE_DIR (<data_root>/state — it holds
    t0_receipts.ndjson), NOT the data root HealthBeacon expects (D3a gap 3:
    this was the one writer in the fleet that passed state_dir straight
    through instead of its parent, landing its beacon at
    <data_root>/state/health/ where nothing reads it — every reader that
    resolves ``data_dir = state_dir.parent`` before calling all_beacons(),
    build_t0_state.py's _build_system_health chief among them, only looks
    at <data_root>/health/. cleanup_worker_exit.py's own call site already
    does the ``.parent`` correctly; this one didn't).

    status="fail" when any of these holds. (1) Reports were scanned this cycle
    (attempted_count > 0) but NONE resulted in a receipt landing (OI-998).
    (2) The rejection history holds a refusal younger than
    REJECTION_ALARM_WINDOW_SECONDS: a refused report is quarantined on the
    spot, so without this the alarm would clear one scan later. A refusal that
    is retried is closed early only by a run that read its report and did not refuse it for that reason. (3) A report
    errored (error_count > 0): it has no receipt, whatever landed beside it.
    (4) A malformed report stayed in the scanned directory
    (retried_malformed_count > 0). Cases 3 and 4 follow the current scan,
    which retries those reports; case 2 outlives a clean scan. Otherwise "ok".
    Best-effort: heartbeat write failures never raise into the caller.
    """
    try:
        from health_beacon import HealthBeacon  # noqa: PLC0415
    except Exception as exc:
        logger.warning("report_to_receipt_converter: cannot import health_beacon: %s", exc)
        return

    # F1-3: rejected_count alone (below) is an anonymous number — a fleet
    # operator sees "27 rejected" with no way to find out which reports or
    # why without re-running the scan by hand. Accumulate per-rejection
    # detail across scans (bounded, oldest evicted) so the identity of every
    # rejection survives on this beacon, not just its count. One entry per key.
    rejected_history = _merge_rejected_history(_load_prior_rejected_history(state_dir), stats.rejected)
    # Never evict what this scan just saw: it would return with a fresh
    # first_rejected_at and never reach its day. The cap bounds the rest only.
    sighted = {(e.get("dispatch_id"), e.get("file"), e.get("reason")) for e in stats.rejected}
    kept = [e for e in rejected_history
            if (e.get("dispatch_id"), e.get("file"), e.get("reason")) in sighted]
    rest = [e for e in rejected_history
            if (e.get("dispatch_id"), e.get("file"), e.get("reason")) not in sighted]
    _resolve_proven(rest, {*stats.read, *(e.get("file") for e in stats.rejected)})
    rejected_history = kept + rest[-_HEALTH_REJECTED_HISTORY_MAX:]

    recent_rejected = recent_rejections(rejected_history)
    _write_errors_sidefile(state_dir.parent, stats.errors)
    beacon = HealthBeacon(
        state_dir.parent, _HEALTH_COMPONENT, expected_interval_seconds=_HEALTH_EXPECTED_INTERVAL_SECONDS,
    )
    beacon.heartbeat(  # best-effort: swallows OSError internally
        status=_scan_status(stats, recent_rejected),
        details={
            "new_count": stats.new_count,
            "duplicate_count": stats.duplicate_count,
            "rejected_count": stats.rejected_count,
            "malformed_count": stats.malformed_count,
            "error_count": stats.error_count,
            "retried_malformed_count": stats.retried_malformed_count,
            "errors": list(stats.errors[:_HEALTH_ERRORS_LIST_MAX]),
            "errors_omitted": max(0, len(stats.errors) - _HEALTH_ERRORS_LIST_MAX),
            "skipped_non_dispatch_count": stats.skipped_non_dispatch_count,
            "recent_rejected_count": len(recent_rejected),
            "rejection_alarm_window_seconds": REJECTION_ALARM_WINDOW_SECONDS,
            "rejected": rejected_history,
        },
    )


def scan_and_convert(
    reports_dirs: List[Path],
    state_dir: Optional[Path] = None,
    *,
    cache_window_seconds: int = 300,
    dry_run: bool = False,
) -> ScanStats:
    """Scan report directories and convert unprocessed reports.

    Deduplication uses both the converter's own watermark file
    (report_to_receipt_processed.txt) AND the Bash receipt processor's
    watermark (processed_receipts.txt) — OI-1102 cross-processor dedup
    so a report processed by either lane is skipped by the other.

    Returns a ScanStats with per-outcome counts (new/duplicate/rejected/
    malformed/error/skipped_non_dispatch) — see ScanStats and
    _convert_one_detailed()'s outcome tags. Newly-appended, duplicate, and
    skipped_non_dispatch reports are marked processed (the classification
    that produced skipped_non_dispatch is permanent — a panel-*.md report
    never becomes a dispatch report on a later scan). A rejected report (no
    real model, or a model value that is not a model name) is moved into
    ``receipt_deadletter/`` by
    ``_convert_one_detailed`` and its hash goes into the Bash watermark, so it
    is not retried; the beacon keeps the refusal visible for
    REJECTION_ALARM_WINDOW_SECONDS (see ``_write_scan_heartbeat``). Malformed
    and errored reports are NOT marked processed, so they are retried on the
    next scan once their cause is fixed.

    ``dry_run=True`` (OI-1383/OI-1382): reports what WOULD be booked without
    writing a receipt or a watermark entry for ANY outcome — including a
    would-be "appended"/"duplicate"/"skipped_non_dispatch" report, which under
    a real run would be marked processed. See ``_convert_one_detailed``'s
    ``"would_append"`` outcome tag. A dry run also leaves ``state_dir`` itself
    untouched: it is not created if it does not already exist.

    A single poisoned report can never abort the scan (OI-997): each
    report's conversion is wrapped in try/except here, in addition to
    _convert_one_detailed()'s own internal guards, so an exception from
    ANY stage of parsing/building/appending is caught, logged once, and the
    scan continues with the next report.
    """
    opened = _open_scan_state(state_dir, dry_run)
    if opened is None:
        return ScanStats()
    state_dir, receipts_file, watermark_path, watermark, bash_watermark_path, bash_watermark = opened

    new_count = 0
    duplicate_count = 0
    rejected_count = 0
    malformed_count = 0
    error_count = 0
    skipped_non_dispatch_count = 0
    would_append_count = 0
    rejected_details, error_details, stuck, read = [], [], [], []

    for reports_dir in reports_dirs:
        reports_dir = Path(reports_dir)
        if not reports_dir.is_dir():
            continue
        for report_path in sorted(reports_dir.glob("*.md")):
            if not report_path.is_file():
                continue
            try:
                file_hash = _compute_sha256(report_path)
            except OSError as exc:
                error_count += _note_unreadable(error_details, report_path, reports_dir, exc)
                continue

            # Skip if already in either watermark (cross-processor dedup: OI-1102).
            if _booked_before(report_path, file_hash, read, watermark, bash_watermark):
                continue

            try:
                result, outcome = _convert_noting_errors(
                    report_path, reports_dir, error_details, stuck, read,
                    receipts_file=receipts_file,
                    cache_window_seconds=cache_window_seconds,
                    dry_run=dry_run,
                    rejected_detail_sink=rejected_details,
                )
            except Exception as exc:
                # Belt-and-suspenders: _convert_one_detailed() already catches
                # its own failure modes, but ANY report must be able to crash
                # here without ending the scan for every report after it —
                # that is the exact 2026-08-03 18:36 incident this closes.
                # One ERROR line per file per scan; NOT marked processed so
                # it is retried once the cause is fixed.
                logger.error(
                    "report_to_receipt_converter: unhandled exception converting %s: %s: %s",
                    report_path.name, type(exc).__name__, exc,
                )
                error_count += 1
                continue

            if dry_run:
                # Codex finding (PR #1635): gate on dry_run itself, not on
                # the outcome tag. _convert_one_detailed()'s own dry-run
                # branch only ever returns "would_append", but the hot-path
                # duplicate guard (checked before that branch) and the
                # non-dispatch classifier (checked before even that) can
                # both hand back "duplicate"/"skipped_non_dispatch" while
                # dry_run=True. Counting here — before the write branch
                # below is ever reached — means NO outcome tag, present or
                # future, can fall through to _mark_processed(): the
                # `continue` makes the write branch structurally
                # unreachable whenever dry_run is True.
                if outcome == "would_append":
                    would_append_count += 1
                elif outcome == "duplicate":
                    duplicate_count += 1
                elif outcome == "skipped_non_dispatch":
                    skipped_non_dispatch_count += 1
                elif outcome == "rejected":
                    rejected_count += 1
                elif outcome == "malformed":
                    malformed_count += 1
                else:  # "error" or any future/unrecognized tag
                    error_count += 1
                continue

            if outcome in ("appended", "duplicate", "skipped_non_dispatch"):
                # Mark as processed in BOTH watermarks — no point re-scanning
                # a report that's already in the system (OI-1102 cross-processor
                # dedup: the Bash processor must also skip it) or that will
                # never become a dispatch report (OI-1120 non-dispatch skip).
                _mark_processed(file_hash, watermark_path)
                watermark.add(file_hash)
                _mark_processed(file_hash, bash_watermark_path)
                bash_watermark.add(file_hash)
                if outcome == "appended":
                    new_count += 1
                    logger.info(
                        "report_to_receipt_converter: receipt emitted dispatch=%s file=%s",
                        result.idempotency_key[:20],
                        report_path.name,
                    )
                elif outcome == "duplicate":
                    duplicate_count += 1
                else:  # "skipped_non_dispatch"
                    skipped_non_dispatch_count += 1
            elif outcome == "rejected":
                rejected_count += 1
            elif outcome == "malformed":
                malformed_count += 1
            else:  # "error"
                error_count += 1
            # malformed / error reports are NOT marked processed: retried on
            # the next scan once the cause is fixed. A rejected report is not
            # marked here either, but it is already out of reports_dir:
            # _convert_one_detailed quarantined it.

    stats = ScanStats(
        new_count=new_count,
        duplicate_count=duplicate_count,
        rejected_count=rejected_count,
        malformed_count=malformed_count,
        error_count=error_count,
        skipped_non_dispatch_count=skipped_non_dispatch_count,
        would_append_count=would_append_count,
        rejected=tuple(rejected_details), errors=tuple(error_details), retried_malformed_count=len(stuck), read=tuple(read),
    )
    # dry_run: no write happened, so no heartbeat about a scan cycle either —
    # a dry-run must leave zero observable state behind.
    if not dry_run:
        _write_scan_heartbeat(state_dir, stats)
    return stats


def _open_scan_state(state_dir: Optional[Path], dry_run: bool):
    """Resolve the state dir and load both watermarks for a scan.

    Returns ``(state_dir, receipts_file, watermark_path, watermark,
    bash_watermark_path, bash_watermark)``, or None after one ERROR line when
    ``state_dir`` cannot be resolved. A dry run never creates ``state_dir``.
    """
    if state_dir is None:
        try:
            state_dir = _resolve_state_dir()
        except Exception as exc:
            logger.error("report_to_receipt_converter: cannot resolve state_dir: %s", exc)
            return None

    if not dry_run:
        state_dir.mkdir(parents=True, exist_ok=True)
    receipts_file = str(state_dir / "t0_receipts.ndjson")
    watermark_path = state_dir / _WATERMARK_FILENAME
    # OI-1102: also load the Bash processor's watermark so a report processed
    # by the Bash lane is skipped here, and vice versa (cross-processor dedup).
    bash_watermark_path = state_dir / _BASH_WATERMARK_FILENAME

    watermark = _load_watermark(watermark_path)
    bash_watermark = _load_watermark(bash_watermark_path)
    return state_dir, receipts_file, watermark_path, watermark, bash_watermark_path, bash_watermark


# ---------------------------------------------------------------------------
# Targeted conversion — specific dispatch_ids, no directory scan
# ---------------------------------------------------------------------------

def convert_dispatch_ids(
    dispatch_ids: "List[str]",
    state_dir: Optional[Path] = None,
    *,
    dry_run: bool = False,
    cache_window_seconds: int = 300,
) -> ScanStats:
    """Convert reports for a SPECIFIC set of dispatch_ids — no directory scan.

    OI-1383/OI-1382 (--dispatch-id): resolves each id directly via
    ``report_path.resolve_report_path()`` (the canonical
    ``$VNX_DATA_DIR/unified_reports/<id>.md`` form plus its two legacy
    filename variants) instead of globbing every ``*.md`` file in
    ``unified_reports/``. Built for booking a dispatch the lane's own
    fallback (or a worker) missed, without letting a full scan loose over the
    entire report inventory.

    ``data_dir`` for the resolver is ``state_dir.parent`` — the same
    convention ``dispatch_govern.GovernSpec`` and the rest of this module use
    (``VNX_STATE_DIR`` defaults to ``VNX_DATA_DIR/state``).

    A dispatch_id with no resolvable report file counts as ``malformed_count``
    (logged at WARNING) rather than being silently dropped.

    ``dry_run=True``: identical semantics to ``scan_and_convert``'s — nothing
    is written, no watermark entry is left, for ANY outcome. See
    ``_convert_one_detailed``'s ``"would_append"`` tag.
    """
    ids = [str(d).strip() for d in dispatch_ids if str(d).strip()]

    opened = _open_scan_state(state_dir, dry_run)
    if opened is None:
        return ScanStats()
    state_dir, receipts_file, watermark_path, watermark, bash_watermark_path, bash_watermark = opened

    from report_path import resolve_report_path  # noqa: PLC0415
    from dispatch_spec import _ID_RE  # noqa: PLC0415 — canonical id-shape guard, same regex dispatch_bridge.py uses to kill path traversal before any path join
    data_dir = state_dir.parent

    new_count = 0
    duplicate_count = 0
    rejected_count = 0
    malformed_count = 0
    error_count = 0
    skipped_non_dispatch_count = 0
    would_append_count = 0
    rejected_details, error_details, stuck, read = [], [], [], []

    for dispatch_id in ids:
        located = _locate_dispatch_report(dispatch_id, data_dir, _ID_RE, resolve_report_path)
        if located is None:
            malformed_count += 1
            continue
        report_path, file_hash = located

        # Same cross-processor dedup as scan_and_convert(): already-processed
        # reports are silently skipped, not counted — in BOTH modes, so a
        # dry-run accurately reflects what a real run would (not) do.
        if _booked_before(report_path, file_hash, read, watermark, bash_watermark):
            continue

        try:
            result, outcome = _convert_noting_errors(
                report_path, None, error_details, stuck, read,
                receipts_file=receipts_file,
                cache_window_seconds=cache_window_seconds,
                dry_run=dry_run,
                rejected_detail_sink=rejected_details,
            )
        except Exception as exc:
            logger.error(
                "report_to_receipt_converter: --dispatch-id %s unhandled exception "
                "converting %s: %s: %s",
                dispatch_id, report_path.name, type(exc).__name__, exc,
            )
            error_count += 1
            continue

        if dry_run:
            # Codex finding (PR #1635): same gate as scan_and_convert() —
            # branch on dry_run itself, before the outcome tag is ever
            # inspected, so the write branch below is structurally
            # unreachable under dry_run regardless of which outcome
            # _convert_one_detailed() hands back (including "duplicate"/
            # "skipped_non_dispatch", both of which can occur even when
            # dry_run=True — see scan_and_convert()'s equivalent comment).
            if outcome == "would_append":
                would_append_count += 1
            elif outcome == "duplicate":
                duplicate_count += 1
            elif outcome == "skipped_non_dispatch":
                skipped_non_dispatch_count += 1
            elif outcome == "rejected":
                rejected_count += 1
            elif outcome == "malformed":
                malformed_count += 1
            else:  # "error" or any future/unrecognized tag
                error_count += 1
            continue

        if outcome in ("appended", "duplicate", "skipped_non_dispatch"):
            _mark_processed(file_hash, watermark_path)
            watermark.add(file_hash)
            _mark_processed(file_hash, bash_watermark_path)
            bash_watermark.add(file_hash)
            if outcome == "appended":
                new_count += 1
                logger.info(
                    "report_to_receipt_converter: --dispatch-id receipt emitted "
                    "dispatch=%s file=%s",
                    result.idempotency_key[:20], report_path.name,
                )
            elif outcome == "duplicate":
                duplicate_count += 1
            else:  # "skipped_non_dispatch"
                skipped_non_dispatch_count += 1
        elif outcome == "rejected":
            rejected_count += 1
        elif outcome == "malformed":
            malformed_count += 1
        else:  # "error"
            error_count += 1

    stats = ScanStats(
        new_count=new_count,
        duplicate_count=duplicate_count,
        rejected_count=rejected_count,
        malformed_count=malformed_count,
        error_count=error_count,
        skipped_non_dispatch_count=skipped_non_dispatch_count,
        would_append_count=would_append_count,
        rejected=tuple(rejected_details), errors=tuple(error_details), retried_malformed_count=len(stuck), read=tuple(read),
    )
    if not dry_run:
        _write_scan_heartbeat(state_dir, stats)
    return stats


def _locate_dispatch_report(dispatch_id: str, data_dir: Path, id_re, resolve_report_path):
    """Resolve and hash one ``--dispatch-id`` report; None (logged) when it cannot."""
    # Codex finding (PR #1635): dispatch_id is caller-supplied CLI input
    # and resolve_report_path() formats it straight into filenames — a
    # value containing "/" or ".." could resolve reads outside
    # unified_reports/. Validate against the same id-shape regex
    # dispatch_bridge.stage_spec_bundle() already validates against
    # before any path join, so there is exactly one definition of "a
    # valid dispatch id" in the codebase. Rejected loudly (WARNING +
    # malformed_count), never silently dropped.
    if not id_re.match(dispatch_id):
        logger.warning(
            "report_to_receipt_converter: --dispatch-id %r rejected — does not "
            "match the dispatch id pattern (dispatch_spec._ID_RE); refusing to "
            "resolve a report path from it",
            dispatch_id,
        )
        return None
    resolved = resolve_report_path(dispatch_id, data_dir=data_dir)
    if resolved is None:
        logger.warning(
            "report_to_receipt_converter: --dispatch-id %s — no report file "
            "found under %s/unified_reports",
            dispatch_id, data_dir,
        )
        return None
    report_path = resolved.path

    try:
        file_hash = _compute_sha256(report_path)
    except OSError as exc:
        logger.warning(
            "report_to_receipt_converter: --dispatch-id %s — cannot hash %s: %s",
            dispatch_id, report_path, exc,
        )
        return None
    return report_path, file_hash


# ---------------------------------------------------------------------------
# State dir resolver
# ---------------------------------------------------------------------------

def _resolve_state_dir() -> Path:
    """Resolve $VNX_STATE_DIR via vnx_paths.ensure_env()."""
    sys.path.insert(0, str(_LIB_DIR))
    from vnx_paths import ensure_env
    paths = ensure_env()
    return Path(paths["VNX_STATE_DIR"])


# ---------------------------------------------------------------------------
# CLI entry point (called from receipt_processor.sh poll loop)
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    """Scan directories and convert frontmatter reports to receipts.

    Usage: report_to_receipt_converter.py [--state-dir DIR] [--dispatch-id ID ...]
                                           [--dry-run] [DIR ...]
    """
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    p = argparse.ArgumentParser(
        description="Generic unified_report -> receipt converter"
    )
    p.add_argument("--state-dir", default=None, help="Override $VNX_STATE_DIR path")
    p.add_argument(
        "--dispatch-id",
        dest="dispatch_ids",
        action="append",
        default=None,
        metavar="ID",
        help=(
            "Process only the report for this dispatch_id (repeatable). "
            "Resolves via report_path.resolve_report_path() directly — no "
            "directory scan. Ignores any positional DIR arguments."
        ),
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Report what would be booked without writing a receipt or a "
            "watermark entry (nothing on disk changes)."
        ),
    )
    p.add_argument("dirs", nargs="*", help="Reports directories to scan")
    args = p.parse_args(argv if argv is not None else sys.argv[1:])

    state_dir = Path(args.state_dir) if args.state_dir else None

    if args.dispatch_ids:
        stats = convert_dispatch_ids(
            args.dispatch_ids, state_dir, dry_run=args.dry_run, cache_window_seconds=300,
        )
    else:
        if args.dirs:
            dirs = [Path(d) for d in args.dirs]
        else:
            try:
                sd = state_dir or _resolve_state_dir()
                from vnx_paths import ensure_env
                paths = ensure_env()
                data_dir = Path(paths.get("VNX_DATA_DIR", ""))
                dirs = [
                    data_dir / "unified_reports",
                    data_dir / "unified_reports" / "headless",
                ]
            except Exception as exc:
                logger.error("report_to_receipt_converter: cannot resolve dirs from env: %s", exc)
                return 1

        stats = scan_and_convert(dirs, state_dir, cache_window_seconds=300, dry_run=args.dry_run)

    if args.dry_run:
        logger.info(
            "report_to_receipt_converter: [dry-run] %d would be booked; nothing written",
            stats.would_append_count,
        )
    if stats.new_count:
        logger.info("report_to_receipt_converter: %d new receipt(s) emitted", stats.new_count)
    if stats.skipped_non_dispatch_count:
        logger.info(
            "report_to_receipt_converter: %d non-dispatch report(s) skipped this scan",
            stats.skipped_non_dispatch_count,
        )
    if stats.rejected_count or stats.malformed_count or stats.error_count:
        logger.warning(
            "report_to_receipt_converter: %d rejected, %d malformed, %d error(s) this scan",
            stats.rejected_count, stats.malformed_count, stats.error_count,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
