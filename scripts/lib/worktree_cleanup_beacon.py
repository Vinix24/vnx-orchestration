"""The ``worktree_cleanup`` health beacon of the nightly worktree sweep."""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

import vnx_paths
from health_beacon import HealthBeacon

COMPONENT = "worktree_cleanup"
INTERVAL_SECONDS = 36 * 3600  # nightly, with slack for a late run


def _keep_reason(entry: Mapping[str, Any]) -> str:
    if entry["safe_to_release"] and entry["guard_reason"]:
        return str(entry["guard_reason"])
    named = re.match(r"([a-z_]+)(:|$)", entry["reason"])
    if named:
        return named.group(1)
    return "dirty" if "niet schoon" in entry["reason"] else "unproven"


def _details(path: Path, trees: int | None, report: Sequence[Mapping[str, Any]]) -> tuple[str, dict[str, Any]]:
    previous, unreadable = None, False
    try:
        last = json.loads(path.read_text(encoding="utf-8"))["details"]
        previous = last["trees"] if last["trees"] is not None else last["previous_trees"]
        unreadable = previous is not None and type(previous) is not int
    except FileNotFoundError:
        previous = None
    except (OSError, ValueError, KeyError, TypeError):
        unreadable = True
    if unreadable:
        previous = None
    released = sum(1 for e in report if e["released"])
    details: dict[str, Any] = {
        "trees": trees, "released": released, "previous_trees": previous,
        "keep_reasons": dict(Counter(_keep_reason(e) for e in report if not e["released"])),
    }
    if trees is None:
        details["reason"] = "the worktree inventory could not be measured"
    elif unreadable and released == 0:
        details["reason"] = "released 0 and the previous beacon is unreadable: growth unknown"
    elif previous is None:
        details["growth"] = "unmeasured"
    elif released == 0 and trees > previous:
        details["reason"] = f"released 0 while the trees grew from {previous} to {trees}"
    return ("fail" if "reason" in details else "ok"), details


def record(repo_root: Path, trees: int | None, report: Sequence[Mapping[str, Any]]) -> None:
    """Write the beacon of one ``--apply`` run. Never raises and never changes the exit code."""
    try:
        beacon = HealthBeacon(vnx_paths.resolve_data_root(repo_root), COMPONENT, INTERVAL_SECONDS)
        status, details = _details(beacon.path, trees, report)
        beacon.heartbeat_strict(status, details)
    except Exception as exc:  # vnx-silent-except: a beacon failure is logged, the sweep's result stands
        print(f"cleanup_reviewed_worktrees: health beacon not written: {type(exc).__name__}: {exc}", file=sys.stderr)
