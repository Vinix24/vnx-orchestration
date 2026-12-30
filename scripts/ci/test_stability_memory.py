#!/usr/bin/env python3
"""Remember an unstable test of a PR and repeat it: read, again, record.

The memory is one line in the job log, see docs/core/CI_PROFILE_A.md. Exit of ``record``: 4 a repeat stayed
red, on whatever head; else 3 the memory was not read or a repeat was cut off; else 0. 2: could not work.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))

import exclusion_list  # noqa: E402
import test_stability as stability  # noqa: E402

# A test that fails 1 in 6 times slips through 30 repeats 0.4% of the time, one that fails 1 in 30 times 36%.
# 30 repeats of a median 7 seconds fit in 10 minutes for 151 of 192 verdicts, in 30 minutes for 181.
REPEATS = 30
WORKFLOW, JOB, MARK = "test-stability.yml", "Test stability", "test-stability-record: "
LOG_LINE = re.compile(rf"^\ufeff?\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z {MARK}(.*?)\r?$", re.MULTILINE)
TRIES, PAUSE_SECONDS = 3, 5.0
SHAPES = ("A", "B", "C", "D")
CLOSED = ("cleared", "removed", "excluded")


class ReadFailed(Exception):
    """The memory could not be read; ``args[0]`` is the state: ``expired`` or ``read_error``."""


def gh(path: str) -> tuple[int, str, str]:
    """The one place that starts ``gh``: exit code, stdout, stderr."""
    # From 2.97 on gh refuses a job log with colours in it without this flag; an older gh does not know the flag.
    for flags in (["--allow-escape-sequences"], []):
        try:
            done = subprocess.run(["gh", "api", *flags, path], capture_output=True, encoding="utf-8", errors="replace",
                                  timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 1, "", str(exc)
        if done.returncode == 0 or "unknown flag" not in done.stderr:
            break
    return done.returncode, done.stdout, done.stderr


def fetch(path: str, gone: str = "read_error") -> str:
    """The answer of the API. *gone*: the state when it says 404 or 410."""
    for attempt in range(TRIES):
        code, out, err = gh(path)
        if code == 0:
            return out
        print(f"test_stability_memory: {path}: {err.strip()[:200]}", file=sys.stderr)
        if re.search(r"HTTP (404|410)\b", err):
            raise ReadFailed(gone)
        if attempt + 1 < TRIES:
            time.sleep(PAUSE_SECONDS)
    raise ReadFailed("read_error")


def listed(path: str, key: str) -> list:
    """The whole list under *key*; never a part of it."""
    try:
        answer = json.loads(fetch(path))
        items, total = answer[key], answer["total_count"]
        if type(total) is not int or total > 100 or len(items) != total:
            raise ReadFailed("read_error")
    except (ValueError, KeyError, TypeError) as exc:
        raise ReadFailed("read_error") from exc
    return items


def earlier_jobs(repo: str, branch: str, run_id: int, attempt: int) -> list[tuple[str, int, bool]]:
    """(started_at, job id, has steps) of every completed job of the other attempts, newest first."""
    base = f"repos/{repo}/actions"
    found = []
    query = f"branch={quote(branch, safe='')}&event=pull_request&per_page=100"
    try:
        for run in listed(f"{base}/workflows/{WORKFLOW}/runs?{query}", "workflow_runs"):
            last = run["run_attempt"]
            if type(run["id"]) is not int or type(last) is not int or last < 1:
                raise ReadFailed("read_error")
            for number in range(1, last + 1):
                if (run["id"], number) == (run_id, attempt):
                    continue
                for job in listed(f"{base}/runs/{run['id']}/attempts/{number}/jobs?per_page=100", "jobs"):
                    if job["name"] != JOB or job["status"] in ("queued", "in_progress", "waiting", "pending"):
                        continue
                    if job["status"] != "completed" or type(job["id"]) is not int or not isinstance(job["started_at"], str):
                        raise ReadFailed("read_error")
                    if not isinstance(job["steps"], list):
                        raise ReadFailed("read_error")
                    found.append((job["started_at"], job["id"], bool(job["steps"])))
    except (KeyError, TypeError) as exc:
        raise ReadFailed("read_error") from exc
    return sorted(found, reverse=True)


def inside(name) -> bool:
    """A relative path to a Python file that cannot leave the tree or pass for a flag."""
    return (isinstance(name, str) and name.endswith(".py") and not name.startswith(("/", "-"))
            and ".." not in Path(name).parts)


def is_finding(item) -> bool:
    return (isinstance(item, dict) and isinstance(item.get("test"), str) and inside(item["test"].split("::")[0])
            and item.get("shape") in SHAPES and isinstance(item.get("files"), list) and bool(item["files"])
            and all(inside(f) for f in item["files"]) and isinstance(item.get("since"), str) and bool(item["since"]))


def read_memory(options) -> dict:
    result = {"state": "ok", "open": [], "without_record": []}
    found = {}
    try:
        for started, job, ran in earlier_jobs(options.repo, options.branch, options.run_id, options.attempt):
            # No step: the job never got a runner, so it has no log and never will.
            log = fetch(f"repos/{options.repo}/actions/jobs/{job}/logs", gone="expired") if ran else ""
            lines = LOG_LINE.findall(log)
            if not lines:
                result["without_record"].append({"job": job, "started_at": started})
                continue
            try:
                record = json.loads(lines[-1])
                pr, unread, items = record["pr"], record["unread"], record["open"]
            except (ValueError, KeyError, TypeError) as exc:
                raise ReadFailed("read_error") from exc
            if type(pr) is not int:
                raise ReadFailed("read_error")
            if pr != options.pr:  # a branch name can come back
                continue
            if type(unread) is not bool or not isinstance(items, list):
                raise ReadFailed("read_error")
            found.update({i["test"]: i for i in items if is_finding(i)})  # the older one wins
            if not all(is_finding(i) for i in items):
                raise ReadFailed("read_error")
            if not unread:
                break
    except ReadFailed as exc:
        result["state"] = exc.args[0]
    result["open"] = list(found.values())
    return result


def excluded_item(rows: list, test: str) -> str | None:
    """The item of the row that leaves *test* or its file out; None when no row does."""
    path, *names = test.split("[")[0].split("::")
    for row in rows:
        # A named row counts in every file: the runner deselects by name.
        if (row.names[-1] in names) if row.names else (row.path == path):
            return exclusion_list.fields(row)[0].get("oi", "without item")
    return None


def in_tree(root: Path, name: str) -> bool:
    """False only when the file is not there; any other failure raises."""
    try:
        target = (root / name).resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError):
        return False
    if not target.is_relative_to(root):
        raise stability.Unusable(f"{name} leads out of {root}")
    return target.is_file()


def repeat(root: Path, selection: dict, group: list, options, taken: list) -> None:
    """Repeat one company and write what happened into each finding of *group*."""
    shape = group[0]["shape"]
    seen = [[] for _ in group]
    status, done = "green", 0
    while done < options.times and status == "green":
        result = stability.one_run(root, selection, "B1" if shape == "B" else shape,
                                   f"{options.head}:{done}", options, taken)
        if "failed" in result["tests"].values():  # whichever test it is, also in a repeat that did not finish
            status, done = "red", done + 1
        elif result["state"] != "done":
            status = "cut_off"
        else:
            done += 1
            for item, outcomes in zip(group, seen):
                name = item["test"]
                outcomes.append({o for n, o in result["tests"].items() if n == name or n.startswith(f"{name}::")})
    for item, outcomes in zip(group, seen):
        word = status
        if status == "green":
            if all("passed" in o for o in outcomes):
                word = "cleared"
            else:  # skipped, or there in one repeat and not in another, proves nothing
                word = "cut_off" if any(outcomes) else "removed"
        item.update(status=word, repeats=done)


def repeat_open(root: Path, options) -> list[dict]:
    """Every open finding with a ``status``."""
    if options.times < 1:
        raise stability.Unusable("--times must be at least 1")
    memory = json.loads(Path(options.open).read_text(encoding="utf-8"))
    items = memory.get("open") if isinstance(memory, dict) else None
    if not isinstance(items, list) or not all(is_finding(i) for i in items):
        raise stability.Unusable(f"{options.open}: no list of findings")
    profile = (root / stability.PROFILE).read_text(encoding="utf-8")  # also proves that --root is a tree
    exclusions = (root / stability.EXCLUSIONS).read_text(encoding="utf-8")
    rows = exclusion_list.parse_rows(exclusions)
    whole = set(exclusion_list.excluded_files(exclusions))
    serial = stability.serial_entries((root / stability.SERIAL).read_text(encoding="utf-8"))
    settings = {**stability.profile_settings(profile),
                "quarantine": exclusion_list.quarantine_expression(exclusions)}
    out, groups = [], {}
    for item in (dict(i) for i in items):
        out.append(item)
        oi = excluded_item(rows, item["test"])
        files = tuple(f for f in item["files"] if f not in whole and in_tree(root, f))
        if oi is not None:
            item.update(status="excluded", item=oi, repeats=0)
        elif not files:
            item.update(status="removed", repeats=0)
        else:
            groups.setdefault((item["shape"], files), []).append(item)
    taken = stability.taken_names(root)
    for (_, files), group in groups.items():
        selection = {"settings": settings, "files": list(files), "serial": {e.split("::")[0] for e in serial}}
        repeat(root, selection, group, options, taken)
    return out


def load(path: str) -> dict | None:
    """The object in *path*; None when the file is missing, cannot be read or is not an object."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"test_stability_memory: {path}: {exc}", file=sys.stderr)
        return None
    return data if isinstance(data, dict) else None


