#!/usr/bin/env python3
"""T0 context guard — enforce the 500K rotation rule on a T0 orchestrator session.

Operator decision 2026-09-25: at 500K context a T0 MUST rotate to a fresh session. Work in
flight may be finished; nothing new is started. A running /goal carries over to the successor.

Registered on UserPromptSubmit, PreToolUse and Stop. T0 only. A session is guarded when all
three rules hold (``guarded_root``, plan t0-guard-gebruikersniveau), and is a silent
no-op otherwise:

  1. a VNX project with a T0: the root of the session (``hook_coverage.session_project_root``:
     the payload ``cwd`` first, and only when that yields no rule-1 root
     ``CLAUDE_PROJECT_DIR``) is the nearest directory holding a ``.git`` entry, found without
     starting git, with a ``.vnx-project-id`` whose first line is non-empty and
     ``.claude/terminals/T0/CLAUDE.md``, outside ``.vnx-data/worktrees/``;
  2. the T0 by convention: the identity check the T0 rotation safety net uses
     (``_is_t0_session`` below). A side session opts out with
     ``VNX_TERMINAL=<name>``;
  3. attended: not ``CLAUDE_CODE_ENTRYPOINT=sdk-*`` and not ``VNX_WORKER_SCOPED=1``. Measured
     in a hook's own environment on 2026-10-16: a ``claude -p`` started by the T0 carries
     ``sdk-cli`` (and inherits the T0's ``TMUX_PANE``), the interactive T0 carries ``cli``.

User scope. Registered at user level the guard is started with ``VNX_HOOK_SCOPE=user``
(``scripts/hooks/vnx_hook_shim.sh``). It then stays silent for an event, or a PreToolUse tool,
that the project's own settings already cover (``hook_coverage.coverage``), so the guard never
runs twice. Covered means a registration that decides: it runs the guard in the foreground at
project scope, in a project Claude Code trusts. Anything less (``unknown`` included) and the
user-level call decides. A project-scope call never skips.

Time. A hook has 10 s. On its decision path the guard starts no subprocess: rule 1 walks to the
nearest ``.git`` instead of asking git, and the rotation state is resolved from the root rule 1
found, whose ``.vnx-project-id`` is known to be readable.

Bands (``scripts/lib/t0_context_budget.py``, thresholds from the config registry, read for the session's project):

  < WARN              nothing.
  >= WARN   (400K)    UserPromptSubmit adds context: the size, "wind down, prepare the rotation".
  >= FORCE  (500K)    rotation is pending.
                      PreToolUse denies STARTING new work (``BLOCKED_STARTS`` below).
                      UserPromptSubmit refuses a new ``/goal``.
                      Stop blocks the end of the turn once: finish what runs to a boundary,
                      start nothing, then run the rotate flow.
  >= HARD   (600K)    Stop demands the rotation now, work in flight included; the handoff
                      carries that work over.

After any compaction, until ``daily-log/handoff.md`` was read again (``scripts/lib/compaction_brief.py``),
in every band: PreToolUse denies the same starts, UserPromptSubmit adds the request and refuses a new
``/goal``, Stop blocks once. What a band says at the same event comes first.

PreCompact, before the bands: ``scripts/lib/compaction_gate.py`` decides whether the compaction goes
through. Allowed: a ``t0_compaction_allowed`` receipt, then the instruction for the summary as plain
text. Held: the block answer, without a receipt, because Claude Code asks again at every request. No
settings file registers this event yet.

Loop protection. The Stop block fires at most once per turn: Claude Code sets
``stop_hook_active`` on the stop that follows a Stop-hook continuation, and the guard lets that
one through. Once ``scripts/t0_rotate_spawn.sh`` started the successor it writes a latch for this
session (``scripts/lib/t0_rotation_state.py``); a latched session is never Stop-blocked again,
so the old session can go quiet while the delivery job closes its window.

Unmeasurable context (no transcript, no usage block) is always "do nothing": the guard never
blocks on missing data.

Output follows the hook contract: silence (exit 0, empty stdout) for a no-op,
``hookSpecificOutput`` for context and PreToolUse decisions, ``{"decision": "block"}`` for the
Stop, UserPromptSubmit and PreCompact blocks, which is those events' documented shape. Exit 0 always.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Union

_HOOKS_DIR = Path(__file__).resolve().parent
_LIB_DIR = _HOOKS_DIR.parent / "lib"
for _p in (str(_LIB_DIR), str(_HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import compaction_brief
import compaction_gate
import hook_coverage
import t0_context_budget as budget
import t0_rotation_state as rotation_state

_DISPATCH_WORKTREE_CWD_RE = re.compile(r"(?:^|/)\.vnx-data/worktrees/")
_TRUTHY = frozenset({"1", "true", "yes", "on"})

# Matches .claude/terminals/T1, T2, or T3 anywhere in a cwd. T0 has no such
# segment (it runs at the project root), so its absence is the T0 signal.
_WORKER_TERMINAL_CWD_RE = re.compile(r"(?:^|/)\.claude/terminals/(T[1-3])(?:/|$)")

_SPAWN = rotation_state.rotate_spawn_command(__file__)  # not _HOOKS_DIR: that one is resolved
ROTATE_HOW = (
    "Rotatie = de rotate-skill: /build-log wrap (schrijft daily-log/handoff.md met genummerde "
    "next steps en, als er een /goal loopt, een sectie '## Actief /goal'), daarna "
    f"{_SPAWN}, dat een verse T0 start die de handoff via /kickoff oppakt."
) if _SPAWN else "Rotatie = de rotate-skill."


def _is_t0_session(cwd: str, env: dict) -> bool:
    """Best-effort, in-script T0 identity check (portable — does not rely on
    harness-level hook-matcher scoping). An explicit VNX_TERMINAL /
    VNX_TERMINAL_ID env var wins when set; otherwise falls back to the cwd
    heuristic. No T1/T2/T3 signal at all -> assume T0 (matches the existing
    default: T0 runs at the project root, not under terminals/T{n}).

    A dispatch worker is NOT T0, yet it typically has no VNX_TERMINAL and its
    worktree does not match the .claude/terminals/T{1,2,3} cwd pattern. A
    builder carries VNX_CURRENT_DISPATCH_ID (VNX_DISPATCH_ID is the older
    marker of the removed tmux lane, as is VNX_TMUX_SIGNAL_DIR): any of them
    means NON-T0 regardless of cwd, unless VNX_TERMINAL was explicitly set to
    T0 above.
    """
    terminal_env = env.get("VNX_TERMINAL") or env.get("VNX_TERMINAL_ID")
    if terminal_env:
        return terminal_env.strip().upper() == "T0"
    if env.get("VNX_DISPATCH_ID") or env.get("VNX_CURRENT_DISPATCH_ID") or env.get("VNX_TMUX_SIGNAL_DIR"):
        return False
    return _WORKER_TERMINAL_CWD_RE.search((cwd or "").replace("\\", "/")) is None


def is_attended(env: Dict[str, str]) -> bool:
    """Rule 3: not an SDK or ``claude -p`` session, and not a worker-scoped seat."""
    if (env.get("CLAUDE_CODE_ENTRYPOINT") or "").strip().lower().startswith("sdk-"):
        return False
    return (env.get("VNX_WORKER_SCOPED") or "").strip().lower() not in _TRUTHY


def guarded_root(cwd: str, env: Dict[str, str]) -> Optional[Path]:
    """The project root when rules 1-3 (module docstring) hold, else None. The cheap env and
    cwd checks run before the filesystem walk. Rule 1 follows the session's project through
    ``hook_coverage.session_project_root`` (cwd first, then ``CLAUDE_PROJECT_DIR``), so a shell
    that drifted to ``$HOME`` does not switch the guard off."""
    if not is_attended(env) or not _is_t0_session(cwd, env):
        return None
    if _DISPATCH_WORKTREE_CWD_RE.search((cwd or "").replace("\\", "/")):
        return None
    return hook_coverage.session_project_root(cwd, env)


def project_covers(event: str, payload: dict, env: Dict[str, str]) -> bool:
    """User scope only: the project's own settings already run the guard for this event, so the
    user-level call stays silent. A PreToolUse matcher is read against the tool name, a PreCompact
    matcher against the trigger."""
    if (env.get("VNX_HOOK_SCOPE") or "").strip() != "user":
        return False
    tool_name = str(payload.get("tool_name") or "") if event == "PreToolUse" else None
    if event == "PreCompact" and isinstance(payload.get("trigger"), str):
        tool_name = payload["trigger"]
    return hook_coverage.coverage(env.get("CLAUDE_PROJECT_DIR"), event, tool_name,
                                  env=env).covered


# ── what counts as STARTING new work ─────────────────────────────────────────
#
# Kept small and explicit on purpose. Everything not listed stays allowed at >= FORCE, because
# finishing is allowed: merges via pr_merge.py, gates, waiting on CI, closing OI's, reading,
# `vnx dispatch --dry-run`, and the rotation itself.

_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||[;|\n]")
_VNX_DISPATCH_RE = re.compile(r"(?:^|[\s(`])(?:\S*/)?vnx\s+dispatch(?:-agent)?(?=\s|$)")
_BRIDGE_SCRIPT_RE = re.compile(r"\bpython[0-9.]*\s+(?:-\S+\s+)*\S*dispatch_bridge\.py\b")
_PYTHON_RE = re.compile(r"\bpython[0-9.]*\b")
_BRIDGE_CALL_RE = re.compile(r"\b(?:stage_spec_bundle|bridge_dispatch|deliver_via_door)\s*\(")
_GH_PR_CREATE_RE = re.compile(r"(?:^|[\s(`])gh\s+pr\s+create\b")
_HELP_RE = re.compile(r"(?:^|\s)(?:--help|-h)(?=\s|$)")


# A heredoc body is text only for a reader on this short list (OI-3580); every other reader, and
# every form that cannot be taken apart here, keeps its body as commands. No shell parser: a guard
# against a mistake, not a lock.
_MASK_RE = re.compile(r"""\\.|\$'(?:\\.|[^'\\])*'|'[^']*'|"(?:\\.|[^"\\])*"|(?<![^\s;&|(])#[^\n]*""", re.S)
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)(-?)[ \t]*")  # not <<<, a here-string without a body
_END_WORD_RE = re.compile(
    r"""(?:'([^'\n]+)'|"([^"\\$`\n]+)"|\\([\w.-]+)|([\w.-]+))(?=[ \t\n;&|<>]|$)""")
