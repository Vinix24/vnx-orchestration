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


def test_test_run_log_yield_and_a_run_within_a_gate_is_kept_and_named(tmp_path):
    log = tmp_path / "slot.log"
    log.write_text("\n".join([local_line(1, "START same"), local_line(99, "DONE same rc=0"),
                              local_line(500, "START y"), local_line(600, "DONE y rc=yield"),
                              local_line(700, "START own waited=0min"), local_line(800, "DONE own rc=1"),
                              local_line(900, "WAIT z")]))
    got = report(tmp_path, lines("a"), test_log=f"vnx-dev={log}")
    own = got["projects"]["vnx-dev"]["profiles"]["test-round"]
    assert own["outcomes"] == {"failed": 1, "ok": 1}
    assert own["waited_s"]["not_measured"] == 2
    assert got["projects"]["vnx-dev"]["may_be_counted_twice"] == 1


@pytest.mark.parametrize("profile, overlapped, unmeasured, twice", [
    ("builder", 2, 0, 0), ("migration", 2, 0, 0), ("trial", 2, 0, 0), ("unknown", 2, 0, 0),
    ("gate", 0, 2, 1), ("test-round", 0, 2, 1)])
def test_a_test_run_within_a_record_stays_in_the_report(tmp_path, profile, overlapped, unmeasured, twice):
    log = tmp_path / "slot.log"
    log.write_text("\n".join([local_line(1, "START in"), local_line(99, "DONE in rc=1")]))
    got = report(tmp_path, lines("a", profile=profile), test_log=f"vnx-dev={log}")
    mine = got["projects"]["vnx-dev"]
    assert sum(group["runs"] for group in mine["profiles"].values()) == 2
    assert mine["profiles"]["test-round"]["outcomes"].get("failed") == 1
    assert (mine["overlapped"], mine["overlap_not_measured"], mine.get("may_be_counted_twice")) == (
        overlapped, unmeasured, twice)


@pytest.mark.parametrize("test_more, heavy_more, expected", [
    ({}, {}, True), ({"end": 120}, {}, False), ({"end": None}, {}, False), ({}, {"end": None}, False),
    ({}, {"profile": None}, False), ({}, {"source": None}, False), ({"source": "heavy"}, {}, False),
    ({}, {"project": "seo"}, False)])
def test_what_may_be_one_run(test_more, heavy_more, expected):
    test = {"project": "vnx-dev", "source": "test-log", "profile": "test-round", "start": 1, "end": 99} | test_more
    heavy = {"project": "vnx-dev", "source": "heavy", "profile": "gate", "start": 0, "end": 100} | heavy_more
    assert rep._may_be_one_run(test, heavy) is expected


def test_a_third_run_across_a_possible_pair_is_overlap(tmp_path):
    log = tmp_path / "slot.log"
    log.write_text("\n".join([local_line(1, "START in"), local_line(99, "DONE in rc=1")]))
    got = report(tmp_path, lines("a"), lines("c", 50, project="seo"), test_log=f"vnx-dev={log}")
    mine = got["projects"]["vnx-dev"]
    assert (mine["overlapped"], mine["overlap_not_measured"], mine["may_be_counted_twice"]) == (2, 0, 1)
    assert got["projects"]["seo"]["may_be_counted_twice"] == 0


def test_a_test_run_of_another_project_is_not_the_same_gate(tmp_path):
    log = tmp_path / "slot.log"
    log.write_text("\n".join([local_line(1, "START same"), local_line(99, "DONE same rc=0")]))
    got = report(tmp_path, lines("a"), test_log=f"seo={log}")
    assert got["projects"]["seo"]["profiles"]["test-round"]["outcomes"] == {"ok": 1}


@pytest.mark.parametrize("value", ["{log}", "={log}", "Not A Project={log}", "seo=", ""])
def test_a_test_run_log_without_a_valid_project(tmp_path, capsys, value):
    log = tmp_path / "slot.log"
    log.write_text("")
    spec = value.format(log=log)
    assert slot_cli.main(["report", "--test-run-log", spec, "--log-dir", str(tmp_path)]) == 2
    err = capsys.readouterr().err
    assert "<project>=<file>" in err and str(log) not in err and "Not A Project" not in err


