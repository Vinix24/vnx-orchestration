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


def _is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _previous(path: Path) -> tuple[int | None, int | None, bool]:
    """``(trees, trees without an open PR, unreadable)`` of the last beacon; no file is not unreadable."""
    try:
        last = json.loads(path.read_text(encoding="utf-8"))["details"]
        trees = last["trees"]
        if trees is None:  # that run could not measure: carry the last known numbers
            trees, free = last["previous_trees"], last.get("previous_trees_without_open_pr")
        else:
            open_prs = last["keep_reasons"].get("open_pr", 0)
            if not (_is_count(trees) and _is_count(open_prs)):
                return None, None, True
            free = trees - open_prs
    except FileNotFoundError:
        return None, None, False
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, None, True
    if trees is None and free is None:
        return None, None, False
    if not _is_count(trees) or (free is not None and not (_is_count(free) and free <= trees)):
        return None, None, True
    return trees, free, False


def _details(path: Path, trees: int | None, report: Sequence[Mapping[str, Any]]) -> tuple[str, dict[str, Any]]:
    previous, previous_free, unreadable = _previous(path)
    released = sum(1 for e in report if e["released"])
    kept = dict(Counter(_keep_reason(e) for e in report if not e["released"]))
    free = None if trees is None else trees - kept.get("open_pr", 0)
    details: dict[str, Any] = {
        "trees": trees, "released": released, "previous_trees": previous, "keep_reasons": kept,
        "trees_without_open_pr": free, "previous_trees_without_open_pr": previous_free,
    }
    if trees is None:
        details["reason"] = "the worktree inventory could not be measured"
    elif unreadable and released == 0:
        details["reason"] = "released 0 and the previous beacon is unreadable: growth unknown"
    elif previous_free is None:
        details["growth"] = "unmeasured"
    elif released == 0 and free > previous_free:
        details["reason"] = f"released 0 while the trees without an open PR grew from {previous_free} to {free}"
    return ("fail" if "reason" in details else "ok"), details


def record(repo_root: Path, trees: int | None, report: Sequence[Mapping[str, Any]]) -> None:
    """Write the beacon of one ``--apply`` run. Never raises and never changes the exit code."""
    try:
        beacon = HealthBeacon(vnx_paths.resolve_data_root(repo_root), COMPONENT, INTERVAL_SECONDS)
        status, details = _details(beacon.path, trees, report)
        beacon.heartbeat_strict(status, details)
    except Exception as exc:  # vnx-silent-except: a beacon failure is logged, the sweep's result stands
        print(f"cleanup_reviewed_worktrees: health beacon not written: {type(exc).__name__}: {exc}", file=sys.stderr)
