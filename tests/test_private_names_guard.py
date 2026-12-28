"""PN-3: the private-name guard reads names from a list outside the repo, never prints one. Names are invented."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCANNER = REPO / "scripts/ci/private_names.py"
NAMES = ["# comment", "", "Zorblax", "blue heron", "Quentaro"]  # Zorblax is #3, the phrase #4


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                   check=True, capture_output=True)


def _run(repo, *args, env=None, stdin="", names=NAMES):
    lst = repo.parent / "names.txt"
    if names is not None:
        lst.write_text("\n".join(names) + "\n", encoding="utf-8")
    full = {k: v for k, v in os.environ.items() if k not in ("CI", "VNX_PRIVATE_NAMES_FORK_PR")}
    full.update({"VNX_PRIVATE_NAMES_FILE": str(lst), **(env or {})})
    return subprocess.run([sys.executable, str(SCANNER), "--root", str(repo), *args], input=stdin,
                          capture_output=True, text=True, env=full)


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "repo")
    return tmp_path / "repo"


def _commit(repo, files):
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "c")


def _leaks(result):
    text = (result.stdout + result.stderr).lower()
    return [n for n in ("zorblax", "blue heron", "quentaro", "secret line") if n in text]


def test_planted_name_is_found_without_the_name_or_the_line(repo):
    _commit(repo, {"a.py": "ok\nsecret line ZORBLAX here\n", "b.txt": "Blue\n  HERON flies\n"})
    r = _run(repo)
    assert r.returncode == 1
    assert r.stdout.splitlines() == ["a.py:2: private name #3", "b.txt:1: private name #4"]
    assert _leaks(r) == []


def test_a_name_inside_a_longer_word_does_not_match_but_separators_do(repo):
    _commit(repo, {"a.py": "zorblaxian prezorblax quentaro2\n~/x/website_quentaro\nclaude-zorblax\n"})
    assert _run(repo).stdout.splitlines() == ["a.py:2: private name #5", "a.py:3: private name #3"]


def test_a_name_is_refused_bare_in_other_capitals_and_after_a_dot_claude_prefix(repo):
    _commit(repo, {"a.py": "zorblax\nzOrBlAx\nP = '~/.claude-zorblax'\n"})
    r = _run(repo)
    assert r.returncode == 1 and _leaks(r) == []
    assert r.stdout.splitlines() == [f"a.py:{line}: private name #3" for line in (1, 2, 3)]


def test_stdin_is_scanned_and_text_only_skips_the_tree(repo):
    _commit(repo, {"a.py": "zorblax\n"})
    r = _run(repo, "--text-only", "--stdin", stdin="title\nbody with Quentaro\n")
    assert (r.returncode, r.stdout) == (1, "<stdin>:2: private name #5\n")


def test_missing_list_warns_locally_and_fails_in_ci(repo):
    local = _run(repo, names=None)
    assert local.returncode == 0 and "warning" in local.stderr
    ci = _run(repo, env={"CI": "true"}, names=None)
    assert ci.returncode == 1 and "private names list missing" in ci.stderr
    empty = _run(repo, env={"CI": "true"}, names=["# only a comment"])
    assert empty.returncode == 1
    r = _run(repo, env={"CI": "true", "VNX_PRIVATE_NAMES_FORK_PR": "true"}, names=None)
    assert r.returncode == 0 and r.stdout.startswith("::notice::")


@pytest.mark.parametrize("failure, code", [(PermissionError, 2), (FileNotFoundError, 0)])
def test_a_list_that_may_not_be_read_is_an_error_and_not_a_missing_list(monkeypatch, capsys, failure, code):
    spec = importlib.util.spec_from_file_location("private_names_under_test", SCANNER)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)

    def read_text(self, **kwargs):
        raise failure("denied")
    monkeypatch.delenv("CI", raising=False)
    with monkeypatch.context() as patched:
        patched.setattr(Path, "is_file", lambda self: False)  # what Python 3.14 answers for a denied path
        patched.setattr(Path, "read_text", read_text)
        assert guard.main([]) == code
    assert ("unreadable (PermissionError)" in capsys.readouterr().err) == (code == 2)


def test_a_path_holding_a_name_is_withheld(repo):
    _commit(repo, {"docs/zorblax-notes/a.md": "quentaro\n"})
    r = _run(repo)
    assert r.stdout == ("docs/<withheld>/a.md: private name #3\n"
                        "docs/<withheld>/a.md:1: private name #5\n") and _leaks(r) == []


@pytest.mark.parametrize("mode", [(), ("--rev", "HEAD"), ("--staged",)])
def test_a_tracked_path_holding_a_name_is_a_finding_with_clean_contents(repo, mode):
    _commit(repo, {"ok.md": "clean\n"})
    (repo / "docs").mkdir()
    (repo / "docs/Quentaro.md").write_text("clean\n", encoding="utf-8")
    (repo / "docs/quentaros.md").write_text("clean\n", encoding="utf-8")
    (repo / "docs/blue heron.bin").write_bytes(b"\0\1binary")  # binary: contents skipped, path not
    _git(repo, "add", "-A")
    if mode != ("--staged",):
        _git(repo, "commit", "-qm", "more")
    r = _run(repo, *mode)
    assert r.returncode == 1
    assert r.stdout.splitlines() == ["docs/<withheld>: private name #5", "docs/<withheld>: private name #4"]
    out = r.stdout + r.stderr
    assert _leaks(r) == [] and "docs/Quentaro" not in out and "heron" not in out.lower()


def test_a_longer_word_in_a_path_is_not_a_finding(repo):
    _commit(repo, {"docs/quentaros.md": "clean\n", "docs/prezorblax.md": "clean\n"})
    r = _run(repo)
    assert (r.returncode, r.stdout) == (0, "")


def test_scan_errors_carry_no_name(repo):
    _commit(repo, {"Quentaro/a.py": "x\n"})
    (repo / "Quentaro/a.py").unlink()
    r = _run(repo)
    assert r.returncode == 2 and "<withheld>/a.py: unreadable" in r.stderr and _leaks(r) == []
    bad = _run(repo, "--rev", "zorblax")
    assert bad.returncode == 2 and "git ls-tree failed" in bad.stderr and _leaks(bad) == []


def test_rev_and_staged_read_git_objects_not_the_worktree(repo):
    _commit(repo, {"a.py": "zorblax\n"})
    (repo / "a.py").write_text("clean\n", encoding="utf-8")
    assert _run(repo, "--rev", "HEAD").stdout == "a.py:1: private name #3\n"
    assert _run(repo, "--staged").returncode == 0
    (repo / "b.py").write_text("x\nquentaro\n", encoding="utf-8")
    _git(repo, "add", "b.py")
    assert _run(repo, "--staged").stdout == "b.py:2: private name #5\n"



def test_a_listed_name_with_a_slash_is_refused_without_the_name(repo):
    _commit(repo, {"a.py": "ok\n"})
    r = _run(repo, names=["# c", "Zorblax", "Acme/Corp"])
    out = r.stdout + r.stderr
    assert r.returncode == 2 and "line 3" in out and "'/'" in out
    assert "Acme" not in out and "Corp" not in out
