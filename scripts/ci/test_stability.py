#!/usr/bin/env python3
"""Run the test files a PR touches in other company, order and load.

Runs and verdicts: see docs/core/CI_PROFILE_A.md. The verdict gives the exit code: 4 unstable or broken;
3 not measured or cut off; 0 the rest; 2 when the script could not do its work (unusable input, git failed).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import classify_ci_profile as classify  # noqa: E402
import exclusion_list  # noqa: E402

PROFILE = "scripts/ci/profile_a_pytest_args.sh"
EXCLUSIONS = "scripts/ci/test_exclusions.txt"
SERIAL = "scripts/ci/serial_tests.txt"
MAX_FILES = 12
RUNS = ("A", "B1", "B2", "B3", "C", "D")
EMPTY_DIRS = (".vnx-data", "build")
NOT_DONE = {"cut off": "the time budget ran out", "not started": "the time budget was used up",
            "unreadable": "pytest left no whole record"}
LOOKS_FOR = ("A: needs a neighbour. B: order and company. C: leftover folders in the checkout. "
             "D: time limits on a busy runner.")
EXIT_OF = {"unstable": 4, "broken": 4, "not_measured": 3, "cut_off": 3,
           "unstable_under_load": 0, "partial": 0, "stable": 0, "nothing_to_run": 0}


class Unusable(Exception):
    """The script cannot do its work."""


def git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(root), "-c", "core.quotePath=false", *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise Unusable(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout


def at_base(root: Path, base: str, path: str) -> str:
    """The text of *path* at *base*; "" only when git says the file is not there."""
    return git(root, "show", f"{base}:{path}") if git(root, "ls-tree", base, "--", path).strip() else ""


def profile_settings(text: str) -> dict:
    """Timeout, workers, dist flags and plugin flags, read from the Profile A script."""
    patterns = {
        "timeout": r"^PER_TEST_TIMEOUT=(\d+)$", "workers": r"^XDIST_WORKERS=(\d+)$",
        "base": r"^\s*BASE_ARGS=\((.*)\)$",
        "dist": r'-n "\$XDIST_WORKERS" (--dist \w+(?: --[\w=-]+)*)\)',
    }
    found = {}
    for name, pattern in patterns.items():
        match = re.search(pattern, text, re.MULTILINE)
        if match is None:
            raise Unusable(f"{PROFILE}: no {name} found")
        found[name] = match.group(1)
    found["plugins"] = [a for flag in re.findall(r"-p (\S+)", found.pop("base")) for a in ("-p", flag)]
    return found


def quarantined(exclusions_text: str, profile_text: str) -> set[str]:
    """The names left out: the list's rows, plus the literal a base from before those rows typed in the script."""
    typed = re.search(r'^QUARANTINE_K="(not [^"$]*)"$', profile_text, re.MULTILINE)
    return set(exclusion_list.quarantine_names(exclusions_text)) | set(re.findall(r"not (\w+)", typed.group(1) if typed else ""))


def serial_entries(text: str) -> set[str]:
    lines = (re.sub(r"(^|\s+)#.*$", "", line.strip()).strip() for line in text.splitlines())
    return {line for line in lines if line}


def files_defining(root: Path, name: str) -> set[str]:
    wanted = re.compile(rf"^\s*(?:async def|def|class) \w*{re.escape(name)}", re.MULTILINE)
    return {str(p.relative_to(root)) for p in (root / "tests").rglob("test_*.py")
            if name in p.name or wanted.search(p.read_text(encoding="utf-8", errors="replace"))}


def changed_lines(root: Path, base: str, head: str) -> dict[str, float]:
    counts = {}
    for row in git(root, "diff", "--numstat", "--no-renames", base, head).splitlines():
        added, removed, path = row.split("\t", 2)
        counts[path] = float("inf") if added == "-" else int(added) + int(removed)
    return counts