_WORD = r"[^\s()<>|&;`]+"
_CAT_TO_FILE_RE = re.compile(rf"\s*cat\s*>>?\s*(?!/dev/){_WORD}\s*")
_QUOTED_DEV_RE = re.compile(r"""['"\\]/dev/""")  # the mask hides a quoted or escaped /dev/stdout
# These two also write to stdout, so an open group around them could still pipe the body to a shell.
_TEE_OR_SCRIPT_RE = re.compile(
    rf"\s*(?:tee(?:\s+{_WORD})+|(?:{_WORD}/)?python[0-9.]*\s+(?!-){_WORD}\.py(?:\s+{_WORD})*)"
    rf"(?:\s*>>?\s*{_WORD})?\s*")
_GROUP_RE = re.compile(r"[({]|(?:^|[\s;&|])(?:if|then|else|do|case)\s")
# What the shell runs inside the body of an unquoted end word, escapes taken out first.
_SUBSTITUTION_RE = re.compile(r"`|\$\(|\$\{[\s|]")


def _mask(command: str) -> str:
    """``command`` at the same length, with quoted text and escapes as ``Q`` and comments blank."""
    return _MASK_RE.sub(lambda m: (" " if m[0][0] == "#" else "Q") * len(m[0]), command)


def _reads_as_text(before: str, after: str) -> bool:
    """The command around a heredoc operator is a listed reader. Both sides are masked. ``after`` ends with the line of
    the operator: a pipe can only stand there, because a line after the body that starts with ``|`` is a syntax error."""
    tail = re.split(r"(&&|\|\||[;|])", after, maxsplit=1)
    if len(tail) > 1 and tail[1] == "|":
        return False
    simple = _SEGMENT_SPLIT_RE.split(before)[-1] + " " + tail[0]
    return bool(_CAT_TO_FILE_RE.fullmatch(simple)
                or (_TEE_OR_SCRIPT_RE.fullmatch(simple) and not _GROUP_RE.search(before)))


