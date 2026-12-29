"""How much investigation a gate run actually did (OI-1485).

A gate result record says the gate ran. It did not say whether the gate
LOOKED. Measured on PR #1707: two codex_gate runs on the same head sha
(00e64792) under the same contract_hash (088a30754169bb91) — the same
instruction over the same diff — produced

    run A   14s    0 shell calls    18219 input tokens   0 findings
    run B  227s   16 shell calls   239992 input tokens   1 real defect

and run A's own residual_risk said what had happened: "The review is limited
to the provided diff." Across the twelve gate runs of that day the normal
range is 5-42 shell calls and 86k-2.5M input tokens, so run A is two orders
below the floor of the distribution, not the low end of it.

The acceptance gap is that all seven headless-review invariants hold for run A
exactly as they hold for run B: request record present, execution completed,
result record present, contract_hash non-empty and matching, report_path
non-empty, report file on disk, and JSON and report agreeing. Nothing in that
list asks whether the gate did any work, so a PASS from a run that read only
the diff is indistinguishable from a PASS from a run that read the tree and
ran the tests. It was caught only because 14 seconds stood out beside 150.

The shape of the two runs, from the event stream both of them emitted::

    degenerate  item.completed: {agent_message: 1}
    real        item.completed: {command_execution: 16, agent_message: 1}

An ``agent_message`` is the verdict itself; emitting one is not evidence of
anything. What separates the two is whether the run took a single
investigative action. That is the floor this module measures against, and it
is deliberately the weakest possible one: not "enough" investigation, just
some.
"""
from __future__ import annotations

import json
import logging
import re
import shlex
import unicodedata
from dataclasses import asdict, dataclass, fields, replace
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# The floor is 1, not a percentile of the observed distribution. A threshold
# tuned to look like normal runs would need re-tuning whenever the fleet's
# habits change, and would start rejecting honest small reviews. "Took at
# least one action" needs no tuning and rejects only the degenerate shape.
MIN_INVESTIGATIVE_ACTIONS = 1

# Item types are classified from two explicit sets, with a third bucket for
# anything in neither. An earlier version listed only the message types and
# counted EVERYTHING else as investigative, so that a new tool type would count
# on the day it appeared. That reasoning is right for tools and exactly wrong
# for messages: a message alias this module does not know — codex also emits
# `assistant_message` and `output_text` in some versions — would have been
# counted as work, and a run that took zero tools while emitting one would have
# cleared the floor. The permissive default has to sit where being wrong is
# safe, and for a degeneracy check that is nowhere.
#
# Measured across 348 headless reports in this store: `command_execution`
# (3854), `agent_message` (736), `file_change` (56), `web_search` (8). Nothing
# else appears, so the sets below are the observed vocabulary plus the aliases
# codex is known to emit elsewhere.
_INVESTIGATIVE_ITEM_TYPES = frozenset({
    "command_execution",
    "file_change",
    "web_search",
    "mcp_tool_call",
    "patch_apply",
})
_MESSAGE_ITEM_TYPES = frozenset({
    "agent_message",
    "assistant_message",
    "output_text",
    "reasoning",
    "todo_list",
    "error",
})

# Where the reviewed diff came from. Only a local diff (OI-3312) is written; a
# record without the field reads as ``gh pr diff``.
DIFF_SOURCE_GH = "gh_pr_diff"
DIFF_SOURCE_LOCAL = "local_irreversible_delete"


def _diff_source(record: Dict[str, Any]) -> str:
    """The recorded source; a present but unrecognised value is never read as gh."""
    value = record.get("diff_source", DIFF_SOURCE_GH)
    return value if value in (DIFF_SOURCE_GH, DIFF_SOURCE_LOCAL) else "unknown"


# Commands whose point is to get file content in front of the model.
_FILE_READ_RE = re.compile(r"\b(sed|cat|head|tail|less|rg|grep|awk|find|ls)\b")

# OI-3542: what the test runs of the reviewer gave. A report, never a finding.
_SUMMARY_LINE_RE = re.compile(
    r"^(?:=+ )?(no tests ran|\d+ [a-z ]+?(?:, \d+ [a-z ]+?)*) in \d+(?:\.\d+)?s(?: \([^)]*\))?(?: =+)?$")
