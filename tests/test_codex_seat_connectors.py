"""A codex review starts without MCP servers, apps and plugins. Names are invented; ``codex`` is a script."""
from __future__ import annotations

import json
import shutil
import sys
import tomllib

import pytest
from test_review_read_deny import bound, cra, log, pin_boundary, start_all, world  # noqa: F401  world is a fixture

from gate_recorder import EXECUTION_FAILURE_REASONS

TWO = [{"name": "srv-one", "enabled": True}, {"name": "srv_two", "enabled": True}]
FAKE = """#!{python}
import json, sys, time
args, base = sys.argv[1:], {base!r}
open(base + "/log", "a").write(json.dumps(args) + "\\n")
if args[0] == "sandbox": sys.exit(42)
if args[:3] == ["mcp", "list", "--json"]:
    mode, rows = json.load(open(base + "/listing"))
    if mode == "sleep": time.sleep(9)
    if mode == "raw" or (mode == "raw-proof" and len(open(base + "/log").readlines()) == 2): sys.exit(print(rows))
    for row in rows if mode != "stuck" else []:
        row["enabled"] = row["enabled"] and "mcp_servers.%s.enabled=false" % row["name"] not in args
    print(json.dumps(rows)); sys.exit(3 if mode == "exit" else 0)
"""


@pytest.fixture
def seat(world):  # noqa: F811
    (world / "bin/codex").write_text(FAKE.format(python=sys.executable, base=str(world)))
    (world / 'out/a "b\\ é').mkdir()
    (world / "odd").symlink_to(world / 'out/a "b\\ é')
    listing(world, TWO)
    return world


def listing(seat, rows, mode="ok"):
    (seat / "listing").write_text(json.dumps([mode, rows]))


def refused(seat, only):
    (text,) = start_all(seat, only)
    assert text.startswith("connectors_not_closed: ") and "srv" not in text and str(seat) not in text
    assert {argv[0] for argv in log(seat)} == {"mcp"}  # no review was started


@pytest.mark.parametrize("scratch", [None, "bin"])
@pytest.mark.parametrize("roots", [False, True])
def test_every_form_closes_plugins_apps_project_and_servers(seat, scratch, roots):
    if roots:
        bound(seat)
    here = seat / "odd"  # a link to a path that TOML must escape
    built = cra.codex_review_argv_prefix(scratch and seat / scratch, cwd=here)
    argv = cra.closed_review_argv(built, here)
    assert ("--sandbox" in argv) is not roots
    assert [v for f, v in zip(argv, argv[1:]) if f == "--disable"] == ["plugins", "apps"]
    (projects,) = [a for a in argv if a.startswith("projects=")]
    assert tomllib.loads(projects)["projects"] == {str(p): {"trust_level": "untrusted"} for p in (seat / "out", here.resolve())}
    assert argv[-4:] == ["-c", "mcp_servers.srv-one.enabled=false", "-c", "mcp_servers.srv_two.enabled=false"]
    assert cra.UNPROVEN in built and cra.UNPROVEN not in argv
    with pytest.raises(cra.ConnectorsNotClosed):  # an argv that was not built for a review
        cra.closed_review_argv(argv, here)


@pytest.mark.parametrize("only", range(4))
def test_the_proof_has_the_options_of_the_start(seat, only):
    assert start_all(seat, only) == [None]
    first, proof, run = log(seat)
    options = [p for f, v in zip(run, run[1:]) if f in ("-c", "--disable", "--enable") for p in (f, v)]
    assert (first, proof, run[0]) == (["mcp", "list", "--json", *options[:-4]], first[:3] + options, "exec")
    assert options[-3::2] == [f"mcp_servers.{row['name']}.enabled=false" for row in TWO]


@pytest.mark.parametrize("only", range(4))
def test_a_server_that_stays_enabled_refuses_every_start(seat, only):
    listing(seat, TWO, "stuck")
    refused(seat, only)
    assert len(log(seat)) == 2 and "connectors_not_closed" in EXECUTION_FAILURE_REASONS


@pytest.mark.parametrize("mode, rows", [
    *((mode, raw) for mode in ("raw", "raw-proof") for raw in (
        "", "{", "null", '{"name": "srv", "enabled": false}', '["srv"]', '[{"name": "srv"}]', '[{"enabled": false}]',
        '[{"name": "srv", "enabled": null}]', '[{"name": "srv", "enabled": 0}]', '[{"name": "srv", "enabled": "no"}]')),
    ("exit", []), ("sleep", []), ("raw", '[{"name": "srv", "enabled": true}, {"name": "srv", "enabled": false}]'),
    *(("ok", [{"name": name, "enabled": False}]) for name in ("srv.x", "srv x", 'srv"', "srv\n", "srvé", ""))])
def test_an_unusable_listing_refuses(seat, monkeypatch, mode, rows):
    listing(seat, rows, mode)
    monkeypatch.setattr(cra, "_LIST_TIMEOUT", 1 if mode == "sleep" else 30)
    refused(seat, 0)


def test_a_missing_codex_keeps_the_report_of_each_caller(seat):
    (seat / "bin/codex").unlink()
    for only, text in (1, "codex binary not found: "), (2, "codex CLI not found: "), (3, "[Errno 2]"):
        assert start_all(seat, only)[0].startswith(text)


@pytest.mark.host_sandbox
def test_host_real_codex_lists_no_enabled_server(world, monkeypatch):  # noqa: F811
    monkeypatch.undo()
    if sys.platform != "darwin" or not shutil.which("codex"):
        pytest.skip("host_sandbox: needs codex on a macOS host")
    pin_boundary(monkeypatch, world / "boundary.json")
    home, checkout, server = world / "home", world / "out", '[mcp_servers.%s]\ncommand = "/usr/bin/true"\n'
    for path, text in ((home, server % "mine" + f'[projects."{checkout}"]\ntrust_level = "trusted"\n'),
                       (checkout / ".codex", server % "theirs")):
        path.mkdir()
        (path / "config.toml").write_text(text)
    monkeypatch.setenv("CODEX_HOME", str(home))
    assert cra._mcp_servers(["codex"], checkout, None) == {"mine": True, "theirs": True}
    built = cra.codex_review_argv_prefix(cwd=checkout)
    assert cra._mcp_servers(cra.closed_review_argv(built, checkout), checkout, None) == {"mine": False}
    with pytest.raises(cra.ConnectorsNotClosed):
        cra._mcp_servers(built, checkout, None)  # the real codex refuses the marker
