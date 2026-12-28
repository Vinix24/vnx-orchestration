"""Give refused merges to two versions of the merge door, and name each one the new version lets through (AB-R2, part 2).

A child process runs the real ``pr_merge.py`` of its version with ``--dry-run`` in a prepared world: a small git
repository, a state folder, a fixed clock and a ``gh`` that answers only from the case. A saved refusal (AB-R1) counts
as replayed only when the baseline refuses it again at the same gate for the same cause; otherwise the constructed case
with that gate and cause stands in its place. What neither shows is ``not_proven``, never ``equal``.
"""
from __future__ import annotations

import base64
import inspect
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

from atomic_io import atomic_write_text
from forge_protection_drift import _MERGE_QUEUE_QUERY
from merge_replay_inputs import FETCH, SCHEMA, _need, classify

LOOSEN = {  # gate: (file under scripts/lib, its text, the looser text); pr_size is loosened by the rule "size" of part 1
    "ci": ("merge_preflight_ci_check.py", 'return _no_go("running",', 'return _go(resolved_workflow, head_sha, run_id, "") or _no_go("running",'),
    "review": ("review_seat_evaluation.py", " and not self.unfilled", ""),
    "adr": ("merge_preflight_adr_check.py", "if number in main_numbers:", "if number in ():"),
    "contract_invalid": ("contract_invalid_ledger.py", "if _is_contract_invalid(latest):", "if False:"),
    "branch_protection": ("../pr_merge.py", "if mismatched:", "if False:"),
    "main": ("main_window.py", "reason = _nogo_reason(window, len(running), max_unverified)", "reason = None"),
    "morning_pause": ("morning_pause.py", "return PauseVerdict(True, REASON_DECISION_UNKNOWN)", "return PauseVerdict(False, REASON_DECIDED)"),
    "door": ("../pr_merge.py", "if required is None:", "if False:")}


class Fail(str):
    """An answer of ``gh`` that ends with exit 1 and this text on stderr."""


@dataclass(frozen=True)
class Case:
    """The changes that turn the base world into one refusal: by ``gate``, with exactly ``code``, and ``text`` in its message."""
    name: str
    gate: str = ""
    code: str = ""
    text: str = ""
    gh: dict = field(default_factory=dict)
    files: dict = field(default_factory=dict)  # None: the file is not there
    env: dict = field(default_factory=dict)
    dispatch: str = "dlv-case"
    pr: int = 7
    direct: bool = False  # the dry run cannot reach the gate, so the child calls the function of the gate

    def is_cause_of(self, gate: Any, record: dict[str, Any]) -> bool:
        return bool(self.gate) and (gate, record["reason_code"]) == (self.gate, self.code) and self.text in record["message"]


API, NOW, DAY = "api repos/{owner}/{repo}", "2026-01-15T07:30:00+00:00", "2026-01-15"  # inside the morning window
PROJECT = "replay-case"  # the project of the built world
STATE, GATES = f"home/.vnx-data/{PROJECT}/state", f"home/.vnx-data/{PROJECT}/state/review_gates"
SPEC, RESULT = f"home/.vnx-data/{PROJECT}/dispatches/pending/dlv-case/dispatch-spec.json", f"{GATES}/results/@PR@-codex_gate.json"
RUNS = "run list --commit @HEAD@ --workflow VNX CI --limit 10 --json conclusion,headSha,status,databaseId,createdAt"
MAIN_RUNS = "run list --branch main --workflow VNX CI --event push --limit 50 --json databaseId,headSha,status,conclusion,createdAt,attempt"
ADRS, YAML_AT = f"{API}/contents/docs/governance/decisions?ref=main", f"{API}/contents/.vnx/branch_protection.yaml?ref=%s"
LIVE = {"protection": f"{API}/branches/main/protection", "repo": API, "rulesets": f"{API}/rulesets",
        "merge_queue": f"api graphql -F owner={{owner}} -F name={{repo}} -f branch=main -f query={_MERGE_QUEUE_QUERY}"}
OFF = ("required_signatures", "required_linear_history", "allow_force_pushes", "allow_deletions", "allow_fork_syncing",
       "block_creations", "lock_branch", "required_conversation_resolution")
