"""Content-boundary classifier shared by the analyzer, the dispatch door and the nightly check.

The repo is open source and holds no operator paths. Which folders are restricted lives in
an operator file, ``~/.vnx/content_boundary.json`` (version 1)::

    {
      "version": 1,
      "client_roots": ["~/Desktop/BUSINESS/clients"],
      "personal_roots": ["~/Personal", "~/Desktop/Lifestyle"],
      "client_project_ids": ["client-a-engine"],
      "provider_exceptions": {"client-a-engine": ["deepseek"]},
      "canary_token_file": "~/.vnx/content_canary.token",
      "canary_armed_in": ["~/Personal/canary.md"],
      "forbidden_slug_parts": ["client-z"],
      "cohort_projects": ["client-z"]
    }

The last two keys (optional) add slug parts the steering source refuses and project ids the
cohort queries measure. Two more optional keys hold the operator's rules for agent messages
(ADR-115) and nothing else::

    "provider_class_rules": [{"provider": "claude", "classes": ["public", "own"],
                              "projects": ["proj-a"], "decision": "B-20261222-0a1b2c3d"}]
    "own_message_senders": [{"dir": "~/some/folder", "decision": "B-20261222-0a1b2c3d"}]

Without a matching row the answer is no. A malformed one of these two keys closes that key
(``BoundaryRuleError``) and leaves every other field as it was. ``client_account_rules`` works the same way: which account
belongs to which client, for the approval box (ADR-118 decision 9). ``action_accounts`` judges a pair against it::

    "client_account_rules": [{"project": "proj-a", "client": "client-a", "accounts": ["mailbox-a"], "trial": false,
                              "decision": "B-20261223-0a1b2c3d"}]

``session_accounts`` is the Claude login per client group (a folder or ``default``; the deepest root wins)::
    "session_accounts": [{"root": "~/work/clients/group-a", "config_dir": "~/.claude-second", "decision": "B-20261224-0a1b2c3d"}]

The dispatch door asks ``work_refusal`` (ADR-117). Claude and local models get everything. For any other provider, codex included,
no rule or setting opens ``DISPATCH_RESTRICTED`` (``client`` only through ``provider_exceptions``); the rest needs a row in
``provider_work_rules`` (``provider``, ``classes``, ``decision``) or ``VNX_CONTENT_CLASS_OWN=observe``. The envelope asks it again
on the final prompt, right before the start, and so do the review seats and the nightly analysis. Known limits: a fact without a path, and what a worker reads (sandbox).
The analyzer sends restricted content to Claude only, or to DeepSeek by an exception for the project id that alone gave the class.

``client_refusal_list`` (optional) is the absolute path (``~`` allowed) of the list of clients that said no to AI. Another
program owns that list; it is never copied here, and the nightly analysis reads it (``conversation_analyzer/client_refusals.py``)::
    "client_refusal_list": "~/.config/example/refusals.yaml"

``client_name_lists`` (optional) are absolute paths (``~`` allowed) of YAML files with client domains. No review text that
holds one goes to an outside reviewer (``client_name_check.py``), and a list that cannot be used refuses every one::
    "client_name_lists": ["~/.config/example/clients.yaml"]
Three keys of a file are read, each optional. A fingerprint is the start of the MD5 of a domain in small letters: a lookup
key and no protection, so the file is as confidential as a list of names. Own domains never count, whichever file names them::
    clients:
      - domains: ["client-a.example"]          # a client without a domain: []
    domain_fingerprints: ["0a1b2c3d4e5f"]      # always in quotes: YAML can read one as a number
    own_domains: ["our-product.example"]

A missing or unreadable boundary file is an explicit ``unconfigured`` state, never an
exception: callers decide what unconfigured means (the analyzer treats every session as
restricted; ``personal_refusal`` allows a missing file and refuses one it cannot use).

A restricted root counts in any capitals, in NFC and in NFD, and in a text also as the boundary
file writes it and behind ``~/``, ``$HOME/`` or ``${HOME}/``. On macOS it also counts behind
``/System/Volumes/Data``, the second spelling of the same folder. The text check still does not see a
glob, a name broken over two lines, or a symlink that the boundary file does not name.
"""

from __future__ import annotations

import codecs
import json
import logging
import os
import re
import stat
import sys
import threading
import unicodedata
from dataclasses import dataclass, field, replace
from functools import lru_cache, partial
from pathlib import Path
from typing import Callable, Dict, FrozenSet, Iterable, Iterator, List, Literal, Optional, Set, Tuple

import secret_patterns

logger = logging.getLogger(__name__)

BOUNDARY_VERSION = 1
PROJECT_MARKER = ".vnx-project-id"

# On macOS ``/System/Volumes/Data/<path>`` and ``/<path>`` are one folder, and realpath keeps them apart.
_MACOS = sys.platform == "darwin"
_DATA_VOLUME = "system/volumes/data"

# Bounds on one marker read. The path comes from data (a transcript cwd, a dispatch), so the
# read may land on a FIFO, a device or a file whose open never returns.
MARKER_TIMEOUT_DEFAULT = 5.0
MARKER_MAX_BYTES = 4096
# Reader threads that timed out and are still blocked. At this many, no new read is started.
MARKER_MAX_ABANDONED = 8

CLIENT = "client"
PERSONAL = "personal"
FABRIC = "fabric"
OWN = "own"
UNKNOWN = "unknown"

DISPATCH_RESTRICTED: FrozenSet[str] = frozenset({CLIENT, PERSONAL})
ANALYZER_RESTRICTED: FrozenSet[str] = frozenset({CLIENT, PERSONAL, UNKNOWN})

# Higher = more restrictive. Personal outranks client (health and private data).
_RANK = {PERSONAL: 5, CLIENT: 4, UNKNOWN: 3, OWN: 2, FABRIC: 1}

# Where the class of an Origin came from.
SRC_PERSONAL_ROOT = "personal_root"
SRC_CLIENT_ROOT = "client_root"
SRC_CLIENT_PROJECT_ID = "client_project_id"
SRC_MARKER = "project_marker"
SRC_REGISTRY = "registry"
SRC_HOME = "home"
SRC_NONE = "none"
# A marker on the way up could not be read: the class is ``unknown`` and the walk stopped there.
SRC_MARKER_UNREADABLE = "marker_unreadable"
SRC_TEXT_PATH = "text_path"
SRC_CANARY = "canary"
SRC_PROJECT_ID = "project_id"
SRC_ROOT_MISSING = "check_failed:project_root_missing"
SRC_UNNAMED = "check_failed:project_unnamed"

