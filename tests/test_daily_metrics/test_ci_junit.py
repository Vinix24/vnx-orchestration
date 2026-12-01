"""ADR-097 M3b: the writer reads each attempt's own JUnit artifact; only gh is replaced."""
import io
import json
import zipfile
from pathlib import Path

import pytest

from .test_ci_runs import execute, run_row, writer  # writer: shared fixture

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "junit"
STOPS = ["rate_limited", "call_budget_exhausted"]


def zipped(*documents):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for number, document in enumerate(documents):
            # Fixed header fields: the clock must not change the bytes between xdist workers.
            member = zipfile.ZipInfo(f"reports/{number}.xml", date_time=(1980, 1, 1, 0, 0, 0))
            member.create_system, member.external_attr = 3, 0o100600 << 16
            archive.writestr(member, document)
    return buffer.getvalue()


def suite(**cases):
    """``name=""`` passes; any other value is the testcase's child XML."""
    body = "".join(f'<testcase classname="t" name="{name}">{child}</testcase>' for name, child in cases.items())
    return f"<testsuite>{body}</testsuite>"


def artifact(attempt=1, ident=None, **changes):
    item = dict(id=ident or 100 + attempt, name="junit", expired=False,
                created_at=f"2026-11-{22 + attempt}T23:59:00Z",
                workflow_run={"id": 7, "head_sha": "a" * 40})
    item.update(changes)
    return item


def github(listing, blobs, extra=None):
    """Artifact endpoints on top of the M3a transport; ``blobs`` is keyed by artifact id."""
    def override(args, count):
        if extra and (response := extra(args, count)) is not None:
            return response
        if "/artifacts?name=junit" in args[2]:
            return 0, json.dumps({"total_count": len(listing), "artifacts": listing}), ""
        if args[2].endswith("/zip"):
            blob = blobs[int(args[2].split("/")[-2])]
            return blob if isinstance(blob, tuple) else (0, blob, "")
    return override


def collect(writer, path, listing, blobs, rows=None, extra=None, **options):
    return execute(writer, path, rows, override=github(listing, blobs, extra), artifact="junit", **options)


def reasons(record):
    return [record[name]["unknown_reason"] for name in ("failed_tests", "retry_pass_tests")]


def test_zip_bytes_ignore_the_clock(monkeypatch):
    import time

    built = []
    for stamp in (1_000_000_000, 2_000_000_000):
        monkeypatch.setattr(time, "time", lambda stamp=stamp: stamp)
        built.append(zipped(suite(ok="")))
    assert built[0] == built[1]


@pytest.mark.parametrize("name,failed,retried", [
    ("pytest.xml", ["test_sample::test_bad", "test_sample::test_teardown"], []),
    ("pytest_rerunfailures.xml", ["test_sample::test_bad"], ["test_sample::test_flaky"]),
    ("vitest.xml", ["src/sum.test.ts::sum > fails"], ["src/sum.test.ts::sum > retries"]),
], ids=["pytest", "pytest-rerunfailures", "vitest"])
def test_fixture_reports(writer, tmp_path, name, failed, retried):
    result, records, calls = collect(writer, tmp_path, [artifact()],
                                     {101: zipped((FIXTURES / name).read_text())})
    assert records[0]["failed_tests"]["value"] == failed
    assert records[0]["retry_pass_tests"]["value"] == retried
    source = records[0]["failed_tests"]["source"]
    assert all(part in source for part in ("'junit'", "runs/7/attempts/1", "reports/0.xml"))
    assert result["calls"] == len(calls) and result["junit_unknown"] == []


def counted(counts, **cases):
    return suite(**cases).replace("<testsuite>", f"<testsuite {counts}>")


# The shapes pytest 8.4 writes around teardown errors, with the counts it declares for them.
TEARDOWN = '<error message="failed on teardown with &quot;RuntimeError&quot;"/>'


