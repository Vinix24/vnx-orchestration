"""The finding classifier: ordered rule tables in, class, mechanism and pattern key out."""
from __future__ import annotations

import dataclasses
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import finding_pattern_class as fpc  # noqa: E402
import review_finding_source as rfs  # noqa: E402

FIXTURE = json.loads(
    (ROOT / "tests" / "fixtures" / "finding_pattern_class" / "terugblik_vnx_dev.json").read_text(encoding="utf-8"))
# Agreement of the first run on the fixture; a table edit may raise it, never lower it.
AGREEMENT_FLOOR = 21


def _finding(text, file_path="", rubric_tag=""):
    return rfs.Finding(
        project_id="vnx-dev", pr_number=1, head_sha="a" * 40, seat="codex_gate", reviewer="codex_gate",
        role="backend-developer", rubric_tag=rubric_tag, file_path=file_path, line=0, text=text,
        recorded_at="2026-12-01T00:00:00Z", finding_id="0" * 12)


def _from_row(row):
    return _finding(row["raw_text"] or row["short"], row["file_path"], row["rubric_tag"])


def test_fixture_holds_only_the_21_vnx_dev_findings():
    assert len(FIXTURE) == 21
    assert len({row["number"] for row in FIXTURE}) == 21
    assert {row["project"] for row in FIXTURE} == {"vnx-dev"}
    assert {row["hand_class"] for row in FIXTURE} <= set(fpc.CLASSES)


def test_agreement_with_the_hand_classes():
    wrong = [(r["number"], r["hand_class"], fpc.classify(_from_row(r))[0])
             for r in FIXTURE if fpc.classify(_from_row(r))[0] != r["hand_class"]]
    assert len(FIXTURE) - len(wrong) >= AGREEMENT_FLOOR, wrong


@pytest.mark.parametrize("text", [
    "The caller receives a TypeError.",
    "A caller-chosen setting is read without applying the contract.",
])
def test_the_word_caller_alone_is_not_a_missed_caller(text):
    assert fpc.classify(_finding(text))[1] != "caller_not_updated"


@pytest.mark.parametrize("text", ["", "   ", "The colour of the button is off.", None, 7])
def test_unmatched_or_unusable_text_is_unclassified_and_generic(text):
    finding = _finding(text)
    assert fpc.classify(finding) == (fpc.UNCLASSIFIED, fpc.GENERIC)
    assert fpc.pattern_key(finding) is None


def test_unclassified_never_gets_a_mechanism(monkeypatch):
    monkeypatch.setattr(fpc, "CLASS_RULES", ())
    assert {fpc.classify(_from_row(r)) for r in FIXTURE} == {(fpc.UNCLASSIFIED, fpc.GENERIC)}


@pytest.mark.parametrize("text, expected", [
    ("Changes typed while the request is still pending are overwritten.", ("RACE", "pending_ui_state_overwrite")),
    ("While a save is pending, the form is reset.", ("RACE", "pending_ui_state_overwrite")),
    ("The row is marked done before the send succeeds.", ("NSF", fpc.GENERIC)),
    ("The row is marked done before send succeeds.", ("NSF", fpc.GENERIC)),
])
def test_rules_no_fixture_row_reaches(text, expected):
    assert fpc.classify(_finding(text)) == expected


def test_same_class_different_mechanism_has_a_different_key():
    symlink = _finding("The write follows a symlink out of the worktree.")
    torn = _finding("Appending after a torn JSON tail corrupts the ledger.")
    assert fpc.classify(symlink)[0] == fpc.classify(torn)[0] == "EI"
    assert fpc.pattern_key(symlink) == ("EI", "symlink_or_dotdot_path")
    assert fpc.pattern_key(torn) == ("EI", "torn_ledger_tail")


def test_classified_without_a_mechanism_has_no_key():
    finding = _finding("The report is silently dropped.")
    assert fpc.classify(finding) == ("NSF", fpc.GENERIC)
    assert fpc.pattern_key(finding) is None


def test_classification_keeps_no_state():
    findings = [_from_row(r) for r in FIXTURE]
    first = [fpc.classify(f) for f in findings]
    assert [fpc.classify(f) for f in reversed(findings)] == first[::-1]


def test_rubric_tag_only_breaks_a_tie():
    both = _finding("Concurrent writers silently drop rows.")
    assert fpc.classify(both)[0] == "RACE"
    assert fpc.classify(dataclasses.replace(both, rubric_tag="missing_risk_class: T6"))[0] == "NSF"
    for tag in ("missing_risk_class: T7", "missing_risk_class: T8", "missing_risk_class: T99", "garbage"):
        assert fpc.classify(dataclasses.replace(both, rubric_tag=tag))[0] == "RACE", tag
    one = _finding("The report is silently dropped.", rubric_tag="missing_risk_class: T1")
    assert fpc.classify(one)[0] == "NSF"


def test_rubric_prefix_in_the_text_is_not_evidence():
    finding = _finding("missing_risk_class: T7 — The colour is off.", rubric_tag="missing_risk_class: T7")
    assert fpc.classify(finding) == (fpc.UNCLASSIFIED, fpc.GENERIC)


def test_file_glob_narrows_a_rule():
    claim = "The claim is wrong for version 37."
    assert fpc.classify(_finding(claim, "docs/guide.md"))[0] == "KC"
    assert fpc.classify(_finding(claim, "scripts/x.py"))[0] == fpc.UNCLASSIFIED
    assert fpc.classify(_finding(claim, ""))[0] == fpc.UNCLASSIFIED


def test_mechanism_table_is_closed_and_complete():
    names = [m.name for m in fpc.MECHANISMS]
    assert len(names) == len(set(names))
    assert fpc.GENERIC not in names
    for mechanism in fpc.MECHANISMS:
        assert mechanism.cls in fpc.CLASSES, mechanism.name
        assert mechanism.match and mechanism.covered_by and mechanism.suggested_rule.endswith("."), mechanism.name
        for pattern in mechanism.match + mechanism.covered_by:
            re.compile(pattern)
    assert {rule.cls for rule in fpc.CLASS_RULES} <= set(fpc.CLASSES)


@pytest.mark.parametrize("name", [
    "unlocked_read_check_write", "stale_snapshot_write_back", "symlink_or_dotdot_path",
    "swallowed_exception", "caller_not_updated", "torn_ledger_tail",
])
def test_covered_by_recognises_the_existing_role_file(name):
    role = (ROOT / "agents" / "backend-developer" / "CLAUDE.md").read_text(encoding="utf-8").lower()
    mechanism = next(m for m in fpc.MECHANISMS if m.name == name)
    assert any(re.search(p, role) for p in mechanism.covered_by)


@pytest.mark.parametrize("name", ["doc_contradicts_behaviour", "proof_is_keyword_cooccurrence",
                                  "commit_before_audit_event", "pending_ui_state_overwrite"])
def test_covered_by_does_not_claim_the_gaps_the_role_file_has(name):
    role = (ROOT / "agents" / "backend-developer" / "CLAUDE.md").read_text(encoding="utf-8").lower()
    mechanism = next(m for m in fpc.MECHANISMS if m.name == name)
    assert not any(re.search(p, role) for p in mechanism.covered_by)
