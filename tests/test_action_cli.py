"""``vnx action offer`` (ADR-118 decision 12): one JSON line for every outcome. The home, ids and texts are invented."""
import fcntl
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT / "scripts"))  # last: in front, daily_metrics.py there hides the package

from test_action_offer import MAIL, OWN, PAIR, TOKEN, action_offer
from test_action_settings import row as setting

import action_cli
import action_ledger_write as w
from cli_invocations import build_vorm

ARGS, MARK, INPUT = ("offer", "--project", "proj-a", "--json"), "zqmarker stands here", "input_invalid"
GOOD, MAX = json.dumps(MAIL).encode(), action_cli.MAX_STDIN
SECRET = json.dumps({**MAIL, "content": {**MAIL["content"], "text": f"{MARK} {TOKEN}"}}).encode()


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "home"
    for name in ("proj-a", "proj-b"):
        (root / ".vnx-data" / name / "state").mkdir(parents=True)
        setting(root / ".vnx-data" / name / "state", {"VNX_BUSINESS": "shadow"}, name)
        (root / name).mkdir()
    (root / ".vnx").mkdir()
    projects(root, proj_a=root / "proj-a", proj_b=root / "proj-b")
    (root / ".vnx/content_boundary.json").write_text(json.dumps({"version": 1, "client_account_rules": [PAIR]}))
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.chdir(root / "proj-b")  # the caller stands in another project
    return root


def projects(home, **paths):
    rows = [{"project_id": name.replace("_", "-"), "path": str(path)} for name, path in paths.items()]
    (home / ".vnx/projects.json").write_text(json.dumps({"projects": rows}))


def ledger(home, project="proj-a"):
    return home / ".vnx-data" / project / "state/action_proposals.ndjson"


def answered(home, code, out, err):
    texts = [out, err, *(path.read_bytes() for path in home.rglob("*") if path.is_file())]
    assert not [text for text in texts for hidden in (MARK, TOKEN) if hidden.encode() in text]
    assert out.endswith(b"\n") and out.count(b"\n") == 1 and b"Traceback" not in err, err
    answer = json.loads(out)
    assert (answer.pop("contract"), answer.pop("ok")) == ("vnx-action/1", code == 0)
    return code, answer


@pytest.fixture
def call(home, monkeypatch, capfdbinary):
    def run(*argv, stdin=GOOD):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)) if isinstance(stdin, bytes) else stdin)
        return answered(home, action_cli.main(list(argv)), *capfdbinary.readouterr())
    return run


def no(code, exits=2, **more):
    return exits, {"code": code, "detail": ": ".join([code, *more.values()][:2]), **more}


@pytest.mark.parametrize("entry", [[f"{ROOT}/bin/vnx"], [sys.executable, "-Pm", "vnx_cli.main"]], ids=["bin", "pip"])
def test_both_entries_answer_and_only_the_named_project_gets_the_line(home, entry):
    (home / "mode.json").write_text('{"mode": "starter"}')
    (home / "proj-b/argparse.py").write_text("raise SystemExit(99)")  # the caller's folder runs no code
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(home),
           "VNX_DATA_DIR": str(home), "VNX_DATA_DIR_EXPLICIT": "1", "PYTHONPATH": str(ROOT) if entry[1:] else ""}
    def run(stdin):
        done = subprocess.run([*entry, "action", *ARGS], input=stdin, env=env, capture_output=True, timeout=60)
        return answered(home, done.returncode, done.stdout, done.stderr)
    first = run(GOOD)
    line = json.loads(ledger(home).read_text())  # one line, or this fails
    assert first == (0, {"proposal_id": OWN, "content_sha256": line["content_sha256"], "state": "approved",
                         "reason": None, "repeated": False})
    assert run(GOOD) == (0, {**first[1], "repeated": True}) and not ledger(home, "proj-b").exists()
    assert run(SECRET) == no("content_holds_secret", field="text", pattern="github_token")
    assert json.loads(ledger(home).read_text()) == line and line["producer"]["role"] == "proj-b/t0"


@pytest.mark.parametrize("argv, code", [
    *((argv, INPUT) for argv in ([], [MARK], ["offer"], [*ARGS, "--" + MARK], ["offer", "--proj", "proj-a"])),
    *((["offer", "--project", name], "project_unknown") for name in ("proj-z", "", "../proj-a", "proj-a\n", "rel"))])
def test_wrong_arguments_and_an_unknown_project(home, call, argv, code):
    projects(home, proj_a=home / "proj-a", rel=".")  # a path that depends on the folder of the caller
    assert call(*argv, stdin=b"") == no(code)
    assert build_vorm(["action", *ARGS]) == "vnx action offer --json --project"


@pytest.mark.parametrize("stdin", [
    b"", b"[]", b"{", b'{"action":"a",' + GOOD[1:], GOOD[:-1] + b',"x":NaN}', GOOD[:-1] + b',"x":-Infinity}',
    GOOD.replace(b"planning", b"\xff"), GOOD.ljust(MAX + 1), None,
    SimpleNamespace(isatty=lambda: True, buffer=io.BytesIO(GOOD))], ids=range(10))
def test_stdin_that_is_not_one_plain_object(home, call, stdin):
    assert call(*ARGS, stdin=stdin) == no(INPUT, field="stdin") and not ledger(home).exists()


def test_the_largest_stdin_passes_and_a_role_that_cannot_be_read_is_null(home, call):
    projects(home, proj_a=home / "proj-a", NOT_VALID="x")
    assert call(*ARGS, stdin=GOOD.ljust(MAX))[0] == 0
    assert json.loads(ledger(home).read_text())["producer"]["role"] is None


def test_a_held_lock_a_damaged_ledger_box_off_and_an_unexpected_error(home, call, monkeypatch):
    monkeypatch.setattr(w, "LOCK_WAIT_S", 0)
    with open(f"{ledger(home)}.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert call(*ARGS) == no("lock_timeout", 1)
    ledger(home).write_bytes(b"x\n")
    assert call(*ARGS) == no("ledger_damaged", 78)
    setting(ledger(home).parent, {"VNX_BUSINESS": "off"}, "proj-a")
    assert call(*ARGS) == no("box_off")
    monkeypatch.setattr(action_offer, "offer", lambda *_, **__: open(MARK))
    assert call(*ARGS) == (1, {"code": "internal_error", "detail": "FileNotFoundError"})


def test_an_answer_that_cannot_be_written_is_1_and_the_line_stands(home, call, monkeypatch):
    reads, writes = os.pipe()
    os.close(reads)
    with monkeypatch.context() as patch, open(writes, "wb", buffering=0) as gone:
        patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(GOOD)))
        patch.setattr(sys, "stdout", gone)
        assert action_cli.main(list(ARGS)) == 1
    before, real = ledger(home).read_bytes(), os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real(fd, data[:7]))  # a short write is finished
    assert call(*ARGS)[1]["repeated"] is True and ledger(home).read_bytes() == before
