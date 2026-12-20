"""B3-2 (OI-3437): where each round's blockers sit, for the cap tiebreaker's brief.

The tiebreaker names an intervention; without the file of every open blocker it can keep the
file that still blocks and remove the one that was solved. This module reads, read-only, the
codex blocking findings of one round's own head:

- the codex gate result (``results/pr-<n>-codex_gate.json``) when its ``commit_sha`` is the
  round's head (it holds only the latest head of a PR);
- else the round's own report (``report_path``): its ``- [BLOCKING] <message>`` lines. Those
  carry no structured location, so one is taken from the message when it names ``path:line``.

Anything else is ``locations unknown (<reason>)``, never an empty list. Every message is
masked (``secret_patterns.mask``) before it is cut to 160 characters, so a key is never half-cut
past the pattern.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

import secret_patterns

MESSAGE_CHARS = 160
MAX_PER_ROUND = 20
MAX_BLOCK_CHARS = 4000
_LOCATION_RE = re.compile(r"[\w./-]+\.\w+:\d+")
_BLOCKING_LINE_RE = re.compile(r"^- \[BLOCKING\] (.+)$", re.MULTILINE)

Finding = Tuple[str, str]  # (location, masked message)


def _masked(value: Any) -> str:
    """Every structured field passes here before it is rendered: masked, one line."""
    return " ".join(secret_patterns.mask(str(value)).split())


def _one(message: Any) -> str:
    return _masked(message)[:MESSAGE_CHARS]


def _from_result(data: Any) -> Optional[List[Finding]]:
    items = data.get("blocking_findings") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    out: List[Finding] = []
    for item in items:
        if not isinstance(item, dict):
            return None
        path = str(item.get("file_path") or "").strip()
        line = item.get("line")
        where = f"{path}:{line}" if path and line not in (None, "", 0) else (path or "location not recorded")
        out.append((_masked(where), _one(item.get("message", ""))))
    return out


def _from_report(path: str) -> Tuple[Optional[List[Finding]], str]:
    if not path:
        return None, "no report path"
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "report missing"
    except (OSError, UnicodeDecodeError):
        return None, "report unreadable"
    out: List[Finding] = []
    for message in _BLOCKING_LINE_RE.findall(text):
        masked = _masked(message)  # the location is taken from the masked text, never the raw one
        found = _LOCATION_RE.search(masked)
        out.append((found.group(0) if found else "location not recorded", masked[:MESSAGE_CHARS]))
    return out, ""


def round_findings(line: Any, result: Any, result_problem: str) -> Tuple[Optional[List[Finding]], str]:
    """``(findings, "")`` for one round's own head, or ``(None, reason)``."""
    if line.blocking_count == 0:
        return [], ""
    if result_problem:
        got, why = None, result_problem
    elif not isinstance(result, dict) or not str(result.get("commit_sha") or "").strip():
        got, why = None, "result names no head"
    elif result["commit_sha"] == line.head_sha:
        got = _from_result(result)
        why = "" if got is not None else "unreadable"
        if got is not None and len(got) != line.blocking_count:
            why = f"result lists {len(got)} of {line.blocking_count} blockers"
            got = None
    else:
        got, why = None, f"stale: result is for head {str(result['commit_sha'])[:12]}"
    if got is not None:
        return got, ""
    report, report_why = _from_report(line.report_path)
    if report is None:
        return None, f"{why}; {report_why}" if why != "unreadable" else why
    if len(report) != line.blocking_count:
        return None, f"{why}; report lists {len(report)} of {line.blocking_count} blockers"
    return report, ""


def load_result(results_dir: Path, pr_number: int) -> Tuple[Any, str]:
    """The codex gate result of the PR, or ``(None, reason)``."""
    try:
        return json.loads((Path(results_dir) / f"pr-{pr_number}-codex_gate.json").read_text(encoding="utf-8")), ""
    except FileNotFoundError:
        return None, "result missing"
    except (OSError, ValueError):
        return None, "unreadable"


def locations_block(
    rows: List[Tuple[Any, Optional[List[Finding]], str]], disarm: Callable[[str], str],
) -> str:
    """One text per round: its findings (20 at most) or why they are unknown; 4000 characters at most."""
    out: List[str] = []
    for line, findings, reason in rows:
        if findings is None:
            out.append(f"    locations unknown ({disarm(reason)})")
            continue
        for where, message in findings[:MAX_PER_ROUND]:
            out.append(f"    - {disarm(where)}: {disarm(message)}")
        if len(findings) > MAX_PER_ROUND:
            out.append(f"    {len(findings) - MAX_PER_ROUND} more not shown")
    return "\n".join(out)
