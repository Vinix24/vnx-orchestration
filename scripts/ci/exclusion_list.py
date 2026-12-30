"""The one parser of test_exclusions.txt: ``<path>[::Name[::name]] [field=value ...] # reason``."""

from __future__ import annotations

import re
from dataclasses import dataclass

FIELDS = ("oi", "until", "runs-in")
_FIELD_RE = re.compile(r"(?:^|\s+)([A-Za-z][\w-]*)=")


@dataclass(frozen=True)
class Row:
    lineno: int
    target: str
    rest: str
    reason: str

    @property
    def path(self) -> str:
        return self.target.split("::", 1)[0]

    @property
    def names(self) -> list[str]:
        return self.target.split("::")[1:]


def parse_rows(text: str) -> list[Row]:
    rows = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        head, _, reason = raw.partition("#")
        parts = head.split(None, 1)
        if parts:
            rows.append(Row(lineno, parts[0], parts[1].strip() if len(parts) > 1 else "", reason.strip()))
    return rows


def fields(row: Row) -> tuple[dict[str, str], list[str]]:
    """The fields of *row*, and what is wrong with their text. A value may hold spaces."""
    chunks = _FIELD_RE.split(row.rest)
    found: dict[str, str] = {}
    problems = [f"unknown field {chunks[0]!r}"] if chunks[0].strip() else []
    for name, value in zip(chunks[1::2], chunks[2::2]):
        if name not in FIELDS:
            problems.append(f"unknown field {name!r}")
        elif name in found:
            problems.append(f"field {name!r} is given twice")
        found[name] = value.strip()
    return found, problems


def excluded_files(text: str) -> list[str]:
    """The files left out as a whole. A row with a name never leaves out its file."""
    return list(dict.fromkeys(row.path for row in parse_rows(text) if not row.names))


def quarantine_names(text: str) -> list[str]:
    return [row.names[-1] for row in parse_rows(text) if row.names]


def quarantine_expression(text: str) -> str:
    return " and ".join(f"not {name}" for name in quarantine_names(text))