def _body_runs(body: str, end_re: "re.Pattern[str]") -> bool:
    """For an unquoted end word: the shell runs a part of ``body``, or a joined line ends it early. Each escape goes out
    as a pair, from the left, as the shell reads it: ``\\`x\\``` and ``\\$(x)`` are text, ``\\\\$(x)`` runs."""
    return bool(_SUBSTITUTION_RE.search(re.sub(r"\\.", "", body, flags=re.S))
                or end_re.search(body.replace("\\\n", "")))


def _without_heredoc_text(command: str) -> str:
    """``command`` without the heredoc bodies that are text. From the first heredoc that cannot be
    taken apart the rest stays as it is, so it is read as commands."""
    kept, code, rest = "", "", command
    while True:
        masked = _mask(rest)
        op = _HEREDOC_RE.search(masked)
        if op is None:
            break
        eol = rest.find("\n", op.start())
        word = _END_WORD_RE.match(rest, op.end())
        # A masked newline or a loose quote: the line does not end where it seems to end.
        if (eol < 0 or word is None or masked[eol] != "\n" or re.search("['\"`]", masked[:eol])
                or _HEREDOC_RE.search(masked, op.end(), eol)):
            break
        end_re = re.compile(("^\\t*" if op[1] else "^") + re.escape(word[word.lastindex]) + "$", re.M)
        end = end_re.search(rest, eol + 1)
        if end is None:
            break
        text = (_reads_as_text(code + masked[:op.start()], masked[word.end():eol])
                and not _QUOTED_DEV_RE.search(rest, 0, eol)
                and not (word.lastindex == 4 and _body_runs(rest[eol + 1:end.start()], end_re)))
        kept += rest[:eol + 1] if text else rest[:end.end()]
        code += masked[:eol + 1]
        rest = rest[end.end():]
    return kept + rest