# The only providers that may get personal content; every other string is an outside provider.
PERSONAL_PROVIDERS: FrozenSet[str] = frozenset({"claude", "local-gemma"})
_unconfigured_notice_given = False

# Agent messages (ADR-115). These data classes are not the origin classes above.
MESSAGE_PROVIDERS: FrozenSet[str] = frozenset({"claude", "codex", "deepseek"})
MESSAGE_CLASSES: FrozenSet[str] = frozenset({"public", "own", "client", "private"})
_DECISION_RE = re.compile(r"B-[0-9]{8}-[0-9a-f]{8}")

_CANARY_RE = re.compile(r"^[A-Za-z0-9]{16,}$")
# A path in free text ends at whitespace or a quote/bracket/punctuation delimiter. What follows a
# root is concrete when it is not empty and its first component holds no glob character.
_CONCRETE_TAIL = r"""(?![^\s'"`<>()\[\]{},;|/]*[*?])[^\s'"`<>()\[\]{},;|]"""
_ROOT_END = r"""(?![^\s'"`<>()\[\]{},;|/\\.:!?*]|\.[\w-])"""


@dataclass(frozen=True)
class Origin:
    """Class of a path, text or dispatch, with the project id and the signal that decided it."""

    cls: str
    project_id: Optional[str] = None
    source: str = SRC_NONE


class BoundaryRuleError(Exception):
    """A malformed message rule key. Names the key and the row, never a path or a value."""


@dataclass(frozen=True)
class ProviderClassRule:
    provider: str
    classes: Tuple[str, ...]
    projects: Tuple[str, ...]


@dataclass(frozen=True)
class ClientAccountRule:
    project: str
    client: Optional[str]  # None: the project's own accounts
    accounts: Tuple[str, ...]
    trial: bool


@dataclass(frozen=True)
class SessionAccountRule:
    root: Path  # realpath
    written: Path  # as the file writes it, for a text that uses that spelling
    config_dir: Optional[Path]  # None: the default login; else exactly the value the CLI gets


@dataclass(frozen=True)
class Boundary:
    configured: bool
    client_roots: Tuple[Path, ...] = ()
    personal_roots: Tuple[Path, ...] = ()
    # (class, path) per restricted root as the file writes it: ``~`` expanded, symlinks not resolved.
    written_roots: Tuple[Tuple[str, Path], ...] = ()
    client_project_ids: FrozenSet[str] = frozenset()
    provider_exceptions: Dict[str, FrozenSet[str]] = field(default_factory=dict)
    canary_token_file: Optional[Path] = None
    canary_armed_in: Tuple[Path, ...] = ()
    canary_token: Optional[str] = field(default=None, repr=False)
    forbidden_slug_parts: Tuple[str, ...] = ()
    cohort_projects: Tuple[str, ...] = ()
    reason: str = ""
    source_path: Optional[Path] = None
    provider_class_rules: Tuple[ProviderClassRule, ...] = ()
    provider_class_rules_error: str = ""
    own_message_senders: Tuple[Path, ...] = ()
    own_message_senders_error: str = ""
    provider_work_rules: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()
    # ``unusable``: the file is there, but a root, a client id or a work rule in it may be missing here.
    file_state: Literal["good", "missing", "unusable"] = "good"
    client_account_rules: Tuple[ClientAccountRule, ...] = ()
    client_account_rules_error: str = ""  # closes the approval box, not the file
    session_accounts: Tuple[SessionAccountRule, ...] = ()
    session_accounts_error: str = ""
    client_refusal_list: Optional[Path] = None
    client_refusal_list_error: str = ""
    client_name_lists: Optional[Tuple[Path, ...]] = None  # None: the key is absent
    client_name_lists_error: str = ""


UNCONFIGURED = Boundary(configured=False, reason="not loaded")


def _home() -> Path:
    return _real(Path.home())


def _short_spelling(path: Path) -> Path:
    """``path`` without the macOS data volume before it, in any capitals and also when it is there twice.
    Reads no disk, so it holds for a path that does not exist. On another host the folder is an ordinary one."""
    while _MACOS and path.is_absolute() and _fold("/".join(path.parts[1:4])) == _DATA_VOLUME:
        path = Path("/", *path.parts[4:])
    return path


def _real(path: object) -> Path:
    """Realpath without requiring existence: a deleted dir resolves through its deepest ancestor.
    Always in the short macOS spelling, and resolved again after that: ``/tmp`` is a link only there."""
    real = Path(os.path.realpath(os.path.expanduser(str(path))))
    seen: Set[Path] = set()  # a link to the second spelling of itself would go round for ever
    while (short := _short_spelling(real)) != real and short not in seen:
        seen.add(short)
        real = Path(os.path.realpath(short))
    return short


def default_boundary_path() -> Path:
    return Path.home() / ".vnx" / "content_boundary.json"


