"""A consumer project (no scripts/, a src/ layout) plugs in its own pre_push_command.

The check runs from the fabric path the worker footer renders, inside a real worktree with a real
bare remote; the lane then reads the record. The canary shows masking on every export path.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import re
import shlex
import subprocess
import sys

import pytest

from test_lane_trusted_publication import DID, env, git, remote_sha  # noqa: F401  (real bare remote)
from test_pre_push_check import _record_run, _repo, pps
from dispatch_envelope import _lane_publish
import worker_footer

CANARY = "ghp_" + "a1B2c3D4e5F6" * 3  # harmless: the shape of a token, not a token
COMMAND = f"PYTHONPATH=src {shlex.quote(sys.executable)} -m pytest -q -x -p no:cacheprovider tests"
RECORD = f".vnx/report/{DID}.pre-push.json"


def _commit(wt, files, message):
    for rel, text in files.items():
        (wt / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt / rel).write_text(text, encoding="utf-8")
        git(wt, "add", "-f", rel)
    git(wt, "commit", "-qm", message)
    return git(wt, "rev-parse", "HEAD")


def _footer_check(wt):
    """Run the command exactly as the footer renders it, from the consumer worktree."""
    command = re.search(r"`([^`]*pre_push_check\.py[^`]*)`", worker_footer.render_footer(DID)).group(1)
    clean = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTEST_ADDOPTS")}
    done = subprocess.run(shlex.split(command), cwd=wt, env=clean, capture_output=True, text=True, timeout=300)
    return done, json.loads((wt / RECORD).read_text(encoding="utf-8"))


def _publish(env, receipts):
    data = env["tmp"] / "data"
    report = data / "unified_reports" / f"{DID}.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("## Summary\n", encoding="utf-8")
    ok = dataclasses.make_dataclass("R", ["returncode", "status", "error", "completion_text"])(0, "success", None, "")
    res, state = _lane_publish("committed", DID, env["wt"], env["repo"], f"dispatch/{DID}", env["base"], ok,
                               data, remote_url=str(env["origin"]), skip_pr=True, receipts_file=receipts)
    return res, state, report.read_text(encoding="utf-8")


def test_consumer_red_stops_the_push_masked_everywhere_and_the_fix_publishes(env, monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_ID", "consumer-demo")  # the receipt append needs a tenant
    wt = env["wt"]
    _commit(wt, {
        ".vnx/config.yml": f'pre_push_command: "{COMMAND}"\n',
        "src/consumerpkg/__init__.py": "def answer():\n    return 41\n",
        "tests/test_answer.py": (
            "from consumerpkg import answer\n\n\n"
            "def test_consumer_answer_is_42():\n"
            f"    print('token', 'ghp_' + '{CANARY[4:]}')\n"  # no literal: the lane refuses it
            "    assert answer() == 42\n"
        ),
    }, "consumer work")
    assert not (wt / "scripts").exists()

    done, record = _footer_check(wt)
    assert (done.returncode, record["verdict"]) == (1, "red"), done.stdout + done.stderr
    lines = "\n".join(record["lines"])
    assert "test_consumer_answer_is_42" in lines and "pre-push command exited 1" in lines
    assert "compile" not in done.stdout and "ratchet" not in done.stdout  # only the consumer's command ran

    receipts = env["tmp"] / "receipts.ndjson"
    res, state, report = _publish(env, receipts)
    assert (state, res.status, remote_sha(env)) == (None, "failure", "")
    [receipt] = [json.loads(ln) for ln in receipts.read_text(encoding="utf-8").splitlines()]
    exports = {"record": lines, "report": report, "result": res.error,
               "autopr_reason": receipt["autopr_reason"], "failure_reason": receipt["failure_reason"]}
    for name, text in exports.items():
        assert CANARY not in text, name
        assert "<secret>" in text and "test_consumer_answer_is_42" in text, name
    assert CANARY not in receipts.read_text(encoding="utf-8")

    fixed = _commit(wt, {"src/consumerpkg/__init__.py": "def answer():\n    return 42\n"}, "fix")
    done, record = _footer_check(wt)
    assert (done.returncode, record["verdict"], record["head_sha"]) == (0, "green", fixed), done.stdout + done.stderr
    res, state, report = _publish(env, receipts)
    assert (state, res.status, remote_sha(env)) == ("pushed", "success", fixed)
    assert "pre_push: green" in report


def _consumer(tmp_path, command):
    repo = _repo(tmp_path, with_scripts=False)
    (repo / ".vnx").mkdir()
    (repo / ".vnx" / "config.yml").write_text(f"pre_push_command: {command}\n", encoding="utf-8")
    return repo


@pytest.mark.parametrize("command, expected", [
    ("echo out-line; echo err-line >&2; exit 7", ["out-line", "err-line", "pre-push command exited 7"]),
    (r"printf 'bad-\377-byte\n'; exit 1", ["bad-\ufffd-byte"]),
    ("echo before-hang; sleep 30", ["before-hang", "[RED] pre_push_command: timeout (reason: timeout"]),
    ("kill -9 $$", ["pre-push command exited -9"]),
], ids=["both-streams", "undecodable", "timeout", "killed"])
def test_a_failing_command_is_red_with_its_output(tmp_path, monkeypatch, command, expected):
    monkeypatch.setenv(pps.STEP_TIMEOUT_ENV, "3")
    code, record = _record_run(_consumer(tmp_path, command), tmp_path)
    assert (code, record["verdict"]) == (1, "red")
    # startswith: the "running pre_push_command" line repeats the command's words and must not count
    assert all(any(line.startswith(want) for line in record["lines"]) for want in expected), record["lines"]


def test_long_output_keeps_the_capped_tail(tmp_path):
    command = "i=0; while [ $i -lt 500 ]; do i=$((i+1)); echo line-$i; done; exit 1"
    _, record = _record_run(_consumer(tmp_path, command), tmp_path)
    assert len(record["lines"]) == pps.RECORD_MAX_LINES
    assert "line-500" in record["lines"] and "line-1" not in record["lines"]


def test_a_command_that_prints_the_no_command_notice_is_not_no_command(tmp_path):
    repo = _consumer(tmp_path, f"echo '{pps.NO_COMMAND}'")
    git(repo, "add", "-f", ".vnx/config.yml")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "config")
    code, record = _record_run(repo, tmp_path)
    assert (code, record["verdict"]) == (0, "green")


def test_unreadable_capture_stays_red_and_says_so(capsys):
    class Broken(io.BytesIO):
        def read(self, *args):
            raise OSError("disk gone")

    pps._echo(Broken())
    assert "cannot read the pre_push_command output: disk gone" in capsys.readouterr().out


def test_a_console_that_cannot_encode_the_output_keeps_the_record_text():
    raw = io.BytesIO()
    console = io.TextIOWrapper(raw, encoding="ascii")
    tee = pps._Tee(console)
    tee.write("fail \u2717\n")
    console.flush()
    assert tee.getvalue() == "fail \u2717\n" and raw.getvalue() == b"fail \\u2717\n"


def test_footer_says_to_run_the_check_in_the_background():
    text = worker_footer.render_footer(DID)
    assert "Run it in the background with a timeout of 7200000 ms and wait for its result" in text