def _segments(command: str) -> List[str]:
    return [seg.strip() for seg in _SEGMENT_SPLIT_RE.split(command or "") if seg.strip()]


def _starts_dispatch(command: str) -> bool:
    for seg in _segments(command):
        if _VNX_DISPATCH_RE.search(seg) and "--dry-run" not in seg and not _HELP_RE.search(seg):
            return True
    return False


def _stages_via_bridge(command: str) -> bool:
    for seg in _segments(command):
        if _BRIDGE_SCRIPT_RE.search(seg) and not _HELP_RE.search(seg):
            return True
    # python -c / heredoc calling the staging API directly (the whole command, since a heredoc
    # that runs spans lines). Needs both a python invocation and a call, so grep/cat of the file passes.
    return bool(_PYTHON_RE.search(command or "") and _BRIDGE_CALL_RE.search(command or ""))


def _creates_pr(command: str) -> bool:
    return any(_GH_PR_CREATE_RE.search(seg) for seg in _segments(command))


def _starts_goal(tool_name: str, tool_input: dict) -> bool:
    if tool_name == "Skill":
        return str(tool_input.get("skill") or "").strip().lstrip("/").lower() == "goal"
    if tool_name == "SlashCommand":
        return _is_goal_prompt(str(tool_input.get("command") or ""))
    return False


def _is_goal_prompt(text: str) -> bool:
    stripped = (text or "").lstrip()
    return stripped == "/goal" or stripped.startswith("/goal ")


@dataclass(frozen=True)
class BlockedStart:
    name: str
    why: str
    matches: Callable[[str, dict], bool]


def _bash(predicate: Callable[[str], bool]) -> Callable[[str, dict], bool]:
    return lambda tool, tin: tool == "Bash" and predicate(
        _without_heredoc_text(str(tin.get("command") or "")))


