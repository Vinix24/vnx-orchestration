"""Shell side of ``check_env_reads.py`` (PR-9b): find ``VNX_*`` reads and embedded Python.

``scan(text)`` yields ``(kind, line, value, function)``: ``read`` (value is the name), ``composed``
(a name built at run time), ``python`` (source of a heredoc or ``-c`` word) and ``lexfail``
(the file could not be followed to its end, so there is no verdict on it).
"""
from __future__ import annotations

import re
from typing import NamedTuple

SHEBANG = re.compile(rb"#!.*\b(?:ba|da|z|k)?sh\b")
_IDENT = re.compile(r"[A-Za-z_]\w*")
_NAME = re.compile(r"VNX_[A-Z0-9_]*[A-Z0-9]_*")
_HEREDOC = re.compile(r"<<(-?)[ \t]*(\\?)(['\"]?)([A-Za-z_]\w*)\3")
_TEST = re.compile(r"(?:printenv|\[\[?[ \t]+(?:![ \t]+)?-v|test[ \t]+-v)[ \t]+(?=[\"']?(VNX_\w*)(\$?))")
_BARE = re.compile(r"(?<![\w$])VNX_\w+(?![\w$])(?!\s*=(?!=))")
_PYTHON = r"(?:\bpython[\d.]*|\$\{?\w*(?:PY|py)\w*\}?)"
_DASH_C = re.compile(_PYTHON + r"[\"']?[^|;&\n]*\s-[A-Za-z]*c[ \t]+$")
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


class _Scanner:
    def __init__(self, text: str, base: int, owners: list, mode: str):
        self.text, self.base, self.owners = text, base, owners
        self.stack, self.items, self.heredocs = [mode], [], []
        self.word = None  # [start, parts] of the ``python -c`` word that is being read

    def line(self, i: int) -> int:
        return self.base + self.text.count("\n", 0, i)

    def emit(self, kind: str, i: int, value: str = ""):
        line = self.line(i)
        self.items.append(Item(kind, line, value, self.owners[min(line, len(self.owners)) - 1]))

    def quoted(self) -> bool:
        return next(s for s in reversed(self.stack) if s != "param") in ("dq", "heredoc")

    def dollar(self, i: int) -> int:
        text = self.text
        if text.startswith("$((", i):
            self.stack.append("arith")
            return i + 3
        if text.startswith("$(", i):
            self.stack.append("paren")
            return i + 2
        if text.startswith("$'", i) and not self.quoted():
            end = re.compile(r"(?:\\.|[^'\\])*'", re.S).match(text, i + 2)
            return end.end() if end else self.fail(i)
        brace = text.startswith("${", i)
        start = i + 1 + brace
        prefix = text[start] if brace and text[start:start + 1] in ("#", "!") else ""
        found = _IDENT.match(text, start + len(prefix))
        if brace:
            self.stack.append("param")
        if not found:
            return start
        name, rest = found.group(), text[found.end():found.end() + 3]
        if name.startswith("VNX_") and name != "VNX_" and not (name.endswith("_") and rest.startswith("$")):
            self.emit("read", i, name)
        if (name.startswith("VNX_") and name.endswith("_") and rest.startswith("$")) or (
                prefix == "!" and rest[:3] not in ("[@]", "[*]")):
            self.emit("composed", i, text[i:found.end()])
        return found.end()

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
                source = body if literal else re.sub(r"\\([$`\\])", r"\1", body)
                source = re.sub(r"(?m)^\t+", "", source) if dash else source
                self.items.append(Item("python", line, source, ""))
            i = end.end() + 1
        self.heredocs = []
        return i

    def end_word(self):
        if self.word and self.word[1]:
            self.items.append(Item("python", self.line(self.word[0]), "".join(self.word[1]), ""))
        self.word = None

    def step(self, i: int) -> int:
        text, top, c = self.text, self.stack[-1], self.text[i]
        if self.word and top in ("code", "paren") and c in " \t\n;|&)<>":
            self.end_word()
        if c == "\\":
            eval_name = re.match(r"\$\{?VNX_(?:\w*_)?\$", text[i + 1:])
            if eval_name:
                self.emit("composed", i, eval_name.group())
            return i + 2
        if c == "$":
            return self.dollar(i)
        if c == "`":
            self.stack.pop() if top == "tick" else self.stack.append("tick")
        elif top == "heredoc":
            pass
        elif c == '"':
            if top == "dq":
                self.stack.pop()
                if self.word:
                    self.word[1].append(re.sub(r"\\([$`\"\\])", r"\1", text[self.word.pop():i]))
            else:
                self.open_word(i)
                self.stack.append("dq")
                if self.word:
                    self.word.append(i + 1)
        elif top == "dq":
            pass
        elif c == "'" and not self.quoted():
            end = text.find("'", i + 1)
            if end < 0:
                return self.fail(i)
            self.open_word(i)
            if self.word:
                self.word[1].append(text[i + 1:end])
            return end + 1
        elif c == "}" and top == "param":
            self.stack.pop()
        elif top != "param":
            return self.command(i)
        return i + 1

    def open_word(self, i: int):
        if not self.word and self.stack[-1] in ("code", "paren"):
            if _DASH_C.search(self.text[:i].replace("\\\n", " ").rsplit("\n", 1)[-1]):
                self.word = [i, []]

    def command(self, i: int) -> int:
        """Comments, parentheses, arithmetic and heredocs: only outside quotes and ``${...}``."""
        text, top, c = self.text, self.stack[-1], self.text[i]
        if top == "arith":
            found = _BARE.match(text, i)
            if found:
                self.emit("read", i, found.group())
                return found.end()
            if text.startswith("))", i):
                self.stack.pop()
                return i + 2
        elif c == "#" and (i == 0 or text[i - 1] in " \t\n;&|()"):
            end = text.find("\n", i)
            return len(text) if end < 0 else end
        elif c == "\n" and self.heredocs:
            return self.bodies(i + 1)
        elif text.startswith("<<<", i):
            return i + 3
        elif found := _HEREDOC.match(text, i):
            dash, slash, quote, tag = found.groups()
            opener = text[text.rfind("\n", 0, i) + 1:(text.find("\n", i) + 1 or len(text))]
            python = bool(_FEEDS_PYTHON.search(opener)) or tag.startswith("PY")
            self.heredocs.append((dash, slash or quote, tag, python))
            return found.end()
        elif text.startswith("((", i):
            self.stack.append("arith")
            return i + 2
        elif found := _TEST.match(text, i):
            self.emit("composed" if found.group(2) else "read", i, found.group(1))
            return found.end()
        if c == "(":
            self.stack.append("paren")
        elif c == ")" and self.stack[-1] == "paren":
            self.stack.pop()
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
