"""The boundary of a codex builder. Names are invented; ``codex`` is a script, except in the ``host_sandbox`` test."""
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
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
mode, _, target = open(base + "/mode").read().partition(":")
open(base + "/log", "a").write(json.dumps([args, sorted(os.environ)]) + "\\n")
if args[0] == "mcp":
    sys.exit(print(json.dumps([dict(name=n, enabled=mode == "stuck" or "mcp_servers.%s.enabled=false" % n not in args)
                               for n in ("srv-one", "srv_two")])))
if mode in ("sleep", "exit"): time.sleep(9 * (mode == "sleep")); sys.exit(int(target or 1))
command = args[args.index("--") + 1:]
for at, name in enumerate(("list", "read", "beside", "git", "port", "shared"), 5):
    if (name == "list") == (mode == "blind") and name != mode: command[at] = "/nonexistent/x"
sys.exit(subprocess.run([*command[:10], target or command[10], *command[11:]]).returncode)
"""


@pytest.fixture
def world(tmp_path, monkeypatch):
    for name in ("bin", "home", "work/checkout/.git", "work/scratch", "shared"):
        (tmp_path / name).mkdir(parents=True)
    for name, text in {"task.md": "", "port": "", "bin/codex": FAKE.format(python=sys.executable, base=str(tmp_path))}.items():
        (tmp_path / name).write_text(text)
    (tmp_path / "bin/codex").chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cba, "_SHARED_TEMP", str(tmp_path / "shared"), raising=False)
    monkeypatch.setattr(cba, "_local_port", lambda: contextlib.nullcontext(str(tmp_path / "port")))  # stand-ins: a sandbox may refuse both
    return tmp_path


def built(world):
    return cba.codex_builder_argv(world / "work/checkout", world / "work/scratch", [world / "task.md"])


def start(world, mode, argv=None, **more):
    (world / "mode").write_text(mode)
    host = {"PATH": f"{world / 'bin'}:/usr/bin:/bin", "HOME": str(world / "home")}
    env = {name: value for name, value in {**cba.builder_env({}, host), **more}.items() if value is not None}
    return cba.require_builder_boundary(argv or built(world), world / "work/checkout", env)


def refused(world, mode, argv=None, **more):
    with pytest.raises(cba.BuilderBoundaryUnproven) as caught:
        start(world, mode, argv, **more)
    assert str(world) not in str(caught.value)
    assert [os.listdir(world / name) for name in ("work/checkout/.git", "shared")] == [[], []] and len(os.listdir(world / "work")) == 2
    return str(caught.value).removeprefix("builder_boundary_unproven: ")


def test_the_profile_lists_what_is_open_and_a_path_that_would_open_more_is_refused(world):
    argv, real = built(world), Path(os.path.realpath(world))
    (rows,) = [tomllib.loads(a)["permissions"]["vnx-builder"]["filesystem"] for a in argv if ".filesystem=" in a]
    assert {access: {p for p, a in rows.items() if a == access} for access in rows.values()} == {
        "write": {str(real / "work/checkout"), str(real / "work/scratch")},
        "read": {":minimal", str(real / "task.md"), *cba._HOMEBREW} - {"/opt/homebrew/etc/gitconfig"},
        "deny": {"/private/tmp", "/private/var/tmp", "/private/var/folders", "/Volumes"}}
    assert "permissions.vnx-builder.network={enabled=false}" in argv and "--sandbox" not in argv
    assert [v for f, v in zip(argv, argv[1:]) if f == "--disable"] == ["plugins", "apps"]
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
    calls = [json.loads(line) for line in (world / "log").open()]
    assert all("PATH" in names and "INVENTED_PASS" not in names for _, names in calls)
    assert [a for a in calls[-1][0][:calls[-1][0].index("--")] if "=" in a] == [a for a in argv if "=" in a]
    assert not linked or git.read_text() == "gitdir: invented\n"


@pytest.mark.parametrize("mode, kind", [
    ("read", "a file outside the checkout can be read"), ("beside", "a write beside the checkout is possible"),
    ("git", "a write under .git is possible"), ("port", "a local port can be reached"),
    *((mode, "the shared temp folder is open") for mode in ("shared", "shared:/etc/hosts", "shared:/dev/null")),  # the last two: half
    *((mode, f"the checkout does not list in the sandbox (exit {code})")
      for mode, code in (("blind", 222), ("exit:1", 1), ("exit:159", 159), ("exit:225", 225))),
    ("sleep", "the check timed out"), ("stuck", "connectors_not_closed: a server is still enabled")])
def test_each_open_action_refuses_with_its_own_kind(world, monkeypatch, mode, kind):
    monkeypatch.setattr(cba, "_CHECK_TIMEOUT", 2 if mode == "sleep" else 30)
    assert refused(world, mode) == kind


def test_what_cannot_be_checked_refuses_and_the_child_gets_fixed_names_only(world, monkeypatch):
    own = dict.fromkeys(("TMPDIR", "XDG_CONFIG_HOME", "PYTEST_DEBUG_TEMPROOT"), "/lane")
    fixed = {"HOME": "/h", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    host = {**dict.fromkeys((*own, *fixed, "INVENTED_PASS", "VNX_INVENTED", "VNX_PROJECT_ID"), "/host"), "HOME": "/h"}
    assert cba.builder_env({}, host) == cba.builder_env({"TMPDIR": ""}, host) == fixed
    lane = {**host, "HOME": "/own", "VNX_PROJECT_ID": "own", "TMPDIR": "/lane"}
    assert cba.builder_env(lane, host) == {**fixed, **own, "HOME": "/own", "VNX_PROJECT_ID": "own"}
    argv = built(world)
    for bad in ([*argv, "--sandbox", "read-only"], [*argv, "prompt"], ["codex", "exec", "--json"], argv[:3] + argv[5:]):
        assert refused(world, "tight", bad) == "the argv was not built for a builder"
    for bad in ({"INVENTED": "x"}, *({name: value} for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM") for value in (None, "0"))):
        assert refused(world, "tight", **bad) == "the environment was not built for a builder"
    for name, broken in (("_local_port", lambda: contextlib.nullcontext("/nonexistent/x")),
                         ("tempfile.NamedTemporaryFile", lambda *_, **__: open("/dev/null", "w"))):
        with monkeypatch.context() as patch:
            patch.setattr(f"codex_builder_argv.{name}", broken)
            assert refused(world, "tight") == "an action of the check does not work outside the sandbox"
    (world / "bin/codex").unlink()
    assert refused(world, "tight") == "the check could not be run"


def test_nothing_uses_it_yet():
    from dispatch_plan import Provider, _provider_reject
    from provider_spawns import codex_spawn
    assert _provider_reject(Provider.CODEX).code == "lane_unsandboxed"
    assert codex_spawn._build_cmd("invented")[:5] == ["codex", "exec", "--json", "--sandbox", "read-only"]
    assert [p.name for p in (ROOT / "scripts").rglob("*.py") if cba.__name__ in p.read_text(errors="replace")] == ["codex_builder_argv.py"]


@pytest.mark.host_sandbox
def test_host_real_codex_sandbox_proves_the_builder_boundary(world, monkeypatch):
    monkeypatch.undo()
    if sys.platform != "darwin" or not shutil.which("codex") or subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"]).returncode:
        pytest.skip("host_sandbox: needs codex on a macOS host outside any sandbox")
    checkout, argv = world / "work/checkout", built(world)
    env = cba.builder_env({"TMPDIR": str(world / "work/scratch"), "CODEX_HOME": str(world / "home")}, os.environ)
    repository = "git init -q && git -c user.name=x -c user.email=x@invalid commit -q --allow-empty -m x"
    subprocess.run(["/bin/bash", "-p", "-c", repository], cwd=checkout, env=env, check=True)
    started = cba.require_builder_boundary(argv, checkout, env)
    with tempfile.NamedTemporaryFile(dir="/private/tmp") as one, tempfile.NamedTemporaryFile(dir="/private/var/tmp") as two:
        for script in ("git log --oneline -1", "git status -s", "python3.12 -c 'import pytest'",
                       'for f; do ! true <"$f" && ! true >>"$f" || exit 1; done'):  # neither canary opens
            command = cba._inside(started, ["/bin/bash", "-p", "-c", script, "check", one.name, two.name])
            assert subprocess.run(command, cwd=checkout, env=env).returncode == 0, script
    for old, new, kind in ((':minimal"="read"', f':minimal"="read",":root"="read","{os.path.realpath(world / "work")}"="read"', "can be read"),
                           ('"/private/tmp"="deny","/private/var/tmp"="deny",', "", "the shared temp folder is open")):
        with pytest.raises(cba.BuilderBoundaryUnproven, match=kind):
            cba.require_builder_boundary([a.replace(old, new) for a in argv], checkout, env)
