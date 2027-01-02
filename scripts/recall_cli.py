#!/usr/bin/env python3
"""vnx recall: search the decisions, questions and messages of this project. Exit codes: docs/EXIT_CODES.md."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import recall
from inbox_cli import _decision_logdir
from project_root import resolve_project_id
from vnx_ids import PROJECT_ID_RE

class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # argparse repeats what was typed
        super().error("wrong arguments" if recall.secret_patterns.find(message) else message)

def main(argv=None) -> int:
    parser = _Parser(prog="vnx recall", allow_abbrev=False, description="Search the decisions, questions and messages of this project.")
    parser.add_argument("question", nargs="+", help="words, or a number: 463, '#3979', B-20270101-fd9e2a87")
    parser.add_argument("--also", action="append", default=[], metavar="PATH", help="one Markdown file more, a row per '## ' heading")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.limit < 1: parser.error("--limit must be 1 or more")
    logging.getLogger().addHandler(logging.NullHandler())  # a log line can hold content; the sources say what failed
    try:
        project_id = resolve_project_id()
    except RuntimeError: project_id = ""  # vnx-silent-except: refused on the next line
    if not PROJECT_ID_RE.fullmatch(project_id):
        print("vnx recall: no valid project id here; run it in a project", file=sys.stderr)
        return 2
    try:
        data, code = recall.recall(" ".join(args.question), project_id=project_id, cwd=Path.cwd(), also=args.also,
                                   limit=args.limit, logdir_of=lambda: _decision_logdir(project_id))
    except Exception as exc:
        asked_wrong = isinstance(exc, recall.NoWords)
        print("vnx recall:", exc if asked_wrong else f"unexpected error: {type(exc).__name__}", file=sys.stderr)
        return 2 if asked_wrong else 1
    print(json.dumps(data, ensure_ascii=True, indent=2) if args.json else recall.render(data))
    return code

if __name__ == "__main__":
    sys.exit(main())
