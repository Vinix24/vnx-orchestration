"""ADR-097 M3b: failed and retry-pass test ids from each attempt's own JUnit artifact.

No collect(ctx): ``ci_runs.write_runs`` calls this reader inside its one call budget.
GitHub's artifact listing is per run and carries no attempt number. An artifact belongs
to an attempt only when its run id and head match and it was created between that
attempt's ``run_started_at`` and ``updated_at``; anything less is unverified. Zips are
read in memory and never extracted.
"""
import io
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass
from urllib.parse import quote
from xml.etree import ElementTree
from xml.parsers import expat

from daily_metrics.github_fetch import RunReadFailure, parse_timestamp

STOP_REASONS = ("rate_limited", "call_budget_exhausted")
MAX_XML_BYTES = 200 * 1024 * 1024
COUNT_TAGS = (("failures", "failure"), ("errors", "error"), ("skipped", "skipped"))
PYTEST_TEARDOWN = "failed on teardown with"
RETRY_MARKERS = frozenset({"flakyFailure", "flakyError", "rerunFailure", "rerunError"})
CASE_CHILDREN = RETRY_MARKERS | {"failure", "error", "skipped", "properties", "system-out", "system-err"}


@dataclass(frozen=True)
class Observation:
    """One attempt's JUnit. A non-null ``reason`` means the id sets prove nothing."""

    head: str
    source: str
    reason: str | None = None
    failed: frozenset = frozenset()
    passed: frozenset = frozenset()
    marked: frozenset = frozenset()


class _Unreadable(ValueError):
    pass


def _refuse_doctype(*_args):
    raise _Unreadable("DOCTYPE is not accepted")


def _parse_xml(data):
    guard = expat.ParserCreate()
    guard.StartDoctypeDeclHandler = _refuse_doctype
    guard.Parse(data, True)
    root = ElementTree.fromstring(data)
    if root.tag not in ("testsuites", "testsuite"):
        raise _Unreadable(f"unsupported root element {root.tag!r}")
    return root


def _suite_outcomes(suite):
    """The counts this suite's own direct testcases account for."""
    cases = suite.findall("testcase")
    found = {name: sum(case.find(tag) is not None for case in cases)
             for name, tag in COUNT_TAGS}
    # pytest counts outcomes, not elements, around a teardown error (junitxml.py). After a
    # passed or skipped call, one element stands for two tests. After a failed call, it
    # writes a second element for the same test and counts the two once.
    # Retry markers are no outcome: in fixtures/junit, pytest-rerunfailures (rerunFailure)
    # and vitest (flakyFailure) count such a testcase once and not under failures or errors.
    failed, extra = Counter(), 0
    for case in cases:
        if case.find("failure") is not None:
            failed[case.get("classname"), case.get("file"), case.get("name")] += 1
    for case in cases:
        if case.find("failure") is None and any(
                (error.get("message") or "").startswith(PYTEST_TEARDOWN) for error in case.findall("error")):
            key = case.get("classname"), case.get("file"), case.get("name")
            extra += -1 if failed[key] else 1
            failed[key] -= bool(failed[key])
    return {"tests": len(cases) + extra, **found}


def _check_counts(element):
    """A declared count that the testcases do not account for is not a complete observation."""
    if element.find("failure") is not None or element.find("error") is not None:
        raise _Unreadable("suite-level failure has no testcase identity")
    suites = [element] if element.tag == "testsuite" else list(element.iter("testsuite"))
    accounted = Counter()
    for suite in suites:
        accounted.update(_suite_outcomes(suite))
    mismatches = []
    for name in ("tests", *(name for name, _ in COUNT_TAGS)):
        text = element.get(name)
        if text is None:
            continue
        if not text.isdecimal():
            raise _Unreadable(f"invalid suite count {name}={text!r}")
        if int(text) != accounted[name]:
            mismatches.append(f"{name} declared={int(text)} accounted={accounted[name]}")
    if mismatches:
        raise _Unreadable(f"{element.tag} {element.get('name')!r:.60}: {', '.join(mismatches)}")


