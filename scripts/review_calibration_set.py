#!/usr/bin/env python3
"""Locked reviewer calibration set: build it, verify it (ADR-103).

Layout under benchmarks/reviewer_calibration/: CURRENT (text ``v<N>``), v<N>/cases.json, v<N>/lock.json.
``verify`` is read-only: exit 0 and a one-line summary when valid, exit 1 and a named reason otherwise.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from atomic_io import atomic_write_text  # noqa: E402

SET_DIR = "benchmarks/reviewer_calibration"
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)
VERSION = re.compile(r"v([1-9][0-9]*)")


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
    atomic_write_text(out / "cases.json", "[\n" + ",\n".join(canonical(c) for c in sorted(cases, key=lambda c: c["id"])) + "\n]\n")
    atomic_write_text(out / "lock.json", lock_text(make_lock(version, cases)))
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
    args = ap.parse_args(argv)
    try:
        if args.cmd == "verify":
            print(verify(Path(args.root), args.base))
            return 0
        return cmd_build(args)
    except SetError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
