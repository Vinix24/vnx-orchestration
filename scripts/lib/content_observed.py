"""The ledger ``content_class_observed.ndjson``: work without a rule that ``VNX_CONTENT_CLASS_OWN=observe`` let through (ADR-117)."""
import fcntl
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)
LEDGER = "content_class_observed.ndjson"


def _has_line(path: Path, line: dict) -> bool:
    """True when a line names the same dispatch and project. A line that is not JSON names none."""
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines() if path.exists() else ():
        try:
            found = json.loads(raw)
        except ValueError:
            continue
        if isinstance(found, dict) and all(found.get(key) == line[key] for key in ("dispatch_id", "project_id")):
            return True
    return False


def _end_torn_line(path: Path) -> None:
    """A half-written last line gets its newline, so the next line is not glued to it."""
    if path.exists() and path.read_bytes()[-1:] not in (b"", b"\n"):
        with open(path, "ab") as ledger:
            ledger.write(b"\n")


def record_content_observed(state_dir: Path, *, dispatch_id: str, project_id: Optional[str], provider: str, cls: str, source: str) -> None:
    """One line per dispatch, review start or analysed session, read and appended under one lock. A failure warns and never stops the start."""
    try:
        import provider_switch
        from deliverable_predecessor_gate import append_lines
        from secret_patterns import mask
        line = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "dispatch_id": dispatch_id,
                "project_id": project_id or "unresolved", "class": cls, "source": source,
                "provider_family": provider_switch.family_of(provider)}
        line, path = {key: mask(value) for key, value in line.items()}, Path(state_dir) / LEDGER
        with open(path.with_suffix(".lock"), "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not _has_line(path, line):
                _end_torn_line(path)
                append_lines(path, [line])
    except Exception as exc:
        logger.warning("content_class_observed line not written (%s)", type(exc).__name__)
