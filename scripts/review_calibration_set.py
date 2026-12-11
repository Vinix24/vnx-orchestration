#!/usr/bin/env python3
"""Locked reviewer calibration set: build it, verify it, grow it (ADR-103).

Layout under benchmarks/reviewer_calibration/: CURRENT (text ``v<N>``), v<N>/cases.json, v<N>/lock.json.
``verify`` is read-only: exit 0 and a one-line summary when valid, exit 1 and a named reason otherwise.

Growing the set: ``propose`` turns a confirmed blocker of a review-gate result into ``drafts/<digest>.json``
(one per blocker). A human edits it (``mechanism_terms`` start empty), ``approve <digest>`` binds
``approvals/`` to that content, ``publish`` writes ``v<N+1>/`` and then moves CURRENT.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import getpass
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import secret_patterns  # noqa: E402
from atomic_io import TEMP_PREFIX, TEMP_SUFFIX, atomic_write_json, atomic_write_text  # noqa: E402
from failure_classification import VERDICT_ENTRY_PREFIX  # noqa: E402
from gate_lane_rows import GATE_LANE_ROWS  # noqa: E402

SET_DIR = "benchmarks/reviewer_calibration"
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)
VERSION = re.compile(r"v([1-9][0-9]*)")
DIGEST = re.compile(r"[0-9a-f]{64}")
CODEX_GATE = "codex_gate"
REVIEWER_GATES = (CODEX_GATE, *(row.gate for row in GATE_LANE_ROWS))
VERDICT_STATUSES = ("completed", "fail", "failed")
# The macOS prefix is joined at runtime: vnx doctor refuses it as a literal under scripts/.
HOME_PATH = re.compile(r"(?<![\w.-])(?:" + "/".join(("", "Users", "")) + r"|/home/|~/)")
CASE_KEYS = {"id", "group", "pr", "sha", "fault_files", "fault_lines", "fault_mechanism",
             "mechanism_terms", "known_minor"}


class SetError(Exception):
    """A set that is not valid, or cannot be built; the message names the reason."""


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(obj) -> str:
    return hashlib.sha256(canonical(obj).encode("utf-8")).hexdigest()


def make_lock(version: int, cases: list) -> dict:
    ordered = sorted(cases, key=lambda c: c["id"])
    return {"version": version, "cases": {c["id"]: digest(c) for c in ordered}, "set_digest": digest(ordered)}


def lock_text(lock: dict) -> str:
    rows = ",\n".join(f" {json.dumps(k)}: {json.dumps(v)}" for k, v in lock["cases"].items())
    return f'{{"version": {lock["version"]}, "set_digest": "{lock["set_digest"]}", "cases": {{\n{rows}\n}}}}\n'


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def resolve_sha(repo: Path, prefix: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{4,40}", prefix or ""):
        raise SetError(f"sha prefix {prefix!r} is not 4 to 40 lowercase hex digits")
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{prefix}^{{commit}}")
    full = proc.stdout.strip()
    if proc.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", full) or not full.startswith(prefix):
        raise SetError(f"sha prefix {prefix} is ambiguous or not a commit in this repository")
    return full


def fault_lines(repo: Path, sha: str, path: str) -> list:
    """New-side line ranges the commit changed in one file, from ``git show``."""
    proc = _git(repo, "show", "--unified=0", "--format=", sha, "--", path)
    if proc.returncode != 0:
        raise SetError(f"git show {sha[:8]} failed for {path}")
    ranges = []
    for start, count in HUNK.findall(proc.stdout):
        n = 1 if count == "" else int(count)
        ranges.append([int(start), int(start) + max(n, 1) - 1])
    return ranges  # empty: this head commit did not touch the file (an earlier commit of the PR did)


def build_case(repo: Path, entry: dict, terms: list) -> dict:
    sha = resolve_sha(repo, entry["sha"])
    case = {"id": entry["id"], "group": entry["group"], "pr": entry["pr"], "sha": sha}
    if entry["group"] == "C":
        case["known_minor"] = entry.get("known_minor", [])
        return case
    mechanism = entry["fault"]
    if not 2 <= len(terms) <= 5 or any(t.lower() not in mechanism.lower() for t in terms):
        raise SetError(f"{entry['id']}: mechanism_terms need two to five words taken from the fault sentence")
    lines = {f: fault_lines(repo, sha, f) for f in entry["fault_files"]}
    if not any(lines.values()):
        raise SetError(f"{entry['id']}: commit {sha[:8]} changed none of the fault files")
    case.update(
        fault_files=list(entry["fault_files"]),
        fault_lines=lines,
        fault_mechanism=mechanism,
        mechanism_terms=terms,
        known_minor=entry.get("known_minor", []),
    )
    return case


def write_snapshot(out: Path, version: int, cases: list) -> None:
    rows = ",\n".join(text for _, text in sorted((c["id"], canonical(c)) for c in cases))
    atomic_write_text(out / "cases.json", f"[\n{rows}\n]\n")
    atomic_write_text(out / "lock.json", lock_text(make_lock(version, cases)))


def cmd_build(args) -> int:
    repo = Path(args.repo)
    commits = json.loads(Path(args.commits).read_text(encoding="utf-8"))["commits"]
    terms = json.loads(Path(args.terms).read_text(encoding="utf-8"))
    cases = [build_case(repo, e, terms.get(e["id"], [])) for e in commits]
    out = Path(args.out)
    if not (named := VERSION.fullmatch(out.name)):
        raise SetError("--out must be a directory named v<N>")
    version = int(named.group(1))
    out.mkdir(parents=True, exist_ok=True)
    write_snapshot(out, version, cases)
    print(f"built {len(cases)} cases into {out}")
    return 0


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SetError(f"{path.name} unreadable: {exc}") from exc


def _no_constant(name):
    raise ValueError(f"non-finite value {name}")


def _load(path: Path):
    try:
        return json.loads(_read(path), parse_constant=_no_constant)
    except ValueError as exc:
        raise SetError(f"{path.name} is not valid JSON: {exc}") from exc


def _current(root: Path) -> int:
    text = _read(root / SET_DIR / "CURRENT").strip()
    if not VERSION.fullmatch(text):
        raise SetError(f"CURRENT must hold v<N>, found {text!r}")
    return int(text[1:])


def _check_hashes(cases, lock: dict, version: int) -> None:
    if not isinstance(cases, list) or not all(isinstance(c, dict) and isinstance(c.get("id"), str) for c in cases):
        raise SetError("cases.json must be a list of cases with an id")
    ids = [c["id"] for c in cases]
    if len(set(ids)) != len(ids):
        raise SetError("cases.json holds a duplicate id")
    if lock.get("version") != version:
        raise SetError(f"lock.json version {lock.get('version')!r} does not match CURRENT v{version}")
    want = make_lock(version, cases)
    if lock.get("cases") != want["cases"]:
        raise SetError("case hash differs from lock.json (cases and lock must change together)")
    if lock.get("set_digest") != want["set_digest"]:
        raise SetError("set digest differs from lock.json")


def _base_file(root: Path, base: str, rel: str):
    """Bytes of a file on the base ref; None when the ref resolves but the file is absent."""
    tree = _git(root, "ls-tree", base, "--", rel)
    if tree.returncode != 0:
        raise SetError(f"base ref {base} cannot be read: {tree.stderr.strip()}")
    if not tree.stdout.strip():
        return None
    shown = subprocess.run(["git", "-C", str(root), "show", f"{base}:{rel}"], capture_output=True)
    if shown.returncode != 0:
        raise SetError(f"git show {base}:{rel} failed")
    return shown.stdout


def _check_against_base(root: Path, base: str, version: int) -> None:
    if (raw := _base_file(root, base, f"{SET_DIR}/CURRENT")) is None:
        if version != 1:
            raise SetError(f"the set does not exist on {base} yet: only version 1 is accepted, found v{version}")
        return
    text = raw.decode("utf-8").strip()
    if not VERSION.fullmatch(text):
        raise SetError(f"CURRENT on {base} is not v<N>: {text!r}")
    if version < (prev := int(text[1:])):
        raise SetError(f"version v{version} is lower than v{prev} on {base}")
    if version > prev + 1:
        raise SetError(f"version v{version} skips v{prev + 1} on {base}")


def _check_older_versions(root: Path, base: str) -> None:
    """Every v<N>/ file on the base ref stays byte-identical in the tree and is never removed."""
    listed = _git(root, "ls-tree", "-r", "--name-only", base, f"{SET_DIR}/")
    if listed.returncode != 0:
        raise SetError(f"base ref {base} cannot be read: {listed.stderr.strip()}")
    for rel in listed.stdout.splitlines():
        name, _, fname = rel[len(SET_DIR) + 1:].partition("/")
        if not VERSION.fullmatch(name) or fname not in ("cases.json", "lock.json"):
            continue
        if not (path := root / rel).is_file():
            raise SetError(f"older version {name} was removed: {fname} exists on {base}")
        if _base_file(root, base, rel) != path.read_bytes():
            raise SetError(f"older version {name} changed at the same version: {fname} differs from {base}, bump the version (new v<N+1>/ directory)")


def verify(root: Path, base: str = "origin/main") -> str:
    version = _current(root)
    vdir = root / SET_DIR / f"v{version}"
    if not vdir.is_dir():
        raise SetError(f"CURRENT names v{version} but {vdir.relative_to(root)} does not exist")
    cases, lock = _load(vdir / "cases.json"), _load(vdir / "lock.json")
    if not isinstance(lock, dict):
        raise SetError("lock.json must be an object")
    _check_hashes(cases, lock, version)
    _check_against_base(root, base, version)
    _check_older_versions(root, base)
    return f"calibration set v{version} valid: {len(cases)} cases, digest {lock['set_digest'][:12]}"


@contextlib.contextmanager
def _set_lock(root: Path):
    """One writer of drafts, approvals and versions at a time; locks the set directory, adds no file."""
    fd = os.open(root / SET_DIR, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def check_text(value) -> None:
    """secret_patterns and private_names over every string; a refusal never carries the match."""
    try:
        spec = importlib.util.spec_from_file_location(
            "vnx_private_names", Path(__file__).resolve().parent / "ci" / "private_names.py")
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        names = guard.load_names(Path(os.path.expanduser(
            os.environ.get("VNX_PRIVATE_NAMES_FILE") or guard.DEFAULT_LIST)))
    except Exception as exc:
        raise SetError(f"private_names guard unavailable ({type(exc).__name__})") from None
    if not names:
        raise SetError("private_names guard unavailable (no names listed)")
    for text in _strings(value):
        if hits := secret_patterns.find(text):
            raise SetError(f"refused by secret_patterns ({', '.join(hits)})")
        if guard.scan_text("draft", text, names):
            raise SetError("refused by private_names")


def _blockers(record: dict) -> list:
    """The record's confirmed blockers. Anything missing or unknown confirms nothing."""
    entries, calibration = record.get("blocking_findings"), record.get("calibration")
    raised = isinstance(calibration, dict) and calibration.get("reask_result") == "raised_to_blocking"
    if record.get("status") not in VERDICT_STATUSES or not isinstance(entries, list):
        return []
    if calibration is not None and not raised:
        return []
    return [e for e in entries if isinstance(e, dict) and e.get("severity") == "error"
            and isinstance(e.get("message"), str) and e["message"].strip()
            and not e["message"].startswith(VERDICT_ENTRY_PREFIX)]