def new_findings(report: dict, head: str) -> tuple[list, bool]:
    """The rows of the report to remember, and whether one could not be taken over."""
    found, broken = [], False
    try:
        for row in report["rows"]:
            if row.get("verdict") == "broken" or (row.get("verdict") == "unstable" and row.get("load_only") is True):
                continue
            test, run = row["test"], row["runs"][0]
            files = [test.split("::")[0]] if run == "A" else report["files_run"]
            item = {"test": test, "shape": run[0], "files": files, "since": head}
            if run in stability.RUNS and is_finding(item):
                found.append(item)
            else:
                broken = True
    except (KeyError, TypeError, IndexError, AttributeError) as exc:
        print(f"test_stability_memory: report: {exc!r}", file=sys.stderr)
        broken = True
    return found, broken


def what_stays(options) -> tuple[dict, list]:
    """The record, and per finding (finding, what happened)."""
    memory = load(options.open)
    items = memory.get("open") if memory else None
    unread = not (memory and memory.get("state") == "ok" and isinstance(items, list))
    items = items if isinstance(items, list) else []
    unread = unread or not all(is_finding(i) for i in items)
    # With nothing open there was nothing to repeat: a missing file is then no news.
    again = load(options.again) if items or os.path.lexists(options.again) else None
    results = again.get("findings") if again and again.get("head") == options.head else None
    results = [r for r in results if is_finding(r)] if isinstance(results, list) else []
    by_key = {(r["test"], r["shape"], tuple(r["files"]), r["since"]): r for r in results}
    stays, happened = {}, []
    for item in (i for i in items if is_finding(i)):
        result = by_key.get((item["test"], item["shape"], tuple(item["files"]), item["since"]), {})
        status = result.get("status")
        if status not in (*CLOSED, "red"):  # no result and an unknown word close nothing
            status = "cut_off"
        happened.append((item, {**result, "status": status}))
        if status not in CLOSED:
            stays.setdefault(item["test"], item)
    if os.path.lexists(options.report):
        report = load(options.report)
        found, broken = new_findings(report, options.head) if report is not None else ([], True)
        unread = unread or broken
        for item in found:
            if item["test"] not in stays:
                stays[item["test"]] = item
                happened.append((item, {"status": "new"}))
    return {"pr": options.pr, "head": options.head, "unread": unread, "open": list(stays.values())}, happened


