"""track_closeout.py — read-only check whether a track is complete (CG-1).

``vnx objective closeout <track>`` runs six checks, each ``pass``, ``fail`` or ``unmeasured``:
1 deliverables, 2 pull requests, 3 ``VNX CI`` on main, 4 open items, 5 done-when commands
(``track_done_when``), 6 ``track_closeout_review``. Only ``--run-commands`` runs them, only ``--stage-review`` writes.
``unmeasured`` is a source that could not be read (GitHub unreachable, a missing file) or a
track with nothing recorded; it is never a pass. Every read is scoped by ``project_id`` (ADR-007).

Exit codes: 0 all pass, 1 at least one fail, 2 no fail but something unmeasured, 3 unknown track.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import objective_reconcile
import plan_gate_enforcement
import schema_manifest
import track_closeout_review
import track_done_when
import tracks as tracks_lib
from coordination_db import TERMINAL_DISPATCH_STATES
from gate_findings_bridge import PHANTOM_FINDING_RE
from track_reconciler import _parse_pr_numbers

PASS, FAIL, UNMEASURED = "pass", "fail", "unmeasured"
EXIT_PASS, EXIT_FAIL, EXIT_UNMEASURED, EXIT_UNKNOWN_TRACK = 0, 1, 2, 3

CI_WORKFLOW = "VNX CI"
CI_BRANCH = "main"
_CI_RUN_LIMIT = 100
_NOTHING_RECORDED = "nothing was recorded"

# The terminal dispatch states come from coordination_db. A failed delivery is a
# terminal-ish state that is not in that set; a round can still settle it.
_COMPLETED = "completed"
_WITHDRAWN = "withdrawn"
_FAILED_STATES = (TERMINAL_DISPATCH_STATES - {_COMPLETED, _WITHDRAWN}) | {"failed", "failed_delivery", "timed_out"}

_LETTER_ROUND = re.compile(r"^[a-z]$")
_OI_DONE = frozenset({"done", "wontfix"})
_OI_DEFERRED = "deferred"
_OI_OPEN = "open"
_OPEN_TRACK_PHASE_CLOSED = "done"

Finding = Dict[str, str]
Check = Dict[str, Any]


class CloseoutError(Exception):
    """A source of the closeout could not be opened at all."""


def _finding(status: str, ref: str, detail: str) -> Finding:
    return {"status": status, "id": ref, "detail": detail}


def _check(name: str, findings: List[Finding], empty_detail: str = _NOTHING_RECORDED) -> Check:
    """Roll findings up: fail beats unmeasured beats pass; no finding is unmeasured."""
    if not findings:
        findings = [_finding(UNMEASURED, "-", empty_detail)]
    statuses = {f["status"] for f in findings}
    status = FAIL if FAIL in statuses else UNMEASURED if UNMEASURED in statuses else PASS
    return {"name": name, "status": status, "findings": findings}


def _connect_readonly(state_dir: Path) -> sqlite3.Connection:
    db = Path(state_dir) / tracks_lib.DB_FILENAME
    try:
        present = db.is_file()
    except OSError as exc:
        raise CloseoutError(f"store {db} cannot be read: {exc}") from exc
    if not present:
        raise CloseoutError(f"no store at {db}")
    # A read-only open of a WAL store with no -wal/-shm beside it would create both. With
    # neither file there is no un-checkpointed WAL to read, so an immutable open sees all of it
    # and writes nothing; with them present, mode=ro leaves them as they are.
    wal_files = (db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"))
    mode = "mode=ro" if any(f.exists() for f in wal_files) else "immutable=1"
    try:
        conn = sqlite3.connect(f"file:{db}?{mode}", uri=True, timeout=10.0)
    except sqlite3.Error as exc:
        raise CloseoutError(f"store {db} cannot be opened: {exc}") from exc
    conn.row_factory = sqlite3.Row
    return conn


def _has_col(conn: sqlite3.Connection, table: str, col: str) -> bool:
    return any(r[1] == col for r in conn.execute(f"PRAGMA table_info('{table}')"))


# 1. deliverables
def _is_round_member(root_id: str, other_id: str) -> bool:
    if schema_manifest.is_round_of(root_id, other_id):
        return True
    prefix = root_id + "-"
    return other_id.startswith(prefix) and bool(_LETTER_ROUND.match(other_id[len(prefix):]))


def _withdraw_reason(conn: sqlite3.Connection, project_id: str, dispatch_id: str) -> Optional[str]:
    """The non-empty reason of the withdraw event, or None when there is none."""
    sql = ("SELECT reason FROM coordination_events WHERE entity_id = ? "
           "AND event_type = 'deliverable_withdrawn'")
    params: Tuple[Any, ...] = (dispatch_id,)
    if _has_col(conn, "coordination_events", "project_id"):
        sql += " AND project_id = ?"
        params += (project_id,)
    for row in conn.execute(sql + " ORDER BY id DESC", params):
        reason = (row["reason"] or "").strip()
        if reason:
            return reason
    return None


def _judge_deliverable(
    conn: sqlite3.Connection, project_id: str, root: sqlite3.Row, rounds: List[sqlite3.Row],
) -> Finding:
    ref, state = root["dispatch_id"], root["state"]
    if state == _COMPLETED:
        return _finding(PASS, ref, "completed")
    if state == _WITHDRAWN:
        reason = _withdraw_reason(conn, project_id, ref)
        if reason:
            return _finding(PASS, ref, f"withdrawn: {reason}")
        return _finding(FAIL, ref, "withdrawn without a reason")
    if state in _FAILED_STATES:
        later = [r for r in rounds if r["id"] > root["id"] and r["state"] == _COMPLETED]
        if later:
            return _finding(PASS, ref, f"{state}, settled by completed round {later[0]['dispatch_id']}")
        return _finding(FAIL, ref, f"{state}, no later round completed")
    return _finding(FAIL, ref, f"not completed (state {state!r})")


def check_deliverables(conn: sqlite3.Connection, project_id: str, track_id: str) -> Check:
    roots = conn.execute(
        "SELECT id, dispatch_id, state FROM dispatches WHERE project_id = ? AND track = ? "
        "AND output_ref IS NOT NULL AND output_ref != '' ORDER BY id",
        (project_id, track_id),
    ).fetchall()
    candidates = conn.execute(
        "SELECT id, dispatch_id, state FROM dispatches WHERE project_id = ? AND track = ? "
        "AND (output_ref IS NULL OR output_ref = '') ORDER BY id",
        (project_id, track_id),
    ).fetchall()
    findings = [
        _judge_deliverable(
            conn, project_id, root,
            [c for c in candidates if _is_round_member(root["dispatch_id"], c["dispatch_id"])],
        )
        for root in roots
    ]
    return _check("deliverables", findings)


# ---------------------------------------------------------------------------
# 2 and 3. pull requests, CI on main
# ---------------------------------------------------------------------------

class _Github:
    """The one GitHub seam: a gh probe, then reads through ``objective_reconcile``."""

    def __init__(self, repo_root: Optional[Path]) -> None:
        self.repo_root = repo_root or objective_reconcile._resolve_effective_repo_root()
        self.binary = objective_reconcile._resolve_gh_binary()
        self.health: Optional[str] = None

    def reachable(self) -> bool:
        if self.health is None:
            self.health = objective_reconcile._detect_gh(self.repo_root, self.binary)
        return self.health == "ok"

    def pr(self, number: int) -> Optional[Dict[str, Any]]:
        return objective_reconcile._gh_pr_view(
            number, self.repo_root, gh_binary=self.binary, fields="state,mergedAt,mergeCommit,changedFiles,commits",
        )

    def json(self, args: List[str]) -> Optional[Any]:
        return objective_reconcile._gh_json(args, self.repo_root, gh_binary=self.binary)


def _pr_finding(number: int, data: Optional[Dict[str, Any]]) -> Finding:
    ref = f"#{number}"
    if data is None:
        return _finding(UNMEASURED, ref, "could not be read from GitHub")
    state = data.get("state")
    if objective_reconcile._is_merged(data):
        return _finding(PASS, ref, "MERGED")
    if state == "MERGED":
        return _finding(UNMEASURED, ref, "state MERGED but mergedAt is missing")
    if state in ("OPEN", "CLOSED"):
        return _finding(FAIL, ref, f"not merged (state {state})")
    return _finding(UNMEASURED, ref, f"unknown state {state!r}")


def check_pull_requests(
    track: Dict[str, Any], gh: _Github, prs: Dict[int, Optional[Dict[str, Any]]],
) -> Check:
    numbers = sorted(_parse_pr_numbers((track.get("pr_ref") or "").strip()))
    if not numbers:
        return _check("pull_requests", [], f"no PR linked: {_NOTHING_RECORDED}")
    if not gh.reachable():
        return _check("pull_requests", [
            _finding(UNMEASURED, f"#{n}", f"GitHub unreachable ({gh.health})") for n in numbers
        ])
    for n in numbers:
        prs[n] = gh.pr(n)
    return _check("pull_requests", [_pr_finding(n, prs[n]) for n in numbers])


def _merge_commit(data: Optional[Dict[str, Any]]) -> Optional[str]:
    commit = (data or {}).get("mergeCommit")
    oid = commit.get("oid") if isinstance(commit, dict) else None
    return oid if isinstance(oid, str) and oid else None


def _last_merge(prs: Dict[int, Optional[Dict[str, Any]]]) -> Optional[Tuple[int, str]]:
    """(PR number, merge commit) of the PR merged last, or None when none can be named."""
    merged = [(d["mergedAt"], n, d) for n, d in prs.items()
              if d is not None and objective_reconcile._is_merged(d)]
    if not merged:
        return None
    _, number, data = max(merged, key=lambda m: (str(m[0]), m[1]))
    oid = _merge_commit(data)
    return (number, oid) if oid else None


def _contains(gh: _Github, base: str, head: str) -> Optional[bool]:
    """True when main commit ``head`` contains ``base``; None when GitHub cannot say."""
    if head == base:
        return True
    data = gh.json(["api", f"repos/{{owner}}/{{repo}}/compare/{base}...{head}"])
    status = data.get("status") if isinstance(data, dict) else None
    if status in ("ahead", "identical"):
        return True
    if status in ("behind", "diverged"):
        return False
    return None


def _ci_runs(gh: _Github) -> Optional[List[Dict[str, Any]]]:
    data = gh.json([
        "run", "list", "--workflow", CI_WORKFLOW, "--branch", CI_BRANCH,
        "--limit", str(_CI_RUN_LIMIT),
        "--json", "databaseId,headSha,conclusion,status,createdAt",
    ])
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        return None
    return data


def _ci_verdict(gh: _Github, pr: int, sha: str, runs: List[Dict[str, Any]]) -> Finding:
    ref = sha[:10]
    ordered = sorted(runs, key=lambda r: str(r.get("createdAt") or ""))
    own = [r for r in ordered if r.get("headSha") == sha]
    successes = [r for r in ordered if r.get("conclusion") == "success"]
    exact = next((r for r in successes if r.get("headSha") == sha), None)
    if exact is not None:
        return _finding(PASS, ref, f"{CI_WORKFLOW} success on the merge commit {sha[:10]}, "
                        f"run {exact.get('databaseId')} (last merge: PR #{pr})")
    unavailable = False
    for run in successes:
        contained = _contains(gh, sha, str(run.get("headSha") or ""))
        if contained:
            return _finding(PASS, ref, f"{CI_WORKFLOW} success on a later main commit {str(run['headSha'])[:10]}, "
                            f"run {run.get('databaseId')} (last merge: PR #{pr})")
        if contained is None:
            unavailable = True
    if unavailable:
        return _finding(UNMEASURED, ref, "GitHub could not say whether a later main commit contains it")
    if any(r.get("conclusion") not in ("success", None, "") for r in own):
        bad = next(r for r in own if r.get("conclusion") not in ("success", None, ""))
        return _finding(FAIL, ref, f"{CI_WORKFLOW} {bad.get('conclusion')} on the merge commit, "
                        f"run {bad.get('databaseId')}, and no later success contains it (PR #{pr})")
    return _finding(UNMEASURED, ref, f"no finished {CI_WORKFLOW} run on main for it (PR #{pr})")


def check_ci(gh: _Github, prs: Dict[int, Optional[Dict[str, Any]]]) -> Check:
    if not prs:
        return _check("ci_on_main", [], f"no PR linked: {_NOTHING_RECORDED}")
    if not gh.reachable():
        return _check("ci_on_main", [_finding(UNMEASURED, "-", f"GitHub unreachable ({gh.health})")])
    last = _last_merge(prs)
    if last is None:
        return _check("ci_on_main", [_finding(UNMEASURED, "-", "no merged PR with a merge commit")])
    runs = _ci_runs(gh)
    if runs is None:
        return _check("ci_on_main", [_finding(UNMEASURED, last[1][:10], "run list could not be read")])
    return _check("ci_on_main", [_ci_verdict(gh, last[0], last[1], runs)])


# 4. open items
def _track_oi_ids(conn: sqlite3.Connection, project_id: str, track_id: str) -> List[str]:
    rows = conn.execute(
        "SELECT DISTINCT oi_id FROM track_open_items WHERE track_id = ? AND project_id = ? "
        "ORDER BY oi_id", (track_id, project_id)).fetchall()
    return [r["oi_id"] for r in rows]


def _other_open_track(conn: sqlite3.Connection, project_id: str, track_id: str, oi_id: str) -> Optional[str]:
    row = conn.execute(
        "SELECT t.track_id FROM track_open_items l JOIN tracks t "
        "ON t.track_id = l.track_id AND t.project_id = l.project_id "
        "WHERE l.oi_id = ? AND l.project_id = ? AND l.track_id != ? AND t.phase != ? "
        "ORDER BY t.track_id LIMIT 1",
        (oi_id, project_id, track_id, _OPEN_TRACK_PHASE_CLOSED),
    ).fetchone()
    return row["track_id"] if row else None


def _judge_item(conn: sqlite3.Connection, project_id: str, track_id: str, item: Dict[str, Any]) -> Finding:
    oi_id, status = str(item.get("id")), item.get("status")
    if status in _OI_DONE:
        return _finding(PASS, oi_id, str(status))
    if status == _OI_DEFERRED:
        reason = (item.get("closed_reason") or "").strip() if isinstance(item.get("closed_reason"), str) else ""
        if reason:
            return _finding(PASS, oi_id, f"deferred: {reason}")
        return _finding(FAIL, oi_id, "deferred without a reason")
    if status == _OI_OPEN:
        other = _other_open_track(conn, project_id, track_id, oi_id)
        if other:
            return _finding(PASS, oi_id, f"open, linked to open track {other}")
        return _finding(FAIL, oi_id, "open")
    return _finding(FAIL, oi_id, f"unknown status {status!r}")


def _judge_link_row(
    conn: sqlite3.Connection, project_id: str, track_id: str, oi_id: str, open_text: str,
) -> Finding:
    """Judge a point that lives in its link row only (plan point, phantom_guard finding)."""
    row = conn.execute(
        "SELECT * FROM track_open_items WHERE track_id = ? AND project_id = ? AND oi_id = ? "
        "AND link_type = 'blocks'", (track_id, project_id, oi_id)).fetchone()
    if row is None or "resolved_at" not in row.keys():
        return _finding(UNMEASURED, oi_id, "no 'blocks' link row with resolved_at to judge")
    resolved_at = row["resolved_at"]
    if resolved_at is None:
        return _finding(FAIL, oi_id, open_text)
    if not isinstance(resolved_at, str) or not resolved_at.strip():
        return _finding(UNMEASURED, oi_id, f"unreadable resolved_at {resolved_at!r}")
    reason = row["resolution_reason"] if "resolution_reason" in row.keys() else None
    return _finding(PASS, oi_id, str(reason or "").strip() or f"resolved {resolved_at}, no reason recorded")


def _read_items(state_dir: Path, project_id: str) -> Optional[Dict[str, Dict[str, Any]]]:
    """This project's items by id; None when the store is absent or unreadable."""
    from open_items_manager import read_items

    if not (Path(state_dir) / "open_items.json").is_file():
        return None
    try:
        raw = read_items(Path(state_dir)).get("items")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(raw, list) or not all(isinstance(i, dict) for i in raw):
        return None
    return {str(i.get("id")): i for i in raw if i.get("project_id") in (None, "", project_id)}


