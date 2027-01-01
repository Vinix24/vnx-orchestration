"""Shared secret patterns (ADR-075 decision 3, ADR-076 decision 9): the one ordered list
in the repo; add a pattern here with a test, never in a second list. ``find`` returns
pattern names, never values; ``mask`` turns every match into ``<secret>``.

``shell_value_end`` is the one public reader of a shell value (bash grammar); every place
that recognises a value, here or in a caller, goes through it."""

from __future__ import annotations

import re
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple, Union

SECRET = "<secret>"
_CHARS = r"[A-Za-z0-9_+/=-]"
# An app password: four groups of four letters. The provider scrubber uses this form too.
FOUR_GROUPS = r"(?-i:[a-z]{4}(?: [a-z]{4}){3})(?!\w)"

# The only quote grammar in the module. A quote that never closes runs to the end of the
# text (fail-closed): the second alternative of each quoted form takes the rest.
#   $'...'  bash escapes, backslash takes any next char (so \' stays inside)
#   "..."   read by ``_read``: backslash escapes, a substitution inside is its own context
#   '...'   no escapes
# A value is one or more adjacent segments (bash glues them): a"b c"d is one word.
# A command substitution ($(...) with nesting, or `...`) is one more segment, read by
# ``_read``; one that never closes runs to the end of the line.
_SEGMENT = re.compile(r"\$'(?:\\[\s\S]|[^'\\])*'|\$'[\s\S]*|'[^']*'|'[\s\S]*|[^\s\"'\\$`]|\\[\s\S]|\$(?![('])")
_BACKTICK = re.compile(r"`(?:\\[\s\S]|[^`\\\n])*`")

def _line_end(text: str, i: int) -> int:
    n = text.find("\n", i)
    return len(text) if n < 0 else n


# A run of characters that mean nothing in any context. "=" ends a run too: a value can start
# behind it, and such a start has to fall on a position that an earlier reading stopped at.
_RUN = re.compile(r"[^\s\"'\\$`()=]+")
_VALUE, _DQ, _PAREN = 0, 1, 2  # the contexts: a bare value, inside "...", inside $( ) or ( )
_Known = Dict[Tuple[int, int], int]


def _step(text: str, state: int, j: int) -> Tuple[Optional[int], int, int]:
    """One step of a reading in ``state`` at ``j``: (end, _, _) when the context ends here,
    a complement (``~end``) for a paren that never closes; else (None, state, position) of
    what to read next, where another state or a position behind "(" is a nested context."""
    c = text[j : j + 1]
    if not c or (c == "\n" and state == _PAREN):
        end = min(j, len(text))
        return (~end if state == _PAREN else end), state, j
    if state == _VALUE and (c.isspace() or (c == "\\" and j + 1 == len(text))):
        return j, state, j
    if (c == '"' and state == _DQ) or (c == ")" and state == _PAREN):
        return j + 1, state, j
    if c == '"':
        return None, _DQ, j + 1
    if c == "\\":
        return None, state, j + 2
    if c == "`":
        b = _BACKTICK.match(text, j)
        return None, state, b.end() if b else _line_end(text, j)
    if state != _DQ and (c == "'" or text.startswith("$'", j)):
        return None, state, _SEGMENT.match(text, j).end()
    if state != _PAREN and text.startswith("$(", j):
        return None, _PAREN, j + 2
    run = _RUN.match(text, j)
    return None, state, run.end() if run else j + 1


def _read(text: str, state: int, j: int, known: _Known) -> int:
    """End of the context ``state`` when it is read from ``j``. The end depends on nothing
    but (state, position), so ``known`` keeps it for every position passed: many readings
    that share it take time in proportion to the text. The nesting is a list, not the call
    stack, so no depth makes it fail. An unclosed "..." ends at the end of the text, an
    unbalanced substitution, with every paren around it, at the end of the line (fail-closed)."""
    waiting: List[Tuple[int, List[int]]] = []
    path: List[int] = []
    while True:
        end = known.get((state, j))
        if end is None:
            path.append(j)
            end, nxt, to = _step(text, state, j)
            if end is None:
                if nxt != state or (state == _PAREN and text[j] == "("):
                    waiting.append((state, path))
                    state, path = nxt, []
                j = to
                continue
        while True:
            known.update(((state, p), end) for p in path)
            if not waiting:
                return ~end if end < 0 else end
            state, path = waiting.pop()
            if end >= 0 or state != _PAREN:
                break
        j = ~end if end < 0 else end


def _dq_end(text: str, i: int) -> int:
    """End of the double-quoted string opening at ``i``: backslash takes the next char, a
    substitution inside is its own context, only an unnested quote closes."""
    return _read(text, _DQ, i + 1, {})


def shell_value_end(text: str, start: int = 0, known: Optional[_Known] = None) -> Optional[int]:
    """End index of the shell value that begins at ``start``, or None when no value
    starts there. An unclosed quote ends at ``len(text)``, an unbalanced substitution at
    the end of its line; never a tail is left over. Calls on one text can share ``known``."""
    if not isinstance(text, str):
        raise TypeError("shell_value_end() needs str")
    end = _read(text, _VALUE, start, {} if known is None else known)
    return end if end > start else None


_Repl = Union[str, Callable[["re.Match[str]"], str]]


class SecretPattern(NamedTuple):
    # A regex that matches only a value prefix (lastindex 1) is extended by ``mask``.
    name: str
    regex: "re.Pattern[str]"
    repl: _Repl


