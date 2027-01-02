"""vnx change on the pip CLI: every argument goes to ``scripts/change_cli.py``, which ``bin/vnx change`` runs too."""
import argparse
import subprocess
import sys

from vnx_cli import _engine


def register_change_subparser(subparsers) -> None:
    parser = subparsers.add_parser("change", help="the local changes of this project: list and show",
                                   add_help=False, prefix_chars="\x00")
    parser.add_argument("change_args", nargs=argparse.REMAINDER)
    parser.set_defaults(func=vnx_change)


def vnx_change(args) -> int:
    script = _engine.engine_root() / "scripts" / "change_cli.py"
    if not script.is_file():
        print("vnx change: change_cli.py is not installed", file=sys.stderr)
        return 69
    try:
        return subprocess.run([sys.executable, str(script), *args.change_args]).returncode
    except (OSError, subprocess.SubprocessError) as exc:  # the type only: the text can repeat an argument
        print(f"vnx change: could not start change_cli.py: {type(exc).__name__}", file=sys.stderr)
        return 1