_NOT_PASSED_RE = re.compile(r"^(?:FAILED|ERROR) (?=\S)(.+?)(?: - .*)?$")
# A command that starts with one of these, or has such a flag, mentions pytest without running tests.
_NOT_A_RUNNER = frozenset("cat rg grep sed head tail less awk find ls echo printf git gh pip which wc".split())
_NOT_A_RUN_FLAGS = frozenset({"--version", "--help", "--collect-only", "--co"})


def _runs_pytest(command: str) -> bool:
    lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer) + [";"]
    except ValueError:  # unbalanced quoting: fall back to plain words
        tokens = command.split() + [";"]
    words: list = []
    for token in tokens:
        if " " in token and words[-1:] in (["-c"], ["-lc"]):
            if _runs_pytest(token):
                return True
        elif not set(token) <= set(";&|()"):
            if words or not re.match(r"\w+=", token):
                words.append(token)
            continue
        names = [word.rsplit("/", 1)[-1] for word in words]
        if {"pytest", "py.test"}.intersection(names) and names[0] not in _NOT_A_RUNNER:
            if not _NOT_A_RUN_FLAGS.intersection(words):
                return True
        words = []
    return False


def _test_run(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not _runs_pytest(str(item.get("command") or "")):
        return None
    lines = re.sub(r"\x1b\[[0-9;]*m", "", str(item.get("aggregated_output") or "")).splitlines()
    summaries = [m.group(1) for line in lines if (m := _SUMMARY_LINE_RE.match(line.rstrip()))]
    run: Dict[str, Any] = {"summary": bool(summaries)}
    if isinstance(item.get("exit_code"), int):
        run["exit_code"] = item["exit_code"]
    if not summaries:
        return run
    run.update(passed=0, failed=0, errors=0, skipped=0)
    for number, word in re.findall(r"(\d+) (passed|failed|errors?|skipped)\b", ", ".join(summaries)):
        run["errors" if word == "error" else word] += int(number)
    start = next((i for i, line in enumerate(lines) if "short test summary info" in line), 0)
    nodes = [
        "".join(c for c in m.group(1) if not unicodedata.category(c).startswith("C"))[:200]
        for line in lines[start:] if (m := _NOT_PASSED_RE.match(line))
    ]
    run["not_passed"] = list(dict.fromkeys(nodes))[:10]
    return run


def _is_red(run: Dict[str, Any]) -> bool:
    # A record without an exit code is judged on its summary alone.
    code = run.get("exit_code", 0)
    return not run["summary"] or bool(run["failed"] or run["errors"]) or not (type(code) is int and code == 0)


def _exit_text(runs: list, total: Dict[str, int]) -> str:
    """The exit code that alone makes a run red. 5 is pytest's ``no tests ran``, which the words say."""
    if total["failed"] or total["errors"]:
        return ""
    codes = sorted({str(r["exit_code"]) for r in runs
                    if _is_red(r) and not (r["exit_code"] == 5 and not total["passed"])})
    return f" (exit {', '.join(codes)})" if codes else ""


def _capped_runs(runs: list) -> Dict[str, Any]:
    dropped = runs[:-10]
    return {"test_runs": tuple(runs[-10:]), "test_runs_omitted": len(dropped),
            "test_runs_omitted_red": sum(map(_is_red, dropped))}


def _group_text(red: Optional[bool], runs: list, shown: list) -> str:
    if red is None:
        codes = sorted({str(r["exit_code"]) for r in runs if "exit_code" in r})
        exits = f" (exit {', '.join(codes)})" if codes else ""
        return f"{len(runs)} run{'s' if len(runs) > 1 else ''} without a result{exits}"
    total = {key: sum(r[key] for r in runs) for key in ("passed", "failed", "errors", "skipped")}
    words = [f"{total[k]} {k}" for k in ("passed", "failed") if total[k]]
    if total["errors"]:
        words.append(f"{total['errors']} error{'s' if total['errors'] > 1 else ''}")
    if not words:
        words = [f"{total['skipped']} skipped" if total["skipped"] else "no tests ran"]
    nodes = [n for r in runs for n in r["not_passed"]][:3 - len(shown)]
    shown.extend(nodes)
    return ", ".join(words) + (f" ({', '.join(nodes)})" if nodes else "") + _exit_text(runs, total)


def reviewer_tests(depth: "ExecutionDepth") -> tuple:
    """The one sentence every place shows and whether it needs attention; ``("", False)`` if unmeasured."""
    runs = depth.test_runs
    if runs is None:
        return "", False
    if not runs:
        return "reviewer tests: none run", True
    try:
        groups: list = []  # neighbouring green runs, and runs without a result, read as one
        for run in runs:
            red = _is_red(run) if run["summary"] else None
            if groups and not red and groups[-1][0] is red:
                groups[-1][1].append(run)
            else:
                groups.append((red, [run]))
        shown: list = []
        text = ", then ".join(_group_text(red, group, shown) for red, group in groups)
        passed = sum(r.get("passed", 0) for r in runs)
        if not passed and any(r["summary"] for r in runs):
            text = f"NONE PASSED, {text}"
        if depth.test_runs_omitted:
            text += (f"; {depth.test_runs_omitted} earlier run(s) not shown "
                     f"({depth.test_runs_omitted_red} not green)")
        attention = not passed or bool(depth.test_runs_omitted_red) or any(map(_is_red, runs))
    except (KeyError, TypeError, ValueError):
        return "reviewer tests: unreadable in the record", True
    return f"reviewer tests: {text}", attention


@dataclass(frozen=True)
class ExecutionDepth:
    """What a gate run did, as opposed to what it concluded.

    ``parsed`` is the field that decides whether the rest means anything. A
    stream this module does not recognise yields ``parsed=False`` and zeros,
    and zeros that mean "not measured" must never be read as zeros that mean
    "did nothing" — that is the difference between an unmeasured gate and a
    degenerate one, and collapsing it would fail every gate whose lane emits
    no event stream. Only codex_gate emits one today.

    ``mode`` distinguishes the TWO shapes this dataclass now carries (OI-1618):
    ``"agentic"`` (the tool-call stream above, measured by
    :func:`measure_execution_depth`) and ``"single_shot"`` (a one-shot API
    lane, or legacy prompt-only coverage, measured by :func:`single_shot_depth`).
    ``investigative_actions``/``shell_calls``/``files_read``/
    ``agent_messages``/``unrecognised_item_types`` only ever mean anything in
    agentic mode. One dataclass, not two, so
    :func:`gate_recorder.record_terminal_result` can hold every terminal
    writer to the same requirement without knowing which lane produced the
    measurement.

    ``diff_chars``/``diff_truncated``/``diff_limit``/``truncated_files``
    describe the diff the gate was handed, on every mode (OI-1851, see
    :func:`with_diff_coverage`). ``diff_source`` names where that diff came
    from; with ``local_irreversible_delete`` deleted files are header only.
    ``diff_measured`` separates a measured ``diff_chars`` of 0 from the default.

    ``cache_read_tokens`` is the cached part of ``input_tokens`` when the
    stream reported it (codex's ``turn.completed`` ``cached_input_tokens``,
    OI-2407), and ``None`` when it did not. ``input_tokens`` includes the
    cached part wherever the lane reports one — codex's accounting counts
    cached input inside input — so the two are carried separately and never
    collapsed: a consumer that needs the uncached part subtracts, and a
    consumer that only has ``input_tokens`` must not assume it is uncached.
    """

    parsed: bool = False
    mode: str = "agentic"
    investigative_actions: int = 0
    shell_calls: int = 0
    files_read: int = 0
    agent_messages: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: Optional[int] = None
    unrecognised_item_types: tuple = ()
    diff_chars: int = 0
    diff_truncated: bool = False
    diff_limit: int = 0
    truncated_files: tuple = ()
    diff_source: str = DIFF_SOURCE_GH
    # ``None``: not measured (no event stream, or a record from before OI-3542).
    test_runs: Optional[tuple] = None
    test_runs_omitted: int = 0
    test_runs_omitted_red: int = 0
    diff_measured: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """JSON-shaped dict: ``unrecognised_item_types`` normalizes to a list.

        ``diff_source`` is left out when it is ``gh_pr_diff``, the reading of
        an absent field. Any other value, ``unknown`` included, is kept.
        ``diff_measured`` is left out when it is not set.

        ``asdict()`` alone preserves the field's tuple type. JSON has no tuple
        type, so a round trip through disk (write, then ``json.loads`` it back)
        already turns it into a list -- normalizing here means the in-memory
        dict a caller stamps onto its own payload (record_terminal_result does
        exactly this) agrees with what a reader gets back from the file,
        instead of silently disagreeing only on this one field's type.
        """
        data = asdict(self)
        if data["diff_source"] == DIFF_SOURCE_GH:
            del data["diff_source"]
        if not data["diff_measured"]:
            del data["diff_measured"]
        if data["test_runs"] is None:
            del data["test_runs"], data["test_runs_omitted"], data["test_runs_omitted_red"]
        else:
            data["test_runs"] = list(data["test_runs"])
        data["unrecognised_item_types"] = list(data["unrecognised_item_types"])
        data["truncated_files"] = list(data["truncated_files"])
        return data


def _token_count(value: Any) -> Optional[int]:
    """A reported token count, or ``None``: a missing, malformed or negative count is not a zero."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _usage_counts(event: Dict[str, Any]) -> tuple:
    """Input, output and cached tokens of one ``turn.completed`` event.

    Codex reports the cached part of the input separately
    (``cached_input_tokens``, OI-2407). It is carried as its own count so a
    consumer can tell "0 cached" from "not reported": a missing or malformed
    count stays ``None``, never 0.
    """
    usage = event.get("usage")
    if not isinstance(usage, dict):
        return 0, 0, None
    return (
        _token_count(usage.get("input_tokens")) or 0,
        _token_count(usage.get("output_tokens")) or 0,
        _token_count(usage.get("cached_input_tokens")),
    )


def measure_execution_depth(stdout: str) -> ExecutionDepth:
    """Count what the run did, from the event stream it emitted.

    Never raises: an unparseable or absent stream is a measurement this
    module could not make, not a gate failure. A malformed line is skipped
    rather than aborting the count, because a truncated stream still carries
    evidence about the part that did arrive — and a malformed token count
    counts as unmeasured (0 for the totals, ``None`` for the cached part),
    never as an invented zero.
    """
    if not stdout:
        return ExecutionDepth()

    recognised = False
    investigative = shell = reads = messages = 0
    unrecognised: set = set()
    input_tokens = output_tokens = 0
    cache_read_tokens: Optional[int] = None
    seen_items: set = set()
    test_runs: list = []

    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type in {"thread.started", "turn.started", "item.started",
                          "item.completed", "turn.completed"}:
            recognised = True

        if event_type == "item.completed":
            item = event.get("item")
            if not isinstance(item, dict):
                continue
            item_id = item.get("id")
            if item_id is not None and item_id in seen_items:
                continue
            if item_id is not None:
                seen_items.add(item_id)
            item_type = item.get("type")
            if item_type in _MESSAGE_ITEM_TYPES:
                messages += 1
                continue
            if item_type not in _INVESTIGATIVE_ITEM_TYPES:
                unrecognised.add(str(item_type))
                continue
            investigative += 1
            if item_type == "command_execution":
                shell += 1
                if _FILE_READ_RE.search(str(item.get("command") or "")):
                    reads += 1
                if run := _test_run(item):
                    test_runs.append(run)
        elif event_type == "turn.completed":
            used_in, used_out, cached = _usage_counts(event)
            input_tokens += used_in
            output_tokens += used_out
            if cached is not None:
                cache_read_tokens = (cache_read_tokens or 0) + cached

    if not recognised:
        return ExecutionDepth()

    return ExecutionDepth(
        parsed=True,
        **_capped_runs(test_runs),
        mode="agentic",
        investigative_actions=investigative,
        shell_calls=shell,
        files_read=reads,
        agent_messages=messages,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        unrecognised_item_types=tuple(sorted(unrecognised)),
    )


_DIFF_FILE_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$", re.MULTILINE)


def diff_coverage(diff_text: str, max_chars: int) -> Dict[str, Any]:
    """The coverage fields of :class:`ExecutionDepth` for a diff capped at
    ``max_chars`` (OI-1851): full post-strip size, whether the raw text exceeds
    the cap (the test ``gate_prompt.wrap_untrusted_diff`` cuts on), the cap
    (0 = uncapped), and every file whose section does not end inside the cap.
    """
    text = diff_text or ""
    truncated = max_chars > 0 and len(text) > max_chars
    files: list = []
    if truncated:
        headers = list(_DIFF_FILE_HEADER_RE.finditer(text))
        for index, match in enumerate(headers):
            end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
            if end > max_chars:
                files.append(match.group(2))
    return {
        "diff_chars": len(text.strip()),
        "diff_truncated": truncated,
        "diff_limit": max(max_chars, 0),
        "truncated_files": files,
    }


def prompt_diff_chars(coverage: Any) -> int:
    """How much of the diff a :func:`diff_coverage` record says entered the
    prompt (OI-2066): the full size, or the cap when the diff was cut. The
    harness-lane deadline is sized on this. A missing or malformed record
    counts as 0 — the deadline then stays at its base.
    """
    if not isinstance(coverage, dict):
        return 0
    try:
        chars = int(coverage.get("diff_chars") or 0)
        limit = int(coverage.get("diff_limit") or 0)
    except (TypeError, ValueError):
        return 0
    return min(chars, limit) if limit > 0 else chars


def with_diff_coverage(depth: ExecutionDepth, coverage: Any) -> ExecutionDepth:
    """Stamp a :func:`diff_coverage` result onto any depth (OI-1851). A
    non-dict ``coverage`` (no diff in hand) leaves ``depth`` unmeasured."""
    if not isinstance(coverage, dict):
        return depth
    return replace(
        depth,
        diff_chars=int(coverage.get("diff_chars") or 0),
        diff_truncated=bool(coverage.get("diff_truncated")),
        diff_limit=int(coverage.get("diff_limit") or 0),
        truncated_files=tuple(coverage.get("truncated_files") or ()),
        diff_source=_diff_source(coverage),
        diff_measured=coverage.get("diff_chars") is not None,
    )


def coverage_gap(depth: ExecutionDepth) -> str:
    """Why this run's verdict does not cover the whole diff, or ``""`` (OI-1851).

    Only MEASURED reading closes the gap: an agentic run with a parsed tool
    stream (no unrecognised item types) and at least one file read per cut
    file. A count, not a path match: the stream does not name what a
    ``sed``/``rg`` touched in a form worth trusting. A single-shot run never
    closes it (the prompt is all it saw), nor does ``parsed: false``.
    """
    if not depth.diff_truncated:
        return ""
    needed = max(1, len(depth.truncated_files))
    if (
        depth.parsed
        and depth.mode == "agentic"
        and not depth.unrecognised_item_types
        and depth.files_read >= needed
    ):
        return ""
    shown = list(depth.truncated_files[:10])
    more = len(depth.truncated_files) - len(shown)
    files = ", ".join(shown) + (f" (+{more} more)" if more > 0 else "")
    return (
        f"diff of {depth.diff_chars} chars was cut at {depth.diff_limit} chars in the "
        f"gate prompt; {len(depth.truncated_files)} file(s) seen partially or not at all"
        f"{': ' + files if files else ''}; the run did not demonstrably read the rest "
        f"itself (parsed={depth.parsed}, mode={depth.mode}, files_read={depth.files_read})"
    )


def single_shot_depth(
    diff_chars: int,
    diff_truncated: bool,
    *,
    diff_limit: int = 0,
    truncated_files: tuple = (),
) -> ExecutionDepth:
    """Prompt-only depth (OI-1618), without a measurement of tool activity.

    Kimi reviews only the diff. The standalone GLM entry point retains this
    conservative coverage metric even with tools enabled (OI-3084): it cannot
    claim that tool reads covered omitted files without measuring those reads.
    Degeneracy here asks whether the prompt's diff carried anything at all.

    ``diff_chars`` is the caller's own post-strip length (``len(diff.strip())``),
    not the raw byte count — :func:`is_degenerate` trusts this value directly
    rather than re-deriving it, so the "0 chars after strip" rule lives in one
    place (the caller that already has the raw text) instead of two.
    ``diff_truncated`` records whether the gate's own configured diff-char cap
    (OI-1874: ``gate_lane_contract.max_diff_chars``, per gate) fired; it is
    never treated as degenerate on its own (see
    :func:`is_degenerate`), but a truncated single-shot run can never close
    its own :func:`coverage_gap` (OI-1851).
    """
    return ExecutionDepth(
        parsed=True,
        mode="single_shot",
        diff_chars=diff_chars,
        diff_truncated=diff_truncated,
        diff_limit=diff_limit,
        truncated_files=tuple(truncated_files),
    )


def from_dict(data: Any) -> ExecutionDepth:
    """Reconstruct an :class:`ExecutionDepth` from its own ``to_dict()`` output.

    Used to carry a depth measurement FORWARD without re-measuring — a
    re-anchored verdict (``gate_reanchor_cli.py``) reviewed nothing new, so it
    takes the ORIGINAL run's depth rather than manufacturing a fresh one
    (OI-1618), exactly as it already carries the original verdict forward.

    Anything that is not a dict, or a dict with no recognisable fields (a
    record written before this module tracked ``execution_depth`` at all),
    reconstructs to the default ``parsed=False`` depth — which
    :func:`is_degenerate` always reads as "not measured", never as
    "degenerate". That is the same never-guess-on-absence rule this module
    already applies to a stream it cannot parse; a stale record must not be
    retroactively held to a floor it was never measured against.
    """
    if not isinstance(data, dict):
        return ExecutionDepth()
    known = {f.name for f in fields(ExecutionDepth)}
    kwargs = {k: v for k, v in data.items() if k in known}
    kwargs["diff_source"] = _diff_source(data)
    for tuple_field in ("unrecognised_item_types", "truncated_files"):
        if kwargs.get(tuple_field) is not None:
            kwargs[tuple_field] = tuple(kwargs[tuple_field])
    runs = kwargs.get("test_runs")
    if runs is not None:  # a malformed value stays visible as unreadable
        kwargs["test_runs"] = tuple(runs) if isinstance(runs, (list, tuple)) else (None,)
    try:
        return ExecutionDepth(**kwargs)
    except TypeError:
        return ExecutionDepth()


def is_degenerate(depth: ExecutionDepth) -> bool:
    """True when the run had nothing to review, or took no single action.

    A diff that was measured and is empty is degenerate in every mode (OI-3801).
    Otherwise False whenever the depth was not measured. A gate whose lane emits no
    event stream must keep working exactly as before: this check exists to
    stop a measured emptiness from being accepted, not to demand that every
    lane become measurable first.

    Single-shot mode (OI-1618) asks a different question than agentic mode:
    there are no tool calls to count, so degeneracy is EXCLUSIVELY an empty
    diff (0 characters after strip). Truncation is a fact about size, never
    about content, and is never degenerate on its own — a diff capped at the
    gate's own configured limit still handed the model real material to review.
    """
    if depth.diff_measured and depth.diff_chars == 0:
        return True
    if not depth.parsed:
        return False
    if depth.mode == "single_shot":
        return depth.diff_chars == 0
    if depth.unrecognised_item_types:
        # The stream carried an item type this module cannot classify, so the
        # action count is a floor and not a measurement. Refusing on it would
        # be refusing on something not measured, which is the one thing this
        # check must never do.
        return False
    return depth.investigative_actions < MIN_INVESTIGATIVE_ACTIONS


def degenerate_detail(depth: ExecutionDepth) -> str:
    """The human-readable why, carried into the result record's reason_detail."""
    if depth.mode != "single_shot" and depth.diff_measured and depth.diff_chars == 0:
        return "the diff was empty (0 characters after strip); a verdict on it is not gate evidence"
    if depth.mode == "single_shot":
        return (
            f"single-shot gate reviewed a diff of {depth.diff_chars} character(s) "
            f"after strip (diff_truncated={depth.diff_truncated}) — a verdict "
            "reached against an empty diff is not gate evidence"
        )
    return (
        f"the run produced {depth.agent_messages} message(s) and "
        f"{depth.investigative_actions} investigative action(s) "
        f"(minimum {MIN_INVESTIGATIVE_ACTIONS}); "
        f"{depth.shell_calls} shell call(s), {depth.files_read} file read(s), "
        f"{depth.input_tokens} input tokens — a verdict reached without "
        f"looking at anything beyond the prompt is not gate evidence"
    )


__all__ = [
    "ExecutionDepth",
    "MIN_INVESTIGATIVE_ACTIONS",
    "coverage_gap",
    "degenerate_detail",
    "diff_coverage",
    "from_dict",
    "with_diff_coverage",
    "is_degenerate",
    "measure_execution_depth",
    "reviewer_tests",
    "single_shot_depth",
]
