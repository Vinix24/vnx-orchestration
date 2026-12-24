"""gate_identity.py: the identity block of a review-gate line (ADR-119 decision 2).

``track_id``, ``parent_dispatch`` and ``role`` describe the dispatch under review, ``provider`` and
``model`` the reviewer. ``dispatch_id`` can be the reviewer's own run: the records keep both ids.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping

import governance_receipts
from identity_block import LOOKUP_FAILED, later_block
from start_line_lookup import latest_start_line

REVIEWED_DISPATCH = "reviewed_dispatch"  # on a request record and on the result record that answers it
# Not ``provider``: the cost booking reads that one as the lane that ran.
REQUEST_PROVIDER = "request_provider"


def carry_review_identity(result: Dict[str, Any], request: Mapping[str, Any]) -> None:
    """Copy the reviewed dispatch, and a provider *result* lacks, from its own request for the same head."""
    if request.get(REVIEWED_DISPATCH):
        result[REVIEWED_DISPATCH] = request[REVIEWED_DISPATCH]
    if request.get("provider") and not result.get("provider"):
        result[REQUEST_PROVIDER] = request["provider"]


def gate_block(record: Mapping[str, Any], *, dispatch_id: Any, reviewed_dispatch: Any,
               read_ledger: bool = True) -> Dict[str, Any]:
    """The block of the gate line that books *record* under *dispatch_id*. Never raises; reads the ledger at most once."""
    project_id = governance_receipts._resolve_receipt_project_id(None)
    block = later_block(project_id=project_id, dispatch_id=dispatch_id, start_line=None,
                        provider=record.get("provider") or record.get(REQUEST_PROVIDER),
                        model=record.get("model"), model_raw=record.get("model_raw"))
    if not (read_ledger and reviewed_dispatch and "dispatch_id" in block):
        return block
    try:
        state_dir = governance_receipts._append_receipt._resolve_receipts_file(None).parent
        start_line = latest_start_line(project_id, reviewed_dispatch, state_dir)
    except Exception:  # vnx-broad-except: no state dir; the line lands and says lookup-failed
        start_line = LOOKUP_FAILED
    reviewed = later_block(project_id=project_id, dispatch_id=reviewed_dispatch, start_line=start_line)
    return {**block, **{name: reviewed[name] for name in ("track_id", "parent_dispatch", "role")}}