def table(record: dict, happened: list) -> str:
    out = ["### Test stability: open findings", ""]
    if record["unread"]:
        out += ["**The memory was not read whole.**", ""]
    if happened:
        out += ["| test | shape | since | what happened |", "|---|---|---|---|"]
    for item, result in happened:
        status, done = result["status"], result.get("repeats", 0)
        words = {"red": f"still red after {done}", "cut_off": f"cut_off after {done} of {REPEATS}",
                 "excluded": f"excluded {result.get('item')}"}.get(status, status)
        out.append(f"| {stability.cell(item['test'])} | {item['shape']} | {stability.cell(item['since'])} | "
                   f"{stability.cell(words)} |")
    out += ["", f"{REPEATS} repeats miss a test that fails 1 in 30 times in 36% of the cases.",
            "A rerun of the job repairs a `read_error`."]
    return "\n".join(out) + "\n"


def exit_of(record: dict, happened: list) -> int:
    if any(r["status"] == "red" for _, r in happened):  # a new finding says "new", so red is a repeat
        return 4
    return 3 if record["unread"] or any(r["status"] == "cut_off" for _, r in happened) else 0


def write(path: str, data: dict) -> None:
    Path(path).write_text(json.dumps(data, indent=2, allow_nan=False), encoding="utf-8")  # vnx-atomic-write: CI artifact