def _case_result(case):
    """``(test id, outcome, has retry marker)`` for one testcase element."""
    name, owner = case.get("name"), case.get("classname") or case.get("file")
    if not name or not owner:
        raise _Unreadable("testcase without a stable identity")
    tags = {child.tag for child in case}
    if tags - CASE_CHILDREN:
        raise _Unreadable(f"unsupported testcase result {sorted(tags - CASE_CHILDREN)}")
    outcome = "failed" if tags & {"failure", "error"} else "skipped" if "skipped" in tags else "passed"
    return f"{owner}::{name}", outcome, bool(tags & RETRY_MARKERS)


Unreadable = _Unreadable


def verified_root(data):
    """Root of one JUnit file whose declared counts every suite accounts for; raises ``Unreadable``."""
    root = _parse_xml(data)
    for suite in root.iter():
        if suite.tag in ("testsuites", "testsuite"):
            _check_counts(suite)
    return root


def parse_junit_zip(blob):
    """``(failed, passed, marked, files)`` over every XML file; raises on anything unproven."""
    outcomes, marked = {}, set()
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        files = sorted((i for i in archive.infolist()
                        if not i.is_dir() and i.filename.lower().endswith(".xml")),
                       key=lambda i: i.filename)
        if sum(i.file_size for i in files) > MAX_XML_BYTES:
            raise _Unreadable("JUnit XML exceeds the size limit")
        for info in files:
            root = verified_root(archive.read(info))
            for case in root.iter("testcase"):
                ident, outcome, retried = _case_result(case)
                outcomes.setdefault(ident, set()).add(outcome)
                if retried:
                    marked.add(ident)
    if not outcomes:
        raise _Unreadable("no testcase in any XML file")
    failed = frozenset(i for i, seen in outcomes.items() if "failed" in seen)
    passed = frozenset(i for i, seen in outcomes.items() if seen == {"passed"})
    return failed, passed, frozenset(marked) & passed, [i.filename for i in files]


def _select_artifact(rows, name, row):
    """``(artifact, None)`` only when exactly one is provably this attempt's, else a reason."""
    if not all(isinstance(item.get("name"), str) for item in rows):
        return None, "source_invalid"
    named = [item for item in rows if item["name"] == name]
    if not named:
        return None, "junit_artifact_missing"
    start, end = parse_timestamp(row.get("run_started_at")), parse_timestamp(row.get("updated_at"))
    if start is None or end is None or end < start:
        return None, "junit_attempt_unverified"
    matches = []
    for item in named:
        run, created = item.get("workflow_run"), parse_timestamp(item.get("created_at"))
        if (created is None or not isinstance(run, dict) or run.get("id") != row["id"]
                or run.get("head_sha") != row.get("head_sha")):
            return None, "junit_attempt_unverified"
        if start <= created <= end:
            matches.append(item)
    if len(matches) != 1:
        return None, "junit_attempt_unverified"
    return matches[0], None


