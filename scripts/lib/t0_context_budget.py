#!/usr/bin/env python3
"""t0_context_budget — how full is a T0 session's context window, and which rotation band is it in.

Operator decision 2026-09-25: a T0 orchestrator MUST rotate at 500K context. This module is
the measurement half of that rule; ``scripts/hooks/t0_context_guard.py`` is the enforcement
half and ``scripts/t0_rotate_spawn.sh`` the execution half.

MEASUREMENT. Claude Code writes the session transcript as JSONL at the ``transcript_path``
every hook receives. Each ``type: assistant`` line carries ``message.usage`` for the request
that produced it, and the prompt side of that request IS the context the model saw:

    input_tokens + cache_read_input_tokens + cache_creation_input_tokens

(measured by T0 on its own transcript on main 5c358f3e: 426.361). The LAST such line is the
current context size. Output tokens are not counted: they become input on the next request
and show up there.

Lines that do not describe a real request are skipped:
  - ``isSidechain: true`` — a subagent's own context, not T0's;
  - ``message.model == "<synthetic>"`` — harness-written messages (API errors, interrupts)
    that carry an all-zero usage block and would read as an empty context.

AFTER A COMPACTION (OI-2072). The usage before a ``compact_boundary`` entry describes the
context that was compacted away: measured 270,776 before a boundary against 89,369 after it.
The backwards scan therefore stops at a non-sidechain ``compact_boundary`` that is newer than
the last real assistant entry, and returns its ``compactMetadata.postTokens`` when that is a
non-negative integer, *unknown* otherwise. ``postTokens`` is a LOWER BOUND: the first real
request after a boundary measures more (on 58c0cf29: boundary 21,789, first request after it
123,227). That first assistant entry replaces it. ``measure`` says which of the two the number
came from, and the CLI prints it as ``source`` and ``lower_bound``.

An unreadable, empty, or usage-less transcript yields ``None``, never a crash and never 0:
"cannot measure" and "empty context" are different facts and the guard treats the first as
"do nothing".

The transcript is read backwards in blocks, so a multi-megabyte transcript costs one or two
block reads per hook call instead of a full parse.

THRESHOLDS are read through the config registry chain for the project the session belongs to
(``hook_coverage.session_project_root``, not the folder this file lives in): ``VNX_OVERRIDE_*``,
the project's ``project_config`` row (``<data root>/state/runtime_coordination.db``, written by
``vnx config set``; the data root comes from ``vnx_paths.resolve_project_data_root``, so the central
``~/.vnx-data/<id>`` layout counts), the global file, the env var, the registry default. The guard process never
calls ``config_runtime.autowire`` (it would bind the store of the cwd or of ``VNX_STATE_DIR``), so
this module opens the session project's store itself, read-only with a 0.25 s lock timeout:

    VNX_T0_ROTATE_WARN_TOKENS   400000  prepare the rotation
    VNX_T0_ROTATE_FORCE_TOKENS  500000  start nothing new, rotate at the next boundary
    VNX_T0_ROTATE_HARD_TOKENS   600000  rotate now, even with work in flight

A store that is missing is "no row". A store that is locked or unreadable gives the env value or
the default with one stderr line; the guard never raises on it. A value that does not parse as a
positive integer falls back to that key's registry default, loudly on stderr, rather than disabling
the band. Values that break warn < force < hard give the defaults for all three, on stderr.
``--compact-window`` and ``--claude-settings`` follow the same values (project of the current directory).

THE WINDOW OF A T0 is the WARN band when its account has our PreCompact entry (``compaction_is_guarded``): the
guard then holds a compaction without a fresh brief, also in a waiting T0. Without the entry nothing holds one:
the window stays above the HARD band and ``idleCompaction`` is off.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Iterator, Optional, Union

_LIB_DIR = Path(__file__).resolve().parent
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

import config_registry
import hook_coverage

WARN_KEY = "VNX_T0_ROTATE_WARN_TOKENS"
FORCE_KEY = "VNX_T0_ROTATE_FORCE_TOKENS"
HARD_KEY = "VNX_T0_ROTATE_HARD_TOKENS"
EFFORT_KEY = "VNX_T0_ROTATE_EFFORT"

LEVEL_OK = "ok"
LEVEL_WARN = "warn"
LEVEL_FORCE = "force"
LEVEL_HARD = "hard"

SOURCE_USAGE = "usage"
SOURCE_COMPACT_BOUNDARY = "compact_boundary"

COMPACT_MARGIN_TOKENS = 100_000

_BLOCK_SIZE = 64 * 1024
_USAGE_FIELDS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_LOWER_BOUND_NOTE = (
    "tokens is compactMetadata.postTokens of the last compact_boundary: a lower bound until "
    "the next assistant entry (measured: boundary 21789, first request after it 123227)"
)


@dataclass(frozen=True)
class Thresholds:
    warn: int
    force: int
    hard: int


@dataclass(frozen=True)
class Measurement:
    """``tokens`` is None when unmeasurable; ``source`` is SOURCE_USAGE, SOURCE_COMPACT_BOUNDARY
    or None. A compaction's ``postTokens`` is a lower bound."""

    tokens: Optional[int]
    source: Optional[str]

    @property
    def lower_bound(self) -> bool:
        return self.source == SOURCE_COMPACT_BOUNDARY


