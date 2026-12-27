#!/usr/bin/env python3
"""The early round (ADR-122): the tests a change is most likely to break, beside the full round.

``plan`` rewrites ``<args-dir>/parallel.args`` to those tests. Nothing here decides anything: the full round
always runs.
"""
from __future__ import annotations

import argparse
import re
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # sibling scripts, not a package
import impact_shadow as shadow
import pre_push_check as ppc
import profile_a_shard as pas
import test_shard_plan as tsp

WORDS = "Green here means: nothing found early. The full round decides."
SEARCHES = re.compile(r"""glob\([^#\n]*\.(?:py|sh|md|ya?ml)["']|ls-files|git["', ]+grep|os\.walk\(""")


class NotRun(Exception):
    """``plan`` chose nothing it can stand behind; the text is the reason."""


def _text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _searches(text: str | None) -> bool:  # unreadable counts as searching: it stays selected
    return text is None or any(SEARCHES.search(ln) and "tmp_path" not in ln for ln in text.splitlines())


def source_searchers(repo: Path, tests: list[str]) -> set[str]:
    """V: the tests that search the source, directly, through a helper module or through the census."""
    helpers = [*(repo / "tests").rglob("*.py"), *(repo / "scripts" / "ci").glob("*.py")]
    walkers = {p.stem for p in helpers if p.stem != "__init__" and _searches(_text(p))}
    found = set()
    for test in tests:
        text = _text(repo / test)
        if _searches(text) or "repo_python_census" in text or any(
                module.split(".")[-1] in walkers or (name in walkers and module in ("", "tests", "scripts.ci", "ci"))
                for module, name in ppc.test_facts(text)["imports"]):
            found.add(test)
    return found


def _listed(path: Path, comment: str) -> set[str]:
    """The test files of an exclusion or serial list; a repo without the list excludes nothing."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return set()
    return {re.sub(comment, "", ln).strip().split("::", 1)[0] for ln in lines} - {""}


def _durations(source: str | None, tests: list[str]) -> dict:
    try:
        _, xmls, _ = pas.read_source(source or "")
        return tsp.durations_from_junit(xmls, tests)[0] if xmls else {}
    except Exception:  # any unreadable source is the one reason; its text is not shown
        raise NotRun("source_unreadable") from None


def choose(args: argparse.Namespace) -> tuple[list[str], str]:
    """The chosen files in run order and the summary."""
    try:
        repo = Path(ppc.git(Path(args.repo), "rev-parse", "--show-toplevel").strip())
        touched = ppc.touched_files(repo, args.base)
    except Exception:  # the text of git can hold a credential: only the reason leaves
        raise NotRun("diff_unreadable") from None
    if not touched:
        raise NotRun("nothing_touched")
    tests = sorted(p.relative_to(repo).as_posix() for p in (repo / "tests").rglob("test_*.py"))
    picked, searchers = ppc.select_tests(repo, touched), source_searchers(repo, tests)
    lists = repo / "scripts" / "ci"
    skipped = _listed(lists / "test_exclusions.txt", r"#.*") | _listed(lists / "serial_tests.txt", r"(^|\s+)#.*$")
    durations = _durations(args.source, tests)
    median = statistics.median(durations.values()) if durations else 1.0

    def order(test: str) -> tuple:
        kinds = {reason[0] for reason in picked.get(test, [])}
        group = 1 if "a" in kinds else 2 if "b" in kinds else 3 if test in searchers else 4
        return group, durations.get(test, median), test

    taken, cut, total = [], [], 0.0
    for group, _, test in sorted(map(order, (set(picked) | searchers) - skipped)):
        seconds = durations.get(test, median)
        if group == 1 or total + seconds <= args.cap_seconds:
            taken.append(test)
            total += seconds
        else:
            cut.append(test)
    if not taken:
        raise NotRun("nothing_selected")
    longest = [t for _, t in sorted((-durations.get(t, median), t) for t in cut)][:5]
    left = sorted((set(picked) | searchers) & skipped)
    lines = [f"early round: {len(taken)} test file(s), {total:.0f} s of test time",
             f"left out by the cap: {len(cut)}; longest: {', '.join(longest) or '-'}",
             f"left out as excluded or serial: {', '.join(left) or '-'}",
             *([] if durations else ["no duration source: every file counts as 1 s"]), WORDS]
    return taken, "\n".join(lines)


def _say(text: str, summary: str | None) -> None:
    print(text)
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def cmd_plan(args: argparse.Namespace) -> int:
    path = Path(args.args_dir) / "parallel.args"
    try:
        try:
            vector = shadow._read_vector(path)
        except (OSError, ValueError):
            vector = []
        path.unlink(missing_ok=True)  # from here no way out leaves the whole suite behind
        roots = [i for i, a in enumerate(vector) if not a.startswith("-") and Path(a).name == "tests"]
        if len(roots) != 1:
            raise NotRun("args_unreadable")
        files, summary = choose(args)
    except NotRun as exc:
        _say(f"early_round: not_run:{exc}", args.summary)
        return 2
    at, base = roots[0], vector[roots[0]][:-len("tests")]
    _say(summary, args.summary)
    shadow._write_vector(path, vector[:at] + [base + f for f in files] + vector[at + 1:] + ["--maxfail=1", "-pearly_stop"])
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="choose the tests and write parallel.args")
    p.add_argument("--base", required=True)
    p.add_argument("--repo", default=".")
    p.add_argument("--source", help="output of test_shard_plan.py select-source")
    p.add_argument("--cap-seconds", type=float, default=1200)
    p.set_defaults(func=cmd_plan)
    p.add_argument("--args-dir", required=True)
    p.add_argument("--summary")
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