@pytest.mark.parametrize("document", [
    counted('tests="2" failures="0" errors="1" skipped="0"', a=TEARDOWN),
    counted('tests="2" errors="1" skipped="1"', a="<skipped/>" + TEARDOWN),
    '<testsuite tests="1" failures="1" errors="1"><testcase classname="t" name="a"><failure/></testcase>'
    f'<testcase classname="t" name="a">{TEARDOWN}</testcase></testsuite>',
    '<testsuites tests="2" failures="1"><testsuite tests="1"><testcase classname="t" name="a"/></testsuite>'
    '<testsuite failures="1"><testcase classname="t" name="b"><failure/></testcase></testsuite></testsuites>',
], ids=["pass-then-teardown", "skip-then-teardown", "fail-then-teardown", "root-total-matches"])
def test_accounted_counts_are_known(writer, tmp_path, document):
    record = collect(writer, tmp_path, [artifact()], {101: zipped(document)})[1][0]
    assert record["failed_tests"]["unknown_reason"] is None


@pytest.mark.parametrize("document,mismatch", [
    (counted('tests="3" failures="2"', a="<failure/>", b="", c=""), "failures declared=2 accounted=1"),
    (counted('errors="2"', a="<error/>"), "errors declared=2 accounted=1"),
    (counted('errors="0"', a="<error/>"), "errors declared=0 accounted=1"),
    (counted('skipped="2"', a="<skipped/>"), "skipped declared=2 accounted=1"),
    (counted('tests="3"', a="", b=""), "tests declared=3 accounted=2"),
    (counted('tests="1"', a="", b=""), "tests declared=1 accounted=2"),
    (counted('tests="1"', a=TEARDOWN), "tests declared=1 accounted=2"),
    (f'<testsuites tests="3">{suite(a="")}{suite(b="")}</testsuites>', "tests declared=3 accounted=2"),
    (f'<testsuites failures="0">{suite(a="<failure/>")}</testsuites>', "failures declared=0 accounted=1"),
    ('<testsuites><testsuite name="s1" tests="2"><testcase classname="t" name="a"/></testsuite>'
     f'{suite(b="")}</testsuites>', "testsuite 's1': tests declared=2 accounted=1"),
    ('<testsuite name="outer" tests="1"><testsuite><testcase classname="t" name="a"/></testsuite></testsuite>',
     "testsuite 'outer': tests declared=1 accounted=0"),
    (counted('skipped="-1"', a=""), "invalid suite count skipped='-1'"),
], ids=["codex-reproduction", "errors-short", "errors-surplus", "skipped", "tests-too-large", "tests-too-small",
        "teardown-hidden-pass", "root-tests", "root-failures", "one-bad-suite", "nested-not-direct",
        "negative-skipped"])
def test_unaccounted_counts_are_unreadable(writer, tmp_path, document, mismatch):
    record = collect(writer, tmp_path, [artifact()], {101: zipped(document)})[1][0]
    assert reasons(record) == ["junit_unreadable"] * 2
    assert record["failed_tests"]["value"] is None and mismatch in record["failed_tests"]["source"]


def test_zero_failures_is_an_empty_list_and_shards_merge(writer, tmp_path):
    record = collect(writer, tmp_path / "green", [artifact()], {101: zipped(suite(ok=""))})[1][0]
    assert record["failed_tests"]["value"] == [] and record["retry_pass_tests"]["value"] == []
    shards = zipped(suite(b="<failure/>", a="<error/>"), suite(b="<flakyFailure/>", c=""))
    record = collect(writer, tmp_path / "shards", [artifact()], {101: shards})[1][0]
    assert record["failed_tests"]["value"] == ["t::a", "t::b"]
    assert record["retry_pass_tests"]["value"] == []  # A failure anywhere outranks a flaky pass.


def test_no_key_makes_no_artifact_call(writer, tmp_path):
    _, records, calls = execute(writer, tmp_path)
    assert reasons(records[0]) == ["junit_not_configured"] * 2
    assert not any("artifacts" in call[2] for call in calls)