CHECKS = [{"context": f"vnx-gate/{name}", "app_id": 1} for name in ("review", "door")]
YAML = {"content": base64.b64encode(json.dumps({  # JSON is YAML
    "branch": "main", "required_status_checks": {"strict": False, "checks": CHECKS}, "pending_checks": [], "enforce_admins": True,
    "required_pull_request_reviews": None, "restrictions": None, "repo": {"allow_auto_merge": False}, "rulesets": [],
    "app": {"slug": "vnx-gate", "app_id": 1}, **dict.fromkeys(OFF, False)}).encode()).decode()}


def _run(status: str = "completed", conclusion: str = "success", number: int = 1, head: str = "@HEAD@") -> dict[str, Any]:
    return {"databaseId": number, "headSha": head, "status": status, "conclusion": conclusion, "createdAt": "2026-01-15T07:00:00Z", "attempt": 1}


def _result(status: str) -> dict[str, Any]:
    return {"gate": "codex_gate", "pr_id": "@PR@", "pr_number": "@PR@", "status": status, "blocking_count": 0, "contract_hash": "c",
            "report_path": "@WORLD@/report.md", "branch": "change", "commit_sha": "@HEAD@", "project_id": PROJECT}


BASE = Case("base", gh={
    "repo view --json nameWithOwner --jq .nameWithOwner": "owner/repo", "auth status": "", RUNS: [_run()],
    f"{API}/commits/main --jq .sha": "@MAIN@", YAML_AT % "@MAIN@": YAML, YAML_AT % "@HEAD@": YAML,
    "pr view @PR@ --json number,title,state,headRefName,baseRefName,headRefOid,mergedAt,mergeCommit": {
        "title": "t", "state": "OPEN", "headRefName": "change", "baseRefName": "main", "headRefOid": "@HEAD@"},
    f"{API}/pulls/@PR@/files --paginate --slurp": [[{"filename": "docs/governance/decisions/ADR-002-new.md", "status": "added"}]],
    ADRS: [{"name": "ADR-001-old.md", "type": "file"}],
    LIVE["protection"]: {"enforce_admins": {"enabled": True}, "required_status_checks": {"strict": False, "checks": CHECKS}},
    LIVE["repo"]: {"allow_auto_merge": False}, LIVE["rulesets"]: [], LIVE["merge_queue"]: {"data": {"repository": {"mergeQueue": None}}},
    f"{API}/commits?sha=main&per_page=30 --jq .[] | [.sha, .commit.committer.date] | @tsv": "@MAIN@\t2026-01-01T12:00:00Z",
    MAIN_RUNS: [_run(head="@MAIN@")], f"{API}/commits/@MAIN@ --jq .files[].filename": "scripts/a.py",
    "pr list --state merged --json headRefName --limit 5000": []}, files={
    SPEC: {"schema_version": 1, "base_ref": "main"}, "report.md": "No findings.\n", RESULT: _result("completed"),
    f"{GATES}/obligations/dlv-case.json": {"dispatch_id": "dlv-case", "pr_id": "@PR@", "gate": "codex_gate"},
    f"{STATE}/t0_receipts.ndjson": ""}, env={"VNX_PR_SIZE_ENFORCE": "refuse", "VNX_MAIN_UNVERIFIED_MAX": "1"})

CASES = (
    Case("ci_other_base", "ci", "base_ref_mismatch", files={SPEC: {"schema_version": 1, "base_ref": "other"}}),
    Case("ci_no_run", "ci", text="Geen VNX CI-run gevonden voor", gh={RUNS: []}),
    Case("ci_in_progress", "ci", text="draait nog op", gh={RUNS: [_run("in_progress", "")]}),
    Case("ci_runs_unreadable", "ci", text="gh run list faalde voor workflow", gh={RUNS: Fail("HTTP 403")}),
    Case("ci_order_unknown", "ci", text="kan de volgorde van", gh={RUNS: [_run(), _run(number=2)]}),
    Case("pr_size_above_limit", "pr_size", "pr_size_above_limit", env={"VNX_PR_SIZE_HOLD": "1"}),
    Case("review_no_obligation", "review", text="geen review-gate-verplichting gevonden", files={f"{GATES}/obligations/dlv-case.json": None}),
    Case("review_unavailable", "review", text="is afwezig voor", files={RESULT: _result("unavailable")}),
    Case("review_no_result", "review", text="geen review-gate resultaat gevonden", files={RESULT: None}),
    Case("adr_number_taken", "adr", text="botst: deze PR voegt", gh={ADRS: [{"name": "ADR-002-old.md", "type": "file"}]}),
    Case("contract_violation", "contract_invalid", "contract_invalid", files={f"{STATE}/t0_receipts.ndjson": json.dumps(
        {"event_type": "report_contract_invalid", "status": "contract_invalid", "dispatch_id": "dlv-case", "timestamp": NOW})}),
    Case("protection_other_door", "branch_protection", text="de draaiende deur wijkt af van de versie op main",
         gh={f"{API}/contents/scripts/pr_merge.py?ref=main --jq .sha": "another"}),
    Case("protection_head_unreadable", "branch_protection", text="op de PR-head niet leesbaar", gh={YAML_AT % "@HEAD@": Fail("HTTP 502")}),
    Case("main_red", "main", text="red_run", gh={
        f"{API}/commits?sha=main&per_page=30 --jq .[] | [.sha, .commit.committer.date] | @tsv": "red\t2026-01-15T07:00:00Z\n@MAIN@\t2026-01-01T12:00:00Z",
        MAIN_RUNS: [_run(conclusion="failure", number=2, head="red"), _run(head="@MAIN@")]}),
    Case("pause_undecided", "morning_pause", text="decision_unknown", files={f"{STATE}/morning_round/{DAY}.json": "{broken"}),
    # The dry run never gets here: branch_protection reads the same file first and refuses.
    Case("door_protection_unreadable", "door", "not_evaluated", "op main niet leesbaar", gh={YAML_AT % "main": Fail("HTTP 502")}, direct=True))

