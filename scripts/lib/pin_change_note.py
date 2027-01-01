#!/usr/bin/env python3
"""The last line of ``vnx gate`` for a PR that changes the engine pin (ADR-111 section 7).

The merge of a changed root ``.vnx-version`` is the approval; the pin becomes
active later. This module reads the ``request-and-execute`` report of the gate
run that just finished from stdin, and the changed files from that run's request
records. It prints one line when the root pin is among them, nothing when it is
not, and a line saying the check was not possible when the files cannot be read.

A request record belongs to this run only when its ``commit_sha`` is the head the
report names, so a record left by an earlier head is never read.

BILLING SAFETY: No Anthropic SDK. No network calls.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gate_enforcement_verify import VerificationError, extract_report  # noqa: E402

PIN_FILE = ".vnx-version"

PIN_NOTE = (
    "This PR changes the engine pin (.vnx-version): merging is the approval; the pin takes effect "
    "when the registered checkout of the project is fast-forwarded to the merge, and each job follows "
    "at its next start."
)


class PinCheckError(Exception):
    """The changed files of this run cannot be established."""


def _run_head(report: Dict[str, Any]) -> str:
    """The one PR head the entries of this run name."""
    heads = set()
    for entry in report.get("gates", []):
        if not isinstance(entry, dict):
            continue
        detail = entry.get("detail")
        # An executed entry states the head of the call; its detail is the result
        # record, which may be about another commit. A pre-booked entry has only
        # the commit_sha of its request payload.
        if "head_sha" in entry:
            head = entry["head_sha"]
        else:
            head = detail.get("commit_sha") if isinstance(detail, dict) else None
        if isinstance(head, str) and head:
            heads.add(head)
    if len(heads) != 1:
        raise PinCheckError(f"the gate report names {len(heads)} PR heads instead of one")
    return heads.pop()


def _record_files(record_path: Path, head: str) -> Optional[List[str]]:
    """``changed_files`` of one request record of ``head``; ``None`` when it offers none."""
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    # vnx-silent-except: one unusable record; the caller fails visibly when none is usable
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("commit_sha") != head:
        return None
    files = record.get("changed_files")
    if not isinstance(files, list) or not files or not all(isinstance(path, str) and path for path in files):
        return None
    return files


def changed_files_of_run(report: Dict[str, Any], *, pr_number: int, state_dir: Path) -> List[str]:
    """The changed files the request records of this run hold."""
    head = _run_head(report)
    requests_dir = state_dir / "review_gates" / "requests"
    found: List[str] = []
    for record_path in sorted(requests_dir.glob(f"pr-{pr_number}-*.json")):
        found.extend(_record_files(record_path, head) or [])
    if not found:
        raise PinCheckError(f"no request record of head {head[:12]} holds the changed files")
    return found


def pin_note(changed_files: Sequence[str]) -> Optional[str]:
    """The note when the root pin is among ``changed_files`` (repo-relative paths)."""
    return PIN_NOTE if PIN_FILE in changed_files else None


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="pin_change_note", add_help=False)
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--state-dir", required=True)
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))

    try:
        files = changed_files_of_run(
            extract_report(sys.stdin.read()), pr_number=args.pr, state_dir=Path(args.state_dir),
        )
    except (VerificationError, PinCheckError) as exc:
        print(f"Pin check was not possible: {exc}. Check by hand whether this PR changes {PIN_FILE}.")
        return 0

    note = pin_note(files)
    if note:
        print(note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
