"""ADR-124 LF-7, part a: the local origin, its hook, and the one function that moves a protected branch. Real git."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts" / "lib"))
import forge  # noqa: E402
import local_origin as lo  # noqa: E402

REFUSED = "VNX refused to move refs/heads/"
MAIN = "refs/heads/main"


def run(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60)


def git(repo, *args):
    done = run(repo, *args)
    assert done.returncode == 0, (args, done.stderr)
    return done.stdout.strip()


def tip(repo, ref=MAIN):
    return run(repo, "rev-parse", "-q", "--verify", ref).stdout.strip()


def refused(repo, *args, ref="main"):
    """Git fails and the reason is our hook, not a rule of git itself."""
    done = run(repo, *args)
    assert done.returncode != 0 and REFUSED + ref in done.stderr, (args, done.returncode, done.stderr)
    return done.stderr


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for name in [n for n in os.environ if n.startswith("GIT_")] + ["XDG_CONFIG_HOME"]:
        monkeypatch.delenv(name, raising=False)
    folder = tmp_path / "home"
    folder.mkdir()
    (folder / ".gitconfig").write_text("[user]\nname = t\nemail = t@example.invalid\n[commit]\ngpgsign = false\n")
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(folder / ".gitconfig"))
    return folder


def build(root, object_format="sha1"):
    """A guarded origin and checkout: ``main`` on the first commit, ``other`` one further, HEAD on ``side``."""
    bare, work = lo.create(root / "data" / "origin.git", ["main"], object_format=object_format), root / "work"
    git(root, "init", "-q", "-b", "main", f"--object-format={object_format}", str(work))
    git(work, "commit", "-q", "--allow-empty", "-m", "one")
    git(work, "switch", "-q", "-c", "other")
    git(work, "commit", "-q", "--allow-empty", "-m", "two")
    git(work, "switch", "-q", "-c", "side", "main")
    git(work, "remote", "add", "origin", str(bare))
    git(work, "push", "-q", "origin", "other", "side")
    git(bare, "symbolic-ref", "HEAD", "refs/heads/side")  # git itself refuses to delete the branch of HEAD
    one, two = tip(work), tip(work, "refs/heads/other")
    forge.move_protected_branch(bare, "main", one, "0" * len(one))
    lo.guard_checkout(work, ["main"])
    return SimpleNamespace(bare=bare, work=work, one=one, two=two, root=root)


@pytest.fixture
def world(tmp_path):
    return build(tmp_path)


def store(repo, state):
    """Put the refs in files, in packed-refs or in both; the hook is on."""
    if state != "loose":
        git(repo, "pack-refs", "--all", "--prune" if state == "packed" else "--no-prune")
    folder = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    packed = folder / "packed-refs"
    assert (folder / MAIN).exists() == (state != "packed")
    assert (packed.exists() and MAIN in packed.read_text()) == (state != "loose")


@pytest.mark.parametrize("state", ["loose", "packed", "both"])
@pytest.mark.parametrize("place", ["bare", "work"])
def test_every_ordinary_move_is_refused(world, place, state):
    repo, sender = (world.bare, world.work) if place == "bare" else (world.work, world.bare)
    store(repo, state)
    for args in (["update-ref", MAIN, world.two], ["update-ref", "-d", MAIN], ["update-ref", "-d", MAIN, world.one],
                 ["branch", "-D", "main"], ["branch", "-M", "other", "main"], ["branch", "-m", "main", "gone"]):
        refused(repo, *args)
        assert tip(repo) == world.one, args
        git(repo, "update-ref", "refs/heads/other", world.two)  # -M deletes its source before git asks about main
    for spec in ("+other:main", ":main"):
        refused(sender, "push", str(repo), spec)
        assert tip(repo) == world.one, spec
    refused(repo, "update-ref", "refs/heads/MAIN", world.two, ref="MAIN")  # one file with main on a disk that ignores case


@pytest.mark.parametrize("state", ["loose", "packed", "both"])
def test_the_work_in_a_checkout_does_not_move_main(world, state):
    forge.move_protected_branch(world.bare, "main", world.two, world.one)
    store(world.work, state)
    refused(world.work, "fetch", "origin", "main:main")
    git(world.work, "switch", "-q", "main")
    for args in (["commit", "--allow-empty", "-m", "x"], ["merge", "other"], ["reset", "--hard", "other"]):
        refused(world.work, *args)
        assert tip(world.work) == world.one, args


@pytest.mark.parametrize("place", ["bare", "work"])
def test_ordinary_work_goes_on(world, place):
    repo = getattr(world, place)
    for args in (["pack-refs", "--all", "--prune"], ["gc", "-q"]):
        git(repo, "update-ref", "refs/heads/other", world.one)
        git(repo, "update-ref", "refs/heads/other", world.two)
        git(repo, *args)
        assert tip(repo) == world.one and not (lo.common_folder(repo) / "refs/heads/other").exists()


def test_another_branch_and_a_linked_worktree_work(world):
    git(world.work, "commit", "-q", "--allow-empty", "-m", "three")
    git(world.work, "push", "-q", "origin", "side")
    assert tip(world.bare, "refs/heads/side") == tip(world.work, "HEAD")
    git(world.work, "fetch", "-q", "origin")
    assert tip(world.work, "refs/remotes/origin/main") == world.one
    linked = world.root / "linked"
    git(world.work, "worktree", "add", "-q", "-b", "new", str(linked), "main")
    git(linked, "commit", "-q", "--allow-empty", "-m", "four")
    refused(linked, "update-ref", MAIN, world.two)
    assert lo.hooks_in_use(linked).in_use
    lo.unguard_checkout(linked)
    assert not lo.hooks_in_use(world.work).in_use
    lo.guard_checkout(linked, ["main"])  # from the linked worktree the main checkout is guarded too
    refused(world.work, "update-ref", MAIN, world.two)


def test_a_repository_with_sha256(tmp_path):
    world = build(tmp_path, "sha256")
    assert len(world.one) == 64
    git(world.bare, "pack-refs", "--all", "--prune")
    refused(world.work, "push", "origin", "+other:main")
    refused(world.bare, "update-ref", "-d", MAIN)
    forge.move_protected_branch(world.bare, "main", world.two, world.one)
    assert tip(world.bare) == world.two
    with pytest.raises(lo.LocalOriginError, match="object format sha256"):
        lo.create(world.bare, ["main"])


def test_the_one_function_moves_and_the_hook_stays(world):
    forge.move_protected_branch(world.bare, "main", world.two, world.one)
    assert tip(world.bare) == world.two
    refused(world.bare, "update-ref", MAIN, world.one)
    tree = git(world.work, "rev-parse", "HEAD^{tree}")
    absent, zero = "1" * 40, "0" * 40
    git(world.bare, "tag", "-a", "-m", "t", "mark", "other")
    for branch, new, old in (
            ("main", world.one, world.one), ("main", world.one, zero),  # the old value is wrong
            ("main", absent, world.two), ("main", tree, world.two), ("main", tip(world.bare, "refs/tags/mark"), world.two),
            ("main", zero, world.two), ("main", "side", world.two), ("main", world.one[:12], world.two),
            ("main", world.one, ""), ("main", world.one, world.two[:12]), ("main", world.one + "\n", world.two),
            ("../main", world.one, world.two), ("-d", world.one, world.two), ("@{-1}", world.one, world.two),
            ("", world.one, world.two), ("a b", world.one, world.two), ("HEAD", world.one, world.two)):
        with pytest.raises(lo.LocalOriginError):
            forge.move_protected_branch(world.bare, branch, new, old)
        assert tip(world.bare) == world.two, (branch, new, old)
    refused(world.bare, "update-ref", MAIN, world.one)


def test_a_call_from_a_hook_lands_in_the_named_repository(world, monkeypatch):
    monkeypatch.setenv("GIT_DIR", str(world.work / ".git"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.bare")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "nonsense")
    forge.move_protected_branch(world.bare, "main", world.two, world.one)
    for name in ("GIT_DIR", "GIT_CONFIG_COUNT"):
        monkeypatch.delenv(name)
    assert (tip(world.bare), tip(world.work)) == (world.two, world.one)


def test_a_folder_inside_another_repository_is_not_that_repository(world):
    inside = world.work / "inside"
    (inside / "full").mkdir(parents=True)
    for call in (lambda: lo.create(inside, ["main"]), lambda: lo.guard_checkout(inside, ["main"]),
                 lambda: lo.hooks_in_use(inside), lambda: lo.unguard_checkout(inside),
                 lambda: forge.move_protected_branch(inside, "main", world.two, world.one)):
        with pytest.raises(lo.LocalOriginError, match="not itself a repository"):
            call()
    assert tip(world.work) == world.one and lo.hooks_in_use(world.work).in_use


def test_a_setting_that_takes_the_hook_out_of_use_is_named(world, home, monkeypatch):
    elsewhere = world.root / "elsewhere"
    elsewhere.mkdir()
    assert lo.hooks_in_use(world.bare) == lo.hooks_in_use(world.work) == (True, "")
    git(world.work, "config", "--global", "core.hooksPath", str(elsewhere))
    refused(world.work, "push", "origin", "+other:main")
    assert lo.hooks_in_use(world.bare).in_use
    state = lo.hooks_in_use(world.work)
    assert not state.in_use and "global configuration" in state.reason and str(home / ".gitconfig") in state.reason
    git(world.bare, "push", "-q", str(world.work), "+other:main")  # the proof: this push went through
    assert tip(world.work) == world.two
    for change in (lo.guard_checkout, lambda repo, _names: lo.unguard_checkout(repo)):
        with pytest.raises(lo.LocalOriginError, match="other repositories can share"):
            change(world.work, ["main"])
    assert not list(elsewhere.iterdir())
    git(world.work, "config", "--global", "--unset", "core.hooksPath")
    git(world.work, "config", "core.hooksPath", str(elsewhere))
    assert "local configuration" in lo.hooks_in_use(world.work).reason
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(elsewhere))
    assert "the environment" in lo.hooks_in_use(world.bare).reason
    git(world.bare, "update-ref", MAIN, world.two)
    assert tip(world.bare) == world.two


def test_a_system_setting_is_named(world, monkeypatch):
    system = world.root / "system"
    system.write_text(f"[core]\nhooksPath = {world.root}\n")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system))
    assert "system configuration" in lo.hooks_in_use(world.work).reason and lo.hooks_in_use(world.bare).in_use


@pytest.mark.parametrize("damage", ["absent", "blank"])
def test_without_a_list_no_branch_moves(world, damage):
    """A guard that lost its list does not wave things through; fetching and pruning go on."""
    for repo in (world.bare, world.work):
        git(repo, "config", "--unset-all", "vnx.protected")
        if damage == "blank":
            git(repo, "config", "vnx.protected", "")
        for name, other in (("main", "other"), ("other", "main")):
            reason = refused(repo, "update-ref", f"refs/heads/{name}", tip(repo, other), ref=name)
            assert "empty or cannot be read" in reason
        git(repo, "gc", "-q")
    git(world.work, "fetch", "-q", "origin")
    assert tip(world.work, "refs/remotes/origin/other") == world.two


def test_a_list_that_git_cannot_read_stops_every_branch(world):
    """Git ends with an error halfway the list: the names it did print do not count."""
    folder = world.root / "bin"
    folder.mkdir()
    (folder / "git").write_text("#!/bin/sh\n[ \"$1\" = config ] && { echo main; exit 128; }\nexit 1\n")
    (folder / "git").chmod(0o755)
    done = subprocess.run([str(world.bare / "hooks" / lo.HOOK_NAME), "prepared"], input=f"{world.one} {world.two} refs/heads/other\n",
                          capture_output=True, text=True, timeout=60, env={"PATH": f"{folder}:{os.environ['PATH']}"})
    assert done.returncode == 1 and "empty or cannot be read" in done.stderr
    (world.bare / "config").write_text("[vnx\n")
    assert run(world.bare, "update-ref", MAIN, world.two).returncode != 0
    with pytest.raises(lo.LocalOriginError, match="bad config"):
        lo.create(world.bare, ["main"])


@pytest.mark.parametrize("case,code", [("prune", 0), ("locked", 1), ("not packed", 1), ("packed on another tip", 1),
                                       ("another old value", 1)])
def test_the_hook_lets_only_the_prune_of_a_loose_ref_delete(world, case, code):
    """The hook is started as git does: git itself refuses most of these before it asks, so no git command shows them."""
    store(world.bare, "both")
    packed, line = world.bare / "packed-refs", f"{world.one} {MAIN}\n"
    assert line in packed.read_text()
    if case == "locked":
        (world.bare / "packed-refs.lock").touch()
    if case == "not packed":
        packed.write_text(packed.read_text().replace(line, ""))
    if case == "packed on another tip":
        packed.write_text(packed.read_text().replace(line, f"{world.two} {MAIN}\n"))
    old = world.two if case == "another old value" else world.one
    done = subprocess.run([str(world.bare / "hooks" / lo.HOOK_NAME), "prepared"], input=f"{old} {'0' * 40} {MAIN}\n",
                          cwd=world.bare, env={**os.environ, "GIT_DIR": str(world.bare)},
                          capture_output=True, text=True, timeout=60)
    assert (done.returncode, REFUSED + "main" in done.stderr) == (code, code == 1), done.stderr


def test_a_hook_of_somebody_else_stays(world):
    hook = world.work / ".git" / "hooks" / lo.HOOK_NAME
    lo.unguard_checkout(world.work)
    assert not hook.exists() and run(world.work, "config", "--get-all", "vnx.protected").returncode == 1
    lo.unguard_checkout(world.work)  # nothing is there, and that is no error
    git(world.work, "update-ref", MAIN, world.two)
    target = world.root / "theirs"
    target.write_text(lo.HOOK_TEXT)
    for make in (lambda: hook.write_text("#!/bin/sh\nexit 0\n"), lambda: (hook.unlink(), hook.symlink_to(target))):
        make()
        before = hook.read_bytes()
        with pytest.raises(lo.LocalOriginError, match="not ours"):
            lo.guard_checkout(world.work, ["main"])
        lo.unguard_checkout(world.work)
        assert hook.read_bytes() == before and not lo.hooks_in_use(world.work).in_use
        assert run(world.work, "config", "--get-all", "vnx.protected").returncode == 1


def test_a_second_create_changes_nothing_and_repairs(world):
    hook, config = world.bare / "hooks" / lo.HOOK_NAME, world.bare / "config"
    before = (hook.stat().st_mtime_ns, config.read_bytes())
    assert lo.create(world.bare, ["main"]) == world.bare
    assert (hook.stat().st_mtime_ns, config.read_bytes()) == before
    for damage in (hook.unlink, lambda: hook.write_text("#!/bin/sh\n"), lambda: hook.chmod(0o644),
                   lambda: git(world.bare, "config", "core.hooksPath", "/nowhere")):
        damage()
        assert not lo.hooks_in_use(world.bare).in_use
        lo.create(world.bare, ["main"])
        refused(world.bare, "update-ref", MAIN, world.two)
    lo.create(world.bare, ["release"])  # a name is added and none is taken away
    assert git(world.bare, "config", "--get-all", "vnx.protected").split() == ["main", "release"]
    assert [p.name for p in world.bare.parent.iterdir()] == ["origin.git"]


def test_create_leaves_something_else_alone(tmp_path):
    file, full, strange, link = (tmp_path / name for name in ("file", "full", "strange", "link"))
    file.write_text("x")
    full.mkdir()
    (full / "keep").write_text("x")
    git(tmp_path, "init", "-q", "--bare", str(strange))
    link.symlink_to(strange)
    before = (strange / "config").read_bytes()
    for path in (file, full, strange, link):
        with pytest.raises(lo.LocalOriginError):
            lo.create(path, ["main"])
    assert file.read_text() == "x" and [p.name for p in full.iterdir()] == ["keep"]
    assert (strange / "config").read_bytes() == before and not (strange / "hooks" / lo.HOOK_NAME).exists()
    for names in ([], "main", ["a..b"], ["@{-1}"], ["höofd"], ["main\n"]):
        with pytest.raises(lo.LocalOriginError):
            lo.create(tmp_path / "new", names)
    assert not (tmp_path / "new").exists()


AS_PACKAGE = """
import sys
sys.path.insert(0, sys.argv[1])
from scripts.lib import forge
repo, one, two = sys.argv[2:]
class Broken:  # a module that local_origin would need is missing
    def find_spec(self, name, path=None, target=None):
        if name == "local_origin":
            raise ModuleNotFoundError("broken inside", name="inside")
