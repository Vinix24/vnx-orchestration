"""vnx state on the pip CLI: every argument goes to ``scripts/state_cli.py``, which ``bin/vnx state`` runs too."""
import argparse
import subprocess
import sys

from vnx_cli import _engine

def register_state_subparser(subparsers) -> None:
    parser = subparsers.add_parser("state", help="compare the fields a T0 reads at its start with their source",
                                   add_help=False, prefix_chars="\x00")
    parser.add_argument("state_args", nargs=argparse.REMAINDER)
    parser.set_defaults(func=vnx_state)

def vnx_state(args) -> int:
    script = _engine.engine_root() / "scripts" / "state_cli.py"
    if script.is_file():
        try:
            return subprocess.run([sys.executable, str(script), *args.state_args]).returncode
        except (OSError, subprocess.SubprocessError) as exc:  # the type only: the text can repeat an argument
            print(f"vnx state: could not start state_cli.py: {type(exc).__name__}", file=sys.stderr)
            return 1
    print("vnx state: state_cli.py is not installed", file=sys.stderr)
    return 69