BLOCKED_STARTS: List[BlockedStart] = [
    BlockedStart(
        "vnx dispatch",
        "vuurt een nieuwe worker af (ook `vnx dispatch stage` en `vnx dispatch-agent`); "
        "`--dry-run` blijft toegestaan",
        _bash(_starts_dispatch)),
    BlockedStart(
        "dispatch_bridge staging",
        "zet een nieuwe dispatch klaar in de pending-map, de eerste stap van nieuw werk",
        _bash(_stages_via_bridge)),
    BlockedStart(
        "gh pr create",
        "opent een nieuwe PR die een gate-ronde en een merge vraagt die deze sessie niet meer "
        "afmaakt",
        _bash(_creates_pr)),
    BlockedStart(
        "/goal",
        "start een nieuwe autonome opdracht; een lopende /goal gaat via de handoff mee",
        _starts_goal),
]


def blocked_start(tool_name: str, tool_input: dict) -> Optional[BlockedStart]:
    for rule in BLOCKED_STARTS:
        if rule.matches(tool_name, tool_input or {}):
            return rule
    return None


# ── messages ─────────────────────────────────────────────────────────────────


def _k(tokens: int) -> str:
    return f"{tokens:,}".replace(",", ".")


def _warn_context(tokens: int, th: budget.Thresholds) -> str:
    return (
        f"[VNX T0 context-guard] Context is {_k(tokens)} tokens (waarschuwing vanaf {_k(th.warn)}, "
        f"rotatie verplicht vanaf {_k(th.force)}). Rond af en bereid de rotatie voor: breng "
        f"lopend werk naar een grens en houd de handoff bij. {ROTATE_HOW}"
    )


def _force_context(tokens: int, th: budget.Thresholds, level: str) -> str:
    if level == budget.LEVEL_HARD:
        return (
            f"[VNX T0 context-guard] Context is {_k(tokens)} tokens, boven de harde grens "
            f"{_k(th.hard)}. Roteer NU, ook met werk in de lucht; de handoff draagt dat werk "
            f"over. {ROTATE_HOW}"
        )
    return (
        f"[VNX T0 context-guard] Context is {_k(tokens)} tokens, boven {_k(th.force)}: rotatie "
        f"staat klaar. Maak lopend werk af, start niets nieuws (geen dispatch, geen staging, "
        f"geen gh pr create, geen nieuwe /goal) en roteer op de eerstvolgende grens. {ROTATE_HOW}"
    )


def _deny_reason(rule: BlockedStart, tokens: int, th: budget.Thresholds) -> str:
    return (
        f"[VNX T0 context-guard] Geweigerd: {rule.name} {rule.why}. Context is {_k(tokens)} "
        f"tokens (grens {_k(th.force)}); na die grens start T0 geen nieuw werk meer. Maak lopend "
        f"werk af en roteer; de verse T0 pakt dit op via de handoff. {ROTATE_HOW}"
    )


def _stop_reason(tokens: int, th: budget.Thresholds, level: str) -> str:
    if level == budget.LEVEL_HARD:
        return (
            f"[VNX T0 context-guard] Context is {_k(tokens)} tokens, boven de harde grens "
            f"{_k(th.hard)}. Voer de rotatie NU uit (de rotate-skill), ook als er nog werk loopt: "
            f"zet wat in de lucht is in de handoff onder de genummerde next steps, zodat de verse "
            f"T0 het afmaakt. {ROTATE_HOW}"
        )
    return (
        f"[VNX T0 context-guard] Context is {_k(tokens)} tokens, boven {_k(th.force)}: deze T0 "
        f"moet roteren. Rond af wat nog loopt tot een grens, start niets nieuws, en voer daarna "
        f"de rotatie uit (de rotate-skill). {ROTATE_HOW}"
    )


def _unread_brief_text(brief: Path) -> str:
    return (
        "[VNX T0 context-guard] This session was compacted, and the summary loses work rules. Before you start "
        "new work (a dispatch, staging, gh pr create, a new /goal), read the brief completely, with one Read "
        f"without offset or limit: {brief} . Where the summary and the brief differ, the brief counts. "
        "When one Read cannot hold the whole brief, shorten the brief first and then read it."
    )


