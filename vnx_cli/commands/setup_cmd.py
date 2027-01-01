"""``vnx setup status`` (ADR-131, decision 5): the setup steps that stand still, from ``setup_steps.open_steps``."""
import json
from datetime import datetime, timezone

from vnx_cli import _engine

_NO_COMMAND = "No command goes on with it yet."
_WORDS = {"stored": "it is running now", "failed": "it did not happen", "unknown": "nobody knows whether it happened"}


def register_setup_subparser(subparsers) -> None:
    verbs = subparsers.add_parser("setup", help="the setup of this project").add_subparsers(metavar="VERB", required=True)
    status = verbs.add_parser("status", help="show each setup step that is not done, and why")
    status.add_argument("--project-dir", default=".", help="project directory (default: here)")
    status.add_argument("--json", action="store_true", help="machine-readable output")
    status.set_defaults(func=vnx_setup_status)


def vnx_setup_status(args) -> int:
    where = _engine.resolve_data_root(args.project_dir) / "state", _engine.derive_project_id(args.project_dir)
    import setup_steps
    try:
        started = bool(setup_steps.read_rows(*where))
        rows = setup_steps.open_steps(*where, now=datetime.now(timezone.utc))
    except setup_steps.SetupRefused as exc:
        print(json.dumps({"error": exc.code, "field": exc.field}) if args.json
              else f"The setup ledger in {where[0]} cannot be read ({exc}). No step runs until it is repaired.")
        return 1
    text = [f"{row.step}: {_WORDS[row.state]} ({row.reason or 'no cause known'}), since {row.since}. "
            f"{'It waits for you. ' if row.reason == 'needs_person' else ''}"
            f"{f'Go on with: {row.command}' if row.command else _NO_COMMAND}" for row in rows]
    nothing = "No setup step is open." if started else "Setup has not started."
    print(json.dumps({"started": started, "open_steps": [row._asdict() for row in rows]}) if args.json
          else "\n".join(text) or nothing)
    return 0