def test_a_window_over_new_year(tmp_path):
    log = tmp_path / "slot.log"
    log.write_text("31-12 23:59:00 START n\n01-01 00:01:00 DONE n rc=0\n")
    (run,) = rep.read_test_runs(log, date(2026, 12, 20), date(2027, 1, 10), "vnx-dev")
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


def red_case(head, at, alone_red_too=False):
    out = [lines(head + "r", at, outcome="failed", head=head), lines(head + "n", at + 10, project="seo"),
           lines(head + "g", at + 2000, head=head)]
    return out + ([lines(head + "s", at + 1000, outcome="failed", head=head)] if alone_red_too else [])


@pytest.mark.parametrize("alone, count", [(False, 2), (True, 1)])
def test_red_next_to_work_and_then_green(tmp_path, alone, count):
    headless = [lines("h", 13000, outcome="failed", head=None), lines("hn", 13010, project="seo")]
    got = report(tmp_path, *red_case("1111111", 5000), *red_case("2222222", 9000, alone), *headless)
    assert got["red_then_green"] == {"count": count, "not_judged": 1}


def test_other_kinds_of_round_lines_are_not_damage(tmp_path):
    verdict = {"head_sha": "1234567aa", "seat": "codex", "recorded_at": iso(5)}
    other = [{"kind": kind, "recorded_at": iso(5), "head_sha": "7654321aa"} for kind in ("opened", "override")]
    source = tmp_path / "rounds"
    source.write_text("\n".join([json.dumps(r) for r in (verdict, *other)]))
    spec = f"vnx-dev=rounds:{source}"
    assert rep.read_evidence(spec, SINCE, SINCE) == ("vnx-dev", {"1234567"}, 0)
    damaged = [json.dumps({"head_sha": "1111111aa", "recorded_at": iso(5)}), '{"head_sha":"22',
               json.dumps(verdict | {"kind": "unheard_of", "head_sha": "3333333aa"})]
    source.write_text(source.read_text() + "\n" + "\n".join(damaged))
    assert rep.read_evidence(spec, SINCE, SINCE) == ("vnx-dev", {"1234567"}, 3)


def test_exit_codes_without_a_store(tmp_path, capsys):
    log = ["--log-dir", str(tmp_path)]
    assert slot_cli.main(["note-turn", "seo", *log]) == 0
    assert slot_cli.main(["note-turn", "Not A Project", *log]) == 2
    assert slot_cli.main(["report", "--json", *log]) == 0
    assert slot_cli.main(["report", "--since", "nonsense", *log]) == 2
    assert slot_cli.main(["report", "--evidence", f"seo=local-ci:{tmp_path}/absent", *log]) == 1
    assert slot_cli.main(["report", "--evidence", f"seo=rounds:{tmp_path}/absent", *log]) == 1
    assert slot_cli.main(["report", "--test-run-log", f"seo={tmp_path}/absent", *log]) == 1
    assert slot_cli.main(["report", "--log-dir", f"{tmp_path}/absent"]) == 1
    assert "Not A Project" not in capsys.readouterr().err


def test_the_reader_reads_what_the_client_writes(tmp_path):
    subprocess.run([sys.executable, str(ROOT / "scripts" / "slot_client" / "vnx_heavy_run.py"), "gate",
                    "--project", "vnx-dev", "--log-dir", str(tmp_path), "--", "/usr/bin/true"], check=True)
    today = datetime.now(timezone.utc).date()
    runs, skipped = rep.read_runs(tmp_path, today - timedelta(1), today)
    assert skipped == 0 and [(r["outcome"], r["no_start"]) for r in runs] == [("ok", False)]


DAY_TWO = 14 * 3600  # seconds from T0 to 5 January 00:00


def day_report(tmp_path, since, until, *runs, **kw):
    """Both lines of a run go in the file of the month it began in, as the client writes them."""
    months = {}
    for run in runs:
        months.setdefault(json.loads(run[0])["at"][:7], []).extend(run)
    for month, records in months.items():
        (tmp_path / f"runs-{month}.ndjson").write_text("\n".join(records) + "\n")
    return rep.build_report(tmp_path, since, until, date(2027, 3, 31), **kw)


