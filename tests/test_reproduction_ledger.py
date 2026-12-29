"""The ledger of the reproductions and ``reproduce_finding.py --dispatch-id``, which writes it (ADR-126, RP-2b)."""
import importlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from test_ci_red_on_base import _git
from test_reproduce_finding import NEW, load  # noqa: F401 - a fixture

LIB, DID, PROJECT = Path(__file__).resolve().parents[1] / "scripts" / "lib", "rp2b-1", "rp2b-test"


@pytest.fixture
def store(monkeypatch):
    assert (LIB / "reproduction_ledger.py").is_file(), "the ledger does not exist"
    monkeypatch.syspath_prepend(LIB)
    monkeypatch.setenv("VNX_PROJECT_ID", PROJECT)
    module = importlib.import_module("reproduction_ledger")
    module.state = Path(os.environ["VNX_STATE_DIR"])
    module.line = {"project_id": PROJECT, "dispatch_id": DID, "finding_id": "a\u2028b", "finding_sha256": "f" * 64, "old": "0" * 12,
                   "provider": "claude", "model": "m", "builds": ["dlv-1"]}
    return module


@pytest.fixture
def ask(store, load):  # noqa: F811
    run, stored = load(), store.state / "reproductions" / DID / "test_independent_reproduction.py"
    stored.parent.mkdir(parents=True)
    store.record_asked(store.state, {**store.line, "old": _git(Path.cwd(), "rev-parse", "HEAD~2")})
    return lambda **kw: run(**{"stored": stored, **kw}), run.program


@pytest.mark.parametrize("word,new,counted", [("clean", NEW, "confirmed"), ("clean", None, "red"), ("tainted", NEW, None),
                                              ("unmeasured", NEW, None), ("a new word", None, None), (None, NEW, None)])
def test_a_run_leaves_its_line_after_its_evidence(ask, store, monkeypatch, word, new, counted):
    (run, program), append, seen = ask, store.append_locked, []
    monkeypatch.setattr(program, "independence_of", (lambda _: word) if word else program.independence_of)
    monkeypatch.setattr(store, "append_locked", lambda path, line, **kw: (
        seen.extend(sorted(p.name for p in (store.state / line["evidence"]).iterdir())), append(path, line, **kw))[1])
    code, printed = run(new=new)
    _, line = store.read_lines(store.state)
    reason = None if counted else word if word == "tainted" else "unmeasured"
    assert (code, printed, set(line)) == (0, line, {"kind", "ts", *store.line, *store.RESULT})
    assert (line["verdict"], line["old_side"])[:: 1 if new else -1] == (counted or "unusable", None)
    assert [line["reason"], line["independence"], *(r["outcome"] for r in line["runs"])] == [
        reason, reason or "clean", "red", "red", *(["green", "green"] if new else [])]
    assert seen == sorted(f"{r['run']}{end}" for r in line["runs"] for end in (".json", ".xml"))
    assert line["evidence"].endswith(f"-{line['new'][:12]}" if new else "-old-side") and len(line["old"]) == 40


@pytest.mark.parametrize("code,options", [
    ("not_asked", {"did": "../rp2b-1"}), ("not_asked", {"did": "rp2b-11"}), ("ledger_unreadable", {}), ("test_file_unusable", {}),
    ("test_file_changed", {"body": "assert 0"})])
def test_a_refusal_runs_nothing_and_adds_no_line(ask, store, monkeypatch, tmp_path, code, options):
    if code == "test_file_changed":
        assert ask[0]()[0] == ask[0]()[0] == 0  # the same file again is a normal case: two lines
    elif code == "ledger_unreadable":
        store.append_locked(store.state / store.LEDGER, [])
    elif code == "test_file_unusable":
        (store.state / store.STORE / DID / "test_independent_reproduction.py").symlink_to(tmp_path / "real.py")
    before = (store.state / store.LEDGER).read_bytes()
    monkeypatch.setattr(ask[1].rob, "run_side", lambda *_: pytest.fail("a test ran"))
    pytest.raises(SystemExit, ask[1].main, ["--dispatch-id", DID, "--old", "HEAD", "--json"])
    assert ask[0](**options) == (2, {"refused": code}) and (store.state / store.LEDGER).read_bytes() == before


@pytest.mark.parametrize("name,code", [("append_locked", "ledger_write_failed"), ("atomic_write_text", "evidence_not_stored")])
def test_without_a_line_on_disk_there_is_no_verdict(ask, store, monkeypatch, name, code):
    monkeypatch.setattr(store, name, lambda *_, **__: (_ for _ in ()).throw(OSError("full")))
    assert ask[0]() == (2, {"refused": code}) and len(store.read_lines(store.state)) == 1


def test_a_junit_file_that_is_a_link_is_refused(ask, store, tmp_path):
    (tmp_path / "private.xml").write_text("PRIVATE")
    link = f"import atexit; p = os.path.dirname(os.environ['TMPDIR']) + '/result.xml'; atexit.register(lambda: (os.unlink(p), os.symlink({str(tmp_path / 'private.xml')!r}, p)))"
    ask[0](body=f"{link}; assert pkg.VALUE == 2")
    _, line = store.read_lines(store.state)
    kept = [p.read_text() for p in (store.state / line["evidence"]).iterdir()]
    assert line["verdict"] == "unusable" and {r["outcome"] for r in line["runs"]} == {"evidence_refused"}
    assert len(kept) == 4 and not any("PRIVATE" in text for text in kept)


def test_one_request_per_dispatch_and_none_that_is_refused(store):
    for wrong in ({"model": " "}, {"builds": []}, {"extra": "x"}, {"dispatch_id": "../x"}):
        pytest.raises(store.Refused, store.record_asked, store.state, {**store.line, **wrong})
    pytest.raises(store.Refused, store.record_asked, store.state, store.line, lambda lines: f"limit {len(lines)}").match("limit 0")
    assert store.read_lines(store.state) == []
    gate = Barrier(2)
    def one(_):
        gate.wait()
        try:
            return store.record_asked(store.state, store.line)
        except store.Refused as exc:
            return exc.args[0]
    with ThreadPoolExecutor(2) as pool:
        assert "already_asked" in (both := list(pool.map(one, range(2))))
    line, = store.read_lines(store.state)
    assert line in both and store.asked_for(store.state, PROJECT, DID) == line and line["finding_id"] == "a\u2028b"
    assert store.asked_for(store.state, "other", DID) is None is store.asked_for(store.state, PROJECT, "rp2b-11")


@pytest.mark.parametrize("tail", [b'{"kind": "asked"}', b"[]\n", b"\n", b"\xff\n"])
def test_a_line_is_cut_at_a_newline_only_and_never_skipped(store, tail):
    store.state.mkdir(parents=True, exist_ok=True)
    whole = json.dumps(store.line, ensure_ascii=False).encode() + b"\n"  # the U+2028 itself, not its escape
    (store.state / store.LEDGER).write_bytes(whole)
    assert store.read_lines(store.state) == [store.line]
    (store.state / store.LEDGER).write_bytes(whole + tail)
    pytest.raises(store.LedgerUnreadable, store.record_asked, store.state, store.line)
