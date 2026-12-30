"""Shell side of ``check_env_reads.py`` (PR-9b): find ``VNX_*`` reads and embedded Python.

``scan(text)`` yields ``(kind, line, value, function)``: ``read`` (value is the name), ``composed``
(a name built at run time), ``python`` (source of a heredoc or ``-c`` word) and ``lexfail``
(the file could not be followed to its end, so there is no verdict on it).
``printenv`` and ``-v`` count only in command position: at a command start, after a keyword, prefix or assignment.
Not followed: a command word split by quotes, ``eval``, variable or substituted Python, a split heredoc delimiter,
``printenv`` operands after a substitution with a space, ``(`` or backtick; a command after a leading redirection,
after another prefix (``sudo``, ``timeout``), or in a ``case`` inside a quoted ``$(...)``.
"""
from __future__ import annotations

import re
from bisect import bisect_left
from typing import NamedTuple

SHEBANG = re.compile(rb"#!.*\b(?:ba|da|z|k)?sh\b")
_IDENT = re.compile(r"[A-Za-z_]\w*")
_NAME = re.compile(r"VNX_[A-Z0-9_]*[A-Z0-9]_*")
_UNIT = re.compile(r"\\.|.", re.S)  # one character, or a backslash with what it escapes
_PART = re.compile(r"""\$'((?:\\.|[^'\\])*)'|\$?"([^"$`\\]*)("?)|'([^']*)'|\\?(\w+)""")
_ANSI = re.compile(r"\\(x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|U[0-9A-Fa-f]{1,8}|[0-7]{1,3}|.)", re.S)
_ESCAPES = dict(zip("abeEfnrtv\\'\"?", "\a\b\x1b\x1b\f\n\r\t\v\\'\"?"))
_HEREDOC = re.compile(r"<<(-?)[ \t]*(\\?)(['\"]?)([A-Za-z_]\w*)\3")
_TEST = re.compile(r"(?:(printenv)|\[\[?[ \t]+(?:![ \t]+)?-v|test[ \t]+-v)[ \t]+")
_OPERAND = re.compile(r"""[ \t]*(?!#)((?:"(?:\\.|[^"\\])*"|'[^']*'|\\.|[^\s;|&<>()`'"\\])+)""")
_BLANK = r"(?:[ \t]|\\\n)"
_WORD = r"""(?:"(?:\\.|[^"\\])*"|'[^']*'|\\[^\n]|\$\(\((?:[^()])*\)\)|\$\([^()]*\)|`[^`]*`|[^\s"'\\;|&()<>`])"""
# An option that takes an operand must take it: one way to read each text, so no exponential backtracking.
_OPTION = rf"(?:-[uCaEInPLsd]{_BLANK}+(?!-){_WORD}+|(?!-[uCaEInPLsd][ \t])-{_WORD}*)"
# What may stand between the start of a command and ``printenv``, ``[ -v`` or ``test -v``.
_PREFIX = re.compile(
    rf"{_BLANK}*(?:(?:(?:!|if|then|else|elif|do|while|until|function{_BLANK}+[\w:-]+"
    rf"|(?:time|command|builtin|exec|env|nohup|xargs)(?:{_BLANK}+{_OPTION})*)"
    rf"|[A-Za-z_]\w*(?:\[[^\]\n]*\])?\+?={_WORD}*){_BLANK}+)*", re.S)
_BARE = re.compile(r"(?<![\w$])VNX_\w+(?![\w$])(?!\s*=(?!=))")
_PYTHON = r"(?:\bpython[\d.]*|\$\{?\w*(?:PY|py)\w*\}?)"
_DASH_C = re.compile(_PYTHON + r"[\"']?[^|;&\n]*\s-[A-Za-z]*c[ \t]*$")
_FEEDS_PYTHON = re.compile(_PYTHON + r"|\.py\b")
_FUNCTION = re.compile(r"^([ \t]*)(?:function[ \t]+([\w:-]+)|([\w:-]+)[ \t]*\(\))")


class Item(NamedTuple):
    kind: str
    line: int
    value: str
    function: str


def _functions(lines: list) -> list:
    """The function name per line: from a header to the ``}`` at the indentation of that header."""
    owners, name, closer = [], "<module>", None
    for line in lines:
        head = _FUNCTION.match(line) if closer is None else None
        if head:
            name, closer = head.group(2) or head.group(3), head.group(1) + "}"
        owners.append(name)
        if closer is not None and (line.rstrip() == closer or (head and line.rstrip().endswith("}"))):
            name, closer = "<module>", None
    return owners