def round_log(tmp_path, *entries):
    log = tmp_path / "slot.log"
    log.write_text("\n".join(local_line(seconds, rest) for seconds, rest in entries))
    return f"vnx-dev={log}"


@pytest.mark.parametrize("source", ["heavy", "test-log"])
def test_work_from_before_the_window_is_overlap(tmp_path, source):
    gate = lines("g", DAY_TWO, 60, outcome="failed")
    work, kw = [lines("w", DAY_TWO - 60, 180, project="seo")], {}
    if source == "test-log":
        work, kw = [], {"test_log": round_log(tmp_path, (DAY_TWO - 60, "START w"), (DAY_TWO + 120, "DONE w rc=0"))}
    got = day_report(tmp_path, date(2027, 1, 5), date(2027, 1, 5), gate, *work, **kw)
    assert got["projects"]["vnx-dev"]["red_gates"] == {"with_work": 1, "without_work": 0, "not_measured": 0}
    assert list(got["projects"]) == ["vnx-dev"] and gates(got)["runs"] == 1
    assert list(got["projects"]["vnx-dev"]["profiles"]) == ["gate"] and got["days_with_log"] == 1


def test_a_run_across_the_end_of_a_month(tmp_path):
    midnight = 27 * 86400 + DAY_TWO  # 1 February 00:00
    across = lines("a", midnight - 60, 180)
    beside = lines("b", midnight + 30, 30, project="seo")
    first = day_report(tmp_path, SINCE, date(2027, 1, 31), across, beside)
    assert gates(first)["outcomes"] == {"ok": 1} and gates(first)["duration_s"]["max"] == 180
    assert list(first["projects"]) == ["vnx-dev"]
    second = day_report(tmp_path, date(2027, 2, 1), date(2027, 2, 28), across, beside)
    assert list(second["projects"]) == ["seo"] and second["projects"]["seo"]["overlapped"] == 1


def test_green_the_day_after_the_window_counts(tmp_path):
    red = lines("r", DAY_TWO - 600, outcome="failed")
    got = day_report(tmp_path, SINCE, SINCE, red, lines("n", DAY_TWO - 590, project="seo"),
                     lines("g", DAY_TWO + 600))
    assert got["red_then_green"] == {"count": 1, "not_judged": 0}
    assert gates(got)["runs"] == 1


@pytest.mark.parametrize("asked, key", [(SINCE, "only_in_log"), (date(2027, 1, 5), "only_in_source")])
def test_a_verdict_after_midnight_belongs_to_the_gate_before_it(tmp_path, asked, key):
    source = tmp_path / "rounds"
    source.write_text(json.dumps({"head_sha": "abcdef012345", "seat": "codex", "recorded_at": iso(DAY_TWO + 180)}))
    got = day_report(tmp_path, asked, asked, lines("a", DAY_TWO - 120), evidence=[f"vnx-dev=rounds:{source}"])
    assert got["completeness"]["vnx-dev"][key] == []


def test_light_rounds_are_a_group_of_their_own(tmp_path):
    spec = round_log(tmp_path, (0, "START n"), (10, "LIGHT-START n"), (40, "LIGHT-DONE n rc=0"),
                         (100, "DONE n rc=1"))
    got = day_report(tmp_path, SINCE, SINCE, test_log=spec)
    groups = got["projects"]["vnx-dev"]["profiles"]
    assert {p: (g["outcomes"], g["duration_s"]["max"]) for p, g in groups.items()} == {
        "test-round": ({"failed": 1}, 100), "test-round-light": ({"ok": 1}, 30)}


def test_a_light_round_within_a_gate_is_overlap_and_never_that_gate(tmp_path):
    spec = round_log(tmp_path, (10, "LIGHT-START n"), (40, "LIGHT-DONE n rc=0"))
    mine = day_report(tmp_path, SINCE, SINCE, lines("a"), test_log=spec)["projects"]["vnx-dev"]
    assert (mine["overlapped"], mine["may_be_counted_twice"]) == (2, 0)


