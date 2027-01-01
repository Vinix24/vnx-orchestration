"""``vnx launcher`` (ADR-111 decisions 3 and 4): which release starts the launchd jobs, and the next one."""
import json
import sys

from vnx_cli import _engine
from vnx_cli.commands.update import _resolve_root

_VERBS = {"promote": "let every job follow the candidate; refused without the evidence of its night",
          "cancel": "drop the candidate; launcher-tree stays",
          "rollback": "go back to the tree of the promotion before the last one"}


def register_launcher_subparser(subparsers) -> None:
    verbs = subparsers.add_parser("launcher", help="the release that starts the launchd jobs of this machine").add_subparsers(
        dest="launcher_verb", metavar="VERB", required=True)
    status = verbs.add_parser("status", help="show the release in use, the candidate and the last promotions")
    status.add_argument("--json", action="store_true", help="machine-readable output")
    for name, text in _VERBS.items():
        verbs.add_parser(name, help=text).add_argument(
            "--dry-run", action="store_true", help="say what would happen; take no lock and write nothing")
    for verb in verbs.choices.values():
        verb.set_defaults(func=vnx_launcher)


def _text(seen: dict) -> str:
    written, candidate, stopped = seen["written"], seen["candidate"], seen["stopped"]
    lines = [f"launcher-tree: {seen['launcher_tree']} ({written['action']}, {written['at']})" if written
             else f"launcher-tree: none, no release was installed in {seen['store']}"]
    if stopped:
        lines.append(f"stopped halfway: {stopped['action']} from {stopped['old_tree']} to {stopped['new_tree']}; "
                     f"the next write closes it as {stopped['phase']}")
    lines += [f"candidate: {candidate['tree']} ({candidate['kind']}), since {candidate['staged_at']}",
              "  can be promoted: vnx launcher promote" if candidate["can_promote"]
              else f"  cannot be promoted: {candidate['reason']}"] if candidate else ["candidate: none"]
    lines += [f"promotion: {row['new_tree']} ({row['kind']}), {row['at']}"
              for row in reversed(seen["promotions"])] or ["promotion: none"]
    return "\n".join(lines)


def vnx_launcher(args) -> int:
    _engine.ensure_engine_on_path()
    import launcher_promotion
    try:
        if args.launcher_verb == "status":
            seen = launcher_promotion.status(_resolve_root())
            print(json.dumps(seen) if args.json else _text(seen))
        else:
            launcher_promotion.change(_resolve_root(), args.launcher_verb, dry_run=args.dry_run)
    except (launcher_promotion.ls.LauncherStateError, OSError) as exc:
        print(f"vnx launcher {args.launcher_verb}: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    return 0
