"""Read deny for restricted roots and project files in the harness and codex review seats. Folders are invented."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_claude_sandbox_wiring import _flag_entries, _seat, seat_home  # noqa: F401  seat_home is a fixture
from test_review_read_deny import bound, cra, log, private_rows, profile_argv, refuses, rrd, start_all, world  # noqa: F401
import claude_sandbox
from provider_spawns import harness_config_dir

FILES = {"proj-a": ["conf/secret.yaml", "private"], "proj-b": ["other.yaml"]}
GONE = ["gone", "new/dir/file"]
DATA = "/System/Volumes/Data"
# ``codex sandbox``: the real check, with this mode on each path it gets that has a deny row
CHECK = """import subprocess
args, rows = sys.argv[sys.argv.index("--") + 1:], " ".join(sys.argv)
def mode(to): [os.chmod(p, to) for p in args[5:] if json.dumps(p, ensure_ascii=False) + '="deny"' in rows]
sys.exit([mode({}), subprocess.run(args).returncode, mode(0o700)][1])"""
MALFORMED = [None, [], "x", {"proj-a": "x"}, {"proj-a": None}, {"proj-a": [1]}, {"": ["x"]}, {"Proj A": ["x"]}, *(
    {"proj-b": ["ok", bad]} for bad in ("", " ", ".", "/abs", "~/x", "a/../b", "a\0b", "\ud800"))]


def platform(monkeypatch, name):
    """The platform ``claude_sandbox`` sees, whatever machine runs the test."""
    monkeypatch.setattr(claude_sandbox, "sys", SimpleNamespace(platform=name))


@pytest.fixture
def seat(world, seat_home, monkeypatch):  # noqa: F811
    platform(monkeypatch, "linux")  # one spelling per path; the tests of the second one ask for darwin
    monkeypatch.setenv("VNX_PROJECT_ID", "proj-a")
    subprocess.run(["/bin/sh", "-c", "mkdir conf private && echo x > conf/secret.yaml"], cwd=world / "out", check=True)
    return world


def paths(world, cwd="out", project=None):
    """The denied paths of a harness seat beyond the credential paths, each proven on all three tools."""
    rules = claude_sandbox.seat_deny_rules(world / cwd, project)
    credentials = claude_sandbox._path_rules(("Read", "Grep", "Glob"), claude_sandbox.seat_deny_read_paths())
    credentials += claude_sandbox._path_rules(("Read", "Grep", "Glob"), [str(p) for p in rrd.shared_temp_folder()])
    assert rules[:len(credentials)] == credentials
    found = {rule[len("Read(/"):-1] for rule in rules[len(credentials):] if rule.startswith("Read(") and "/**" not in rule}
    assert set(rules[len(credentials):]) == {f"{t}(/{p}{s})" for p in found for t in ("Read", "Grep", "Glob") for s in ("", "/**")}
    return {path.removeprefix(f"{world}/") for path in found}


def test_roots_and_project_files_on_the_three_tools_and_in_the_argv(seat, monkeypatch):
    (seat / "alias").symlink_to(seat / "Clïents")
    monkeypatch.setenv("HOME", str(seat))
    bound(seat, client_roots=["~/alias/"], review_read_deny=FILES)
    assert paths(seat) == {"alias", "Clïents", "Personal", "out/conf/secret.yaml", "out/private"}
    for lane in ("deepseek", "glm"):
        _, argv = _seat(lane, seat / "out")
        assert set(claude_sandbox.seat_deny_rules(seat / "out", None)) <= set(_flag_entries(argv, "--disallowedTools"))


@pytest.mark.parametrize("boundary", [False, True])
def test_the_shared_temp_folder_is_denied_to_a_seat_and_not_to_a_builder(seat, monkeypatch, boundary):
    shared = [str(seat / name) for name in ("private-tmp/claude-1", "tmp/claude-1")]
    monkeypatch.setattr(rrd, "shared_temp_folder", lambda: tuple(map(Path, shared)))
    if boundary:
        bound(seat)
    wanted = {f"{tool}(/{path}{end})" for path in shared for tool in ("Read", "Grep", "Glob") for end in ("", "/**")}
    assert wanted <= set(claude_sandbox.seat_deny_rules(seat / "out", None))
    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: True)
    monkeypatch.delenv("VNX_DISPATCH_TMP_ROOT", raising=False)
    block = claude_sandbox.build_sandbox(seat / "out", "d-1").settings["sandbox"]["filesystem"]
    assert block["denyRead"] and not set(shared) & set(block["denyRead"])
    monkeypatch.setattr(rrd, "shared_temp_folder", lambda: (seat / "out",))
    refuses(claude_sandbox.seat_deny_rules, seat / "out", None, kind="the checkout is in the shared temp folder")


@pytest.mark.parametrize("state", ["file", "symlink", "absent"])
@pytest.mark.parametrize("override", [False, True])
def test_the_names_list_is_denied_to_a_seat_in_both_spellings_and_not_to_a_builder(seat, monkeypatch, state, override):
    platform(monkeypatch, "darwin")
    names = [Path.home() / ".config/vnx/private-names.txt", *([seat / "lists/own.txt"] if override else [])]
    if override:
        monkeypatch.setenv("VNX_PRIVATE_NAMES_FILE", str(names[1]))
    denied = list(names)
    for path in names if state != "absent" else ():
        path.parent.mkdir(parents=True, exist_ok=True)
        real = path.with_name("real-names.txt") if state == "symlink" else path
        real.write_text("invented\n")
        if state == "symlink":
            path.symlink_to(real)
            denied.append(real)
    wanted = {f"{t}(/{v}{p}{s})" for p in denied for v in ("", DATA) for t in ("Read", "Grep", "Glob") for s in ("", "/**")}
    assert wanted <= set(claude_sandbox.seat_deny_rules(seat / "out", None))
    for lane in ("deepseek", "glm"):
        assert wanted <= set(_flag_entries(_seat(lane, seat / "out")[1], "--disallowedTools"))
    bound(seat)
    rows = cra.review_profile(profile_argv(seat, scratch=seat / "bin"))
    assert {rows.get(str(path)) for path in denied} == {"deny"}
    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: True)
    monkeypatch.delenv("VNX_DISPATCH_TMP_ROOT", raising=False)
    builder = claude_sandbox.build_sandbox(seat / "out", "d-1")
    assert not any(str(path) in text for path in denied for text in (json.dumps(builder.settings), *builder.deny_rules))


def test_the_folder_of_name_lists_and_its_link_targets_are_denied_to_a_seat(seat):
    folder, real = Path.home() / ".config/vnx/private-names.d", seat / "lists/linked.txt"
    folder.mkdir(parents=True), real.parent.mkdir(exist_ok=True), real.write_text("invented\n")
    (folder / "a.txt").symlink_to(real)
    wanted = {f"{t}(/{p}{s})" for p in (folder, real) for t in ("Read", "Grep", "Glob") for s in ("", "/**")}
    assert wanted <= set(claude_sandbox.seat_deny_rules(seat / "out", None))
    for lane in ("deepseek", "glm"):
        assert wanted <= set(_flag_entries(_seat(lane, seat / "out")[1], "--disallowedTools"))


def test_a_checkout_below_a_private_folder_stays_readable_for_a_text_seat(seat):
    data = Path.home() / ".vnx-data"
    subprocess.run(["git", "-C", str(seat / "Clïents/a"), "worktree", "add", "-q", "--detach", str(data / "p/wt")], check=True)
    (data / "p/other").mkdir()
    (data / "ledger").write_text("x")
    rules = claude_sandbox.seat_deny_rules(data / "p/wt", None)
    assert {f"Read(/{data}/{name}/**)" for name in ("ledger", "p/other")} <= set(rules)
    assert not {f"Read(/{path}/**)" for path in (data, data / "p", data / "p/wt")} & set(rules)


@pytest.mark.parametrize("cwd", ["Clïents/a/sub", "Clïents/a/trees/wt"])
def test_a_checkout_in_a_client_root_stays_readable_and_its_siblings_do_not(seat, cwd):
    subprocess.run(["git", "-C", str(seat / "Clïents/a"), "worktree", "add", "-q", "--detach", "trees/wt"], check=True)
    for name in ("trees/x(1), [y]", "file"):
        (seat / "Clïents/a" / name).write_text("x")
    (seat / "alias").symlink_to(seat / "Clïents")
    (seat / "Clïents/loop").symlink_to(seat / cwd)
    bound(seat, client_roots=[str(seat / "alias")])
    beside = {"loop", "plain"} | ({"a/.git", "a/sub", "a/file", "a/trees/x?1?? ?y?"} if cwd.endswith("wt") else set())
    assert paths(seat, cwd) == {"Personal", *(f"{root}/{name}" for root in ("Clïents", "alias") for name in beside)}
    (seat / "Clïents").chmod(0o300)  # cannot be listed
    refuses(claude_sandbox.seat_deny_rules, seat / cwd, None)
    (seat / "Clïents").chmod(0o755)


def test_the_files_of_one_project_never_appear_for_another(seat, monkeypatch):
    assert paths(seat) == set() and rrd.read_deny(seat / "out") == rrd.ReadDeny()  # no boundary file: the rules of today
    bound(seat, client_roots=[], personal_roots=[], review_read_deny=FILES)
    for project, files in {**FILES, None: FILES["proj-a"], "proj": []}.items():
        assert paths(seat, "out", project) == {f"out/{name}" for name in files}
    refuses(rrd.read_deny, seat / "out", "Proj A", kind="the project is unknown")
    monkeypatch.delenv("VNX_PROJECT_ID")
    refuses(rrd.read_deny, seat / "wt", kind="the project is unknown")
    (seat / "wt/.vnx-project-id").write_text("proj-b\n")  # the branch under review names itself: not believed
    (seat / "Clïents/a/.vnx-project-id").write_text("proj-a\n")
    assert paths(seat, "wt") == {"wt/conf/secret.yaml", "wt/private"}
    refuses(rrd.read_deny, seat / "bin", "proj-a", kind="the working directory is no checkout")
    refuses(rrd.read_deny, seat / "out/private", "proj-a", kind="the working directory is in a denied project folder")


@pytest.mark.parametrize("value", MALFORMED)
def test_a_malformed_key_starts_no_seat(seat, value):
    bound(seat, review_read_deny=value)
    for lane in ("deepseek", "glm"):
        result, argv = _seat(lane, seat / "out")
        assert argv is None and result.spawn_refused == "lane_unsandboxed" and rrd.REASON in result.error
    assert all(refusal.startswith(rrd.REASON) for refusal in start_all(seat)) and log(seat) == []


def test_the_digest_holds_the_two_anchors_and_no_value(seat, monkeypatch):
    digests = []
    for home, files in ("Personal", FILES), ("bin", {}):
        monkeypatch.setenv("HOME", str(seat / home))
        bound(seat, client_roots=[str(seat / home)], review_read_deny=files)
        digests.append(harness_config_dir.boundary_digest())
    assert digests[0] == digests[1]
    anchors = claude_sandbox.deny_rule_anchors()
    assert {"restricted_roots", "project_files", "private_names_file"} <= {a["anchor"] for a in anchors}
    names = {"anchor": "home", "rel": ".config/vnx/private-names.txt"}
    assert names in anchors and "except" not in json.dumps(anchors)
    monkeypatch.setattr(harness_config_dir, "deny_rule_anchors", lambda: [a for a in anchors if a != names])
    assert harness_config_dir.boundary_digest() != digests[0]  # a proof taken without the rule no longer counts


def test_every_denied_path_is_denied_in_both_spellings_on_macos_only(seat, monkeypatch):
    bound(seat, client_roots=[], review_read_deny=FILES)
    one = claude_sandbox.seat_deny_rules(seat / "out", None)
    kinds = (Path.home() / ".ssh", seat / "Personal", seat / "out/private")  # credential, restricted root, project file
    plain = {f"{t}(/{p}{s})" for p in kinds for t in ("Read", "Grep", "Glob") for s in ("", "/**")}
    assert plain <= set(one) and not any(DATA in rule for rule in one)
    platform(monkeypatch, "darwin")
    both = claude_sandbox.seat_deny_rules(seat / "out", None)
    assert {rule.replace("(/", f"(/{DATA}", 1) for rule in plain} <= set(both)
    assert set(both) == {*one, *(rule.replace("(/", f"(/{DATA}", 1) for rule in one)} and len(both) == 2 * len(one)
    for lane in ("deepseek", "glm"):
        assert set(both) <= set(_flag_entries(_seat(lane, seat / "out")[1], "--disallowedTools"))


def test_a_root_written_in_the_second_spelling_is_denied_in_the_short_one_too(seat, monkeypatch):
    platform(monkeypatch, "darwin")
    bound(seat, client_roots=[], personal_roots=[f"{DATA}{seat}/Personal"])
    rules = claude_sandbox.seat_deny_rules(seat / "out", None)
    assert {f"{t}(/{p}{seat}/Personal/**)" for p in ("", DATA) for t in ("Read", "Grep", "Glob")} <= set(rules)
    assert not any(rule.count(DATA) > 1 for rule in rules)


@pytest.mark.parametrize("path, spellings", [
    ("/a/b", ["/a/b", f"{DATA}/a/b"]), (f"{DATA}/a", [f"{DATA}/a", "/a"]), (f"{DATA}2/a", [f"{DATA}2/a", f"{DATA}{DATA}2/a"]),
    ("/system/volumes/data/a", ["/system/volumes/data/a", "/a", f"{DATA}/a"]), (DATA, [DATA, "/"]), ("/", ["/", DATA]),
    ("relative", ["relative"])])
def test_the_spellings_of_one_path(monkeypatch, path, spellings):
    platform(monkeypatch, "darwin")
    assert claude_sandbox.path_spellings(path) == spellings
    platform(monkeypatch, "linux")
    assert claude_sandbox.path_spellings(path) == [path]


def test_a_proof_without_the_second_spelling_is_not_a_proof_of_these_rules(seat, monkeypatch):
    before = harness_config_dir.seat_boundary_template()
    digest = harness_config_dir.boundary_digest()
    platform(monkeypatch, "darwin")
    now = harness_config_dir.seat_boundary_template()
    assert harness_config_dir.boundary_digest() != digest
    assert now["deny_rules"]["paths"].pop() == {"anchor": "second_spelling", "rel": ""} and now == before


@pytest.mark.parametrize("names, roots, enforced", [
    (FILES["proj-a"], [], True), (GONE, [], True), (GONE, [], False), (GONE, ["Personal"], True)])
def test_every_codex_start_denies_the_project_files_and_proves_it(seat, monkeypatch, names, roots, enforced):
    bound(seat, client_roots=[], personal_roots=[str(seat / r) for r in roots], review_read_deny={**FILES, "proj-a": names})
    monkeypatch.setenv("HOME", str(seat / "none"))  # no private folder: only the rows of the boundary file can be there
    monkeypatch.setenv("FAKE_CHECK", CHECK.format(0 if enforced else 0o700))
    assert start_all(seat) == [None if enforced else f"{rrd.REASON}: the check did not prove the read deny (exit 4)"] * 4
    denied = {*private_rows(), *(str(seat / r) for r in roots)} | {f"{seat}/out/{name}" for name in names}
    there = {path for path in denied if os.path.exists(path)}
    assert [argv[0] for argv in log(seat)] == (["sandbox", "exec"] if enforced else ["sandbox"]) * 4  # the last has a scratch
    for argv in log(seat):
        canary = {p for p, access in cra.review_profile(argv).items() if access == "deny"} ^ denied
        assert len(canary) == (argv[0] == "sandbox" and not there) and not any(os.path.exists(os.path.dirname(p)) for p in canary)
        assert argv[0] == "exec" or set(argv[argv.index("--") + 6:]) == (there or canary)


def test_a_canary_replaces_no_unreadable_file_and_its_failure_is_a_refusal(seat, monkeypatch):
    bound(seat, client_roots=[], personal_roots=[], review_read_deny={"proj-a": GONE})
    monkeypatch.setattr("tempfile.tempdir", str(seat / "none"))
    monkeypatch.setenv("HOME", str(seat / "none"))
    refuses(cra.require_read_deny, profile_argv(seat), seat / "out", kind="the canary could not be made or removed")
    (seat / "out/gone").touch(0)
    refuses(cra.require_read_deny, profile_argv(seat), seat / "out", kind="no denied root can be used for the check")


def test_a_symlink_in_the_checkout_never_opens_a_denied_place(seat):
    bound(seat, review_read_deny=FILES)
    before, out = paths(seat), seat / "out"
    (out / "conf").rename(out / "real")
    (out / "conf").symlink_to("real")  # on the way to a project file
    (out / ".aws").rmdir()
    (out / ".aws").symlink_to(seat / "Personal/p")  # to a denied root, under a name the profile reads
    (out / ".agents").symlink_to("private")  # to a project folder, under such a name
    assert paths(seat) == before | {"out/real/secret.yaml"}
    rows = cra.review_profile(profile_argv(seat, "out", seat / "bin"))
    for name in ("conf/secret.yaml", "real/secret.yaml", "private", ".aws", ".agents"):
        assert rows[f"{out}/{name}"] == "deny", name
    assert {rows[f"{seat}/{name}"] for name in ("Clïents", "Personal")} == {"deny"} and rows[f"{out}/.codex"] == "read"
    (out / "private").rmdir()
    (out / "private").symlink_to(seat)  # a rule on it would blind the seat for the whole checkout
    refuses(rrd.read_deny, out, kind="the working directory is in a denied project folder")


def test_project_file_names_of_one_project(seat, monkeypatch):
    assert rrd.project_file_names(seat / "out") == ()  # no boundary file
    bound(seat)
    assert rrd.project_file_names(seat / "out") == ()  # no key
    bound(seat, review_read_deny=FILES)
    assert rrd.project_file_names(seat / "out") == ("conf/secret.yaml", "private")
    assert rrd.project_file_names(seat / "out", "proj-b") == ("other.yaml",)
    assert rrd.project_file_names(seat / "out", "proj-c") == ()
    monkeypatch.delenv("VNX_PROJECT_ID")
    refuses(rrd.project_file_names, seat / "out", kind="the project is unknown")


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *map(str, args)], check=True)


@pytest.fixture
def family(seat):
    """A main checkout, two linked worktrees and another repository that has the same names."""
    bound(seat, client_roots=[], personal_roots=[], review_read_deny=FILES)
    for repo in ("main", "other"):
        subprocess.run(["git", "init", "-q", str(seat / repo)], check=True)
        git(seat / repo, "commit", "-q", "--allow-empty", "-m", "x")
    for tree in ("one", "main/trees/two"):
        git(seat / "main", "worktree", "add", "-q", "--detach", seat / tree)
    return seat


def denied(seat, cwd):
    """The project files of the review profile of ``cwd``."""
    rows = cra.review_profile(profile_argv(seat, cwd))
    return {path.removeprefix(f"{seat}/") for path, access in rows.items() if access == "deny" and path not in private_rows()}


def files_below(*trees):
    return {f"{tree}/{name}" for tree in trees for name in FILES["proj-a"]}


@pytest.mark.parametrize("cwd", ["one", "main", "main/trees/two"])
def test_a_name_is_denied_in_the_main_checkout_and_in_every_worktree(family, cwd):
    assert denied(family, cwd) == files_below("main", "one", "main/trees/two")


def test_a_text_seat_gets_the_names_of_the_folder_it_can_reach(family):
    assert paths(family, "one") == files_below("one")
    assert paths(family, "main") == files_below("main", "main/trees/two")


def test_a_gone_worktree_and_a_worktree_through_a_symlink_stay_denied(family):
    (family / "one").rename(family / "moved")
    (family / "one").symlink_to(family / "moved")
    (family / "main/trees/two").rename(family / "away")
    git(family / "main", "worktree", "add", "-q", "--detach", family / "new\nline")
    assert denied(family, "main") == files_below("main", "one", "moved", "main/trees/two", "new\nline")


def test_a_bare_main_repository_has_no_files_of_its_own(family):
    subprocess.run(["git", "clone", "-q", "--bare", str(family / "main"), str(family / "bare.git")], check=True)
    for tree in ("b1", "b2"):
        git(family / "bare.git", "worktree", "add", "-q", "--detach", family / tree)
    assert denied(family, "b1") == files_below("b1", "b2")


def test_a_worktree_below_the_main_checkout_refuses_only_when_a_name_covers_it(family):
    bound(family, client_roots=[], personal_roots=[], review_read_deny={"proj-a": ["trees"]})
    refuses(rrd.read_deny, family / "main/trees/two", kind="the working directory is in a denied project folder")
    assert "main/trees" in denied(family, "one")


def fake_git(family, listing):
    """``git`` on the PATH that runs ``listing`` for ``worktree list`` and logs that call."""
    script = family / "bin/git"
    script.write_text(f'#!{sys.executable}\nimport os, sys, time\n'
                      f'if "worktree" not in sys.argv: os.execv({shutil.which("git", path="/usr/bin:/bin")!r}, sys.argv)\n'
                      f'open({str(family / "asked")!r}, "w").close()\n{listing}\n')
    script.chmod(0o755)


WHOLE = "worktree /a\\0HEAD 1\\0\\0"


@pytest.mark.parametrize("listing, kind", [
    ("sys.exit(1)", "the worktrees cannot be listed"),
    (f"print(end='{WHOLE}'); sys.exit(128)", "the worktrees cannot be listed"),
    ("time.sleep(9)", "the worktrees cannot be listed"),
    *((f"print(end='{out}')", "the worktree listing has an unknown shape") for out in (
        "", "worktree /a\\nHEAD 1\\n\\n", "worktree /a\\0HEAD 1\\0", WHOLE + "worktree /b\\0", "worktree a\\0HEAD 1\\0\\0",
        "worktree \\0HEAD 1\\0\\0", "worktree /a\\0\\0", "HEAD 1\\0\\0", "/a\\0HEAD 1\\0\\0", WHOLE + "\\0\\0"))])
def test_a_listing_that_cannot_be_trusted_starts_no_review(family, monkeypatch, listing, kind):
    fake_git(family, listing)
    monkeypatch.setattr(rrd, "_GIT_TIMEOUT", 3, raising=False)
    monkeypatch.chdir(family / "main")
    assert set(start_all(family, only=0)) == {f"{rrd.REASON}: {kind}"}
    assert (family / "asked").exists() and log(family) == []


@pytest.mark.parametrize("boundary", [None, {}, {"review_read_deny": {"proj-b": ["x"]}}])
def test_without_a_list_of_this_project_git_is_not_asked(family, boundary):
    (family / "boundary.json").unlink()
    if boundary is not None:
        bound(family, client_roots=[], **boundary)
    fake_git(family, "sys.exit(1)")
    argv = cra.codex_review_argv_prefix(cwd=family / "main")
    assert not (family / "asked").exists() and str(family / "one") not in " ".join(argv)


@pytest.mark.parametrize("work_tree", [False, True])
def test_the_git_environment_does_not_choose_the_repository(family, monkeypatch, work_tree):
    monkeypatch.setenv("GIT_DIR", str(family / "other/.git"))
    if work_tree:
        monkeypatch.setenv("GIT_WORK_TREE", str(family / "other"))
    for cwd in ("main", "one"):
        assert denied(family, cwd) == files_below("main", "one", "main/trees/two")


def test_a_project_file_that_links_outside_every_checkout_is_denied_by_its_real_path_too(family):
    name, real = family / "one/conf/secret.yaml", family / "outside/secret.yaml"
    name.parent.mkdir(), real.parent.mkdir(), real.write_text("x")
    name.symlink_to(real)
    assert paths(family, "one") == files_below("one") | {"outside/secret.yaml"}
    assert denied(family, "one") == files_below("main", "one", "main/trees/two") | {"outside/secret.yaml"}