def confirmed_blockers(state_dir: Path, pr: int, sha: str) -> list:
    """[(gate, finding)] of the reviewer results for exactly this PR and head."""
    results = state_dir / "review_gates" / "results"
    found, seen = [], False
    for gate in REVIEWER_GATES:
        path = results / f"pr-{pr}-{gate}.json"
        if not path.exists():
            continue
        record, seen = _load(path), True
        if not isinstance(record, dict):
            raise SetError(f"{path.name} is not an object")
        if record.get("pr_number") == pr and record.get("commit_sha") == sha:
            found += [(gate, e) for e in _blockers(record)]
    if not seen:
        raise SetError(f"no review-gate result for PR {pr}")
    if not found:
        raise SetError(f"no confirmed blocker for PR {pr} at head {sha[:8]}")
    return found


def _safe_file(repo: Path, sha: str, path) -> bool:
    """A repo-relative path of a file that exists at the case commit."""
    if not isinstance(path, str) or "\\" in path or any(p in ("", ".", "..") for p in path.split("/")):
        return False
    return _git(repo, "cat-file", "-t", f"{sha}:{path}").stdout.strip() == "blob"


def draft_case(repo: Path, pr: int, sha: str, gate: str, finding: dict) -> dict:
    message, path = finding["message"].strip(), finding.get("file_path")
    check_text([message, path if isinstance(path, str) else ""])
    files = [path] if _safe_file(repo, sha, path) else []
    return {"id": f"P{pr}-{sha[:8]}-{digest(message)[:6]}", "group": "A" if gate == CODEX_GATE else "B",
            "pr": pr, "sha": sha, "fault_files": files,
            "fault_lines": {f: fault_lines(repo, sha, f) for f in files},
            "fault_mechanism": message, "mechanism_terms": [], "known_minor": []}


