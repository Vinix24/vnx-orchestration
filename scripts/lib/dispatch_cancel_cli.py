#!/usr/bin/env python3
"""``vnx dispatch cancel <dispatch-id> --reason "<text>" [--attempt N]`` (ADR-112 decision 5).

Writes the cancel request of one running attempt; the lane that owns the process stops it. This
command signals no process: the ledger and ADR-045's liveness decide. Every outcome is one fixed
code and one plain sentence. Exit 0 a request stands, 2 bad input, 3 refused, 4 cannot tell.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, List, Mapping, Optional, Tuple

Outcome = Tuple[int, str, str]  # exit code, code, sentence


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        """argparse repeats what was typed, and an unquoted reason can hold a secret: never repeat it."""
        self.exit(2, f"{self.format_usage()}bad_arguments: give one id, the reason in quotes, and a number for --attempt.\n")


def main(argv: Optional[List[str]] = None) -> int:
    parser = _Parser(
        prog="vnx dispatch cancel", allow_abbrev=False,
        description="Ask the claude lane of a running builder to stop it. The worktree is kept; only --refire starts it again.",
        epilog="A dispatch with the literal id 'cancel' can only be fired through 'vnx dispatch --spec-file <abs>'.")
    parser.add_argument("dispatch_id", metavar="<dispatch-id>")
    parser.add_argument("--reason", nargs="?", help="why, 1 to 500 characters, no secret; it goes on the receipt")
    parser.add_argument("--attempt", type=int, metavar="N", help="refuse unless attempt N is the running one")
    exit_code, code, text = _run(parser.parse_args(argv))
    print(f"{code}: {text}")
    return exit_code


def _lane_listens(state_dir: Path, start_line: Mapping[str, Any]) -> bool:
    """Only the claude lane reads requests; the provider is that of the spec this attempt started from."""
    from dispatch_spec import Provider
    from review_vendor import dispatch_spec_paths

    paths, why = dispatch_spec_paths(str(start_line["dispatch_id"]), data_dir=state_dir.parent)
    own = [blob for blob in (path.read_bytes() for path in paths or ())
           if hashlib.sha256(blob).hexdigest() == start_line.get("spec_sha256")]
    if not own:
        raise ValueError(why or "no stored dispatch-spec.json is the one this attempt started from")
    spec = json.loads(own[0])
    provider = spec.get("provider") if isinstance(spec, dict) else None
    if provider == Provider.AUTO.value or provider not in [known.value for known in Provider]:
        raise ValueError("the stored dispatch-spec.json names no known provider")
    return provider == Provider.CLAUDE.value


def _record_other_attempt(state_dir: Path, project_id: str, dispatch_id: str, asked: int, running: int, actor: str) -> None:
    """Decision 5, "refused and recorded": one event with the ids, the attempts and the actor, never the reason."""
    from coordination_db import STORE_PRESENT, db_path_from_state_dir, store_state
    from runtime_coordination import _append_event, get_connection

    if store_state(db_path_from_state_dir(state_dir)) != STORE_PRESENT:
        raise ValueError(f"attempt {running} is the running one, and the store that records the refusal cannot be read")
    with get_connection(state_dir) as conn:
        _append_event(conn, event_type="dispatch_cancel_refused", entity_type="dispatch", entity_id=dispatch_id,
                      actor=actor, reason="other_attempt", project_id=project_id,
                      metadata={"attempt_asked": asked, "attempt_running": running, "actor_class": actor})
        conn.commit()


def _not_running(known: Mapping[Any, Any], project_id: str, dispatch_id: str, asked: Optional[int]) -> Outcome:
    own = {key[2] for key in known if key[0] == project_id}
    if known and not own:
        return 3, "other_project", "this dispatch belongs to another project; run the command there."
    attempt = max(own, default=0) if asked is None else asked
    if attempt not in own:
        return 3, "unknown_dispatch", "the ledger of this project has no start line for this dispatch or attempt."
    return 3, "already_finished", f"attempt {attempt} already ended as {known[(project_id, dispatch_id, attempt)].get('end_state')}."


def decide(state_dir: Path, project_id: str, dispatch_id: str, *, reason: str, actor: str, asked: Optional[int]) -> Outcome:
    """One decision on the ledger; writes the request, one event for another attempt, or nothing."""
    import dispatch_cancel
    import dispatch_lifecycle as lifecycle
    from subprocess_adapter import CANCEL_POLL_SECONDS

    (state_dir / lifecycle.LEDGER_FILENAME).stat()  # a store without a ledger is no evidence of "unknown dispatch"
    starts, ends, broken = lifecycle.attempt_lines(state_dir, {dispatch_id})
    if any(dispatch_id in raw.decode("utf-8", errors="replace") for raw in broken):
        raise ValueError("the ledger has a broken line that names this dispatch")
    running = [key for key, line in starts.items()
               if key[0] == project_id and lifecycle.is_unfinished_v3_start(line, lifecycle.end_keys(ends.values()))]
    if not running:
        return _not_running({**starts, **ends}, project_id, dispatch_id, asked)
    key = max(running)
    if asked not in (None, key[2]):
        _record_other_attempt(state_dir, project_id, dispatch_id, asked, key[2], actor)
        return 3, "other_attempt", f"attempt {key[2]} is the running one, not {asked}."
    if lifecycle.liveness(state_dir, lifecycle.InFlightAttempt(*key, starts[key]))[0] == lifecycle.LIVENESS_DEAD:
        return 3, "lane_is_gone", "the lane of this dispatch no longer lives; the sweep closes the attempt."
    if not _lane_listens(state_dir, starts[key]):
        return 3, "lane_does_not_listen", "only the claude lane reads a cancel request; this one does not."
    if (dispatch_cancel.read_request(state_dir, *key) is None
            and dispatch_cancel.write_request(state_dir, *key, reason=reason, actor=actor)):
        query = Path(__file__).resolve().parents[1] / "receipt_query.py"
        return 0, "cancel_requested", (
            f"the lane stops attempt {key[2]} within about {CANCEL_POLL_SECONDS:g} seconds and keeps the worktree. "
            f"The receipt: python3 {query} by-dispatch {dispatch_id} --state-dir {state_dir}")
    if (first := dispatch_cancel.read_request(state_dir, *key)) is None:
        raise ValueError("the standing request went away")
    return 0, "already_requested", (f"{first['actor']} asked for this at {first['requested_at']}: "
                                    f"{' '.join(first['reason'].split())}. That request stands.")


def _run(args: argparse.Namespace) -> Outcome:
    import actor_class
    from append_receipt_internals.common import AppendReceiptError
    from dispatch_cancel import CancelRequestError, check_texts
    from project_scope import TenantUnresolved

    if (actor := actor_class.derive()) == actor_class.WORKER:
        return 3, "worker_may_not_cancel", "a builder may not stop a builder; ask the T0."
    try:
        check_texts({"reason": args.reason}, ("reason",))
    except CancelRequestError as exc:
        return 2, "bad_reason", f"{exc}."
    try:
        from dispatch_cli import _resolve_data_dir, _resolve_project_id  # the door's own store and tenant

        project_id = _resolve_project_id()
        return decide(_resolve_data_dir(project_id) / "state", project_id, args.dispatch_id,
                      reason=args.reason, actor=actor, asked=args.attempt)
    except (CancelRequestError, AppendReceiptError, TenantUnresolved, sqlite3.Error, OSError, ValueError) as exc:
        return 4, "cannot_tell", f"{exc}. No request was written."


if __name__ == "__main__":
    sys.exit(main())
