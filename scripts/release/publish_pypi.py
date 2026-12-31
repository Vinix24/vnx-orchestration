#!/usr/bin/env python3
"""Check one wheel and, with ``--upload``, hand it to ``twine``. An upload cannot be undone.

Exit 1: a check refused. With ``--upload`` the exit code is twine's. twine asks for the token, never this script.
"""
from __future__ import annotations

import argparse
import http.client
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.request
import zipfile
from email.parser import Parser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
from engine_commit import COMMIT_FILE  # noqa: E402

PROJECT = "vnx-orchestration"
INDEX_URL = f"https://pypi.org/pypi/{PROJECT}/json"


class Refused(Exception):
    def __init__(self, check: str, why: str) -> None:
        super().__init__(f"REFUSED {check}: {' '.join(why.split())}")


def _passed(check: str, what: str) -> None:
    print(f"OK {check}: {what}", flush=True)


def check_wheel(files: list[str], version: str) -> tuple[Path, str]:
    """The one wheel of this project and ``version``, and the commit it was built from."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise Refused("version", f"--version {version!r} is not X.Y.Z")
    if len(files) != 1:
        raise Refused("one file", f"{len(files)} files were given")
    path = Path(files[0]).resolve()
    if path.suffix != ".whl" or not path.is_file():
        raise Refused("wheel", f"{path.name} is not an existing .whl file")
    name = path.name.split("-")
    if len(name) not in (5, 6) or name[:2] != [PROJECT.replace("-", "_"), version]:
        raise Refused("wheel name", f"{path.name} is not {PROJECT} {version}")
    try:
        with zipfile.ZipFile(path) as wheel:
            metadata = [n for n in wheel.namelist() if re.fullmatch(r"[^/]+\.dist-info/METADATA", n)]
            if len(metadata) != 1:
                raise Refused("wheel metadata", f"{len(metadata)} METADATA files")
            fields = Parser().parsestr(wheel.read(metadata[0]).decode("utf-8"), headersonly=True)
            if (fields["Name"], fields["Version"]) != (PROJECT, version):
                raise Refused("wheel metadata", f"it says {fields['Name']} {fields['Version']}")
            try:
                commit = wheel.read(f"vnx_orchestration/{COMMIT_FILE}").decode("utf-8").strip()
            except KeyError:
                raise Refused("build commit", f"the wheel has no vnx_orchestration/{COMMIT_FILE}") from None
    except (OSError, UnicodeDecodeError, zipfile.BadZipFile) as exc:
        raise Refused("wheel", f"cannot read {path.name}: {exc}") from exc
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise Refused("build commit", f"{COMMIT_FILE} does not hold one full commit id")
    _passed("wheel", f"{path.name}, built from {commit[:12]}")
    return path, commit


def _git(*args: str) -> "subprocess.CompletedProcess[str]":
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, env=env, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused("git", f"git {args[0]} did not run: {exc}") from exc


def _fetched(check: str, ref: str) -> str:
    """The commit of ``ref`` on origin now; a local tag or branch is never asked."""
    for args in (("fetch", "--no-tags", "origin", ref), ("rev-parse", "--verify", "FETCH_HEAD^{commit}")):
        done = _git(*args)
        if done.returncode != 0:
            raise Refused(check, f"cannot fetch {ref} from origin: {done.stderr}")
    return done.stdout.strip()


def check_commit(commit: str, version: str) -> None:
    tagged = _fetched("tag", f"refs/tags/v{version}")
    if tagged != commit:
        raise Refused("tag", f"v{version} stands on {tagged[:12]}, the wheel is built from {commit[:12]}")
    _passed("tag", f"v{version} stands on the commit of the wheel")
    ancestor = _git("merge-base", "--is-ancestor", commit, _fetched("main", "refs/heads/main"))
    if ancestor.returncode != 0:
        raise Refused("main", f"{commit[:12]} is not shown to be on origin/main {ancestor.stderr}")
    _passed("main", "the commit is on origin/main")


def check_index(version: str) -> None:
    """Only a readable release list without ``version`` is permission."""
    try:
        with urllib.request.urlopen(INDEX_URL, timeout=30) as answer:
            releases = json.load(answer)["releases"]
        if not isinstance(releases, dict):
            raise ValueError("'releases' is not an object")
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as exc:
        raise Refused("index", f"not measured, cannot read {INDEX_URL}: {exc!r}") from exc
    if version in releases:
        raise Refused("index", f"PyPI already has {PROJECT} {version}")
    _passed("index", f"PyPI does not have {version}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--wheel", required=True, nargs="+", action="extend")
    parser.add_argument("--version", required=True)
    parser.add_argument("--upload", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.upload and importlib.util.find_spec("twine") is None:
            raise Refused("twine", f"not installed: {shlex.quote(sys.executable)} -m pip install twine")
        path, commit = check_wheel(args.wheel, args.version)
        check_commit(commit, args.version)
        check_index(args.version)
    except Refused as refusal:
        print(refusal, file=sys.stderr)
        return 1
    command = [sys.executable, "-m", "twine", "upload", str(path)]
    if not args.upload:
        print(f"checked only; with --upload this runs: {shlex.join(command)}")
        return 0
    return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
