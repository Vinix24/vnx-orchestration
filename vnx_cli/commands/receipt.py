"""vnx receipt show — the evidence of one dispatch, on the pip CLI.

A thin layer over ``find_receipts_by_dispatch`` in ``scripts/receipt_query.py``
(project-scoped, ADR-007): this module resolves the project and its ledger and
prints what the reader returns. It reads only; it writes nothing.

Exit codes: 0 at least one receipt, 1 the ledger was read and holds none for
this id, 2 the project or the ledger cannot be found or read.
"""

from __future__ import annotations

import json
import os
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Tuple

from vnx_cli import _engine

_EXIT_FOUND = 0
_EXIT_NONE = 1
_EXIT_UNREADABLE = 2
# What the provenance writer stamps when it could not read git: not a commit or branch.
_NO_GIT_VALUE = ("unknown", "not_a_repo")


def register_receipt_subparser(subparsers) -> None:
    """Register ``vnx receipt show <dispatch-id>``."""
    parser = subparsers.add_parser("receipt", help="read the receipts of a dispatch")
    verbs = parser.add_subparsers(dest="receipt_command", metavar="SUBCOMMAND")
    show = verbs.add_parser("show", help="print the evidence of one dispatch")
    show.add_argument("dispatch_id", metavar="DISPATCH_ID")
    show.add_argument("--json", action="store_true", help="print the receipts unchanged, as one JSON list")
    show.add_argument("--project-dir", metavar="DIR", help="project directory (default: cwd)")
    show.add_argument("--project-id", metavar="ID", help="read this project's store")
    parser.set_defaults(func=vnx_receipt)


def _clean(value: Any) -> str:
    """``value`` as one line of text without control, format or line-break characters."""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return "".join(
        ch for ch in str(value)
        if unicodedata.category(ch)[0] != "C" and unicodedata.category(ch) not in ("Zl", "Zp")
    )


def _present(value: Any) -> bool:
    return value is not None and value != "" and value != [] and value != {}


def _first(*values: Any) -> Any:
    return next((value for value in values if _present(value)), None)


def _git_value(value: Any) -> Any:
    return None if value in _NO_GIT_VALUE else value


def _facts(receipt: Dict[str, Any], success_statuses: frozenset) -> List[Tuple[str, Any]]:
    """The labelled facts of one receipt; absent ones are left out."""
    provenance = receipt.get("provenance")
    if not isinstance(provenance, dict):
        provenance = {}
    facts = [
        ("provider", receipt.get("provider")),
        ("model", receipt.get("model")),
        ("commit", _first(receipt.get("head_sha"), _git_value(provenance.get("git_ref")))),
        ("branch", _first(receipt.get("branch"), _git_value(provenance.get("branch")))),
        ("pr", _first(receipt.get("pr_id"), receipt.get("pr_number"))),
        ("report", receipt.get("report_path")),
    ]
    status = str(_first(receipt.get("status"), receipt.get("end_state"), "")).strip().lower()
    # A lifecycle end line says "completed" where a status line says "success".
    if status not in success_statuses and status != "completed":
        facts.append(("reason", _first(
            receipt.get("failure_reason"), receipt.get("reason"),
            receipt.get("contract_violations"), receipt.get("fail_closed_violations"),
            receipt.get("no_push"),
        )))
    return [(label, value) for label, value in facts if _present(value)]


def _format(receipt: Dict[str, Any], success_statuses: frozenset) -> str:
    head = [
        receipt.get("timestamp"),
        _first(receipt.get("event_type"), receipt.get("event")),
        _first(receipt.get("status"), receipt.get("end_state")),
    ]
    lines = [" ".join(_clean(part) for part in head if _present(part))]
    lines += [f"  {label}: {_clean(value)}" for label, value in _facts(receipt, success_statuses)]
    return "\n".join(lines)


def _resolve_ledger(args, receipt_query) -> Tuple[Path, str]:
    """``(ledger_path, project_id)``. Raises when either cannot be established."""
    root = Path(args.project_dir or ".").expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"project directory not found: {root}")
    state_dir = _engine.resolve_project_state_dir(root, args.project_id, args.project_dir is not None)
    project_id = (
        args.project_id
        or receipt_query.project_id_from_state_dir(state_dir)
        or os.environ.get("VNX_PROJECT_ID", "").strip()
        or _engine.dir_project_id(root)
    )
    if not project_id:
        raise ValueError(
            f"no project id for {root} (looked for the store at {state_dir}); "
            "pass --project-id or run from a VNX project"
        )
    return state_dir / receipt_query.LEDGER_NAME, project_id


def _fail(message: str, code: int = _EXIT_UNREADABLE) -> int:
    print(f"vnx receipt show: {_clean(message)}", file=sys.stderr)
    return code


def _show(args) -> int:
    dispatch_id = args.dispatch_id
    if not dispatch_id.strip():
        return _fail("the dispatch id is empty")
    script = _engine.ensure_engine_on_path() / "scripts" / "receipt_query.py"
    if not script.is_file():
        return _fail(f"receipt_query.py not found at {script} — the installed engine is incomplete "
                     "(reinstall: pip install --force-reinstall vnx-orchestration)")
    try:
        import receipt_query
        from event_outcome_semantics import SUCCESS_STATUSES

        ledger, project_id = _resolve_ledger(args, receipt_query)
    except Exception as exc:  # every resolution failure is exit 2 with its reason
        return _fail(f"cannot resolve the project: {exc}")
    try:
        # The reader returns [] for a ledger it cannot see; stat() keeps that apart from "none".
        ledger.stat()
        receipts = receipt_query.find_receipts_by_dispatch(ledger, dispatch_id, project_id)
    except FileNotFoundError:
        return _fail(f"no receipt ledger at {ledger} (project {project_id})")
    except (OSError, ValueError, RecursionError) as exc:
        return _fail(f"cannot read the receipt ledger {ledger}: {exc}")
    if not receipts:
        return _fail(f"no receipt for dispatch {dispatch_id} of project {project_id} in {ledger}", _EXIT_NONE)
    if args.json:
        print(json.dumps(receipts, indent=2))
    else:
        print("\n".join(_format(receipt, SUCCESS_STATUSES) for receipt in receipts))
    return _EXIT_FOUND


def vnx_receipt(args) -> int:
    """Run ``vnx receipt <verb>``."""
    if getattr(args, "receipt_command", None) != "show":
        print("usage: vnx receipt show <dispatch-id> [--json] [--project-dir DIR] [--project-id ID]",
              file=sys.stderr)
        return _EXIT_UNREADABLE
    return _show(args)
