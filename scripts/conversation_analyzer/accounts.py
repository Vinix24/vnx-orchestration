"""Which Claude login a restricted session runs on. A group is a ``session_accounts`` row, named by position only."""

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

import content_class

NO_ACCOUNT_ROW = "no_account_row"
MIXED_ACCOUNTS = "mixed_accounts"
ACCOUNT_DIR_MISSING = "account_dir_missing"
TRANSCRIPT_UNREADABLE = "transcript_unreadable"


@dataclass(frozen=True)
class AccountChoice:
    """``config_dir`` None is the default login. A ``refusal`` means: defer, start nothing."""
    group: str
    config_dir: Optional[Path] = None
    refusal: str = ""
    row: Optional[int] = None

    def count_key(self, deferred: bool) -> str:
        if deferred:
            return f"{self.group} deferred"
        shown = "default" if self.config_dir is None else str(self.config_dir)
        if self.config_dir is not None and Path.home() in self.config_dir.parents:
            shown = f"~/{self.config_dir.relative_to(Path.home())}"
        return f"{self.group} -> {shown}"


def choose_account(origin: Optional[content_class.Origin], cwd: str, texts: Callable[[], Iterable[str]],
                   boundary: content_class.Boundary) -> AccountChoice:
    """A client session takes the row of its folder, any other that of the client paths its texts name."""
    if origin is not None and origin.cls == content_class.CLIENT:
        rows = {content_class.session_account_row(cwd, boundary)}
    else:
        try:
            rows = set().union(*(content_class.client_rows_named(text, boundary) for text in texts()))
        except (OSError, ValueError):
            return AccountChoice("unreadable transcript", refusal=TRANSCRIPT_UNREADABLE)
        if not rows:
            return AccountChoice("no group")
    if len(rows) > 1:
        return AccountChoice("several groups", refusal=MIXED_ACCOUNTS)
    row = rows.pop()
    if row is None:
        return AccountChoice("no row", refusal=NO_ACCOUNT_ROW)
    config_dir = boundary.session_accounts[row - 1].config_dir
    missing = config_dir is not None and not config_dir.is_dir()
    return AccountChoice(f"row {row}", config_dir, ACCOUNT_DIR_MISSING if missing else "", row)
