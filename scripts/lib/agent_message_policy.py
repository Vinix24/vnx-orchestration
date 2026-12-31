"""Send policy for agent messages (ADR-115, decision 8). No writes.

``effective_class`` settles the data class before the ledger lock, ``check_send`` then answers in the order of the
ADR table. Missing, malformed or raising is a refusal."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence, Set
from urllib.parse import unquote

if TYPE_CHECKING:
    from agent_message_roles import RoleBook
    from agent_messages import Listener

_CLASS_RANK = {"public": 0, "own": 1, "client": 2, "private": 3}
_REFUSAL = {"boundary_unreadable": "boundary_unreadable", "private": "private_refused", "client": "class_not_enabled"}
_ACCOUNTS, _HARNESSES = frozenset({"vnx", "sm"}), frozenset({"claude_code", "codex", "deepseek_harness"})
_HOME_VAR = re.compile(r"\$(?:HOME\b|\{HOME\})")
_URL = re.compile(r"https?://(?=[^/])[^\s'\"`<>()\[\]{},;|]*", re.IGNORECASE)
_DELIMITERS = re.compile(r"[\s'\"`<>()\[\]{},;|=:]+")
_START = re.compile(r"(?<![\w./~-])")  # where a path can begin: never inside a word or a path
_SENTENCE_END = re.compile(r"[!?]+$|(?<![./])\.$")
_FILE_SUFFIX = re.compile(r"\.[A-Za-z][A-Za-z0-9]{1,7}(?:#.*|[\W_]*)$")  # "plan.md", "plan.md#goal", never "1.13.0"


def _paths_in(text: str) -> Set[str]:
    """Every word that can be a path: it holds a slash or a dot, or starts with ``~``. No web URLs."""
    words = (_SENTENCE_END.sub("", word.lstrip("@*").rstrip("*")) for word in _DELIMITERS.split(_URL.sub(" ", text)))
    return {re.sub(r"^/+", "/", word) for word in words
            if word.startswith("~") or (word.strip("/") and ("/" in word or "." in word[1:]))}


def _may_declare_own(content_class: Any, sender_dir: Path) -> bool:
    try:
        return content_class.sender_may_declare_own(sender_dir) is True
    except Exception:  # vnx-silent-except: ADR-115 says no exception for the sender, so its folder class stands
        return False


def _exists(base: str, name: str) -> bool:
    try:  # lexists() would hide a PermissionError
        return bool(os.lstat(os.path.join(base, name)))
    except (FileNotFoundError, NotADirectoryError):
        return False


def _followed(base: str, text: str) -> Set[str]:
    """Every path in ``text`` whose first part exists, followed on disk: a name in it can hold any character."""
    found = set()
    for start in (match.start() for match in _START.finditer(text)):
        here, pos = base, start
        while (cut := text.find("/", pos, pos + 256)) >= 0 and len(text[pos:cut].encode()) <= 255:
            name = text[pos:cut] if pos > start else os.path.expanduser(text[pos:cut]) or "/"
            if not _exists(here, name):
                break
            here, pos = os.path.join(here, name), cut + 1
        if pos > start and here != "/":  # only the root: "yes / no"
            rest = text[pos:pos + 256]
            names = (rest[:end] for end in range(1, len(rest)) if not rest[end].isalnum())
            names = (name for name in names if len(name.encode()) <= 255 and _exists(here, name))
            found.update(os.path.join(here, name) for name in (*names, _DELIMITERS.split(rest)[0]))
    return found


def _names_a_path(base: str, word: str) -> bool:
    """False for prose such as "origin/main": no file suffix, and nothing in ``base`` that it starts with."""
    relative = os.path.normpath(word)
    return bool(_FILE_SUFFIX.search(os.path.basename(relative))) or _exists(base, relative.partition("/")[0])


def _classes(content_class: Any, boundary: Any, sender_dir: Path, texts: Sequence[str]) -> Set[str]:
    """The class of the sender's directory and of every path the texts name, as content_class calls them."""
    def class_of(path: Any) -> str:
        return content_class.classify_path(path, boundary).cls
    folder, base = class_of(sender_dir), os.path.realpath(sender_dir)
    excepted = _may_declare_own(content_class, sender_dir)
    classes = {content_class.OWN if excepted else folder}
    for text in (_HOME_VAR.sub("~", text) for text in texts if text is not None):
        name = text.strip()  # as a whole the name of an entry: a reference; longer than a name can be: prose
        if 0 < len(name.encode()) <= 255 and not re.search(r"[/\r\n]", name) and _exists(base, name):
            classes.add(class_of(os.path.join(base, name)))
        plain = re.sub(r"\\([\W_])", r"\1", text)
        if (named := content_class.classify_text(plain, boundary)) is not None:
            classes.add(named.cls)
        decoded = unquote(bare := _URL.sub(" ", plain))
        spellings = dict.fromkeys((_URL.sub(" ", text), bare, decoded, re.sub(r"['\"`]", "", decoded)))
        classes.update(map(class_of, _followed(base, "\n".join((*spellings, "")))))
        for word in map(os.path.expanduser, _paths_in(plain)):
            cls = class_of(target := os.path.realpath(os.path.join(base, word)))
            if not (excepted and cls == folder and not os.path.isabs(word)
                    and target.startswith(base + os.sep) and not _names_a_path(base, word)):
                classes.add(cls)
    return classes


