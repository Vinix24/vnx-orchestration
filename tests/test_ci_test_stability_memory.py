"""scripts/ci/test_stability_memory.py on small trees; ``gh`` is replaced, no network."""
import json
import subprocess

import pytest
from test_ci_test_stability import PASSES, run, stability, tree

import test_stability_memory as memory

TEST = "tests/test_count.py::test_counts"
FINDING = {"test": TEST, "shape": "B", "files": ["tests/test_count.py"], "since": "head1"}
REAL_GH = memory.gh  # Hub puts itself in its place


class Hub:
    """Stands for ``gh``: each job has one attempt of a run and serves its log."""

    def __init__(self, monkeypatch):
        self.jobs, self.failures = [], []  # (run id, attempt, log or (exit, stderr))
        monkeypatch.setattr(memory, "gh", self)
        monkeypatch.setattr(memory, "PAUSE_SECONDS", 0)

    def add(self, printed, run_id=None, attempt=1, steps=({},)):
        log = printed if isinstance(printed, (tuple, type(None))) else "".join(
            f"2026-01-01T00:00:00.0000000Z {line}\n" for line in printed.splitlines())
        self.jobs.append((run_id or len(self.jobs) + 1, attempt, log, steps))

    def __call__(self, path):
        if self.failures:
            return 1, "", self.failures.pop(0)
        if "/workflows/" in path:
            runs = [{"id": i, "run_attempt": max(a for r, a, *_ in self.jobs if r == i)}
                    for i in sorted({r for r, *_ in self.jobs})]
            return 0, json.dumps({"total_count": len(runs), "workflow_runs": runs}), ""
        parts = path.split("?")[0].split("/")
        if parts[-1] == "jobs":
            jobs = [{"id": n, "name": "Test stability", "status": "completed", "started_at": f"{n:04}"}
                    | ({} if steps is ... else {"steps": steps})
                    for n, (r, a, _, steps) in enumerate(self.jobs) if (r, a) == (int(parts[-4]), int(parts[-2]))]
            return 0, json.dumps({"total_count": len(jobs), "jobs": jobs}), ""
        log = self.jobs[int(parts[-2])][2]
        assert log is not None, "the log of a job without steps was asked"
        return (*log[:1], "", log[1]) if isinstance(log, tuple) else (0, log, "")


def record_line(pr=7, unread=False, found=(FINDING,)):
    return memory.MARK + json.dumps({"pr": pr, "head": "head1", "unread": unread, "open": list(found)})


def read(tmp_path, run_id=99, attempt=1):
    out = tmp_path / "open.json"
    assert memory.main(["read", "--repo", "o/r", "--branch", "b", "--pr", "7", "--run-id", str(run_id),
                        "--attempt", str(attempt), "--output", str(out)]) == 0
    return json.loads(out.read_text())


def again(tmp_path, root, found, *extra, head="head2"):
    (tmp_path / "open.json").write_text(json.dumps({"state": "ok", "open": found}))
    assert memory.main(["again", "--root", str(root), "--head", head, "--open", str(tmp_path / "open.json"),
                        "--output", str(tmp_path / "again.json"), *extra]) == 0
    return [(f["status"], f["repeats"]) for f in json.loads((tmp_path / "again.json").read_text())["findings"]]


def record(tmp_path, capsys, head="head2", code=0, quiet=False):
    paths = [f"--{n}={tmp_path / f'{n}.json'}" for n in ("report", "open", "again")]
    capsys.readouterr()
    assert memory.main(["record", "--pr", "7", "--head", head, *paths,
                        "--output", str(tmp_path / "record.json")]) == code
    printed, errors = capsys.readouterr()
    assert not (quiet and errors), errors
    assert printed.splitlines()[-1].startswith(memory.MARK)
    return json.loads((tmp_path / "record.json").read_text()), printed


