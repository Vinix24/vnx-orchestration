#!/usr/bin/env python3
"""vnx align check [--json] [--project-dir DIR]: skills, permission rules and hooks beside the pinned release (ADR-125).

Prints per folder the count of each state, then every item that is not ``equal`` or ``project_owned``, deviations
first. A permission rule is shown as list and
position (from 0) in the file that is named, never as text; a hook as event and script name. It writes nothing. Exit 0 aligned, 1 a deviation, 2 something is unmeasured (also beside one) or a usage error.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import warnings
from collections import Counter
from pathlib import Path
from typing import Optional

sys.dont_write_bytecode = True  # neither the project nor the engine tree may change
ENGINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ENGINE / "scripts" / "lib"))

import project_alignment as pa


def report(items: list[pa.Item]) -> dict:
    count = Counter((item.folder, item.state) for item in items)
    counts = {folder: {state: count[folder, state] for state in pa.STATES if count[folder, state]}
              for folder in dict.fromkeys(item.folder for item in items)}
    listed = [{"state": state, "folder": item.folder, "name": item.name, **({"kind": item.kind} if item.kind else {})}
              for state in (*pa.DEVIATIONS, pa.UNMEASURED, pa.UNDECLARED) for item in items if item.state == state]
    return {"schema": "align_check/1", "exit_code": pa.exit_code(items), "folders": counts, "items": listed}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="vnx align", description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("verb", choices=["check"], help="compare; it changes nothing")
    parser.add_argument("--json", action="store_true", help="the same as one object")
    parser.add_argument("--project-dir", help="another checkout (default: this project)")
    for own in ("--project-root", "--state-dir"):  # from bin/vnx: its own checkout, and the store of that one only
        parser.add_argument(own, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)  # a log line or a warning can hold a path or the text of an error
    warnings.simplefilter("ignore")
    try:
        items = pa.check(args.project_dir or args.project_root or ".", ENGINE, None if args.project_dir else args.state_dir)
    except Exception as exc:  # the text of an unforeseen error may hold a path: its kind, and exit 2
        items = [pa.Item(".", "check", pa.UNMEASURED, type(exc).__name__)]
    result = report(items)
    lines = [f"{folder}: " + ", ".join(f"{state} {count}" for state, count in counts.items())
             for folder, counts in result["folders"].items()]
    for item in result["items"]:  # a name can hold a newline, or a character the terminal cannot show
        lines.append("  ".join(text if text.isascii() and text.isprintable() else ascii(text) for text in item.values()))
    print(json.dumps(result, indent=1) if args.json else "\n".join(lines))
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