def parse(argv) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    read, again, record = (commands.add_parser(name) for name in ("read", "again", "record"))
    for flag in ("--repo", "--branch"):
        read.add_argument(flag, required=True)
    for flag in ("--pr", "--run-id", "--attempt"):
        read.add_argument(flag, required=True, type=int)
    again.add_argument("--root", default=".")
    again.add_argument("--head", required=True)
    again.add_argument("--open", required=True)
    again.add_argument("--times", type=int, default=REPEATS)
    again.add_argument("--budget-seconds", type=float, default=1800)
    record.add_argument("--pr", required=True, type=int)
    for flag in ("--head", "--report", "--open", "--again"):
        record.add_argument(flag, required=True)
    for command in (read, again, record):
        command.add_argument("--output", required=True)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    options = parse(argv)
    try:
        if options.command == "read":
            if not re.fullmatch(r"[\w-][\w.-]*/[\w-][\w.-]*", options.repo):
                raise stability.Unusable("--repo must be owner/name")
            memory = read_memory(options)
            write(options.output, memory)
            print(f"state {memory['state']}: {len(memory['open'])} open, "
                  f"{len(memory['without_record'])} job(s) without record")
        elif options.command == "again":
            options.deadline = time.monotonic() + options.budget_seconds
            options.load_seconds, options.load_processes = options.budget_seconds, os.cpu_count() or 1
            findings = repeat_open(Path(options.root).resolve(), options)
            write(options.output, {"head": options.head, "findings": findings})
            for item in findings:
                print(f"{item['status']} after {item['repeats']}: {stability.cell(item['test'])}")
            print(f"{len(findings)} finding(s) repeated or closed")
        else:
            record, happened = what_stays(options)
            write(options.output, record)
            text = table(record, happened)
            if happened or record["unread"]:
                stability.append_to(os.environ.get("GITHUB_STEP_SUMMARY"), text)
            print(text)
            print(MARK + json.dumps(record, separators=(",", ":"), allow_nan=False), flush=True)  # the last line
            return exit_of(record, happened)
    except (stability.Unusable, OSError, ValueError) as exc:
        print(f"test_stability_memory: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