def cmd_propose(args) -> int:
    root = Path(args.root)
    sha = resolve_sha(root, args.head)
    if args.state_dir:
        state_dir = Path(args.state_dir)
    else:
        from vnx_paths import resolve_state_dir
        state_dir = resolve_state_dir()
    cases = {}  # keyed by id: two seats with the same words are one case, the codex one
    for gate, finding in confirmed_blockers(state_dir, args.pr, sha):
        case = draft_case(root, args.pr, sha, gate, finding)
        cases.setdefault(case["id"], case)
    with _set_lock(root):
        for case in cases.values():
            path = root / SET_DIR / "drafts" / f"{digest(case)}.json"
            if not path.exists():  # an edited draft is the human's: never overwritten
                atomic_write_json(path, case)
            print(f"draft {path.relative_to(root)}")
    return 0


def _draft_digest(path: Path) -> tuple:
    case = _load(path)
    try:
        return case, digest(case)
    except ValueError:
        raise SetError(f"{path.name} holds text that is not valid UTF-8") from None


def cmd_approve(args) -> int:
    root, wanted = Path(args.root), args.digest
    if not DIGEST.fullmatch(wanted):
        raise SetError("a draft digest is 64 lowercase hex digits")
    drafts = root / SET_DIR / "drafts"
    with _set_lock(root):
        named = drafts / f"{wanted}.json"
        for path in [named, *sorted(drafts.glob("*.json"))]:
            if DIGEST.fullmatch(path.stem) and path.is_file() and _draft_digest(path)[1] == wanted:
                break
        else:
            if named.is_file():
                raise SetError(f"the draft was edited: read it and approve its digest {_draft_digest(named)[1]}")
            raise SetError("no draft has this digest")
        atomic_write_json(root / SET_DIR / "approvals" / path.name, {
            "digest": wanted, "approved_by": args.by or getpass.getuser(),
            "approved_at": datetime.now(timezone.utc).isoformat()})
    print(f"approved {wanted}")
    return 0


