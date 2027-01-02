"""vnx align on the pip CLI: every argument goes to ``scripts/align_cli.py``, which ``bin/vnx align`` runs too."""
import argparse
import subprocess
import sys
from pathlib import Path

from vnx_cli import _engine
from vnx_cli._reexec import _find_pin_dir


def register_align_subparser(subparsers) -> None:
    parser = subparsers.add_parser("align", help="compare this project with the release it pins",
                                   add_help=False, prefix_chars="\x00")
    parser.add_argument("align_args", nargs=argparse.REMAINDER)
    parser.set_defaults(func=vnx_align)


def vnx_align(args) -> int:
    script = _engine.engine_root() / "scripts" / "align_cli.py"
    if not script.is_file():
        print("vnx align: align_cli.py is not installed", file=sys.stderr)
        return 69
    try:  # started in a folder below the pin, the project is the folder of the pin, as it is for bin/vnx
        root = _find_pin_dir(Path.cwd()) or Path(".")
        return subprocess.run([sys.executable, str(script), "--project-root", str(root), *args.align_args]).returncode
    except (OSError, subprocess.SubprocessError) as exc:  # the type only: the text can hold a path
        print(f"vnx align: could not start align_cli.py: {type(exc).__name__}", file=sys.stderr)
        return 1