def test_found_repeated_repaired_and_forgotten(tmp_path, monkeypatch, capsys):
    counter, summary = tmp_path / "count", tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    counter.write_text("0")
    text = (f"from pathlib import Path\n\ndef test_counts():\n    path = Path({str(counter)!r})\n"
            "    n = int(path.read_text()) + 1\n    path.write_text(str(n))\n    assert n not in (2, 10)\n")
    root, base, head = tree(tmp_path, {"tests/test_count.py": text})
    hub = Hub(monkeypatch)
    run(tmp_path, root, base, head, code=4)
    (tmp_path / "out.json").rename(tmp_path / "report.json")
    for number, code in ((1, 0), (2, 4), (3, 0), (4, 0)):
        name = f"head{number}"
        if number == 3:
            (root / "tests/test_count.py").write_text("def test_counts():\n    pass\n")
        found = read(tmp_path)["open"]
        statuses = again(tmp_path, root, found, head=name)
        kept, printed = record(tmp_path, capsys, head=name, code=code)
        hub.add(printed)
        (tmp_path / "report.json").unlink(missing_ok=True)
        assert statuses == {1: [], 2: [("red", 4)], 3: [("cleared", memory.REPEATS)], 4: []}[number]
        assert kept["unread"] is False
        assert [(f["test"], f["since"]) for f in kept["open"]] == ([(TEST, "head1")] if number < 3 else [])
    assert "still red after 4" in summary.read_text() and "| new |" in summary.read_text()


def test_another_red_test_of_the_company_keeps_the_named_one_also_on_its_own_head(tmp_path, capsys):
    root, _, _ = tree(tmp_path, {"tests/test_count.py":
                                 "def test_counts():\n    pass\n\ndef test_other():\n    assert False\n"})
    assert again(tmp_path, root, [FINDING], "--times", "3", head="head1") == [("red", 1)]
    (tmp_path / "report.json").write_text(json.dumps({"rows": [], "files_run": []}))
    assert record(tmp_path, capsys, head="head1", code=4)[0]["open"] == [FINDING]


def test_each_repeat_gets_its_own_seed(tmp_path, monkeypatch):
    root, _, _ = tree(tmp_path, {"tests/test_count.py": PASSES})
    seeds = []

    def one_run(root, selection, shape, seed, options, taken):
        seeds.append(seed)
        return {"state": "done", "tests": {TEST: "passed"}}

    monkeypatch.setattr(stability, "one_run", one_run)
    assert again(tmp_path, root, [FINDING]) == [("cleared", 30)]
    assert len(set(seeds)) == 30


@pytest.mark.parametrize("files,excluded,status", [
    ({}, (), "removed"),
    ({"tests/test_count.py": "def test_renamed():\n    pass\n"}, (), "removed"),
    ({"tests/test_count.py": PASSES}, ("tests/test_count.py oi=OI-1 until=2027-01-01",), "excluded"),
    ({"tests/test_count.py": PASSES}, ("tests/test_count.py::test_counts oi=OI-1 until=2027-01-01",), "excluded"),
    ({"tests/test_count.py": "import pytest\n\n@pytest.mark.skip\ndef test_counts():\n    pass\n"}, (), "cut_off"),
], ids=["file gone", "test gone", "file listed", "test listed", "skipped proves nothing"])
def test_how_a_finding_closes(tmp_path, files, excluded, status):
    root, _, _ = tree(tmp_path, files or {"notes.txt": "x\n"}, excluded=excluded)
    assert [s for s, _ in again(tmp_path, root, [FINDING], "--times", "3")] == [status]


def test_no_time_left_is_cut_off_and_gives_3(tmp_path, capsys):
    root, _, _ = tree(tmp_path, {"tests/test_count.py": PASSES})
    assert again(tmp_path, root, [FINDING], "--budget-seconds", "0") == [("cut_off", 0)]
    kept, printed = record(tmp_path, capsys, code=3)
    assert kept["open"] == [FINDING] and f"cut_off after 0 of {memory.REPEATS}" in printed


@pytest.mark.parametrize("change", [{"test": "../x.py::t"}, {"files": ["/etc/x.py"]}, {"files": []},
                                    {"shape": "E"}, {"since": None}])
