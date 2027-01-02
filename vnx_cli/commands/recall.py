"""vnx recall on the pip CLI: every argument goes to ``scripts/recall_cli.py``, which ``bin/vnx recall`` runs too."""
import argparse
import subprocess
import sys

from vnx_cli import _engine

def register_recall_subparser(subparsers) -> None:
    parser = subparsers.add_parser("recall", help="search the decisions, questions and messages of this project",
                                   add_help=False, prefix_chars="\x00")
    parser.add_argument("recall_args", nargs=argparse.REMAINDER)
    parser.set_defaults(func=vnx_recall)

def vnx_recall(args) -> int:
    script = _engine.engine_root() / "scripts" / "recall_cli.py"
    if script.is_file():
        return subprocess.run([sys.executable, str(script), *args.recall_args]).returncode
    print("vnx recall: recall_cli.py is not installed", file=sys.stderr)
    return 69
