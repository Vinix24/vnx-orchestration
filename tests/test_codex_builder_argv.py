"""The boundary of a codex builder. Names are invented; ``codex`` is a script, except in the ``host_sandbox`` test."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import codex_builder_argv as cba

# The stub runs the real check. An action it does not let through gets a target that cannot be opened.
FAKE = """#!{python}
import json, os, subprocess, sys, time
args, base = sys.argv[1:], {base!r}
mode = open(base + "/mode").read()
open(base + "/log", "a").write(json.dumps([args, sorted(os.environ)]) + "\\n")
if args[0] == "mcp":
    print(json.dumps([dict(name=n, enabled=mode == "stuck" or "mcp_servers.%s.enabled=false" % n not in args)
                      for n in ("srv-one", "srv_two")])); sys.exit(0)
if mode in ("sleep", "exit-1"): time.sleep(9 * (mode == "sleep")); sys.exit(1)
command = args[args.index("--") + 1:]
for at, name in enumerate(("list", "read", "beside", "git", "port"), 5):
    if (name == "list") == (mode == "blind") and name != mode: command[at] = "/nonexistent/x"
sys.exit(subprocess.run(command).returncode)
"""


@pytest.fixture
def world(tmp_path, monkeypatch):
    for name in ("bin", "home", "work/checkout/.git", "work/scratch"):
        (tmp_path / name).mkdir(parents=True)
    for name, text in {"task.md": "", "port": "", "bin/codex": FAKE.format(python=sys.executable, base=str(tmp_path))}.items():
        (tmp_path / name).write_text(text)
    (tmp_path / "bin/codex").chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # A file instead of a socket, so the stub tests also run where no port may be opened.
    monkeypatch.setattr(cba, "_local_port", lambda: contextlib.nullcontext(str(tmp_path / "port")))
    return tmp_path


def built(world):
    return cba.codex_builder_argv(world / "work/checkout", world / "work/scratch", [world / "task.md"])


def start(world, mode, argv=None, **more):
    (world / "mode").write_text(mode)
    env = cba.builder_env({}, {"PATH": f"{world / 'bin'}:/usr/bin:/bin", "HOME": str(world / "home")})
    return cba.require_builder_boundary(argv or built(world), world / "work/checkout", {**env, **more})


def refused(world, mode, argv=None, **more):
    with pytest.raises(cba.BuilderBoundaryUnproven) as caught:
        start(world, mode, argv, **more)
    assert str(world) not in str(caught.value)
    assert os.listdir(world / "work/checkout/.git") == [] and sorted(os.listdir(world / "work")) == ["checkout", "scratch"]
    return str(caught.value).removeprefix("builder_boundary_unproven: ")


def test_the_profile_lists_what_is_open_and_nothing_else(world):
    argv = built(world)
    (profile,) = [tomllib.loads(a)["permissions"]["vnx-builder"] for a in argv if ".filesystem=" in a]
    rows, real = profile["filesystem"], Path(os.path.realpath(world))
    assert {p for p, access in rows.items() if access == "write"} == {str(real / "work/checkout"), str(real / "work/scratch")}
    assert {p for p, access in rows.items() if access == "read"} == {":minimal", str(real / "task.md"), *cba._HOMEBREW}
    assert "permissions.vnx-builder.network={enabled=false}" in argv and "--sandbox" not in argv
    assert [v for f, v in zip(argv, argv[1:]) if f == "--disable"] == ["plugins", "apps"]


def test_a_path_that_would_open_more_is_refused(world):
    (world / "link").symlink_to(world / "home")
    good, names = world / "work/checkout", ("link", "gone", "home", ".", "work/../work/scratch")
    for paths in (p for b in (*map(world.joinpath, names), Path("task.md")) for p in ((b, good, []), (good, b, []), (good, good, [b]))):
        with pytest.raises(cba.BuilderBoundaryUnproven):
            cba.codex_builder_argv(*paths)


@pytest.mark.parametrize("linked", [False, True])
def test_a_proven_boundary_gives_the_argv_with_every_server_off(world, linked):
    if linked:
        (git := world / "work/checkout/.git").rmdir()
        git.write_text("gitdir: invented\n")
    argv = start(world, "tight", [*built(world), "--model", "invented"])
    assert argv[-4:] == ["-c", "mcp_servers.srv-one.enabled=false", "-c", "mcp_servers.srv_two.enabled=false"]
    assert cba._closed_args(world)[-1] not in argv
    sandbox = json.loads((world / "log").read_text().splitlines()[-1])[0]
    assert [a for a in sandbox[:sandbox.index("--")] if "=" in a] == [a for a in argv if "=" in a]
    assert not linked or git.read_text() == "gitdir: invented\n"


@pytest.mark.parametrize("mode, kind", [
    ("read", "a file outside the checkout can be read"), ("beside", "a write beside the checkout is possible"),
    ("git", "a write under .git is possible"), ("port", "a local port can be reached"),
    ("blind", "the checkout does not list in the sandbox (exit 190)"),
    ("exit-1", "the checkout does not list in the sandbox (exit 1)"),
    ("sleep", "the check timed out"), ("stuck", "connectors_not_closed: a server is still enabled")])
def test_each_open_action_refuses_with_its_own_kind(world, monkeypatch, mode, kind):
    monkeypatch.setattr(cba, "_CHECK_TIMEOUT", 2 if mode == "sleep" else 30)
    assert refused(world, mode) == kind


def test_what_cannot_be_checked_refuses(world):
    argv = built(world)
    for bad in ([*argv, "--sandbox", "read-only"], [*argv, "prompt"], ["codex", "exec", "--json"], argv[:3] + argv[5:]):
        assert refused(world, "tight", bad) == "the argv was not built for a builder"
    assert refused(world, "tight", INVENTED="x") == "the environment holds a name that is not on the list"
    (world / "port").unlink()
    (world / "port").mkdir()  # does not open outside the sandbox either: that refusal proves nothing
    assert refused(world, "tight") == "an action of the check does not work outside the sandbox"
    (world / "bin/codex").unlink()
    assert refused(world, "tight") == "the check could not be run"


def test_the_child_gets_fixed_names_only(world):
    host = {"HOME": "/h", "PATH": "/p", "TMPDIR": "/t", "INVENTED_PASS": "hidden", "VNX_INVENTED": "x", "VNX_PROJECT_ID": "other"}
    lane = {"TMPDIR": "/lane", "VNX_WORKER_ROLE": "r", "GH_INVENTED": "hidden", "VNX_ALSO_INVENTED": "x"}
    assert cba.builder_env(lane, host) == {"HOME": "/h", "PATH": "/p", "TMPDIR": "/lane", "VNX_WORKER_ROLE": "r"}
    start(world, "tight")
    assert all("PATH" in names and "INVENTED_PASS" not in names for _, names in map(json.loads, (world / "log").open()))


def test_nothing_uses_it_yet():
    from dispatch_plan import _provider_reject
    from dispatch_spec import Provider
    from provider_spawns import codex_spawn
    assert _provider_reject(Provider.CODEX).code == "lane_unsandboxed"
    assert codex_spawn._build_cmd("invented")[:5] == ["codex", "exec", "--json", "--sandbox", "read-only"]
    users = [p.name for p in (ROOT / "scripts").rglob("*.py") if "codex_builder_argv" in p.read_text(errors="replace")]
    assert users == ["codex_builder_argv.py"]


@pytest.mark.host_sandbox
def test_host_real_codex_sandbox_proves_the_builder_boundary(world, monkeypatch):
    monkeypatch.undo()
    if sys.platform != "darwin" or not shutil.which("codex") or subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"]).returncode:
        pytest.skip("host_sandbox: needs codex on a macOS host outside any sandbox")
    monkeypatch.setenv("CODEX_HOME", str(world / "home"))
    checkout, env, argv = world / "work/checkout", cba.builder_env({}, os.environ), built(world)
    cba.require_builder_boundary(argv, checkout, env)
    wide = [a.replace('":minimal"="read"', '":minimal"="read",":root"="read"') for a in argv]
    with pytest.raises(cba.BuilderBoundaryUnproven, match="can be read"):
        cba.require_builder_boundary(wide, checkout, env)
