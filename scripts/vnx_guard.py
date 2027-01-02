#!/usr/bin/env python3
"""vnx guard — install and check the user-level T0 context guard.

  vnx guard install [--dry-run] [--config-dir DIR]... [--bell on|off]
  vnx guard check   [--config-dir DIR]... [--scan-root DIR]... [--require-user]
  vnx guard role    add NAME FOLDER [--brief PATH] | remove NAME | list

The logic lives in scripts/lib/guard_install.py, guard_check.py and role_list.py. This file is the
one argument parser both entrances share: ``bin/vnx guard`` runs it directly and the pip CLI
(``vnx_cli/commands/guard.py``) hands it the same argv.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import guard_check
import guard_install
import role_list


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vnx guard", description="Install and check the user-level T0 context guard.")
    subs = parser.add_subparsers(dest="guard_command", metavar="COMMAND")
    install = subs.add_parser(
        "install", help="register the guard in the Claude Code settings of every account")
    install.add_argument("--dry-run", action="store_true",
                         help="list the accounts and print the diff per file; write nothing")
    install.add_argument("--bell", choices=("on", "off"), help="also register the doorbell hooks (on) or only remove them (off)")
    check = subs.add_parser(
        "check",
        help="report, per account and per VNX project, where the guard runs",
        description=(
            "Report, per account and per VNX project, where the guard runs. Exit codes: 0 when "
            "every project that passes rule 1 passes the active rule, 1 when any project fails "
            "it, 2 for a usage error (argparse). A T0 folder with no usable .vnx-project-id is "
            "listed as not guardable and never changes the exit code."))
    check.add_argument("--scan-root", action="append", default=[], metavar="DIR",
                       help="also inventory every .vnx-project-id and T0 folder under DIR "
                            "(depth 3); repeatable")
    check.add_argument("--require-user", action="store_true",
                       help="every project that passes rule 1 must be covered at user level on "
                            "every account; a project-level registration alone fails")
    for sub in (install, check):
        sub.add_argument("--config-dir", action="append", default=[], metavar="DIR",
                         help="a Claude config directory instead of discovery; repeatable")
    role = subs.add_parser("role", help="the folders without a T0 whose sessions compact on a fresh brief")
    roles = role.add_subparsers(dest="role_command", metavar="COMMAND", required=True)
    add = roles.add_parser("add", help="list a folder")
    add.add_argument("name", help="at most 64 of a-z 0-9 / _ -, the first a letter or a digit")
    add.add_argument("folder")
    add.add_argument("--brief", help="relative to the folder (default: daily-log/handoff.md, else handoff.md)")
    roles.add_parser("remove", help="take the line with this name out").add_argument("name")
    roles.add_parser("list", help="show the lines; exit 1 when one does not count")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    home = guard_install.home_dir()
    if args.guard_command == "install":
        return guard_install.run_install(home=home, config_dirs=args.config_dir,
                                         dry_run=args.dry_run, out=sys.stdout, bell=args.bell)
    if args.guard_command == "check":
        return guard_check.run_check_command(home=home, config_dirs=args.config_dir,
                                             scan_roots=args.scan_root, out=sys.stdout,
                                             require_user=args.require_user)
    if args.guard_command == "role":
        return role_list.run(args, home)
    parser.print_usage(sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
