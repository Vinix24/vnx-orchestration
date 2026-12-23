#!/usr/bin/env python3
"""Write or verify the codex operator rules generated from ``CLAUDE.md`` (HB-2).

``generate`` exits 0 when written, 3 when refused and 4 when a source or the target is unreadable.
``check`` prints one state and exits: current 0, stale 1, missing 2, refused 3, unverified 4.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from adapters import codex_instructions as ci


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("generate", "check"))
    if parser.parse_args(argv).command == "check":
        state, reason = ci.check()
        print(state)
        if reason:
            print(reason, file=sys.stderr)
        return ci.EXIT_CODES[state]
    try:
        written = ci.generate()
    except ci.SyncError as exc:
        print(f"{exc.state}: {exc}", file=sys.stderr)
        return ci.EXIT_CODES[exc.state]
    print(f"written: {written}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
