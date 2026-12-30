"""May this account act for this client (ADR-118 decision 9). The pairs are the operator's rows ``client_account_rules``
in the boundary file; the box refuses every other combination. A refusal names a code and a field, never a value."""

from __future__ import annotations

from typing import Optional

from action_classes import ActionRefused
from content_class import Boundary, ClientAccountRule

_UNREADABLE = "account_rules_unreadable"
_TRIAL = {"trial": True, "on": False}  # mode to the only ``trial`` that passes in it


def _need(holds: bool, code: str, field: Optional[str] = None) -> None:
    if holds is not True:
        raise ActionRefused(code, field)


def _plain(value: object) -> Optional[str]:
    return str.__str__(value) if isinstance(value, str) else None  # what a subclass holds, not what it says


def _judged(boundary: Boundary, project_id: object, client_ref: object, account: object, mode: object) -> ClientAccountRule:
    """The checks in the order of ``claim`` (decision 6)."""
    _need(boundary.configured is True and boundary.file_state == "good" and boundary.client_account_rules_error == "",
          _UNREADABLE)
    project, client, stated = _plain(project_id), _plain(client_ref), _plain(account)
    # None means the project's own accounts; another thing that is no text is no client.
    known = project is not None and (client is not None or client_ref is None)
    rows = [rule for rule in boundary.client_account_rules if known and (rule.project, rule.client) == (project, client)]
    _need(len(rows) > 0, "client_unbound", "client_ref")
    _need(account is not None and stated != "", "account_not_observed", "account_ref")
    bound = [rule for rule in rows if stated in rule.accounts]
    _need(len(bound) > 0, "account_mismatch", "account_ref")
    (rule,) = bound  # the loader refuses a pair in two rows; a boundary that holds one anyway is refused here
    _need(mode is None or rule.trial is _TRIAL.get(_plain(mode)), "pair_not_for_mode", "account_ref")
    return rule


def check_pair(boundary: Boundary, *, project_id: object, client_ref: object, account: object,
               mode: object = None) -> ClientAccountRule:
    """The row that binds the pair, else ``ActionRefused``; a check that fails refuses too. ``account`` is the stated one
    at ``offer`` and the observed one at ``claim``. Without a ``mode`` the trial check is skipped. The caller loads the
    boundary once, so that one call of the box judges one state of the file."""
    try:
        return _judged(boundary, project_id, client_ref, account, mode)
    except ActionRefused as error:
        refusal = error
    except Exception:
        refusal = ActionRefused(_UNREADABLE)
    raise refusal  # outside the except: the unexpected error can hold a value