def _p(name: str, pattern: str, repl: _Repl = SECRET, flags: int = 0) -> SecretPattern:
    return SecretPattern(name, re.compile(pattern, flags), repl)


PATTERNS: List[SecretPattern] = [
    # Two phases, fixed by _VALUE_AFTER_PREFIX, not by position: phase 1 runs every
    # whole-value mask (secret_assignment, long_value, then any '=' value that holds a
    # token fragment) on the text no fragment has touched; phase 2 runs the fragments.
    # So a fragment can never cut a value short. The name stays, only the value goes.
    _p(
        "secret_assignment",
        # Anchored at the start of a name, with the keyword test in a lookahead (never
        # re-entered): otherwise a long word run backtracks quadratically and hangs callers.
        # Group 2 is an app password (four groups of four letters, "=" or ": "), taken whole:
        # a shell reading would end at its first space. Without it the value is a shell value.
        r"(?<![\w-])(?=[\w-]*?(?:KEY|TOKEN|SECRET|PASSWORD|_(?:PASS|PASSWD|PASSPHRASE)(?![\w-])))"
        r"([\w-]*(?:=|:[ \t]+))(?:((?:(?<!=)[\"'])?" + FOUR_GROUPS + r"[\"']?)"
        r"|(?<==)(?!<secret>)(?=\S))",
        r"\1" + SECRET,
        re.IGNORECASE,
    ),
    _p("sk_key", r"\bsk-[A-Za-z0-9][A-Za-z0-9_-]{15,}"),
    _p("github_token", r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    _p("aws_key_id", r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    _p("slack_token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    _p("bearer", r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    # To the end of the line: a quote inside a header value must not end the masking.
    _p("authorization_header", r"\bAuthorization:[^\r\n]*", flags=re.IGNORECASE),
    # An unterminated block is masked to the end: fail-closed.
    _p("pem_block", r"-----BEGIN [A-Z0-9 ]+-----.*?(?:-----END [A-Z0-9 ]+-----|\Z)", flags=re.DOTALL),
    # Tried once per word, at its first "eyJ": from each one, a long "eyJ-eyJ-" is quadratic.
    _p(
        "jwt",
        r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-])((?:(?!\beyJ)[A-Za-z0-9_-])*)"
        r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
        r"\1" + SECRET,
    ),
    # Only in an '=' position or as a header value: a loose sha or id stays. After '='
    # the whole shell value goes (also when quoted); a header value goes to the next space.
    # A header name is read once, from the start of its word (also "--Header:"), and {40} is
    # enough in a lookahead: {40,} reads a long "====" again from every "=".
    _p(
        "long_value",
        r"(=)(?!<secret>)(?=(?:\$?[\"'])?" + _CHARS + r"{40})"
        + r"|(?<![\w-])((?=[\w-]*?\b[A-Za-z])[\w-]*:[ \t]+)(?!<secret>)(?=" + _CHARS + r"{40})\S+",
        lambda m: (m.group(1) or m.group(2)) + SECRET,
    ),
]


_VALUE_AFTER_PREFIX = {"secret_assignment", "long_value"}
_WHOLE = [p for p in PATTERNS if p.name in _VALUE_AFTER_PREFIX]
_FRAGMENTS = [p for p in PATTERNS if p.name not in _VALUE_AFTER_PREFIX]
# Phase 1, last: a shell word (after '=', or at a word start that is no NAME=/--flag=
# prefix, so the name stays) holding an in-word fragment goes whole; the three that run
# past a word stay phase 2, so a bare "Authorization:" cannot hide the value after it.
_IN_WORD = [p for p in _FRAGMENTS if p.name not in {"bearer", "authorization_header", "pem_block"}]
_FRAGMENT_VALUE = SecretPattern("fragment_value", re.compile(r"(=|(?<!\S)(?![\w-]+=))(?!<secret>)(?=\S)"), r"\1" + SECRET)


def find(text: str) -> List[str]:
    """Names of the patterns that match ``text``; never the matched value."""
    if not isinstance(text, str):
        raise TypeError("find() needs str")
    return [p.name for p in PATTERNS if p.regex.search(text)]


def mask(text: str) -> str:
    """Replace every match with ``<secret>``; raises TypeError on a non-str."""
    if not isinstance(text, str):
        raise TypeError("mask() needs str")
    for p in _WHOLE:
        text = _mask_one(p, text, True)
    # No fragment holds a space, "=" or backslash, so none crosses the start or end of a value.
    fragments = sorted((m.start() for p in _IN_WORD for m in p.regex.finditer(text)), reverse=True)
    text = _mask_one(_FRAGMENT_VALUE, text, True, fragments)
    for p in _FRAGMENTS:
        text = _mask_one(p, text, False)
    return text


def _mask_one(p: SecretPattern, text: str, whole: bool, needed: Optional[List[int]] = None) -> str:
    """``needed``: positions, last one first; only a value that holds one of them is masked."""
    out, pos = [], 0
    known: _Known = {}
    for m in p.regex.finditer(text):
        if m.start() < pos:
            continue
        end = m.end()
        if needed is not None:
            while needed and needed[-1] < end:
                needed.pop()
            if not needed:
                break
        if m.lastindex == 1 and whole:
            end = shell_value_end(text, end, known) or end
            if needed is not None and end <= needed[-1]:
                continue
        out.append(text[pos:m.start()])
        out.append(m.expand(p.repl) if isinstance(p.repl, str) else p.repl(m))
        pos = end
    out.append(text[pos:])
    return "".join(out)