class JUnitReader:
    """One night: run listings and attempt observations are read at most once when they succeed.

    A budget or rate-limit stop raises ``RunReadFailure``; every other failure is an
    ``Observation`` or wrapper carrying its unknown reason.
    """

    def __init__(self, reader, repo, project, artifact, existing):
        self.reader, self.repo, self.project = reader, repo, project
        self.artifact, self.existing = artifact, existing
        self.listings, self.observed = {}, {}

    def _listing(self, run_id):
        if run_id not in self.listings:
            endpoint = f"repos/{self.repo}/actions/runs/{run_id}/artifacts?name={quote(self.artifact, safe='')}"
            rows, error = self.reader.pages(endpoint, "artifacts")
            if error:
                raise RunReadFailure(error)
            self.listings[run_id] = rows
        return self.listings[run_id]

    def observe(self, row):
        key = (row["id"], row["run_attempt"])
        source = (f"repos/{self.repo}/actions/runs/{key[0]}/attempts/{key[1]} "
                  f"artifact={self.artifact!r}")
        head = row.get("head_sha")
        try:
            item, reason = _select_artifact(self._listing(row["id"]), self.artifact, row)
            if reason:
                result = Observation(head, source, reason)
            else:
                source += f" artifact_id={item['id']}"
                result = self._download(item, head, source)
        except RunReadFailure as exc:
            if str(exc) in STOP_REASONS:
                raise
            result = Observation(head, source + " listing", str(exc))
        self.observed[key] = result
        return result

    def _download(self, item, head, source):
        if item.get("expired") is not False:
            return Observation(head, source + " expired or expiry unknown", "junit_unreadable")
        try:
            blob = self.reader.download(f"repos/{self.repo}/actions/artifacts/{item['id']}/zip")
            failed, passed, marked, files = parse_junit_zip(blob)
        except RunReadFailure as exc:
            if str(exc) in STOP_REASONS:
                raise
            return Observation(head, source + " download failed", "junit_unreadable")
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError,
                ElementTree.ParseError, expat.ExpatError, LookupError, ValueError) as exc:
            return Observation(head, f"{source} {type(exc).__name__}: {str(exc)[:160]}", "junit_unreadable")
        return Observation(head, f"{source} files={files}", None, failed, passed, marked)

    def _earlier(self, row, number):
        """``(failed ids or None, source)`` of one earlier attempt on the same run and head."""
        head, cached = row.get("head_sha"), self.observed.get((row["id"], number))
        if cached is not None and cached.head == head:
            return (None if cached.reason else cached.failed), cached.source
        saved = self.existing.get((self.repo, self.project, row["id"], number))
        if saved is not None and saved["head_sha"] == head and saved["failed_tests"]["value"] is not None:
            return frozenset(saved["failed_tests"]["value"]), f"ledger: {saved['failed_tests']['source']}"
        endpoint = f"repos/{self.repo}/actions/runs/{row['id']}/attempts/{number}"
        try:
            earlier = self.reader.read(["api", endpoint])
        except RunReadFailure as exc:
            if str(exc) in STOP_REASONS:
                raise
            return None, f"{endpoint} {exc}"
        repository = earlier.get("repository")
        ended = parse_timestamp(earlier.get("updated_at"))
        started = parse_timestamp(row.get("run_started_at"))
        if (earlier.get("id") != row["id"] or earlier.get("run_attempt") != number
                or earlier.get("head_sha") != head or earlier.get("status") != "completed"
                or not isinstance(repository, dict) or repository.get("full_name") != self.repo
                or ended is None or started is None or ended > started):
            return None, f"{endpoint} unproven attempt identity or window"
        seen = self.observe(earlier)
        return (None if seen.reason else seen.failed), seen.source

    def fields(self, row):
        """The ``failed_tests`` and ``retry_pass_tests`` wrappers of one attempt."""
        current = self.observe(row)
        if current.reason:
            unknown = {"value": None, "source": current.source, "unknown_reason": current.reason}
            return unknown, dict(unknown)
        failed = {"value": sorted(current.failed), "source": current.source, "unknown_reason": None}
        retried, sources, complete = set(current.marked), [current.source], True
        for number in range(1, row["run_attempt"]):
            earlier, source = self._earlier(row, number)
            sources.append(f"earlier attempt {number}: {source}")
            if earlier is None:
                complete = False
            else:
                retried |= earlier & current.passed
        retry = {"value": sorted(retried), "source": "; ".join(sources), "unknown_reason": None}
        if not complete:
            retry = {"value": None, "source": f"{retry['source']}; observed={sorted(retried)}",
                     "unknown_reason": "retry_history_unavailable"}
        return failed, retry
