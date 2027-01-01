#!/usr/bin/env python3
"""vnx inbox [--json] [--present] | ask | answer | push-due.
Exit 0 done, 1 the ledger write failed (named on stderr), 2 refused (bad ref, secret, bad field, an
``answer --grant`` refusal; nothing written), 78 ledger unreadable."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import operator_queue as oq
import operator_queue_ask as qa
import operator_queue_audit as audit
import operator_queue_inbox as inbox
from project_root import resolve_project_id


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vnx inbox")
    parser.add_argument("--project-id", default="")
    parser.add_argument("--state-dir", default="", help="queue state dir (tests)")
    parser.add_argument("--data-root", default="", help="project data root the readers use (tests)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--present", action="store_true", help="write a presented line per shown point")
    parser.add_argument("--channel", default="cli", choices=oq.CHANNELS)
    parser.add_argument("--sessie", default="cli")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--all", action="store_true", help="every project: one coverage line, then its points")
    parser.add_argument("--now", default="", help=argparse.SUPPRESS)
    parser.add_argument("--logdir", default="", help="besluiten register dir; default <checkout of the project>/daily-log")
    parser.add_argument("--home", default="", help=argparse.SUPPRESS)
    parser.add_argument("--registry", default="", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="cmd")
    ask = sub.add_parser("ask", help="open a point")
    ask.add_argument("--bron", required=True, choices=sorted(qa.BRON))
    ask.add_argument("--ref", required=True, help="; ".join(qa.FORMS) + "; or 'antwoord' with --bron vraag")
    for name in ("--vraag", "--sluit-bij"):
        ask.add_argument(name, required=True)
    ask.add_argument("--class", dest="question_class", default=None,
                     help="class of the question: " + ", ".join(sorted(oq.QUESTION_CLASSES)))
    ask.add_argument("--advice", default=None, help=f"your advice to the operator, at most {oq.ADVICE_LIMIT} characters")
    ask.add_argument("--action", dest="about", default=None, help="the proposal_id this question is about")
    ask.add_argument("--kopieerblok", default="")
    ask.add_argument("--opened-by", default="T0")
    ask.add_argument("--ceiling", type=int, default=None, help="pr:<n> only: the line ceiling asked for (above 0)")
    ask.add_argument("--reason", default=None, help="pr:<n> only: " + ", ".join(sorted(oq.GRANT_REASONS)))
    ans = sub.add_parser("answer", help="record the operator's own words for an antwoord:, pr:, proposal:, rulegap: or grant: point")
    ans.add_argument("point_id")
    ans.add_argument("--quote", required=True)
    ans.add_argument("--by", default="T0")
    ans.add_argument("--grant", action="store_true",
                     help="pr:<n> only, operator or t0: record the PR-size exception, measured now, on this answer")
    push = sub.add_parser("push-due", help="print the points a push is due for (JSON), after reserving them")
    push.add_argument("--sessie", dest="push_sessie", default="cli")
    for name, text in (("audit", "late points per project (ADR-076 decision 13)"),
                       ("compact", "drop points closed more than 180 days ago (decision 12)")):
        cmd = sub.add_parser(name, help=text)
        for flag, kw in (("--all", {"action": "store_true"}), ("--json", {"action": "store_true"}), ("--project-id", {})):
            cmd.add_argument(flag, default=argparse.SUPPRESS, **kw)  # SUPPRESS: the main parser's value stands when absent
        if name == "audit":
            cmd.add_argument("--since", required=True)
        else:
            cmd.add_argument("--dry-run", action="store_true")
    return parser


def _advice_line(point: dict) -> str:
    parts = [f"[{point['question_class']}]"] if point.get("question_class") else []
    if point.get("about"):
        parts.append(f"about: {point['about']}")
    if point.get("advice"):
        parts.append(f"advice: {point['advice']}")
    return "\n    " + " ".join(parts) if parts else ""


def _point_lines(points: list, more: int) -> list:
    out = [f"  {p['point_id']}  {p['vraag']}  (age {p['age']}, presented {p['presented']}x)" + _advice_line(p)
           + (f"\n    unknown: {p['unknown_reden']}" if p["unknown_reden"] else "")
           + (f"\n    {p['kopieerblok']}" if p["kopieerblok"] else "") for p in points]
    return out + ([f"  +{more} more"] if more else [])


def _source_lines(coverage) -> list:
    return [f"  bron {name}: unknown ({str(reden)[:inbox.REDEN_MAX]})" for name, reden in inbox.unknown_sources(coverage)]


def _render(data: dict) -> str:
    head = f"{data['project_id']}: {data['status']}" + (f" ({data['reason']})" if data["reason"] else "")
    return "\n".join([head] + _source_lines(data["coverage"]) + _point_lines(data["points"], data["more"]))


def _show_all(args) -> int:
    home = Path(args.home) if args.home else Path.home()
    data = inbox.show_all(home=home, registry_path=Path(args.registry) if args.registry else None, limit=args.limit)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True))
        return 0
    reg = data["registry"]
    lines = [f"registry: {reg['dekking']}" + (f" ({reg['reden']})" if reg["reden"] else "")]
    sto = data["store"]
    lines.append(f"store: {sto['dekking']}" + (f" ({sto['reden']})" if sto["reden"] else ""))
    for p in data["projects"]:
        total = "?" if p["open_total"] is None else p["open_total"]
        lines.append(f"{p['project_id']}: {p['dekking']}" + (f" ({p['reden']})" if p["reden"] else "") + f", open {total}")
        lines += _source_lines(p["sources"]) + _point_lines(p["points"], p["more"])
    print("\n".join(lines))
    return 0


def _targets(args, home: Path) -> list:
    """[(project_id, state_dir)] for --all (the one discovery of `vnx inbox --all`) or the single project."""
    return [(p["project_id"], home / ".vnx-data" / p["project_id"] / "state") if p["in_store"] else (p["project_id"], None)
            for p in inbox.discover_projects(home=home, registry_path=Path(args.registry) if args.registry else None)["projects"]]


def _audit(args, project_id: str, sdir, root) -> int:
    try:
        days = audit.parse_since(args.since)
    except ValueError as exc:
        print(f"vnx inbox: {exc}", file=sys.stderr)
        return 2
    now = args.now or None
    if args.all:
        results = audit.audit_all(home=Path(args.home) if args.home else Path.home(),
                                  registry_path=Path(args.registry) if args.registry else None, now=now, since_days=days)
    else:
        results = [audit.audit_project(project_id, state_dir=sdir, data_root=root, now=now, since_days=days)]
    print(json.dumps({"since_days": days, "projects": results}, indent=2, ensure_ascii=False, sort_keys=True)
          if args.json else audit.render(results))
    return audit.exit_code(results)


def _compact(args, project_id: str, sdir) -> int:
    now = inbox._parse(args.now) if args.now else None
    if args.all:
        home = Path(args.home) if args.home else Path.home()
        results = [oq.compact(pid, now=now, dry_run=args.dry_run, state_dir=sd) if sd is not None and sd.is_dir() else
                   {"project_id": pid, "status": "unknown", "reason": "geen state/", "line": None, "points": 0, "lines": 0}
                   for pid, sd in _targets(args, home)]
    else:
        results = [oq.compact(project_id, now=now, dry_run=args.dry_run, state_dir=sdir)]
    lines = [f"{r['project_id']}: " + (f"unknown ({r['reason']})" if r["status"] != "ok" else
             f"{'would remove' if args.dry_run else 'removed'} {r['points']} points, {r['lines']} lines") for r in results]
    print(json.dumps(results, indent=2, ensure_ascii=False, sort_keys=True) if args.json else "\n".join(lines))
    return 3 if any(r["status"] != "ok" for r in results) else 0


def _show(args, project_id: str, sdir, root) -> int:
    data = inbox.show(project_id, limit=args.limit, state_dir=sdir, data_root=root)
    if args.present and data["points"]:
        inbox.present(project_id, [p["point_id"] for p in data["points"]], kanaal=args.channel, sessie=args.sessie,
                      state_dir=sdir)
    print(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) if args.json else _render(data))
    return 0


def _decision_logdir(project_id: str):
    """(<checkout of the project>/daily-log, "") or (None, why not). Never the folder of the code."""
    from forge_project_target import PROJECT_MARKER, checkout_project_id, project_checkout_path
    checkout = project_checkout_path(project_id)
    if checkout is None:
        cwd = Path.cwd()
        marked = next((d for d in (cwd, *cwd.parents) if (d / PROJECT_MARKER).exists()), None)
        if marked is not None and checkout_project_id(marked) == project_id:
            checkout = marked
        if checkout is None:
            return None, (f"no checkout of project '{project_id}' is known (not in ~/.vnx/projects.json, no "
                          ".vnx-project-id with this id here); run `vnx init` in its checkout, the next "
                          "answer then writes it")
    elif (found := checkout_project_id(checkout)) != project_id:
        seen = f"carries project id '{found}'" if found else f"has no valid {PROJECT_MARKER}"
        return None, (f"registered path {checkout} {seen}, expected '{project_id}'; fix ~/.vnx/projects.json "
                      "or that marker, the next answer then writes it")
    return checkout / "daily-log", ""


def _register_exposed(logdir: Path) -> bool:
    """True when the register file sits in a git work tree and git does not say that it is ignored."""
    target = (logdir / "besluiten.ndjson").resolve()
    tree = next((d for d in target.parents if (d / ".git").exists()), None)
    if tree is None:
        return False
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    cmd = ["git", "-C", str(tree), "check-ignore", "-q", "--", str(target)]
    return subprocess.run(cmd, env=env, capture_output=True, timeout=30).returncode != 0


def _not_recorded(why: str) -> None:
    print(f"vnx inbox: decision not recorded: {why}", file=sys.stderr)


def _sync_decision(args, project_id: str, sdir, point_id: str) -> None:
    """Decision for the answer just recorded; a failure is named on stderr and never undoes the answer."""
    try:
        import besluiten_adapter
        logdir, why = (Path(args.logdir), "") if args.logdir else _decision_logdir(project_id)
        if logdir is None:
            return _not_recorded(why)
        if _register_exposed(logdir):
            return _not_recorded(f"git does not ignore {logdir}/besluiten.ndjson; this file must be ignored first "
                                 "(add it to .gitignore), the next answer then writes it")
        res = besluiten_adapter.sync_answers(project_id, logdir, state_dir=sdir)
    except Exception as exc:  # vnx-silent-except: the answer is recorded; the failure is named on stderr and in the index
        return _not_recorded(f"{type(exc).__name__}: {exc}")
    if res["written"] > 1:
        print(f"{res['written']} decisions written to {logdir}/besluiten.ndjson")
    if point_id in res["ids"]:
        print(f"decision {res['ids'][point_id]} in {logdir}/besluiten.ndjson")
    for pid, reason in res["refused"]:
        print(f"vnx inbox: decision refused for {pid}: {reason}", file=sys.stderr)


def _ask(args, project_id: str, sdir, root) -> None:
    line = qa.ask(project_id, bron=args.bron, ref=args.ref, vraag=args.vraag, sluit_bij=args.sluit_bij,
                  kopieerblok=args.kopieerblok, opened_by=args.opened_by, state_dir=sdir,
                  ceiling=args.ceiling, reason=args.reason, data_root=root,
                  question_class=args.question_class, advice=args.advice, about=args.about)
    print(f"point {line['point_id']} opened" if line else "point already open: nothing written")
    given = (("--class", args.question_class), ("--advice", (args.advice or "").strip()))
    missing = [flag for flag, value in given if not value]
    if line and missing:
        print(f"vnx inbox: warning: point opened without {' and '.join(missing)}", file=sys.stderr)


def main(argv: list) -> int:
    args = _parser().parse_args(argv)
    if args.all and (args.present or args.cmd not in (None, "audit", "compact") or args.project_id or args.state_dir or args.data_root):
        print("vnx inbox: --all only shows; ask, answer, push-due, --present and a project scope are per project", file=sys.stderr)
        return 2
    if args.all and args.cmd == "audit":
        return _audit(args, "", None, None)
    if args.all and args.cmd == "compact":
        return _compact(args, "", None)
    if args.all:  # lists every project itself: needs no current project
        return _show_all(args)
    project_id, sdir = args.project_id or resolve_project_id(), Path(args.state_dir) if args.state_dir else None
    root = Path(args.data_root) if args.data_root else (sdir.parent if sdir is not None else None)
    if args.cmd == "audit":
        return _audit(args, project_id, sdir, root)
    if args.cmd == "compact":
        return _compact(args, project_id, sdir)
    try:
        if args.cmd == "ask":
            _ask(args, project_id, sdir, root)
        elif args.cmd == "answer":
            line = qa.answer(project_id, args.point_id, quote=args.quote, vastgelegd_door=args.by, state_dir=sdir,
                             grant=args.grant)
            print(f"answer recorded for {line['point_id']}; the reader evaluates whether the point closes")
            if "grant" in line:
                print("grant: ceiling {ceiling} over {lines} measured lines at {head_sha}".format(**line["grant"]))
            _sync_decision(args, project_id, sdir, line["point_id"])
        elif args.cmd == "push-due":
            due = inbox.push_due(project_id, sessie=args.push_sessie, state_dir=sdir, data_root=root)
            if due:
                print(json.dumps(due, indent=2, ensure_ascii=False, sort_keys=True))
        else:
            return _show(args, project_id, sdir, root)
    except (qa.RefRefused, oq.QueueRefused) as exc:
        print(f"vnx inbox: {exc}", file=sys.stderr)
        return 2
    except oq.QueueUnreadable as exc:
        print(f"vnx inbox: ledger unreadable: {exc}", file=sys.stderr)
        return 78
    except OSError as exc:
        print(f"vnx inbox: ledger write failed ({type(exc).__name__}: {exc}); the point stays open", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
