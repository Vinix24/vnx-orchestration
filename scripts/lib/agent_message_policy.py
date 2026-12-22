"""Send policy for agent messages (ADR-115, decision 8): may this message be written at all?

Two decisions, no writes and no configuration reads. ``effective_class`` settles the data class
before the ledger lock. ``check_send`` answers in the order of the ADR table; the core writes the
``refused`` line from that code. Whatever is missing, malformed or raises is a refusal.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence, Set

if TYPE_CHECKING:
    from agent_message_roles import RoleBook
    from agent_messages import Listener

_CLASS_RANK = {"public": 0, "own": 1, "client": 2, "private": 3}
_CLASS_REFUSAL = {"boundary_unreadable": "boundary_unreadable", "private": "private_refused",
                  "client": "class_not_enabled"}
_ACCOUNTS = frozenset({"vnx", "sm"})
_HARNESSES = frozenset({"claude_code", "codex", "deepseek_harness"})
_HOME_VAR = re.compile(r"\$(?:HOME\b|\{HOME\})")
_URL = re.compile(r"https?://(?=[^/])[^\s'\"`<>()\[\]{},;|]*", re.IGNORECASE)
_DELIMITERS = re.compile(r"[\s'\"`<>()\[\]{},;|=:]+")
_SENTENCE_END = re.compile(r"[!?]+$|(?<![./])\.$")


def _paths_in(text: str) -> Set[str]:
    """Every word that can be a path: it holds a slash or a dot, or starts with ``~``. No web URLs."""
    found = set()
    for word in _DELIMITERS.split(_URL.sub(" ", text)):
        word = _SENTENCE_END.sub("", word.lstrip("@*").rstrip("*"))
        if word.startswith("~") or (word.strip("/") and ("/" in word or "." in word[1:])):
            found.add(re.sub(r"^/+", "/", word))
    return found


def _may_declare_own(content_class: Any, sender_dir: Path) -> bool:
    try:
        return content_class.sender_may_declare_own(sender_dir) is True
    except Exception:  # vnx-silent-except: ADR-115 says no exception for the sender, so its folder class stands
        return False


def _classes(content_class: Any, boundary: Any, sender_dir: Path, texts: Sequence[str]) -> Set[str]:
    """The class of the sender's directory and of every path the texts name, as content_class calls them."""
    folder = content_class.classify_path(sender_dir, boundary).cls
    excepted = _may_declare_own(content_class, sender_dir)
    base = os.path.realpath(sender_dir)
    classes = {content_class.OWN if excepted else folder}
    for text in (text for text in texts if text is not None):
        plain = _HOME_VAR.sub("~", text).replace("\\ ", " ")
        if (named := content_class.classify_text(plain, boundary)) is not None:
            classes.add(named.cls)
        for word in _paths_in(plain):
            expanded = os.path.expanduser(word)
            target = os.path.realpath(os.path.join(base, expanded))
            cls = content_class.classify_path(target, boundary).cls
            # An excepted sender may write "origin/main", though it resolves below its own client folder.
            if not (excepted and cls == folder and not os.path.isabs(expanded)
                    and target.startswith(base + os.sep) and not os.path.lexists(target)):
                classes.add(cls)
    return classes


def effective_class(declared: str, sender_dir: Path, texts: Sequence[str]) -> str:
    """The class this message really has, or ``class_unknown`` / ``boundary_unreadable``.
    ``texts`` are ``body``, ``ref`` and ``note`` (``None``: absent). The sender cannot lower its class.
    """
    try:
        import content_class
        boundary = content_class.load_boundary()
        if boundary.configured is not True:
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


def _route_allowed(from_role: str, to_role: str, book: "RoleBook") -> bool:
    """Every t0 to operating and back; any other route, also to itself, stands in the roles file."""
    if (from_role, to_role) in book.routes:
        return True
    both_t0 = all(role.partition("/")[2] == "t0" for role in (from_role, to_role))
    return both_t0 and from_role != to_role and "operating/t0" in (from_role, to_role)


def check_send(message: Mapping, *, sender: "Listener", book: "RoleBook", sent_last_hour: int,
               rate_limit: int, cross_account: bool) -> str:
    """``"allow"``, or the first reason code that applies.
    ``message["data_class"]`` is the answer of ``effective_class``, never the bare declared class.
    ``sent_last_hour`` counts the ``sent`` lines already in the ledger for this route.
    The ``client_*`` codes are reserved: ``class_not_enabled`` comes before them.
    """
    try:
        from_role, to_role, data_class = message["from_role"], message["to_role"], message["data_class"]
        if from_role not in book.roles or to_role not in book.roles:
            return "role_unknown"
        if sender.role != from_role or sender.account not in _ACCOUNTS or sender.harness not in _HARNESSES:
            return "sender_unknown"
        if not _route_allowed(from_role, to_role, book):
            return "route_denied"
        if data_class not in ("public", "own"):
            return _CLASS_REFUSAL.get(data_class, "class_unknown")
        receiver = book.roles[to_role]
        accounts = set(receiver.accounts)
        if not accounts or (accounts != {sender.account} and cross_account is not True):
            return "account_crosses"
        if _CLASS_RANK[data_class] > _CLASS_RANK.get(receiver.max_class, -1):
            return "class_exceeds_role"
        counted = type(sent_last_hour) is int and type(rate_limit) is int
        return "allow" if counted and 0 <= sent_last_hour < rate_limit else "rate_limited"
    except Exception:
        return "policy_unavailable"