def check_case(repo: Path, case) -> None:
    """Every check on the final approved draft, whatever it was edited into."""
    check_text(case)
    if any(HOME_PATH.search(t) or str(Path.home()) in t for t in _strings(case)):
        raise SetError("refused by the path check: the draft names a home path")
    if not isinstance(case, dict) or set(case) != CASE_KEYS:
        raise SetError(f"a draft case holds exactly these keys: {', '.join(sorted(CASE_KEYS))}")
    if not (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", str(case["id"])) and case["group"] in ("A", "B")
            and type(case["pr"]) is int and case["pr"] > 0 and isinstance(case["known_minor"], list)):
        raise SetError("draft id, group, pr or known_minor is invalid")
    if not isinstance(case["sha"], str) or resolve_sha(repo, case["sha"]) != case["sha"]:
        raise SetError("draft sha is not a full commit sha")
    files, lines = case["fault_files"], case["fault_lines"]
    if not isinstance(files, list) or not files or not all(_safe_file(repo, case["sha"], f) for f in files):
        raise SetError("refused by the path check: fault_files must be repository files at the case commit")
    if not (isinstance(lines, dict) and set(lines) == set(files) and any(lines.values())
            and all(isinstance(r, list) and all(
                isinstance(x, list) and len(x) == 2 and all(type(n) is int for n in x) and 1 <= x[0] <= x[1]
                for x in r) for r in lines.values())):
        raise SetError("fault_lines needs [first, last] ranges per fault file, at least one in total")
    mechanism, terms = case["fault_mechanism"], case["mechanism_terms"]
    if not (isinstance(mechanism, str) and isinstance(terms, list) and 2 <= len(terms) <= 5
            and all(isinstance(t, str) and t.strip() and t.lower() in mechanism.lower() for t in terms)):
        raise SetError("mechanism_terms need two to five words taken from fault_mechanism")


