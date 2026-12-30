"""What the operator sees of a proposal: its content from the consumer's folder, checked, masked and without hidden
characters (ADR-118 decisions 4, 6, 8 and 12). It prints nothing.

No file is trusted. What stands behind the bar comes from a file, every other word is ours or the ledger's."""
from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import action_content
import action_ledger as al
import action_ledger_write as w
from action_accounts import _need
from action_classes import ActionRefused
from action_output import check_content, masked

MAX_BYTES, BAR = 1024 * 1024, "  | "
_OTHER_ACCOUNT = "(the service named another account; the ledger does not say which)"
_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# Printable for Python, and nothing to see on a screen: joiners, fillers, the empty braille cell, variation selectors.
_BLANK = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]")


def _refuse_checkout(folder: int) -> None:
    try:
        os.stat(".git", dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise OSError("inside a checkout")


def _opened(path: str) -> int:
    """The open folder. Each part is opened inside the one above it, so nothing can be put in its place meanwhile."""
    if not (whole := Path(path)).is_absolute() or ".." in whole.parts:
        raise OSError("not a plain absolute path")
    folder = os.open(whole.anchor, _FOLDER)
    try:
        for part in whole.parts[1:]:
            _refuse_checkout(folder)
            above, folder = folder, os.open(part, _FOLDER, dir_fd=folder)
            os.close(above)
        _refuse_checkout(folder)
        if (info := os.fstat(folder)).st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise OSError("not a folder of this user alone")
    except BaseException:
        os.close(folder)
        raise
    return folder


def _bytes(path: Optional[str], name: str, about: str) -> bytes:
    code, field = "content_unsafe", "folder"
    _need(path not in (None, ""), "content_missing", field)
    try:
        folder = _opened(path)
        field = about
        try:
            with w._open(Path(name), os.O_RDONLY, "rb", dir_fd=folder) as handle:
                info, data = os.fstat(handle.fileno()), handle.read(MAX_BYTES + 1)
        finally:
            os.close(folder)
        if stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1 and len(data) <= MAX_BYTES:
            return data
    except FileNotFoundError:
        code = "content_missing"
    except (OSError, TypeError, ValueError):
        pass  # vnx-silent-except: refused on the next line, because the error may hold a path
    raise ActionRefused(code, field)


def content(folder: Optional[str], proposal: al.Proposal, *, read_back: bool = False) -> Dict[str, Any]:
    """The approved content, or the read-back, in its canonical form; else ``ActionRefused``."""
    about, own = "read_back" if read_back else "approved", proposal.offered["proposal_id"]
    _need(al._AID(own), "input_invalid", "proposal_id")
    approved = content(folder, proposal) if read_back else {}
    data = _bytes(folder, own + (".readback.json" if read_back else ".json"), about)
    try:
        found = action_content.parse(data)
        if read_back:  # ``account`` can stand in the ledger because of what the service named, and not in the read-back
            seen, known = {*action_content.differs_in(approved, found)}, {*proposal.differs_in}
            holds = known != set() and seen in (known, known - {"account"})
        else:
            holds = action_content.sha256(found) == proposal.offered["content_sha256"]
    except ActionRefused:
        holds = False
    _need(holds, "content_file_differs", about)
    return json.loads(action_content.canonical(found))  # a read-back that is no valid content is refused here


def _coded(text: str) -> str:
    """Each hidden character of a masked text as its code; a backslash is double, so a text cannot imitate a code."""
    return "".join("\\\\" if one == "\\" else one if one.isprintable() and not _BLANK.match(one)
                   else f"\\u{ord(one):04x}" if ord(one) < 0x10000 else f"\\U{ord(one):08x}" for one in text)


def _field(label: str, name: str, values: Mapping[str, Any]) -> List[str]:
    value = values.get(name)
    if value is None or value == []:
        return [f"{label}: ({'none' if name in values else 'missing'})"]
    parts = [part for item in (value if isinstance(value, list) else [value]) for part in masked(item).split("\n")]
    return [f"{label}:", *(BAR + _coded(part) for part in parts)]


def _both(name: str, account: Optional[str], approved: Mapping[str, Any], read_back: Mapping[str, Any]) -> List[str]:
    first = _field(f"{name}, approved", name, {"account": account, **approved})  # not each kind has that field
    if name == "account" and read_back.get(name) == approved.get(name):
        return [*first, f"account, read back: {_OTHER_ACCOUNT}"]
    return [*first, *_field(f"{name}, read back", name, read_back)]


def _known(proposal: al.Proposal) -> Dict[str, Optional[str]]:
    offered = proposal.offered
    return {"proposal_id": offered["proposal_id"], "action": offered["action"], "state": proposal.state,
            "reason": proposal.reason, "client_ref": offered["client_ref"], "account_ref": offered["account_ref"]}


def hidden(proposal: al.Proposal, approved: Mapping[str, Any]) -> Optional[str]:
    """The first field of which ``lines`` cannot show a value whole, because masking changes it; None when all are."""
    shown = (*_known(proposal).items(), *approved.items())
    return next((name for name, value in shown for item in (value if isinstance(value, list) else [value])
                 if item is not None and masked(item) != item), None)


def lines(proposal: al.Proposal, approved: Optional[Mapping], read_back: Optional[Mapping]) -> Tuple[str, ...]:
    """What the ledger knows, then each field of the kind; without ``approved`` only the names of what differs."""
    offered, differs = proposal.offered, proposal.differs_in
    out = [f"{name}: {'(none)' if value is None else _coded(masked(value))}" for name, value in _known(proposal).items()]
    if approved is None:
        return (*out, f"fields that differ: {', '.join(differs) or '(none recorded)'}",  # names of our own
                "the content is not shown: look in the mailbox")
    for name in dict.fromkeys((*action_content._KINDS[offered["content_schema"]], *differs)):
        out += _field(name, name, approved) if name not in differs else _both(
            name, offered["account_ref"], approved, read_back or {})
    return tuple(out)


def closing(proposal: al.Proposal, outcome: str) -> Tuple[str, ...]:
    """What stands after the content, because a long one pushes the first lines out of sight."""
    return (*lines(proposal, None, None)[:-1], f"outcome: {outcome}")


def fold(shown: Iterable[str], width: int) -> Tuple[str, ...]:
    """``shown`` with no line wider than ``width`` cells; each next part of a line starts with the bar.

    A terminal that wraps a line itself would put a part of the content at the first column."""
    out, most = [], max(width, len(BAR) + 2)  # else nothing fits behind the bar
    for line in shown:
        start = used = 0
        lead = ""
        for at, one in enumerate(line):
            # a terminal's width table is newer than Python's; too wide only folds early, too narrow breaks the promise
            cells = 2 if one >= "\u1100" or unicodedata.east_asian_width(one) in "WFA" else 1
            if used + cells > most:
                out.append(lead + line[start:at])
                lead, start, used = BAR, at, len(BAR)
            used += cells
        out.append(lead + line[start:])
    return tuple(out)


def screen(folder: Optional[str], proposal: al.Proposal, *, row: Any, project_id: object, project_root: object,
           boundary: Any) -> Tuple[str, ...]:
    """The lines for ``resolve``. A refusal of a file or of the content rule stands there as its code, with no content:
    a proposal that waits must have a way out, also when its folder is unsafe."""
    try:
        approved = content(folder, proposal)
        seen = content(folder, proposal, read_back=True) if proposal.differs_in else None
        shown = lines(proposal, approved, seen)
        for one in (approved,) if seen is None else (approved, seen):
            check_content(row, data_class=proposal.offered["data_class"], project_id=project_id, project_root=project_root,
                          provider=proposal.offered["producer"]["provider"], content=one, boundary=boundary)
        return shown
    except ActionRefused as error:
        why = error.code if error.field is None else f"{error.code} ({error.field})"
    return (*lines(proposal, None, None), f"refused: {why}")
