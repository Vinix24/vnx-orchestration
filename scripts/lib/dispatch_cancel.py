"""ADR-112 decision 5 (BS-3, part 1): the cancel request of one dispatch attempt.

``vnx dispatch cancel`` (``dispatch_cancel_cli``) writes the request; the claude build lane reads it
and stops its own process group; the sweep reads it when that lane is dead.
No ``.json`` suffix on purpose: the sweep reads every ``*.json`` beside it as an end intent.
"""
import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
import secret_patterns
from append_receipt_internals.lifecycle import end_intent_path, write_end_intent
from dispatch_exit import now_utc
from failure_classification import CANCELLED_PREFIX

HONOURED, CAME_TOO_LATE = "honoured", "came_too_late"
TEXT_MAX_CHARS = 500


class CancelRequestError(Exception):
    """A request that may not be written, or one on disk that cannot be trusted."""


def check_texts(request: Dict[str, Any], names: Tuple[str, ...] = ("reason", "actor", "requested_at")) -> None:
    """1 to 500 characters without a secret; the refusal names the pattern, never the text."""
    for name in names:
        value = request.get(name)
        if not isinstance(value, str) or not value.strip() or len(value) > TEXT_MAX_CHARS:
            raise CancelRequestError(f"{name} must hold 1 to {TEXT_MAX_CHARS} characters")
        if hits := secret_patterns.find(value):
            raise CancelRequestError(f"{name} matches secret pattern(s): {', '.join(hits)}")


def request_path(state_dir: Any, project_id: str, dispatch_id: str, attempt: int) -> Path:
    """Beside the end intent, whose rules refuse (``AppendReceiptError``) an id that can leave the folder."""
    return end_intent_path(state_dir, project_id, dispatch_id, attempt).with_suffix(".cancel")


def write_request(state_dir: Any, project_id: str, dispatch_id: str, attempt: int, *, reason: str, actor: str) -> bool:
    """Publish the whole request; ``False`` when an earlier request already stands."""
    request = {"project_id": project_id, "dispatch_id": dispatch_id, "attempt": attempt,
               "reason": reason, "actor": actor, "requested_at": now_utc()}
    check_texts(request)
    return write_end_intent(request_path(state_dir, project_id, dispatch_id, attempt), request)


def read_request(state_dir: Any, project_id: str, dispatch_id: str, attempt: int) -> Optional[Dict[str, Any]]:
    """The request of exactly this attempt, ``None`` without one, else ``CancelRequestError``."""
    path = request_path(state_dir, project_id, dispatch_id, attempt)
    try:
        request = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise CancelRequestError(f"unreadable cancel request {path}: {type(exc).__name__}") from exc
    if not isinstance(request, dict) or request.get("attempt") is True or [
            request.get(name) for name in ("project_id", "dispatch_id", "attempt")] != [project_id, dispatch_id, attempt]:
        raise CancelRequestError(f"{path} does not name this project, dispatch and attempt")
    check_texts(request)
    return request


def close_request(state_dir: Any, project_id: str, dispatch_id: str, attempt: int, *, outcome: str) -> bool:
    """Record once how the request ended (``honoured`` or ``came_too_late``); ``False`` when it was closed before."""
    path = request_path(state_dir, project_id, dispatch_id, attempt)
    return write_end_intent(path.with_suffix(".cancel-closed"), {"outcome": outcome, "closed_at": now_utc()})


def is_closed(state_dir: Any, project_id: str, dispatch_id: str, attempt: int) -> bool:
    return request_path(state_dir, project_id, dispatch_id, attempt).with_suffix(".cancel-closed").exists()


def error_text(request: Dict[str, Any]) -> str:
    return f"{CANCELLED_PREFIX} by {request['actor']}: {request['reason']}"


def settle(key: Tuple[Any, str, str, int], *, stopped: bool) -> None:
    """Close the request of an ended attempt: did the lane stop it for the request, or did it end before that."""
    try:
        if stopped or read_request(*key):
            close_request(*key, outcome=HONOURED if stopped else CAME_TOO_LATE)
    except Exception as exc:  # vnx-silent-except: logged; a close never changes the outcome of the run
        logging.getLogger(__name__).warning("cancel request of %s not closed: %s", key[1:], exc)
