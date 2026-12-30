"""``vnx action classes`` (ADR-118 decision 12): the register alone, as one JSON line."""
import hashlib
import json
import os
import subprocess
import sys

import pytest

from test_action_cli import ROOT, action_cli, build_vorm

import action_classes

DATA = (ROOT / "scripts/lib/action_classes.json").read_bytes()
FILE = json.loads(DATA)
VERSION = FILE.pop("version")
WANTED = {"contract": "vnx-action/1", "ok": True, "register": FILE, "register_version": VERSION,
          "register_sha256": hashlib.sha256(DATA).hexdigest()}


def said(code, out):
    assert out.endswith(b"\n") and out.count(b"\n") == 1, out
    return code, json.loads(out)


@pytest.mark.parametrize("entry", [[f"{ROOT}/bin/vnx"], [sys.executable, "-Pm", "vnx_cli.main"]], ids=["bin", "pip"])
def test_both_entries_answer_from_an_empty_home_and_write_nothing_there(tmp_path, entry):
    home, scratch = tmp_path / "home", tmp_path / "scratch"
    home.mkdir()
    scratch.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(scratch),
           "PYTHONPATH": str(ROOT) if entry[1:] else ""}
    done = subprocess.run([*entry, "action", "classes"], cwd=home, env=env, capture_output=True, timeout=60)
    assert said(done.returncode, done.stdout) == (0, WANTED), done.stderr
    assert list(home.iterdir()) == []
    assert build_vorm(["action", "classes"]) == "vnx action classes"


@pytest.mark.parametrize("data", [b"zqmarker {", None], ids=["no_json", "missing"])
def test_a_register_that_cannot_be_read_is_a_refusal(tmp_path, monkeypatch, capfdbinary, data):
    path = tmp_path / "register"
    if data is not None:
        path.write_bytes(data)
    monkeypatch.setattr(action_classes, "_FILE", path)
    code = action_cli.main(["classes"])
    out, err = capfdbinary.readouterr()
    assert said(code, out) == (action_classes.EXIT_CODES["register_unreadable"], {
        "contract": "vnx-action/1", "ok": False, "code": "register_unreadable",
        "detail": "register_unreadable: file", "field": "file"})
    assert err == b""


@pytest.mark.parametrize("extra", [["--project", "proj-a"], ["--all"], ["--closed"], ["word"]])
def test_classes_takes_no_argument(capfdbinary, extra):
    code = action_cli.main(["classes", *extra])
    assert said(code, capfdbinary.readouterr().out) == (2, {
        "contract": "vnx-action/1", "ok": False, "code": "input_invalid", "detail": "input_invalid"})