@pytest.mark.parametrize("earlier, unmeasured", [(False, 1), (True, 2)])
def test_a_run_with_an_unknown_start_cannot_say_no_overlap(tmp_path, earlier, unmeasured):
    spec = round_log(tmp_path, (500, "DONE n rc=0"))
    runs = [lines("a")] if earlier else []
    mine = day_report(tmp_path, SINCE, SINCE, *runs, test_log=spec)["projects"]["vnx-dev"]
    assert (mine["overlapped"], mine["overlap_not_measured"]) == (0, unmeasured)


DECEMBER = -5 * 86400  # 30 December 2026, seconds from T0


def write_month(tmp_path, month, *runs, tail=""):
    (tmp_path / f"runs-{month}.ndjson").write_text("\n".join(x for r in runs for x in r) + "\n" + tail)


def run_main(capsys, log_dir, *args, today=date(2027, 1, 10)):
    """(exit code, text output) of ``vnx slot report`` on one day."""
    out = []
    code = rep.main(["report", "--log-dir", str(log_dir), *args], out.append, today=today)
    capsys.readouterr()
    return code, "".join(out)


def period(capsys, log_dir, *args, **kw):
    code, text = run_main(capsys, log_dir, "--json", *args, **kw)
    assert code == 0
    got = json.loads(text)
    return got["since"], got["until"], got["days_with_log"]


def two_months(tmp_path, tail=""):
    write_month(tmp_path, "2026-12", lines("t", DECEMBER - 86400, profile="trial"), lines("a", DECEMBER), tail=tail)
    write_month(tmp_path, "2027-01", lines("b", 0, profile="test-round"))


def test_without_since_the_period_starts_at_the_first_recorded_day(tmp_path, capsys):
    two_months(tmp_path)
    (tmp_path / "runs-2026-13.ndjson").write_text("not read")
    (tmp_path / "runs-2020-01.ndjson.bak").write_text("not read")
    assert period(capsys, tmp_path) == ("2026-12-30", "2027-01-10", 12)
    assert "no runs recorded yet" not in run_main(capsys, tmp_path)[1]


@pytest.mark.parametrize("profile", ["gate", "test-round"])
def test_a_later_month_gives_the_start_when_the_oldest_holds_only_trials(tmp_path, capsys, profile):
    write_month(tmp_path, "2026-12", lines("t", DECEMBER, profile="trial"))
    write_month(tmp_path, "2027-01", lines("a", profile=profile))
    assert period(capsys, tmp_path) == ("2027-01-04", "2027-01-10", 7)


@pytest.mark.parametrize("trials", [True, False])
def test_a_log_without_a_counted_run_gives_today(tmp_path, capsys, trials):
    if trials:
        write_month(tmp_path, "2026-12", lines("t", DECEMBER, profile="trial"))
    assert period(capsys, tmp_path) == ("2027-01-10", "2027-01-10", 0)
    assert run_main(capsys, tmp_path)[1].startswith("no runs recorded yet\n")
    assert period(capsys, tmp_path, "--until", "2027-01-02") == ("2027-01-02", "2027-01-02", 0)


def test_a_missing_log_folder_stays_an_error(tmp_path, capsys):
    assert run_main(capsys, tmp_path / "absent") == (1, "")


def test_a_torn_last_line_in_the_oldest_month(tmp_path, capsys):
    two_months(tmp_path, tail='{"v":1,"ev')
    got = json.loads(run_main(capsys, tmp_path, "--json")[1])
    assert (got["since"], got["skipped_lines"]["runs"]) == ("2026-12-30", 1)


@pytest.mark.parametrize("until, expected", [("2026-12-20", ("2026-12-20", "2026-12-20", 0)),
                                             ("2027-01-02", ("2026-12-30", "2027-01-02", 4))])
def test_until_alone(tmp_path, capsys, until, expected):
    two_months(tmp_path)
    assert period(capsys, tmp_path, "--until", until) == expected