# ── hook entry ───────────────────────────────────────────────────────────────


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _mark_pending(root: Path, session_id: str, pane: str, tokens: int, level: str,
                  transcript_path: str) -> bool:
    """Record the pending marker on a transition, ledger first (ADR-005): the receipt is
    appended before the marker changes, and a repeat in the same band touches nothing.
    Returns the latch state. ``root`` is rule 1's root: its ``.vnx-project-id`` names the
    project, so resolving the state dir never falls back to asking git."""
    try:
        sdir = rotation_state.state_dir(str(root))
        marker = str(rotation_state.pending_path(sdir, pane or "no-pane"))
        rotation_state.write_pending(
            sdir, pane=pane, session_id=session_id, tokens=tokens, level=level,
            transcript_path=transcript_path,
            record_transition=lambda: rotation_state.emit_event(
                "t0_context_rotation_pending", file=marker,
                session_id=session_id or None, pane=pane or None, tokens=tokens, level=level,
            ),
        )
        return rotation_state.is_latched(sdir, session_id=session_id, pane=pane)
    except Exception as exc:  # vnx-silent-except: state trouble must not break the session; reported
        sys.stderr.write(f"t0_context_guard: rotation state unavailable: {exc}\n")
        return False


def _with_unread_brief(decision: Optional[dict], event: str, payload: dict, root: Path,
                       latched: Callable[[], bool]) -> Optional[dict]:
    """``decision`` (a band's answer, or None) with the request to read the brief after it. The
    transcript is read only when this event would carry the request."""
    if event == "PreToolUse":
        tool_input = payload.get("tool_input")
        if blocked_start(str(payload.get("tool_name") or ""),
                         tool_input if isinstance(tool_input, dict) else {}) is None:
            return decision
    elif event != "UserPromptSubmit" and (event != "Stop" or payload.get("stop_hook_active") or latched()):
        return decision
    brief = compaction_brief.brief_path(root)
    transcript_path = str(payload.get("transcript_path") or "")
    if brief is None or not compaction_brief.unread_since_compaction(transcript_path, brief):
        return decision
    said = {**(decision or {}), **(decision or {}).get("hookSpecificOutput", {})}
    band = said.get("reason") or said.get("permissionDecisionReason") or said.get("additionalContext")
    text = "\n\n".join(filter(None, (band, _unread_brief_text(brief))))
    if event == "PreToolUse":
        return {"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "deny",
                                       "permissionDecisionReason": text}}
    if event == "Stop" or _is_goal_prompt(str(payload.get("prompt") or "")):
        return {"decision": "block", "reason": text}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


_KEEP = ("Keep the work rules, the decisions with their numbers, the open questions and the next steps, "
         "word for word where they are short.")
_NOT_FRESH = " There was no fresh brief at this compaction, so check the state before acting on the summary or the brief."
_HELD = {
    compaction_gate.BRIEF_MISSING: "there is no usable brief yet, so write the brief at {} with Write or Edit.",
    compaction_gate.NOT_WRITTEN_HERE: "this session did not write the brief as it is now, so write the brief at {} "
                                      "with Write or Edit; a change through Bash does not count, and one Edit is enough.",
    compaction_gate.WRITTEN_BEFORE_COMPACTION: "the brief is older than the previous compaction, so write the brief "
                                               "at {} with Write or Edit.",
    compaction_gate.GROWN: "much was added to the context since the brief was written, so write the brief at {} "
                           "with Write or Edit.",
}
# The hook has 10 s and the append lock is shared: a receipt that waits longer is given up.
_RECEIPT_LOCK_SECONDS = 2.0


def _record_compaction(root: Path, payload: dict, decision: compaction_gate.Decision, brief: Optional[Path]) -> None:
    """One receipt per compaction that is let through. A failure is one line on stderr and never stops it."""
    try:
        digest = None
        if brief is not None:
            try:
                digest = hashlib.sha256(brief.read_bytes()).hexdigest()
            except OSError as exc:  # the receipt then names the brief without a hash
                sys.stderr.write(f"t0_context_guard: brief not hashed: {exc}\n")
        rotation_state.emit_event(
            "t0_compaction_allowed", file=str(rotation_state.state_dir(str(root))),
            lock_timeout=_RECEIPT_LOCK_SECONDS, session_id=str(payload.get("session_id") or "") or None,
            compaction_trigger=str(payload.get("trigger") or "") or None,
            # A plain call: the publication scan reads a bare value behind this name as a secret.
            tokens=getattr(decision, "tokens"), growth=decision.growth, ceiling=decision.ceiling,
            reason=decision.reason, code=decision.code, brief=str(brief.relative_to(root.resolve())) if brief else None,
            brief_sha256=digest)
    except Exception as exc:  # vnx-silent-except: the compaction goes on without its receipt; reported
        sys.stderr.write(f"t0_context_guard: compaction receipt not written: {exc}\n")


