#!/usr/bin/env python3
"""pretooluse_worker_scope_enforce.py — PreToolUse hook: worker-scope enforcement.

Dispatch 20260724-worker-scope-enforce-hook. Fine-grained enforcement layer on
top of the coarse ADR-012 ``--allowedTools``/``--disallowedTools`` launch-time
posture: enforces ``match_bash_deny`` and ``match_file_write_scope`` from the
worker permission SSOT (``.vnx/worker_permissions.yaml`` via
``scripts/lib/worker_permissions.py``) on every Bash / Write / Edit / MultiEdit /
NotebookEdit tool call. Reuses the existing matchers verbatim — no reimplementation of
matching logic.

OI-1196: the file_write_scope check additionally narrows to this dispatch's
own declared paths, when any were declared. ``VNX_DISPATCH_PATHS`` (a JSON
list) is resolved via ``worker_permissions.resolve_dispatch_write_scope`` and
passed to ``match_file_write_scope`` as an additional, ANDed constraint — a
dispatch can only narrow the role's scope, never widen it.

OI-1886: the original setter, ``TmuxInteractiveDispatch._spawn_session``, was
removed with the tmux lane itself (#1868, 2026-09-18), which silently dropped
this var on every lane until it was re-added. The current setters, all
encoding through the single ``worker_permissions.dispatch_paths_env_value``:
  - ``envelope_adapters_claude.ClaudeSubprocessAdapter.run`` (headless lane,
    the ``claude_headless`` default) — from ``EnvelopeSpec.dispatch_paths``,
    itself threaded from ``ExecutionPlan.dispatch_paths`` via
    ``dispatch_spec.dispatch_paths_raw`` in ``dispatch_envelope.run_envelope_headless_plan``.
  - ``subprocess_dispatch_internals.delivery.deliver_via_subprocess``
    (terminal-pinned subprocess lane) — from its own ``dispatch_paths`` param.
  - ``provider_dispatch._worker_role_env`` (kimi/glm/deepseek/codex/gemini
    provider lanes, called both from ``provider_dispatch``'s own CLI dispatch
    functions and from ``envelope_adapters_provider.ProviderAdapter``) —
    from ``args.dispatch_paths`` / ``ExecutionPlan.dispatch_paths``.

OI-3389 (HB-11b): under ``VNX_GUARD_FAIL_CLOSED=1`` (set by the codex hook
adapter) a Bash command that passed the deny patterns is also judged on its
write targets (the word after an unquoted ``>``, ``>>``, ``>|``, ``&>``, ``N>``
and every file argument of ``tee``), each with the same decision as a Write.
Threat model: the guard catches a redirect or ``tee`` write that a cooperating
model makes outside its scope. It refuses every command it cannot read the same
way Bash does: one quote-aware scanner yields both the tokens and the refusals
(a quoted or escaped ``>``, a line continuation, ``$'``/``$"`` quoting, a newline
inside quotes, a substitution, an interpreter word in a command with quoting or
``$``, a command name hidden behind quoting, ``$``, a glob or a brace, an alias
or a function definition). Writes made by a program itself (``cp``, ``mv``,
``sed -i``, ``python -c``, ``dd of=``) are not inspected here (OI-3402); the
builder sandbox is that boundary. Without the flag Bash is judged on the deny
patterns only, as before. Accepted over-block (operator decision 2026-12-16):
e.g. ``git commit -m "a > b"`` is refused under codex.

Feasibility proven by docs/_archive/investigations/spike-worker-scope-hook-feasibility.md
(E1-E4): PreToolUse hooks fire under --dangerously-skip-permissions, worktree-
local settings are honored via cwd-based discovery, and config live-reloads.

Claude Code hook contract (2.1+), PreToolUse:
  stdin  : JSON {tool_name, tool_input, session_id, cwd, transcript_path}
  stdout : {"hookSpecificOutput":{"hookEventName":"PreToolUse",
            "permissionDecision":"deny","permissionDecisionReason":"..."}}
           to deny, empty to allow
  exit   : 0 always — decision is communicated via JSON output, never exit code

OI-1644: this hook used to emit the deprecated flat
{"decision":"block","reason":"..."} form, which is the PostToolUse/Stop/
UserPromptSubmit contract, not PreToolUse. Claude Code's PreToolUse event
reads hookSpecificOutput.permissionDecision instead, so blocked tool calls
were silently allowed through. Fixed to the hookSpecificOutput wrapper — same
class as OI-1643 (#1789), which fixed the other two hooks.

Gate: VNX_ENFORCE_WORKER_PERMISSIONS (see worker_permissions.
worker_permission_enforcement_enabled(); default OFF since 15-08 — the flip was
reverted pending a remeasurement of the outside-rate with directory matching
repaired). While the default is OFF, this hook is a no-op unless the dispatch
explicitly opts IN with a truthy VNX_ENFORCE_WORKER_PERMISSIONS; an explicit
opt-out (a falsy VNX_ENFORCE_WORKER_PERMISSIONS) also keeps it a pure no-op. Either way every
branch below returns ("allow", None) before any matcher runs. This mirrors the
flag that already gates the coarse launch-time posture — this hook is the
fine-grained (per-command, per-path glob) layer on top of it.

Role resolution: VNX_WORKER_ROLE env var, exported into the worker's process
by the same lane-specific setters listed above (OI-1886) — originally by
TmuxInteractiveDispatch._spawn_session() into the worker's tmux pane (E3 gap,
closed in the same dispatch), a setter removed along with the tmux lane
itself. When unset, resolve_worker_profile(None) falls back to the
role-agnostic default_code_worker_profile(), which carries no bash_deny_patterns
or file_write_scope — i.e. the hook never invents restrictions the SSOT does
not declare for the resolved profile.

Audit: every block decision appends one ``worker_scope_block`` event to
$VNX_DATA_DIR/events/worker_scope_block.ndjson via atomic_io.audit_event_append
(same audit channel as the rest of the fabric).

Fail-open outside the policy, fail-closed inside it. Fail-open: a missing
dependency at import, a malformed hook payload, an unreadable dispatch-paths
variable and an audit-write failure result in an "allow" decision; the hook must
never be the reason a legitimate tool call is refused for those. Fail-closed:
the one call that resolves the role's permission policy. A refusal
(``PermissionPolicyRefused``) and any other exception there (reason slug
``policy-resolution-error``, exception type name only) block every Bash and
write-like tool call, because an unproven policy is not a permission. Only
``UnknownRoleError`` keeps the code-worker fallback.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from pathlib import Path

logger = logging.getLogger("pretooluse_worker_scope_enforce")
if not logger.handlers:
    # Hook contract: stdout carries only the decision JSON — logs go to stderr.
    _stderr_handler = logging.StreamHandler(sys.stderr)
    _stderr_handler.setFormatter(
        logging.Formatter("%(name)s: %(levelname)s: %(message)s")
    )
    logger.addHandler(_stderr_handler)
    logger.setLevel(logging.WARNING)

_SCRIPTS_LIB = Path(__file__).resolve().parent.parent / "lib"
if str(_SCRIPTS_LIB) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_LIB))

try:
    from worker_permissions import (  # noqa: E402
        PermissionPolicyRefused,
        UnknownRoleError,
        default_code_worker_profile,
        match_bash_deny,
        match_file_write_scope,
        resolve_dispatch_write_scope,
        resolve_worker_profile,
        worker_permission_enforcement_enabled,
    )
    from atomic_io import audit_event_append  # noqa: E402

    _DEPS_AVAILABLE = True
except Exception:  # noqa: BLE001 - hook must never crash the tool call on import
    _DEPS_AVAILABLE = False

# Write-like tool -> the tool_input key that carries its target path (OI-2649:
# NotebookEdit names its target ``notebook_path``, not ``file_path``).
_WRITE_PATH_KEY = {
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
}
_WRITE_LIKE_TOOLS = frozenset(_WRITE_PATH_KEY)

# Decision for every tool that is neither Bash nor write-like (OI-2649: named,
# not changed). Task/Agent: allowed HERE because the subagent spawn is decided by
# the separate pretooluse_block_subagent hook (.claude/settings.json matcher
# "Agent|Task"); this hook is not proven to see a subagent's own tool calls.
# mcp__*: allowed here; the headless lane's scope args pass an empty
# --mcp-config with --strict-mcp-config unless the dispatch sets requires_mcp.
_ALLOWED_NON_WRITE_TOOLS_REASON = (
    "Task/Agent and mcp__* tools are decided elsewhere (subagent guard hook, "
    "launch-time MCP scoping); this hook only gates Bash and write-like tools"
)


def _relative_to_cwd(file_path: str, cwd: str) -> str:
    """Best-effort: turn an absolute file_path into a path relative to cwd.

    file_write_scope globs (e.g. "scripts/**") are project-relative. The hook
    payload's cwd is the worker's working directory (the per-dispatch worktree
    root for tmux/subprocess-spawned workers). A path that resolves outside
    cwd (relpath starting with "..") is left absolute — match_file_write_scope
    will then correctly fail to match any project-relative scope glob.

    Both sides are compared on their real paths (OI-2666): Claude Code reports
    the cwd as its real path (``/private/var/...``) while the model writes to
    the path it was handed (``/var/...``, a symlink on macOS). The target's
    PARENT directory is resolved, the final component is not: the file may not
    exist yet, and a final-component symlink must stay visible to the scope
    check. A directory symlink inside the worktree that points outside
    (``docs -> /etc``) resolves outside the cwd, so the target stays absolute
    and no project-relative glob matches it.
    """
    if not file_path or not os.path.isabs(file_path) or not cwd:
        return file_path
    try:
        real_cwd = os.path.realpath(cwd)
        parent, base = os.path.split(file_path)
        if base in ("", ".", ".."):
            resolved = os.path.realpath(file_path)
        else:
            resolved = os.path.join(os.path.realpath(parent), base)
        rel = os.path.relpath(resolved, real_cwd)
    except (ValueError, OSError):
        return file_path
    if rel == ".." or rel.startswith(".." + os.sep) or os.path.isabs(rel):
        return file_path
    return rel


def _hook_data_dir() -> Path:
    """Use the fabric resolver; only an explicit data pin bypasses git discovery."""
    import project_root
    return project_root.resolve_data_dir(__file__)


def _is_within_report_dir(file_path: str) -> bool:
    """Return True when *file_path* targets the unified report directory.

    Workers must always be able to write their completion report to
    $VNX_DATA_DIR/unified_reports/<dispatch_id>.md regardless of
    file_write_scope. This exemption is scoped narrowly: only the
    unified_reports/ directory under the resolved data dir, not
    any other location under VNX_DATA_DIR.
    """
    if not file_path or not _DEPS_AVAILABLE:
        return False
    try:
        data_dir = _hook_data_dir()
        reports_dir = (data_dir / "unified_reports").resolve()
        target = Path(file_path).resolve()
        # Must be a direct child of reports_dir (not a subdirectory or sibling).
        try:
            target.relative_to(reports_dir)
        except ValueError:
            return False
        return True
    except Exception:
        return False


def _is_lane_report_path(file_path: str) -> bool:
    """Return True when *file_path* is exactly the report file its lane assigned.

    The lane exports ``VNX_REPORT_PATH`` (the absolute report file). A worker may
    write that file and its ``.junit.xml`` sibling (the ``.md`` suffix replaced),
    nothing else: no parent directory, no prefix match, no glob. Both sides are
    resolved, so a symlinked spelling of the same file matches and ``..`` does
    not escape. An unset or empty variable exempts nothing.
    """
    report_path = os.environ.get("VNX_REPORT_PATH")
    if not file_path or not report_path:
        return False
    try:
        allowed = {Path(report_path).resolve()}
        if report_path.endswith(".md"):
            allowed.add(Path(report_path[: -len(".md")] + ".junit.xml").resolve())
        return Path(file_path).resolve() in allowed
    except Exception:  # vnx-silent-except: an unresolvable path is not exempt; the scope check then decides
        return False


def _is_within_own_tmpdir(file_path: str) -> bool:
    """True when *file_path* resolves inside ``VNX_DISPATCH_TMPDIR``, the lane-made own TMPDIR (SV-4).

    Never the ambient ``TMPDIR``; realpath containment, so ``..`` and a symlink out resolve outside."""
    tmp = os.environ.get("VNX_DISPATCH_TMPDIR")
    if not file_path or not tmp or not os.path.isabs(tmp) or not os.path.isabs(file_path):
        return False
    try:
        root = os.path.realpath(tmp)
        return os.path.realpath(file_path).startswith(root + os.sep)
    except Exception:  # vnx-silent-except: an unresolvable path is not exempt; the scope check then decides
        return False


def _resolve_dispatch_write_scope_from_env() -> "list[str] | None":
    """Read ``VNX_DISPATCH_PATHS`` (JSON list, exported by
    ``TmuxInteractiveDispatch._spawn_session``) and resolve it to a
    write-scope narrowing via :func:`resolve_dispatch_write_scope` (OI-1196).

    Fails open to ``None`` (no dispatch-level narrowing) on any parse
    failure or missing var. This is safe, not a silent hole: ``None`` only
    removes the EXTRA per-dispatch narrowing — the role's file_write_scope
    check in :func:`match_file_write_scope` still applies unconditionally,
    so a malformed/missing env var can never widen a worker past its role
    scope. It can only fail to apply a tightening the dispatch asked for.
    """
    if not _DEPS_AVAILABLE:
        return None
    raw = os.environ.get("VNX_DISPATCH_PATHS")
    if not raw:
        return None
    try:
        paths = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        return None
    return resolve_dispatch_write_scope(paths)


def _refused_decision(tool_name: str, reason: str, role: "str | None") -> "tuple[str, str | None]":
    """Decision for a tool call when the role's permission policy was refused.

    Bash and every write-like tool block, with the reason slug only (never any
    policy content); every other tool is read-only for this hook and stays allowed.
    """
    if tool_name == "Bash" or tool_name in _WRITE_LIKE_TOOLS:
        return (
            "block",
            f"worker-scope: permission policy refused ({reason}) for role "
            f"'{role or '(unset)'}'; tool call blocked",
        )
    return "allow", None


def _write_target_decision(file_path: str, cwd: str, profile) -> "tuple[str, str | None]":
    """One decision for a Write/Edit path or a Bash redirect/tee target; the unified_reports dir,
    the lane's own report file and the dispatch's own TMPDIR stay writable (report obligation)."""
    if _is_within_report_dir(file_path) or _is_lane_report_path(file_path) or _is_within_own_tmpdir(file_path):
        return "allow", None
    rel_path = _relative_to_cwd(file_path, cwd)
    dispatch_write_scope = _resolve_dispatch_write_scope_from_env()
    if match_file_write_scope(rel_path, profile, dispatch_write_scope):
        return "allow", None
    scope_desc = ("file_write_scope narrowed by this dispatch's declared paths"
                  if dispatch_write_scope is not None else "file_write_scope")
    return "block", f"worker-scope: write target '{rel_path}' is outside {scope_desc} for role '{profile.role}'"


_SHELL_PUNCT = "();<>|&\n"
# Bash operators, longest first: an unquoted punctuation run (``;>``, ``2>&``) splits into these.
_SHELL_OPERATORS = ("&>>", "<<<", "&>", ">>", ">|", ">&", "<>", "<&", "<<", "&&", "||", "|&",
                    ";;", ">", "<", "|", "&", ";", "(", ")", "\n")
_TARGET_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", "<>"})
# Operators whose next word is a source, a heredoc delimiter or an fd, never a tee file.
_WORD_TAKING_NON_TARGETS = frozenset({"<", "<&", "<<", "<<<", ">&"})
_STD_STREAMS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr"})
_INTERPRETERS = frozenset({"eval", "source", ".", "bash", "sh", "zsh", "dash", "ksh", "fish"})
_UNRESOLVED_TARGET_CHARS = frozenset("$`~{}*?[")
_HIDDEN_NAME_CHARS = frozenset("$'\"\\*?[{~")
_KEYWORDS = frozenset({"then", "do", "else", "elif", "{", "!", "if", "while", "until"})
_WRAPPERS = frozenset({"env", "command", "builtin", "exec", "nohup", "sudo", "xargs", "nice", "timeout", "time"})
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
_CONTINUATION = "a backslash-newline (line continuation) joins words the guard reads apart"
_QUOTED_REDIRECT = "a quoted or escaped '>' cannot be checked as a redirect"
_IN_QUOTES = {">": _QUOTED_REDIRECT, **dict.fromkeys("\n\r", "a literal newline or carriage return inside quotes")}


def _bash_scan(command: str) -> "tuple[list[tuple[str, str, str]], str | None]":
    """The one reader: ``(kind, text, raw)`` tokens (``op`` only for an unquoted, unescaped operator;
    a word's ``text`` without quotes) and the first text Bash reads differently; ValueError if unbalanced."""
    tokens: "list[tuple[str, str, str]]" = []
    reasons: "list[str]" = []
    word, raw, quote, i = "", "", "", 0
    command += "\n"  # the closing newline ends the last word; a trailing backslash becomes a continuation
    while i < len(command):
        ch, nxt = command[i], command[i + 1:i + 2]
        if quote:
            raw += ch
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"' and nxt and nxt in '$`"\\\n':
                reasons += [_CONTINUATION] if nxt == "\n" else []
                word, raw, i = word + nxt, raw + nxt, i + 1
            else:
                reasons += [_IN_QUOTES[ch]] if ch in _IN_QUOTES else []
                word += ch
        elif ch == "\\":
            reasons += [_CONTINUATION] if nxt == "\n" else [_QUOTED_REDIRECT] if nxt == ">" else []
            word, raw, i = word + (nxt or ch), raw + ch + nxt, i + len(nxt)
        elif ch in "'\"":
            quote, raw = ch, raw + ch
        elif ch in " \t" or ch in _SHELL_PUNCT:
            if raw:
                tokens.append(("word", word, raw))
            word, raw = "", ""
            if ch in _SHELL_PUNCT:
                op = next(o for o in _SHELL_OPERATORS if command.startswith(o, i))
                tokens.append(("op", op, op))
                i += len(op) - 1
        else:
            if ch == "$" and nxt and nxt in "'\"":
                reasons.append("ANSI-C or locale quoting ($' or $\") is decoded by Bash, not by the guard")
            word, raw = word + ch, raw + ch
        i += 1
    if quote:
        raise ValueError("No closing quotation")
    return tokens, (reasons[0] if reasons else None)


def _hidden_command_reason(tokens: "list[tuple[str, str, str]]") -> "str | None":
    """A command-position word Bash would expand to a name the guard cannot see, an alias or a function.
    A redirect (fd digit, target), assignment or keyword keeps command position; after a wrapper every word has it."""
    cmd_pos, wrapped, skip = True, False, False
    for i, (kind, text, raw) in enumerate(tokens):
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ("", "", "")
        if skip:
            skip = False
        elif kind == "op":
            skip = "<" in text or ">" in text
            cmd_pos, wrapped = (cmd_pos, wrapped) if skip else (True, False)
        elif nxt == ("op", "(", "(") and not raw.endswith("="):
            return f"function definition '{raw}()' hides the command it runs"
        elif (not cmd_pos or (_ASSIGNMENT.match(raw) and not wrapped)
              or (raw.isdigit() and nxt[0] == "op" and ("<" in nxt[1] or ">" in nxt[1]))):
            continue
        elif raw in _KEYWORDS or raw in _WRAPPERS:
            wrapped = wrapped or raw in _WRAPPERS
        elif _HIDDEN_NAME_CHARS & set(raw):
            return f"command name '{raw}' is hidden behind a quote, backslash, '$', glob or brace"
        elif raw in ("alias", "function"):
            return f"'{raw}' defines a command name the guard cannot follow"
        elif not wrapped:
            cmd_pos = False
    return None


def _bash_write_targets(tokens: "list[tuple[str, str, str]]") -> "list[str]":
    """The word after every output redirect (``>&`` + fd number or ``-`` is a dup), and every ``tee`` file."""
    targets: "list[str]" = []
    tee: "bool | None" = None  # None: outside tee; False: tee options still read; True: after ``--``
    i = 0
    while i < len(tokens):
        kind, text = tokens[i][:2]
        nxt = tokens[i + 1][1] if i + 1 < len(tokens) and tokens[i + 1][0] == "word" else None
        if kind == "op":
            is_fd_dup = text == ">&" and nxt is not None and (nxt.isdigit() or nxt == "-")
            if nxt is not None and (text in _TARGET_REDIRECTS or (text == ">&" and not is_fd_dup)):
                targets.append(nxt)
                i += 2
                continue
            if text not in _WORD_TAKING_NON_TARGETS:
                tee = None
            i += 2 if nxt is not None and text in _WORD_TAKING_NON_TARGETS else 1
            continue
        if tee is None:
            tee = False if os.path.basename(text) == "tee" else None
        elif text == "--" and tee is False:
            tee = True
        elif tee or not text.startswith("-"):
            targets.append(text)
        i += 1
    return targets


def _hidden_interpreter_reason(command: str, tokens: "list[tuple[str, str, str]]") -> "str | None":
    """Invariant 2: an interpreter word, wherever it stands, in a command with a quote, backslash or ``$``."""
    if not any(ch in command for ch in "'\"\\$"):
        return None
    for kind, text, _raw in tokens:
        if kind == "word" and os.path.basename(text) in _INTERPRETERS:
            return f"interpreter word '{text}' with a quote, backslash or '$' can hide a write"
    return None


def _bash_write_decision(command: str, cwd: str, profile) -> "tuple[str, str | None]":
    """Under VNX_GUARD_FAIL_CLOSED: judge each redirect/tee target of *command* as a Write (OI-3389)."""
    try:
        tokens, scan_reason = _bash_scan(command)
    except ValueError as exc:
        return "block", f"worker-scope: Bash command cannot be tokenized ({exc}); its write targets cannot be checked"
    substitution = any(mark in command for mark in ("$(", "`", "<(", ">("))
    if found := ("a command or process substitution, whose writes cannot be inspected" if substitution else None
                 ) or scan_reason or _hidden_interpreter_reason(command, tokens) or _hidden_command_reason(tokens):
        return "block", f"worker-scope: Bash command blocked: {found}"
    moves_cwd = any(kind == "word" and text in ("cd", "pushd", "popd") for kind, text, _raw in tokens)
    for target in _bash_write_targets(tokens):
        if target in _STD_STREAMS:
            continue
        if (not target or _UNRESOLVED_TARGET_CHARS & set(target)
                or (moves_cwd and not os.path.isabs(target)) or ".." in re.split(r"[/{},]", target)):
            return "block", (f"worker-scope: write target '{target}' cannot be resolved before the command "
                             f"runs (expansion, glob, '..', empty or a directory change); tool call blocked")
        path = target if os.path.isabs(target) or not cwd else os.path.join(cwd, target)
        decision = _write_target_decision(path, cwd, profile)
        if decision[0] == "block":
            return decision
    return "allow", None


def evaluate(payload: dict) -> "tuple[str, str | None]":
    """Return (decision, reason) for one PreToolUse payload. decision is 'allow' or 'block'."""
    if not _DEPS_AVAILABLE:
        return "allow", None
    state_dir = Path(os.environ.get("VNX_STATE_DIR") or _hook_data_dir() / "state")
    if not worker_permission_enforcement_enabled(state_dir=state_dir):
        return "allow", None

    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
        return "allow", None

    role = os.environ.get("VNX_WORKER_ROLE") or None
    try:
        profile = resolve_worker_profile(role)
    except UnknownRoleError as exc:
        # A role in no register keeps the code-worker fallback exactly as on
        # main (OI-1069 contract). Only the slug goes to stderr.
        print(f"worker-scope: permission policy refused ({exc.reason}); using code-worker fallback", file=sys.stderr)
        profile = default_code_worker_profile()
    except PermissionPolicyRefused as exc:
        # The policy of a known or named role could not be proven. The
        # code-worker fallback can write, so it would widen a read-only role:
        # block every Bash call and write-like tool instead. Letting this reach
        # main()'s fail-open catch would be an implicit allow. Read-only tools
        # (everything but Bash and the write-like tools) stay allowed.
        return _refused_decision(tool_name, exc.reason, role)
    except Exception as exc:  # fail CLOSED on policy resolution only
        # Any other failure while resolving the policy is an unproven policy,
        # the same as a refusal: block. Only the exception type name goes out.
        return _refused_decision(
            tool_name, f"policy-resolution-error: {type(exc).__name__}", role)

    cwd = payload.get("cwd")
    cwd = cwd if isinstance(cwd, str) else ""
    if tool_name == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str) or not command:
            return "allow", None
        pattern = match_bash_deny(command, profile)
        if pattern:
            return (
                "block",
                f"worker-scope: Bash command matches bash_deny_patterns entry "
                f"'{pattern}' for role '{profile.role}'",
            )
        if os.environ.get("VNX_GUARD_FAIL_CLOSED") == "1":
            return _bash_write_decision(command, cwd, profile)
        return "allow", None

    if tool_name in _WRITE_LIKE_TOOLS:
        file_path = tool_input.get(_WRITE_PATH_KEY[tool_name])
        if not isinstance(file_path, str) or not file_path:
            return "allow", None
        return _write_target_decision(file_path, cwd, profile)

    # _ALLOWED_NON_WRITE_TOOLS_REASON: every other tool stays allowed.
    return "allow", None


