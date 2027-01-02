#!/usr/bin/env python3
"""vnx state check: compare the fields a T0 reads at its start with their source, read-only (ADR-134).

Exit codes: docs/EXIT_CODES.md. Only field names, counts, times and codes are printed, never content or a path."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path[:0] = [str(SCRIPTS / "lib"), str(SCRIPTS / "analysis")]

import state_truth  # noqa: E402
import state_truth_audit as audit  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # argparse repeats what was typed
        self.exit(2, "refused: arguments_invalid\n")


def _refuse(code: str) -> int:
    print(f"refused: {code}", file=sys.stderr)
    return 2


def _here() -> tuple:
    from project_root import resolve_project_id
    from vnx_paths import resolve_paths
    with audit.quiet():
        return Path(resolve_paths()["VNX_STATE_DIR"]), resolve_project_id()


def main(argv=None) -> int:
    parser = _Parser(prog="vnx state", allow_abbrev=False, description="The fields a T0 reads at its start.")
    check = parser.add_subparsers(dest="command", required=True).add_parser(
        "check", allow_abbrev=False, help="compare the fields with their source; writes nothing")
    check.add_argument("--json", action="store_true")
    check.add_argument("--field", help="one field of docs/operations/STATE_FIELDS.md")
    check.add_argument("--state-dir", type=Path, help="with --project-id; default: this project")
    check.add_argument("--project-id")
    args = parser.parse_args(argv)
    if (args.state_dir is None) != (args.project_id is None):
        return _refuse("arguments_invalid")
    if args.field is not None and args.field not in audit.COMPARISONS:
        return _refuse("field_without_comparison")
    try:
        state_dir, project_id = (args.state_dir, args.project_id) if args.state_dir else _here()
    except RuntimeError:  # vnx-silent-except: refused with its code
        return _refuse("project_id_invalid")
    if why := audit.refusal(state_dir, project_id):
        return _refuse(why)
    store = audit.Store(state_dir, project_id)
    with audit.quiet():
        rows = [audit.compare(store, field) for field in ([args.field] if args.field else audit.COMPARISONS)]
    index = store._records.get("t0_index", {})
    built, code = audit.parse_ts(index.get("timestamp")), audit.exit_code([row["result"] for row in rows])
    found = state_truth.summary(rows, built and built.isoformat())
    if args.json:
        print(json.dumps({"schema": "state_check/1", "project_id": project_id, **found, "exit": code, "fields": rows,
                          "kept": state_truth.kept(index)["line"]}, indent=2))
        return code
    for row in rows:
        if row["result"] != "true":
            values = f" recorded={row['recorded']} source={row['source']}" if "recorded" in row else ""
            print(f"{row['result']:<12} {row['field']} {row['code']}{values}")
    print(f"{found['line']}, {found['counts']['true']} true")
    return code


if __name__ == "__main__":
    sys.exit(main())