def _lists_are_sound() -> bool:
    """False for an absent file or a malformed ``client_project_ids``; raises for what the read deny refuses."""
    import review_read_deny
    data = review_read_deny.checked_boundary(absent_ok=True)[0]
    if data is None:
        return False
    ids = data.get("client_project_ids", [])
    return isinstance(ids, list) and all(isinstance(item, str) and item.strip() for item in ids)


def effective_class(declared: str, sender_dir: Path, texts: Sequence[str]) -> str:
    """The real class of a message with these ``body``, ``ref`` and ``note`` (``None``: absent), or a refusal."""
    try:
        import content_class
        boundary = content_class.load_boundary()
        if boundary.configured is not True or not _lists_are_sound():
            return "boundary_unreadable"
    except Exception:
        return "boundary_unreadable"
    try:
        if declared not in _CLASS_RANK or isinstance(texts, (str, bytes)):
            return "class_unknown"
        found = _classes(content_class, boundary, sender_dir, texts)
        meaning = {content_class.OWN: declared, content_class.FABRIC: declared,
                   content_class.CLIENT: "client", content_class.PERSONAL: "private"}
        return max((_CLASS_RANK[name], name) for name in (declared, *(meaning[cls] for cls in found)))[1]
    except Exception:  # also a class that is not in ``meaning``
        return "class_unknown"


def names_restricted(sender_dir: Path, texts: Sequence[str]) -> bool:
    """True when the texts or the sender's directory hold client or private content, also beside an unknown
    class. True too when that cannot be settled. Never raises."""
    try:
        import content_class
        boundary = content_class.load_boundary()
        if boundary.configured is not True or not _lists_are_sound():
            return True
        found = _classes(content_class, boundary, sender_dir, texts)
        return bool(found & {content_class.CLIENT, content_class.PERSONAL})
    except Exception:  # vnx-silent-except: True is the restricted answer, the caller then names nothing
        return True


def _known_account(sender: "Listener", book: "RoleBook") -> bool:
    """An account that has a name, or a Codex session (account ``unknown``) on a role that is opened for it."""
    if sender.account in _ACCOUNTS:
        return True
    from agent_message_roles import open_codex_pair
    return open_codex_pair(sender.harness, sender.account, sender.role, book) is True


def check_send(message: Mapping, *, sender: "Listener", book: "RoleBook", sent_last_hour: int,
               rate_limit: int, cross_account: bool) -> str:
    """``"allow"``, or the first reason code. ``message["data_class"]`` is the answer of ``effective_class``;
    ``sent_last_hour`` counts the ``sent`` lines already in the ledger for this route."""
    try:
        from_role, to_role, data_class = message["from_role"], message["to_role"], message["data_class"]
        if from_role not in book.roles or to_role not in book.roles:
            return "role_unknown"
        if sender.role != from_role or sender.harness not in _HARNESSES or not _known_account(sender, book):
            return "sender_unknown"
        ends = (from_role, to_role)  # every t0 to operating and back; any other route stands in the roles file
        both_t0 = from_role != to_role and all(role.partition("/")[2] == "t0" for role in ends)
        if ends not in book.routes and not (both_t0 and "operating/t0" in ends):
            return "route_denied"
        if data_class not in ("public", "own"):
            return _REFUSAL.get(data_class, "class_unknown")
        accounts = set((receiver := book.roles[to_role]).accounts)
        if not accounts or (accounts != {sender.account} and cross_account is not True):
            return "account_crosses"
        if _CLASS_RANK[data_class] > _CLASS_RANK.get(receiver.max_class, -1):
            return "class_exceeds_role"
        counted = type(sent_last_hour) is int and type(rate_limit) is int
        return "allow" if counted and 0 <= sent_last_hour < rate_limit else "rate_limited"
    except Exception:
        return "policy_unavailable"