def _ansi(body: str) -> str | None:
    """The text of ``$'...'``; None for an escape that is not decoded (``\\c``, NUL, no character)."""
    bad = []
    def one(found) -> str:
        code = found[1]
        base = 8 if code[0] in "01234567" else 16 if len(code) > 1 else 0
        if base and 0 < (number := int(code if base == 8 else code[1:], base)) <= 0x10FFFF:
            return chr(number)
        if base or code == "c":
            bad.append(code)
        return _ESCAPES.get(code, "\\" + code)  # bash keeps an unknown escape as it is
    text = _ANSI.sub(one, body)
    return None if bad else text


def _unescape(raw: str, chars: str) -> str:
    """Remove the shell's backslashes; a joined line is given back after it, so numbers hold."""
    owed = []
    def one(found) -> str:
        if found[1] == "\n":
            owed.append("\n")
        if found[1]:
            return found[1].strip("\n")
        blank, owed[:] = "\n" + "".join(owed), []
        return blank
    return re.sub(rf"\\([{chars}\n])|\n", one, raw)


def _escaped(text: str, k: int) -> bool:
    """Whether an odd number of backslashes stands before ``text[k]``."""
    n = k
    while n > 0 and text[n - 1] == "\\":
        n -= 1
    return (k - n) % 2 == 1


def _logical(text: str, i: int):
    """``(start, end, view, index)``; ``index`` maps a joined ``view`` back, None: ``view`` is ``text``."""
    start = text.rfind("\n", 0, i)
    while start >= 0 and _escaped(text, start):
        start = text.rfind("\n", 0, start)
    end = text.find("\n", i)
    while end >= 0 and _escaped(text, end):
        end = text.find("\n", end + 1)
    start, end = start + 1, len(text) if end < 0 else end
    if text.find("\\\n", start, end + 1) < 0:
        return start, end, text, None
    units = [m for m in _UNIT.finditer(text, start, end + 1) if m[0] != "\\\n"]
    index = [k for m in units for k in range(*m.span())]
    index.append(index[-1] + 1 if index else len(text))
    return start, end, "".join(m[0] for m in units), index


