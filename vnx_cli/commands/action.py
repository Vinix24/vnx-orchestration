"""vnx action (ADR-118) on the pip CLI: every argument goes to ``scripts/action_cli.py``, which ``bin/vnx action``
runs too. The child keeps the caller's stdin, folder and stdout. No JSON on stdout means that nothing is known."""
from __future__ import annotations

import argparse
import subprocess
import sys

from vnx_cli import _engine


def register_action_subparser(subparsers) -> None:
    parser = subparsers.add_parser(
        "action", help="the approval box: show its register (classes), offer an action as JSON (offer), claim an approved one (claim), say what became of it (result), show it (list), end a proposal by hand (resolve), approve or reject one (decide), take one back (withdraw), close what has passed (sweep), repair its ledger (repair), test it with made-up content (probe)",
        add_help=False, prefix_chars="\x00")
    parser.add_argument("action_args", nargs=argparse.REMAINDER)
    parser.set_defaults(func=vnx_action)


def vnx_action(args) -> int:
    script = _engine.engine_root() / "scripts" / "action_cli.py"
    try:
        if not script.is_file():  # Python itself would give 2, the exit code of a refusal
            raise FileNotFoundError
        return subprocess.run([sys.executable, str(script), *args.action_args]).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"vnx action: could not start action_cli.py: {type(exc).__name__}", file=sys.stderr)
        return 1