def select(root: Path, base: str, head: str, paths_file: Path) -> dict:
    """The files to run, the serial ones among them, and the files left out with a reason."""
    profile_text = (root / PROFILE).read_text(encoding="utf-8")
    listed = (root / EXCLUSIONS).read_text(encoding="utf-8")
    settings = {**profile_settings(profile_text), "quarantine": exclusion_list.quarantine_expression(listed)}
    excluded = set(classify.read_exclusion_entries(listed))
    serial = serial_entries((root / SERIAL).read_text(encoding="utf-8"))
    paths = paths_file.read_text(encoding="utf-8").splitlines()
    changed = {p for p in classify.select_test_paths(paths, excluded, root=root)["selected"]
               if Path(p).name.startswith("test_")}
    freed = set(classify.read_exclusion_entries(at_base(root, base, EXCLUSIONS))) - excluded
    freed |= {e.split("::")[0] for e in serial_entries(at_base(root, base, SERIAL)) - serial}
    left_out = {}
    old = at_base(root, base, PROFILE)
    if old:
        before = quarantined(at_base(root, base, EXCLUSIONS), old)
        for name in sorted(before - quarantined(listed, profile_text)):
            found = files_defining(root, name)
            freed |= found
            if not found:
                left_out[f"quarantine name {name}"] = "no test file defines it"
    freed = {f for f in freed if (root / f).is_file()}
    left_out.update({f: "still on test_exclusions.txt" for f in (changed | freed) & excluded})
    lines = changed_lines(root, base, head)
    others = [f for _, f in sorted((-lines.get(f, 0), f) for f in changed - freed - excluded)]
    left_out.update({f: f"over the limit of {MAX_FILES} files" for f in others[MAX_FILES:]})
    files = sorted((freed - excluded) | set(others[:MAX_FILES]))
    return {"settings": settings, "files": files, "left_out": left_out,
            "serial": {e.split("::")[0] for e in serial}}


def seed_of(head: str, run: str) -> int:
    return int(hashlib.sha256(f"{head}:{RUNS.index(run)}".encode()).hexdigest()[:8], 16)


def units(selection: dict, run: str, head: str):
    """One (seed, files, workers) per pytest process of *run*."""
    files, serial = selection["files"], selection["serial"]
    if run == "A":
        return [(None, [f], 0) for f in files]
    workers = int(selection["settings"]["workers"])
    groups = ([f for f in files if f not in serial], workers), ([f for f in files if f in serial], 0)
    return [(seed_of(head, run), group, workers) for group, workers in groups if group]


def pytest_args(settings: dict, seed, files: list, workers: int) -> list[str]:
    args = ["-q", *settings["plugins"], f"--timeout={settings['timeout']}", "-k", settings["quarantine"],
            "--rootdir=.", "-p", "shuffle_order", *files]
    if seed is not None:
        args.append(f"--shuffle-seed={seed}")
    if workers:
        return [*args, "-n", str(workers), *settings["dist"].split()]
    return [*args, "-p", "no:xdist"]


def repeat_command(root: Path, run: str, args: list[str]) -> str:
    plugin = SCRIPT_DIR.relative_to(root) if SCRIPT_DIR.is_relative_to(root) else SCRIPT_DIR
    command = f"PYTHONPATH={shlex.quote(str(plugin))} python3 -m pytest {shlex.join(args)}"
    busy = "import itertools,time; e=time.time()+180; next(i for i in itertools.count() if time.time()>e)"
    before = {"C": f"mkdir {' '.join(EMPTY_DIRS)} && ",  # the busy processes of D end by themselves
              "D": f'for i in $(seq $(getconf _NPROCESSORS_ONLN)); do python3 -c "{busy}" & done; '}
    return before.get(run, "") + command


def read_record(path: Path, returncode: int) -> tuple[str, dict]:
    """``done`` only when the record is whole and agrees with the exit code."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        status, outcomes = record["exitstatus"], dict(record["outcomes"])
        unrun = set(record["collected"]) - set(outcomes)
    except (OSError, ValueError, KeyError, TypeError):
        return "unreadable", {}
    failed = "failed" in outcomes.values()
    agrees = status == returncode and (status in (0, 5) or (status == 1 and failed))
    return ("done" if agrees and not unrun else "unreadable"), outcomes


def run_pytest(root: Path, args: list[str], deadline: float) -> tuple[str, dict]:
    left = deadline - time.monotonic()
    if left <= 0:
        return "not started", {}
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(SCRIPT_DIR), env.get("PYTHONPATH")]))
    with tempfile.TemporaryDirectory() as scratch:
        record = Path(scratch) / "outcomes.json"
        command = [sys.executable, "-m", "pytest", *args, f"--outcome-file={record}"]
        process = subprocess.Popen(command, cwd=root, env=env, start_new_session=True)
        try:
            returncode = process.wait(timeout=left)
        except subprocess.TimeoutExpired:
            return "cut off", {}
        finally:  # also on Ctrl-C: nothing of this run may write after it
            end_group(process)
        return read_record(record, returncode)


def end_group(process: subprocess.Popen) -> None:
    """Kill what is left of the process group that *process* leads, and collect *process*."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # vnx-silent-except: the group is gone; macOS says EPERM for only ended ones
        pass
    process.wait()