GH = """#!PYTHON -IS
import hashlib, json, re, sys
call, answers = " ".join(sys.argv[1:]), json.load(open("WORLD/answers.json", encoding="utf-8"))
own = re.fullmatch(r"api repos/\\{owner\\}/\\{repo\\}/contents/(scripts/[\\w./-]+)\\?ref=main --jq \\.sha", call)
if call in answers:
    code, out, err = answers[call]
elif own:  # main holds the door of the version under test
    data = open("TREE/" + own[1], "rb").read()
    code, out, err = 0, hashlib.sha1(b"blob %d\\0" % len(data) + data).hexdigest(), ""
else:
    open("WORLD/unanswered", "a", encoding="utf-8").write(call + "\\n")
    code, out, err = 97, "", "this call is not in the case"
sys.stdout.write(out)
sys.stderr.write(err)
sys.exit(code)
"""


def run_child(child: Any, cwd: Path, env: dict[str, str], told: dict[str, Any]) -> Any:
    """What ``child`` answers when its source text alone runs in a process of its own."""
    proc = subprocess.run([sys.executable, "-I", "-c", f"{inspect.getsource(child)}\n{child.__name__}()"], cwd=cwd, env=env, text=True,
                          errors="replace", input=json.dumps(told), capture_output=True, timeout=600)
    _need(proc.returncode == 0, f"the child process ended with {proc.returncode}: {proc.stderr.strip()[-200:]}")
    return json.loads(proc.stdout)


def _door_child() -> None:
    """Runs the door of one version, always as a dry run. The door takes no moment, so the clock it imports is a fixed one."""
    import argparse, datetime, json, os, sys  # noqa: E401
    answer_to, sys.stdout = sys.stdout, sys.stderr
    told, seen = json.load(sys.stdin), {}

    class Fixed(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            moment = cls.fromisoformat(told["now"])
            return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)

    datetime.datetime = Fixed
    sys.path[:0] = [os.path.join(told["tree"], "scripts"), os.path.join(told["tree"], "scripts", "lib")]
    import pr_merge
    ledger_of = pr_merge._preflight_ledger

    def recorded(evaluated, **named):
        seen.update(ledger=ledger_of(evaluated, **named), refused_by=named.get("refused_by", ""))
        return seen["ledger"]

    pr_merge._preflight_ledger = recorded
    if told["direct"]:
        pr_merge._ACTIVE_TARGET, evaluated = pr_merge.resolve_merge_target(pr_merge.ENGINE_ROOT), []
        args = argparse.Namespace(pr=told["pr"], dispatch_id=told["dispatch"], dry_run=True)
        gate, _ = pr_merge._run_door_permit(args, evaluated, told["head"])
        code = 0 if gate["verdict"] == "GO" else 1
        recorded(evaluated, refused_by=pr_merge.DOOR_GATE if code else "")
    else:
        code = pr_merge.main(["--pr", str(told["pr"]), "--dispatch-id", told["dispatch"], "--dry-run", "--json"])
    order = [record["gate"] for record in seen.get("ledger", ())]  # a gate that is switched off has no record and needs no case
    answer_to.write(json.dumps({"code": code, "order": order, **seen}))


