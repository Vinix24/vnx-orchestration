"""lane_publication.py — the lane pushes the pinned commit and opens the PR (ADR-100 decision 3).

The builder only commits. After the worker exits the lane pins the worktree HEAD,
pushes that sha with an explicit refspec through *trusted git*, and opens or
updates the PR through ``gh_pr_ensure.ensure_pr``. A new PR gets the subject and body of the
first commit that is not a merge in the published part of ``base_sha..HEAD`` (first parent),
read through the trusted bare repository (never a file in the worktree); the body always names
the dispatch id. Without such a subject the pinned commit decides, then the auto title. PR metadata written by the worker (``.vnx/pr/*``) is never read.

Trusted git: the push runs from a lane-owned bare repository whose object store
is the worktree's common dir (``objects/info/alternates``). Git therefore reads no
configuration of the project's repository (no ``core.hooksPath``,
``credential.helper`` or ``url.*.insteadOf`` from the worktree or common dir), only the
operator's global configuration. ``core.hooksPath`` is additionally pointed at an empty
lane-owned directory. The push target is not read here at all: the envelope captures the raw
remote URL (``read_remote_url``, no ``insteadOf`` applied) BEFORE the worker starts and passes
it in, because a worktree shares ``remote.origin.url`` with the project through the common dir
and the worker could rewrite it.

BILLING SAFETY: No Anthropic SDK. CLI-only (git/gh via subprocess).
"""

from __future__ import annotations

import ast
import json
import logging
import os
import re
import stat
import subprocess
import tempfile
from bisect import bisect_left
from contextlib import contextmanager
import dataclasses
from dataclasses import dataclass
from functools import cache
from itertools import chain
from pathlib import Path
from typing import Iterable, Optional

import publication_names
import publication_record
import secret_patterns
from gh_failure import RATE_LIMITED
from gh_pr_ensure import ensure_pr

LANE_PATHS = ((".vnx/pr", "pr_metadata_in_commit"), (".vnx/report", "report_in_commit"),
              (".vnx/inputs", "inputs_in_commit"))
_SHA_RE = re.compile(r"[0-9a-f]{40,64}")
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
PUSH_TIMEOUT_S = 120
LS_REMOTE_TIMEOUT_S = 30
REPORT_SUBDIR = (".vnx", "report")
REPORT_SUFFIXES = (".md", ".junit.xml")
REPORT_MAX_BYTES = 2 * 1024 * 1024
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
PRE_PUSH_VERDICTS = ("green", "red", "no_command", "dirty")
PRE_PUSH_MAX_LINES, PRE_PUSH_MAX_BYTES = 60, 8 * 1024
PRE_PUSH_CAUSES = ("sandbox_refused", "test_failure", "unknown")
PR_TITLE_MAX_CHARS = 256
PR_BODY_MAX_BYTES = 64 * 1024
SCAN_MAX_OBJECT_BYTES = 5 * 1024 * 1024  # a larger blob or commit is refused, never skipped

# A secret_assignment value that is code, not a literal (OI-3322). Judged on the whole value, never on
# a file name. A placeholder must be a one-line value and names only: no shell default, no glued tail.
# No code value is excused with a secret-shaped quoted literal in it.
# "<secret>" needs no branch: the pattern itself never matches it.
_NAME = r"[A-Za-z_]\w*"
_SUBSCRIPT = r"""\[(?:'[^'\n]*'|"[^"\n]*"|\d+)\]"""
_CODE_VALUE_RE = re.compile(
    rf"(?P<call>lambda(?=[ \t:*])|{_NAME}(?:\.{_NAME})*\()"
    rf"|(?:(?P<d>\$)?\{{{_NAME}(?:\.{_NAME}|{_SUBSCRIPT})*(?:![rsa])?(?(d)|(?::[^{{}}\n]*)?)\}}|\${_NAME}"
    r"|(?P<lit>(?:True|False|None|[+-]?\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)(?![\w.])"
    r"""|(?P<q>["'`])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?P=q)))"""
    r"""(?=[,;:.)\]}|]*(?:\\[nrt])*["'`]?[,;:.)\]}|]*(?:\s|$))"""
)
_QUOTED_SECRET_RE = re.compile(
    r"""["'`]\s*(?=[^"'`\n]*\d)(?=[^"'`\n]*[A-Za-z])[A-Za-z0-9+/=_.-]{16,}\s*["'`]""")
# A value whose end is not found within these bounds is never excused. It counts when an added line
# lies between the match start and these bounds after the value's start, not anywhere in the file.
VALUE_MAX_LINES = 50
VALUE_MAX_CHARS = 4000
# A literal is excused only as the complete argument value: blanks (a newline too), then "," or ")".
_CLOSES_ARGUMENT_RE = re.compile(r"\s*[,)]")
# A plain value as it is written: a number in another base can be a key, and an empty container can hold a comment.
_PLAIN_VALUE_RE = re.compile(
    r"""True|False|None|[+-]?\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?|\{\s*\}|\[\s*\]|\(\s*\)|""|''""")
_OUTER_CLOSE_RE = re.compile(r"[,;:.)\]}|+]*(?:\s|$)")
_BRACKETS = {"(": ")", "[": "]", "{": "}"}
_HUNK_RE = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PublishOutcome:
    ok: bool
    reason: Optional[str] = None  # reason code on failure
    pr_number: Optional[int] = None
    sha: Optional[str] = None
    detail: str = ""  # what the lane fell back on (e.g. auto title), for the receipt
    pre_push: str = ""  # green, no_command, red, dirty, stale or not_run (the builder's pre-push record)
    pre_push_lines: "tuple[str, ...]" = ()  # the red lines, masked and capped
    pushed: Optional[bool] = False  # True once the push landed, also without a PR; None: git broke off, unknown where


def _git(*args: str, cwd: "Path | str", timeout: int = 30,
         env: "Optional[dict]" = None) -> "subprocess.CompletedProcess[str]":
    # --no-replace-objects: a worker-writable refs/replace/* must not change what the lane
    # inspects; the inspected tree has to be the tree that gets published.
    return subprocess.run(["git", "--no-replace-objects", *args], cwd=str(cwd),
                          capture_output=True, text=True, errors="replace", timeout=timeout, env=env)


def check_pinned_tree(wt_path: Path, sha: str) -> Optional[str]:
    """Reason code if the pinned commit's tree holds lane-owned paths, else None."""
    for path, reason in LANE_PATHS:
        proc = _git("ls-tree", "-r", "--name-only", sha, "--", path, cwd=wt_path)
        if proc.returncode != 0:
            return "pinned_tree_unreadable"  # fail closed: cannot prove the tree is clean
        if proc.stdout.strip():
            return reason
    return None


