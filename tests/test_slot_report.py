"""A2: the reader of the heavy-run log. Fixture lines are written here; one test uses the real client."""
import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
sys.path.insert(0, str(ROOT / "scripts"))

import slot_cli  # noqa: E402
from slot import slot_report as rep  # noqa: E402

SINCE = date(2027, 1, 4)
T0 = datetime(2027, 1, 4, 10, tzinfo=timezone.utc)


def iso(seconds):
    return (T0 + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def lines(run_id, start=0, length=100, project="vnx-dev", outcome="ok", **more):
    """The two log lines of one run; ``length=None`` gives a start without an end."""
    base = dict.fromkeys(rep.client.FIELDS["end"]) | dict(
        v=1, run_id=run_id, project=project, profile="gate", account="own", head="abcdef012345",
        wait_reason="load", waited_s=60, at=iso(start), event="start") | more
    out = [{k: base[k] for k in rep.client.FIELDS["start"]}]
    if length is not None:
        out.append(base | dict(event="end", at=iso(start + length), duration_s=length, outcome=outcome,
                               measure_ok=True))
    return [json.dumps(r) for r in out]


def report(tmp_path, *runs, today=date(2027, 1, 31), **kw):
    (tmp_path / "runs-2027-01.ndjson").write_text("\n" + "\n".join(x for r in runs for x in r) + "\n")
    return rep.build_report(tmp_path, SINCE, date(2027, 1, 31), today, **kw)


def gates(rep_dict, project="vnx-dev"):
    return rep_dict["projects"][project]["profiles"]["gate"]


def test_a_torn_line_and_a_start_without_an_end(tmp_path):
    bad_version = lines("x")[0].replace('"v": 1', '"v": 2')
    got = report(tmp_path, lines("a"), ['{"v":1,"ev', bad_version, '{"v":1}', *lines("n", waited_s=float("nan"))[:1]],
                 lines("b", 200, None),
                 lines("c", 300)[1:])
    assert got["skipped_lines"]["runs"] == 4
    assert gates(got)["outcomes"] == {"ok": 2, "unknown": 1}
    assert gates(got)["end_without_start"] == 1


@pytest.mark.parametrize("second_start, overlapped", [(50, 1), (100, 0)])
def test_overlap_of_two_projects(tmp_path, second_start, overlapped):
    got = report(tmp_path, lines("a"), lines("b", second_start, project="seo"))
    assert [p["overlapped"] for p in got["projects"].values()] == [overlapped, overlapped]


def test_null_values_stay_out_of_the_median(tmp_path):
    got = report(tmp_path, lines("a", waited_s=None), lines("b", 200, waited_s=30))
    assert gates(got)["waited_s"] == {"median": 30, "max": 30, "not_measured": 1}
    assert gates(got)["mem_peak_mb"]["not_measured"] == 2


def local_line(seconds, rest):
    return (T0 + timedelta(seconds=seconds)).astimezone().strftime("%d-%m %H:%M:%S ") + rest


def test_test_run_log_yield_and_one_count_for_one_gate(tmp_path):
    log = tmp_path / "slot.log"
    log.write_text("\n".join([local_line(1, "START same"), local_line(99, "DONE same rc=0"),
                              local_line(500, "START y"), local_line(600, "DONE y rc=yield"),
                              local_line(700, "START own waited=0min"), local_line(800, "DONE own rc=1"),
                              local_line(900, "WAIT z")]))
    got = report(tmp_path, lines("a"), test_log=log)
    own = got["projects"]["vnx-dev"]["profiles"]["test-round"]
    assert own["outcomes"] == {"failed": 1}
    assert own["waited_s"]["not_measured"] == 1


def test_a_window_over_new_year(tmp_path):
    log = tmp_path / "slot.log"
    log.write_text("31-12 23:59:00 START n\n01-01 00:01:00 DONE n rc=0\n")
    (run,) = rep.read_test_runs(log, date(2026, 12, 20), date(2027, 1, 10))
    assert run["duration_s"] == 120


@pytest.mark.parametrize("kind", ["rounds", "local-ci"])
def test_a_head_in_only_one_source(tmp_path, kind):
    source = tmp_path / "source"
    if kind == "rounds":
        source.write_text(json.dumps({"head_sha": "1234567aa", "seat": "codex", "recorded_at": iso(5)}))
    else:
        source.mkdir()
        (source / "local_ci_full_20270104T100005Z_HEAD_1234567aa.log").write_text("")
        (source / "local_ci_fast_20270104T100005Z_HEAD_7654321aa.log").write_text("")
    got = report(tmp_path, lines("a"), lines("b", 200, project="seo"), evidence=[f"vnx-dev={kind}:{source}"])
    assert got["completeness"]["vnx-dev"]["only_in_log"] == ["abcdef0"]
    assert got["completeness"]["vnx-dev"]["only_in_source"] == ["1234567"]
    assert got["completeness"]["seo"] == "completeness not measured"


def many(count=30, **more):
    """Green gates of two projects over 15 days, without overlap."""
    return [lines(f"g{i}", i * 43200, project=("seo", "vnx-dev")[i % 2], **more) for i in range(count)]


def advice(tmp_path, runs, turns=1):
    (tmp_path / "turns-2027-01.ndjson").write_text(
        "".join(json.dumps({"v": 1, "at": iso(0), "project": "seo"}) + "\n" for _ in range(turns)))
    return report(tmp_path, *runs, today=date(2027, 1, 18))["advice"]


def test_stop_when_no_rule_holds_and_each_rule_alone(tmp_path):
    assert advice(tmp_path, many())["verdict"] == "stop at part A"
    for runs, turns, name in ((many(), 30, "turns_per_week"), (many(waited_s=601), 1, "median_wait_minutes")):
        got = advice(tmp_path, runs, turns)
        assert got["verdict"] == "go on to part B"
        assert [n for n, r in got["rules"].items() if r["holds"]] == [name]


def red_case(head, at, alone_red_too=False):
    out = [lines(head + "r", at, outcome="failed", head=head), lines(head + "n", at + 10, project="seo"),
           lines(head + "g", at + 2000, head=head)]
    return out + ([lines(head + "s", at + 1000, outcome="failed", head=head)] if alone_red_too else [])


@pytest.mark.parametrize("alone, count, verdict", [(False, 2, "go on to part B"), (True, 1, "stop at part A")])
def test_red_next_to_work_and_then_green(tmp_path, alone, count, verdict):
    got = advice(tmp_path, many() + red_case("1111111", 5000) + red_case("2222222", 9000, alone))
    assert got["rules"]["red_then_green"]["value"] == count
    assert got["verdict"] == verdict


@pytest.mark.parametrize("runs, turns, missing", [
    (many(30)[:20], 1, "days"), (many(29), 1, "gates 29 of 30"),
    ([lines(f"s{i}", i * 43200) for i in range(30)], 1, "projects with gates 1 of 2"),
    (many(), 0, "rule turns_per_week not measured"),
    (many(waited_s=None), 1, "rule median_wait_minutes not measured")])
def test_not_enough_data(tmp_path, runs, turns, missing):
    (tmp_path / "turns-2027-01.ndjson").write_text(
        "".join(json.dumps({"v": 1, "at": iso(0), "project": "seo"}) + "\n" for _ in range(turns)))
    today = date(2027, 1, 10) if missing == "days" else date(2027, 1, 18)
    verdict = report(tmp_path, *runs, today=today)["advice"]["verdict"]
    assert verdict.startswith("not enough data") and missing in verdict


def test_exit_codes_without_a_store(tmp_path, capsys):
    log = ["--log-dir", str(tmp_path)]
    assert slot_cli.main(["note-turn", "seo", *log]) == 0
    assert slot_cli.main(["note-turn", "Not A Project", *log]) == 2
    assert slot_cli.main(["report", "--json", *log]) == 0
    assert slot_cli.main(["report", "--since", "nonsense", *log]) == 2
    assert slot_cli.main(["report", "--evidence", f"seo=local-ci:{tmp_path}/absent", *log]) == 1
    assert slot_cli.main(["report", "--evidence", f"seo=rounds:{tmp_path}/absent", *log]) == 1
    assert slot_cli.main(["report", "--test-run-log", f"{tmp_path}/absent", *log]) == 1
    assert slot_cli.main(["report", "--log-dir", f"{tmp_path}/absent"]) == 1
    assert "Not A Project" not in capsys.readouterr().err


def test_the_reader_reads_what_the_client_writes(tmp_path):
    subprocess.run([sys.executable, str(ROOT / "scripts" / "slot_client" / "vnx_heavy_run.py"), "gate",
                    "--project", "vnx-dev", "--log-dir", str(tmp_path), "--", "/usr/bin/true"], check=True)
    today = datetime.now(timezone.utc).date()
    runs, skipped = rep.read_runs(tmp_path, today - timedelta(1), today)
    assert skipped == 0 and [(r["outcome"], r["no_start"]) for r in runs] == [("ok", False)]