@pytest.mark.parametrize("listing", [[], [artifact(name="junit-other")]], ids=["empty", "other-name"])
def test_missing_artifact_is_final(writer, tmp_path, listing):
    result, records, _ = collect(writer, tmp_path, listing, {})
    assert reasons(records[0]) == ["junit_artifact_missing"] * 2
    assert result["coverage"] == "complete" and len(result["junit_unknown"]) == 2
    assert not writer.retryable(records[0])


@pytest.mark.parametrize("listing", [
    [artifact(2)],
    [artifact(), artifact(ident=900)],
    [artifact(), artifact(ident=900, created_at=None)],
    *[[artifact(**{key: bad})] for key, bad in [
        ("created_at", None), ("created_at", "nonsense"), ("created_at", "2026-11-23T23:57:59Z"),
        ("workflow_run", None), ("workflow_run", {}), ("workflow_run", {"id": 8, "head_sha": "a" * 40}),
        ("workflow_run", {"id": 7, "head_sha": "b" * 40})]],
], ids=["later-attempt-only", "two-candidates", "second-undated", "undated", "bad-date", "too-early",
        "no-workflow-run", "empty-workflow-run", "other-run", "other-head"])
def test_unproven_attempt_is_never_downloaded(writer, tmp_path, listing):
    _, records, calls = collect(writer, tmp_path, listing, {})
    assert reasons(records[0]) == ["junit_attempt_unverified"] * 2
    assert not any(call[2].endswith("/zip") for call in calls)


@pytest.mark.parametrize("blob", [
    b"not a zip", (1, "", "HTTP 502"), (0, "", ""), (None, "", "timeout"),
    zipped(), zipped("<testsuite><testcase"), zipped(suite(ok=""), "broken"),
    zipped("<coverage/>"), zipped("<testsuites/>"),
    zipped('<!DOCTYPE x [<!ENTITY a "b">]><testsuite><testcase classname="t" name="a"/></testsuite>'),
    zipped('<testsuite failures="1"><testcase classname="t" name="a"/></testsuite>'),
    zipped('<testsuite errors="x"><testcase classname="t" name="a"/></testsuite>'),
    zipped('<testsuite tests="2"/>', suite(ok="")),
    zipped('<testsuite><error/><testcase classname="t" name="a"/></testsuite>'),
    zipped(suite(a="<mystery/>")), zipped('<testsuite><testcase name="a"/></testsuite>'),
], ids=["not-a-zip", "http-502", "empty-download", "timeout", "empty-zip", "truncated-xml",
        "broken-second-member", "coverage-root", "no-testcases", "doctype", "failure-count-mismatch",
        "error-count-not-int", "test-count-mismatch", "suite-level-error", "unknown-child",
        "no-classname"])
def test_unreadable_reports_stay_unknown_and_retryable(writer, tmp_path, blob):
    _, records, _ = collect(writer, tmp_path, [artifact()], {101: blob})
    assert reasons(records[0]) == ["junit_unreadable"] * 2
    assert records[0]["queue_seconds"]["value"] == 10 and writer.retryable(records[0])
    fixed = collect(writer, tmp_path, [artifact()], {101: zipped(suite(ok=""))})
    assert fixed[0]["written"] == 1
    saved = writer.existing_records(tmp_path / "state/ci_runs.ndjson")
    assert [r["failed_tests"]["value"] for r in saved.values()] == [[]]


@pytest.mark.parametrize("expired", [True, None, "false"])
def test_expired_or_unproven_expiry(writer, tmp_path, expired):
    record = collect(writer, tmp_path, [artifact(expired=expired)], {})[1][0]
    assert reasons(record) == ["junit_unreadable"] * 2


@pytest.mark.parametrize("response,reason", [((1, "", "HTTP 502"), "source_missing"),
                                             ((0, '{"artifacts": null}', ""), "source_invalid")],
                         ids=["http-502", "null-artifacts"])