def test_a_bad_finding_is_refused(tmp_path, change):
    (tmp_path / "open.json").write_text(json.dumps({"state": "ok", "open": [{**FINDING, **change}]}))
    assert memory.main(["again", "--root", str(tmp_path), "--head", "h", "--open", str(tmp_path / "open.json"),
                        "--output", str(tmp_path / "again.json")]) == 2
    assert not (tmp_path / "again.json").exists()


def test_a_symlink_out_of_the_tree_is_refused(tmp_path):
    root, _, _ = tree(tmp_path, {"notes.txt": "x\n"})
    (tmp_path / "outside.py").write_text(PASSES)
    (root / "tests").mkdir()
    (root / "tests" / "test_count.py").symlink_to(tmp_path / "outside.py")
    with pytest.raises(stability.Unusable):
        memory.in_tree(root.resolve(), "tests/test_count.py")


def test_the_rerun_reads_attempt_one_and_the_last_line_wins(tmp_path, monkeypatch):
    hub = Hub(monkeypatch)
    hub.add(record_line(found=()) + "\nmore\n" + record_line(), run_id=5, attempt=1)
    hub.add(record_line(found=()), run_id=5, attempt=2)  # this attempt itself
    assert read(tmp_path, run_id=5, attempt=2) == {"state": "ok", "open": [FINDING], "without_record": []}


def test_cancelled_and_unread_and_other_pr_are_stepped_over(tmp_path, monkeypatch):
    hub = Hub(monkeypatch)
    other = {**FINDING, "test": "tests/test_count.py::test_old"}
    hub.add(record_line(found=[{**FINDING, "since": "head0"}, other]))
    hub.add(record_line(pr=8, found=()))
    hub.add(record_line(unread=True))
    hub.add("The operation was canceled.")
    got = read(tmp_path)
    assert got["state"] == "ok" and [j["job"] for j in got["without_record"]] == [3]
    assert [(f["test"], f["since"]) for f in got["open"]] == [(TEST, "head0"), (other["test"], "head1")]


@pytest.mark.parametrize("steps,state", [([], "ok"), (..., "read_error"), (None, "read_error"),
                                         ("", "read_error"), ({}, "read_error")])
def test_a_job_without_steps_has_no_log(tmp_path, monkeypatch, steps, state):
    hub = Hub(monkeypatch)
    hub.add(record_line(unread=True))
    hub.add(None, steps=steps)
    hub.add(record_line(found=(), unread=True))
    got = read(tmp_path)
    assert got["state"] == state
    if state == "ok":
        assert got["open"] == [FINDING] and [j["job"] for j in got["without_record"]] == [1]


@pytest.mark.parametrize("log,state", [
    ((1, "gh: Not Found (HTTP 404)"), "expired"),
    ((1, "gh: Gone (HTTP 410)"), "expired"),
    ((1, "gh: Bad Gateway (HTTP 502)"), "read_error"),
    (memory.MARK + "{", "read_error"),
    (memory.MARK + "{}", "read_error"),
    (record_line(pr=None), "read_error"),
    (record_line(unread=None), "read_error"),
    (record_line(found=[{"test": TEST}]), "read_error"),
])
def test_a_log_that_cannot_be_read_keeps_what_was_read(tmp_path, monkeypatch, log, state):
    hub = Hub(monkeypatch)
    hub.add(log)
    hub.add(record_line(unread=True))
    assert read(tmp_path) == {"state": state, "open": [FINDING], "without_record": []}


@pytest.mark.parametrize("errors,state", [(2, "ok"), (3, "read_error")])
def test_three_tries(tmp_path, monkeypatch, errors, state):
    hub = Hub(monkeypatch)
    hub.add(record_line())
    hub.failures = ["HTTP 502"] * errors
    assert read(tmp_path)["state"] == state


@pytest.mark.parametrize("answer", ["", "{}", '{"total_count": 101, "workflow_runs": []}',
                                    '{"total_count": 2, "workflow_runs": []}',
                                    '{"total_count": null, "workflow_runs": []}',
                                    '{"total_count": 1, "workflow_runs": [{"id": 1}]}'])