def check_open_items(conn: sqlite3.Connection, state_dir: Path, project_id: str, track_id: str) -> Check:
    items = _read_items(state_dir, project_id)
    if items is None:
        return _check("open_items", [_finding(UNMEASURED, "-", "open_items.json is absent or unreadable")])
    dispatch_ids = {r["dispatch_id"] for r in conn.execute(
        "SELECT dispatch_id FROM dispatches WHERE project_id = ? AND track = ?", (project_id, track_id))}
    linked = set(_track_oi_ids(conn, project_id, track_id))
    wanted = linked | {i for i, item in items.items() if item.get("origin_dispatch_id") in dispatch_ids}
    plan_point = plan_gate_enforcement.plan_blocker_oi(track_id)
    open_texts = {i: "finding still open" for i in linked if PHANTOM_FINDING_RE.fullmatch(i)}
    if plan_point in linked:
        open_texts[plan_point] = "plan not read"
    findings = [
        _judge_link_row(conn, project_id, track_id, i, open_texts[i]) if i in open_texts
        else _judge_item(conn, project_id, track_id, items[i]) if i in items
        else _finding(UNMEASURED, i, "linked to the track but not in open_items.json")
        for i in sorted(wanted)
    ]
    if not findings:
        return _check("open_items", [_finding(PASS, "-", "no open item linked or created")])
    return _check("open_items", findings)