def test_since_given_is_used_as_it_is(tmp_path, capsys):
    two_months(tmp_path)
    assert period(capsys, tmp_path, "--since", "2027-01-01") == ("2027-01-01", "2027-01-10", 7)
    assert period(capsys, tmp_path, "--since", "2027-02-01") == ("2027-02-01", "2027-02-01", 0)
    assert run_main(capsys, tmp_path, "--since", "2027-01-05", "--until", "2027-01-04")[0] == 2


def many(count=30, **more):
    """Green gates of two projects over 15 days, without overlap."""
    return [lines(f"g{i}", i * 43200, project=("seo", "vnx-dev")[i % 2], **more) for i in range(count)]


def advice(tmp_path, runs, turns=1, today=date(2027, 1, 18)):
    (tmp_path / "turns-2027-01.ndjson").write_text(
        "".join(json.dumps({"v": 1, "at": iso(0), "project": "seo"}) + "\n" for _ in range(turns)))
    return report(tmp_path, *runs, today=today)["advice"]


def test_stop_when_no_rule_holds_and_each_rule_alone(tmp_path):
    assert advice(tmp_path, many())["verdict"] == "stop at part A"
    red = [red_case(head, 40000 + n * 43200) for n, head in enumerate(("aaaaaaa1", "aaaaaaa2"))]
    for runs, turns, name in ((many(), 30, "turns_per_week"), (many(waited_s=601), 1, "p75_wait_minutes"),
                              (many() + [run for case in red for run in case], 1, "red_then_green")):
        got = advice(tmp_path, runs, turns)
        assert got["verdict"] == "go on to part B"
        assert [n for n, r in got["rules"].items() if r["holds"]] == [name]


def test_the_wait_counts_every_run_and_no_trial(tmp_path):
    long = many(4, waited_s=6000)
    other = [lines(f"o{i}", 200000 + i * 43200, project=("seo", "vnx-dev")[i % 2], waited_s=6000, wait_reason="ci")
             for i in range(26)]
    trial = [lines(f"t{i}", 100 + i * 200, project="other", profile="trial", waited_s=6000) for i in range(3)]
    got = advice(tmp_path, long + other + trial)
    assert got["rules"]["p75_wait_minutes"] == {"value": 0, "holds": False}
    assert got["waits"]["seo"] == {"runs": 15, "waited": 2, "p75_minutes": 0, "longest_minutes": 100}
    assert "other" not in got["waits"]
    assert got["verdict"] == "stop at part A"


@pytest.mark.parametrize("waiting, holds", [(6, False), (8, True)])
def test_the_wait_rule_holds_above_a_quarter_of_the_runs(tmp_path, waiting, holds):
    """3 and 4 of the 15 runs of each project; the median would be 0 for both."""
    rest = [lines(f"r{i}", 400000 + i * 43200, project=("seo", "vnx-dev")[i % 2], waited_s=0) for i in range(30 - waiting)]
    got = advice(tmp_path, many(waiting, waited_s=3600) + rest)
    assert got["rules"]["p75_wait_minutes"] == {"value": 60 if holds else 0, "holds": holds}


@pytest.mark.parametrize("runs, turns, missing", [
    (many(30)[:20], 1, "days"), (many(29), 1, "gates 29 of 30"),
    ([lines(f"s{i}", i * 43200) for i in range(30)], 1, "projects with gates 1 of 2"),
    (many(), 0, "rule turns_per_week not measured"),
    (many(waited_s=None), 1, "rule p75_wait_minutes not measured")])
def test_not_enough_data(tmp_path, runs, turns, missing):
    verdict = advice(tmp_path, runs, turns, date(2027, 1, 10) if missing == "days" else date(2027, 1, 18))["verdict"]
    assert verdict.startswith("not enough data") and missing in verdict


def test_a_limit_comes_from_its_setting(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VNX_OVERRIDE_SLOT_REPORT_MIN_GATES", "31")
    assert "gates 30 of 31" in advice(tmp_path, many())["verdict"]
    monkeypatch.setenv("VNX_OVERRIDE_SLOT_REPORT_MIN_GATES", "many")
    assert rep.main(["report", "--log-dir", str(tmp_path), "--since", "2027-01-04"], today=date(2027, 1, 18)) == 1
    assert "VNX_SLOT_REPORT_MIN_GATES" in capsys.readouterr().err