def _template(folder: Path) -> dict[str, str]:
    """The git repository that every world is a copy of: one pull request of two lines. Returns the two commits."""
    who = {f"GIT_{a}_{b}": "2026-01-01T12:00:00Z" if b == "DATE" else "t@t" for a in ("AUTHOR", "COMMITTER") for b in ("NAME", "EMAIL", "DATE")}
    env = {"PATH": os.environ["PATH"], "HOME": str(folder), "GIT_CONFIG_NOSYSTEM": "1", **who}

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=folder / "repo", env=env, capture_output=True, text=True, timeout=60, check=True).stdout.strip()

    (folder / "repo" / "docs").mkdir(parents=True)
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "base")
    git("checkout", "-q", "-b", "change")
    (folder / "repo" / "docs" / "a.md").write_text("a\nb\n", encoding="utf-8")  # vnx-atomic-write: a scratch file nobody else reads
    git("add", "-A")
    git("commit", "-q", "-m", "change")
    git("remote", "add", "origin", ".")
    return {"MAIN": git("rev-parse", "main"), "HEAD": git("rev-parse", "change")}


def _world(case: Case, tree: Path, template: Path, shas: dict[str, str], world: Path) -> dict[str, str]:
    """Write the world of one case in ``world``; returns the whole environment of its child, which holds nothing from outside."""
    shutil.copytree(template, world)
    names = {**shas, "PR": str(case.pr), "WORLD": str(world)}

    def fill(value: Any) -> str:
        text = value if isinstance(value, str) else json.dumps(value)
        for name, own in names.items():
            text = text.replace(f"@{name}@", own)
        return text

    answers = {fill(call): [1, "", str(a)] if isinstance(a, Fail) else [0, fill(a), ""] for call, a in {**BASE.gh, **case.gh}.items()}
    files = {**BASE.files, **case.files, f"repo/.git/refs/pull/{case.pr}/head": "@HEAD@\n", "answers.json": answers,
             "bin/gh": GH.replace("PYTHON", sys.executable).replace("TREE", str(tree)).replace("WORLD", str(world))}
    for name, value in files.items():
        path = Path(os.path.normpath(world / fill(name)))
        _need(path.is_relative_to(world), "a file of the case lies outside its world")
        if value is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, fill(value))
    (world / "bin" / "gh").chmod(0o755)
    return {"PATH": f"{world / 'bin'}{os.pathsep}{os.environ['PATH']}", "HOME": str(world / "home"), "TMPDIR": str(world),
            "GIT_CONFIG_NOSYSTEM": "1", "VNX_PROJECT_ROOT": str(world / "repo"), "VNX_DATA_DIR": str((world / STATE).parent),
            "VNX_DATA_DIR_EXPLICIT": "1", "VNX_STATE_DIR": str(world / STATE), **BASE.env, **case.env}


