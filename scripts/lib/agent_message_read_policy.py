"""The check on every read of an agent message, and the secret scan (ADR-115, MSG-2c).

``check_read`` judges the session that reads now, with the account and harness of its
listener line; it does not trust the check on send. ``scan_secret`` runs before a write.
Both answer ``"allow"`` or one reason code and never raise: what cannot be judged is
refused. They log at INFO at most, because the first word on stderr of ``vnx msg`` is the
reason code, and they never log a value or the text of an exception.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Dict, Mapping, Optional

if TYPE_CHECKING:
    from agent_message_roles import RoleBook
    from agent_messages import Listener, Message

logger = logging.getLogger(__name__)

ALLOW = "allow"
FAILED = "policy_unavailable"
READ_REASONS = frozenset({"reader_unknown", "not_party", "private_refused", "class_not_enabled",
    "client_crosses_account", "account_crosses", "class_exceeds_role", "boundary_unreadable", "provider_closed", FAILED})

_ACCOUNTS = ("vnx", "sm")
_CLASSES = ("public", "own", "client", "private")  # from open to closed
_ENABLED = ("public", "own")
# harness -> (provider name in the boundary file, highest class that harness may read).
# Claude Code has no ceiling of its own: the class of the role decides.
_HARNESSES = {"claude_code": ("claude", "private"), "codex": ("codex", "own"), "deepseek_harness": ("deepseek", "public")}
_MESSAGE_ID = re.compile(r"M-[0-9a-f]{16}")
_ROLE = re.compile(r"[a-z][a-z0-9-]{1,31}/[a-z][a-z0-9-]{0,31}")


def check_read(message: Message, *, reader: Listener, book: RoleBook, cross_account: bool) -> str:
    """``"allow"`` or the first reason code, in the order of the ADR, why ``reader`` may not see it."""
    try:
        return _judge(message, reader, book, cross_account)
    except Exception as exc:
        logger.info("read check failed: %s", type(exc).__name__)
        return FAILED


def _known(harness: object, account: object, role: object, book: RoleBook) -> bool:
    """An account that has a name, or a Codex session (account ``unknown``) on a role that is opened for it."""
    if account in _ACCOUNTS:
        return True
    from agent_message_roles import open_codex_pair
    return open_codex_pair(harness, account, role, book) is True


def _judge(message: Message, reader: Optional[Listener], book: RoleBook, cross_account: bool) -> str:
    # A field that is absent reads as None, and None passes none of the tests below.
    role_name, account, harness = (getattr(reader, n, None) for n in ("role", "account", "harness"))
    role = book.roles.get(role_name)
    if role is None or not isinstance(harness, str) or harness not in _HARNESSES \
            or not _known(harness, account, role_name, book) or (account in _ACCOUNTS and account not in role.accounts):
        return "reader_unknown"
    provider, ceiling = _HARNESSES[harness]
    if role_name not in (message.from_role, message.to_role):
        return "not_party"
    if message.data_class == "private":
        return "private_refused"
    if message.data_class not in _ENABLED:
        return "class_not_enabled"
    # Two unknown accounts are not shown to be the same one, so ``unknown`` always crosses.
    crosses = account != message.from_account or account not in _ACCOUNTS
    if not _known(getattr(message, "from_harness", None), message.from_account, message.from_role, book) \
            or (crosses and cross_account is not True):
        return "account_crosses"
    wanted = _CLASSES.index(message.data_class)
    if role.max_class not in _CLASSES or wanted > min(map(_CLASSES.index, (role.max_class, ceiling))):
        return "class_exceeds_role"
    # The rule is asked per project, so the project must be the one of the sender.
    if not isinstance(message.project_id, str) or message.project_id != str(message.from_role).split("/")[0]:
        return "provider_closed"
    return _ask_provider_rule(provider, message.data_class, message.project_id)


def _ask_provider_rule(provider: str, data_class: str, project_id: str) -> str:
    """The operator's rule. Absent or not exactly ``True`` is closed; an exception is unreadable."""
    try:
        import content_class
        may_read = getattr(content_class, "provider_may_read", None)
        allowed = may_read is not None and may_read(provider, data_class, project_id) is True
        return ALLOW if allowed else "provider_closed"
    except Exception as exc:
        logger.info("provider rule failed: %s", type(exc).__name__)
        absent = isinstance(exc, ModuleNotFoundError) and exc.name == "content_class"
        return "provider_closed" if absent else "boundary_unreadable"


def refused_view(message: Message, reason: str) -> Dict[str, Optional[str]]:
    """All that a refused reader sees. A value outside its own grammar could be text: not shown."""
    def exact(value: object, form: re.Pattern[str]) -> Optional[str]:
        return value if isinstance(value, str) and form.fullmatch(value) else None

    return {"message_id": exact(message.message_id, _MESSAGE_ID), "from_role": exact(message.from_role, _ROLE),
            "reason": reason if isinstance(reason, str) and reason in READ_REASONS else FAILED}


def scan_secret(fields: Mapping[str, Optional[str]]) -> str:
    """``"allow"`` when no pattern matches any value, else ``"secret_detected"``.

    ``None`` is a field that is not there. No fields at all, a value that is not text and an
    error in the scan are refused: nothing was scanned then.
    """
    try:
        import secret_patterns
        if not fields:
            return "secret_detected"
        for value in fields.values():
            names = [] if value is None else secret_patterns.find(value)
            if names != []:
                logger.info("secret patterns matched: %s", ", ".join(names))
                return "secret_detected"
        return ALLOW
    except Exception as exc:
        logger.info("secret scan failed: %s", type(exc).__name__)
        return "secret_detected"