def _pre_compact(payload: dict, root: Path) -> Union[dict, str]:
    """The block answer, or the instruction for the summary as plain text."""
    brief = compaction_brief.brief_path(root)
    hard = budget.thresholds(root).hard
    decision = compaction_gate.decide(payload.get("transcript_path"), brief, payload.get("trigger"),
                                      hard_tokens=int(hard))
    if not decision.allow:
        target = brief or root / "daily-log" / "handoff.md"
        return {"decision": "block", "reason": "[VNX T0 context-guard] The automatic compaction waits: "
                                               + _HELD[decision.code].format(target)}
    if decision.reason == compaction_gate.UNREADABLE:
        sys.stderr.write(f"t0_context_guard: compaction let through without a check: {decision.code}\n")
    _record_compaction(root, payload, decision, brief)
    text = compaction_gate.instruction(brief) if brief else _KEEP
    return text + (_NOT_FRESH if decision.reason == compaction_gate.CEILING else "")


def handle(payload: dict, env: Dict[str, str]) -> Union[dict, str, None]:
    """The hook's decision for ``payload``; None means stay silent, a text goes out as plain text."""
    cwd = str(payload.get("cwd") or os.getcwd())
    root = guarded_root(cwd, env)
    if root is None:
        return None
    event = str(payload.get("hook_event_name") or "")
    if project_covers(event, payload, env):
        return None
    if event == "PreCompact":
        return _pre_compact(payload, root)
    transcript_path = str(payload.get("transcript_path") or "")
    tokens = budget.context_tokens(transcript_path)
    th = budget.thresholds(root)
    level = budget.level(tokens, th)

    pending = level in (budget.LEVEL_FORCE, budget.LEVEL_HARD)
    session_id = str(payload.get("session_id") or "")
    pane = env.get("TMUX_PANE", "")
    latched = _mark_pending(root, session_id, pane, tokens, level, transcript_path) if pending else False
    decision = (None if level == budget.LEVEL_OK or tokens is None
                else _band_decision(event, payload, tokens, th, level, latched))
    return _with_unread_brief(decision, event, payload, root,
                              lambda: latched if pending else rotation_state.is_latched(
                                  rotation_state.state_dir(str(root)), session_id=session_id, pane=pane))


def _band_decision(event: str, payload: dict, tokens: int, th: budget.Thresholds, level: str,
                   latched: bool) -> Optional[dict]:
    """What the band says at this event."""
    pending = level in (budget.LEVEL_FORCE, budget.LEVEL_HARD)
    if event == "UserPromptSubmit":
        if pending and _is_goal_prompt(str(payload.get("prompt") or "")):
            goal = BLOCKED_STARTS[-1]
            return {"decision": "block", "reason": _deny_reason(goal, tokens, th)}
        text = _force_context(tokens, th, level) if pending else _warn_context(tokens, th)
        return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                       "additionalContext": text}}

    if not pending:
        return None

    if event == "PreToolUse":
        tool_input = payload.get("tool_input")
        rule = blocked_start(str(payload.get("tool_name") or ""),
                             tool_input if isinstance(tool_input, dict) else {})
        if rule is None:
            return None
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                       "permissionDecision": "deny",
                                       "permissionDecisionReason": _deny_reason(rule, tokens, th)}}

    if event == "Stop":
        if latched or payload.get("stop_hook_active"):
            return None
        return {"decision": "block", "reason": _stop_reason(tokens, th, level)}

    return None


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    try:
        decision = handle(payload, dict(os.environ))
    except Exception as exc:  # vnx-silent-except: a guard bug must never wedge T0; reported on stderr
        sys.stderr.write(f"t0_context_guard: {exc}\n")
        decision = None
    if isinstance(decision, str):
        sys.stdout.write(decision + "\n")
    elif decision is not None:
        _emit(decision)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
