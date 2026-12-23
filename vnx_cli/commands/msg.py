"""vnx msg — agent messages (ADR-115), on the pip CLI.

The bell tells an agent to run ``vnx msg inbox``, and the agent's ``vnx`` can be this pip CLI. The
machinery lives in one module, ``scripts/msg_cli.py``, which the fabric's ``bin/vnx msg`` also runs.
Every argument after ``msg`` is passed through verbatim, so the verbs and flags are defined once, in
the script, and its exit code (``docs/EXIT_CODES.md``) reaches the shell unchanged. The child keeps
the caller's stdin and working directory: the sender follows from that directory.
"""

from __future__ import annotations

import argparse
import subprocess
import sys

from vnx_cli import _engine

# Mirrors of msg_cli's codes: 69 is its "module absent", 1 its "unexpected, nothing may be assumed".
_EXIT_MODULE_ABSENT = 69
_EXIT_UNEXPECTED = 1


def register_msg_subparser(subparsers) -> None:
    """Register ``vnx msg``. All arguments pass through to ``scripts/msg_cli.py``."""
    # As in providers.py: with "\x00" as prefix argparse sees no option here and REMAINDER takes all,
    # and add_help=False keeps -h for the script.
    parser = subparsers.add_parser(
        "msg",
        help="messages between agents (send/inbox/ack/update/show/status/listen/release/sweep)",
        add_help=False,
        prefix_chars="\x00",
    )
    parser.add_argument("msg_args", nargs=argparse.REMAINDER)
    parser.set_defaults(func=vnx_msg)


def vnx_msg(args) -> int:
    """Run ``scripts/msg_cli.py`` with the passed-through arguments."""
    script = _engine.engine_root() / "scripts" / "msg_cli.py"
    if not script.is_file():
        print(f"vnx msg: msg_cli.py is not installed (looked at {script})", file=sys.stderr)
        return _EXIT_MODULE_ABSENT
    try:
        return subprocess.run([sys.executable, str(script), *args.msg_args]).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"vnx msg: could not start msg_cli.py: {exc}", file=sys.stderr)
        return _EXIT_UNEXPECTED
