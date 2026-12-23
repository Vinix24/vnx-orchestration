"""AB-R2 part 1: merged pull requests replayed in two versions of the code; no looser verdict stays unnamed."""
import json
import shutil
import sys
from pathlib import Path

import pytest
LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
sys.path[:0] = [str(LIB.parent), str(LIB)]
import merge_replay as mr
import pr_merge

BASE, DAY, HEAD = "2026-12-20T12:00:00Z", "2026-12-19T12:00:00Z", "0" * 40  # this head is not in the sample of the signal rule
GIT = {"GIT_CONFIG_GLOBAL": "/dev/null", **{f"GIT_{who}_{what}": BASE if what == "DATE" else "t@t" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL", "DATE")}}
SEAT, HOLD = "review_seat_evaluation.py", '"VNX_PR_SIZE_HOLD", "integer", "%d"'


class Repo:
    def __init__(self, root):
        self.root, self.lib, self.shas = root, root / "scripts" / "lib", {}
        mr._git(root, "init", "-q")
        shutil.copytree(LIB, self.lib, ignore=shutil.ignore_patterns("__pycache__"))
        self.commit("first", "blob.bin", "x")
        (root / "blob.bin").write_bytes(b"\0\n" * 9)  # the binary file of the "doc" case
        for name, path, lines in (("doc", "docs/a.md", 1), ("schema", "schemas/a.sql", 301), ("big", "docs/b.md", 451), ("base", "docs/b.md", 451)):
            self.commit(name, path, "x\n" * lines)

    def commit(self, name, path, text):
        (self.root / path).parent.mkdir(exist_ok=True)
        (self.root / path).write_text(text)
        mr._git(self.root, "add", "-A")
        mr._git(self.root, "commit", "-qm", name, "--allow-empty")
        self.shas[name] = mr._git(self.root, "rev-parse", "HEAD").decode().strip()

    def edited(self, file, old, new):  # a candidate that differs from the base in this one text
        mr._git(self.root, "checkout", "-q", self.shas["base"])
        text = (self.lib / file).read_text()
        assert text.count(old) == 1, old
        self.commit("edited", self.lib / file, text.replace(old, new))
        return "edited"


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    with pytest.MonkeyPatch.context() as env:
        [env.setenv(*item) for item in GIT.items()]
        yield Repo(tmp_path_factory.mktemp("repo"))


@pytest.fixture
def run(repo, tmp_path, monkeypatch, capsys):
    (tmp_path / "state").mkdir()
    monkeypatch.setattr(mr, "resolve_paths", lambda: {"VNX_STATE_DIR": str(tmp_path / "state")})
    monkeypatch.setattr(mr, "resolve_project_root", lambda _file: repo.root)
    monkeypatch.setenv("VNX_GLOBAL_CONFIG_FILE", str(tmp_path / "none.json"))

    def go(cases, candidate="base", *flags, baseline="base", tail="", **changes):
        lines = []
        for number, name in enumerate(cases):  # booked by the door's own writer, then changed
            line = pr_merge._emit_receipt(
                pr_number=number, dispatch_id=f"dlv-{number}", merge_method="squash", pr_title="t", branch="b", receipts_file=str(tmp_path / "scratch"),
                merge_tree={"merge_sha": repo.shas.get(name, name)}, review_seats={"stack": ["a_gate", "b_gate"], "head_sha": HEAD})
            lines.append(json.dumps({**line, "timestamp": DAY, **changes}) + "\n")
        (tmp_path / "state" / "t0_receipts.ndjson").write_text("".join(lines) + tail)
        code = mr.main(["--baseline", repo.shas.get(baseline, baseline), "--candidate", repo.shas.get(candidate, candidate), "--json", *flags])
        out = capsys.readouterr()
        return code, json.loads(out.out) if out.out else out.err
    return go


@pytest.mark.parametrize("case, edit, looser, stricter", [
    ("schema", (SEAT, "return named[:1] if known in _FIRST_SEAT_CLASSES else named", "return named[:1]"), ["seats: seats_for_risk lost b_gate"], []),
    ("schema", mr.LOOSEN["seats"], ["seats: seats_for_signals lost b_gate"], []),
    ("schema", mr.LOOSEN["class"], ["class: high -> medium", "seats: seats_for_risk lost b_gate"], []),
    ("big", ("config_registry.py", HOLD % 450, HOLD % 900), ["size verdict: WARN -> GO", "size limit: 450 -> 900"], []),
    ("schema", ("pr_size_policy.py", "if is_security_path(p, policy", "if 0 and is_security_path(p, policy"),
     ["size verdict: WARN -> GO", "size limit: 300 -> 450", "size limit kind: security -> hold"], []),
    ("doc", ("config_registry.py", HOLD % 450, HOLD % 10), [], ["size limit: 450 -> 10"]),
    ("doc", (SEAT, "signals else stack[:1]", "signals else stack[1:]"), ["seats: seats_for_signals lost a_gate"], ["seats: seats_for_signals gained b_gate"])])
def test_every_difference_is_named(run, repo, case, edit, looser, stricter):
    code, report = run([case], repo.edited(*edit))
    assert (report["cases"][0]["looser"], report["cases"][0]["stricter"]) == (looser, stricter)
    assert (code, report["looser"], report["stricter"]) == ((1, 1, 0) if looser else (0, 0, 1))


def test_equal_versions_are_equal_and_a_binary_file_counts_no_line(run, tmp_path):
    code, report = run(["doc", "big"], "base", "--out", str(tmp_path / "out.json"))
    assert (code, report["read"], report["equal"], [c["lines"] for c in report["cases"]]) == (0, 2, 2, [1, 451])
    assert json.loads((tmp_path / "out.json").read_text()) == report


@pytest.mark.parametrize("old, new, reason", [
    ("def seats_for_risk(", "def gone(", "candidate: AttributeError: module 'review_seat_evaluation' has no attribute 'seats_for_risk'"),
    ("if signal_input.irreversible is True:", "if signal_input.risk_class != 'high' or __import__('os')._exit(3):", "ended with 3")])
def test_a_version_without_an_answer_is_not_replayable(run, repo, old, new, reason):
    code, report = run(["doc", "schema"], repo.edited(SEAT, old, new))  # the child dies at the second case
    assert (code, report["not_replayable"]) == (1, 2) and all(reason in c["reason"] for c in report["cases"])


@pytest.mark.parametrize("case, changes, reason", [
    ("doc", {"merge_sha": None}, "no full merge_sha"), ("ab" * 20, {}, "not in git"), ("first", {}, "not in git"), ("base", {}, "changes no file"),
    ("doc", {"review_seats": None}, "no review stack"), ("doc", {"review_seats": {"stack": ["a_gate"]}}, "no full reviewed head")])
def test_a_missing_input_is_not_replayable(run, case, changes, reason):
    code, report = run([case], **changes)
    assert (code, report["not_replayable"], report["read"]) == (1, 1, 1) and reason in report["cases"][0]["reason"]


@pytest.mark.parametrize("tail", ["{broken", "[1]", '{"event_type": "pr_merged"}', '{"event_type": "pr_merged", "timestamp": "2026-12-19T12:00:00"}'])
def test_an_unreadable_line_is_counted_apart(run, tail):
    code, report = run(["doc"], tail=tail)
    assert (code, report["read"], report["equal"], len(report["unreadable_lines"])) == (1, 1, 1, 1)


@pytest.mark.parametrize("rule", ["class", "seats", "size"])
def test_the_control_run_reports_looser_or_proves_nothing(run, repo, rule):
    code, report = run(["schema"], "base", "--loosen", rule)
    assert code == 1 and any(text.startswith(rule) for text in report["cases"][0]["looser"])
    code, error = run(["schema"], repo.edited(*mr.LOOSEN[rule]), "--loosen", rule)
    assert code == 2 and "does not hold this text" in error


def test_exit_2_when_nothing_is_proven(run, repo, monkeypatch, tmp_path):
    assert "no case became looser" in run(["doc"], "base", "--loosen", "class")[1]
    assert "no pr_merged receipt" in run(["doc"], timestamp=BASE)[1] and run([])[0] == 2
    assert run(["doc"], baseline="nowhere")[0] == run(["doc"], "nowhere")[0] == run(["doc"], "base", "--out", str(tmp_path / "state" / "x"))[0] == 2
    monkeypatch.setattr(mr, "VERDICTS", mr.VERDICTS[1:])  # one number is lost
    assert "do not add up" in run(["doc"])[1]
    (tmp_path / "state" / "t0_receipts.ndjson").unlink()
    assert mr.main(["--baseline", repo.shas["base"]]) == 2