# 5. done-when commands
def check_done_when(track: Dict[str, Any], state_dir: Path, project_id: str, repo_root: Optional[Path], run: bool) -> Check:
    return _check("done_when", track_done_when.done_when_findings(
        track.get("goal_state"), run=run, project_id=project_id, track_id=str(track["track_id"]),
        state_dir=state_dir, repo_root=repo_root or objective_reconcile._resolve_effective_repo_root()))


# entry point
def exit_code(checks: List[Check]) -> int:
    statuses = {c["status"] for c in checks}
    return EXIT_FAIL if FAIL in statuses else EXIT_UNMEASURED if UNMEASURED in statuses else EXIT_PASS


def run_closeout(
    state_dir: Path, project_id: str, track_id: str, *,
    repo_root: Optional[Path] = None,
    run_commands: bool = False,
    stage_review: bool = False,
    github_factory: Callable[[Optional[Path]], _Github] = _Github,
) -> Dict[str, Any]:
    """Run the six checks. Returns ``{track, project_id, exit_code, checks}``.

    ``exit_code`` is 3 with no checks when the track is not in this project.
    Raises ``CloseoutError`` when the store cannot be opened (the CLI maps it to exit 2: unmeasured).
    """
    conn = _connect_readonly(state_dir)
    try:
        track = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?", (track_id, project_id),
        ).fetchone()
        if track is None:
            return {"track": track_id, "project_id": project_id, "exit_code": EXIT_UNKNOWN_TRACK, "checks": []}
        gh = github_factory(repo_root)
        prs: Dict[int, Optional[Dict[str, Any]]] = {}
        checks = [
            check_deliverables(conn, project_id, track_id),
            check_pull_requests(dict(track), gh, prs),
            check_ci(gh, prs),
            check_open_items(conn, Path(state_dir), project_id, track_id),
            check_done_when(dict(track), Path(state_dir), project_id, repo_root, run_commands),
            _check("track_review", track_closeout_review.review_findings(
                conn, dict(track), gh, prs, Path(state_dir).parent, project_id, stage=stage_review)),
        ]
    finally:
        conn.close()
    return {"track": track_id, "project_id": project_id, "exit_code": exit_code(checks), "checks": checks}


def render_text(result: Dict[str, Any]) -> str:
    lines = [f"vnx objective closeout — {result['track']} (project '{result['project_id']}')"]
    for check in result["checks"]:
        for f in check["findings"]:
            lines.append(f"  {check['name']:<14} {f['status']:<10} {f['id']}  {f['detail']}")
    lines.append(f"  exit {result['exit_code']}")
    return "\n".join(lines)