sys.meta_path.insert(0, Broken())
try:
    forge.move_protected_branch(repo, "main", two, one)
except ModuleNotFoundError as exc:
    print(exc.name)
del sys.meta_path[0]
forge.move_protected_branch(repo, "main", two, one)
from scripts.lib.local_origin import LocalOriginError
try:
    forge.move_protected_branch(repo, "main", one, one)
except LocalOriginError:
    print("refused")
"""


def test_a_caller_of_the_package_name_moves_and_is_refused(world):
    """A fresh process: this one has scripts/lib on its path and would hide a failing import."""
    done = subprocess.run([sys.executable, "-I", "-c", AS_PACKAGE, str(REPO), str(world.bare), world.one, world.two],
                          capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout) == (0, "inside\nrefused\n"), done.stderr
    assert tip(world.bare) == world.two


# The files that turn hooks off, how often, and for what. Only forge.py does so to move a protected branch.
HOOKS_OFF = {
    "scripts/lib/forge.py": (1, "move_protected_branch"),
    "scripts/lib/lane_commit.py": (1, "the lane commits for a builder in a repository of its own"),
    "scripts/lib/lane_publication.py": (1, "the lane pushes a branch of a dispatch from a repository of its own"),
    "scripts/lib/lane_reproduction.py": (1, "reads the differences of a builder's worktree"),
    "scripts/lib/publication_guard.py": (1, "pushes a checked branch from the repository of the lane"),
    "scripts/lib/rescue_git.py": (1, "rescues a builder's worktree on its own branch"),
    "scripts/maintenance/export_toolkit_plugin.sh": (3, "exports to another repository"),
    "scripts/probe_lane_guard.sh": (1, "a throwaway repository"),
    "scripts/probes/harness_sandbox_probe.py": (1, "a throwaway repository"),
}
# ``core.hooksPath=<x>``, a pair in an argument list, or a word in a shell command. Git ignores the case of a key.
OFF = re.compile(rb"""hookspath(?:\s*=|["']\s*,|[ \t]+["'/$])""", re.I)


def test_no_second_place_turns_the_hooks_off():
    found = {}
    for path in (p for top in ("scripts", "vnx_cli") for p in (REPO / top).rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts and (hits := OFF.findall(path.read_bytes())):
            found[path.relative_to(REPO).as_posix()] = len(hits)
    # local_origin.py turns the hooks on: two writes, two reads and two texts.
    assert found.pop("scripts/lib/local_origin.py") == 6
    assert found == {name: count for name, (count, _why) in HOOKS_OFF.items()}
    for text in (b"-c core.hookspath=/dev/null", b'("core.hooksPath", "/dev/null")', b"git config core.hooksPath /dev/null"):
        assert OFF.search(text), text