def test_failed_listing(writer, tmp_path, response, reason):
    def extra(args, count):
        return response if "/artifacts?" in args[2] else None
    record = collect(writer, tmp_path, [], {}, extra=extra)[1][0]
    assert reasons(record) == [reason] * 2


TWO = [artifact(1), artifact(2)]
FIRST = zipped(suite(a="<failure/>", b="<failure/>", gone="<failure/>", skip="<error/>"))
SECOND = zipped(suite(a="", b="<failure/>", skip="<skipped/>", marked="<rerunFailure/>"))


def test_fail_then_pass_on_one_head(writer, tmp_path):
    _, records, calls = collect(writer, tmp_path, TWO, {101: FIRST, 102: SECOND}, [run_row(2)])
    assert records[1]["retry_pass_tests"]["value"] == ["t::a", "t::marked"]
    assert "attempts/1 artifact='junit' artifact_id=101" in records[1]["retry_pass_tests"]["source"]
    assert sum("/artifacts?" in c[2] for c in calls) == 1
    assert sum(c[2].endswith("/101/zip") for c in calls) == 1


@pytest.mark.parametrize("listing,first", [([artifact(2)], b""), (TWO, b"corrupt")],
                         ids=["first-not-listed", "first-corrupt"])
def test_unavailable_history_keeps_observed_ids_as_evidence(writer, tmp_path, listing, first):
    record = collect(writer, tmp_path, listing, {101: first, 102: SECOND}, [run_row(2)])[1][1]
    assert record["failed_tests"]["value"] == ["t::b"]
    assert record["retry_pass_tests"]["unknown_reason"] == "retry_history_unavailable"
    assert "observed=['t::marked']" in record["retry_pass_tests"]["source"]


def only_second_day(writer, tmp_path, extra=None):
    """Attempt 1 lies before the window, so its history needs its own reads."""
    from datetime import date

    from .test_ci_runs import NOW, transport
    runner, calls = transport([run_row(2)], override=github(TWO, {101: FIRST, 102: SECOND}, extra))
    writer.write_runs("vnx-dev", date(2026, 11, 24), date(2026, 11, 24), now=NOW, project_root=tmp_path,
                      state_dir=tmp_path / "state", runner=runner, artifact="junit")
    return list(writer.existing_records(tmp_path / "state/ci_runs.ndjson").values())


def test_history_outside_the_window_is_read(writer, tmp_path):
    records = only_second_day(writer, tmp_path)
    assert len(records) == 1 and records[0]["retry_pass_tests"]["value"] == ["t::a", "t::marked"]


@pytest.mark.parametrize("key,bad", [
    (key, bad) for key in ("id", "run_attempt", "head_sha", "status", "repository", "updated_at")
    for bad in (None, "alien", "MISSING")] + [("updated_at", "2026-11-26T00:00:00Z"), (None, None)])
def test_unproven_earlier_attempt(writer, tmp_path, key, bad):
    def extra(args, count):
        if args[2].endswith("/attempts/1"):
            if key is None:
                return 1, "", "HTTP 502"
            row = run_row(1)
            row[key] = bad
            if bad == "MISSING":
                del row[key]
            return 0, json.dumps(row), ""
    record = only_second_day(writer, tmp_path, extra)[0]
    assert reasons(record) == [None, "retry_history_unavailable"]


def test_ledger_supplies_history_without_rereading(writer, tmp_path):
    def first_night(args, count):
        if args[2].endswith("/102/zip"):
            return 1, "", "HTTP 502"
    collect(writer, tmp_path, TWO, {101: FIRST}, [run_row(2)], extra=first_night)
    result, _, calls = collect(writer, tmp_path, TWO, {102: SECOND}, [run_row(2)])
    assert result["written"] == 1 and not any(c[2].endswith("/101/zip") for c in calls)
    saved = writer.existing_records(tmp_path / "state/ci_runs.ndjson")
    assert saved[("org/repo", "vnx-dev", 7, 2)]["retry_pass_tests"]["value"] == ["t::a", "t::marked"]


