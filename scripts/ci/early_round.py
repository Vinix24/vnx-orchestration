#!/usr/bin/env python3
"""The early round (ADR-122): the tests a change is most likely to break, beside the full round.

``plan`` rewrites ``<args-dir>/parallel.args`` to those tests; ``signal`` turns the evidence of the run
into one word. Nothing here decides anything: the full round always runs.
"""
from __future__ import annotations

import argparse
import os
import re
import statistics
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # sibling scripts, not a package
import exclusion_list
import impact_shadow as shadow
import pre_push_check as ppc
import profile_a_shard as pas
import test_shard_plan as tsp

WORDS = "Green here means: nothing found early. The full round decides."
CONFIRM_SECONDS = 180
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
    """The test files of the serial list; a repo without the list excludes nothing."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return set()
    return {re.sub(comment, "", ln).strip().split("::", 1)[0] for ln in lines} - {""}


def _excluded(path: Path) -> set[str]:
    try:
        return set(exclusion_list.excluded_files(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return set()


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
    skipped = _excluded(lists / "test_exclusions.txt") | _listed(lists / "serial_tests.txt", r"(^|\s+)#.*$")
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


def _rerun_options(vector: list[str]) -> list[str]:
    options, values = [], iter(vector)
    for arg in values:
        if arg in ("-n", "--dist", "--maxfail"):
            next(values, None)
        elif arg != "-pearly_stop" and not arg.startswith(("--dist=", "--maxfail=", "-n=")) and not (arg.endswith(".py") and arg[0] != "-"):
            options.append(arg)
    return options


def _confirm(args_dir: Path, case: ET.Element) -> tuple[str, str]:
    """Run the file of the first failed case once more, alone: (word, test file)."""
    try:
        vector = shadow._read_vector(args_dir / "parallel.args")
    except (OSError, ValueError):
        return "not_run:args_unreadable", "-"
    files = {a[a.rfind("/tests/") + 1:]: a for a in vector if a.endswith(".py") and "/tests/" in a}
    rel = case.get("file")
    if rel not in files:  # a collection error carries its module in ``name``
        rel = tsp._map_classname(case.get("classname") or case.get("name") or "", tsp._module_index(files))
    if rel not in files:
        return "not_run:junit_unreadable", "-"
    cmd = [sys.executable, "-m", "pytest", *_rerun_options(vector), files[rel]]
    try:
        code = subprocess.run(cmd, cwd=files[rel][:-len(rel)] or ".", stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=CONFIRM_SECONDS).returncode
    except subprocess.TimeoutExpired:
        return "not_run:confirm_timeout", "-"
    except OSError:
        return "not_run:pytest_exit", "-"
    # 2 is a collection error that happens again; anything else says nothing about the test.
    return {0: "unconfirmed", 1: "confirmed", 2: "confirmed"}.get(code, "not_run:pytest_exit"), rel


def verdict(evidence: Path, args_dir: Path) -> tuple[str, str]:
    code = _text(evidence / "exit-parallel")
    if code is None:
        return "not_run:no_exit", "-"
    code = code.strip()
    if code not in ("0", "1", "2"):  # 2: under xdist, --maxfail and collection errors end this way
        return "not_run:pytest_exit", "-"
    try:
        root = ET.fromstring((evidence / "junit-parallel.xml").read_bytes())
    except (OSError, ET.ParseError, LookupError, ValueError):  # the last two: a bad declared encoding
        return "not_run:junit_unreadable", "-"
    if root.tag not in ("testsuites", "testsuite"):
        return "not_run:junit_unreadable", "-"
    ran = [c for c in root.iter("testcase") if c.find("skipped") is None]
    if not ran and code != "2":
        return "not_run:zero_tests", "-"
    failed = [c for c in ran if c.find("failure") is not None or c.find("error") is not None]
    if bool(failed) != (code != "0"):  # exit code and XML disagree: neither is proof
        return "not_run:pytest_exit" if code == "2" else "not_run:junit_unreadable", "-"
    return _confirm(args_dir, failed[0]) if failed else ("nothing_found", "-")


def cmd_signal(args: argparse.Namespace) -> int:
    word, test = verdict(Path(args.evidence), Path(args.args_dir))

    def known(value: str | None) -> str:
        return value if value and re.fullmatch(r"[\w.-]+", value) else "-"

    env = os.environ
    line = (f"early_round: {word} head={known(env.get('EARLY_ROUND_HEAD'))} base={known(env.get('EARLY_ROUND_BASE'))} "
            f"candidate={known(env.get('GITHUB_SHA'))} run={known(env.get('GITHUB_RUN_ID'))}"
            f"/{known(env.get('GITHUB_RUN_ATTEMPT'))} test={test}")
    if word == "unconfirmed":
        line += f"\nflaky: {test} failed once and passed alone"
    try:
        _say(line, args.summary)
        if args.output:
            with open(args.output, "a", encoding="utf-8") as handle:
                handle.write(f"word={word}\n")
    except OSError as exc:  # vnx-silent-except: the check never turns red; an absent word reads as unknown
        print(f"early_round: could not write the signal ({type(exc).__name__})", file=sys.stderr)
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
    s = sub.add_parser("signal", help="turn the evidence of the run into one word")
    s.add_argument("--evidence", required=True)
    s.add_argument("--output")
    s.set_defaults(func=cmd_signal)
    for each in (p, s):
        each.add_argument("--args-dir", required=True)
        each.add_argument("--summary")
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