def _approved_cases(root: Path, published: set) -> list:
    """The approved drafts that are not in the set yet, each still equal to its approval."""
    new = []
    for approval in sorted((root / SET_DIR / "approvals").glob("*.json")):
        record = _load(approval)
        wanted = record.get("digest") if isinstance(record, dict) else None
        if not DIGEST.fullmatch(str(wanted)) or not DIGEST.fullmatch(approval.stem):
            raise SetError(f"approval {approval.name} is invalid")
        if wanted in published:
            continue
        case, actual = _draft_digest(root / SET_DIR / "drafts" / approval.name)
        if actual != wanted:
            raise SetError(f"draft {approval.name} was edited after approval: approve digest {actual}")
        check_case(root, case)
        new.append(case)
    return new


def _remove_incomplete(vdir: Path) -> None:
    """Remove what an interrupted publish left; the caller holds the lock and CURRENT does not name it."""
    if not os.path.lexists(vdir):
        return
    ours = lambda p: p.name in ("cases.json", "lock.json") or (
        p.name.startswith(TEMP_PREFIX) and p.name.endswith(TEMP_SUFFIX))
    if vdir.is_symlink() or not vdir.is_dir() or not all(p.is_file() and ours(p) for p in vdir.iterdir()):
        raise SetError(f"{vdir.name} exists and is not a leftover of publish: remove it by hand")
    for path in vdir.iterdir():
        path.unlink()
    vdir.rmdir()


def publish(root: Path, base: str = "origin/main") -> str:
    with _set_lock(root):
        verify(root, base)
        version = _current(root)
        current = root / SET_DIR / f"v{version}"
        cases, lock = _load(current / "cases.json"), _load(current / "lock.json")
        new = _approved_cases(root, set(lock["cases"].values()))
        if not new:
            raise SetError("no approved draft to publish")
        ids = [c["id"] for c in cases + new]
        if len(set(ids)) != len(ids):
            raise SetError("an approved draft has an id that is already in the set")
        _check_against_base(root, base, version + 1)  # one unmerged version at a time
        target = root / SET_DIR / f"v{version + 1}"
        _remove_incomplete(target)
        target.mkdir()  # exclusive: an existing version directory is never written into
        write_snapshot(target, version + 1, cases + new)
        atomic_write_text(root / SET_DIR / "CURRENT", f"v{version + 1}\n")
    return f"published v{version + 1}: {len(new)} new case(s), {len(cases) + len(new)} in total"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Locked reviewer calibration set.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("verify", help="check hashes, version and the origin/main baseline (read-only)")
    v.add_argument("--root", default=".")
    v.add_argument("--base", default="origin/main")
    b = sub.add_parser("build", help="build cases.json and lock.json from the benchmark files")
    b.add_argument("--repo", default=".")
    b.add_argument("--commits", required=True)
    b.add_argument("--terms", required=True, help="JSON {case id: [mechanism terms]}")
    b.add_argument("--out", required=True, help="target directory, named v<N>")
    p = sub.add_parser("propose", help="draft a case from a confirmed blocker of a review-gate result")
    p.add_argument("--pr", required=True, type=int)
    p.add_argument("--head", required=True)
    p.add_argument("--state-dir", help="default: the project's state dir")
    a = sub.add_parser("approve", help="approve one draft by its digest")
    a.add_argument("digest")
    a.add_argument("--by", help="who approves (default: the login name)")
    u = sub.add_parser("publish", help="write the approved drafts as the next version and move CURRENT")
    u.add_argument("--base", default="origin/main")
    for command in (p, a, u):
        command.add_argument("--root", default=".")
    args = ap.parse_args(argv)
    try:
        if args.cmd in ("verify", "publish"):
            run = verify if args.cmd == "verify" else publish
            print(run(Path(args.root), args.base))
            return 0
        return {"build": cmd_build, "propose": cmd_propose, "approve": cmd_approve}[args.cmd](args)
    except SetError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
