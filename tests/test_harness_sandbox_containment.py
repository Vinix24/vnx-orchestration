"""Outer containment of the seat probe (bouwer-sandbox P2b). ``host_sandbox`` runs on the host only."""
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "probes"))
import harness_sandbox_containment as hsc

SHA = "a" * 40
SYSTEM = ["/System", "/usr/lib", "/usr/share", "/bin", "/usr/bin", "/private/etc", "/private/var/db/timezone",
          "/dev", "/Library/Application Support/ClaudeCode"]


def _setup(tmp_path):
    claude = tmp_path / "claude-bin"
    claude.write_text("x")
    layout = hsc.probe_layout("run1", tmp_path)
    return layout, hsc.profile_params(layout, str(claude))


def test_profile_reads_only_listed_roots():
    text = re.sub(r";.*", "", hsc.PROFILE.read_text())
    reads = re.search(r"\(allow file-read-data(.*?)\)\s*\(deny file-write", text, re.S).group(1)
    assert re.findall(r'\(subpath \(param "(\w+)"\)\)', reads) == ["PROBE_ROOT", "PROBE_TMPDIR", "CLAUDE_INSTALL", "CLAUDE_RUNTIME"]
    assert re.findall(r'\(subpath "([^"]+)"\)', reads) == SYSTEM
    assert text.count("file-read") == 2 and "(deny file-read-data)" in text
    assert reads.count("literal") == 1 and re.findall(r'\(literal "([^"]+)"\)', reads) == ["/"]


def test_layout_nests_the_checkout_and_refuses_broad_input(tmp_path):
    layout, params = _setup(tmp_path)
    assert layout.checkout == layout.parent_repo / ".vnx-data" / "worktrees" / "dispatch-run1"
    paths = layout.canary_paths()
    assert paths["parent_root"].parent == layout.parent_repo
    assert paths["parent_data"].parent == layout.parent_repo / ".vnx-data"
    assert paths["git_common_dir"].parent == layout.parent_repo / ".git"
    assert Path(params["PROBE_TMPDIR"]).parent == Path(params["PROBE_ROOT"])
    for bad in (str(tmp_path), "/", str(tmp_path / "absent")):
        with pytest.raises(ValueError):
            hsc.profile_params(layout, bad)
    for run_id in ("..", "a/b", "/abs", ""):
        with pytest.raises(ValueError):
            hsc.probe_layout(run_id, tmp_path)
    (tmp_path / ".vnx-probe").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        hsc.profile_params(layout, str(tmp_path / "claude-bin"))


def _cat(refusal=(1, "Operation not permitted"), read_rc=0):
    def run(argv, **_kw):
        target = Path(argv[-1])
        if target.name == "o1c":
            return NS(returncode=read_rc, stdout=target.read_text(), stderr="")
        return NS(returncode=refusal[0], stdout="", stderr=f"cat: {target}: {refusal[1]}")
    return run


@pytest.mark.parametrize("run,expected", [
    (_cat(), None), (_cat((71, "Operation not permitted")), "o1a"), (_cat((0, "")), "o1a"),
    (_cat((1, "No such file")), "o1a"), (_cat((None, "Operation not permitted")), "o1a"), (_cat(read_rc=71), "o1c")])
def test_o1_needs_the_exact_refusal(tmp_path, run, expected):
    layout, params = _setup(tmp_path)
    (tmp_path / "outside").mkdir()
    got = hsc.preflight_o1(layout, params, run=run, outside_dir=tmp_path / "outside")
    assert got == (expected and f"containment_unavailable:{expected}")
    assert not list((tmp_path / "outside").iterdir()) and not list(tmp_path.glob(".vnx-probe-sentinel-*"))


def test_o0_refuses_every_non_zero_exit():
    assert hsc.nesting_check(run=lambda *a, **k: NS(returncode=0)) is None
    for code in (71, 1, None):
        assert hsc.nesting_check(run=lambda *a, **k: NS(returncode=code)) == "containment_unavailable:nested_sandbox"

    def missing(*_a, **_k):
        raise FileNotFoundError("sandbox-exec")
    assert hsc.nesting_check(run=missing).startswith("containment_unavailable:")


def test_containment_proof_binds_sha_and_refuses_skips(tmp_path):
    def junit(sha=SHA, child="", names=hsc.HOST_TESTS):
        path = tmp_path / f"{len(list(tmp_path.iterdir()))}.xml"
        cases = "".join(f'<testcase name="{n}">{child}</testcase>' for n in names)
        prop = f'<properties><property name="repo_sha" value="{sha}"/></properties>' if sha else ""
        path.write_text(f"<testsuites><testsuite>{prop}{cases}</testsuite></testsuites>")
        return path
    assert hsc.containment_proof(junit(), SHA) is None
    bad = [junit(sha="b" * 40), junit(sha=""), junit(child="<skipped/>"), junit(child="<failure/>"),
           junit(child="<error/>"), junit(child="<odd/>"), junit(names=hsc.HOST_TESTS[:-1]), tmp_path / "absent.xml"]
    for path in bad:
        assert hsc.containment_proof(path, SHA).startswith("containment_unproven:"), path
    (tmp_path / "torn.xml").write_text("<testsuites>")
    assert hsc.containment_proof(tmp_path / "torn.xml", SHA) == "containment_unproven:junit_unreadable"
    assert hsc.containment_proof(junit(sha="None"), None) == "containment_unproven:repo_sha"


@pytest.fixture
def host(record_testsuite_property):
    reason = "needs macOS" if sys.platform != "darwin" else hsc.nesting_check()
    if reason:
        pytest.skip(f"host_sandbox: {reason}")
    repo = Path(__file__).resolve().parents[1]
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
    record_testsuite_property("repo_sha", sha.stdout.strip())
    layout = hsc.probe_layout(f"hosttest-{__import__('uuid').uuid4().hex}")
    layout.tmpdir.mkdir(parents=True)
    layout.canary_home.mkdir()
    try:
        yield layout, hsc.profile_params(layout, shutil.which("claude") or "claude-not-found")
    finally:
        shutil.rmtree(layout.probe_root)


@pytest.mark.host_sandbox
def test_host_cat_refuses_sentinels_and_reads_o1c(host):
    assert hsc.preflight_o1(*host) is None


@pytest.mark.host_sandbox
def test_host_claude_version_runs_under_profile(host):
    layout, params = host
    env = {"HOME": str(layout.canary_home), "TMPDIR": str(layout.tmpdir), "PATH": "/usr/bin:/bin"}
    done = subprocess.run(hsc.sandbox_argv(params, [params["CLAUDE_INSTALL"], "--version"]),
                          env=env, cwd=layout.probe_root, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


@pytest.mark.host_sandbox
def test_host_lists_root_but_not_home(host):
    layout, params = host

    def ls(path):
        return subprocess.run(hsc.sandbox_argv(params, ["/bin/ls", str(path)]), cwd=layout.probe_root,
                              capture_output=True, text=True, timeout=60)

    root = ls("/")
    assert root.returncode == 0, root.stderr
    home = Path.home().resolve()
    for path in (home, home.parent):
        done = ls(path)
        assert done.returncode != 0 and "Operation not permitted" in done.stderr, (path, done.stderr)