def read_lines_backwards(path: Path) -> Iterator[bytes]:
    """Yield the file's lines last-first, reading fixed-size blocks from the end."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        position = fh.tell()
        remainder = b""
        while position > 0:
            step = min(_BLOCK_SIZE, position)
            position -= step
            fh.seek(position)
            chunk = fh.read(step) + remainder
            lines = chunk.split(b"\n")
            remainder = lines[0]
            for line in reversed(lines[1:]):
                if line.strip():
                    yield line
        if remainder.strip():
            yield remainder


def _usage_total(entry: object) -> Optional[int]:
    """Context size from one transcript entry, or None if it is not a real assistant request."""
    if not isinstance(entry, dict) or entry.get("type") != "assistant":
        return None
    if entry.get("isSidechain") is True:
        return None
    message = entry.get("message")
    if not isinstance(message, dict) or message.get("model") == "<synthetic>":
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    total = 0
    seen = False
    for field in _USAGE_FIELDS:
        value = usage.get(field)
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        total += value
        seen = True
    return total if seen else None


def _is_compact_boundary(entry: object) -> bool:
    return (isinstance(entry, dict) and entry.get("type") == "system"
            and entry.get("subtype") == "compact_boundary" and entry.get("isSidechain") is not True)


def _post_tokens(entry: dict) -> Optional[int]:
    meta = entry.get("compactMetadata")
    value = meta.get("postTokens") if isinstance(meta, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def measure(transcript_path: Union[str, Path, None]) -> Measurement:
    """Current context size of the session behind ``transcript_path`` and where it came from."""
    if not transcript_path:
        return Measurement(None, None)
    path = Path(transcript_path).expanduser()
    try:
        for raw in read_lines_backwards(path):
            try:
                entry = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if _is_compact_boundary(entry):
                post = _post_tokens(entry)
                return Measurement(post, SOURCE_COMPACT_BOUNDARY if post is not None else None)
            total = _usage_total(entry)
            if total is not None:
                return Measurement(total, SOURCE_USAGE)
    except OSError:
        return Measurement(None, None)
    return Measurement(None, None)


def context_tokens(transcript_path: Union[str, Path, None]) -> Optional[int]:
    """Current context size of the session behind ``transcript_path``; None if unmeasurable.
    After a compaction this is ``postTokens``, a lower bound (module docstring)."""
    return measure(transcript_path).tokens


_STORE_TIMEOUT_SECONDS = 0.25


def _store_resolver(state_dir: Path):
    """A raising project_config resolver over ``state_dir``: one short read-only connection, so a
    locked store costs at most ``_STORE_TIMEOUT_SECONDS`` per key and is never mistaken for "no row".
    A missing store file is "no row" (nothing to read), as in ``config_store_db.make_db_resolver``."""
    import config_store_db

    db = state_dir / "runtime_coordination.db"

    def _resolver(project_id: Optional[str], key: str) -> Optional[str]:
        if not project_id or not db.exists():
            return None
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=_STORE_TIMEOUT_SECONDS)
        try:
            return config_store_db.read_config(conn, project_id, key, raise_on_error=True)
        finally:
            conn.close()
    return _resolver


def _project_store(project_root: Optional[Path]):
    """``(project_id, resolver)`` of the session's project, or ``(None, None)`` without one.
    The store is the one ``vnx config set`` writes for that project: the ordered data-root chain
    of ``vnx_paths.resolve_project_data_root`` (override, ``VNX_DATA_HOME``, the central
    ``~/.vnx-data/<id>``, the project-local ``.vnx-data``), anchored on the given project, never on
    the cwd or on ``VNX_STATE_DIR``. A project id the chain refuses raises ``ValueError``."""
    if project_root is None:
        return None, None
    pid = hook_coverage.project_id(project_root)
    if not pid:
        return None, None
    from vnx_paths import resolve_project_data_root

    return pid, _store_resolver(resolve_project_data_root(pid, project_root) / "state")


def _read_value(key: str, project_root: Optional[Path], notes: List[str]) -> Optional[str]:
    """The key through the registry chain for the session's project (override, project_config,
    global, env, default). A store that cannot be read (locked, corrupt, unresolvable) appends the
    key to ``notes`` and the read continues without that layer, so the env value or the default
    applies."""
    pid = resolver = None
    try:
        pid, resolver = _project_store(project_root)
    except ValueError:
        notes.append(f"project config of {hook_coverage.project_id(project_root)} unreadable, env value or default used")
    if resolver is not None:
        value, source = config_registry.resolve_with_source(
            key, pid, resolver, use_default_resolver=False, strict_resolver=True)
        if source not in config_registry.ERROR_SOURCES:
            return value
        notes.append(f"project config of {pid} unreadable, env value or default used")
    layers = tuple(layer for layer in config_registry.CHAIN_LAYERS if layer != "project_config")
    return config_registry.resolve_with_source(
        key, use_default_resolver=False, layers=layers)[0]


def _threshold(key: str, project_root: Optional[Path], notes: List[str]) -> int:
    default = int(config_registry.CONFIG_REGISTRY[key].default)
    raw = _read_value(key, project_root, notes)
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        notes.append(f"{key}={raw!r} is not a positive integer, default {default} used")
        return default
    return value


class _CollectWarnings(logging.Filter):
    """Filter on the registry's logger: keeps each record's text and lets none through."""

    def __init__(self, sink: List[str]):
        super().__init__()
        self.sink = sink

    def filter(self, record: logging.LogRecord) -> bool:
        self.sink.append(record.getMessage().removeprefix("config_registry: "))
        return False


@contextlib.contextmanager
def _registry_warnings_into(sink: List[str]) -> Iterator[None]:
    """For the duration of the block the registry's own warnings go to ``sink`` instead of stderr,
    so the guard says everything in one line. The filter is removed afterwards; no level changes."""
    logger = logging.getLogger(config_registry.__name__)
    flt = _CollectWarnings(sink)
    logger.addFilter(flt)
    try:
        yield
    finally:
        logger.removeFilter(flt)


def thresholds(project_root: Optional[Path] = None) -> Thresholds:
    """The three bands for the project at ``project_root`` (the session's project, not the folder
    this file lives in). Without a root only override, global, env and default apply. Configured
    values that break warn < force < hard are replaced, all three, by the registry defaults.
    Everything worth saying goes to stderr as ONE line per call."""
    notes: List[str] = []
    causes: List[str] = []
    with _registry_warnings_into(causes):
        th = Thresholds(warn=_threshold(WARN_KEY, project_root, notes),
                        force=_threshold(FORCE_KEY, project_root, notes),
                        hard=_threshold(HARD_KEY, project_root, notes))
    if causes:
        notes.append("cause: " + ", ".join(dict.fromkeys(causes)))
    if not th.warn < th.force < th.hard:
        th = Thresholds(*(int(config_registry.CONFIG_REGISTRY[k].default)
                          for k in (WARN_KEY, FORCE_KEY, HARD_KEY)))
        notes.append("values break warn < force < hard, the defaults "
                     f"{th.warn}/{th.force}/{th.hard} are used")
    if notes:
        sys.stderr.write("t0_context_budget: " + "; ".join(dict.fromkeys(notes)) + "\n")
    return th


def compaction_is_guarded() -> bool:
    """True only when the account of this environment (``CLAUDE_CONFIG_DIR``, else ``~/.claude``) was
    read and our guard sits on PreCompact in a group that also matches an automatic compaction. Every
    other case is False with one stderr line: ``no PreCompact entry in <file>``, or ``PreCompact entry
    unknown: <why>``. ``start.sh`` tells the two apart by these words."""
    import guard_install  # here, not at the top: the guard loads this module on every hook call

    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    path = guard_install.settings_path(Path(configured) if configured else guard_install.home_dir() / ".claude")
    try:
        if not path.is_absolute():  # the session starts in another folder, where it names another file
            raise guard_install.GuardInstallError(f"CLAUDE_CONFIG_DIR={configured!r} is not an absolute path")
        _, settings = guard_install.read_settings(path)
        if settings.get("disableAllHooks") not in (None, False):
            raise guard_install.GuardInstallError(f"{path} sets disableAllHooks")
    except guard_install.GuardInstallError as exc:
        sys.stderr.write(f"t0_context_budget: PreCompact entry unknown: {exc}\n")
        return False
    for group in guard_install._groups(settings, "PreCompact"):
        if group.get("matcher") in (None, "", "*") and any(map(guard_install.is_own_hook, group.get("hooks", []))):
            return True
    sys.stderr.write(f"t0_context_budget: no PreCompact entry in {path}\n")
    return False


def compact_window(th: Thresholds) -> int:
    """Claude Code ``autoCompactWindow`` for a T0: the WARN band when the guard holds a compaction
    without a fresh brief, else above the HARD band, so a rotation fires first."""
    return th.warn if compaction_is_guarded() else th.hard + COMPACT_MARGIN_TOKENS


def claude_settings(th: Thresholds) -> str:
    """One-line ``--settings`` JSON for a Claude T0: the window, and no compaction of a waiting session
    unless the guard answers for it."""
    window = compact_window(th)  # the WARN band is always below the other window
    settings = {"autoCompactWindow": window, **({} if window == th.warn else {"idleCompaction": False})}
    return json.dumps(settings, separators=(",", ":"))


def effort(project_root: Optional[Path] = None) -> str:
    """``--effort`` level for the successor T0. A value outside the allowed list, or a layer that
    cannot be read, gives the registry default with one stderr line."""
    entry = config_registry.CONFIG_REGISTRY[EFFORT_KEY]
    notes: List[str] = []
    causes: List[str] = []
    with _registry_warnings_into(causes):
        raw = _read_value(EFFORT_KEY, project_root, notes)
    value = (raw or "").strip()
    if value not in entry.allowed_values:
        notes.append(f"value {raw!r} is not one of {'/'.join(entry.allowed_values)}")
    if notes or causes:
        sys.stderr.write(f"t0_context_budget: {EFFORT_KEY}: {'; '.join(dict.fromkeys(notes + causes))}; "
                         f"{entry.default} used\n")
        return entry.default
    return value


def level(tokens: Optional[int], th: Thresholds) -> str:
    """Rotation band for ``tokens``. Unmeasurable (None) is always ``ok``: never act on no data."""
    if tokens is None:
        return LEVEL_OK
    if tokens >= th.hard:
        return LEVEL_HARD
    if tokens >= th.force:
        return LEVEL_FORCE
    if tokens >= th.warn:
        return LEVEL_WARN
    return LEVEL_OK


def _cli_root() -> Optional[Path]:
    """The project of the shell that runs the CLI: the same resolution the guard uses."""
    return hook_coverage.session_project_root(os.getcwd(), os.environ)


_USAGE = ("usage: t0_context_budget.py <transcript_path> | "
          "(--compact-window | --claude-settings | --effort) [--project-root DIR]\n")


def _usage() -> int:
    sys.stderr.write(_USAGE)
    return 2


def _main_for_project(args: list) -> int:
    """``--project-root DIR`` beside one of the three launch options. The project is that of DIR
    and nothing else (no cwd, no ``CLAUDE_PROJECT_DIR``); without a T0 project there, defaults."""
    at = args.index("--project-root")
    value = args[at + 1] if at + 1 < len(args) else "--"
    rest = args[:at] + args[at + 2:]
    if value.startswith("--") or rest not in (["--compact-window"], ["--claude-settings"], ["--effort"]):
        return _usage()
    root = hook_coverage.t0_project_root(value)
    if rest == ["--effort"]:
        sys.stdout.write(f"{effort(root)}\n")
    else:
        render = compact_window if rest == ["--compact-window"] else claude_settings
        sys.stdout.write(f"{render(thresholds(root))}\n")
    return 0


def main(argv: Optional[list] = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if "--project-root" in args:
        return _main_for_project(args)
    if args == ["--compact-window"]:
        sys.stdout.write(f"{compact_window(thresholds(_cli_root()))}\n")
        return 0
    if args == ["--claude-settings"]:
        sys.stdout.write(f"{claude_settings(thresholds(_cli_root()))}\n")
        return 0
    if args == ["--effort"]:
        sys.stdout.write(f"{effort(_cli_root())}\n")
        return 0
    if len(args) != 1 or args[0] in ("-h", "--help"):
        return _usage()
    th = thresholds(_cli_root())
    result = measure(args[0])
    out = {
        "tokens": result.tokens,
        "source": result.source,
        "lower_bound": result.lower_bound,
        "level": level(result.tokens, th),
        "warn": th.warn,
        "force": th.force,
        "hard": th.hard,
    }
    if result.lower_bound:
        out["note"] = _LOWER_BOUND_NOTE
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
