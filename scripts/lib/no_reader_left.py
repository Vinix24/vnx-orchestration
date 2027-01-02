"""What the ``chain_exhausted`` record of a review seat says on a head, for every reader of that record."""

from __future__ import annotations

from typing import Any, Dict

from gate_obligations import REASON_NO_READER_LEFT

CHAIN_EXHAUSTED = "chain_exhausted"


def record_head(record: Dict[str, Any]) -> str:
    """The head the record is about; ``""`` is unknown (a record from before the field)."""
    sha = record.get("commit_sha")
    return sha.strip() if isinstance(sha, str) else ""


def binding(record: Dict[str, Any], head: str) -> str:
    """``match``, ``mismatch`` or ``unknown``: is the record about ``head``?"""
    from gate_executor import _classify_sha_binding

    return _classify_sha_binding(head, record_head(record))


def _named(hop: Any, key: str, missing: str) -> str:
    value = hop.get(key) if isinstance(hop, dict) else None
    return value if isinstance(value, str) and value.strip() else missing


def passed_over(record: Dict[str, Any]) -> str:
    """Every reader in ``takeover_path`` with its own reason; an unreadable one is named as such."""
    path = record.get("takeover_path")
    if not isinstance(path, list) or not path:
        return "unknown readers (the record has no readable takeover_path)"
    return ", ".join(
        f"{_named(hop, 'gate', 'unknown reader')} ({_named(hop, 'reason', 'no reason recorded')})" for hop in path)


def text(record: Dict[str, Any], gate: str, pr_number: Any, head: str) -> str:
    """Why the seat of ``gate`` waits, or ``""`` when the record is about another head than ``head``.

    The pull request and the gate come first: the index of the T0 cuts a reason at 60 characters.
    """
    bound = binding(record, head)
    if bound == "mismatch":
        return ""
    where = f"on head {head[:8]}" if bound == "match" else "on an unknown head"
    return (f"{REASON_NO_READER_LEFT}: PR #{pr_number} {gate}, passed over: {passed_over(record)} {where}. "
            "What helps: a reading of the pull request's head by another model, or a provider that comes back")
