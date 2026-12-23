"""Read deny for restricted roots and project files in the harness and codex review seats. Folders are invented."""
from __future__ import annotations

import subprocess

import pytest

from test_claude_sandbox_wiring import _flag_entries, _seat, seat_home  # noqa: F401  seat_home is a fixture
from test_review_read_deny import bound, cra, log, profile_argv, refuses, rrd, start_all, world  # noqa: F401
import claude_sandbox
from provider_spawns import harness_config_dir

FILES = {"proj-a": ["conf/secret.yaml", "private"], "proj-b": ["other.yaml"]}
MALFORMED = [None, [], "x", {"proj-a": "x"}, {"proj-a": None}, {"proj-a": [1]}, {"": ["x"]}, {"Proj A": ["x"]}, *(
    {"proj-b": ["ok", bad]} for bad in ("", " ", ".", "/abs", "~/x", "a/../b", "a\0b", "\ud800"))]


@pytest.fixture
def seat(world, seat_home, monkeypatch):  # noqa: F811
    monkeypatch.setenv("VNX_PROJECT_ID", "proj-a")
    subprocess.run(["mkdir", world / "out/conf", world / "out/private"], check=True)
    (world / "out/conf/secret.yaml").write_text("x")
    return world


def paths(world, cwd="out", project=None):
    """The denied paths of a harness seat beyond the credential paths, each proven on all three tools."""
    rules = claude_sandbox.seat_deny_rules(world / cwd, project)
    credentials = claude_sandbox._path_rules(("Read", "Grep", "Glob"), claude_sandbox.deny_read_paths())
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


@pytest.mark.parametrize("cwd", ["Clïents/a/sub", "Clïents/a/trees/wt"])
def test_a_checkout_in_a_client_root_stays_readable_and_its_siblings_do_not(seat, cwd):
    subprocess.run(["git", "-C", str(seat / "Clïents/a"), "worktree", "add", "-q", "--detach", "trees/wt"], check=True)
    for name in ("trees/x(1), [y]", "file"):
        (seat / "Clïents/a" / name).write_text("x")
    (seat / "alias").symlink_to(seat / "Clïents")
    (seat / "Clïents/loop").symlink_to(seat / cwd)
    bound(seat, client_roots=[str(seat / "alias")])
    beside = {"loop", "plain"}
    if cwd.endswith("wt"):
        beside |= {"a/.git", "a/sub", "a/file", "a/trees/x?1?? ?y?"}
    assert paths(seat, cwd) == {"Personal", *(f"{root}/{name}" for root in ("Clïents", "alias") for name in beside)}
    (seat / "Clïents").chmod(0o300)  # cannot be listed
    refuses(claude_sandbox.seat_deny_rules, seat / cwd, None)
    (seat / "Clïents").chmod(0o755)


def test_the_files_of_one_project_never_appear_for_another(seat, monkeypatch):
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


def test_without_a_boundary_file_the_rules_are_those_of_today(seat):
    assert paths(seat) == set() and rrd.read_deny(seat / "out") == rrd.ReadDeny()


def test_the_digest_holds_the_two_anchors_and_no_value(seat, monkeypatch):
    digests = []
    for home, files in ("Personal", FILES), ("bin", {}):
        monkeypatch.setenv("HOME", str(seat / home))
        bound(seat, client_roots=[str(seat / home)], review_read_deny=files)
        digests.append(harness_config_dir.boundary_digest())
    assert digests[0] == digests[1]
    assert {"restricted_roots", "project_files"} <= {a["anchor"] for a in claude_sandbox.deny_rule_anchors()}


def test_every_codex_start_denies_the_project_files(seat):
    bound(seat, client_roots=[], personal_roots=[], review_read_deny=FILES)
    assert start_all(seat) == [None] * 4
    denied = {f"{seat}/out/{name}" for name in FILES["proj-a"]}
    for argv in log(seat):
        assert {p for p, access in cra.review_profile(argv).items() if access == "deny"} == denied
        assert argv[0] == "exec" or denied <= set(argv)  # the check gets the file and the folder
    bound(seat, client_roots=[], personal_roots=[], review_read_deny={"proj-a": ["gone"]})
    assert start_all(seat) == [None] * 4 and "--sandbox" in log(seat)[-1]  # absent there: nothing to deny


def test_the_check_fails_on_a_file_that_opens(tmp_path):
    (tmp_path / "file").write_text("x")
    for mode, code in (0o600, 4), (0, 42):
        (tmp_path / "file").chmod(mode)
        assert subprocess.run(["/bin/sh", "-c", cra._CHECK, "check", tmp_path, tmp_path / "file"]).returncode == code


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
