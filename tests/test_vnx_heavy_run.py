"""vnx-heavy-run records a heavy run and never changes its outcome (ADR-062, record-only wrapper)."""
import ast
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "slot_client" / "vnx_heavy_run.py"
SH = ("/bin/sh", "-c")


def argv(*args, script=SCRIPT):
    return [sys.executable, "-IS", str(script), *map(str, args)]


def call(*args, script=SCRIPT, **kw):
    return subprocess.run(argv(*args, script=script), capture_output=True, timeout=30, **kw)


def heavy(log, *command, opts=("--project", "vnx"), **kw):
    return call("gate", *opts, "--log-dir", log, "--", *command, **kw)


def records(log):
    return [json.loads(line) for f in log.glob("runs-*.ndjson") for line in f.read_text().splitlines() if line]


def copy_with(tmp_path, old, new):
    """The same file, first line and mode included, with one constant changed."""
    source, copy = SCRIPT.read_text(), tmp_path / "copy.py"
    assert source.count(old) == 1
    copy.write_text(source.replace(old, new))
    copy.chmod(SCRIPT.stat().st_mode)
    return copy


def with_ps(tmp_path, body):
    """Another ps: the only way to make a sample fail or answer on demand."""
    ps = tmp_path / "ps"
    ps.write_text("#!/bin/sh\n" + body)
    ps.chmod(0o755)
    return copy_with(tmp_path, 'PS = "/bin/ps"', "PS = %r" % str(ps))


def unsampled(tmp_path):
    """No sample within a test: one still running when a short command ends adds a notice."""
    return copy_with(tmp_path, "= 0.25, 5.0,", "= 3600.0, 5.0,")


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_default_log_dir_is_the_darwin_store():
    host_paths = load(SCRIPT.parents[1] / "lib" / "slot" / "host_paths.py")
    assert load(SCRIPT).LOG_DIR == str(host_paths.default_paths("darwin")[0])


@pytest.mark.parametrize("account", ["own", "client"])
def test_known_accounts_are_recorded_as_given(tmp_path, account):
    r = heavy(tmp_path, "true", opts=("--project", "vnx", "--account", account), script=unsampled(tmp_path))
    assert (r.returncode, r.stderr, [rec["account"] for rec in records(tmp_path)]) == (0, b"", [account] * 2)


@pytest.mark.parametrize("code", [0, 1, 75, 78])
def test_exit_code_streams_and_a_single_start(tmp_path, code):
    r = heavy(tmp_path, *SH, f"echo x >> ran; cat; echo err >&2; exit {code}", input=b"in\0put", cwd=tmp_path,
              script=unsampled(tmp_path))
    assert (r.returncode, r.stdout, r.stderr) == (code, b"in\0put", b"err\n")
    assert (tmp_path / "ran").read_text() == "x\n"
    start, end = records(tmp_path)
    assert (end["exit_code"], end["outcome"], end["signal"]) == (code, "failed" if code else "ok", None)
    fields = ast.literal_eval(next(n.value for n in ast.parse(SCRIPT.read_text()).body
                                   if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "FIELDS"))
    assert (tuple(start), tuple(end)) == (fields["start"], fields["end"]) and start["run_id"] == end["run_id"]
    assert None not in (end["duration_s"], end["cpu_s"]) and "mem_peak_mb" in end
    assert next(tmp_path.glob("runs-*")).stat().st_mode & 0o777 == 0o660


@pytest.mark.parametrize("name", ["TERM", "INT", "HUP"])
def test_signal_to_the_wrapper_reaches_the_command(tmp_path, name):
    loop = f"trap 'exit 9' {name}; echo up; while :; do sleep 0.05; done"
    p = subprocess.Popen(argv("gate", "--log-dir", tmp_path, "--", *SH, loop), stdout=subprocess.PIPE)
    assert p.stdout.readline() == b"up\n"
    p.send_signal(getattr(signal, "SIG" + name))
    assert p.wait(10) == 9


def test_command_that_dies_by_a_signal_or_cannot_start(tmp_path):
    commands = (*SH, "kill -TERM $$"), (*SH, "kill -KILL $$"), ("no-such-cmd",), (tmp_path,)
    codes = [heavy(tmp_path, *c).returncode for c in commands]
    assert codes == [-15, -9, 127, 126]
    assert [(r["outcome"], r["signal"], r["exit_code"], r["cpu_s"] is None) for r in records(tmp_path)[1::2]] == [
        ("signal", 15, None, False), ("signal", 9, None, False), ("not_started", None, 127, True), ("not_started", None, 126, True)]


