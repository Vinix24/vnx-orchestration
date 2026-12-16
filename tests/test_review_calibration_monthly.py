"""review_calibration_monthly: comparability, matched cohorts and delivery through the real command."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
import operator_queue as oq  # noqa: E402
import review_calibration_set as rcs  # noqa: E402

SCRIPT = ROOT / "scripts" / "review_calibration_monthly.py"
CASES = [
    {"id": "A1", "group": "A", "fault_files": ["a.py"], "fault_lines": {"a.py": [[10, 20]]},
     "mechanism_terms": ["concurrent"]},
    {"id": "C1", "group": "C", "known_minor": []},
]
DIGEST = rcs.make_lock(0, CASES)["set_digest"]
GOOD = {"severity": "error", "message": "concurrent writers", "file_path": "a.py", "line": 12}


def rec(month, case="A1", repeat=1, seat="stub", outcome="completed", digest=DIGEST, prompt="p1", rid=None):
    base = {"record_id": rid or f"{month}-{case}-{seat}-{repeat}-{outcome}", "case_id": case, "seat": seat,
            "repeat": repeat, "month": month, "dataset_digest": digest, "gate_prompt_digest": prompt,
            "outcome": outcome, "tokens": {"output_tokens": 10}, "duration_seconds": 2.0}
    if outcome == "completed":
        base.update(verdict="fail", findings=[GOOD] if case == "A1" else [])
    return base


def full(month, **kw):
    return [rec(month, c, n, **kw) for c in ("A1", "C1") for n in (1, 2)]


@pytest.fixture
def env(tmp_path):
    vdir = tmp_path / "repo" / rcs.SET_DIR / "v1"
    vdir.mkdir(parents=True)
    (vdir / "cases.json").write_text(json.dumps(CASES))
    (tmp_path / "state" / "review_calibration").mkdir(parents=True)
    return tmp_path


def seed(env, rows):
    (env / "state" / "review_calibration" / "runs.ndjson").write_text("".join(json.dumps(r) + "\n" for r in rows))


def cli(env, *args):
    return subprocess.run([sys.executable, str(SCRIPT), args[0], "--root", str(env / "repo"),
                           "--state-dir", str(env / "state"), *args[1:]], capture_output=True, text=True)


def report(env, *args):
    proc = cli(env, "report", *args)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_changed_dataset_digest_is_not_comparable(env):
    seed(env, full("2026-11") + full("2026-12", digest="f" * 64))
    out = report(env)
    assert "not comparable with the previous month" in out and "dataset_digest_differs" in out


def test_changed_prompt_digest_is_not_comparable(env):
    seed(env, full("2026-11") + full("2026-12", prompt="p2"))
    assert "gate_prompt_digest_differs" in report(env)


def test_prompts_swapped_between_cases_are_not_comparable(env):
    def month(m, a, c):
        return [rec(m, "A1", n, prompt=a) for n in (1, 2)] + [rec(m, "C1", n, prompt=c) for n in (1, 2)]
    seed(env, month("2026-11", "p1", "p2") + month("2026-12", "p2", "p1"))
    cmp = json.loads(report(env, "--json"))["comparison"]["2026-12"]["stub"]
    assert cmp == {"comparable": False, "reasons": ["gate_prompt_digest_differs"]}


@pytest.mark.parametrize("changed", [None, "C2"])
def test_prompt_digest_is_compared_per_case(env, changed):
    cases = CASES + [{"id": "C2", "group": "C", "known_minor": []}]
    (env / "repo" / rcs.SET_DIR / "v1" / "cases.json").write_text(json.dumps(cases))
    digest = rcs.make_lock(0, cases)["set_digest"]

    def month(m, new=None):
        return [rec(m, c["id"], n, digest=digest, prompt="p-new" if c["id"] == new else f"p-{c['id']}")
                for c in cases for n in (1, 2)]
    seed(env, month("2026-11") + month("2026-12", changed))
    cmp = json.loads(report(env, "--json"))["comparison"]["2026-12"]["stub"]
    if changed:
        assert cmp == {"comparable": False, "reasons": ["gate_prompt_digest_differs"]}
    else:
        assert (cmp["comparable"], cmp["cohort"]) == (True, 6)


def test_item_with_two_prompt_digests_in_one_month_is_not_comparable(env):
    retry = [rec("2026-12", "A1", 1, outcome="timeout", prompt="p2")]
    seed(env, full("2026-11") + retry + full("2026-12"))
    cmp = json.loads(report(env, "--json"))["comparison"]["2026-12"]["stub"]
    assert cmp == {"comparable": False, "reasons": ["gate_prompt_digest_mixed_within_month"]}


def test_months_without_a_shared_completed_item_are_not_comparable(env):
    def month(m, done):
        return [rec(m, c, n, outcome="completed" if c == done else "timeout") for c in ("A1", "C1") for n in (1, 2)]
    seed(env, month("2026-11", "A1") + month("2026-12", "C1"))
    cmp = json.loads(report(env, "--json", "--min-completed", "0.5"))["comparison"]["2026-12"]["stub"]
    assert cmp == {"comparable": False, "reasons": ["no_shared_completed_items"]}


@pytest.mark.parametrize("prompt", [None, "absent", "", 7])
def test_prompt_digest_missing_in_both_months_is_not_comparable(env, prompt):
    rows = full("2026-11", prompt=prompt) + full("2026-12", prompt=prompt)
    if prompt == "absent":
        for row in rows:
            del row["gate_prompt_digest"]
    seed(env, rows)
    cmp = json.loads(report(env, "--json"))["comparison"]["2026-12"]["stub"]
    assert cmp == {"comparable": False, "reasons": ["gate_prompt_digest_differs"]}


def hold(env, case="A1", repeat=1, seat="stub-held", month="2026-12"):
    claims = env / "state" / "review_calibration" / "claims"
    claims.mkdir(exist_ok=True)
    (claims / f"{month}.{case}.{seat}.r{repeat}.{DIGEST}").write_text("")


def test_seat_with_only_held_claims_is_in_the_record(env):
    seed(env, full("2026-12"))
    hold(env)
    hold(env, "C1", 2)
    seat = json.loads(report(env, "--json"))["months"]["2026-12"]["stub-held"]
    assert seat["counts"] == {"completed": 0, "failed": 0, "unknown": 2, "refused": 0}
    assert seat["items"] == {"A1 r1": "held_unknown", "C1 r2": "held_unknown"}
    assert (seat["planned"], seat["pending"]) == (4, ["A1 r2", "C1 r1"])


def test_month_with_only_held_claims_is_in_the_record(env):
    seed(env, full("2026-11"))
    hold(env)
    assert json.loads(report(env, "--json"))["months"]["2026-12"]["stub-held"]["counts"]["unknown"] == 1


def test_seat_under_80_percent_is_not_comparable(env):
    seed(env, full("2026-11") + full("2026-12")[:2] + [rec("2026-12", "C1", 1, outcome="timeout")])
    out = report(env)
    assert "stub: not comparable" in out and "current_completed_2_of_4_under_80%" in out
    assert "completed=2 failed=1" in out and "tokens: 30 duration=6.0s" in out


def test_failing_or_empty_k2_report_is_unavailable_not_zero(env):
    seed(env, full("2026-12"))
    assert f"calibration: {'calibration data unavailable'}" in report(env)  # no review_gates ledger: exit 2
    gates = env / "state" / "review_gates"
    gates.mkdir()
    (gates / "rounds.ndjson").write_text("")
    out = report(env)
    assert "calibration data unavailable" in out and "contradictions=0" not in out


def k2_answer(monkeypatch, contradictions, **partial):
    """Answer the K2 subprocess with one stub row in 2026-12."""
    import review_calibration_monthly as rcm
    payload = {"rows": [{"seat": "stub", "week": "2026-W50", "contradictions": contradictions, "raised_to_blocking": 0}],
               "unreadable_lines": [], "undated_lines": [], **partial}
    monkeypatch.setattr(rcm.subprocess, "run",
                        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, json.dumps(payload), ""))


def report_in_process(env, capsys, month="2026-12"):
    import review_calibration_monthly as rcm
    code = rcm.main(["report", "--root", str(env / "repo"), "--state-dir", str(env / "state"), "--month", month])
    out, err = capsys.readouterr()
    assert code == 0, err
    return out


def test_k2_month_with_zero_contradictions_shows_the_zero(env, capsys, monkeypatch):
    seed(env, full("2026-11") + full("2026-12"))
    k2_answer(monkeypatch, 0)
    assert "calibration: contradictions=0 raised=0" in report_in_process(env, capsys)
    assert "calibration: calibration data unavailable" in report_in_process(env, capsys, "2026-11")


@pytest.mark.parametrize("partial", [{"unreadable_lines": [{"line": 3, "error": "broken"}]}, {"undated_lines": [4]}])
def test_k2_zero_from_a_partly_read_ledger_is_unavailable(env, capsys, monkeypatch, partial):
    seed(env, full("2026-12"))
    k2_answer(monkeypatch, 0, **partial)
    out = report_in_process(env, capsys)
    assert "calibration data unavailable" in out and "contradictions=0" not in out


@pytest.mark.parametrize("value", [None, "x", "absent"])
def test_k2_row_without_a_usable_count_is_unavailable(env, capsys, monkeypatch, value):
    import review_calibration_monthly as rcm
    seed(env, full("2026-12"))
    row = {"seat": "stub", "week": "2026-W50", "raised_to_blocking": 0}
    if value != "absent":
        row["contradictions"] = value
    payload = json.dumps({"rows": [row], "unreadable_lines": [], "undated_lines": []})
    monkeypatch.setattr(rcm.subprocess, "run", lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, payload, ""))
    assert "calibration data unavailable" in report_in_process(env, capsys)


def test_comparison_runs_on_the_intersection(env):
    lost = [r for r in full("2026-12") if r["case_id"] != "A1"]  # month 2 lost the hard case
    lost += [rec("2026-12", "A1", 1, outcome="timeout"), rec("2026-12", "A1", 2, outcome="timeout")]
    seed(env, full("2026-11") + lost)
    out = report(env, "--min-completed", "0.5")
    assert "cohort=2" in out and "detected 0->0" in out
    assert "outside cohort A1 r1 previous=completed current=timeout" in out
    assert "outside cohort A1 r2 previous=completed current=timeout" in out


def test_json_counts_every_figure(env):
    seed(env, full("2026-12"))
    confirm = subprocess.run([sys.executable, str(ROOT / "scripts" / "review_calibration_score.py"), "confirm",
                              "2026-12-A1-stub-1-completed", "0", "right", "--root", str(env / "repo"),
                              "--state-dir", str(env / "state")], capture_output=True, text=True)
    assert confirm.returncode == 0, confirm.stderr
    seat = json.loads(report(env, "--json"))["months"]["2026-12"]["stub"]
    assert (seat["detected"], seat["counts"]["completed"], seat["tokens"], seat["planned"]) == (2, 4, 40, 4)  # the confirmation holds for the same text on the same case


def delivered(env, month="2026-12"):
    before = sorted(p for p in (env / "state").rglob("*") if p.is_file())
    proc = cli(env, "deliver", "--month", month, "--project-id", "tproj", "--inbox-state-dir", str(env / "queue"))
    after = sorted(p for p in (env / "state").rglob("*") if p.is_file())
    return proc, sorted(set(after) - set(before)), oq.read_lines("tproj", state_dir=env / "queue")


def test_deliver_again_after_another_run_keeps_one_point(env):
    seed(env, full("2026-12")[:3])
    first, _, _ = delivered(env)
    assert first.returncode == 0, first.stderr
    seed(env, full("2026-12"))
    second, _, lines = delivered(env)
    assert second.returncode == 0 and "already presented:" in second.stdout, second.stderr
    assert len([l for l in lines if l["kind"] == "opened"]) == 1
    assert [l["kanaal"] for l in lines if l["kind"] == "presented"] == ["status"]
    record = json.loads((env / "state" / "review_calibration" / "monthly" / "2026-12.json").read_text())
    assert record["months"]["2026-12"]["stub"]["counts"]["completed"] == 4


@pytest.mark.parametrize("current", ["2026-12", "2027-01"])
def test_resume_lines_only_for_the_current_month(env, capsys, monkeypatch, current):
    import review_calibration_run as rcr
    monkeypatch.setattr(rcr, "_month", lambda: current)
    seed(env, full("2026-12")[:3])
    code, delivery = deliver_in_process(env, capsys)
    assert code == 0, delivery
    block = oq.read_lines("tproj", state_dir=env / "queue")[0]["kopieerblok"]
    out = report_in_process(env, capsys)
    closed = "2026-12 is closed: its remaining items cannot be run any more"
    assert "run-set" not in delivery + block
    if current == "2026-12":
        assert "run-set --seat stub --repeats 2" in out and closed not in out + delivery
    else:
        assert "run-set" not in out and closed in out and closed in delivery


def test_deliver_opens_one_status_point_without_counts(env):
    seed(env, full("2026-12"))
    proc, added, lines = delivered(env)
    assert proc.returncode == 0, proc.stderr
    assert added == [env / "state" / "review_calibration" / "monthly" / "2026-12.json"]  # nothing else written
    opened = [l for l in lines if l["kind"] == "opened"]
    assert [l["vraag"] for l in opened] == ["Calibration 2026-12: record 2026-12.json"]
    assert opened[0]["kopieerblok"] == (
        f"record: {added[0]}\npython3 scripts/review_calibration_monthly.py report --month 2026-12"
        f" --root {(env / 'repo').resolve()} --state-dir {(env / 'state').resolve()}")
    assert [l["kanaal"] for l in lines if l["kind"] == "presented"] == ["status"]


def test_incomplete_current_month_report_lists_pending_and_resume(env, capsys, monkeypatch):
    import review_calibration_run as rcr
    monkeypatch.setattr(rcr, "_month", lambda: "2026-12")
    seed(env, full("2026-12")[:3])
    out = report_in_process(env, capsys)
    assert "2026-12 incomplete" in out and "pending: stub:C1 r2" in out
    assert (f"run-set --seat stub --repeats 2 --root {(env / 'repo').resolve()} "
            f"--state-dir {(env / 'state').resolve()}") in out


def test_resume_hint_without_given_paths_carries_none(monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))  # the import reorders sys.path for later queue imports
    import review_calibration_monthly as rcm
    args = rcm._parser().parse_args(["deliver", "--month", "2026-12"])
    assert rcm.resume_hint(args, ["stub"]) == "python3 scripts/review_calibration_run.py run-set --seat stub --repeats 2"


def test_deliver_names_a_seat_with_only_held_claims_as_incomplete(env):
    seed(env, full("2026-12"))
    hold(env)
    proc, added, _ = delivered(env)
    assert proc.returncode == 0, proc.stderr
    record = json.loads(added[0].read_text())
    assert record["state"] == {"2026-12": "incomplete"}
    seat = record["months"]["2026-12"]["stub-held"]
    assert seat["counts"]["unknown"] == 1 and "A1 r2" in seat["pending"]


def test_deliver_refuses_an_unknown_month_and_writes_nothing(env):
    seed(env, full("2026-12"))
    proc, added, lines = delivered(env, "2026-10")
    assert proc.returncode == 1 and "month_has_no_runs" in proc.stderr and added == [] and lines == []


def test_missing_runs_ledger_is_refused(env):
    proc = cli(env, "report")
    assert proc.returncode == 1 and "runs_missing" in proc.stderr


def deliver_in_process(env, capsys):
    import review_calibration_monthly as rcm
    code = rcm.main(["deliver", "--root", str(env / "repo"), "--state-dir", str(env / "state"), "--month", "2026-12",
                     "--project-id", "tproj", "--inbox-state-dir", str(env / "queue")])
    out, err = capsys.readouterr()
    return code, out + err


def status_lines(env):
    return [l for l in oq.read_lines("tproj", state_dir=env / "queue") if l["kind"] == "presented"]


def test_deliver_retry_presents_a_point_whose_presentation_never_ran(env, capsys, monkeypatch):
    import operator_queue_inbox as inbox
    seed(env, full("2026-12"))

    def stopped(*_a, **_kw):
        raise RuntimeError("stopped between ask and present")

    with monkeypatch.context() as patched:
        patched.setattr(inbox, "present", stopped)
        assert deliver_in_process(env, capsys)[0] == 2
    assert [l["kind"] for l in oq.read_lines("tproj", state_dir=env / "queue")] == ["opened"]
    code, text = deliver_in_process(env, capsys)
    assert code == 0 and "re-presented:" in text
    assert [l["kanaal"] for l in status_lines(env)] == ["status"]


def test_deliver_twice_presents_once(env, capsys):
    seed(env, full("2026-12"))
    first, second = deliver_in_process(env, capsys), deliver_in_process(env, capsys)
    assert first[0] == 0 and "opened:" in first[1]
    assert second[0] == 0 and "already presented:" in second[1]
    assert [l["kanaal"] for l in status_lines(env)] == ["status"]


@pytest.mark.parametrize("other_ref", [False, True])
def test_deliver_refuses_when_the_existing_point_cannot_be_found(env, capsys, monkeypatch, other_ref):
    import operator_queue_ask as qa
    seed(env, full("2026-12"))
    if other_ref:  # a presented point of another question is not this delivery
        line = qa.ask("tproj", bron="vraag", ref="antwoord", vraag="another question", sluit_bij="read",
                      opened_by="test", state_dir=env / "queue")
        oq.append_line("tproj", "presented", {"point_id": line["point_id"], "kanaal": "status", "sessie": "test"},
                       state_dir=env / "queue")
    monkeypatch.setattr(qa, "ask", lambda *_a, **_kw: None)
    code, text = deliver_in_process(env, capsys)
    assert code == 1 and "inbox_point_missing" in text


@pytest.mark.parametrize("presented", [False, True])
def test_deliver_on_a_closed_point_succeeds_only_if_it_was_presented(env, capsys, monkeypatch, presented):
    import operator_queue_inbox as inbox
    seed(env, full("2026-12"))
    with monkeypatch.context() as patched:
        if not presented:
            patched.setattr(inbox, "present", lambda *_a, **_kw: [])
        assert deliver_in_process(env, capsys)[0] == 0
    pid = oq.read_lines("tproj", state_dir=env / "queue")[0]["point_id"]
    oq.close_point("tproj", pid, uitkomst="vervallen", bewijs="test close", state_dir=env / "queue")
    code, text = deliver_in_process(env, capsys)
    if presented:
        assert code == 0 and "already presented:" in text
    else:
        assert code == 1 and "inbox_point_closed_unpresented" in text
    assert len(status_lines(env)) == int(presented)


def test_deliver_with_an_unreadable_queue_ledger_is_not_a_success(env, capsys, monkeypatch):
    import operator_queue_ask as qa
    seed(env, full("2026-12"))
    (env / "queue").mkdir()
    (env / "queue" / oq.LEDGER_FILENAME).write_text("{broken\n")
    monkeypatch.setattr(qa, "ask", lambda *_a, **_kw: None)
    code, text = deliver_in_process(env, capsys)
    assert code == 2 and "QueueUnreadable" in text
