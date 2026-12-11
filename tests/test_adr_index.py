"""The generated ADR index: header forms, closed status set, and freshness of INDEX.md."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import generate_adr_index as gen  # noqa: E402


def _adr(directory, number, header, body="## Decision\n\n**Keep the record as it was written.** More text.\n"):
    path = directory / f"ADR-{number}-x.md"
    path.write_text(f"# ADR-{number} — Title {number}\n\n{header}\n\n{body}", encoding="utf-8")
    return path


def _row(directory, number):
    return next(l for l in gen.render(directory).splitlines() if l.startswith(f"| [ADR-{number}]"))


@pytest.mark.parametrize("header, status, date", [
    ("**Status:** Accepted\n**Date:** 2026-05-01", "accepted", "2026-05-01"),
    ("**Status**: Accepted with Amendment\n**Date**: 2026-05-15", "accepted", "2026-05-15"),
    ("- **Status**: Accepted\n- **Date**: 2026-05-16", "accepted", "2026-05-16"),
    ("**Status:** Aangenomen 06-11-2026\n**Datum:** 2026-11-06", "accepted", "2026-11-06"),
    ("**Status:** Voorgesteld 15-11-2026", "proposed", "-"),
    ("## Status\n\nProposed — 2026-11-25.", "proposed", "-"),
    ("**Status:** Superseded by ADR-031", "superseded", "-"),
    ("**Status:** Accepted, superseded-in-part by ADR-024", "superseded-in-part", "-"),
    ('**Status:** Accepted; the "X" section below is superseded', "superseded-in-part", "-"),
    ("**Status:** Ingetrokken", "withdrawn", "-"),
])
def test_header_forms(tmp_path, header, status, date):
    _adr(tmp_path, "001", header)
    cells = [c.strip() for c in _row(tmp_path, "001").split("|")]
    assert (cells[3], cells[5], cells[6]) == (status, date, "Keep the record as it was written.")


@pytest.mark.parametrize("header, raw", [
    ("**Status:** Parked for now", "Parked for now"),
    ("**Status:** Not accepted", "Not accepted"),
    ("**Status:**", "(no status line)"),
    ("**Date:** 2026-05-01", "(no status line)"),
])
def test_unplaceable_status_is_unreadable(tmp_path, header, raw):
    _adr(tmp_path, "001", header, body="## Context\n\n**Status:** Accepted\n")
    row = _row(tmp_path, "001")
    assert f"unreadable: {raw}" in row
    assert row.endswith("| - |")


@pytest.mark.parametrize("body, decision", [
    ("## Besluit\n\n*(Plan: x.)*\n\n**1. Case.** A pinned head commit of a PR. Rest.\n", "Case. A pinned head commit of a PR."),
    ("## Decision\n\n### Only a subheading\n\n## Consequences\n\nNot this.\n", "-"),
    ("## Context\n\nNo decision section.\n", "-"),
])
def test_decision_line(tmp_path, body, decision):
    _adr(tmp_path, "001", "**Status:** Accepted", body=body)
    assert _row(tmp_path, "001").endswith(f"| {decision} |")


def test_secret_shaped_decision_is_dropped(tmp_path):
    shaped = "sort_" + "keys" + "=True"  # built here so this file holds no such literal
    _adr(tmp_path, "001", "**Status:** Accepted", body=f"## Decision\n\nThe manifest is written with {shaped}.\n")
    assert _row(tmp_path, "001").endswith("| - |")


def test_relations(tmp_path):
    _adr(tmp_path, "001", "**Status:** Superseded by ADR-002")
    _adr(tmp_path, "002", "**Status:** Accepted\n**Supersedes:** parts of ADR-001")
    assert "superseded by ADR-002" in _row(tmp_path, "001")
    assert "supersedes ADR-001" in _row(tmp_path, "002")


def test_number_collision_and_empty_directory_are_errors(tmp_path):
    assert gen.main(["--dir", str(tmp_path)]) == 2
    _adr(tmp_path, "001", "**Status:** Accepted")
    (tmp_path / "ADR-001-other.md").write_text("# ADR-001 — Other\n", encoding="utf-8")
    assert gen.main(["--dir", str(tmp_path)]) == 2
    assert not (tmp_path / "INDEX.md").exists()


def test_check_reports_first_differing_row(tmp_path, capsys):
    path = _adr(tmp_path, "001", "**Status:** Proposed")
    assert gen.main(["--dir", str(tmp_path), "--check"]) == 1  # no INDEX.md yet
    assert gen.main(["--dir", str(tmp_path)]) == 0
    assert gen.main(["--dir", str(tmp_path), "--check"]) == 0
    path.write_text(path.read_text().replace("Proposed", "Accepted"), encoding="utf-8")
    capsys.readouterr()
    assert gen.main(["--dir", str(tmp_path), "--check"]) == 1
    assert "| accepted |" in capsys.readouterr().err


def test_repository_index_is_current():
    assert gen.main(["--check"]) == 0
