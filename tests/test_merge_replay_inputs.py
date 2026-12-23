"""AB-R1: every refused merge is listed, classed and, when needed, saved with its gate's input."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
sys.path[:0] = [str(Path(__file__).resolve().parent.parent / "scripts" / part) for part in ("", "lib")]
import merge_replay_inputs as mri
import pr_merge

HEAD = "c" * 40
RUN = {**dict.fromkeys(mri.RUN_TEXTS, "completed"), "databaseId": 1, "headSha": HEAD}
LIVE = {"protection": {"enforce_admins": {"enabled": True}}, "rulesets": [], "{repo}": {"allow_auto_merge": False},
        "graphql": {"data": {"repository": {"mergeQueue": None}}}}
FIELDS = {"ci": ["runs", *(f"runs/0/{key}" for key in RUN)], "review": ["results", "requests", "obligations", "rounds", "reports", "reports/r.md"],
          "contract_invalid": ["dispatch_id", "lines", "lines_looked_at", "bytes", "sha256"],
          "branch_protection": [f"live/{key}" for key in ("protection", "repo", "rulesets", "merge_queue")]}
LINE = '{"event_type": "task_complete", "dispatch_id": "%s", "status": "%s", "ingested_at": "2026-12-0%d"}\n'
GOOD, BAD, LATER = (LINE % ("dlv-a", status, day) for status, day in (("success", 1), ("contract_invalid", 4), ("done", 9)))
OTHER = LINE % ("dlv-ab", "success", 9) + "[1]\n"  # a near-identical id, and a line that is no object
store = pytest.fixture(lambda tmp_path, capsys, monkeypatch: Store(tmp_path, capsys, monkeypatch))


class Store:
    def __init__(self, tmp, capsys, monkeypatch):
        self.tmp, self.state, self.out, self.capsys, self.calls, self.answer = tmp, tmp / "state", tmp / "out", capsys, 0, [RUN]
        self.ledger, self.results = self.state / "t0_receipts.ndjson", self.state / "review_gates" / "results"
        self.results.mkdir(parents=True)
        monkeypatch.setattr(mri, "subprocess", SimpleNamespace(run=self.gh, SubprocessError=subprocess.SubprocessError))

    def gh(self, argv, *, timeout, **_):
        self.calls, answer = self.calls + 1, self.answer
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, dict):
            answer = next(value for key, value in answer.items() if argv[2].endswith(key))
        return subprocess.CompletedProcess(argv, answer == "failed", answer if isinstance(answer, str) else json.dumps(answer), "")

    def add(self, gate="ci", drop="", **changes):  # booked by the door's own writer, then changed
        scratch = self.tmp / f"{len(list(self.tmp.iterdir()))}.ndjson"
        pr_merge._emit_refusal_receipt(pr_number=12, dispatch_id=changes.get("dispatch_id", "dlv-a"), refused_by=gate, head_sha=HEAD,
                                       preflight_gates=pr_merge._preflight_ledger([]), receipts_file=str(scratch))
        line = {key: value for key, value in {**json.loads(scratch.read_text()), **changes}.items() if key != drop}
        with self.ledger.open("a") as handle:
            handle.write(json.dumps(line) + "\n")

    def run(self, *flags):
        code = mri.main(["--state-dir", str(self.state), "--out", str(self.out), "--json", *flags])
        report = json.loads(self.capsys.readouterr().out or "null")
        last = self.out / (report["refusals"][-1]["detail"] if code == 0 else "none")
        return code, report, json.loads(last.read_text())["input"] if last.is_file() else None


@pytest.mark.parametrize("change", [{"drop": "refused_by"}, {"refused_by": None}, {"refused_by": ""}])
def test_a_refusal_without_a_gate_is_not_left_out(store, change):
    store.add(**change)
    assert [store.run()[1][key] for key in ("gates", "classes", "input_missing")] == [{"no_gate": 1}, {"needs_replay": 1}, 1]


@pytest.mark.parametrize("gate, change, kind, code", [
    *((gate, {}, "needs_replay", code) for gate, code in (("ci", 0), ("contract_invalid", 0), ("review", 1), ("branch_protection", 1))),
    *((gate, change, "passed_the_gates", 0) for gate, change in (("merge", {}), ("door", {}), ("ci", {"head_sha": ""}))),
    *(("ci", change, "needs_replay", 1) for change in ({"head_sha": None}, {"head_sha": "abc"}, {"drop": "head_sha"}, {"refused_by": None})),
    *((gate, {}, "unknown_gate", 1) for gate in ("pr_size", "CI", "new")), ("ci", {"refused_by": ["ci"]}, "unknown_gate", 1)])
def test_every_gate_has_its_class_and_exit_code(store, gate, change, kind, code):
    store.add(gate, **change)
    result, report, _ = store.run()
    assert (result, report["classes"]) == (code, {kind: 1})


@pytest.mark.parametrize("raw", [b'{"event_type": "pr_merge_ref\n', b"[1]\n", b"\xff\n"])
def test_a_broken_line_is_counted_and_never_exit_0(store, raw):
    store.add("contract_invalid")
    before = store.ledger.read_bytes()
    store.ledger.write_bytes(before + raw)
    code, report, _ = store.run()
    assert (code, report["read"], report["saved"], report["unreadable"]) == (1, 2, 1, 1)
    store.ledger.write_bytes(before)
    store.add("contract_invalid", dispatch_id="dlv-b")
    assert store.run()[2]["sha256"] == hashlib.sha256(before).hexdigest()


@pytest.mark.parametrize("gate, answer, code", [
    *(("ci", bad, 1) for bad in ("failed", OSError("absent"), subprocess.TimeoutExpired("gh", 30), "[{", [], None, [RUN] * 100)),
    *(("ci", [{**RUN, **bad}], 1) for bad in ({"status": ""}, {"conclusion": None}, {"headSha": "d" * 40}, {"databaseId": None})),
    ("branch_protection", LIVE, 0), *(("branch_protection", {**LIVE, **bad}, 1) for bad in (
        {"protection": {}}, {"{repo}": {}}, {"rulesets": None}, {"graphql": {"data": None}}, {"graphql": {"errors": [1]}}))])
def test_a_failed_or_half_fetch_is_missing_and_leaves_no_file(store, gate, answer, code):
    store.add(gate)
    store.answer = answer
    result, report, saved = store.run()
    assert (result, report["input_missing"], store.out.exists()) == (code, code, not code)
    assert report["refusals"][0]["detail"] if code else "of today" in saved["note"]


def test_a_second_run_keeps_a_good_input_and_refresh_or_damage_fetches_again(store):
    store.add()
    assert [store.run()[0], store.run()[0], store.calls, store.run("--refresh")[0], store.calls] == [0, 0, 1, 0, 2]
    [path] = store.out.iterdir()
    good, store.answer = path.read_bytes(), "{"
    assert store.run("--refresh")[0] == 1 and path.read_bytes() == good
    path.write_text("{}")
    assert store.run()[0] == 1


def test_review_saves_the_records_of_this_pull_request_and_writes_nothing_in_the_state(store):
    store.add("review")
    (text := store.tmp / "report.md").write_text("FAIL")
    for pr in ("12", "120", "1"):
        (store.results / f"pr-{pr}-codex_gate.json").write_text(json.dumps({"pr_id": pr, "commit_sha": HEAD, "report_path": str(text)}))
    (store.results.parent / "rounds.ndjson").write_text('{"pr_number": 12}\n{"pr_number": 120}\n')
    before = sorted(store.state.rglob("*"))
    _, _, saved = store.run()
    assert (list(saved["results"]), saved["rounds"]) == (["pr-12-codex_gate.json"], [{"pr_number": 12}])
    assert saved["reports"] == {str(text): "FAIL"} and sorted(store.state.rglob("*")) == before
    for damage in ('{"pr_id": "12", "commit_sha": "other"}', "{"):
        (store.results / "pr-12-codex_gate.json").write_text(damage)
        assert store.run("--refresh")[0] == 1


def test_exit_2_on_no_ledger_an_empty_one_out_inside_the_state_and_a_wrong_sum(store, monkeypatch):
    assert store.run()[0] == 2
    store.ledger.write_text("")
    assert store.run()[0] == 2
    store.add()
    assert store.run("--out", str(store.state / "x"))[0] == 2 and not (store.state / "x").exists()
    monkeypatch.setattr(mri, "collect", lambda *_, report=store.run()[1]: {**report, "saved": 0})
    assert store.run()[0] == 2


@pytest.mark.parametrize("before, kept, code", [
    (OTHER + GOOD + BAD + LINE % ("dlv-a", "unknown", 5), 3, "contract_invalid"), (OTHER, 0, "no_outcome_receipt"), ("", 0, "no_outcome_receipt"),
    (BAD + LATER[:-3] + "\n", 2, "contract_invalid"), (GOOD + BAD.replace("-04", "-04\udcff"), 2, "contract_invalid")])
def test_a_contract_refusal_is_judged_the_same_on_its_saved_lines(store, before, kept, code):
    store.ledger.write_bytes(before := before.encode("utf-8", "surrogateescape"))
    codes = [pr_merge.evaluate_deliverable_acceptance("dlv-a", store.ledger).code]
    store.add("contract_invalid")
    store.ledger.write_bytes(store.ledger.read_bytes() + LATER.encode())  # it turns the verdict of the whole ledger
    [path] = store.run() and store.out.iterdir()
    good, lines = path.read_bytes(), json.loads(path.read_text())["input"]["lines"]
    (again := store.tmp / "again.ndjson").write_text("\n".join(lines))
    codes += [pr_merge.evaluate_deliverable_acceptance("dlv-a", ledger).code for ledger in (again, store.ledger)]
    assert (codes, len(lines)) == ([code, code, "not_contract_invalid"], kept)
    store.ledger.write_bytes(store.ledger.read_bytes()[len(before):])  # rotated: a new fetch would hold less
    assert [store.run(*flags)[0] for flags in ((), ("--refresh",))] == [bool(before)] * 2 and path.read_bytes() == good


@pytest.mark.parametrize("gate, field, value", [
    *((gate, f"input/{field}", None) for gate, fields in FIELDS.items() for field in ("note", *fields)), ("ci", "receipt", {}),
    *((gate, "input", {"note": "payload removed"}) for gate in FIELDS), ("ci", "input/runs/0/headSha", "d" * 40), ("contract_invalid", "input/lines", [])])
def test_a_stripped_input_is_fetched_again_and_stays_when_that_fails(store, monkeypatch, gate, field, value):
    monkeypatch.chdir(store.tmp)
    Path("r.md").write_text("FAIL")
    (record := store.results / "pr-12-codex_gate.json").write_text(json.dumps({"pr_id": "12", "commit_sha": HEAD, "report_path": "r.md"}))
    store.ledger.write_text(BAD)
    store.answer = LIVE if gate == "branch_protection" else [RUN]
    store.add(gate)
    [path] = store.run() and store.out.iterdir()
    good, (*way, last) = path.read_text(), field.split("/")
    part = saved = json.loads(good)
    for key in way:
        part = part[0 if key == "0" else key]
    part.pop(last) if value is None else part.update({last: value})
    for code, answer, text in ((0, store.answer, record.read_text()), (int(gate != "contract_invalid"), "failed", "{")):
        store.answer, _ = answer, record.write_text(text)  # a contract fetch reads the ledger alone; its failure is the rotated one above
        path.write_text(json.dumps(saved))
        result, report, _ = store.run()
        assert (result, report["input_missing"], path.read_text()) == (code, code, json.dumps(saved) if code else good)
