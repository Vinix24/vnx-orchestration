"""Generate the codex operator rules (``AGENTS.md``) from the Claude source ``CLAUDE.md`` (HB-2).

Codex does not resolve ``@``-imports and everything in ``AGENTS.md`` is sent to OpenAI on every
turn. So only files on the allow-list (registry key ``VNX_CODEX_INSTRUCTION_SOURCES``, globs
relative to the Claude config dir, default empty) are inlined; any other import becomes one
pointer line. ``CLAUDE.md`` itself is read for its imports, but its own text is shared only when
it is on the list too. The result lives in one marked block; bytes outside it are kept.
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import sys
from pathlib import Path
from typing import List, NamedTuple, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config_registry
import secret_patterns
from atomic_io import atomic_write_text, slot_lock

ALLOW_KEY = "VNX_CODEX_INSTRUCTION_SOURCES"
ROOT_NAME = "CLAUDE.md"
TARGET_NAME = "AGENTS.md"
BEGIN = "<!-- VNX:BEGIN CODEX-OPERATOR-RULES -->"
END = "<!-- VNX:END CODEX-OPERATOR-RULES -->"
EXIT_CODES = {"current": 0, "stale": 1, "missing": 2, "refused": 3, "unverified": 4}

_POINTER = "(not shared with codex: "
_FENCE = re.compile(r"^\s*(```|~~~)")
_CODE_SPAN = re.compile(r"`[^`\n]*`")
_IMPORT = re.compile(r"(?<![^\s(\[])@((?:~/|\.{1,2}/|/)?[A-Za-z0-9_.\-/]+)")
_ALONE = re.compile(r"^\s*(?:[-*]\s+)?@\S+\s*$")


class SyncError(Exception):
    """A run that must not report success; ``state`` is ``refused`` or ``unverified``."""

    def __init__(self, state: str, reason: str) -> None:
        super().__init__(reason)
        self.state = state


class Source(NamedTuple):
    rel: str
    sha256: str

    @property
    def canary(self) -> str:
        return f"vnx-canary-{self.sha256[:12]}"


def source_dir() -> Path:
    return Path(os.path.abspath(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"))


def target_path() -> Path:
    return Path(os.path.abspath(os.environ.get("CODEX_HOME") or Path.home() / ".codex")) / TARGET_NAME


def allow_list() -> List[str]:
    value, origin = config_registry.resolve_with_source(
        ALLOW_KEY, use_default_resolver=False, strict_resolver=True)
    if value is None:
        raise SyncError("unverified", f"{ALLOW_KEY} cannot be read ({origin})")
    entries = [e.strip() for e in value.split(",") if e.strip()]
    for entry in entries:
        if os.path.isabs(entry) or entry.startswith("~") or ".." in entry.split("/"):
            raise SyncError("refused", f"{ALLOW_KEY} has an entry that is not relative to the source dir")
    return entries


def _allowed(rel: str, entries: List[str]) -> bool:
    """Segment-wise glob match: ``*`` never crosses a ``/``."""
    parts = rel.split("/")
    if parts[0] == "..":
        return False
    for entry in entries:
        pattern = os.path.normpath(entry).split("/")
        if len(pattern) == len(parts) and all(map(fnmatch.fnmatchcase, parts, pattern)):
            return True
    return False


def _scan(text: str, origin: str) -> None:
    hits = secret_patterns.find(text)
    if hits:
        raise SyncError("refused", f"secret pattern {', '.join(hits)} matched in {origin}")


class _Renderer:
    def __init__(self, root: Path, entries: List[str]) -> None:
        self.root = root
        self.entries = entries
        self.sources: List[Source] = []
        self.seen: set = set()

    def _read(self, path: Path, rel: str, shared: bool) -> str:
        """Read one source; a shared one must still be on the list after symlinks resolve."""
        try:
            real = path.resolve(strict=True)
            if shared:
                real_rel = os.path.relpath(real, self.root.resolve(strict=True))
                if not _allowed(real_rel, self.entries):
                    raise SyncError("refused", f"{rel} is a link to a file that is not on the allow-list")
            data = real.read_bytes()
            text = data.decode("utf-8")
        except (OSError, RuntimeError, UnicodeDecodeError) as exc:
            raise SyncError("unverified", f"source {rel} is unreadable ({type(exc).__name__})") from None
        self.seen.add(str(real))
        self.sources.append(Source(rel, hashlib.sha256(data).hexdigest()))
        if shared:
            if BEGIN in text or END in text:
                raise SyncError("refused", f"{rel} contains a block marker")
            _scan(text, rel)
        return text

    def expand(self, path: Path, rel: str, shared: bool) -> List[str]:
        """The lines codex gets for one file; with ``shared`` false only its imports count."""
        out: List[str] = []
        fenced = False
        for line in self._read(path, rel, shared).splitlines():
            fence = bool(_FENCE.match(line))
            targets = [] if fenced or fence else self._imports(line)
            fenced ^= fence
            if shared and not (targets and _ALONE.match(line)):
                out.append(line)
            for target in targets:
                out.extend(self._import(path.parent, target, rel))
        return out

    @staticmethod
    def _imports(line: str) -> List[str]:
        found = (t.rstrip(".") for t in _IMPORT.findall(_CODE_SPAN.sub(" ", line)))
        return [t for t in found if "/" in t or t.endswith(".md")]

    def _import(self, base: Path, target: str, importer: str) -> List[str]:
        if target.startswith("~/"):
            path = Path.home() / target[2:]
        else:
            path = base / target
        path = Path(os.path.normpath(path))
        rel = os.path.relpath(path, self.root)
        if not _allowed(rel, self.entries):
            _scan(rel, importer)
            return [f"{_POINTER}{rel})"]
        if os.path.realpath(path) in self.seen:
            return [f"(already included above {rel})"]
        return self.expand(path, rel, True)


def render(entries: List[str], source: Path, target: Path) -> str:
    """The marked block, without a trailing newline."""
    dirs = f"source-dir {source}\ntarget-dir {target.parent}"
    if "-->" in dirs or dirs.count("\n") != 1:
        raise SyncError("refused", "a directory name cannot be written in the header comment")
    renderer = _Renderer(source, entries)
    if entries:
        root_shared = _allowed(ROOT_NAME, entries)
        body = renderer.expand(source / ROOT_NAME, ROOT_NAME, root_shared)
        if not root_shared:
            body.insert(0, f"{_POINTER}{ROOT_NAME})")
    else:
        body = ["Nothing is shared with codex: the allow-list is empty."]
    header = [f"source {s.rel} sha256 {s.sha256} canary {s.canary}" for s in renderer.sources]
    block = "\n".join([BEGIN, "<!--", dirs, *header, "-->", *body, END])
    # The pointer prefix reads as a header name to the long_value pattern; paths are scanned as is.
    _scan(block.replace(_POINTER, "(not shared "), "the rendered block")
    return block


def _checked_target(target: Path) -> Path:
    """Resolve the target once and refuse one inside a git work tree."""
    try:
        real = target.resolve()
        inside = any((parent / ".git").exists() for parent in real.parents)
    except (OSError, RuntimeError) as exc:
        raise SyncError("unverified", f"target cannot be resolved ({type(exc).__name__})") from None
    if inside:
        raise SyncError("refused", f"target {real} is inside a git work tree")
    return real


def _read_target(real: Path) -> Optional[str]:
    """The current target text, ``None`` only when the file does not exist."""
    try:
        return real.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise SyncError("unverified", f"target is unreadable ({type(exc).__name__})") from None


def _block_span(text: str) -> Optional[Tuple[int, int]]:
    begins, ends = text.count(BEGIN), text.count(END)
    if begins == ends == 0:
        return None
    start, stop = text.find(BEGIN), text.find(END)
    if begins != 1 or ends != 1 or stop < start:
        raise SyncError("refused", "the block markers in the target are broken")
    return start, stop + len(END)


def _merge(old: str, block: str) -> str:
    span = _block_span(old)
    if span:
        return old[:span[0]] + block + old[span[1]:]
    glue = "" if not old or old.endswith("\n") else "\n"
    return f"{old}{glue}{block}\n"


def generate() -> Path:
    """Write the block; raises :class:`SyncError` when nothing was shared or written."""
    entries = allow_list()
    source, target = source_dir(), target_path()
    real = _checked_target(target)
    try:
        with slot_lock(real):
            block = render(entries, source, target)
            atomic_write_text(real, _merge(_read_target(real) or "", block))
    except OSError as exc:
        raise SyncError("unverified", f"target cannot be written ({type(exc).__name__})") from None
    if not entries:
        raise SyncError("refused", "no allow-list")
    return real


def check() -> Tuple[str, str]:
    """``(state, reason)``; the state is a key of :data:`EXIT_CODES`."""
    try:
        entries = allow_list()
        if not entries:
            raise SyncError("refused", "no allow-list")
        source, target = source_dir(), target_path()
        real = _checked_target(target)
        block = render(entries, source, target)
        old = _read_target(real)
        span = None if old is None else _block_span(old)
    except SyncError as exc:
        return exc.state, str(exc)
    if span is None:
        return "missing", f"no generated block in {target}"
    if old[span[0]:span[1]] != block:
        return "stale", "the block differs from what the sources give now"
    return "current", ""
