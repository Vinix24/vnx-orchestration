"""Read deny for restricted roots in every codex review start. Folders are invented; ``codex`` is a script."""
from __future__ import annotations

import ast
import functools
import json
import re
import shutil
import subprocess
import sys
import tomllib
import unicodedata
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "scripts" / "lib")]

import codex_review_argv as cra
import codex_wrapper
import gate_runner
import review_read_deny as rrd
from classifier_providers.codex_provider import CodexProvider
from content_boundary_pin import pin_boundary
from gate_recorder import EXECUTION_FAILURE_REASONS
from provider_spawns import codex_spawn

READ_ONLY = ["exec", "--json", "--sandbox", "read-only"]
MODEL = ["--model", "gpt-test"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Client and personal root, checkouts in and out of them, and a ``codex`` that logs its argv."""
    base = tmp_path.resolve()
    for name in ("Clïents/a/sub", "Clïents/plain", "Personal/p", "out/.aws", "bin"):
        (base / name).mkdir(parents=True)
    (base / "link").symlink_to(base / "Personal/p")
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
    monkeypatch.chdir(base / "out")
    pin_boundary(monkeypatch, base / "boundary.json")
    return base


def bound(world, text=None, **changes):
    data = {"version": 1, "client_roots": [str(world / "Clïents")], "personal_roots": [str(world / "Personal")]}
    (world / "boundary.json").write_text(text or json.dumps({**data, **changes}))


def profile_argv(world, cwd="out", scratch=None):
    return ["codex", "exec", "--json", *cra._profile_args(rrd.read_deny(world / cwd), world / cwd, scratch)]


def refuses(call, *args, kind="[^/]+"):  # so no message holds a path
    with pytest.raises(rrd.ReadDenyUnavailable, match=f"^read_deny_unavailable: {kind}$"):
        call(*args)


@pytest.mark.parametrize("cwd, kept", [
    ("out", []), ("wt", ["Clïents/a/.git"]), ("Clïents/a/sub", ["Clïents/a", "Clïents/a/.git"]),
    ("Clïents", None), ("Clïents/plain", None), ("Personal/p", None)])
def test_denied_and_kept_paths(world, cwd, kept):
    bound(world)
    if kept is None:
        for spelling in (cwd, cwd.upper(), unicodedata.normalize("NFD", cwd)):
            refuses(rrd.read_deny, world / spelling)
        return
    deny = rrd.read_deny(world / cwd)
    assert deny.denied == (world / "Clïents", world / "Personal")
    assert [unicodedata.normalize("NFC", str(p)) for p in deny.kept] == [str(world / p) for p in kept]


def test_other_spelling_of_a_root_and_a_root_that_is_the_repository(world):
    for spell in (str.upper, lambda s: unicodedata.normalize("NFD", s)):
        bound(world, client_roots=[str(world / spell("Clïents"))])
        assert len(rrd.read_deny(world / "Clïents/a").kept) == 2
    bound(world, client_roots=[str(world / "Clïents/a")])
    refuses(rrd.read_deny, world / "wt")


def test_the_second_macos_spelling_is_the_same_root(world, monkeypatch):
    import content_class
    monkeypatch.setattr(content_class, "_MACOS", True, raising=False)
    data = "/System/Volumes/Data"
    for root in (f"{world}/Personal", f"{data}{world}/Personal"):
        bound(world, personal_roots=[root])
        deny = rrd.read_deny(world / "out")
        assert {f"{world}/Personal", root} <= set(deny.seat_paths())
        assert all(deny.covers(f"{spelled}{world}/Personal/gone", str(world / "out")) for spelled in ("", data))
        refuses(rrd.read_deny, world / "Personal/p", kind="the checkout is under a personal root")


@pytest.mark.parametrize("text", [
    "{", "[]", '{"version": 2}', '{"version": 1}', "link", {"client_roots": "x"}, {"personal_roots": ["/x", " "]},
    {"client_roots": None}, {"client_roots": ["relative"]}, {"client_roots": ["/a\0b"]}])
def test_unusable_boundary_is_a_refusal(world, text):
    if text == "link":
        (world / "boundary.json").symlink_to(world / "gone")
    else:
        bound(world, **(text if isinstance(text, dict) else {"text": text}))
    refuses(rrd.read_deny, world / "out")
    assert rrd.REASON in EXECUTION_FAILURE_REASONS


def test_nothing_to_deny(world):
    assert rrd.read_deny(world / "out") == rrd.ReadDeny()
    bound(world, client_roots=[], personal_roots=[])
    assert rrd.read_deny(world / "out") == rrd.ReadDeny()
    cra.require_read_deny(["codex", "exec"], world / "out")
    assert not (world / "log").exists()


def test_profile_table_is_exact_and_goes_into_the_check(world):
    denied = {str(world / name): "deny" for name in ("Clïents", 'odd "x" y', "Personal")}
    bound(world, client_roots=list(denied)[:2])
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
    bound(world, **({"client_roots": [str(world / "gone")], "personal_roots": []} if check == "no root" else {}))
    monkeypatch.setenv("FAKE_CHECK", "import time; time.sleep(9)" if check == "sleep" else f"sys.exit({check!r})")
    monkeypatch.setattr(cra, "_CHECK_TIMEOUT", 1 if check == "sleep" else 10)
    (world / "bin/codex").rename(world / ("gone" if check == "missing" else "bin/codex"))
    refuses(cra.require_read_deny, profile_argv(world), world / "out")


@pytest.mark.parametrize("scratch", ["Personal", "Personal/p", "Clïents/plain", "Clïents/a/sub", "PERSONAL/P", "link"])
def test_scratch_in_a_denied_root_starts_nothing(world, scratch):
    bound(world)
    refuses(lambda: cra.require_read_deny(profile_argv(world, "Clïents/a", world / scratch), world / "Clïents/a"),
            kind="the review scratch is in a denied root")
    assert not (world / "log").exists()


@pytest.mark.parametrize("cwd, root, code", [("out", "gone", 42), ("out", "Clïents", 4), ("gone", "gone", 3), ("out", "link", 42)])
def test_check_script_exit_codes(world, cwd, root, code):
    (world / "Personal").chmod(0)  # the target of the link cannot be reached
    done = subprocess.run(["/bin/sh", "-c", cra._CHECK, "check", world / cwd, world / root])
    (world / "Personal").chmod(0o755)
    assert done.returncode == code


def test_no_row_opens_a_denied_root(world):
    bound(world, personal_roots=[str(world / name) for name in ("Personal", "out/.aws")])
    for link, to in ("wt/.aws", "PERSONAL"), ("wt/.agents", "Personal/p"), ("Clïents/a/.codex", "Clïents/plain"), ("bin/.aws", "Personal"):
        (world / link).symlink_to(world / to)
    for cwd, access in ("Clïents/a/sub", "rrrrd"), ("Clïents/a", "rdrrd"), ("wt", "rrddd"), ("out", "rrrdd"):  # read, deny
        rows = cra.review_profile(argv := profile_argv(world, cwd, world / "bin"))
        assert "".join(rows[f"{world}/{p}"][0] for p in (*(f"{cwd}/{n}" for n in cra._READ_ONLY_NAMES), "bin/.aws")) == access
    cra.require_read_deny(argv, world / "out")
    assert f"{world}/out/.aws" in json.loads((world / "log").read_text())  # the check gets that root


def start_all(world, only=None):
    """Start codex through the four callers, or ``only`` that one; the refusal text of each, or None."""
    def wrapper():
        try:
            codex_wrapper.codex_exec("p", model="gpt-test")
        except rrd.ReadDenyUnavailable as exc:
            return str(exc)

    def gate():
        runner = gate_runner.GateRunner(state_dir=world / "s", reports_dir=world / "r", project_root=world / "main")
        result = runner._run_in_review_scratch(
            gate="codex_gate", binary="codex", prompt="p", timeout=20, stall_threshold=20,
            request_payload={"model": "gpt-test", "review_interpreter": {"path": sys.executable, "rule": 3}}, cwd=world / "out")
        assert result.get("spawn_refused") in (None, "subprocess_error", str(result.get("reason_detail")).split(":")[0])
        return result["reason_detail"] if result.get("spawn_refused") else None

    starts = [wrapper, lambda: codex_spawn.spawn_codex("p", "gpt-test", "d-1", "T1").spawn_refused,
              lambda: CodexProvider().classify("p").error, gate]
    return [start() for start in (starts if only is None else [starts[only]])]


def log(world):
    path = world / "log"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.parametrize("roots", [None, []])
def test_nothing_to_deny_starts_the_argv_of_today(world, roots):
    if roots is not None:
        bound(world, client_roots=roots, personal_roots=roots)
    assert start_all(world) == [None] * 4
    *three, gate = log(world)
    closed = ["--disable", "plugins", "--disable", "apps",
              "-c", f'projects={{"{world / "out"}"={{trust_level="untrusted"}}}}']
    assert three == [READ_ONLY + closed + MODEL, READ_ONLY + closed + MODEL, READ_ONLY + closed]
    assert gate[:4] == ["exec", "--json", "--sandbox", "workspace-write"]
    runner = gate_runner.GateRunner.__new__(gate_runner.GateRunner)
    assert runner._build_gate_cmd("codex_gate", "codex", {"model": "gpt-test"}) == [
        "codex", *READ_ONLY, *closed, "-c", cra.UNPROVEN, "-c", 'model="gpt-test"', "-c", 'model_reasoning_effort="medium"']


def test_roots_replace_the_sandbox_flag_in_every_start(world):
    odd = world / 'odd "x" y'
    bound(world, client_roots=[str(world / "Clïents"), str(odd)])
    assert start_all(world) == [None] * 4
    starts = log(world)
    assert [argv[0] for argv in starts] == ["sandbox", "exec"] * 4
    out = str(world / "out")
    for index, argv in enumerate(starts):
        assert "--sandbox" not in argv
        assert 'default_permissions="vnx-review"' in argv
        assert "permissions.vnx-review.network={enabled=false}" in argv
        (raw,) = [a for a in argv if a.startswith(cra.PROFILE_FS_KEY)]
        table = tomllib.loads(raw)["permissions"]["vnx-review"]["filesystem"]
        assert table[":root"] == "read"
        assert {p for p, a in table.items() if a == "deny"} == {
            str(world / "Clïents"), str(odd), str(world / "Personal")}
        writable = [p for p, a in table.items() if a == "write"]
        if index < 6:
            assert writable == []
            continue
        assert writable[0] == out and Path(writable[1]).name.startswith("review-") and len(writable) == 2
        assert all(table[f"{tree}/{name}"] == "read" for tree in writable for name in cra._READ_ONLY_NAMES)


def test_a_refusal_starts_no_review_in_any_caller(world, monkeypatch):
    bound(world, "{")
    assert all(r.startswith("read_deny_unavailable: ") for r in start_all(world))
    assert log(world) == []
    bound(world)
    monkeypatch.setenv("FAKE_CHECK", "sys.exit(4)")
    assert all(r.startswith("read_deny_unavailable: ") for r in start_all(world))
    assert [argv[0] for argv in log(world)] == ["sandbox"] * 4


def test_gate_scratch_in_a_denied_root_is_refused_and_removed(world, monkeypatch):
    bound(world)
    monkeypatch.setattr(gate_runner, "default_scratch_parent", lambda project_id: world / "Personal/scratch")
    assert start_all(world)[3] == "read_deny_unavailable: the review scratch is in a denied root"
    assert len(log(world)) == 6 and list((world / "Personal/scratch").iterdir()) == []  # three starts, none by the gate


def test_policy_record_names_no_root(world):
    bound(world)
    for scratch, mode in ((None, "read-only"), (world / "bin", "workspace-write")):
        cmd = cra.codex_review_argv_prefix(scratch, cwd=world / "out")
        record = codex_spawn._codex_policy_record(cmd, None, "a" * 8, "d-1", "T1")
        assert (record["layer0"]["sandbox"], record["layer0"]["denied_roots"]) == (mode, 2)
        assert "Personal" not in json.dumps(record)


EXEMPT = {
    "scripts/lib/codex_review_argv.py": "the one builder",
    "scripts/lib/adapters/codex_adapter.py": "codex build lane; the door refuses it",
    "scripts/lib/adapters/codex_guard_live_test.py": "operator probe of the hooks in an invented repository",
    "scripts/probe_agent_skill_discovery.sh": "operator probe of skill discovery in an invented repository",
}


def _builds_codex_argv(path: Path) -> bool:
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".sh":
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        return bool(re.search(r'^\s*(?:\S+=\S*\s+)*"?(?:codex|\$\{?CODEX_BIN\}?)"? exec\b|\$\{?CODEX_BIN\}?"? exec\b', code, re.M))
    rows = [[getattr(e, "value", None) for e in n.elts] for n in ast.walk(ast.parse(text))
            if isinstance(n, (ast.List, ast.Tuple))] if "exec" in text else []
    return any("exec" in row and ("codex" in row or "--json" in row) for row in rows)


def test_no_other_place_builds_a_codex_argv():
    files = [p for p in (REPO / "scripts").rglob("*") if p.suffix in (".py", ".sh") and p.is_file()]
    assert {str(p.relative_to(REPO)) for p in files if _builds_codex_argv(p)} == set(EXEMPT)
    users = {p for p in files if "codex_review_argv_prefix(" in p.read_text(errors="replace")}
    assert len(users) == 5 and all("closed_review_argv(" in p.read_text() for p in users)


@pytest.mark.host_sandbox
def test_host_real_codex_sandbox_proves_the_deny(world, monkeypatch):
    monkeypatch.undo()
    if sys.platform != "darwin" or not shutil.which("codex") or subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"]).returncode:
        pytest.skip("host_sandbox: needs codex on a macOS host outside any sandbox")
    pin_boundary(monkeypatch, world / "boundary.json")
    bound(world)
    out, links = world / "Clïents/a", (".aws", ".agents")
    for name, to in zip(links, ("Personal", "Personal/p")):
        (out / name).symlink_to(world / to)
    for cwd, scratch in (("out", None), ("Clïents/a", world / "bin")):
        argv = profile_argv(world, cwd, scratch)
        cra.require_read_deny(argv, world / cwd)  # raises nothing, also with the two link rows

        def listed(target, *opened):  # with the deny of each opened row turned into read
            args = [functools.reduce(lambda a, p: a.replace(f'"{p}"="deny"', f'"{p}"="read"'), opened, a) for a in argv[3:]]
            assert (args == argv[3:]) == (not opened)
            return subprocess.run(["codex", "sandbox", *args, "--", "/bin/ls", f"{target}/"], cwd=world / cwd).returncode == 0

        assert listed(world / "Personal", world / "Personal")  # the deny is what refuses, nothing else
    rows = [out / name for name in links]
    assert [listed(row) for row in rows] == [False, False]
    assert [listed(row, *rows) for row in rows] == [True, True]