def remove(path: Path) -> None:
    """Remove what stands at *path*; of a symlink the link, never its target."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def no_folders(result: dict, why: str) -> None:
    print(f"test_stability: run C has no empty folders: {why}", file=sys.stderr)
    result.update(state="no empty folders", why=why)


def one_run(root: Path, selection: dict, run: str, head: str, options, taken: list) -> dict:
    """One run, with the folders of C and the load of D around it. *taken*: names that stood there before run A."""
    started, busy = time.monotonic(), []
    result = {"state": "done", "why": "", "tests": {}, "commands": {}}
    if run == "C" and taken:  # what stands there is not ours: neither used nor removed
        no_folders(result, f"{' and '.join(taken)} stood in {root} before the first run; "
                           "run the script in a clean worktree of its own")
    else:
        try:
            if run == "D":
                seconds = max(0.0, min(options.load_seconds, options.deadline - started))
                spin = f"import time\ne = time.monotonic() + {seconds}\nwhile time.monotonic() < e: pass"
                for _ in range(options.load_processes):  # one by one: a failed launch leaves none behind
                    busy.append(subprocess.Popen([sys.executable, "-c", spin]))
            for seed, files, workers in units(selection, run, head):
                try:
                    for name in EMPTY_DIRS if run == "C" else ():
                        remove(root / name)
                        (root / name).mkdir()
                except OSError as exc:
                    no_folders(result, str(exc))
                    break
                args = pytest_args(selection["settings"], seed, files, workers)
                state, outcomes = run_pytest(root, args, options.deadline)
                if state != "done" and result["state"] in ("done", "not started"):
                    result["state"] = state
                for node, outcome in outcomes.items():
                    result["tests"][node] = outcome
                    result["commands"][node] = repeat_command(root, run, args)
        finally:
            for process in busy:
                process.kill()
                process.wait()
            for name in EMPTY_DIRS if run == "C" else ():
                try:
                    remove(root / name)
                except OSError as exc:
                    no_folders(result, str(exc))
    result["seconds"] = round(time.monotonic() - started, 1)
    return result


def failing_rows(results: dict, head: str) -> list[dict]:
    rows = []
    for node in sorted({n for r in results.values() for n, o in r["tests"].items() if o == "failed"}):
        failed = [run for run, r in results.items() if r["tests"].get(node) == "failed"]
        # A file that failed to collect has passed when one of its tests passed elsewhere.
        passed = any(o == "passed" and (n == node or n.startswith(f"{node}::"))
                     for r in results.values() for n, o in r["tests"].items())
        rows.append({"test": node, "verdict": "unstable" if passed else "broken", "runs": failed,
                     "seed": None if failed[0] == "A" else seed_of(head, failed[0]),
                     "load_only": failed == ["D"], "command": results[failed[0]]["commands"][node]})
    return rows


def verdict_of(rows: list, states: list, incomplete: bool) -> str:
    """The first word that fits. ``incomplete``: a file was left out or gave no passing or failing test."""
    # Only load_only being True excuses an unstable row.
    if any(r.get("verdict") == "unstable" and r.get("load_only") is not True for r in rows):
        return "unstable"
    if any(r.get("verdict") == "broken" for r in rows):
        return "broken"
    if (not states or any(s not in ("done", "cut off", "not started") for s in states)
            or any(r.get("verdict") != "unstable" for r in rows)):
        return "not_measured"
    if any(s != "done" for s in states):
        return "cut_off"
    if rows:
        return "unstable_under_load"
    return "partial" if incomplete else "stable"


def taken_names(root: Path) -> list[str]:
    """The names of run C that stand in *root* already. A listing holds a dangling symlink too; one that fails raises."""
    there = {name.casefold() for name in os.listdir(root)}  # casefold: macOS takes Build for build
    return [name for name in EMPTY_DIRS if name in there]


def measure(root: Path, selection: dict, head: str, options) -> dict:
    taken = taken_names(root)  # looked at once, before run A
    results = {run: one_run(root, selection, run, head, options, taken) for run in RUNS} if selection["files"] else {}
    seen = {node.split("::")[0] for r in results.values() for node, o in r["tests"].items()
            if o in ("passed", "failed")}
    silent = sorted(set(selection["files"]) - seen)
    rows = failing_rows(results, head)
    verdict = verdict_of(rows, [r["state"] for r in results.values()], bool(silent or selection["left_out"]))
    if not results and selection["left_out"]:
        verdict = "partial"
    return {"verdict": verdict, "head": head, "files_run": selection["files"], "rows": rows,
            "files_left_out": selection["left_out"], "files_without_result": silent,
            "seeds": {run: seed_of(head, run) for run in RUNS[1:]},
            "runs": {run: {"state": r["state"], "seconds": r["seconds"]} for run, r in results.items()},
            "not_tested": [f"Run {run} did not {'finish' if r['tests'] else 'test anything'}: "
                           f"{r['why'] or NOT_DONE.get(r['state'], 'unknown state')}."
                           for run, r in results.items() if r["state"] != "done"]}


def exit_code(report: dict) -> int:
    """The code of the verdict; never 0 unless every run says it finished, and 3 for an unknown word."""
    code = EXIT_OF.get(report.get("verdict"), 3)
    if code == 0 and any(r.get("state") != "done" for r in report["runs"].values()):
        return 3
    return code


def cell(text: str) -> str:
    """*text* as it may stand in the job summary."""
    return re.sub(r"[|`\r\n]", " ", text)


def summary_of(report: dict) -> str:
    out = [f"### Test stability: {report['verdict']}", ""]
    out += [line for note in report["not_tested"] for line in (f"**{cell(note)}**", "")]
    out += [LOOKS_FOR, "",
           f"Files run: {len(report['files_run'])}. Seeds: {report['seeds']}", ""]
    out += [f"- run: {cell(f)}" for f in report["files_run"]]
    out += [f"- left out: {cell(f)} ({why})" for f, why in report["files_left_out"].items()]
    out += [f"- no test passed or failed: {cell(f)}" for f in report["files_without_result"]]
    out += ["", "| run | state | seconds |", "|---|---|---|"]
    out += [f"| {run} | {r['state']} | {r['seconds']} |" for run, r in report["runs"].items()]
    if report["rows"]:
        out += ["", "| test | verdict | runs | seed |", "|---|---|---|---|"]
        out += [f"| {cell(r['test'])} | {r['verdict']}{', load only' if r['load_only'] else ''} | "
                f"{' '.join(r['runs'])} | {r['seed']} |" for r in report["rows"]]
        out += ["", "Repeat from the repository root:", "", "```sh"]
        out += [r["command"].replace("\n", " ").replace("```", "") for r in report["rows"]] + ["```"]
    return "\n".join(out) + "\n"


def append_to(path: str | None, text: str) -> None:
    """Append *text* to a file GitHub names in the environment; outside CI there is none."""
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)


def publish(report: dict, output: Path) -> None:
    output.write_text(json.dumps(report, indent=2), encoding="utf-8")  # vnx-atomic-write: CI artifact
    text = summary_of(report)
    print(text)
    append_to(os.environ.get("GITHUB_STEP_SUMMARY"), text)
    verdict, failing = report["verdict"], len(report["rows"])
    if EXIT_OF.get(verdict) == 4:
        print(f"::error title=Test stability: {verdict}::{failing} failing test(s), see the job summary")
    elif verdict == "unstable_under_load":
        print(f"::warning::test stability: {verdict}, {failing} failing test(s), see the job summary")


def write_nothing_to_run(head: str, output: Path) -> None:
    """The record that tells "nothing to run" from a run that was cancelled; no job summary."""
    report = {"verdict": "nothing_to_run", "head": head, "files_run": [], "rows": [],
              "files_left_out": {}, "files_without_result": [], "runs": {}}
    output.write_text(json.dumps(report, indent=2), encoding="utf-8")  # vnx-atomic-write: CI artifact


def parse(argv) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for flag in ("--base", "--head", "--paths-file"):  # --base is the merge base; --head is checked out in --root
        parser.add_argument(flag, required=True)
    parser.add_argument("--root", default=".")
    parser.add_argument("--output", default="test_stability.json")
    parser.add_argument("--select-only", action="store_true", help="print run=true|false; run no test")
    parser.add_argument("--budget-seconds", type=float, default=900)
    parser.add_argument("--load-processes", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--load-seconds", type=float, default=900)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    options = parse(argv)
    options.deadline = time.monotonic() + options.budget_seconds
    root = Path(options.root).resolve()
    try:
        selection = select(root, options.base, options.head, Path(options.paths_file))
        if options.select_only:
            line = f"run={'true' if selection['files'] else 'false'}"
            print(line)
            append_to(os.environ.get("GITHUB_OUTPUT"), line + "\n")
            if not selection["files"] and not selection["left_out"]:
                write_nothing_to_run(options.head, Path(options.output))
                return 0
            if selection["files"]:
                return 0
        report = measure(root, selection, options.head, options)
        publish(report, Path(options.output))
    except (Unusable, classify.MalformedPathsError, OSError, UnicodeDecodeError) as exc:
        print(f"test_stability: {exc}", file=sys.stderr)
        return 2
    return exit_code(report)


if __name__ == "__main__":
    sys.exit(main())