def _emit_audit(tool_name: object, decision: str, reason: "str | None") -> None:
    """Append one audit event for a block decision. Fail-open — never raises."""
    if not _DEPS_AVAILABLE:
        return
    try:
        data_dir = _hook_data_dir()
        events_dir = data_dir / "events"
        audit_event_append(
            events_dir,
            "worker_scope_block",
            {
                "tool_name": tool_name,
                "decision": decision,
                "reason": reason,
                "role": os.environ.get("VNX_WORKER_ROLE") or "(unset)",
                "dispatch_id": os.environ.get("VNX_CURRENT_DISPATCH_ID")
                or os.environ.get("VNX_DISPATCH_ID")
                or "(unset)",
            },
        )
    except Exception:  # audit trail must never block or crash the hook
        logger.warning(
            "worker-scope audit append failed for tool %r (decision=%s); "
            "the %s audit event was NOT written",
            tool_name,
            decision,
            "worker_scope_block",
            exc_info=True,
        )


def main() -> None:
    tool_name_ctx: object = None
    try:
        raw = sys.stdin.read()
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except (json.JSONDecodeError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        tool_name_ctx = payload.get("tool_name")

        decision, reason = evaluate(payload)

        if decision == "block":
            sys.stdout.write(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": reason,
                        }
                    }
                )
                + "\n"
            )
            _emit_audit(tool_name_ctx, decision, reason)
    except Exception:  # absolute fail-open, never crash the hook
        logger.exception(
            "worker-scope hook failed unexpectedly for tool %r; failing open "
            "with an implicit allow decision",
            tool_name_ctx,
        )
        return


if __name__ == "__main__":
    main()