def _roots(raw: object) -> Tuple[Path, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(_real(item) for item in raw if isinstance(item, str) and item.strip())


def _written_roots(data: dict) -> Tuple[Tuple[str, Path], ...]:
    """The roots of ``_roots`` in the spelling of the file. A relative one names no fixed folder."""
    written = []
    for cls, key in ((PERSONAL, "personal_roots"), (CLIENT, "client_roots")):
        raw = data.get(key)
        for item in raw if isinstance(raw, list) else ():
            if isinstance(item, str) and os.path.isabs(os.path.expanduser(item)):
                written.append((cls, Path(os.path.expanduser(item))))
    return tuple(written)


def _string_list(data: dict, key: str) -> Tuple[str, ...]:
    """Absent: empty. Not a list of non-empty strings: empty plus a stderr warning naming only the key."""
    raw = data.get(key, [])
    if isinstance(raw, list) and all(isinstance(item, str) and item.strip() for item in raw):
        return tuple(raw)
    print(f"warning: {key} in the content boundary file is not a list of strings; ignored", file=sys.stderr)
    return ()


def _is_string_list(raw: object) -> bool:
    return isinstance(raw, list) and bool(raw) and all(isinstance(i, str) and i.strip() for i in raw)


def _has_fields(row: object, fields: Set[str]) -> bool:
    """Exactly these fields, and a decision id of the operator among them."""
    return (isinstance(row, dict) and set(row) == fields and isinstance(row["decision"], str)
            and _DECISION_RE.fullmatch(row["decision"]) is not None)


def _provider_class_row(row: object) -> Optional[ProviderClassRule]:
    """The rule in one row; None when the row is malformed."""
    if not _has_fields(row, {"provider", "classes", "projects", "decision"}):
        return None
    provider, classes, projects = row["provider"], row["classes"], row["projects"]
    if not isinstance(provider, str) or provider not in MESSAGE_PROVIDERS:
        return None
    if not _is_string_list(classes) or not MESSAGE_CLASSES.issuperset(classes):
        return None
    if not _is_string_list(projects):
        return None
    return ProviderClassRule(provider, tuple(classes), tuple(projects))


def _provider_work_row(row: object) -> Optional[Tuple[str, Tuple[str, ...]]]:
    """(family, classes) of one row; None when the row is malformed."""
    from provider_switch import CLAUDE, CODEX, SWITCHABLE_FAMILIES
    if not _has_fields(row, {"provider", "classes", "decision"}) or not _is_string_list(row["classes"]):
        return None
    known = row["provider"] in (CLAUDE, CODEX, *SWITCHABLE_FAMILIES) and {OWN, FABRIC}.issuperset(row["classes"])
    return (row["provider"], tuple(row["classes"])) if known else None


def _own_sender_row(row: object) -> Optional[Path]:
    """The resolved directory in one row; None when malformed. A relative ``dir`` is malformed:
    it would name another folder for every working directory."""
    if not _has_fields(row, {"dir", "decision"}) or not isinstance(row["dir"], str):
        return None
    try:
        return _real(row["dir"]) if os.path.isabs(os.path.expanduser(row["dir"])) else None
    except ValueError:  # a NUL or a lone surrogate: no path, so the row is malformed
        return None


def _rule_rows(data: dict, key: str, parse: Callable[[object], object]) -> Tuple[tuple, str]:
    """Parsed rows and an empty error, or no rows and the error that closes the key. Rows count from 1."""
    if key not in data:
        return (), ""
    raw = data[key]
    if not isinstance(raw, list) or not raw:
        return (), f"{key} is malformed: not a list with rows"
    rows = tuple(parse(row) for row in raw)
    if None in rows:
        return (), f"{key} is malformed: row {rows.index(None) + 1}"
    return rows, ""


def _client_account_row(row: object) -> Optional[ClientAccountRule]:
    """The rule in one row; None when the row is malformed."""
    from action_ledger import _REF  # the one form of an opaque id; here, so that only a file with the key loads the ledger
    if not _has_fields(row, {"project", "client", "accounts", "trial", "decision"}):
        return None
    project, client, accounts, trial = row["project"], row["client"], row["accounts"], row["trial"]
    if not _REF(project) or not (client is None or _REF(client)) or not isinstance(trial, bool):
        return None
    if not isinstance(accounts, list) or not accounts or not all(map(_REF, accounts)):
        return None
    return ClientAccountRule(project, client, tuple(accounts), trial) if len(set(accounts)) == len(accounts) else None


def _client_account_fields(data: dict) -> Dict[str, object]:
    key = "client_account_rules"
    rules, error = _rule_rows(data, key, _client_account_row)
    first: Dict[Tuple[str, Optional[str], str], int] = {}
    for number, rule in enumerate(rules, 1):
        for account in rule.accounts:
            # One pair in two rows: nobody can say whether it is a trial.
            earlier = first.setdefault((rule.project, rule.client, account), number)
            if earlier != number and not error:
                error = f"{key} is malformed: rows {earlier} and {number} bind the same account"
    return {key: () if error else rules, f"{key}_error": error}


def _session_account_row(row: object) -> Optional[SessionAccountRule]:
    """The rule in one row; None when the row is malformed (a relative folder names no fixed place)."""
    if not _has_fields(row, {"root", "config_dir", "decision"}) or not _is_string_list([row["root"], row["config_dir"]]):
        return None
    try:
        root = Path(os.path.expanduser(row["root"]))
        config = None if row["config_dir"] == "default" else Path(os.path.expanduser(row["config_dir"]))
        if not root.is_absolute() or (config is not None and not config.is_absolute()):
            return None
        # The CLI keeps one login per value of CLAUDE_CONFIG_DIR: naming the default folder there finds none.
        default = config is None or _folded(_real(config)) == _folded(_real(Path.home() / ".claude"))
        return SessionAccountRule(_real(root), root, None if default else config)
    except ValueError:
        return None


def _session_account_fields(data: dict) -> Dict[str, object]:
    key = "session_accounts"
    rules, error = _rule_rows(data, key, _session_account_row)
    if len({_folded(rule.root) for rule in rules}) != len(rules):
        rules, error = (), f"{key} is malformed: two rows name one root"
    return {key: rules, f"{key}_error": error}


def _refusal_list_fields(data: dict) -> Dict[str, object]:
    key = "client_refusal_list"
    if key not in data:
        return {}
    raw = data[key]
    path = os.path.expanduser(raw) if isinstance(raw, str) else ""
    if not os.path.isabs(path):
        return {f"{key}_error": f"{key} is not an absolute path"}
    return {key: Path(path)}


def _name_lists_fields(data: dict) -> Dict[str, object]:
    key = "client_name_lists"
    if key not in data:
        return {}
    paths = [os.path.expanduser(item) for item in data[key]] if _is_string_list(data[key]) else [""]
    if not all(map(os.path.isabs, paths)):
        return {f"{key}_error": f"{key} is not a list of absolute paths"}
    return {key: tuple(map(Path, paths))}


def _message_rule_fields(data: dict) -> Dict[str, object]:
    rules, rules_error = _rule_rows(data, "provider_class_rules", _provider_class_row)
    senders, senders_error = _rule_rows(data, "own_message_senders", _own_sender_row)
    personal = data.get("personal_roots", [])
    if senders and personal != [] and not _is_string_list(personal):
        # ``_roots`` drops what it cannot read, so a personal folder could pass as an ordinary one.
        senders, senders_error = (), "own_message_senders is closed: personal_roots is malformed"
    return {"provider_class_rules": rules, "provider_class_rules_error": rules_error,
            "own_message_senders": senders, "own_message_senders_error": senders_error}


def _read_canary_token(token_file: Optional[Path]) -> Optional[str]:
    if token_file is None:
        return None
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token if _CANARY_RE.match(token) else None


def _failed_file_state(path: Path, exc: Exception) -> Literal["missing", "unusable"]:
    """``missing`` only when nothing is there; a broken symlink on the way is a file that cannot be used."""
    broken_link = any(p.is_symlink() and not p.exists() for p in (path, *path.parents))
    return "missing" if isinstance(exc, FileNotFoundError) and not broken_link else "unusable"


def load_boundary(path: Optional[os.PathLike] = None) -> Boundary:
    """Read the operator boundary file. Missing, unreadable or unsupported gives ``unconfigured``."""
    boundary_path = Path(path).expanduser() if path else default_boundary_path()
    try:
        data = json.loads(boundary_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        return Boundary(configured=False, reason=f"{type(exc).__name__}: {boundary_path}",
                        source_path=boundary_path, file_state=_failed_file_state(boundary_path, exc))
    if not isinstance(data, dict) or data.get("version") != BOUNDARY_VERSION:
        return Boundary(configured=False, reason=f"unsupported version in {boundary_path}",
                        source_path=boundary_path, file_state="unusable")

    exceptions: Dict[str, FrozenSet[str]] = {}
    raw_exc = data.get("provider_exceptions")
    if isinstance(raw_exc, dict):
        for pid, providers in raw_exc.items():
            if isinstance(pid, str) and isinstance(providers, list):
                exceptions[pid] = frozenset(
                    p.strip().lower() for p in providers if isinstance(p, str) and p.strip()
                )

    token_raw = data.get("canary_token_file")
    token_file = _real(token_raw) if isinstance(token_raw, str) and token_raw.strip() else None
    armed = data.get("canary_armed_in")
    armed_in = tuple(_real(p) for p in armed if isinstance(p, str) and p.strip()) \
        if isinstance(armed, list) else ()
    ids = data.get("client_project_ids")
    work_rules, work_error = _rule_rows(data, "provider_work_rules", _provider_work_row)
    usable = not work_error and all(data.get(key, []) == [] or _is_string_list(data[key])
                                    for key in ("personal_roots", "client_roots", "client_project_ids"))

    return Boundary(
        configured=True,
        client_roots=_roots(data.get("client_roots")),
        personal_roots=_roots(data.get("personal_roots")),
        written_roots=_written_roots(data),
        client_project_ids=frozenset(i for i in ids if isinstance(i, str)) if isinstance(ids, list)
        else frozenset(),
        provider_exceptions=exceptions,
        canary_token_file=token_file,
        canary_armed_in=armed_in,
        canary_token=_read_canary_token(token_file),
        forbidden_slug_parts=_string_list(data, "forbidden_slug_parts"),
        cohort_projects=_string_list(data, "cohort_projects"),
        source_path=boundary_path,
        file_state="good" if usable else "unusable",
        provider_work_rules=work_rules,
        **_message_rule_fields(data),
        **_client_account_fields(data),
        **_session_account_fields(data),
        **_refusal_list_fields(data),
        **_name_lists_fields(data),
    )


def allowed_exception_providers(project_id: Optional[str],
                                boundary: Optional[Boundary] = None) -> FrozenSet[str]:
    """Providers a project may use despite being restricted. Unknown id or no field: empty set."""
    if not project_id:
        return frozenset()
    b = boundary if boundary is not None else load_boundary()
    return b.provider_exceptions.get(project_id, frozenset())


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def provider_may_read(provider: str, data_class: str, project_id: str, *,
                      boundary: Optional[Boundary] = None) -> bool:
    """True only when one row names this provider, class and project. Malformed: ``BoundaryRuleError``."""
    b = boundary if boundary is not None else load_boundary()
    if b.provider_class_rules_error:
        raise BoundaryRuleError(b.provider_class_rules_error)
    return b.configured and any(
        rule.provider == provider and data_class in rule.classes and project_id in rule.projects
        for rule in b.provider_class_rules)


def _fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def _folded(path: Path) -> Path:
    """For a stricter answer only, never to grant: on a case-insensitive volume two spellings are one folder."""
    return Path(_fold(str(_short_spelling(path))))


def sender_may_declare_own(directory: Path, *, boundary: Optional[Boundary] = None) -> bool:
    """True only when the resolved directory is exactly the ``dir`` of a row, outside every
    personal root. A malformed key raises ``BoundaryRuleError``."""
    b = boundary if boundary is not None else load_boundary()
    if b.own_message_senders_error:
        raise BoundaryRuleError(b.own_message_senders_error)
    if not b.configured or not isinstance(directory, Path):
        return False
    resolved = _real(directory)
    if any(_under(_folded(resolved), _folded(root)) for root in b.personal_roots):
        return False
    return resolved in b.own_message_senders


@dataclass(frozen=True)
class _MarkerRead:
    """One bounded marker read: an id line, nothing to read here (both empty), or a refusal."""

    line: str = ""
    refusal: str = ""


@dataclass(frozen=True)
class _Marker:
    """End of the walk up: the nearest id, no marker at all, or the directory that stopped it."""

    project_id: Optional[str] = None
    unreadable_dir: Optional[Path] = None
    reason: str = ""


class _Attempt:
    """What a caller and its reader thread share. Guarded by ``_marker_lock``."""

    __slots__ = ("outcome", "finished", "abandoned", "done")

    def __init__(self) -> None:
        self.outcome = _MarkerRead(refusal="reader failed")
        self.finished = False
        self.abandoned = False
        self.done = threading.Event()


_marker_lock = threading.Lock()
# Directories whose marker read timed out, kept for the life of the process. One entry costs one
# timeout to add, so the set grows by at most one path per timeout period.
_stuck_marker_dirs: Set[str] = set()
_abandoned_readers = 0


def _first_line(data: bytes) -> _MarkerRead:
    """First line of what was read. Refuses bytes that are not UTF-8 and a line cut by the bound."""
    full = len(data) >= MARKER_MAX_BYTES
    try:
        # A full buffer may end inside a multi-byte character; that tail is not an error.
        text = codecs.getincrementaldecoder("utf-8")().decode(data, final=not full)
    except UnicodeDecodeError:
        return _MarkerRead(refusal="not UTF-8")
    lines = text.splitlines()
    if not lines:
        return _MarkerRead()
    if full and len(lines[0]) == len(text):
        return _MarkerRead(refusal=f"first line does not end within {MARKER_MAX_BYTES} bytes")
    return _MarkerRead(line=lines[0].strip())


def _open_and_read(marker: Path) -> _MarkerRead:
    """Open without blocking on a FIFO or device, refuse what is not a regular file, read once."""
    try:
        fd = os.open(marker, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    except (FileNotFoundError, NotADirectoryError):
        return _MarkerRead()
    except (OSError, ValueError) as exc:
        return _MarkerRead(refusal=f"open failed: {type(exc).__name__}")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return _MarkerRead(refusal="not a regular file")
        data = os.read(fd, MARKER_MAX_BYTES)
    except OSError as exc:
        return _MarkerRead(refusal=f"read failed: {type(exc).__name__}")
    finally:
        os.close(fd)
    return _first_line(data)


def _marker_reader(marker: Path, attempt: _Attempt) -> None:
    """Thread body. An unexpected error keeps the "reader failed" refusal and still signs off."""
    global _abandoned_readers
    try:
        attempt.outcome = _open_and_read(marker)
    finally:
        with _marker_lock:
            attempt.finished = True
            if attempt.abandoned:
                _abandoned_readers -= 1
        attempt.done.set()


def _read_marker_line(directory: Path, timeout: float) -> _MarkerRead:
    """First line of the marker in ``directory``, bounded in file type, size and time.

    The open and the read run in a daemon thread, so a call that never returns costs
    ``timeout`` seconds and not the process. A directory that timed out is remembered and
    refused at once from then on. Its thread is abandoned, never killed; while
    ``MARKER_MAX_ABANDONED`` of them are still blocked, every read is refused at once and no
    thread is started. Reads resume when a blocked one returns. Only a missing marker
    (``ENOENT``, ``ENOTDIR``) and a blank first line count as "no marker here"; every other
    failure is a refusal, because a marker that may exist and cannot be read decides nothing.
    """
    global _abandoned_readers
    key = str(directory)
    with _marker_lock:
        if key in _stuck_marker_dirs:
            return _MarkerRead(refusal="timed out earlier in this process, not retried")
        if _abandoned_readers >= MARKER_MAX_ABANDONED:
            return _MarkerRead(
                refusal=f"{_abandoned_readers} marker reads are still blocked, no new read started")
    attempt = _Attempt()
    thread = threading.Thread(target=_marker_reader, args=(directory / PROJECT_MARKER, attempt),
                              daemon=True, name="vnx-marker-read")
    try:
        thread.start()
    except RuntimeError:
        return _MarkerRead(refusal="no reader thread could be started")
    if attempt.done.wait(timeout):
        return attempt.outcome
    with _marker_lock:
        if attempt.finished:
            return attempt.outcome
        attempt.abandoned = True
        _abandoned_readers += 1
        _stuck_marker_dirs.add(key)
    return _MarkerRead(refusal=f"no answer within {timeout:g} seconds")


def _marker_id(path: Path) -> _Marker:
    """Nearest ``.vnx-project-id`` walking up. Reads the file, never ``VNX_PROJECT_ID``.

    An unreadable marker ends the walk at its directory: the id of a parent says nothing about
    a nearer marker that may name another project.
    """
    timeout = MARKER_TIMEOUT_DEFAULT
    current = path
    while True:
        read = _read_marker_line(current, timeout)
        if read.refusal:
            return _Marker(unreadable_dir=current, reason=read.refusal)
        if read.line:
            return _Marker(project_id=read.line)
        if current.parent == current:
            return _Marker()
        current = current.parent


def _registry_ids(path: Path, registry_path: Optional[os.PathLike], *,
                  folded: bool = False) -> List[str]:
    """Ids of the registered checkouts at the deepest level that contains ``path``.

    Tolerant like the gate runner's reader. The deepest checkout decides (path components of
    the realpath, never file order), so a nested project outranks a broad one listed before it.
    Several entries on that same path are all returned, in file order. An entry without a usable
    id contributes ``""``. No containing entry: an empty list. ``folded`` compares through
    ``_folded``; the caller may use that answer only to find a client project.
    """
    reg = Path(registry_path).expanduser() if registry_path else Path.home() / ".vnx" / "projects.json"
    try:
        data = json.loads(reg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    deepest = -1
    ids: List[str] = []
    for entry in data.get("projects", []) or []:
        if not isinstance(entry, dict):
            continue
        raw = entry.get("path")
        if not isinstance(raw, str) or not raw.strip():
            continue
        root = _real(raw)
        if not (_under(_folded(path), _folded(root)) if folded else _under(path, root)):
            continue
        depth = len(root.parts)
        pid = entry.get("project_id")
        pid = pid if isinstance(pid, str) and pid else ""
        if depth > deepest:
            deepest, ids = depth, [pid]
        elif depth == deepest:
            ids.append(pid)
    return ids


def classify_path(path: Optional[os.PathLike], boundary: Boundary,
                  registry_path: Optional[os.PathLike] = None, *, quiet: bool = False) -> Origin:
    """Class of the place work comes from. Compares path components, never string prefixes.

    The personal and client roots are compared first: that reads no file and decides the class
    on its own. The marker is read after that, bounded (``_read_marker_line``). Under a root it
    only fills ``project_id``, and an unreadable marker leaves that ``None``. Outside the roots
    an unreadable marker gives ``unknown`` with source ``marker_unreadable``; the walk stops
    there, so the result is never ``fabric`` or ``own`` on the word of a parent directory.
    Either way one WARNING names the directory, unless ``quiet``.

    The roots are compared folded. So is the registry, after its exact answer and only to find a
    client project: that answer keeps source ``registry``, so no provider exception applies to it.
    """
    if path is None or not str(path).strip():
        return Origin(UNKNOWN, None, SRC_NONE)
    resolved = _real(path)

    folded = _folded(resolved)
    root: Optional[Tuple[str, str]] = None
    if any(_under(folded, _folded(r)) for r in boundary.personal_roots):
        root = (PERSONAL, SRC_PERSONAL_ROOT)
    elif any(_under(folded, _folded(r)) for r in boundary.client_roots):
        root = (CLIENT, SRC_CLIENT_ROOT)

    found = _marker_id(resolved)
    marker = found.project_id
    if root is not None:
        if found.unreadable_dir is not None and not quiet:
            logger.warning("content_class: project marker in %s unreadable (%s); class stays %s "
                           "from the root, project id left empty",
                           found.unreadable_dir, found.reason, root[0])
        return Origin(root[0], marker, root[1])
    if found.unreadable_dir is not None and quiet:
        return Origin(UNKNOWN, None, SRC_MARKER_UNREADABLE)
    if found.unreadable_dir is not None:
        logger.warning("content_class: project marker in %s unreadable (%s); classified %s (%s), "
                       "no parent directory consulted",
                       found.unreadable_dir, found.reason, UNKNOWN, SRC_MARKER_UNREADABLE)
        return Origin(UNKNOWN, None, SRC_MARKER_UNREADABLE)

    if marker:
        if marker in boundary.client_project_ids:
            return Origin(CLIENT, marker, SRC_CLIENT_PROJECT_ID)
        return Origin(FABRIC, marker, SRC_MARKER)

    registered = _registry_ids(resolved, registry_path)
    for pid in registered:
        if pid in boundary.client_project_ids:
            return Origin(CLIENT, pid, SRC_CLIENT_PROJECT_ID)
    for pid in _registry_ids(resolved, registry_path, folded=True):
        if pid in boundary.client_project_ids:
            return Origin(CLIENT, pid, SRC_REGISTRY)
    if registered:
        return Origin(FABRIC, registered[0] or None, SRC_REGISTRY)

    home = _home()
    if resolved != home and home in resolved.parents:
        return Origin(OWN, None, SRC_HOME)
    return Origin(UNKNOWN, None, SRC_NONE)


def _any_form(name: str) -> str:
    """Regex for a name as given and, per character, composed, decomposed or casefolded."""
    if name.isascii():
        return re.escape(name)
    chars = "".join(
        "(?:" + "|".join(re.escape(f) for f in (c, unicodedata.normalize("NFD", c), c.casefold())) + ")"
        for c in unicodedata.normalize("NFC", name))
    return f"(?:{re.escape(name)}|{chars})"


def _root_regex(roots: Iterable[Path], homes: Tuple[Path, ...], *, own: bool = False) -> Optional[re.Pattern]:
    """One pattern for every spelling of these roots, each with a concrete path below it.

    It starts at a literal ``/``, which keeps the scan of a whole transcript fast: the part below
    the home directory is looked for first, and only then what stands before that slash.
    With ``own`` the root itself counts too, without anything below it.
    """
    below: Set[str] = set()
    outside: Set[str] = set()
    before = {"~", "$HOME", "${HOME}"}
    for root in roots:
        inside = False
        for home in homes:
            if _under(_folded(root), _folded(home)):
                inside, depth = True, len(home.parts)
                # Without its last slash: a home directory ``/`` leaves an empty prefix.
                before.update(str(h).rstrip("/") for h in (home, Path(*root.parts[:depth])))
                below.add("".join(_any_form(part) + "/" for part in root.parts[depth:]))
        if not inside:
            outside.add("".join(_any_form(part) + "/" for part in root.parts[1:]))
    def ended(form: str) -> str:
        return f"(?:{form[:-1]}){_ROOT_END}" if own else f"(?:{form}){_CONCRETE_TAIL}"

    branches = [ended(form) for form in sorted(outside)]
    if below:
        forms = {unicodedata.normalize(f, b) for b in before for f in ("NFC", "NFD")} | before
        behind = "|".join(f"(?<={re.escape(form)}/)" for form in sorted(forms))
        branches.append(f"(?=(?:{'|'.join(map(ended, sorted(below)))}))(?:{behind})")
    return re.compile(f"/(?:{'|'.join(branches)})", re.IGNORECASE) if branches else None


@lru_cache(maxsize=16)
def _root_patterns(personal: Tuple[Path, ...], client: Tuple[Path, ...],
                   homes: Tuple[Path, ...]) -> Tuple[Tuple[str, re.Pattern], ...]:
    """(class, pattern), the most restrictive class first. A class without roots has no pattern."""
    pairs = ((PERSONAL, _root_regex(personal, homes)), (CLIENT, _root_regex(client, homes)))
    return tuple((cls, pattern) for cls, pattern in pairs if pattern is not None)


def classify_text(text: Optional[str], boundary: Boundary) -> Optional[Origin]:
    """``client``/``personal`` when the text names a concrete restricted path or holds the canary.

    A concrete path has at least one component after the root that is not a glob. Returns
    None when the text carries no restricted signal.
    """
    if not text:
        return None
    token = boundary.canary_token
    if token and token in text:
        return Origin(PERSONAL, None, SRC_CANARY)
    written = boundary.written_roots
    personal = (*boundary.personal_roots, *(path for cls, path in written if cls == PERSONAL))
    client = (*boundary.client_roots, *(path for cls, path in written if cls == CLIENT))
    # A short root is also found behind the data volume: the pattern asks nothing of what stands before it.
    personal, client = (tuple(map(_short_spelling, roots)) for roots in (personal, client))
    for cls, pattern in _root_patterns(personal, client, (_home(), _short_spelling(Path.home()))):
        if pattern.search(text):
            return Origin(cls, None, SRC_TEXT_PATH)
    return None


def session_account_row(path: Optional[os.PathLike], boundary: Boundary) -> Optional[int]:
    """Position (from 1) of the ``session_accounts`` row with the deepest root above ``path``, or None."""
    if not str(path or "").strip():
        return None
    place = _folded(_real(path))
    found = [(len(rule.root.parts), number) for number, rule in enumerate(boundary.session_accounts, 1)
             if _under(place, _folded(rule.root))]
    return max(found)[1] if found else None


def _row_spellings(rule: SessionAccountRule, written: Iterable[Path]) -> List[Path]:
    """The real root, the root as written, and the root below each written client root that leads to it."""
    spellings = [rule.root, rule.written]
    for client_root in written:
        real = _real(client_root)
        if _under(_folded(rule.root), _folded(real)):
            spellings.append(client_root.joinpath(*rule.root.parts[len(real.parts):]))
    return spellings


@lru_cache(maxsize=16)
def _session_patterns(client: Tuple[Path, ...], written: Tuple[Path, ...], accounts: Tuple[SessionAccountRule, ...],
                      homes: Tuple[Path, ...]) -> tuple:
    """Per text pass (as written, folded): the pattern of a client path and (depth, row, pattern) per row."""
    clients = tuple(map(_short_spelling, (*client, *written)))
    spellings = [(len(rule.root.parts), number, _row_spellings(rule, written))
                 for number, rule in enumerate(accounts, 1)]
    return tuple(
        (_root_regex(map(spell, clients), homes),
         tuple((depth, number, _root_regex(map(spell, roots), homes, own=True))
               for depth, number, roots in spellings))
        for spell in (_short_spelling, _folded))


def client_rows_named(text: str, boundary: Boundary) -> Set[Optional[int]]:
    """The ``session_accounts`` rows of every client path the text names, as written and folded.
    None stands for a path without a row, also one that climbs with ``..``: it need not end where it starts."""
    homes = (_home(), _short_spelling(Path.home()))
    written = tuple(path for cls, path in boundary.written_roots if cls == CLIENT)
    patterns = _session_patterns(boundary.client_roots, written, boundary.session_accounts, homes)
    folded_text = unicodedata.normalize("NFC", text.replace("~/", f"{_home()}/")).casefold()
    named: Set[Optional[int]] = set()
    for haystack, (client, rows) in zip((text, folded_text), patterns):
        if client is None:
            continue
        for match in client.finditer(haystack):
            start = match.start()
            tail = re.compile(r"""[^\s'"`<>;|]*""").match(haystack, start).group()
            found = [(depth, number) for depth, number, own in rows if own.match(haystack, start)]
            named.add(max(found)[1] if found and ".." not in tail.split("/") else None)
    return named


def most_restrictive(classes: Iterable[Optional[str]]) -> str:
    """Most restrictive of the given classes; no input gives ``unknown``."""
    ranked = [c for c in classes if c in _RANK]
    if not ranked:
        return UNKNOWN
    return max(ranked, key=lambda c: _RANK[c])


def most_restrictive_origin(*origins: Optional[Origin]) -> Origin:
    present = [o for o in origins if o is not None]
    if not present:
        return Origin(UNKNOWN)
    return max(present, key=lambda o: _RANK.get(o.cls, 0))


def exception_applies(origin: Origin, provider: str, boundary: Boundary) -> bool:
    """True when ``origin`` is client content only through a project id that grants ``provider``."""
    return (
        origin.cls == CLIENT
        and origin.source == SRC_CLIENT_PROJECT_ID
        and provider.strip().lower() in allowed_exception_providers(origin.project_id, boundary)
    )


def content_paths(dispatch_paths: Iterable) -> Iterator[Path]:
    """The project root and each dispatch path below it, lazily: for an outside provider a failure here refuses."""
    from dispatch_worktree_isolation import resolve_consumer_project_root
    from worker_permissions import _parse_dispatch_path_entry
    yield (root := resolve_consumer_project_root())
    for entry in dispatch_paths:
        yield root / (_parse_dispatch_path_entry(entry)[0] if isinstance(entry, str) else entry.path)


def _text_origins(text: str, boundary: Boundary) -> Iterator[Origin]:
    """What the text names as written, then folded: a root in another spelling is still that root."""
    folded = replace(boundary, personal_roots=tuple(_folded(r) for r in boundary.personal_roots),
                     client_roots=tuple(_folded(r) for r in boundary.client_roots))
    folded_text = unicodedata.normalize("NFC", text.replace("~/", f"{_home()}/")).casefold()
    yield from filter(None, (classify_text(text, boundary), classify_text(folded_text, folded)))


def _personal_source(text: object, paths: Iterable[os.PathLike], boundary: Boundary) -> Optional[str]:
    """Where personal content is, or why undecidable, or None. Not ``classify_path`` (logs dirs). Keep both text passes."""
    global _unconfigured_notice_given
    paths = list(paths)  # first: paths that cannot be read refuse, also without a boundary file
    if not isinstance(text, str):
        raise TypeError("the instruction text could not be read")
    if boundary.file_state == "missing":
        if not _unconfigured_notice_given:
            print("warning: the content boundary is not configured; no personal content is stopped", file=sys.stderr)
        _unconfigured_notice_given = True
        return None
    if not boundary.configured or boundary.file_state != "good":
        return "boundary_file_unusable"
    if any(_under(_folded(_real(path)), _folded(root)) for path in paths for root in boundary.personal_roots):
        return SRC_PERSONAL_ROOT
    return next((o.source for o in _text_origins(text, boundary) if o.cls == PERSONAL), None)


def _content_line(cls: str, provider: object, project_id: Optional[str], source: str, advice: str,
                  label: str = "content_class_provider") -> str:
    """One masked line without the text or the path; a fixed line when masking fails."""
    try:
        return secret_patterns.mask(f"{label}: class={cls} provider={provider or 'none'} "
                                    f"project={project_id or 'unresolved'} source={source}: {advice}")
    except Exception:  # vnx-silent-except: the fixed line still refuses or warns, without unmasked input
        return f"{label}: the reason could not be masked and is left out"


def personal_refusal(provider: str, *, text: Optional[str], paths: Iterable[os.PathLike] = (),
                     boundary: Optional[Boundary] = None, project_id: Optional[str] = None) -> Optional[str]:
    """Why an outside ``provider`` may not get this content (masked, no matched text), or None. Never raises: fails closed."""
    if isinstance(provider, str) and provider in PERSONAL_PROVIDERS:
        return None
    try:
        source = _personal_source(text, paths, boundary if boundary is not None else load_boundary())
    except Exception as exc:  # fail closed: a check that cannot decide refuses
        source = f"check_failed:{type(exc).__name__}"
    if source is None: return None
    cls = PERSONAL if source in (SRC_PERSONAL_ROOT, SRC_TEXT_PATH, SRC_CANARY) else UNKNOWN
    return _content_line(cls, provider, project_id, source,
                         "personal content goes only to Claude or a local model; use one of those")


def _family(identifier: object) -> Optional[str]:
    """The provider family; None for an identifier the map does not know and for ``auto``: both stay closed."""
    import provider_switch
    try:
        family = provider_switch.family_of(identifier)
    except provider_switch.UnknownProviderError:
        return None
    return None if family == provider_switch.UNRESOLVED else family


def _work_origins(text: str, project_id: Optional[str], root: Optional[Path], paths: List[Path], boundary: Boundary) -> List[Origin]:
    """Every signal: the id, the root, each path, the text. ``fabric`` only for an id in the registry."""
    registry = Path.home() / ".vnx" / "projects.json"  # absent: no id is registered; one that cannot be read raises, which refuses
    raw = registry.read_text(encoding="utf-8") if os.path.lexists(registry) else '{"projects": []}'
    registered = {entry.get("project_id") for entry in json.loads(raw)["projects"]} - {None, ""}
    by_id = Origin(FABRIC if project_id else UNKNOWN, project_id, SRC_PROJECT_ID)
    if project_id in boundary.client_project_ids:
        by_id = Origin(CLIENT, project_id, SRC_CLIENT_PROJECT_ID)
    found = [by_id, *(classify_path(place, boundary, quiet=True) for place in (root, *paths)), *_text_origins(text, boundary)]
    return [replace(o, cls=OWN) if o.cls == FABRIC and o.project_id not in registered else o for o in found]


def work_signals(texts: Iterable[str], *, project_id: Optional[str], project_root: Optional[Path],
                 boundary: Boundary) -> Tuple[Origin, ...]:
    """Every signal of ``_work_origins``: the id, the root and what each text names, not only the strictest.
    For a caller that judges each on its own (ADR-118). An error comes through, and the caller refuses. It does not
    look at ``boundary.file_state``: without a good file a missing signal says nothing."""
    if isinstance(texts, (str, bytes)):  # its characters would be judged one by one, and none names a folder
        raise TypeError("texts is a list of texts, not one text")
    named = [origin for text in texts for origin in _text_origins(text, boundary)]
    return (*_work_origins("", project_id, project_root, [], boundary), *named)


def _own_work_refused(project_id: Optional[str]) -> bool:
    """False only when ``VNX_CONTENT_CLASS_OWN`` reads as exactly ``observe``."""
    import config_registry
    import config_runtime
    strict = config_runtime.strict_resolver() if config_runtime.autowire() else None
    if strict is None and getattr(config_runtime.wire_status(), "cause", None) == "resolver_failed":
        return True
    resolver, wired_project = strict or (None, None)
    return config_registry.resolve_with_source("VNX_CONTENT_CLASS_OWN", project_id or wired_project, resolver,
                                               use_default_resolver=False, strict_resolver=True)[0] != "observe"


def _written_origin(place: Path, boundary: Boundary) -> Optional[Origin]:
    """The class of ``place`` as written, absolute but not resolved: a link below a restricted root may lead out of it."""
    written = _folded(Path(os.path.abspath(os.path.expanduser(place))))
    roots = (*((PERSONAL, r) for r in boundary.personal_roots), *((CLIENT, r) for r in boundary.client_roots), *boundary.written_roots)
    under = {cls for cls, r in roots if _under(written, _folded(r))}
    if PERSONAL in under:
        return Origin(PERSONAL, None, SRC_PERSONAL_ROOT)
    return Origin(CLIENT, None, SRC_CLIENT_ROOT) if under else None


def _respelled_client(origins: List[Origin], places: List[Optional[Path]], boundary: Boundary) -> bool:
    """True when the given id, a marker or the registry names a client id in other capitals.
    ``origins`` is what ``_work_origins`` made of them: the id first, then ``places`` in order."""
    ids = {o.project_id for o in origins if o.project_id}
    for origin, place in zip(origins[1:], places):
        if place is not None and origin.source in (SRC_REGISTRY, SRC_HOME, SRC_NONE):  # no marker: every entry for this folder counts
            ids.update(_registry_ids(_real(place), None, folded=True))
    clients = {_fold(item) for item in boundary.client_project_ids}
    return any(_fold(pid) in clients for pid in ids - boundary.client_project_ids)


def _always_closed(project_id: Optional[str], root: Optional[Path], places: List[Path], origins: List[Origin],
                   boundary: Boundary) -> List[Origin]:
    """What no exception, rule or setting opens for an outside provider: a place that only as written is below a restricted
    root, a client id in other capitals, a root that is not there, and work that nothing names. A path may still have to be made."""
    judged = [root, *places]
    found = [origin for place in judged if place is not None and (origin := _written_origin(place, boundary))]
    if _respelled_client(origins, judged, boundary):
        found.append(Origin(CLIENT, None, SRC_CLIENT_PROJECT_ID))
    if root is not None:
        try:
            Path(root).expanduser().resolve(strict=True)
        except (FileNotFoundError, NotADirectoryError):  # any other error comes through, and ``work_refusal`` refuses
            found.append(Origin(UNKNOWN, None, SRC_ROOT_MISSING))
    if not project_id and not origins[1].project_id:  # the second origin is the root's: its marker or its registry entry
        found.append(Origin(UNKNOWN, None, SRC_UNNAMED))
    return found


def _decide_work(provider: str, text: str, project_id: Optional[str], root: Optional[Path], paths: Iterable,
                 boundary: Boundary, observed: Optional[Callable[[str, str], None]], quiet: bool) -> Optional[str]:
    family = _family(provider)
    if family == "tooling":  # calls no model
        return None
    from worker_permissions import _parse_dispatch_path_entry
    named = [Path(_parse_dispatch_path_entry(e)[0] if isinstance(e, str) else e).expanduser() for e in paths]
    if root is None and not all(path.is_absolute() for path in named):
        raise ValueError("a relative path without a project root")
    places = [Path(root or "/") / path for path in named]
    judged = places if root is None else [root, *places]
    refusal = personal_refusal(provider, text=text, paths=judged, boundary=boundary, project_id=project_id)
    if refusal is not None or boundary.file_state == "missing":
        return refusal
    origins = _work_origins(text, project_id, root, places, boundary)
    closed = origins if family is None else [o for o in origins if o.cls in DISPATCH_RESTRICTED and not any(
        _family(name) == family and exception_applies(o, name, boundary)
        for name in allowed_exception_providers(o.project_id, boundary))]
    if family not in ("claude", "local"):
        closed = [*_always_closed(project_id, root, places, origins, boundary), *closed]  # first: of two equals it names the cause
    origin = most_restrictive_origin(*(closed or origins))
    say = partial(_content_line, origin.cls, provider, project_id, origin.source)
    if closed:
        return say("closed for this provider; use Claude or a local model; for a review seat the operator chooses another reviewer")
    if origin.cls == CLIENT or any(name == family and origin.cls in classes for name, classes in boundary.provider_work_rules):
        return None
    if _own_work_refused(project_id):
        return say("no rule opens this for this provider; use Claude or a local model, or ask the operator for a rule")
    if not quiet:
        logger.warning("%s", say("no rule for this provider; let through by VNX_CONTENT_CLASS_OWN=observe", "content_class_observed"))
    if observed is not None:
        observed(origin.cls, origin.source)
    return None


def start_refusal(receiver: str, text: str, *, project_id: Optional[str], paths: Iterable = ()) -> Optional[str]:
    """``work_refusal`` for a start outside the door, with the project root and paths resolved as the envelope does."""
    root, places = None, []
    if receiver not in PERSONAL_PROVIDERS:
        try:
            root, *places = content_paths(paths)
        except Exception as exc:  # ``text`` None refuses every outside provider
            text = None
            logger.warning("content check: project root or paths unreadable (%s)", type(exc).__name__)
    return work_refusal(receiver, text=text, project_id=project_id or None, project_root=root, paths=places)


def work_refusal(provider: str, *, text: str, project_id: Optional[str], project_root: Optional[Path],
                 paths: Iterable = (), boundary: Optional[Boundary] = None,
                 observed: Optional[Callable[[str, str], None]] = None, quiet: bool = False) -> Optional[str]:
    """Why ``provider`` may not get this work (ADR-117), masked, or None. Never raises: what cannot be decided is refused.
    ``observed`` gets class and source when ``observe`` lets work without a rule through; ``quiet`` leaves out its WARNING,
    for a question that no start follows."""
    if isinstance(provider, str) and provider in PERSONAL_PROVIDERS:
        return None
    try:
        return _decide_work(provider, text, project_id, project_root, paths,
                            boundary if boundary is not None else load_boundary(), observed, quiet)
    except Exception as exc:  # fail closed: a check that cannot decide refuses, whatever the setting
        return _content_line(UNKNOWN, provider, project_id, f"check_failed:{type(exc).__name__}",
                             "the content could not be checked; use Claude or a local model")
