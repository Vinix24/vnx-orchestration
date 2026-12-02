"""ADR-097 M9: ci_run/1 records for the local PR gates of seocrawler-v2 and mission-control.

Read only. The readers follow the M8 field table (dlv-b2554f35c3d4-fields.tsv): an
invocation becomes a record only when its terminal verdict, repository, PR and head are
positive evidence. Everything the gate does not emit (attempt number, queue, critical
path, retry history) is ``local_gate_unmapped``; nothing is guessed from file order,
mtime or the current checkout head.
"""
import json
import re
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from xml.parsers import expat

from daily_metrics import days
from daily_metrics.github_fetch import parse_timestamp
from daily_metrics.sources.ci_junit import Unreadable, verified_root
from daily_metrics.sources.ci_runs import LOCAL_GATE, REPOSITORY, append_records, wrapper
from health_beacon import HealthBeacon
from vnx_paths import resolve_central_data_dir

LOCAL_GATE_PROJECTS = ("seocrawler-v2", "mission-control")
UNMAPPED = "local_gate_unmapped"
SHA = r"[0-9a-f]{40}"
HEAD_LINES = 12

SEO_HEADER = re.compile(r"^profile=(\w+)\s+label=(\S+)\s+sha=([0-9a-f]{7,40})\s+utc=(\d{8}T\d{6}Z)\b")
SEO_STATUS = re.compile(rf"^commit-status gepost: local-ci-gate=\w+ op ({SHA}) \(({REPOSITORY})\)")
SEO_VERDICT = re.compile(r"^GATE: (GREEN|RED) \(full profile\)")
SEO_PHASE = re.compile(r"^fase \d+ \([^)]*\): (\S+)\s*$")
REVIEW_PR = re.compile(r"^# External review\W+PR #(\d+)\b")
REVIEW_FIELD = re.compile(r"^- (repo|head): `([^`]+)`")
MC_HEADER = re.compile(rf"^repo=({REPOSITORY}) pr=(\d+) sha=({SHA}) branch=\S* ts=(\d{{4}}-\d\d-\d\dT\d\d-\d\d-\d\dZ)\s*$")
MC_VERDICT = re.compile(r"^(?:✅ GROEN|❌ ROOD)\b")
MC_END = re.compile(r"^gate-rc=(\d+) einde (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)\s*$")


