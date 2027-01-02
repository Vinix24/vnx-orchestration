#!/usr/bin/env python3
"""vnx ci-repair: may a program repair this red head, and what waits for a T0 (ADR-133). Exit codes: docs/EXIT_CODES.md."""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
sys.path[:0] = [str(Path(__file__).resolve().parent / "lib")]

import ci_repairs  # noqa: E402
from project_root import resolve_project_root  # noqa: E402
from vnx_paths import ensure_env, project_id_from_state_dir  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="vnx ci-repair", description=__doc__)
    parser.add_argument("--project-root", type=Path, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)
    decide = sub.add_parser("decide", help="starts and writes nothing")
    decide.add_argument("pr", type=int)
    decide.add_argument("--head", required=True, help="the full 40 hexadecimal characters")
    decide.add_argument("--json", action="store_true")
    listed = sub.add_parser("list", help="oldest first")
    listed.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "decide" and not ci_repairs._SHA.fullmatch(args.head):
        parser.error("--head is the full 40 hexadecimal characters")
    root = (args.project_root or resolve_project_root(__file__)).resolve()
    state_dir = Path(ensure_env()["VNX_STATE_DIR"])
    project_id = project_id_from_state_dir(state_dir)
    now = datetime.now(timezone.utc)
    if args.command == "decide":
        shown = ci_repairs.decide(root, state_dir, project_id, args.pr, args.head, now)
    else:
        shown = ci_repairs.view(root, state_dir, project_id, now)
    rows = [{k: v for k, v in shown.items() if k != "items"}, *shown.get("items", [])]
    print(json.dumps(shown) if args.json else "\n".join(" ".join(f"{k}={v}" for k, v in row.items()) for row in rows))
    return {"unmeasured": 7, "would_repair": 0, "measured": 0, "switch_off": 0}.get(shown.get("result") or shown["status"], 3)


if __name__ == "__main__":
    sys.exit(main())
