"""Which Claude login a restricted session runs on. A group is a ``session_accounts`` row, named by position only."""

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

import content_class

NO_ACCOUNT_ROW = "no_account_row"
MIXED_ACCOUNTS = "mixed_accounts"
ACCOUNT_DIR_MISSING = "account_dir_missing"
TRANSCRIPT_UNREADABLE = "transcript_unreadable"
NO_GROUP = "no group"


@dataclass(frozen=True)
class AccountChoice:
    """``config_dir`` None is the default login. A ``refusal`` means: defer, start nothing."""
    group: str
    config_dir: Optional[Path] = None
    refusal: str = ""
    row: Optional[int] = None

    @property
    def has_client(self) -> bool:
        """The session names a client path or works in a client folder (or could not be read)."""
        return self.group != NO_GROUP

    def count_key(self, deferred: bool) -> str:
        if deferred:
            return f"{self.group} deferred"
        shown = "default" if self.config_dir is None else str(self.config_dir)
        if self.config_dir is not None and Path.home() in self.config_dir.parents:
            shown = f"~/{self.config_dir.relative_to(Path.home())}"
        return f"{self.group} -> {shown}"


def choose_account(origin: Optional[content_class.Origin], cwd: str, texts: Callable[[], Iterable[str]],
                   boundary: content_class.Boundary) -> AccountChoice:
    """The rows of every client path the texts name and, for a client session, that of its folder.

    Rows with different config dirs are mixed, also next to a path without a row. Rows that share
    one config dir take that account; ``row`` is then the first of them.
    """
    try:
        rows = set().union(*(content_class.client_rows_named(text, boundary) for text in texts()))
    except (OSError, ValueError):
        return AccountChoice("unreadable transcript", refusal=TRANSCRIPT_UNREADABLE)
    if origin is not None and origin.cls == content_class.CLIENT:
        rows.add(content_class.session_account_row(cwd, boundary))
    if not rows:
        return AccountChoice(NO_GROUP)
    numbers = sorted(rows - {None})
    config_dirs = {boundary.session_accounts[number - 1].config_dir for number in numbers}
    if len(config_dirs) > 1:
        return AccountChoice("several groups", refusal=MIXED_ACCOUNTS)
    if None in rows:
        return AccountChoice("no row", refusal=NO_ACCOUNT_ROW)
    config_dir = config_dirs.pop()
    group = f"{'row' if len(numbers) == 1 else 'rows'} {', '.join(map(str, numbers))}"
    missing = config_dir is not None and not config_dir.is_dir()
    return AccountChoice(group, config_dir, ACCOUNT_DIR_MISSING if missing else "", numbers[0])