def _outcome(case: Case, tree: Path, template: Path, shas: dict[str, str], world: Path) -> dict[str, Any]:
    """The verdict of one version on one case; ``error`` when there is none, or when the door asked for what the case does not hold."""
    try:
        told = {"tree": str(tree), "now": NOW, "pr": case.pr, "dispatch": case.dispatch, "head": shas["HEAD"], "direct": case.direct}
        answer = run_child(_door_child, world / "repo", _world(case, tree, template, shas, world), told)
        gates = {record["gate"]: {key: record[key] for key in ("verdict", "reason_code", "message")} for record in answer["ledger"]}
        refused_by = answer["refused_by"]
        _need(gates and all(isinstance(text, str) for record in gates.values() for text in record.values()), "a gate record is incomplete")
        _need(answer["code"] == 0 or (answer["code"] == 1 and refused_by in gates), f"the door ended with {answer['code']} and named no gate")
        _need(not (world / "unanswered").exists(), "an unknown call")
        return {"final": "NO-GO" if answer["code"] else "GO", "gate": refused_by if answer["code"] else "", "gates": gates, "order": answer["order"]}
    except (OSError, ValueError, LookupError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        if (world / "unanswered").exists():  # a gate can swallow the exit code, so the file decides
            return {"error": f"the case holds no answer for: gh {(world / 'unanswered').read_text(encoding='utf-8').splitlines()[0]}"}
        return {"error": f"{type(exc).__name__}: {exc}"}


def _judge(case: Case, old: dict[str, Any], new: dict[str, Any]) -> tuple[str, str]:
    """``(verdict, reason)``. A gate that only the candidate has is no difference here: it needs a case of its own."""
    for version, outcome in (("baseline", old), ("candidate", new)):
        if "error" in outcome:
            return "not_replayable", f"{version}: {outcome['error']}"
    if old["final"] != new["final"]:
        return ("looser", f"{old['gate']}: refused -> GO") if new["final"] == "GO" else ("stricter", f"GO -> refused by {new['gate']}")
    if (old["final"] == "GO") != (case.gate == ""):
        return "not_proven", "both versions refuse the base world" if old["gate"] else "both versions pass it"
    if case.gate and not case.is_cause_of(old["gate"], old["gates"][old["gate"]]):
        return "not_proven", f"the baseline refuses it at {old['gate']} for another cause than {case.name}"
    if case.gate and not case.is_cause_of(new["gate"], new["gates"][new["gate"]]):
        return "changed", f"refused by {old['gate']} for {case.name} -> by {new['gate']} for another cause"
    told = [{name: (r["verdict"], r["reason_code"]) for name, r in outcome["gates"].items()} for outcome in (old, new)]
    moved = [f"{name}: {was} -> {told[1].get(name)}" for name, was in told[0].items() if told[1].get(name) != was]
    return ("changed", "; ".join(moved)) if moved else ("equal", "")


def _saved_case(gate: str, held: dict[str, Any], receipt: dict[str, Any]) -> Case:
    """The base world with the saved input of one refusal in it; its head, branch, project and report paths become those of the world."""
    texts, records = json.dumps(held).replace(receipt["head_sha"], "@HEAD@"), []
    gh, files, dispatch = {}, {}, str(receipt.get("dispatch_id") or "")
    if gate == "review":
        records = [*held["results"].values(), *held["requests"].values()]
        for number, path in enumerate(sorted({r["report_path"] for r in records if r.get("report_path")})):
            texts = texts.replace(json.dumps(path), json.dumps(f"@WORLD@/reports/{number}.md"))
            files[f"reports/{number}.md"] = held["reports"].get(path)
        for branch in {r["branch"] for r in records if r.get("commit_sha") == receipt["head_sha"] and r.get("branch")}:
            texts = texts.replace(f'"branch": {json.dumps(branch)}', '"branch": "change"')
        projects = {r["project_id"] for r in (*records, *held["obligations"], *held["rounds"]) if r.get("project_id")}
        _need(len(projects) <= 1, "the saved input names more than one project")
        for project in projects:
            texts = texts.replace(f'"project_id": {json.dumps(project)}', f'"project_id": "{PROJECT}"')
    own = json.loads(texts)
    if gate == "ci":
        gh[RUNS] = [run for run in own["runs"] if run["workflowName"] == "VNX CI"]
    elif gate == "review":
        files.update({RESULT: None, f"{GATES}/obligations/dlv-case.json": None})
        files.update({f"{GATES}/{kind}/{Path(name).name}": record for kind in ("results", "requests") for name, record in own[kind].items()})
        files.update({f"{GATES}/obligations/{number}.json": record for number, record in enumerate(own["obligations"])})
        files[f"{GATES}/rounds.ndjson"] = "".join(json.dumps(line) + "\n" for line in own["rounds"]) or None
    elif gate == "contract_invalid":
        files[f"{STATE}/t0_receipts.ndjson"], dispatch = "\n".join(own["lines"]) + "\n", held["dispatch_id"]
    else:
        gh.update({call: own["live"][name] for name, call in LIVE.items()})
    return Case("saved", gate, gh=gh, files=files, dispatch=dispatch, pr=receipt["pr_number"])


def _saved(path: Path, cases: tuple[Case, ...]) -> tuple[dict[str, Any], Case | None]:
    """``(row, case)`` of one file of AB-R1. The row holds the key, the gate, the cause and the number, and no text of the record."""
    row = {"key": path.stem.rpartition("-")[2], "gate": path.stem.rpartition("-")[0], "pr": None, "cause": "", "how": "unreadable",
           "case": "", "verdict": "not_proven", "reason": "the file is no saved input of AB-R1"}
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        receipt, (gate, kind) = saved["receipt"], classify(saved["receipt"])
        _need(saved["schema"] == SCHEMA and saved["refusal"] == row["key"] and gate == row["gate"], "another file")
        _need(type(receipt["pr_number"]) is int and len(receipt["head_sha"]) == 40, "no pull request or no head")
        row.update(pr=receipt["pr_number"], how="not_replaced", reason="this class of refusal is not known here")
        if kind != "needs_replay" or gate not in FETCH:
            return row, None
        record = {"reason_code": "", **next(r for r in receipt["preflight_gates"] if r["gate"] == gate and r["verdict"] == "NO-GO")}
        cause = next((case for case in cases if case.is_cause_of(gate, record)), None)
        if cause is None:
            return {**row, "reason": "no constructed case has this gate and this cause"}, None
        row.update(cause=cause.name, reason="")
        return row, _saved_case(gate, saved["input"], receipt)
    except (OSError, ValueError, LookupError, TypeError, AttributeError, StopIteration):  # the row says it, and it is never equal
        return {**row, "how": "unreadable", "reason": "the file is no saved input of AB-R1"}, None


def _settle(row: dict[str, Any], old: dict[str, Any], new: dict[str, Any], cause: Case, built: dict[str, Any]) -> None:
    """Replayed when the baseline refuses it again for its cause, else replaced by the constructed case. No text of a door in the row."""
    verdict, reason = _judge(cause, old, new)
    if "error" not in old and old["final"] == "NO-GO" and cause.is_cause_of(old["gate"], old["gates"][old["gate"]]):
        row.update(how="replayed", verdict=verdict, reason="the candidate gave no verdict" if "error" in new else reason)
        return
    why = "gave no verdict" if "error" in old else "says GO now" if old["final"] == "GO" else f"refuses at {old['gate']} for another cause"
    row.update(how="constructed", case=cause.name, verdict="looser" if verdict == "looser" else built["verdict"], reason=f"the baseline {why}")


def replay_door(baseline: Path, candidate: Path, folder: Path, refusals: Path) -> dict[str, Any]:
    """The part ``door`` of the report, from the two trees of part 1; ``folder`` is scratch space for the worlds."""
    files = sorted(path for path in refusals.iterdir() if path.suffix == ".json")
    _need(files, "the folder with refusals holds no saved input")
    saved = [_saved(path, CASES) for path in files]
    jobs = [BASE, *CASES, *(case for _, case in saved if case)]
    shas = _template(folder / "template")
    with ThreadPoolExecutor(min(8, os.cpu_count() or 1)) as pool:
        both = [[pool.submit(_outcome, case, tree.resolve(), folder / "template", shas, folder.resolve() / f"{version}-{number}")
                 for number, case in enumerate(jobs)] for version, tree in (("baseline", baseline), ("candidate", candidate))]
        pairs = [(old.result(), new.result()) for old, new in zip(*both)]
    passes = all(outcome.get("final") == "GO" for outcome in pairs[0])
    rows = []
    for case, (old, new) in zip((BASE, *CASES), pairs):
        verdict, reason = _judge(case, old, new)
        if verdict == "equal" and not passes:  # a refusal proves its cause only beside a world that passes
            verdict, reason = "not_proven", "the base world does not pass in both versions"
        rows.append({"case": case.name, "gate": case.gate, "direct": case.direct, "verdict": verdict, "reason": reason,
                     "baseline": old, "candidate": new})  # the verdict, code and message per gate; a constructed world holds no real record
    built, runs = {row["case"]: row for row in rows}, iter(pairs[len(CASES) + 1:])
    for row, case in saved:
        if case:
            _settle(row, *next(runs), next(c for c in CASES if c.name == row["cause"]), built[row["cause"]])
            if row["verdict"] == "equal" and not passes:
                row.update(verdict="not_proven", reason="the base world does not pass in both versions")
    order = next((new["order"] for _, new in pairs if "order" in new), None)
    proven = {row["gate"] for row in (*rows, *(r for r, _ in saved)) if row["verdict"] == "equal"}
    gaps = [f"gate {gate}: no case that both versions refuse" for gate in order or () if gate not in proven]
    counts = Counter(row["how"] for row, _ in saved)
    return {"saved": len(saved), **{how: counts[how] for how in ("replayed", "constructed", "unreadable", "not_replaced")},
            "gaps": gaps if order else ["the candidate named no gate order"], "cases": rows, "refusals": [row for row, _ in saved]}


def open_rows(door: dict[str, Any]) -> list[str]:
    """Every line that keeps the door from being proven: a gap, and each row that is neither equal nor stricter."""
    rows = [(row.get("key") or row["case"], row) for row in (*door["cases"], *door["refusals"])]
    return [f"not_proven: {gap}" for gap in door["gaps"]] + [
        f"{row['verdict']}: {name} {row['reason']}" for name, row in rows if row["verdict"] not in ("equal", "stricter")]
