"""B3-2 (OI-3437): the tiebreaker's brief names the file and line of every open blocker."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import review_stack_support  # noqa: F401  (puts scripts/ and scripts/lib on sys.path)
import review_cap_tiebreaker as rct
import review_cap_verdicts as rcv
import review_rounds

H1, H2, H3 = "a1" * 6 + "0001", "b2" * 6 + "0002", "c3" * 6 + "0003"


def _line(head, count, report=""):
    return SimpleNamespace(
        head_sha=head, verdict="fail", blocking_count=count, granted_by="", report_path=report,
    )


def _cap(*lines):
    return SimpleNamespace(pr_number=7, rounds=tuple(lines))


def _step():
    return SimpleNamespace(rule=review_rounds.B3_2, allowed=(rcv.VERKLEINEN, rcv.TERUG_NAAR_PLAN))


def _result(tmp_path, head, findings):
    d = tmp_path / "results"
    d.mkdir(exist_ok=True)
    (d / "pr-7-codex_gate.json").write_text(json.dumps({"commit_sha": head, "blocking_findings": findings}))
    return d


def _brief(cap, results):
    return rct.build_instruction(7, _step(), cap, "1 file changed", results)


def _round_text(brief, n):
    parts = brief.split(f"  round {n}:")[1].split("\n  round ")[0]
    return parts.split("\n\n")[0]


def test_open_blocker_under_latest_round_and_solved_one_under_earlier(tmp_path):
    report = tmp_path / "r1.md"
    report.write_text("## Findings\n\n### Blocking\n\n- [BLOCKING] scripts/rij/slot.sh:12 leaks a lock\n")
    results = _result(tmp_path, H3, [{"file_path": "rijbeurt.py", "line": 88, "message": "T7 open"}])
    cap = _cap(_line(H1, 1, str(report)), _line(H2, 0), _line(H3, 1))
    brief = _brief(cap, results)
    assert "rijbeurt.py:88" in _round_text(brief, 3)
    assert "slot.sh" not in _round_text(brief, 3) and "rijbeurt.py" not in _round_text(brief, 1)
    assert "slot.sh:12" in _round_text(brief, 1)
    assert "name the files that still carry open blockers on the latest head" in brief
    print(brief)


def test_result_for_another_head_is_stale(tmp_path):
    results = _result(tmp_path, H2, [{"file_path": "wrong.py", "line": 1, "message": "other head"}])
    brief = _brief(_cap(_line(H3, 1)), results)
    assert "locations unknown (stale:" in brief and "wrong.py" not in brief


def test_unreadable_result_does_not_raise(tmp_path):
    results = tmp_path / "results"
    results.mkdir()
    (results / "pr-7-codex_gate.json").write_text("{not json")
    assert "locations unknown (unreadable" in _brief(_cap(_line(H3, 1)), results)


def test_missing_result_is_named(tmp_path):
    assert "locations unknown (result missing" in _brief(_cap(_line(H3, 1)), tmp_path)


def test_report_count_mismatch_stays_unknown(tmp_path):
    report = tmp_path / "r.md"
    report.write_text("- [BLOCKING] a.py:1 x\n")
    brief = _brief(_cap(_line(H1, 2, str(report))), tmp_path)
    assert "report lists 1 of 2" in brief


def test_secret_in_message_is_masked(tmp_path):
    fake = "sk-" + "A1b2C3d4" * 4
    results = _result(tmp_path, H3, [{"file_path": "a.py", "line": 3, "message": "API_" + "KEY" + "=" + fake}])
    brief = _brief(_cap(_line(H3, 1)), results)
    assert fake not in brief and "<secret>" in brief


def test_thirty_findings_show_twenty(tmp_path):
    items = [{"file_path": f"f{i}.py", "line": i + 1, "message": "m"} for i in range(30)]
    brief = _brief(_cap(_line(H3, 30)), _result(tmp_path, H3, items))
    assert "f19.py:20" in brief and "f20.py" not in brief
    assert "10 more not shown" in brief


def test_block_is_bounded(tmp_path):
    items = [{"file_path": "p" * 100 + str(i), "line": 1, "message": "m" * 300} for i in range(20)]
    cap = _cap(*[_line(H3, 20) for _ in range(4)])
    block = rct._blockers_block(cap, _result(tmp_path, H3, items))
    assert len(block) < 4200 and "not shown" in block and "round 4:" in block


def test_without_results_dir_the_block_is_the_old_one():
    assert "locations" not in rct._blockers_block(_cap(_line(H3, 1)))


def test_latest_round_survives_many_long_earlier_findings(tmp_path):
    long_report = tmp_path / "long.md"
    long_report.write_text("".join(f"- [BLOCKING] old/f{i}.py:{i + 1} {'x' * 300}\n" for i in range(20)))
    results = _result(tmp_path, H3, [{"file_path": "newest.py", "line": 9, "message": "open"}])
    cap = _cap(*[_line(f"{i:012x}0001", 20, str(long_report)) for i in range(1, 6)], _line(H3, 1))
    block = rct._blockers_block(cap, results)
    assert "round 6:" in block and "newest.py:9" in block
    assert "earlier round(s) not shown" in block and len(block) <= 4200


def test_location_in_message_is_masked(tmp_path):
    token = "sk-" + "A1b2C3d4" * 4
    report = tmp_path / "r.md"
    report.write_text(f"- [BLOCKING] config/{token}.py:12 leaks\n")
    brief = _brief(_cap(_line(H3, 1, str(report))), tmp_path / "none")
    assert token not in brief
    results = _result(tmp_path, H3, [{"file_path": f"config/{token}.py", "line": 12, "message": "m"}])
    assert token not in _brief(_cap(_line(H3, 1)), results)


def test_result_with_fewer_findings_than_count_stays_unknown(tmp_path):
    results = _result(tmp_path, H3, [])
    brief = _brief(_cap(_line(H3, 1)), results)
    assert "locations unknown (result lists 0 of 1 blockers" in brief


def test_result_short_of_count_falls_back_to_report(tmp_path):
    report = tmp_path / "r.md"
    report.write_text("- [BLOCKING] real.py:9 the one blocker\n")
    results = _result(tmp_path, H3, [])
    brief = _brief(_cap(_line(H3, 1, str(report))), results)
    assert "real.py:9" in brief and "locations unknown" not in brief


def test_result_with_every_blocker_is_used(tmp_path):
    results = _result(tmp_path, H3, [
        {"file_path": "a.py", "line": 1, "message": "x"},
        {"file_path": "b.py", "line": 2, "message": "y"},
    ])
    brief = _brief(_cap(_line(H3, 2)), results)
    assert "a.py:1" in brief and "b.py:2" in brief and "locations unknown" not in brief
