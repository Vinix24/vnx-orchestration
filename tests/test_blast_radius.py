"""blast-radius-en-afhankelijkheden B3: the pure blast-radius core (ADR-096 decisions 5-8, 10)."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import blast_radius as br  # noqa: E402

GENERIC = ("tests", "changelog.d", "docs")


@pytest.fixture
def repo(tmp_path):
    return tmp_path


def S(did, paths, branch=None, preds=(), pr=None):
    return br.Subject(did, paths, branch, tuple(preds), pr)


# --- normalisation -------------------------------------------------------------------------
def test_absolute_inside_becomes_relative(repo):
    assert br.normalise([str(repo / "scripts/lib/a.py")], repo) == ("scripts/lib/a.py",)


def test_dot_segments_normalise(repo):
    assert br.normalise(["./scripts//lib/a.py"], repo) == ("scripts/lib/a.py",)


def test_trailing_slash_means_directory(repo):
    assert br.normalise(["scripts/lib/"], repo) == ("scripts/lib/",)
    assert br.normalise([str(repo / "scripts") + "/"], repo) == ("scripts/",)


@pytest.mark.parametrize("bad", ["../x.py", "a/../../x.py", "scripts/../../x", "/etc/passwd",
                                 "", "  ", ".", None])
def test_invalid_is_refused(repo, bad):
    with pytest.raises(br.ScopeInvalid, match="scope_invalid"):
        br.normalise([bad], repo)


def test_scope_invalid_names_the_path(repo):
    with pytest.raises(br.ScopeInvalid, match=r"\.\./x\.py"):
        br.normalise(["ok.py", "../x.py"], repo)


def test_sibling_prefix_outside_repo_is_refused(repo):
    with pytest.raises(br.ScopeInvalid):
        br.normalise([str(repo) + "-other/x.py"], repo)


# --- generic dirs and incomplete scope -----------------------------------------------------
def test_whole_generic_dir_is_dropped_file_inside_counts(repo):
    sc = br.scope_of(["tests/", "docs/", "tests/test_x.py"], repo, GENERIC)
    assert sc.paths == ("tests/test_x.py",) and not sc.incomplete


@pytest.mark.parametrize("paths", [[], None, ["tests/"], ["tests/", "changelog.d/", "docs/"]])
def test_incomplete_scope(repo, paths):
    assert br.scope_of(paths, repo, GENERIC).incomplete is True


@pytest.mark.parametrize("name", GENERIC)
def test_a_bare_generic_name_is_that_directory(repo, name):
    assert br.scope_of([name], repo, GENERIC) == br.scope_of([name + "/"], repo, GENERIC)
    assert br.scope_of([name], repo, GENERIC).incomplete is True


@pytest.mark.parametrize("name", GENERIC)
def test_a_shared_bare_generic_name_is_no_overlap(repo, name):
    [res] = br.check(S("dlv-c", [name, "scripts/a.py"]), [S("dlv-1", [name, "scripts/b.py"])], repo, GENERIC)
    assert res.outcome == br.CLEAR


def test_only_the_exact_name_is_generic(repo):
    paths = ["tests/test_x.py", "scripts/tests", "docs-site"]
    assert br.scope_of(paths, repo, GENERIC).paths == tuple(paths)


# --- overlap -------------------------------------------------------------------------------
def test_file_file_overlap():
    assert br.overlaps(["a/b.py", "c.py"], ["a/b.py"]) == ("a/b.py",)
    assert br.overlaps(["a/b.py"], ["a/c.py"]) == ()


def test_dir_contains_file_both_directions():
    assert br.overlaps(["scripts/lib/"], ["scripts/lib/x.py"]) == ("scripts/lib/",)
    assert br.overlaps(["scripts/lib/x.py"], ["scripts/lib/"]) == ("scripts/lib/x.py",)


def test_directory_prefix_is_not_containment():
    assert br.overlaps(["scripts/lib/"], ["scripts/library/x.py"]) == ()
    assert br.overlaps(["scripts/lib"], ["scripts/lib/x.py"]) == ()


# --- check ---------------------------------------------------------------------------------
def run(cand, others, repo):
    return {r.other: r for r in br.check(cand, others, repo, GENERIC)}


def test_overlap_clear_and_unknown(repo):
    cand = S("dlv-c", ["scripts/a.py"])
    res = run(cand, [S("dlv-1", ["scripts/a.py"]), S("dlv-2", ["scripts/b.py"]),
                     S("dlv-3", None), S("dlv-4", ["tests/"]), S("dlv-5", ["../x"])], repo)
    assert (res["dlv-1"].outcome, res["dlv-1"].paths) == (br.OVERLAP, ("scripts/a.py",))
    assert res["dlv-2"].outcome == br.CLEAR
    assert (res["dlv-3"].outcome, res["dlv-3"].reason) == (br.UNKNOWN, br.REASON_OTHER_UNREADABLE)
    assert (res["dlv-4"].outcome, res["dlv-4"].reason) == (br.UNKNOWN, br.REASON_OTHER_SCOPE_INCOMPLETE)
    assert (res["dlv-5"].outcome, res["dlv-5"].reason) == (br.UNKNOWN, br.REASON_OTHER_UNREADABLE)


@pytest.mark.parametrize("paths", [[], ["tests/"]])
def test_incomplete_candidate_is_unknown_never_clear(repo, paths):
    res = run(S("dlv-c", paths), [S("dlv-1", ["scripts/a.py"])], repo)
    assert (res["dlv-1"].outcome, res["dlv-1"].reason) == (br.UNKNOWN, br.REASON_SCOPE_INCOMPLETE)


def test_invalid_candidate_scope_raises(repo):
    with pytest.raises(br.ScopeInvalid):
        br.check(S("dlv-c", ["../x"]), [S("dlv-1", ["a"])], repo, GENERIC)


def test_self_exclusion_by_id(repo):
    assert run(S("dlv-c", ["a.py"]), [S("dlv-c", ["a.py"])], repo) == {}


def test_self_exclusion_by_round_on_the_same_branch(repo):
    cand = S("dlv-c", ["a.py"])
    assert run(cand, [S("", ["a.py"], branch="dispatch/dlv-c-r2")], repo) == {}
    assert run(cand, [S("dlv-c-r3", ["a.py"], branch="dispatch/dlv-c-r3")], repo) == {}


def test_self_exclusion_by_pr_branch(repo):
    cand = S("dlv-c", ["a.py"], branch="dispatch/dlv-c")
    assert run(cand, [S("", ["a.py"], branch="dispatch/dlv-c")], repo) == {}


# --- self-exclusion by staged identity (OI-3070) -------------------------------------------
def test_self_exclusion_by_pr_number_despite_another_branch(repo):
    cand = S("dlv-c", ["a.py"], branch="dispatch/dlv-c-mode", pr=3093)
    assert run(cand, [S("dlv-other", ["a.py"], branch="dispatch/dlv-other", pr=3093)], repo) == {}


def test_a_different_pr_number_is_not_self(repo):
    cand = S("dlv-c", ["a.py"], pr=3093)
    res = run(cand, [S("dlv-other", ["a.py"], pr=3094)], repo)
    assert res["dlv-other"].outcome == br.OVERLAP


def test_two_unset_pr_numbers_are_not_self(repo):
    res = run(S("dlv-c", ["a.py"]), [S("dlv-other", ["a.py"])], repo)
    assert res["dlv-other"].outcome == br.OVERLAP


def test_a_pr_number_matches_a_branch_less_subject(repo):
    assert br.is_self(S("dlv-c", ["a.py"], pr=3093), S("dlv-other", ["a.py"], pr=3093)) is True


def test_similar_branch_is_not_self(repo):
    cand = S("dlv-c", ["a.py"])
    res = run(cand, [S("dlv-c9", ["a.py"], branch="dispatch/dlv-c9"),
                     S("dlv-cx", ["a.py"], branch="dispatch/dlv-c-rx")], repo)
    assert set(res) == {"dlv-c9", "dlv-cx"} and all(r.outcome == br.OVERLAP for r in res.values())


@pytest.mark.parametrize("other", [S("dlv-p", ["a.py"]), S("", ["a.py"], branch="dispatch/dlv-p"),
                                   S("", ["a.py"], branch="dispatch/dlv-p-r2")])
def test_declared_predecessor_is_excluded(repo, other):
    assert run(S("dlv-c", ["a.py"], preds=["dlv-p"]), [other], repo) == {}


def test_undeclared_other_still_overlaps(repo):
    res = run(S("dlv-c", ["a.py"], preds=["dlv-p"]), [S("dlv-q", ["a.py"])], repo)
    assert res["dlv-q"].outcome == br.OVERLAP


# --- generic dirs are a parameter ----------------------------------------------------------
def test_default_generic_dirs_is_the_constant(repo):
    assert br.DEFAULT_GENERIC_DIRS == GENERIC
    other = S("dlv-q", ["docs/", "a.py"])
    res = br.check(S("dlv-c", ["docs/", "b.py"]), [other], repo)
    assert res[0].outcome == br.CLEAR


def test_passed_generic_dirs_win(repo):
    other = S("dlv-q", ["docs/", "a.py"])
    res = br.check(S("dlv-c", ["docs/", "b.py"]), [other], repo, generic=("vendor",))
    assert res[0].outcome == br.OVERLAP
