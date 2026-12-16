#!/usr/bin/env python3
"""Count the permission prompts an operator answered, per project and reasonCode, from Claude Code transcripts."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

USER_OUTCOMES = {"user_temporary": "approved", "user_permanent": "approved", "user_reject": "rejected"}
AUTOMATIC_SOURCES = frozenset(("config", "hook", "classifier"))


def _field(key, *holders):
    """(present, value) from the first holder that has the key."""
    for holder in holders:
        if isinstance(holder, dict) and key in holder:
            return True, holder[key]
    return False, None


def _blocks(record, kind):
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in (content if isinstance(content, list) else []) if isinstance(b, dict) and b.get("type") == kind]


def _records(path, problems):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        problems["unreadable_file"] += 1
        return
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if isinstance(record, dict):
            yield record
        else:
            problems["malformed_json"] += 1


def _outcome(decision, kind, problems):
    """approved or rejected for a proven operator answer; None otherwise, with a problem unless it is automatic."""
    if not isinstance(decision, dict):
        problems["malformed_permission_decision"] += 1
        return None
    source = decision.get("source")
    if isinstance(source, str) and source.startswith("user"):
        if source not in USER_OUTCOMES:
            problems["unknown_user_source"] += 1
        return USER_OUTCOMES.get(source)
    if kind == "user-rejected":
        problems["unproven_user_rejection"] += 1
    elif not isinstance(source, str) or source not in AUTOMATIC_SOURCES:
        problems["unknown_source"] += 1
    return None


def _in_window(value, cutoff, problems):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) >= cutoff
    except (AttributeError, TypeError, ValueError):
        problems["bad_timestamp"] += 1
        return False


def _answers(path, cutoff, problems):
    """(tool_use_id, outcome, reasonCode, tool, input) per operator answer in one transcript."""
    uses = {}
    for record in _records(path, problems):
        if record.get("type") == "assistant":
            uses.update({b["id"]: b for b in _blocks(record, "tool_use") if isinstance(b.get("id"), str)})
        if record.get("type") != "user":
            continue
        for block in _blocks(record, "tool_result"):
            holders = (block, record, record.get("toolUseResult"))
            present, decision = _field("permissionDecision", *holders)
            if not present or not _in_window(record.get("timestamp"), cutoff, problems):
                continue
            outcome = _outcome(decision, _field("toolDenialKind", *holders)[1], problems)
            if outcome is None:
                continue
            tool_id = block.get("tool_use_id")
            use = uses.get(tool_id) if isinstance(tool_id, str) else None
            if use is None:
                problems["no_matching_tool_use"] += 1
                use = {}
            code = decision.get("reasonCode")
            yield (tool_id, outcome, code if isinstance(code, str) and code else "(none)",
                   str(use.get("name") or "(unknown)"), use.get("input"))


def _detail(tool_input):
    data = tool_input if isinstance(tool_input, dict) else {}
    value = data.get("command") or data.get("file_path") or json.dumps(dict(sorted(data.items())))
    return " ".join(str(value).split())[:120]


def build_report(folders, days, with_examples):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    counts, questions, problems, examples, seen = Counter(), Counter(), Counter(), [], set()
    for folder in folders:
        for path in sorted(folder.glob("*.jsonl")):
            for tool_id, outcome, code, tool, tool_input in _answers(path, cutoff, problems):
                ident = (folder.name, tool_id)
                if isinstance(tool_id, str) and ident in seen:  # a resumed session repeats its earlier records
                    continue
                seen.add(ident)
                if tool == "AskUserQuestion":
                    questions[folder.name] += 1
                    continue
                counts[(folder.name, code, outcome)] += 1
                if with_examples:
                    examples.append({"project": folder.name, "reasonCode": code, "outcome": outcome,
                                     "tool": tool, "detail": _detail(tool_input)})
    prompts = [{"project": p, "reasonCode": c, "outcome": o, "count": n} for (p, c, o), n in sorted(counts.items())]
    return {"days": days, "prompts": prompts, "ask_user_question": dict(questions),
            "problems": dict(problems), "examples": examples}


def render(report):
    lines = [f"Permission prompts answered by the operator, last {report['days']} days", "",
             "| project | reasonCode | outcome | count |", "|---|---|---|---:|"]
    lines += [f"| {p['project']} | {p['reasonCode']} | {p['outcome']} | {p['count']} |" for p in report["prompts"]]
    lines += ["", f"total prompts: {sum(p['count'] for p in report['prompts'])}",
              f"AskUserQuestion (questions, not prompts): {sum(report['ask_user_question'].values())}"]
    lines += [f"problem {name}: {n}" for name, n in sorted(report["problems"].items())]
    lines += [f"- {e['project']} {e['reasonCode']} {e['outcome']} {e['tool']}: {e['detail']}" for e in report["examples"]]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / ".claude" / "projects")
    parser.add_argument("--pattern", default="*", help="glob on the project directory names, e.g. '*terminals-T0'")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--examples", action="store_true", help="name the tool and command or path per prompt")
    args = parser.parse_args(argv)
    try:
        names = {p.name for p in args.root.iterdir() if p.is_dir()}  # raises where glob would return nothing
        folders = sorted(p for p in args.root.glob(args.pattern) if p.parent == args.root and p.name in names)
    except (OSError, ValueError) as exc:
        print(f"cannot read {args.root}: {exc}", file=sys.stderr)
        return 2
    if not folders:
        print(f"no project directory under {args.root} matches {args.pattern!r}", file=sys.stderr)
        return 2
    try:
        report = build_report(folders, args.days, args.examples)
    except OSError as exc:
        print(f"cannot read a project directory: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if args.json else render(report))
    return 1 if report["problems"].get("unreadable_file") else 0


if __name__ == "__main__":
    sys.exit(main())