def test_a_list_that_is_not_whole_is_never_none(tmp_path, monkeypatch, answer):
    monkeypatch.setattr(memory, "gh", lambda path: (0, answer, ""))
    assert read(tmp_path)["state"] == "read_error"


@pytest.mark.parametrize("content", [None, "{", "{}", '{"state": null, "open": []}', '{"state": "fine", "open": []}',
                                     '{"state": "ok", "open": null}', '{"state": "ok", "open": [{}]}'])
def test_record_without_a_good_read_is_unread(tmp_path, monkeypatch, capsys, content):
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    if content is not None:
        (tmp_path / "open.json").write_text(content)
    assert record(tmp_path, capsys, code=3)[0]["unread"] is True
    assert "not read whole" in (tmp_path / "summary.md").read_text()


def test_nothing_open_writes_no_summary(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    (tmp_path / "open.json").write_text(json.dumps({"state": "ok", "open": []}))
    assert record(tmp_path, capsys, quiet=True)[0]["open"] == []
    assert not (tmp_path / "summary.md").exists()


@pytest.mark.parametrize("change", [None, {}, {"status": None}, {"status": "weird"}, {"status": "green"},
                                    {"status": "cleared", "since": "other"},
                                    {"status": "cleared", "head": "head1"}, {"status": "cleared", "head": None}])
def test_nothing_but_a_known_word_closes(tmp_path, capsys, change):
    (tmp_path / "open.json").write_text(json.dumps({"state": "ok", "open": [FINDING]}))
    if change is not None:
        (tmp_path / "again.json").write_text(json.dumps(
            {"head": change.get("head", "head2"), "findings": [{**FINDING, **change}]}))
    assert record(tmp_path, capsys, code=3)[0]["open"] == [FINDING]


@pytest.mark.parametrize("row,unread,kept", [
    ({"verdict": "unstable", "load_only": False}, False, 1), ({"verdict": "unstable", "load_only": None}, False, 1),
    ({"verdict": "weird", "load_only": True}, False, 1), ({"verdict": "unstable", "load_only": True}, False, 0),
    ({"verdict": "broken", "load_only": False}, False, 0), ({"verdict": "unstable", "runs": []}, True, 0),
    ({"verdict": "unstable", "runs": ["Z"]}, True, 0),
])
def test_which_rows_of_the_report_are_remembered(tmp_path, capsys, row, unread, kept):
    (tmp_path / "open.json").write_text(json.dumps({"state": "ok", "open": []}))
    report = {"rows": [{"test": TEST, "runs": ["B2"], **row}], "files_run": ["tests/test_count.py"]}
    (tmp_path / "report.json").write_text(json.dumps(report))
    got = record(tmp_path, capsys, head="head1", code=3 if unread else 0)[0]
    assert (got["unread"], got["open"]) == (unread, [FINDING] * kept)


@pytest.mark.parametrize("knows_the_flag", [True, False])
def test_a_job_log_with_colours_is_read_by_a_new_and_by_an_old_gh(tmp_path, monkeypatch, knows_the_flag):
    """gh 2.97 and later refuse such a log without the flag; an older gh stops on the flag (OI-3791)."""
    hub = Hub(monkeypatch)
    hub.add("\x1b[36;1mset -e\x1b[0m\n" + record_line())

    def start(command, **_):
        flagged = "--allow-escape-sequences" in command
        code, out, err = hub(command[-1])
        if flagged and not knows_the_flag:
            code, out, err = 1, "", "unknown flag: --allow-escape-sequences"
        elif knows_the_flag and "\x1b" in out and not flagged:
            code, out, err = 1, "", "the response contains terminal escape sequences"
        return subprocess.CompletedProcess(command, code, out, err)

    monkeypatch.setattr(memory, "gh", REAL_GH)
    monkeypatch.setattr(subprocess, "run", start)
    assert read(tmp_path) == {"state": "ok", "open": [FINDING], "without_record": []}