def _push_goes_elsewhere(env: dict, tmp: str, remote_url: str) -> str:
    """``""`` only when git, with this env, reads and pushes *remote_url* at one address, else why not."""
    keys = _git("config", "--list", "--name-only", "-z", cwd=tmp, env=env)
    taken = ("remote.vnxpub.", f"remote.{remote_url}.")  # such a section redirects the probe or the push
    if keys.returncode or any(key.startswith(taken) for key in keys.stdout.split("\0")) \
            or _git("config", "remote.vnxpub.url", remote_url, cwd=tmp, env=env).returncode:
        return "push_url_unresolved"
    read, push = (_git("remote", "get-url", "--all", *flag, "vnxpub", cwd=tmp, env=env) for flag in ((), ("--push",)))
    if read.returncode or push.returncode or not push.stdout.strip():
        return "push_url_unresolved"
    return "" if read.stdout == push.stdout else "push_url_differs"


def _ls_remote(env: dict, tmp: str, remote_url: str) -> "tuple[Optional[str], str]":
    """``(every ref of the remote, "")`` or ``(None, why)``; a failure or timeout gets one more try."""
    why = ""
    for _ in range(2):
        try:
            proc = subprocess.run(
                ["git", "-c", "protocol.ext.allow=never", "ls-remote", "--symref", remote_url],
                cwd=tmp, env=env, capture_output=True, text=True, errors="replace", timeout=LS_REMOTE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            why = "ls_remote_timeout"
            continue
        if proc.returncode == 0:
            return proc.stdout, ""
        why = f"ls_remote_failed rc={proc.returncode}"
    return None, why


def fetch_remote_branch(env: dict, tmp: str, remote_url: str, ref: str) -> Optional[str]:
    """Fetch *ref* into the temporary repository of *env*; the commit it holds, or None."""
    got = _git("-c", "protocol.ext.allow=never", "fetch", "-q", "--no-tags", remote_url, ref,
               cwd=tmp, env=env, timeout=PUSH_TIMEOUT_S)
    head = _git("rev-parse", "--verify", "FETCH_HEAD^{commit}", cwd=tmp, env=env)
    return head.stdout.strip() if got.returncode == 0 and head.returncode == 0 else None


def _main_branch(env: dict, tmp: str, remote_url: str, rows: "list[list[str]]") -> "tuple[Optional[str], str]":
    """``(sha, "")`` of ``main``, else of the branch the remote ``HEAD`` names, with its object in the store."""
    ref = "refs/heads/main"
    if not any(row[1:] == [ref] for row in rows):  # exact ref names only: a tail match is another ref
        named = [row[0][5:] for row in rows if row[1:] == ["HEAD"] and row[0].startswith("ref: refs/heads/")]
        ref = named[0] if len(named) == 1 else ref
    found = [row[0] for row in rows if row[1:] == [ref] and _SHA_RE.fullmatch(row[0])]
    if len(found) != 1:
        return None, "ls_remote_no_main"
    kind = _git("cat-file", "-t", found[0], cwd=tmp, env=env)
    if kind.returncode == 0 and kind.stdout.strip() == "commit":
        return found[0], ""
    fetched = fetch_remote_branch(env, tmp, remote_url, ref)
    return (fetched, "") if fetched else (None, "main_object_missing")


def _remote_state(env: dict, tmp: str, remote_url: Optional[str]) -> "tuple[Optional[str], str, set[str]]":
    """``(main sha or None, why, every commit a ref of the remote is exactly at)``.

    The remote itself is asked: a ref in the worktree or common dir is worker-writable. *why* never
    carries git output, which can name a URL with credentials.
    """
    if not remote_url or remote_url.startswith("-"):
        return None, "remote_url_unresolved", set()
    tips: "set[str]" = set()
    step = "push_url_check"  # names the call that timed out; the listing answers its own timeout
    try:
        if why := _push_goes_elsewhere(env, tmp, remote_url):
            return None, why, tips
        out, why = _ls_remote(env, tmp, remote_url)
        step = "main_object"
        if out is None:
            return None, why, tips
        rows = [line.split("\t") for line in out.splitlines()]
        tips = {row[0] for row in rows if len(row) == 2 and _SHA_RE.fullmatch(row[0])}
        return (*_main_branch(env, tmp, remote_url, rows), tips)
    except subprocess.TimeoutExpired:
        return None, f"{step}_timeout", tips
    except OSError as exc:
        return None, f"ls_remote_os_error {type(exc).__name__}", tips


def _remote_main(env: dict, tmp: str, remote_url: Optional[str]) -> "tuple[Optional[str], str]":
    """``(sha, "")`` of the push destination's main branch, else ``(None, why)``."""
    return _remote_state(env, tmp, remote_url)[:2]


def _is_related(env: dict, tmp: str, *args: str) -> bool:
    """``git merge-base`` as a yes or no; an exit code other than 0 or 1 answers neither."""
    code = _git("-c", "core.commitGraph=false", "merge-base", *args, cwd=tmp, env=env).returncode
    if code not in (0, 1):
        raise _ScanRefused("ancestry_unknown")
    return code == 0


def _published_range(env: dict, tmp: str, base_sha: str, sha: str,
                     remote_url: Optional[str]) -> "tuple[list[str], Optional[str], str]":
    """``(revision args, remote main sha, note)`` for the commits the push would publish.

    A base is left out only when the remote holds it. Raises ``_ScanRefused`` when that cannot be proven.
    """
    main, why, tips = _remote_state(env, tmp, remote_url)
    if main is None:
        if base_sha not in tips:
            raise _ScanRefused(_joined("base_not_on_remote" if tips else "", why))
        return [f"{base_sha}..{sha}"], None, f"published_range_fallback: {why}, scanned base..sha"
    if not _is_related(env, tmp, sha, main):
        raise _ScanRefused("no_common_history")
    held = [base_sha] if _is_related(env, tmp, "--is-ancestor", base_sha, main) else []
    return [sha, "--not", *held, main], main, ""


def _pushed_names(env: dict, tmp: str, revs: "list[str]", *only: str) -> "tuple[list[str], str]":
    """``(paths, error)``: every path a commit in *revs* touches; *only* narrows the kinds of change.

    Every commit is listed on its own, so a file added and removed again is still found. Git runs without
    the commit-graph; --root and --ignore-submodules overrule the operator's git config.
    """
    log = _git("-c", "core.commitGraph=false", "log", "--diff-merges=separate", "--no-renames", "--no-show-signature",
               "--root", "--ignore-submodules=none", "--format=", "--name-only", "-z", *only, *revs, "--", cwd=tmp, env=env)
    if log.returncode != 0:
        return [], f"git log rc={log.returncode}: {log.stderr.strip()[:400]}"
    return [name.lstrip("\n") for name in log.stdout.split("\0")], ""


def check_pushed_range(wt_path: Path, base_sha: Optional[str], sha: str,
                       remote_url: Optional[str] = None) -> "tuple[Optional[str], str]":
    """``(reason, detail)`` if a commit the push publishes touches a lane-owned path, else ``(None, note)``.

    The commits are those the remote does not hold yet (``_published_range``); a range that cannot be
    proven is ``pushed_range_unknown``. *note* is empty, or names why the remote main was not known.

    Git runs in the trusted bare repo without the commit-graph (``_pushed_names``): grafts, a shallow file or config that the
    builder can write in the common dir must not hide a commit that the push would send.
    """
    unknown = "pushed_range_unknown"
    if not base_sha or not _SHA_RE.fullmatch(base_sha):
        return unknown, f"base sha missing or malformed: {base_sha!r}"
    with _trusted_bare(wt_path) as (env, _hooks, tmp, error):
        if error:
            return unknown, error
        graph_off = ("-c", "core.commitGraph=false")
        ancestor = _git(*graph_off, "merge-base", "--is-ancestor", base_sha, sha, cwd=tmp, env=env)
        if ancestor.returncode != 0:
            return unknown, f"base {base_sha} is not a proven ancestor (rc={ancestor.returncode})"
        try:
            revs, _main, note = _published_range(env, tmp, base_sha, sha, remote_url)
        except _ScanRefused as exc:
            return unknown, str(exc)
        touched, error = _pushed_names(env, tmp, revs)
    if error:
        return unknown, _joined(error, note)
    for path, reason in LANE_PATHS:
        for name in touched:
            if name == path or name.startswith(f"{path}/"):
                return reason, _joined(f"a pushed commit touches {name}", note)
    return None, note


def _joined(*details: str) -> str:
    """The non-empty details once each, in order."""
    return "; ".join(dict.fromkeys(d for d in details if d))


def pre_push_state(wt_path: Path, dispatch_id: str, sha: str) -> "tuple[str, tuple[str, ...], str]":
    """``(state, red_lines, cause)`` from the builder's ``.vnx/report/<id>.pre-push.json``, read as data only.
    Only ``red`` on the pinned sha blocks. A missing, unreadable, malformed or unknown record is
    ``not_run``, one for another sha or tree is ``stale``: both publish, neither counts as green.
    ``cause`` (ADR-100 A6) is ``""`` unless red; it is shown, never branched on.
    """
    if not _ID_RE.match(dispatch_id or "") or ".." in dispatch_id:
        return "not_run", (), ""
    data, why = _read_regular(Path(wt_path), (*REPORT_SUBDIR, f"{dispatch_id}.pre-push.json"))
    if data is None:
        return "not_run", (), ""
    try:
        rec = json.loads(data, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    except (ValueError, RecursionError):
        return "not_run", (), ""
    verdict = rec.get("verdict") if isinstance(rec, dict) else None
    if verdict not in PRE_PUSH_VERDICTS or not isinstance(rec.get("head_sha"), str):
        return "not_run", (), ""
    if rec["head_sha"] != sha:
        return "stale", (), ""
    if verdict == "red":
        raw = rec.get("lines")
        lines = [str(x) for x in raw[-PRE_PUSH_MAX_LINES:]] if isinstance(raw, list) else []
        text = secret_patterns.mask("\n".join(lines))
        cause = rec.get("cause") if rec.get("cause") in PRE_PUSH_CAUSES else "unknown"
        return "red", tuple(text.encode("utf-8")[-PRE_PUSH_MAX_BYTES:].decode("utf-8", "ignore").splitlines()), cause
    tree = _git("rev-parse", f"{sha}^{{tree}}", cwd=wt_path)
    if tree.returncode != 0 or rec.get("tree") != tree.stdout.strip():
        return "stale", (), ""
    return verdict, (), ""


def read_remote_url(repo_root: Path) -> Optional[str]:
    """Raw ``remote.origin.url`` (no insteadOf) of the project root; None when unusable.

    Call this BEFORE the worker starts: the worker shares this config through the common dir.
    """
    proc = _git("config", "--local", "--get", "remote.origin.url", cwd=repo_root)
    url = proc.stdout.strip()
    if proc.returncode != 0 or not url or url.startswith("-"):
        return None
    return url


@contextmanager
def _trusted_bare(wt_path: Path):
    """Yield ``(env, hooks, tmp, error)``: a lane-owned bare repo borrowing the worktree's objects."""
    common = _git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=wt_path)
    if common.returncode != 0:
        yield None, None, None, "git_common_dir_unresolved"
        return
    with tempfile.TemporaryDirectory(prefix="vnx-lane-push-") as tmp:
        bare, hooks = Path(tmp) / "git", Path(tmp) / "hooks"
        hooks.mkdir()
        if _git("init", "--bare", "-q", f"--template={hooks}", str(bare), cwd=tmp).returncode != 0:
            yield None, None, None, "trusted_git_init_failed"
            return
        alt = bare / "objects" / "info"
        alt.mkdir(parents=True, exist_ok=True)
        (alt / "alternates").write_text(str(Path(common.stdout.strip()) / "objects") + "\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k == "GIT_SSH_COMMAND"}
        env["GIT_DIR"] = str(bare)
        yield env, hooks, tmp, None


def trusted_push(*, wt_path: Path, sha: str, ref: str, remote_url: Optional[str]) -> Optional[str]:
    """Push ``<sha>:refs/heads/<ref>`` to *remote_url*; return an error string, or None on success."""
    if not _REF_RE.match(ref) or ".." in ref or ref.endswith(".lock"):
        return f"invalid_ref: {ref!r}"
    if not remote_url or remote_url.startswith("-"):
        return "remote_url_unresolved"
    with _trusted_bare(wt_path) as (env, hooks, tmp, error):
        if error:
            return error
        try:
            proc = subprocess.run(
                ["git", "-c", f"core.hooksPath={hooks}", "-c", "protocol.ext.allow=never",
                 "push", "--no-verify", remote_url, f"{sha}:refs/heads/{ref}"],
                cwd=tmp, env=env, capture_output=True, text=True, timeout=PUSH_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            return f"push_timeout after {PUSH_TIMEOUT_S}s"
        if proc.returncode != 0:
            return f"push_failed rc={proc.returncode}: {(proc.stderr or '').strip()[:400]}"
    return None


def failed_push_state(error: str, *, started: bool) -> Optional[bool]:
    """What a failed push did to the remote: ``False`` when nothing reached it, else ``None`` (unknown).

    *error* is what git wrote. Its own ``[rejected]`` or ``[remote rejected]`` proves a refusal, and a push that
    never *started* sent nothing. After a timeout or a lost connection the remote may hold the commit.
    """
    return None if started and "rejected]" not in error else False


def commit_message(wt_path: Path, sha: str) -> "tuple[str, str]":
    """``(subject, body)`` of *sha*, read through the trusted bare repo; ``("", "")`` when unreadable.

    ``--no-replace-objects`` keeps a worker-written ``refs/replace/*`` from changing the text.
    An unreadable message is the same as an empty subject: the caller falls back to the auto title.
    """
    with _trusted_bare(wt_path) as (env, _hooks, tmp, error):
        if error:
            return "", ""
        proc = subprocess.run(
            ["git", "--no-replace-objects", "log", "-1", "--format=%s%x00%b", sha],
            cwd=tmp, env=env, capture_output=True, timeout=30,
        )
    if proc.returncode != 0:
        return "", ""
    subject, _, body = proc.stdout.decode("utf-8", "replace").partition("\x00")
    return subject.strip()[:PR_TITLE_MAX_CHARS], body.strip()


def _first_commit(wt_path: Path, base_sha: str, sha: str, remote_url: Optional[str]) -> str:
    """The oldest published first-parent commit after *base_sha* that is no merge; ``""`` when unreadable or none."""
    try:
        with _trusted_bare(wt_path) as (env, _hooks, tmp, error):
            if error:
                return ""
            revs = _published_range(env, tmp, base_sha, sha, remote_url)[0]
            # ^base goes before a "--not": behind it, git would include the base again.
            found = _scan_git(env, tmp, ["rev-list", "--first-parent", "--no-merges", "--reverse",
                                         revs[0], f"^{base_sha}", *revs[1:], "--"], "first_commit")
    except (_ScanRefused, subprocess.SubprocessError, OSError):
        return ""  # the pinned commit decides; the secret check reads this range again and refuses
    return next(iter(found.decode().split()), "")


def _pr_text(dispatch_id: str, wt_path: Path, base_sha: str, sha: str,
             remote_url: Optional[str]) -> "tuple[str, str, str]":
    """``(title, body, fallback_detail)``; the dispatch id is always in the body.

    The text is that of ``_first_commit``, so a later repair does not name the PR. Without a
    readable subject there, the pinned commit decides, and after that the auto title.
    """
    footer = f"Opened by the VNX lane for dispatch `{dispatch_id}`."
    first = _first_commit(wt_path, base_sha, sha, remote_url)
    subject, body = commit_message(wt_path, first) if first else ("", "")
    if not subject:
        subject, body = commit_message(wt_path, sha)
    if not subject:
        return f"dispatch({dispatch_id}): auto-created by VNX envelope lane", footer, "auto_title"
    room = PR_BODY_MAX_BYTES - len(footer.encode()) - 2
    body = body.encode("utf-8")[:room].decode("utf-8", "ignore")
    return subject, (f"{body}\n\n{footer}" if body else footer), ""


class _ScanRefused(Exception):
    """A published byte could not be read. The message names the step, never a name or content."""


def _scan_git(env: dict, tmp: str, args: "list[str]", step: str, stdin: Optional[bytes] = None) -> bytes:
    cmd = ["git", "--no-replace-objects", "-c", "core.commitGraph=false", *args]
    proc = subprocess.run(cmd, cwd=tmp, env=env, input=stdin, capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise _ScanRefused(step)
    return proc.stdout


def _object_bytes(env: dict, tmp: str, oid: str, kind: str) -> bytes:
    """The whole object. Its type must be *kind*: git would peel a tag."""
    step = f"unreadable_{kind}"
    head = _scan_git(env, tmp, ["cat-file", "--batch-check"], step, f"{oid}\n".encode()).split()
    if len(head) != 3 or head[1] != kind.encode() or not head[2].isdigit():
        raise _ScanRefused(step)
    if int(head[2]) > SCAN_MAX_OBJECT_BYTES:
        raise _ScanRefused(f"{kind}_too_large")
    data = _scan_git(env, tmp, ["cat-file", kind, oid], step)
    if len(data) != int(head[2]):
        raise _ScanRefused(step)
    return data


def _added_lines(env: dict, tmp: str, old: str, new: str) -> "set[int]":
    """Zero-based numbers of the lines blob *new* adds to blob *old*. Only hunk headers are read."""
    out = _scan_git(env, tmp, ["diff", "--text", "--no-ext-diff", "--no-textconv", "--no-color",
                               "--unified=0", "--inter-hunk-context=0", old, new], "line_diff")
    hunks = [_HUNK_RE.match(line) for line in out.split(b"\n") if line.startswith(b"@@")]
    if not hunks or None in hunks:  # two different blobs always have a hunk
        raise _ScanRefused("line_diff")
    return {n for h in hunks for n in range(int(h[1]) - 1, int(h[1]) - 1 + int(h[2] or 1))}


def _commit_entries(env: dict, tmp: str, commit: str) -> "dict[tuple[str, bytes], list[tuple[str, str, str]]]":
    """``{(new mode, path): [(old mode, old id, new id), ...]}``, one item per parent that differs."""
    # -t lists directory names too; --root and --ignore-submodules overrule the operator's git config.
    changes = iter(_scan_git(env, tmp, [
        "log", "-1", "--no-show-signature", "--format=", "--diff-merges=separate", "--no-renames", "--root",
        "--ignore-submodules=none", "--raw", "-t", "--no-abbrev", "-z", commit, "--",
    ], "change_list").split(b"\0"))
    entries: dict = {}
    for token in changes:
        fields = token.split()  # ":<old mode> <new mode> <old id> <new id> <status>", then the path
        if not fields:
            continue
        path = next(changes, b"")
        if len(fields) != 5 or not fields[0].startswith(b":") or not path:
            raise _ScanRefused("change_list")
        old_mode, mode, old, new = (f.decode().lstrip(":") for f in fields[:4])
        entries.setdefault((mode, path), []).append((old_mode, old, new))
    return entries


def _blob_text(env: dict, tmp: str, sides: "list[tuple[str, str, str]]",
               parents: int) -> "tuple[str, Optional[set[int]]]":
    """``(text, added lines)``; ``None`` means every byte counts (binary or not UTF-8).

    A line of a merge is new only when no parent has it: a parent outside the range is already
    on the remote, and a parent inside the range is read as its own commit.
    """
    data = _object_bytes(env, tmp, sides[0][2], "blob")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", "replace"), None
    if "\0" in text:
        return text, None
    if len(sides) < parents:  # one parent already holds exactly this entry
        return text, set()
    added: Optional[set] = None
    for old_mode, old, new in sides:
        if old == new:  # a mode change only
            return text, set()
        if old_mode.startswith("100") or old_mode == "120000":
            lines = _added_lines(env, tmp, old, new)
            added = lines if added is None else added & lines
    return text, set(range(text.count("\n") + 1)) if added is None else added


def _pushed_texts(env: dict, tmp: str, revs: "list[str]", sha: str, main: Optional[str], *, headers: bool = True):
    """Yield ``(place, text, added)`` for what the commits in *revs* publish; no file name decides anything.

    Raw commit objects (without *headers* only the message), then every changed tree entry of every commit:
    its path and, for a file or symlink, the new blob with the lines that commit adds. A gitlink
    publishes its sha.
    """
    commits = _scan_git(env, tmp, ["rev-list", *revs, "--"], "commit_list").decode().split()
    if not commits:
        if main is None:
            raise _ScanRefused("commit_list")
        # Nothing to read only when the remote main is proven to hold the pinned commit.
        _scan_git(env, tmp, ["merge-base", "--is-ancestor", sha, main], "commit_list")
    for commit in dict.fromkeys([sha, *commits] if commits else []):
        message = _object_bytes(env, tmp, commit, "commit").decode("utf-8", "replace")
        yield "commit_message", message if headers else message.partition("\n\n")[2], None
        parents = sum(line.startswith("parent ") for line in message.split("\n\n", 1)[0].split("\n"))
        for (mode, raw), sides in _commit_entries(env, tmp, commit).items():
            path = raw.decode("utf-8", "replace")
            label = "<path withheld>" if secret_patterns.find(path) else path
            yield label, path, None
            if mode.startswith("100") or mode == "120000":  # file or symlink (the blob is the target)
                yield (label, *_blob_text(env, tmp, sides, parents))
            elif mode == "160000":  # gitlink
                yield label, sides[0][2], None
            elif mode not in ("000000", "040000"):  # deletion, directory: the name is all there is
                raise _ScanRefused("unknown_entry_mode")


def _open_quote(prefix: str) -> str:
    """The quote still open at the end of *prefix*, or an empty string."""
    quote = ""
    for token in re.findall(r"""\\.|["'`]""", prefix):
        if len(token) == 1 and quote in ("", token):
            quote = "" if quote else token
    return quote


def _value_end(text: str, start: int) -> "Optional[int]":
    """End of the value at *start*, over open brackets, open strings and backslash continuations.

    ``None`` means no end was found: unbalanced, or past ``VALUE_MAX_LINES`` / ``VALUE_MAX_CHARS``.
    """
    outer = _open_quote(text[max(text.rfind("\n", 0, start) + 1, start - VALUE_MAX_CHARS):start])
    stack: "list[str]" = []  # expected closers; a quote on top means inside a string
    limit = min(len(text), start + VALUE_MAX_CHARS)
    i, lines, opened = start, 0, start
    while i < limit and lines <= VALUE_MAX_LINES:
        char, top, step = text[i], stack[-1] if stack else "", 1
        if char == "\\":
            step = 3 if text.startswith("\r\n", i + 1) else 2
            lines += "\n" in text[i:i + step]
        elif char == "\n":
            if not stack:
                return i
            lines += 1
        elif top[:1] in ('"', "'", "`"):
            if text.startswith(top, i):
                step = len(stack.pop())
        elif char == outer and not stack and i > start and _OUTER_CLOSE_RE.match(text, i + 1):
            return i  # closes the string the whole assignment sits in
        elif char in "\"'`":
            stack.append(char * 3 if text.startswith(char * 3, i) else char)
            step, opened = len(stack[-1]), i
        elif char == "#" and text[i - 1].isspace():
            if not stack:
                return i
            step = (text.find("\n", i) % (len(text) + 1)) - i  # no newline: to the end
        elif char in _BRACKETS:
            stack.append(_BRACKETS[char])
        elif char in _BRACKETS.values():
            if not stack:
                return i
            if stack.pop() != char:
                return None
        i += step
    if i < len(text):
        return None
    # A last quote with nothing but blanks and closers behind it hides nothing.
    dangling = len(stack) == 1 and stack[0] in ('"', "'", "`") and not text[opened + 1:].strip(" \t\r\n,;:.)]}|")
    return len(text) if dangling or not stack else None


def _search_bound(text: str, breaks: "list[int]", start: int) -> int:
    """The furthest point ``_value_end`` looks at from *start*, whatever made it give up."""
    last = bisect_left(breaks, start) + VALUE_MAX_LINES
    lines_end = breaks[last] + 1 if last < len(breaks) else len(text)
    return min(lines_end, start + VALUE_MAX_CHARS, len(text))


class _CallKeywords:
    """``(name start, value start)`` of every keyword argument in a call, by Python's own parser.

    It also holds where that value ends.

    Parsed at most once and only when asked. Text the parser rejects has no keyword argument at
    all: a literal in it is never excused (fail closed). A definition, lambda or class keyword is
    no ``ast.Call``.
    """

    def __init__(self, text: str) -> None:
        self._text = text
        self._offsets: "Optional[dict[tuple[int, int], int]]" = None

    def _parse(self) -> "dict[tuple[int, int], int]":
        try:
            tree = ast.parse(self._text)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return {}  # not provably Python: no literal is excused
        # The parser's own line breaks; its columns count UTF-8 bytes, the scan counts characters.
        starts = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", self._text))]
        lines = [self._text[a:b].encode("utf-8") for a, b in zip(starts, [*starts[1:], len(self._text)])]

        def offset(line: int, column: int) -> int:
            return starts[line - 1] + len(lines[line - 1][:column].decode("utf-8"))

        return {
            (offset(kw.lineno, kw.col_offset), offset(kw.value.lineno, kw.value.col_offset)):
                offset(kw.value.end_lineno, kw.value.end_col_offset)
            for node in ast.walk(tree) if isinstance(node, ast.Call)
            for kw in node.keywords if kw.arg is not None}

    def holds(self, name_start: int, value_start: int) -> bool:
        if self._offsets is None:
            self._offsets = self._parse()
        return (name_start, value_start) in self._offsets

    def plain_end(self, name_start: int, value_start: int) -> "Optional[int]":
        """End of the plain value of this keyword argument; ``None`` when it is not one."""
        if not self.holds(name_start, value_start):
            return None
        end = self._offsets[(name_start, value_start)]
        return end if _PLAIN_VALUE_RE.fullmatch(self._text, value_start, end) else None


def _is_keyword_argument(text: str, name_start: int, value_start: int, calls: "_CallKeywords") -> bool:
    """A literal is code only as a keyword argument of a call; never under a password or secret name."""
    if re.search("PASSWORD|SECRET", text[name_start:value_start], re.IGNORECASE):
        return False
    return calls.holds(name_start, value_start)


def _is_code_value(text: str, start: int, end: int, name_start: int, calls: "_CallKeywords") -> bool:
    if _QUOTED_SECRET_RE.search(text, start, end):
        return False
    # Whatever follows the call, unless a text, a comment or a second assignment would be excused along with it.
    if _is_keyword_argument(text, name_start, start, calls):
        plain = calls.plain_end(name_start, start)
        if plain is not None and not re.search("[\"'`=#]", text[plain:end]):
            return True
    code = _CODE_VALUE_RE.match(text, start)
    if not code:
        return False
    if code["lit"] and not (_is_keyword_argument(text, name_start, start, calls)
                            and _CLOSES_ARGUMENT_RE.match(text, code.end())):
        return False
    # A literal that closes its argument is complete, a newline before the closer included.
    return bool(code["call"] or code["lit"]) or "\n" not in text[start:end].rstrip()


def _old_line(lines: "Iterable[Optional[int]]") -> "Optional[int]":
    """0 at the first hit on an added line, else the first line of an old value, else None (no hit)."""
    old = None
    for line in lines:
        if line == 0:
            return 0
        old = old or line
    return old


def _hit_names(text: str, added: "Optional[set[int]]", unfound: "Optional[dict[str, int]]" = None) -> "list[str]":
    """Pattern names with a match that touches an added line (``None``: any match counts).

    The whole text is matched, so a block that spans old and new lines is still seen. A match that
    is only the prefix of an assignment runs to the end of its value. A value without a findable
    end is never excused as code and runs to the line or character bound of that search. *unfound*
    takes ``name: line`` (from 1) for a name that counts only because of such an old value.
    """
    if added is not None and not added:
        return []
    breaks = [m.start() for m in re.finditer("\n", text)]
    calls = _CallKeywords(text)

    def counts(name: str, match: "re.Match[str]") -> "Optional[int]":
        end, open_end = match.end(), False
        if name in ("secret_assignment", "long_value") and match.lastindex == 1:
            end = _value_end(text, match.end())
            if end is None:
                open_end = True
                end = _search_bound(text, breaks, match.end())
            elif name == "secret_assignment" and _is_code_value(text, match.end(), end, match.start(), calls):
                return None
        if added is None:
            return 0
        first, last = (bisect_left(breaks, at) for at in (match.start(), max(match.start(), end - 1)))
        if not any(n in added for n in range(first, last + 1)):
            return None
        return first + 1 if open_end and first not in added else 0

    hits = {p.name: line for p in secret_patterns.PATTERNS
            if (line := _old_line(counts(p.name, m) for m in p.regex.finditer(text))) is not None}
    if unfound is not None:
        unfound.update((name, line) for name, line in hits.items() if line)
    return list(hits)


def _hit_label(where: str, name: str, unfound: "dict[str, int]") -> str:
    """Place and pattern name, and the line to move when an old value without a found end is the hit; never a value."""
    old = f" (value without a found end on line {unfound[name]})" if name in unfound else ""
    return f"{where}: {name}{old}"


def find_published_secrets(wt_path: Path, base_sha: str, sha: str, title: str,
                           body: str, ref: str, remote_url: Optional[str] = None) -> "tuple[Optional[str], str]":
    """``(reason, detail)`` for what the push and the PR would publish (ADR-100 A2, OI-3275).

    Every commit the remote does not hold yet is read on its own, and an unproven range refuses:
    content added and removed again is still pushed. A line already on the remote is not published again (OI-3322). The detail holds
    places and pattern names, never a value. A read that fails or an object too large to read is
    a refusal, not a clean result.
    """
    hits: "dict[str, None]" = {}
    note = ""
    try:
        with _trusted_bare(wt_path) as (env, _hooks, tmp, error):
            if error:
                return "secret_scan_failed", error
            revs, main, note = _published_range(env, tmp, base_sha, sha, remote_url)
            texts = chain((("pr_title", title, None), ("pr_body", body, None), ("branch_name", ref, None)),
                          _pushed_texts(env, tmp, revs, sha, main))
            for where, text, added in texts:
                unfound: "dict[str, int]" = {}
                names = _hit_names(text, added, unfound)
                hits.update(dict.fromkeys(_hit_label(where, name, unfound) for name in names))
    except _ScanRefused as exc:
        return "secret_scan_failed", _joined(str(exc), note)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError) as exc:
        # An exception can carry argv or output: report the step and the class, nothing else.
        return "secret_scan_failed", _joined(f"git read of the pushed range: {type(exc).__name__}", note)
    return ("secret_in_publication", _joined(*hits, note)) if hits else (None, note)


def _push_destination(wt_path: Path, remote_url: Optional[str]) -> str:
    """The address git pushes *remote_url* to, after the rewrites of the operator's git config; ``""`` when not proven."""
    with _trusted_bare(wt_path) as (env, _hooks, tmp, error):
        if error or not remote_url or remote_url.startswith("-") or _push_goes_elsewhere(env, tmp, remote_url):
            return ""
        return _git("remote", "get-url", "--push", "vnxpub", cwd=tmp, env=env).stdout.strip()


def _name_texts(wt_path: Path, base_sha: str, sha: str, title: str, body: str, ref: str, remote_url: Optional[str]):
    """The places and texts of ``find_published_secrets``, without the commit headers: an author is no finding."""
    yield from (("pr_title", title, None), ("pr_body", body, None), ("branch_name", ref, None))
    with _trusted_bare(wt_path) as (env, _hooks, tmp, error):
        if error:
            raise _ScanRefused(error)
        revs, main, _note = _published_range(env, tmp, base_sha, sha, remote_url)
        yield from _pushed_texts(env, tmp, revs, sha, main, headers=False)


def _changed_paths(wt_path: Path, base_sha: str, sha: str, remote_url: Optional[str]) -> "list[str]":
    """Every path that a commit the push publishes adds or changes; a deletion publishes nothing."""
    with _trusted_bare(wt_path) as (env, _hooks, tmp, error):
        if error:
            raise _ScanRefused(error)
        revs, _main, _note = _published_range(env, tmp, base_sha, sha, remote_url)
        names, error = _pushed_names(env, tmp, revs, "--diff-filter=d")
    if error:
        raise _ScanRefused("change_list")
    return names


def _find_published_names(wt_path: Path, base_sha: str, sha: str, title: str, body: str, ref: str,
                          remote_url: Optional[str]) -> "tuple[Optional[str], str]":
    """``(reason, detail)`` when the push would publish a forbidden path, a private name or a client domain (ADR-100 A2)."""
    private = cache(lambda: publication_names.is_private(lambda: _push_destination(wt_path, remote_url)))  # one question
    reason, detail = publication_names.path_refusal(lambda: _changed_paths(wt_path, base_sha, sha, remote_url), private)
    if reason:
        return reason, detail
    return publication_names.refusal(_name_texts(wt_path, base_sha, sha, title, body, ref, remote_url), private)


def publish(**kwargs) -> PublishOutcome:
    """Pin the worktree HEAD, push it, open or update the PR. Applicable only past *base_sha*.

    A git timeout or OS error is a failed outcome with a reason code, never an escape.
    """
    try:
        return _publish(**kwargs)
    except subprocess.TimeoutExpired as exc:
        # Shared by every step: mask each argument before repr (an escaped newline would hide a match).
        argv = [secret_patterns.mask(str(arg)) for arg in exc.cmd]
        return PublishOutcome(False, "lane_git_timeout", detail=f"{argv!r} after {exc.timeout}s", pushed=None)
    except OSError as exc:
        return PublishOutcome(False, "lane_git_os_error", detail=secret_patterns.mask(f"{type(exc).__name__}: {exc}"),
                              pushed=None)


def _publish(
    *, dispatch_id: str, wt_path: Path, repo_root: Path, ref: str,
    base_sha: Optional[str] = None, draft: bool = False,
    remote_url: Optional[str] = None, skip_pr: bool = False,
) -> PublishOutcome:
    head = _git("rev-parse", "HEAD", cwd=wt_path)
    sha = head.stdout.strip()
    if head.returncode != 0 or not _SHA_RE.fullmatch(sha):
        return PublishOutcome(False, "pinned_head_unreadable")
    if sha == base_sha:
        return PublishOutcome(True, sha=sha, detail="nothing_to_publish")
    reason, why = check_pinned_tree(wt_path, sha), ""
    if not reason:
        reason, why = check_pushed_range(wt_path, base_sha, sha, remote_url)
    range_note = why
    if reason:
        return PublishOutcome(False, reason, sha=sha, detail=why)
    pre, red_lines, cause = pre_push_state(wt_path, dispatch_id, sha)
    if pre == "red":
        red_lines = (f"cause: {cause}", *red_lines)  # first: it reaches the receipt and the report
        return PublishOutcome(False, "pre_push_red", sha=sha, detail="\n".join(red_lines),
                              pre_push=pre, pre_push_lines=red_lines)
    title, body, fallback = _pr_text(dispatch_id, wt_path, base_sha, sha, remote_url)
    reason, why = find_published_secrets(wt_path, base_sha, sha, title, body, ref, remote_url)
    if reason:
        return PublishOutcome(False, reason, sha=sha, detail=why, pre_push=pre)
    reason, found = _find_published_names(wt_path, base_sha, sha, title, body, ref, remote_url)
    if reason:
        return PublishOutcome(False, reason, sha=sha, detail=_joined(found, range_note, why), pre_push=pre)
    notes = (range_note, why)  # a fallback range reaches the receipt of a successful publication too
    record = _PublicationRecord(dispatch_id, wt_path, repo_root, sha, ref)
    reason, why = record.write(publication_record.PENDING)  # the same sha after a crash: push it again
    if reason:
        return PublishOutcome(False, reason, sha=sha, detail=why, pre_push=pre)
    err = trusted_push(wt_path=wt_path, sha=sha, ref=ref, remote_url=remote_url)
    if err:
        return record.end(PublishOutcome(False, "lane_push_failed", sha=sha, detail=err, pre_push=pre,
                                         pushed=failed_push_state(
                                             err, started=err.startswith(("push_timeout", "push_failed")))))
    if skip_pr:
        return record.end(PublishOutcome(True, sha=sha, detail=_joined("pr_skipped", *notes), pre_push=pre, pushed=True))
    pr = ensure_pr(ref, repo_root, title=title, draft=draft, body=body)
    if pr["pr_number"] is None:
        why = str(pr["reason"])  # the push stands; a limit says nothing about whether a PR exists
        return record.end(PublishOutcome(False, RATE_LIMITED if why.startswith(RATE_LIMITED) else "lane_pr_failed", sha=sha,
                                         detail=f"commit {sha} is pushed to {ref}; {why}", pre_push=pre, pushed=True))
    return record.end(PublishOutcome(True, pr_number=pr["pr_number"], sha=sha, detail=_joined(fallback, *notes),
                                     pre_push=pre, pushed=True))


class _PublicationRecord:
    """The durable record of this publication (ADR-100 A5): ``pending`` before the push, then
    ``published`` or ``failed``. Every write asserts, never takes, the lane's per-dispatch
    occupancy claim (``_acquire_occupancy``): a write outside it is a refusal."""

    def __init__(self, dispatch_id: str, wt_path: Path, repo_root: Path, sha: str, ref: str) -> None:
        self.dispatch_id, self.wt_path, self.repo_root, self.sha, self.ref = dispatch_id, wt_path, repo_root, sha, ref
        self.directory, self.project_id = None, ""

    def write(self, state: str) -> "tuple[Optional[str], str]":
        """``(None, "")`` when written, else ``(reason, detail)``. ``pending`` refuses when a
        ``pending`` or ``published`` record names another sha; ``ensure_pr`` finds an existing PR."""
        import dispatch_worktree_isolation as dwi  # noqa: PLC0415  (only the publication step needs it)
        if str(Path(self.wt_path).resolve()) not in dwi._OCCUPANCY_LOCKS:
            return "publication_outside_occupancy", ""
        try:
            if self.directory is None:
                self.directory = publication_record.record_dir(self.repo_root, self.wt_path)
                self.project_id = publication_record.project_id_for(self.repo_root)
            if state == publication_record.PENDING:  # the check and its write, both under the claim
                prior_state, prior = publication_record.read_record(
                    self.directory, dispatch_id=self.dispatch_id, project_id=self.project_id)
                if prior_state in (publication_record.PENDING, publication_record.PUBLISHED) and prior["sha"] != self.sha:
                    return "publication_record_conflict", (
                        f"record {prior_state} for {prior['sha'][:12]}, pinned {self.sha[:12]}")
            publication_record.write_record(self.directory, dispatch_id=self.dispatch_id, project_id=self.project_id,
                                            sha=self.sha, ref=self.ref, state=state)
        except (publication_record.RecordUnavailable, OSError) as exc:
            return "publication_record_unavailable", f"{type(exc).__name__}: {exc}"
        return None, ""

    def end(self, outcome: PublishOutcome) -> PublishOutcome:
        """Write ``published`` or ``failed``; a failed ``published`` write turns the success into a failure."""
        reason, detail = self.write(publication_record.PUBLISHED if outcome.ok else publication_record.FAILED)
        if reason is None or not outcome.ok:
            return outcome  # a failed outcome keeps its own reason
        return dataclasses.replace(outcome, ok=False, reason=reason, detail=detail)


def _read_regular(wt_path: Path, parts: "tuple[str, ...]", attempt_started_at=None) -> "tuple[Optional[bytes], str]":
    """Read ``wt_path/<parts>`` through a descriptor walk. Returns (data, why).

    ``data`` is None with ``why`` "absent" (nothing there) or a refusal reason. Every
    component is opened relative to its parent descriptor with O_NOFOLLOW, so a parent
    swapped for a symlink is refused, never followed; the leaf is opened O_NONBLOCK (a
    FIFO cannot hang the open) and only read after fstat proves a regular file. With
    *attempt_started_at*, a file that fstat shows as older is refused (``before_attempt``).
    """
    fds = []
    try:
        fds.append(os.open(str(wt_path), os.O_RDONLY | os.O_DIRECTORY))
        for part in parts[:-1]:
            fds.append(os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fds[-1]))
        fds.append(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fds[-1]))
        info = os.fstat(fds[-1])
        if not stat.S_ISREG(info.st_mode):
            return None, "not_a_regular_file"
        if attempt_started_at is not None:
            from governance_emit import time_predates_attempt  # noqa: PLC0415
            if time_predates_attempt(info.st_mtime, attempt_started_at):
                return None, "before_attempt"
        if info.st_size > REPORT_MAX_BYTES:
            return None, "too_large"
        chunks, total = [], 0
        while True:
            chunk = os.read(fds[-1], 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > REPORT_MAX_BYTES:
                return None, "too_large"
            chunks.append(chunk)
        return b"".join(chunks), "ok"
    except FileNotFoundError:
        return None, "absent"
    except OSError as exc:
        # ELOOP (symlink), ENOTDIR (parent is not a directory) and the rest: refused.
        return None, f"refused: {type(exc).__name__}: {exc.strerror}"
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _set_aside_earlier_attempt(dest_dir: Path, dispatch_id: str, suffix: str, attempt_started_at) -> None:
    """Move a store file older than this attempt aside; a failed move leaves it in place (and warns)."""
    if attempt_started_at is None:
        return
    from governance_emit import report_predates_attempt, rotate_stale_report  # noqa: PLC0415
    dest = dest_dir / f"{dispatch_id}{suffix}"
    if report_predates_attempt(dest, attempt_started_at):
        rotate_stale_report(dest, dest_dir, dispatch_id, suffix)


def _set_aside_earlier_junit(dest_dir: Path, dispatch_id: str, attempt_started_at, copied: "list[str]") -> None:
    """A report of this attempt is never verified with the JUnit of an earlier one (OI-3548)."""
    if attempt_started_at is None or f"{dispatch_id}.junit.xml" in copied:  # its own JUnit just arrived
        return
    from governance_emit import report_predates_attempt  # noqa: PLC0415
    report = dest_dir / f"{dispatch_id}.md"
    # copied, or written straight to the store during this attempt
    if report.name in copied or (os.path.isfile(report) and not report_predates_attempt(report, attempt_started_at)):
        _set_aside_earlier_attempt(dest_dir, dispatch_id, ".junit.xml", attempt_started_at)


def collect_report(*, dispatch_id: str, wt_path: Path, data_dir: Path, src_parts: "tuple[str, ...]" = REPORT_SUBDIR,
                   suffixes: "tuple[str, ...]" = REPORT_SUFFIXES, attempt_started_at=None) -> "list[str]":
    """Copy the worker's ``.vnx/report/<id>.md`` and ``<id>.junit.xml`` into ``unified_reports/``.

    Only those two names, built from the lane's own *dispatch_id*. An existing file at the
    destination is never replaced (a report the worker wrote straight to the store stays
    as it is), except that one older than *attempt_started_at* first moves to
    ``<id>.attempt-<n>``, when this attempt has a file to put in its place; an older JUnit also moves when
    this attempt has a report and no JUnit of its own. A source older than *attempt_started_at*
    is not copied; a file that git puts in the worktree at checkout gets a new time and is outside this rule. A panel seat passes its scratch dir as *wt_path* with ``src_parts=()`` and ``suffixes=(".md",)``.
    Returns the names copied. Refusals and skips are logged, never raised.
    """
    if not _ID_RE.match(dispatch_id or "") or ".." in dispatch_id:
        logger.warning("lane report collection skipped: invalid dispatch id %r", dispatch_id)
        return []
    dest_dir = Path(data_dir) / "unified_reports"
    copied = []
    for suffix in suffixes:
        name = f"{dispatch_id}{suffix}"
        data, why = _read_regular(Path(wt_path), (*src_parts, name), attempt_started_at)
        if data is None:
            if why != "absent":
                logger.warning("lane report collection refused %s dispatch=%s: %s", name, dispatch_id, why)
            continue
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=f".{name}.", dir=str(dest_dir))
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                _set_aside_earlier_attempt(dest_dir, dispatch_id, suffix, attempt_started_at)  # after the new one is safe
                os.link(tmp, dest_dir / name)  # fails when the name exists: never overwrites
                copied.append(name)
            except FileExistsError:
                logger.info("lane report collection kept existing %s dispatch=%s; worktree copy ignored",
                            name, dispatch_id)
            finally:
                os.unlink(tmp)
        except OSError as exc:
            logger.warning("lane report collection failed %s dispatch=%s: %s", name, dispatch_id, exc)
    if ".junit.xml" in suffixes:
        _set_aside_earlier_junit(dest_dir, dispatch_id, attempt_started_at, copied)
    return copied
