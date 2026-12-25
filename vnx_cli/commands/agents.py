"""vnx agents (ADR-121) on the pip CLI: every argument goes to ``scripts/agents_cli.py``, which ``bin/vnx agents``
runs too. The child keeps the caller's terminal, so it can see whether text may be shown."""
from __future__ import annotations

import argparse
import subprocess
import sys

from vnx_cli import _engine


def register_agents_subparser(subparsers) -> None:
    parser = subparsers.add_parser(
        "agents", help="which agents wait for you (show/seen/--json)", add_help=False, prefix_chars="\x00")
    parser.add_argument("agents_args", nargs=argparse.REMAINDER)
    parser.set_defaults(func=vnx_agents)


def vnx_agents(args) -> int:
    script = _engine.engine_root() / "scripts" / "agents_cli.py"
    if not script.is_file():
        print("vnx agents: agents_cli.py is not installed", file=sys.stderr)
        return 1
    try:
        return subprocess.run([sys.executable, str(script), *args.agents_args]).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"vnx agents: could not start agents_cli.py: {type(exc).__name__}", file=sys.stderr)
        return 1