@pytest.mark.parametrize("kind", ["missing", "read-only", "symlink", "fifo"])
def test_unusable_log_gives_one_notice_and_the_same_outcome(tmp_path, kind):
    log, victim = tmp_path / "log", tmp_path / "victim"
    victim.write_text("")
    if kind != "missing":
        log.mkdir()
        target = log / time.strftime("runs-%Y-%m.ndjson", time.gmtime())
        {"read-only": lambda: log.chmod(0o500), "symlink": lambda: target.symlink_to(victim),
         "fifo": lambda: os.mkfifo(target)}[kind]()
    r = heavy(log, *SH, "exit 3", script=unsampled(tmp_path))
    assert r.returncode == 3 and r.stderr.count(b"vnx-heavy-run:") == 1 == r.stderr.count(b"\n")
    assert victim.read_text() == "" and log.exists() == (kind != "missing")


@pytest.mark.parametrize("body,peak,ok", [("exit 1", None, False), ("echo junk", None, False), ("sleep 20", None, False),
                                          ("read p < cmd; echo $p 1 1024; echo 7 $p 2048; echo 8 1 9999", 3.0, True)])
def test_sample_of_the_process_tree(tmp_path, body, peak, ok):
    r = heavy(tmp_path, *SH, "echo $$ > cmd; sleep 0.9; exit 4", script=with_ps(tmp_path, body), cwd=tmp_path)
    end = records(tmp_path)[1]
    assert (r.returncode, end["mem_peak_mb"], end["measure_ok"]) == (4, peak, ok) and end["duration_s"] < 5


def test_parallel_writers_and_a_torn_line_lose_no_line(tmp_path):
    log = tmp_path / time.strftime("runs-%Y-%m.ndjson", time.gmtime())
    log.write_text('{"v":1,"event":"sta')
    args = argv("gate", "--log-dir", tmp_path, "--", "true")
    assert [p.wait(30) for p in [subprocess.Popen(args) for _ in range(10)]] == [0] * 10
    lines = [json.loads(line) for line in log.read_text().splitlines()[1:] if line]
    assert len(lines) == 20 and len({r["run_id"] for r in lines}) == 10


@pytest.mark.parametrize("option,value,field,want", [
    ("project", "sk-" + "live-abcdef", "project", "unknown"), ("project", "../Up", "project", "unknown"),
    ("project", "0a1b2c3d4e5f0a1b2c3d4e5f", "project", "unknown"), ("head", "ghp_Secret123", "head", None),
    ("head", "ABCDEF0123456789", "head", "abcdef012345"), ("account", "else", "account", "unknown"),
    ("wait-reason", "bored", "wait_reason", "unknown"), ("workers", "", "workers", None),
    ("ready-since", "nan", "waited_s", None), ("ready-since", "9999999999", "waited_s", None)])
def test_wrong_metadata_never_stops_the_work(tmp_path, option, value, field, want):
    r = heavy(tmp_path, "true", opts=("--project", "vnx", "--" + option, value), script=unsampled(tmp_path))
    assert r.returncode == 0 and [rec[field] for rec in records(tmp_path)] == [want] * 2
    assert r.stderr.count(b"\n") == (0 if want == "abcdef012345" else 1)
    assert not value or value not in r.stderr.decode() + next(tmp_path.glob("runs-*")).read_text() or "9999" in value


def test_unknown_profile_usage_errors_and_check(tmp_path):
    assert call("party", "--log-dir", tmp_path, "--workers", "--", "true").returncode == 0
    assert {(r["profile"], r["project"], r["workers"]) for r in records(tmp_path)} == {("unknown", "unknown", None)}
    for args in (["gate"], ["gate", "--"], ["gate", "--nope", "1", "--", "touch", tmp_path / "ran"]):
        assert call(*args).returncode == 64
    good, bad = (call("--check", "--log-dir", d, "--", "touch", tmp_path / "ran") for d in (tmp_path, tmp_path / "no"))
    assert (good.returncode, good.stderr, bad.returncode, bad.stderr.count(b"\n")) == (0, b"", 0, 1)
    assert not (tmp_path / "ran").exists() and len(records(tmp_path)) == 2


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="no system python")
def test_installed_form_is_stdlib_only_and_keeps_the_environment(tmp_path):
    names = {a.name for n in ast.walk(ast.parse(SCRIPT.read_text())) if isinstance(n, ast.Import) for a in n.names}
    assert "ImportFrom" not in ast.dump(ast.parse(SCRIPT.read_text())) and names <= set(sys.stdlib_module_names)
    # Running the file itself also shows that /usr/bin/python3 (3.9 on macOS) compiles it.
    env = {"PATH": "/usr/bin:/bin", "SDKROOT": "/no sdk", "CPATH": "/a b", "PYTHONHOME": "/nowhere"}
    r = subprocess.run([str(unsampled(tmp_path)), "gate", "--project", "vnx", "--log-dir", str(tmp_path), "--", "/usr/bin/env"],
                       env=env, capture_output=True, text=True)
    seen = dict(line.split("=", 1) for line in r.stdout.splitlines())
    seen.pop("__CF_USER_TEXT_ENCODING", None)  # macOS adds it to every process that uses CoreFoundation
    assert seen == env and r.stderr == ""