class _Scanner:
    def __init__(self, text: str, base: int, owners: list, mode: str):
        self.text, self.base, self.owners = text, base, owners
        self.stack, self.items, self.heredocs = [mode], [], []
        self.word = None  # [start, parts] of the ``python -c`` word that is being read
        self.depth = 0  # the stack depth of that word; deeper text belongs to a substitution
        self.newlines = [m.start() for m in re.finditer("\n", text)]
        self.logical = (0, -1, text, None)  # the logical line that was joined last, in this scan only
        self.start = 0  # where the current command starts
        self.outer = []  # per open ``(`` or backtick: the start to go back to, None: a new command follows it

    def view(self, i: int):
        """``(view, lo, pos, raw)``: the logical line of ``i``, where it starts and where ``i`` is."""
        if not self.logical[0] <= i <= self.logical[1]:
            self.logical = _logical(self.text, i)
        start, _, view, index = self.logical
        if index is None:
            return view, start, i, lambda j: j
        return view, 0, bisect_left(index, i), index.__getitem__

    def in_word(self) -> bool:
        return self.word is not None and len(self.stack) == self.depth

    def line(self, i: int) -> int:
        return self.base + bisect_left(self.newlines, i)

    def emit(self, kind: str, i: int, value: str = ""):
        line = self.line(i)
        self.items.append(Item(kind, line, value, self.owners[min(line, len(self.owners)) - 1]))

    def open_command(self, kind: str, start: int, outer: int | None):
        self.stack.append(kind)
        self.outer.append(outer)
        self.start = start

    def close_command(self, end: int):
        self.stack.pop()
        outer = self.outer.pop()
        self.start = end if outer is None else outer

    def commands(self, i: int) -> bool:
        """Whether the word at ``i`` stands where the shell starts a command."""
        return _PREFIX.fullmatch(self.text, self.start, i) is not None

    def separates(self, i: int) -> bool:
        """``;|&{`` that ends a command; not the ``&`` or ``|`` of a redirection."""
        c, before, after = self.text[i], self.text[i - 1:i], self.text[i + 1:i + 2]
        if c == "{":
            return after in (" ", "\t", "\n")
        return c == ";" or (c in "|&" and before not in ("<", ">") and not (c == "&" and after == ">"))

    def quoted(self) -> bool:
        return next(s for s in reversed(self.stack) if s != "param") in ("dq", "heredoc")

    def dollar(self, i: int) -> int:
        text, _, p, raw = self.view(i)
        if text.startswith("$((", p):
            self.stack.append("arith")
            return raw(p + 3)
        if text.startswith("$(", p):
            self.open_command("paren", raw(p + 2), self.start)
            return raw(p + 2)
        if text.startswith("$'", p) and not self.quoted():
            return self.ansi(i, raw(p + 2))
        if text.startswith('$"', p) and not self.quoted():
            self.open_word(i)
            return raw(p + 1)
        brace = text.startswith("${", p)
        start = p + 1 + brace
        prefix = text[start] if brace and text[start:start + 1] in ("#", "!") else ""
        found = _IDENT.match(text, start + len(prefix))
        if brace:
            self.stack.append("param")
        if not found:
            return raw(start)
        name, rest = found.group(), text[found.end():found.end() + 3]
        if name.startswith("VNX_") and name != "VNX_" and not (name.endswith("_") and rest.startswith("$")):
            self.emit("read", i, name)
        if (name.startswith("VNX_") and name.endswith("_") and rest.startswith("$")) or (
                prefix == "!" and rest[:3] not in ("[@]", "[*]")):
            self.emit("composed", i, text[p:found.end()])
        return raw(found.end())

    def ansi(self, i: int, start: int) -> int:
        end = re.compile(r"(?:\\.|[^'\\])*'", re.S).match(self.text, start)
        if not end:
            return self.fail(i)
        self.open_word(i)
        if self.in_word():
            if (decoded := _ansi(self.text[start:end.end() - 1])) is None:
                self.emit("lexfail", i, "ANSI-C escape that is not decoded")
            self.word[1].append(decoded or "")
            if "\n" in (decoded or ""):
                self.flat = "flat"  # decoded lines are not lines of the file: report the word's line
        return end.end()

    def test_word(self, i: int, text: str, pos: int):
        """The word after ``printenv`` or ``-v``, its quoted parts put together."""
        word = ""
        while part := _PART.match(text, pos):
            ansi, double, closed, single, bare = part.groups()
            word += _ansi(ansi) or "" if ansi is not None else double or single or bare or ""
            pos = part.end()
            if double is not None and not closed:
                break
        if name := re.match(r"VNX_\w*", word):
            composed = text[pos:pos + 1] in (("$",) if self.stack[-1] == "tick" else ("$", "`"))
            self.emit("composed" if composed else "read", i, name.group())

    def operands(self, i: int, text: str, pos: int):
        """Every operand of ``printenv``, up to the end of the command. Options name no ``VNX_``."""
        while found := _OPERAND.match(text, pos):
            self.test_word(i, text, found.start(1))
            pos = found.end()

    def fail(self, i: int) -> int:
        self.emit("lexfail", i, "unterminated quote or heredoc")
        return len(self.text)

    def bodies(self, i: int) -> int:
        """Consume the heredoc bodies that start at ``i``, the first character after the newline."""
        for dash, literal, tag, python in self.heredocs:
            end = re.compile(("^\t*" if dash else "^") + tag + "$", re.M).search(self.text, i)
            if not end:
                return self.fail(i - 1)
            body, line = self.text[i:end.start()], self.line(i)
            if not literal:
                self.items += scan(body, line, self.owners, "heredoc")
            if python:
                source = body if literal else _unescape(body, r"$`\\")
                source = re.sub(r"(?m)^\t+", "", source) if dash else source
                self.items.append(Item("python", line, source, ""))
            i = end.end() + 1
        self.heredocs = []
        return i

    def end_word(self):
        if self.word and self.word[1]:
            self.items.append(Item("python", self.line(self.word[0]), "".join(self.word[1]), self.flat))
        self.word = None

    def step(self, i: int) -> int:
        text, top, c = self.text, self.stack[-1], self.text[i]
        if self.in_word() and top in ("code", "paren", "tick") and c in " \t\n;|&)<>`":
            self.end_word()
        if c == "\\":
            view, _, pos, _ = self.view(i + 1)
            eval_name = re.compile(r"\$\{?VNX_(?:\w*_)?\$").match(view, pos)
            if eval_name:
                self.emit("composed", i, eval_name.group())
            if self.in_word() and top != "dq" and text[i + 1:i + 2] != "\n":
                self.word[1].append(text[i + 1:i + 2])
            return i + 2
        if c == "$":
            return self.dollar(i)
        if c == "`":
            self.close_command(self.start) if top == "tick" else self.open_command("tick", i + 1, self.start)
        elif top == "heredoc":
            pass
        elif c == '"':
            if top == "dq":
                self.stack.pop()
                if self.in_word():
                    self.word[1].append(_unescape(text[self.word.pop():i], r'$`"\\'))
            else:
                self.open_word(i)
                if self.in_word():
                    self.word.append(i + 1)
                self.stack.append("dq")
        elif top == "dq":
            pass
        elif c == "'" and not self.quoted():
            end = text.find("'", i + 1)
            if end < 0:
                return self.fail(i)
            self.open_word(i)
            if self.in_word():
                self.word[1].append(text[i + 1:end])
            return end + 1
        elif c == "}" and top == "param":
            self.stack.pop()
        elif top != "param":
            end = self.command(i)
            if end == i + 1 and c != "(" and self.in_word():
                self.word[1].append(c)
            return end
        return i + 1

    def open_word(self, i: int):
        if not self.word and self.stack[-1] in ("code", "paren", "tick"):
            view, lo, pos, _ = self.view(i)
            flag = pos
            while flag > lo and view[flag - 1] in " \t":
                flag -= 1
            if view[flag - 1:flag] == "c" and _DASH_C.search(view, lo, pos):
                self.word, self.depth, self.flat = [i, []], len(self.stack), ""

    def command(self, i: int) -> int:
        """Comments, parentheses, arithmetic and heredocs: only outside quotes and ``${...}``."""
        top, c = self.stack[-1], self.text[i]
        if c == "\n" and top != "arith":  # a line end is not part of the next line, also after a comment
            self.start = self.bodies(i + 1) if self.heredocs else i + 1
            return self.start
        text, lo, p, raw = self.view(i)
        if top == "arith":
            found = _BARE.match(text, p)
            if found:
                self.emit("read", i, found.group())
                return raw(found.end())
            if text.startswith("))", p):
                self.stack.pop()
                return raw(p + 2)
        elif c == "#" and (i == 0 or self.text[i - 1] in " \t\n;&|()"):
            end = self.text.find("\n", i)
            return len(self.text) if end < 0 else end
        elif text.startswith("<<<", p):
            return raw(p + 3)
        elif found := _HEREDOC.match(text, p):
            dash, slash, quote, tag = found.groups()
            opener = text[lo:self.logical[1] if self.logical[3] is None else len(text)]
            python = bool(_FEEDS_PYTHON.search(opener)) or tag.startswith("PY")
            self.heredocs.append((dash, slash or quote, tag, python))
            return raw(found.end())
        elif text.startswith("((", p):
            self.stack.append("arith")
            return raw(p + 2)
        elif (found := _TEST.match(text, p)) and self.commands(i):
            (self.operands if found[1] else self.test_word)(i, text, found.end())
            return raw(found.end())
        if c == "(":
            # A substitution or array gives back the outer command; after any other ``)`` a new one starts.
            self.open_command("paren", i + 1, self.start if self.text[i - 1:i] in ("$", "<", ">", "=") else None)
        elif c == ")" and self.stack[-1] == "paren":
            self.close_command(i + 1)
        elif c == ")" or self.separates(i):
            self.start = i + 1
        return i + 1


def scan(text: str, base: int = 1, owners: list | None = None, mode: str = "code") -> list:
    scanner = _Scanner(text, base, owners or _functions(text.split("\n")), mode)
    i = 0
    while i < len(text):
        i = scanner.step(i)
    scanner.end_word()
    if len(scanner.stack) > 1 or scanner.heredocs:
        scanner.emit("lexfail", len(text), f"unclosed {scanner.stack[-1]} or heredoc at end of text")
    return [item._replace(value=m.group()) if item.kind == "read" and (m := _NAME.match(item.value)) else item
            for item in scanner.items]
