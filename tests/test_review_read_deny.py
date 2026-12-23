"""Read deny for restricted roots. Folders are invented; ``codex`` is a script."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tomllib
import unicodedata
from pathlib import Path

import pytest

import codex_review_argv as cra
import review_read_deny as rrd
from content_boundary_pin import pin_boundary
from gate_recorder import EXECUTION_FAILURE_REASONS


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Client and personal root, checkouts in and out of them, and a ``codex`` that logs its argv."""
    base = tmp_path.resolve()
    for name in ("Clïents/a/sub", "Clïents/plain", "Personal/p", "out", "bin"):
        (base / name).mkdir(parents=True)
    for repo in ("Clïents/a", "Personal/p", "out"):
        subprocess.run(["git", "init", "-q", str(base / repo)], check=True)
    git = ["git", "-C", str(base / "Clïents/a"), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run([*git, "worktree", "add", "-q", str(base / "wt")], check=True)
    codex = base / "bin/codex"
    codex.write_text(f'#!{sys.executable}\nimport json, os, sys\n'
                     f'open({str(base / "log")!r}, "a").write(json.dumps(sys.argv[1:]) + "\\n")\n'
                     'if sys.argv[1] == "sandbox": exec(os.environ.get("FAKE_CHECK", "sys.exit(42)"))\n')
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", f"{base / 'bin'}:/usr/bin:/bin")
    pin_boundary(monkeypatch, base / "boundary.json")
    return base


def bound(world, text=None, **changes):
    data = {"version": 1, "client_roots": [str(world / "Clïents")], "personal_roots": [str(world / "Personal")]}
    (world / "boundary.json").write_text(text or json.dumps({**data, **changes}))


def profile_argv(world, cwd="out", scratch=None):
    return ["codex", "exec", "--json", *cra._profile_args(rrd.read_deny(world / cwd), world / cwd, scratch)]


@pytest.mark.parametrize("cwd, kept", [
    ("out", []), ("wt", ["Clïents/a/.git"]), ("Clïents/a/sub", ["Clïents/a", "Clïents/a/.git"]),
    ("Clïents", None), ("Clïents/plain", None), ("Personal/p", None)])
def test_denied_and_kept_paths(world, cwd, kept):
    bound(world)
    if kept is None:
        for spelling in (cwd, cwd.upper(), unicodedata.normalize("NFD", cwd)):
            with pytest.raises(rrd.ReadDenyUnavailable) as refused:
                rrd.read_deny(world / spelling)
            assert str(world) not in str(refused.value)
        return
    deny = rrd.read_deny(world / cwd)
    assert deny.denied == (world / "Clïents", world / "Personal")
    assert [unicodedata.normalize("NFC", str(p)) for p in deny.kept] == [str(world / p) for p in kept]


def test_other_spelling_of_a_root_and_a_root_that_is_the_repository(world):
    for spell in (str.upper, lambda s: unicodedata.normalize("NFD", s)):
        bound(world, client_roots=[str(world / spell("Clïents"))])
        assert len(rrd.read_deny(world / "Clïents/a").kept) == 2
    bound(world, client_roots=[str(world / "Clïents/a")])
    with pytest.raises(rrd.ReadDenyUnavailable):
        rrd.read_deny(world / "wt")


@pytest.mark.parametrize("text", [
    "{", "[]", '{"version": 2}', '{"version": 1}', "link", {"client_roots": "x"}, {"personal_roots": ["/x", " "]},
    {"client_roots": None}, {"client_roots": ["relative"]}, {"client_roots": ["/a\0b"]}])
def test_unusable_boundary_is_a_refusal(world, text):
    if text == "link":
        (world / "boundary.json").symlink_to(world / "gone")
    else:
        bound(world, **(text if isinstance(text, dict) else {"text": text}))
    with pytest.raises(rrd.ReadDenyUnavailable, match="^read_deny_unavailable: ") as refused:
        rrd.read_deny(world / "out")
    assert str(world) not in str(refused.value)
    assert rrd.REASON in EXECUTION_FAILURE_REASONS


def test_nothing_to_deny(world):
    assert rrd.read_deny(world / "out") == rrd.ReadDeny()
    bound(world, client_roots=[], personal_roots=[])
    assert rrd.read_deny(world / "out") == rrd.ReadDeny()
    cra.require_read_deny(["codex", "exec"], world / "out")
    assert not (world / "log").exists()


def test_profile_table_is_exact_and_goes_into_the_check(world):
    odd = world / 'odd "x" y'
    bound(world, client_roots=[str(world / "Clïents"), str(odd)])
    denied = {str(world / "Clïents"): "deny", str(odd): "deny", str(world / "Personal"): "deny"}
    writable = {str(world / tree): "write" for tree in ("out", "bin")}
    closed = {f"{tree}/{name}": "read" for tree in writable for name in (".git", ".codex", ".agents", ".aws")}
    for scratch, writes in ((None, {}), (world / "bin", {**writable, **closed})):
        argv = profile_argv(world, scratch=scratch)
        assert argv[4] == 'default_permissions="vnx-review"' and tomllib.loads(argv[6])[
            "permissions"]["vnx-review"]["filesystem"] == {":root": "read", **denied, **writes}
        assert argv[-1] == "permissions.vnx-review.network={enabled=false}" and "--sandbox" not in argv
        cra.require_read_deny(argv, world / "out")
        assert json.loads((world / "log").read_text().splitlines()[-1])[:8] == ["sandbox", *argv[3:], "--"]


@pytest.mark.parametrize("check", [4, 3, 0, "sleep", "missing", "no root"])
def test_unproven_deny_is_a_refusal(world, monkeypatch, check):
    bound(world)
    monkeypatch.setenv("FAKE_CHECK", "import time; time.sleep(9)" if check == "sleep" else f"sys.exit({check!r})")
    monkeypatch.setattr(cra, "_CHECK_TIMEOUT", 1 if check == "sleep" else 10)
    if check == "missing":
        (world / "bin/codex").unlink()
    if check == "no root":
        bound(world, client_roots=[str(world / "gone")], personal_roots=[])
    with pytest.raises(rrd.ReadDenyUnavailable):
        cra.require_read_deny(profile_argv(world), world / "out")


@pytest.mark.parametrize("cwd, root, code", [("out", "gone", 42), ("out", "Clïents", 4), ("gone", "gone", 3)])
def test_check_script_exit_codes(world, cwd, root, code):
    assert subprocess.run(["/bin/sh", "-c", cra._CHECK, "check", world / cwd, world / root]).returncode == code


@pytest.mark.host_sandbox
def test_host_real_codex_sandbox_proves_the_deny(world, monkeypatch):
    monkeypatch.undo()
    if sys.platform != "darwin" or not shutil.which("codex") or subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"]).returncode:
        pytest.skip("host_sandbox: needs codex on a macOS host outside any sandbox")
    pin_boundary(monkeypatch, world / "boundary.json")
    bound(world)
    for cwd, scratch in (("out", None), ("Clïents/a", world / "bin")):
        argv = profile_argv(world, cwd, scratch)
        cra.require_read_deny(argv, world / cwd)
        run = ["codex", "sandbox", *(a.replace('"deny"', '"read"') for a in argv[3:]), "--", "/bin/ls", str(world / "Personal")]
        assert subprocess.run(run, cwd=world / cwd).returncode == 0  # the deny is what refuses, nothing else
