"""ADR-116 SG-2: ``vnx grant run`` for a read-only measurement. Every file, secret and program outside the list is invented."""
# ruff: noqa: F811  a fixture that is imported and then asked for
import json
import os

import pytest
from test_promote_under_grant import db  # noqa: F401  first: it puts scripts/ on the path; db is a fixture
import grant_cli as gc
import standing_grants as sg
from test_grant_cli import cli  # noqa: F401  a fixture
from test_grant_run import broke, run, uses  # noqa: F401  run is a fixture
from test_standing_grants_claim import END, NOW, PID, ROLE, add, box, propose, sql, use  # noqa: F401  box, use: fixtures
from test_standing_grants_propose import FAKE

MIB, SCRIPTS = 2 ** 20, {  # $1: the file for the process ids; `bad` has no format that can start
    "slow": "#!/bin/sh\necho $$ $$ > \"$1\"\nexec sleep 60\n", "fork": "#!/bin/sh\nsleep 60 &\necho $$ $! > \"$1\"\n",
    "loud": "#!/bin/sh\nyes &\necho $$ $! > \"$1\"\nwait\n", "die": "#!/bin/sh\necho x\nkill -9 $$\n", "bad": "\0\1\2"}


@pytest.fixture
def measure(tmp_path, monkeypatch):
    (tmp_path / "bin").mkdir(), (tmp_path / "root").mkdir(), (tmp_path / "root/plan.md").write_text("plan\n")
    (tmp_path / "root/wrong").write_bytes(FAKE[:30].encode() + b"\xff" + FAKE[30:].encode() + b"\n")
    for name, text in SCRIPTS.items():
        (tmp_path / "bin" / name).write_text(text), (tmp_path / "bin" / name).chmod(0o755)
    monkeypatch.setattr(gc, "PROGRAM_PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    allowed = {**gc.scope.READ_ONLY_PROGRAMS, **dict.fromkeys((*SCRIPTS, "nowhere", "printf", "env", "head"), frozenset({0}))}
    monkeypatch.setattr(gc.scope, "READ_ONLY_PROGRAMS", allowed)
    output = tmp_path / "out/G-1.txt"
    output.parent.mkdir()

    def go(*argv, limit=30):
        output.unlink(missing_ok=True)
        result = gc.run_measurement({"id": "m", "argv": list(argv), "times": 1, "timeout_s": limit}, root=tmp_path / "root", output=output)
        assert result.pop("duration_ms") >= (1000 if result["reason"] == "timeout" else 0)
        assert result.pop("reference") == ("out/G-1.txt" if output.exists() else None)
        return *result.values(), output.read_bytes().decode() if output.exists() else None
    go.base, go.output = tmp_path, output
    return go


@pytest.mark.parametrize("argv, outcome, reason, code, text", [
    (["wc", "-l", "plan.md"], "done", None, 0, "1 plan.md"), (["grep", "--", "zzz", "plan.md"], "done", None, 1, ""),
    (["grep", "--", "x", "gone"], "failed", "nonzero_exit", 2, "grep: gone: No such file or directory"),
    (["die"], "failed", "nonzero_exit", None, "x"), (["grep", "-a", "--", "", "wrong"], "done", None, 0, "<secret>"),
    (["head", "-c", str(MIB), "/dev/zero"], "done", None, 0, MIB),
    (["head", "-c", str(MIB + 1), "/dev/zero"], "failed", "output_too_large", None, None),
    *(([name], "failed", "start_failed", None, None) for name in ("bad", "nowhere", "cat"))])  # cat exists, and is not on the list
def test_what_a_measurement_gives(measure, argv, outcome, reason, code, text):
    *got, stored = measure(*argv)
    assert got == [outcome, reason, code] and (stored if stored is None else len(stored) if text == MIB else stored.strip(" \n")) == text


@pytest.mark.parametrize("name, reason", [("slow", "timeout"), ("fork", "timeout"), ("loud", "output_too_large")])
def test_the_whole_group_is_gone_after_a_limit(measure, name, reason):
    assert measure(name, str(measure.base / "pids"), limit=1 if reason == "timeout" else 30) == ("failed", reason, None, None)
    group, last = map(int, (measure.base / "pids").read_text().split())
    for probe in (lambda: os.killpg(group, 0), lambda: os.kill(last, 0)):
        with pytest.raises(ProcessLookupError):
            probe()


@pytest.mark.parametrize("answer", [broke, lambda text: None, lambda text: "\ud800"])
def test_a_mask_that_fails_leaves_the_fixed_text(measure, monkeypatch, answer):
    monkeypatch.setattr(gc.secret_patterns, "mask", answer)
    assert measure("wc", "plan.md") == ("done", None, 0, "the output could not be masked")


def test_a_file_that_is_not_whole_does_not_stay(measure, monkeypatch):
    monkeypatch.setattr(os, "fsync", broke)
    assert measure("wc", "plan.md") == ("failed", "internal_error", None, None)


def test_the_arguments_and_the_surroundings_of_the_child(measure, monkeypatch):
    odd = [";", "$(id)", "*", "a b", "'", '"', "a\nb", "", "$HOME", "`id`"]
    assert measure("printf", "<%s>", *odd)[-1] == "".join(f"<{one}>" for one in odd)
    (fake := measure.base / "wc").write_text("#!/bin/sh\necho fake\n"), fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{measure.base}:{os.environ['PATH']}"), monkeypatch.setenv("INVENTED", FAKE)
    assert measure("wc", "-l", "plan.md")[-1].split() == ["1", "plan.md"]
    assert sorted(measure("env")[-1].splitlines()) == ["LC_ALL=C", "PATH=/usr/bin:/bin"]
    saved, plan = os.dup(0), os.open(measure.base / "root/plan.md", os.O_RDONLY)
    try:
        os.dup2(plan, 0), os.dup2(plan, 77)  # both can be inherited
        assert measure("wc", "-c")[-1].strip() == "0" and "77" not in measure("ls", "--", "/dev/fd")[-1].split()
    finally:
        os.dup2(saved, 0), [os.close(one) for one in (saved, plan, 77)]


def grant(db, *argv, times=1):
    item = {"id": "m-1", "argv": list(argv), "times": times, "timeout_s": 30}
    sha = propose(db, items=[item], max_uses=times, holder_role=ROLE, expires_at=END).proposal_sha256
    add(db, event="granted", accepted_by=ROLE, answered_at="2026-12-23T12:00:00Z", grant_id=(gid := sg.grant_id_for(PID, sha[:16])),
        point_id=sha[:16], proposal_sha256=sha, recorded_by="T0")
    return gid


def test_the_output_is_masked_in_a_private_file_and_not_printed(run, db):
    (db.root / "docs/notes").write_text(f"one {FAKE}\n")
    gid = grant(db, "grep", "--", "one", "docs/notes")
    got, out, err = run("run", gid, "--item", "m-1")
    (path,), (last,) = (db.state / sg.OUTPUT_DIR).iterdir(), db.ledger.read_text().splitlines()[-1:]
    assert (got, err, path.read_text()) == (0, "", "one <secret>\n") and "m-1#1 done" in out and "one <" not in out
    assert f"exit code: 0, duration: {json.loads(last)['duration_ms']} ms, output: {path}\n" in out
    assert uses(db) == [("done", None, 0, f"{sg.OUTPUT_DIR}/{gid}-1.txt")] and (path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777) == (0o600, 0o700)
    assert not any(FAKE.encode() in one.read_bytes() for one in db.state.rglob("*") if one.is_file()) and FAKE not in out
    assert json.loads(run("run", gid, "--item", "m-1", "--json")[1])["output"] == str(path)


@pytest.mark.parametrize("change, reason, started", [
    (lambda db, gid, folder: folder.symlink_to(db.base / "home"), "internal_error", 0), (lambda db, gid, folder: folder.write_text(""), "internal_error", 0),
    (lambda db, gid, folder: (folder.mkdir(), (folder / f"{gid}-1.txt").symlink_to(db.base / "aim")), "internal_error", 1),
    (lambda db, gid, folder: sg.revoke(db.state, PID, gid, reason="x", revoked_by=None, now=NOW), "revoked_before_start", 0)])
def test_what_is_wrong_between_the_claim_and_the_file(run, db, monkeypatch, change, reason, started):
    gid, calls, claim, real = grant(db, "wc", "docs/plan.md"), [], sg.claim, gc.run_measurement
    monkeypatch.setattr(gc, "run_measurement", lambda *a, **k: (calls.append(a), real(*a, **k))[1])
    monkeypatch.setattr(sg, "claim", lambda *a, **k: (claim(*a, **k), change(db, gid, db.state / sg.OUTPUT_DIR))[0])
    got, out, _ = run("run", gid, "--item", "m-1")
    assert (got, len(calls), uses(db)) == (7, started, [("failed", reason, None, None)]) and "output: none" in out
    assert not (db.base / "aim").exists() and not list((db.base / "home").glob("G-*"))


def test_an_output_folder_of_another_user_is_refused(tmp_path, monkeypatch):
    gc._output_folder(tmp_path), monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(OSError):
        gc._output_folder(tmp_path)


def test_seq_is_required_above_one_time_and_each_runs_once(run, db):
    call, before = ("run", grant(db, "wc", "docs/plan.md", times=3), "--item", "m-1"), db.ledger.read_bytes()
    for more, status, code in (((), 2, "input_invalid"), (("--seq", "4"), 3, "item_not_in_scope"), (("--item", "m-2"), 3, "item_not_in_scope")):
        got, out, err = run(*call, *more)
        assert (got, out, err.split()[0], db.ledger.read_bytes()) == (status, "", code, before)
    assert [run(*call, "--seq", seq)[0] for seq in "213"] == [0, 0, 0] and len(uses(db)) == 3
    after = db.ledger.read_bytes()
    assert run(*call, "--seq", "2")[0] == 0 and db.ledger.read_bytes() == after and len(list((db.state / sg.OUTPUT_DIR).iterdir())) == 3
    sql(db, "UPDATE project_config SET config_value = '0'")
    assert run(*call)[0] == 6  # the switch comes before the question for a number
