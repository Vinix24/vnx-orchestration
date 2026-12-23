#!/usr/bin/env python3
"""Private-name guard (public-repo-names PN-3): names from a list outside the repo.

List: ``VNX_PRIVATE_NAMES_FILE`` (default ``~/.config/vnx/private-names.txt``), one name per line,
``#`` comments ignored. Case-insensitive whole words (a letter or digit next to it makes a longer
word); a name with spaces matches as a phrase. Output never carries a name (CI logs are public):
``path:line: private name #<k>``, k the name's line in the list; a path segment holding a name
prints as ``<withheld>``. A name may not contain ``/``. Exit 0 clean, 1 findings or a list missing in CI, 2 error.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_LIST = "~/.config/vnx/private-names.txt"
WITHHELD = "<withheld>"


class ScanError(Exception):  # a scan that cannot complete; the message carries no raw path
    pass


def load_names(path: Path) -> list:
    """[(k, compiled pattern)], k the 1-based line of the name in the list file."""
    out = []
    for k, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        name = raw.strip()
        if name and not name.startswith("#"):
            if "/" in name:  # a name spanning path segments could not be redacted per segment
                raise ScanError(f"private-names list line {k}: a name may not contain '/'")
            body = r"\s+".join(re.escape(part) for part in name.split())
            out.append((k, re.compile(rf"(?<![^\W_]){body}(?![^\W_])", re.IGNORECASE)))
    return out


def safe_path(path: str, names: list) -> str:
    """The path with every segment that holds a listed name replaced by <withheld>."""
    return "/".join(WITHHELD if any(rx.search(p) for _, rx in names) else p for p in path.split("/"))


def scan_text(label: str, text: str, names: list) -> list:
    """['label:line: private name #k'] for every (line, name) hit, in line order."""
    hits = set()
    for k, rx in names:
        for m in rx.finditer(text):
            hits.add((text.count("\n", 0, m.start()) + 1, k))
    return [f"{label}:{line}: private name #{k}" for line, k in sorted(hits)]


def scan_path(path: str, names: list) -> list:
    """['<redacted path>: private name #k'] for every listed name inside the tracked path."""
    return [f"{safe_path(path, names)}: private name #{k}" for k, rx in names if rx.search(path)]


def _git(root: Path, *args: str, stdin: bytes | None = None) -> bytes:
    proc = subprocess.run(["git", "-C", str(root), *args], input=stdin, capture_output=True)
    if proc.returncode != 0:
        raise ScanError(f"git {args[0]} failed (exit {proc.returncode})")
    return proc.stdout


def _blobs(root: Path, prefix: str, paths: list) -> dict:
    """{path: bytes} of ``<prefix>:<path>`` objects, read in one cat-file batch."""
    if any("\n" in p for p in paths):
        raise ScanError("a tracked path contains a newline")
    out = _git(root, "cat-file", "--batch", stdin="".join(f"{prefix}:{p}\n" for p in paths).encode())
    blobs, pos = {}, 0
    for p in paths:
        end = out.index(b"\n", pos)
        header = out[pos:end].split()
        if len(header) != 3:
            raise ScanError("git cat-file could not read a tracked file")
        size = int(header[2])
        blobs[p] = out[end + 1:end + 1 + size]
        pos = end + 2 + size
    return blobs


def _contents(root: Path, args) -> dict:
    if args.text_only:
        return {}
    if args.rev:
        listing = _git(root, "ls-tree", "-r", "-z", "--name-only", "--end-of-options", args.rev)
    else:
        listing = _git(root, *(("diff", "--cached", "--name-only", "--diff-filter=ACMR") if args.staged
                                else ("ls-files",)), "-z")
    paths = [p for p in listing.decode("utf-8", "surrogateescape").split("\0") if p]
    return _blobs(root, args.rev or "", paths) if args.rev or args.staged else {p: root / p for p in paths}


def scan(root: Path, args, names: list, stdin_text: str | None) -> list:
    findings = []
    for path, data in sorted(_contents(root, args).items()):
        findings += scan_path(path, names)  # a path is published like its contents, binary or not
        if isinstance(data, Path):
            try:
                data = os.readlink(data).encode() if data.is_symlink() else data.read_bytes()
            except OSError as exc:
                raise ScanError(f"{safe_path(path, names)}: unreadable ({type(exc).__name__})") from None
        if b"\0" in data[:8000]:  # binary, as git grep treats it
            continue
        findings += scan_text(safe_path(path, names), data.decode("utf-8", "replace"), names)
    if stdin_text is not None:
        findings += scan_text("<stdin>", stdin_text, names)
    return findings


def _missing_list() -> int:
    if os.environ.get("CI") != "true":
        print("warning: private names list missing; private-name scan skipped", file=sys.stderr)
        return 0
    if os.environ.get("VNX_PRIVATE_NAMES_FORK_PR") == "true":
        print("::notice::private names list missing on a fork PR; the pull_request_target job scans it")
        return 0
    print("private names list missing", file=sys.stderr)
    return 1


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(description="Scan for names from a private list outside the repo.")
    ap.add_argument("--root", default=".")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--rev")
    src.add_argument("--staged", action="store_true")
    src.add_argument("--text-only", action="store_true")
    ap.add_argument("--stdin", action="store_true")
    args = ap.parse_args(argv)
    list_path = Path(os.path.expanduser(os.environ.get("VNX_PRIVATE_NAMES_FILE") or DEFAULT_LIST))
    try:
        names = load_names(list_path)
    except (FileNotFoundError, NotADirectoryError):  # only an absent list is "missing"; a denied one is an error below
        names = []
    except (OSError, UnicodeDecodeError) as exc:
        print(f"private names list unreadable ({type(exc).__name__})", file=sys.stderr)
        return 2
    except ScanError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not names:
        return _missing_list()
    try:
        findings = scan(Path(args.root), args, names, sys.stdin.read() if args.stdin else None)
    except ScanError as exc:
        print(f"private-name scan failed: {exc}", file=sys.stderr)
        return 2
    if findings:
        print("\n".join(findings))
        print(f"{len(findings)} private-name finding(s)", file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