def test_successor_never_loses_a_known_field(writer, tmp_path):
    collect(writer, tmp_path, [artifact(2)], {102: SECOND}, [run_row(2)])
    before = writer.existing_records(tmp_path / "state/ci_runs.ndjson")
    result = collect(writer, tmp_path, [], {}, [run_row(2)])[0]
    assert result["written"] == 0
    assert writer.existing_records(tmp_path / "state/ci_runs.ndjson") == before


def test_m3a_placeholder_line_is_replaced(writer, tmp_path):
    old = execute(writer, tmp_path)[1][0]
    for name in ("failed_tests", "retry_pass_tests"):
        old[name] = writer.wrapper("artifact='junit'; reader=M3b", reason="source_missing")
    (tmp_path / "state/ci_runs.ndjson").write_text(json.dumps(old) + "\n")
    assert collect(writer, tmp_path, [artifact()], {101: zipped(suite(ok=""))})[0]["written"] == 1


@pytest.mark.parametrize("reason", STOPS)
@pytest.mark.parametrize("stop_at", ["/artifacts?", "/102/zip"])
def test_stop_mid_run_wipes_whole_remaining_records(writer, tmp_path, reason, stop_at):
    # Calls: repo, discovery, then attempt 1 (read, jobs, PR-free listing, zip), then attempt 2.
    rows, options = [run_row(2)], {}
    if reason == "call_budget_exhausted":
        options["max_calls"] = {"/artifacts?": 4, "/102/zip": 8}[stop_at]

    def limit(args, count):
        if reason == "rate_limited" and stop_at in args[2]:
            return 1, "", "HTTP 429 rate limit exceeded"
    result, records, calls = collect(writer, tmp_path, TWO, {101: FIRST, 102: SECOND}, rows,
                                     extra=limit, **options)
    stopped = records if stop_at == "/artifacts?" else records[1:]
    assert len(records) == 2 and result["reason"] == reason and result["coverage"] == "incomplete"
    assert all(r[name]["unknown_reason"] == reason for r in stopped for name in writer.FIELDS)
    assert all(r["failed_tests"]["value"] for r in records if r not in stopped)
    assert {s["reason"] for s in result["skipped_attempts"]} == {reason}
    assert len(calls) <= options.get("max_calls", len(calls))


@pytest.mark.parametrize("reason", STOPS)
def test_stop_during_history_read(writer, tmp_path, reason):
    def extra(args, count):
        if args[2].endswith("/attempts/1"):
            return 1, "", "HTTP 429 rate limit exceeded"
    if reason == "rate_limited":
        record = only_second_day(writer, tmp_path, extra)[0]
    else:
        record = collect_budget(writer, tmp_path)
    assert all(record[name]["unknown_reason"] == reason for name in writer.FIELDS)


def collect_budget(writer, tmp_path):
    from datetime import date

    from .test_ci_runs import NOW, transport
    runner, calls = transport([run_row(2)], override=github(TWO, {102: SECOND}))
    writer.write_runs("vnx-dev", date(2026, 11, 24), date(2026, 11, 24), now=NOW, project_root=tmp_path,
                      state_dir=tmp_path / "state", runner=runner, artifact="junit", max_calls=7)
    assert len(calls) == 7 and calls[-1][2].endswith("/102/zip")
    return next(iter(writer.existing_records(tmp_path / "state/ci_runs.ndjson").values()))


def test_default_runner_keeps_zip_bytes(monkeypatch, tmp_path):
    import subprocess

    from daily_metrics.github_fetch import RunReader
    seen = {}

    def process(args, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(args, 0, b"PK\x03\x04\xff", b"")
    monkeypatch.setattr(subprocess, "run", process)
    assert RunReader(tmp_path, 1).download("repos/o/r/actions/artifacts/1/zip") == b"PK\x03\x04\xff"
    assert seen["text"] is False
