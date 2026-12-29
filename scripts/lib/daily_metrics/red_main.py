"""Tests that went red and then green on one commit of the default branch (FQ-6a).

``read`` lists the push runs per UTC day, keeps the reruns that ended in success and
names the failing tests from the job logs of the failed attempts. It writes nothing.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import date, timedelta
from typing import Any
from urllib.parse import quote

import secret_patterns
from daily_metrics.github_fetch import RunReader, RunReadFailure, parse_timestamp

# One call per day, one per earlier attempt, two or more per red one: 200 covers the 17
# reruns measured in two weeks, and stops a runaway read long before GitHub's hourly limit.
MAX_CALLS = 200
SEARCH_CAP = 1000  # GitHub lists at most this many runs of one search.
MESSAGE_LIMIT, LINE_LIMIT = 300, 10
WITHHELD = "(message withheld: it matched a secret pattern)"

_STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ?")
_HEADING = re.compile(r"=+ short test summary info =+")
_LAST = re.compile(r"(?:=+ )?(\d+ [a-z]+(?: [a-z]+)?(?:, \d+ [a-z]+(?: [a-z]+)?)*)"
                   r" in [\d.]+s(?: \([^)]*\))?(?: =+)?")
_NAMED = re.compile(r"(?:FAILED|ERROR) (\S+?\.py(?:::[^\[\s]+)*(?:\[.*?\])?)(?: - (.*))?")
_PLACE = re.compile(r"(?<![\w-])tests/[\w/.-]+\.py:\d+")


def one_line(text: str) -> str:
    printable = "".join(c if c.isprintable() else " " for c in text.replace("`", "'"))
    return " ".join(printable.split())[:MESSAGE_LIMIT]


def parse_log(text: str) -> tuple[dict[str, str], str | None]:
    """``({node id: message}, None)``, or ``({}, why this log names no test)``."""
    lines = [_STAMP.sub("", line) for line in text.splitlines()]
    start = max((i for i, line in enumerate(lines) if _HEADING.fullmatch(line)), default=None)
    if start is None:
        return {}, "no pytest summary"
    names: dict[str, str] = {}
    for line in lines[start + 1:]:
        last = _LAST.fullmatch(line)
        if last:
            break
        found = _NAMED.fullmatch(line)
        if found:
            message = found[2] or ""  # searched whole: a cut token matches no pattern
            names[found[1]] = WITHHELD if secret_patterns.find(message) else one_line(message)
    else:
        return {}, "the pytest summary has no last line"
    total = sum(int(n) for n in re.findall(r"(?:^|, )(\d+) (?:failed|errors?)(?=,|$)", last[1]))
    if not total or total != len(names):
        return {}, f"{len(names)} tests named, the last line counts {total}"
    return names, None


def places(text: str, node_id: str) -> list[str]:
    """The ``tests/...py:N`` places of a log, those in the file of ``node_id`` first."""
    own = node_id.split("::")[0] + ":"
    found = dict.fromkeys(p for p in _PLACE.findall(text) if ".." not in p)
    others = [p for p in found if not p.startswith(own)]
    return ([p for p in found if p.startswith(own)] + others)[:LINE_LIMIT]


def screened_id(node_id: str) -> str | None:
    """A secret in the parameter is replaced by a digest; one before it gives ``None``."""
    if not secret_patterns.find(node_id):
        return node_id
    case = node_id.split("[", 1)[0]
    if secret_patterns.find(case):
        return None
    return f"{case}[withheld-{hashlib.sha256(node_id.encode('utf-8')).hexdigest()[:12]}]"


class Reading:
    def __init__(self, reader: RunReader, repo: str):
        self.reader, self.repo = reader, repo
        self.findings: dict[tuple, dict[str, Any]] = {}
        self.counts: Counter = Counter()
        self.unknown: list[str] = []
        self.incomplete: list[str] = []
        self.rows: list[dict[str, Any]] = []
        self.branch = ""
        self.changed_since: list[dict[str, str]] = []
        self.newest: dict[str, str | None] = {}

    def newest_commit(self, ref: str, path: str) -> str | None:
        """The newest commit on ``ref`` that touched ``path``; ``None`` when none did."""
        endpoint = (f"repos/{self.repo}/commits?sha={quote(ref, safe='')}"
                    f"&path={quote(path)}&per_page=1")
        if endpoint not in self.newest:
            data = self.reader.download(endpoint)  # a JSON list, which ``read`` refuses
            try:
                rows = json.loads(data)
            except ValueError as exc:
                raise RunReadFailure("source_invalid") from exc
            sha = None
            if rows != []:
                first = rows[0] if isinstance(rows, list) else None
                sha = first.get("sha") if isinstance(first, dict) else None
                if not isinstance(sha, str) or not sha:
                    raise RunReadFailure("source_invalid")
            self.newest[endpoint] = sha
        return self.newest[endpoint]

    def held_back(self, finding: dict[str, Any]) -> bool:
        """True unless the test file is proven untouched since the red commit."""
        path, sha = finding["node_id"].split("::")[0], finding["sha"]
        try:
            red = self.newest_commit(sha, path)
            if red is None:
                raise RunReadFailure("source_invalid")
            now = self.newest_commit(self.branch, path)
        except RunReadFailure as exc:
            self.fail(f"commits of {path} for {sha}", str(exc))
            return True
        if now == red:
            return False
        self.counts["changed_since"] += 1
        self.changed_since.append({"node_id": finding["node_id"], "sha": sha,
                                   "newer": now[:12] if now else "gone"})
        return True

    def fail(self, what: str, reason: str) -> None:
        self.incomplete.append(f"{what}: {reason}")

    def day(self, branch: str, day: date) -> None:
        endpoint = (f"repos/{self.repo}/actions/runs?event=push&branch={quote(branch, safe='')}"
                    f"&created={day}")
        try:
            first = self.reader.read(["api", f"{endpoint}&per_page=100&page=1"])
        except RunReadFailure as exc:
            return self.fail(f"runs of {day}", str(exc))
        total = first.get("total_count")
        if type(total) is int and total > SEARCH_CAP:
            self.fail(f"runs of {day}", f"more than {SEARCH_CAP} runs")
            rows = [r for r in first.get("workflow_runs") or [] if isinstance(r, dict)]
        else:
            rows, error = self.reader.pages(endpoint, "workflow_runs", first=first)
            if error:
                self.fail(f"runs of {day}", error)
        for row in rows:
            self.run(row)

    def run(self, row: dict[str, Any]) -> None:
        attempts, run_id = row.get("run_attempt"), row.get("id")
        if type(attempts) is not int or type(run_id) is not int or attempts < 1:
            return self.fail("a run", "source_invalid")
        self.rows.append(row)
        if attempts == 1:
            return
        last = row.get("conclusion")
        if last != "success":
            self.counts["still_red" if last == "failure" else str(last or "unfinished")] += 1
            return
        for number in range(1, attempts):
            try:
                self.attempt(row, number)
            except RunReadFailure as exc:
                self.fail(f"run {run_id} attempt {number}", str(exc))

    def attempt(self, row: dict[str, Any], number: int) -> None:
        base = f"repos/{self.repo}/actions/runs/{row['id']}/attempts/{number}"
        conclusion = self.reader.read(["api", base]).get("conclusion")
        if conclusion != "failure":
            if conclusion != "success":
                self.counts[str(conclusion or "unknown")] += 1
            return
        url = f"https://github.com/{self.repo}/actions/runs/{row['id']}/attempts/{number}"
        jobs, error = self.reader.pages(f"{base}/jobs", "jobs")
        if error:
            self.fail(f"jobs of {url}", error)
        summaries, problems = 0, []
        for job in (j for j in jobs if j.get("conclusion") == "failure"):
            data = self.reader.download(f"repos/{self.repo}/actions/jobs/{job['id']}/logs")
            log = data.decode("utf-8", "replace")
            names, problem = parse_log(log)
            text = "\n".join(_STAMP.sub("", line) for line in log.splitlines())
            shard = str(job.get("name") or "unknown")  # screened before one_line cuts it
            shard = "withheld" if secret_patterns.find(shard) else one_line(shard)
            cases = {screened_id(name): message for name, message in names.items()}
            if None in cases:
                del cases[None]
                problems.append(f"{url} job {job['id']}: a test name matched a secret pattern")
            for node_id, message in cases.items():
                self.findings.setdefault((node_id, row["id"], number), {
                    "node_id": node_id, "run_id": row["id"], "attempt": number, "url": url,
                    "sha": str(row.get("head_sha") or "unknown")[:12],
                    "shard": shard, "message": message,
                    "lines": [p for p in places(text, node_id) if not secret_patterns.find(p)]})
            summaries += bool(names)
            if problem and problem != "no pytest summary":
                problems.append(f"{url} job {job['id']}: {problem}")
        if not problems and not summaries and not error:
            problems.append(f"{url}: no pytest summary in a failed job")
        self.unknown += problems
        if problems:
            self.counts["unknown"] += len(problems)


    def to_repeat(self, workflows: set[str]) -> list[dict[str, Any]]:
        """Red first attempts of ``workflows`` with a newer green run, oldest first."""
        green: dict[int, Any] = {}
        red = {}  # keyed (time, id): the order, and one entry per run
        for row in self.rows:
            conclusion = row.get("conclusion")
            if conclusion not in ("success", "failure"):
                continue
            workflow, made = row.get("workflow_id"), parse_timestamp(row.get("created_at"))
            if type(workflow) is not int or made is None:
                self.fail(f"run {row['id']}", "no workflow or time, not weighed for a rerun")
            elif conclusion == "success":
                green[workflow] = max(made, green.get(workflow, made))
            elif row["run_attempt"] == 1:
                red[made, row["id"]] = (workflow, row)
        runs = []
        for (made, run_id), (workflow, row) in sorted(red.items()):
            if workflow not in green or green[workflow] <= made:
                continue
            name = row.get("name")
            if not isinstance(name, str) or not name.strip():
                self.fail(f"run {run_id}", "no workflow name, not started")
            elif name.strip() in workflows:
                runs.append({"run_id": run_id, "sha": str(row.get("head_sha") or "unknown")[:12],
                             "url": f"https://github.com/{self.repo}/actions/runs/{run_id}"})
        return runs


def read(reader: RunReader, since: date, today: date) -> Reading:
    """Raises ``RunReadFailure`` only when the repository itself cannot be read."""
    info = reader.read(["repo", "view", "--json", "nameWithOwner,defaultBranchRef"])
    repo, branch = info.get("nameWithOwner"), (info.get("defaultBranchRef") or {}).get("name")
    if not (isinstance(repo, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", repo)
            and isinstance(branch, str) and branch):
        raise RunReadFailure("source_invalid")
    reading = Reading(reader, repo)
    reading.branch = branch
    for offset in range((today - since).days + 1):
        if reader.stopped:
            reading.fail("the later days", reader.stopped)
            break
        reading.day(branch, since + timedelta(days=offset))
    return reading