def _read(path):
    """Text of a log, or None when unreadable (the caller counts that, never ignores it)."""
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _stamp(compact):
    """Header timestamps use ``-`` or compact forms; return a UTC datetime or None."""
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y-%m-%dT%H-%M-%SZ"):
        try:
            return datetime.strptime(compact, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def checkout_roots(project_root, issues):
    """The main checkout plus every registered git worktree; gate logs live in each."""
    roots = [Path(project_root)]
    try:
        done = subprocess.run(["git", "-C", str(project_root), "worktree", "list", "--porcelain"],
                              capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        issues.append(f"source_missing: git worktree list failed: {type(exc).__name__}")
        return roots
    if done.returncode != 0:
        issues.append("source_missing: git worktree list exited non-zero")
        return roots
    for line in done.stdout.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
            if path.is_dir() and path not in roots:
                roots.append(path)
    return roots


def nodeid_of(classname, name):
    """The gate's own test id rule (local_ci_check_known_failures.nodeid_of)."""
    parts = classname.split(".")
    if parts and parts[-1][:1].isupper():
        return "/".join(parts[:-1]) + ".py::" + parts[-1] + "::" + name
    return "/".join(parts) + ".py::" + name


def junit_failures(path):
    """Failure/error ids of one JUnit file whose declared counts are accounted for, else None."""
    try:
        root = verified_root(Path(path).read_bytes())
    except (OSError, ET.ParseError, expat.ExpatError, Unreadable):
        return None
    cases = list(root.iter("testcase"))
    if not cases:
        return None
    failed = set()
    for case in cases:
        if case.find("failure") is not None or case.find("error") is not None:
            failed.add(nodeid_of(case.get("classname", ""), case.get("name", "")))
    return failed


def seo_failed_tests(log, text):
    """Union over every expected main-suite phase XML of this invocation; None if any is missing."""
    phases = [Path(m.group(1)).name for m in map(SEO_PHASE.match, text.splitlines()) if m]
    names = phases or [log.name[:-len(".log")] + "_junit.xml"]
    failed = set()
    for name in names:
        part = junit_failures(log.parent / name)
        if part is None:
            return None
        failed |= part
    return sorted(failed)


def review_index(roots):
    """(repo casefold, full head) -> set of PR numbers from retained external-review metadata."""
    index = {}
    for root in roots:
        for path in sorted((root / "claudedocs" / "reviews").glob("pr-*.md")):
            try:
                with open(path, encoding="utf-8", errors="replace") as source:
                    head_lines = [source.readline() for _ in range(HEAD_LINES)]
            except OSError:
                continue
            pr, fields = None, {}
            for line in head_lines:
                if pr is None and (m := REVIEW_PR.match(line)):
                    pr = int(m.group(1))
                if m := REVIEW_FIELD.match(line):
                    fields.setdefault(m.group(1), m.group(2))
            if pr and re.fullmatch(SHA, fields.get("head", "")) and fields.get("repo"):
                index.setdefault((fields["repo"].casefold(), fields["head"]), set()).add(pr)
    return index


def seo_candidates(roots):
    return sorted(p for root in roots for p in (root / "claudedocs" / "local_ci_evidence").glob("local_ci_full_*.log"))


def seo_invocation(project_id, log, prs, window, counts):
    """One invocation or None; every None path is counted in ``counts`` with its reason."""
    text = _read(log)
    if text is None:
        counts["unreadable"] = counts.get("unreadable", 0) + 1
        return None
    lines = text.splitlines()
    header = next((m for m in map(SEO_HEADER.match, lines[:HEAD_LINES]) if m), None)
    start = _stamp(header.group(4)) if header else None
    if header is None or header.group(1) != "full" or start is None:
        counts["no_header"] = counts.get("no_header", 0) + 1
        return None
    if not window[0] <= start.date() <= window[1]:
        return None
    counts["seen"] += 1
    status = next((m for m in map(SEO_STATUS.match, lines[:HEAD_LINES]) if m), None)
    cwd = next((line[4:].strip() for line in lines[:HEAD_LINES] if line.startswith("cwd=")), "")
    verdicts = [m for m in map(SEO_VERDICT.match, lines) if m]
    if not verdicts:
        counts["no_terminal_verdict"] = counts.get("no_terminal_verdict", 0) + 1
        return None
    if status is None or not status.group(1).startswith(header.group(3)):
        counts["unresolved_head"] = counts.get("unresolved_head", 0) + 1
        return None
    sha, repo = status.group(1), status.group(2)
    found = prs.get((repo.casefold(), sha), set())
    if len(found) != 1:
        reason = "ambiguous_pr" if found else "unlinked"
        counts[reason] = counts.get(reason, 0) + 1
        return None
    failed = seo_failed_tests(log, text)
    return dict(key=f"local:{project_id}:{repo}:full:{header.group(4)}:{sha}:{header.group(2)}:{cwd}",
                repo=repo, pr=next(iter(found)), sha=sha, start=start, source=str(log),
                conclusion="success" if verdicts[-1].group(1) == "GREEN" else "failure",
                failed_tests=failed, wall=None)


def mc_candidates(roots):
    return sorted(p for root in roots for p in (root / ".vnx-data" / "gate-runs").glob("*.log"))


def mc_end_markers(reports_dir, issues):
    """header tuple -> (rc, end UTC) from outer logs that hold exactly one invocation header."""
    markers = {}
    try:
        outer = sorted(Path(reports_dir).glob("*.log"))
    except OSError:
        issues.append("source_missing: outer log directory unreadable")
        return markers
    for path in outer:
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"gate-rc=" not in raw:
            continue
        lines = raw.decode("utf-8", errors="replace").splitlines()
        headers = [(i, m) for i, line in enumerate(lines) if (m := MC_HEADER.match(line))]
        ends = [(i, m) for i, line in enumerate(lines) if (m := MC_END.match(line))]
        if len({h.groups() for _, h in headers}) != 1 or not ends or ends[-1][0] < headers[0][0]:
            continue
        end = parse_timestamp(ends[-1][1].group(2))
        if end is not None:
            markers.setdefault(headers[0][1].groups(), (ends[-1][1].group(1), end))
    return markers


def mc_invocation(project_id, log, markers, window, counts):
    text = _read(log)
    if text is None:
        counts["unreadable"] = counts.get("unreadable", 0) + 1
        return None
    lines = text.splitlines()
    header = next((m for m in map(MC_HEADER.match, lines[:HEAD_LINES]) if m), None)
    start = _stamp(header.group(4)) if header else None
    if header is None or start is None:
        counts["no_header"] = counts.get("no_header", 0) + 1
        return None
    if not window[0] <= start.date() <= window[1]:
        return None
    counts["seen"] += 1
    verdicts = [line for line in lines if MC_VERDICT.match(line)]
    if not verdicts:
        counts["no_terminal_verdict"] = counts.get("no_terminal_verdict", 0) + 1
        return None
    repo, pr, sha, ts = header.groups()
    marker = markers.get(header.groups())
    wall = (marker[1] - start).total_seconds() if marker else None
    return dict(key=f"local:{project_id}:gate_report:{repo}:pr{pr}:{sha}:{ts}",
                repo=repo, pr=int(pr), sha=sha, start=start, source=str(log),
                conclusion="success" if verdicts[-1].startswith("✅") else "failure",
                failed_tests=None, wall=wall if wall is not None and wall >= 0 else None)


def make_local_record(project_id, inv, now):
    """A complete ci_run/1 record for one invocation (all six wrappers present)."""
    source = inv["source"]
    wall = wrapper(source + " gate_report start/end markers", inv["wall"]) if inv["wall"] is not None \
        else wrapper(source, reason=UNMAPPED)
    tests = wrapper(source + " main-suite JUnit", inv["failed_tests"]) if inv["failed_tests"] is not None \
        else wrapper(source, reason=UNMAPPED)
    return dict(schema="ci_run/1", gate=LOCAL_GATE, project_id=project_id, repository=inv["repo"],
                pr_id=inv["pr"], pr_id_unknown_reason=None, head_sha=inv["sha"], run_id=inv["key"],
                run_attempt=None, run_attempt_unknown_reason=UNMAPPED, event="pull_request",
                status="completed", run_started_at=inv["start"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                day=inv["start"].date().isoformat(), collected_at=now.isoformat(),
                wall_seconds=wall, queue_seconds=wrapper(source, reason=UNMAPPED),
                critical_path_job=wrapper(source, reason=UNMAPPED),
                conclusion=wrapper(source + " terminal verdict", inv["conclusion"]),
                failed_tests=tests, retry_pass_tests=wrapper(source, reason=UNMAPPED))


def _signature(inv):
    return json.dumps([inv["conclusion"], inv["failed_tests"]], sort_keys=True)


def read_invocations(project_id, project_root, from_day, to_day, reports_dir):
    """``(invocations by key, counts, issues)`` for the window; conflicts yield no record."""
    issues, counts = [], {"seen": 0}
    roots = checkout_roots(project_root, issues)
    window = (from_day, to_day)
    found, conflicts = {}, set()
    if project_id == "seocrawler-v2":
        prs = review_index(roots)
        reader = lambda log: seo_invocation(project_id, log, prs, window, counts)
        logs = seo_candidates(roots)
    elif project_id == "mission-control":
        markers = mc_end_markers(reports_dir, issues)
        reader = lambda log: mc_invocation(project_id, log, markers, window, counts)
        logs = mc_candidates(roots)
    else:
        raise ValueError(f"no local gate reader for {project_id}")
    for log in logs:
        inv = reader(log)
        if inv is None:
            continue
        old = found.get(inv["key"])
        if old is None:
            found[inv["key"]] = inv
        elif _signature(old) != _signature(inv):
            conflicts.add(inv["key"])
        else:
            counts["duplicate_copies"] = counts.get("duplicate_copies", 0) + 1
    for key in conflicts:
        del found[key]
        issues.append(f"source_invalid: conflicting copies of invocation {key}")
    counts["conflict"] = len(conflicts)
    if counts.get("unreadable"):
        issues.append(f"source_invalid: {counts['unreadable']} unreadable gate log(s)")
    return found, counts, issues


def write_local_runs(project_id, from_day, to_day, *, now, project_root, state_dir=None,
                     reports_dir=None, beacon=True):
    """Read one project's local gate logs and append its records; return coverage."""
    central = resolve_central_data_dir(project_id)
    state = Path(state_dir) if state_dir is not None else central / "state"
    if now.utcoffset() is None or from_day > to_day or not days.is_settled(to_day, now):
        raise ValueError("local gate runs require an aware clock and settled UTC days")
    reports = Path(reports_dir) if reports_dir is not None else central / "unified_reports"
    found, counts, issues = read_invocations(project_id, project_root, from_day, to_day, reports)
    records = [make_local_record(project_id, inv, now) for inv in found.values()]
    known = {name: sum(1 for r in records if r[name]["unknown_reason"] is None)
             for name in ("wall_seconds", "queue_seconds", "critical_path_job", "conclusion",
                          "failed_tests", "retry_pass_tests")}
    result = dict(project_id=project_id, gate=LOCAL_GATE, range=[from_day.isoformat(), to_day.isoformat()],
                  coverage="incomplete" if issues else "complete", invocations_seen=counts["seen"],
                  skipped={k: v for k, v in counts.items() if k != "seen" and v},
                  records=len(records), known_fields=known, issues=issues,
                  reason="source_invalid" if issues else None)
    result["written"] = append_records(state / "ci_runs.ndjson", records)
    if beacon:
        HealthBeacon(state.parent, "ci_runs", 36 * 3600).heartbeat_strict("fail" if issues else "ok", result)
    return result

