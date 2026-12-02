"""lane_publication.py — the lane pushes the pinned commit and opens the PR (ADR-100 decision 3).

The builder only commits. After the worker exits the lane pins the worktree HEAD,
pushes that sha with an explicit refspec through *trusted git*, and opens or
updates the PR through ``gh_pr_ensure.ensure_pr``. Title and body written by the
worker are untrusted data: read as plain files, passed to ``gh`` as argv and
``--body-file``, never through a shell.

Trusted git: the push runs from a lane-owned bare repository whose object store
is the worktree's common dir (``objects/info/alternates``). Git therefore reads no
configuration of the project's repository (no ``core.hooksPath``,
``credential.helper``, ``url.*.insteadOf`` or ``remote.*.url`` from the worktree or
common dir), only the operator's global configuration. ``core.hooksPath`` is
additionally pointed at an empty lane-owned directory, and the remote URL is read
raw (no ``insteadOf`` applied) from the project root and passed explicitly.

BILLING SAFETY: No Anthropic SDK. CLI-only (git/gh via subprocess).
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from gh_pr_ensure import ensure_pr

TITLE_MAX_BYTES = 256
BODY_MAX_BYTES = 64 * 1024
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
PUSH_TIMEOUT_S = 120


@dataclass(frozen=True)
class PublishOutcome:
    ok: bool
    reason: Optional[str] = None  # reason code on failure
    pr_number: Optional[int] = None
    sha: Optional[str] = None
    detail: str = ""  # what the lane fell back on (e.g. auto title), for the receipt


def _git(*args: str, cwd: "Path | str", timeout: int = 30) -> "subprocess.CompletedProcess[str]":
    # --no-replace-objects: a worker-writable refs/replace/* must not change what the lane
    # inspects; the inspected tree has to be the tree that gets published.
    return subprocess.run(["git", "--no-replace-objects", *args], cwd=str(cwd),
                          capture_output=True, text=True, timeout=timeout)


def _read_plain_file(path: Path, root: Path, max_bytes: int) -> Optional[str]:
    """Return UTF-8 text of a regular, non-symlink file under *root*, else None.

    None covers missing, symlink (also via a parent directory), not a regular
    file, over the size cap and invalid UTF-8: all are 'not usable', never a pass.
    """
    try:
        cur = root
        for part in path.relative_to(root).parts[:-1]:
            cur = cur / part
            if stat.S_ISLNK(os.lstat(cur).st_mode):
                return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            data = os.read(fd, max_bytes + 1)
        finally:
            os.close(fd)
        if len(data) > max_bytes:
            return None
        return data.decode("utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def read_pr_metadata(wt_path: Path, dispatch_id: str) -> "tuple[str, Optional[str], str]":
    """Return (title, body_text, detail): validated contents, read once. Falls back to the auto title/body, naming why."""
    auto_title = f"dispatch({dispatch_id}): auto-created by VNX envelope lane"
    detail = []
    raw = _read_plain_file(wt_path / ".vnx" / "pr" / "title", wt_path, TITLE_MAX_BYTES)
    title = (raw or "").rstrip("\n")
    if not title.strip() or any(ord(c) < 32 or ord(c) == 127 for c in title):
        title = auto_title
        detail.append("pr_title_fallback: .vnx/pr/title missing or invalid")
    body = _read_plain_file(wt_path / ".vnx" / "pr" / "body.md", wt_path, BODY_MAX_BYTES)
    if body is None:
        detail.append("pr_body_fallback: .vnx/pr/body.md missing or invalid")
    return title, body, "; ".join(detail)


def check_pinned_tree(wt_path: Path, sha: str) -> Optional[str]:
    """Reason code if the pinned commit's tree holds lane-owned paths, else None."""
    for path, reason in ((".vnx/pr", "pr_metadata_in_commit"), (".vnx/report", "report_in_commit")):
        proc = _git("ls-tree", "-r", "--name-only", sha, "--", path, cwd=wt_path)
        if proc.returncode != 0:
            return "pinned_tree_unreadable"  # fail closed: cannot prove the tree is clean
        if proc.stdout.strip():
            return reason
    return None


def trusted_push(*, wt_path: Path, repo_root: Path, sha: str, ref: str) -> Optional[str]:
    """Push ``<sha>:refs/heads/<ref>``; return an error string, or None on success."""
    if not _REF_RE.match(ref) or ".." in ref or ref.endswith(".lock"):
        return f"invalid_ref: {ref!r}"
    # Raw read: no insteadOf applied, taken from the project root's own config.
    url_proc = _git("config", "--local", "--get", "remote.origin.url", cwd=repo_root)
    url = url_proc.stdout.strip()
    if url_proc.returncode != 0 or not url or url.startswith("-"):
        return "remote_url_unresolved"
    common = _git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=wt_path)
    if common.returncode != 0:
        return "git_common_dir_unresolved"
    with tempfile.TemporaryDirectory(prefix="vnx-lane-push-") as tmp:
        bare, hooks = Path(tmp) / "git", Path(tmp) / "hooks"
        hooks.mkdir()
        if _git("init", "--bare", "-q", f"--template={hooks}", str(bare), cwd=tmp).returncode != 0:
            return "trusted_git_init_failed"
        alt = bare / "objects" / "info"
        alt.mkdir(parents=True, exist_ok=True)
        (alt / "alternates").write_text(str(Path(common.stdout.strip()) / "objects") + "\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k == "GIT_SSH_COMMAND"}
        env["GIT_DIR"] = str(bare)
        try:
            proc = subprocess.run(
                ["git", "-c", f"core.hooksPath={hooks}", "-c", "protocol.ext.allow=never",
                 "push", "--no-verify", url, f"{sha}:refs/heads/{ref}"],
                cwd=tmp, env=env, capture_output=True, text=True, timeout=PUSH_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            return f"push_timeout after {PUSH_TIMEOUT_S}s"
        if proc.returncode != 0:
            return f"push_failed rc={proc.returncode}: {(proc.stderr or '').strip()[:400]}"
    return None


def publish(**kwargs) -> PublishOutcome:
    """Pin the worktree HEAD, push it, open or update the PR. Applicable only past *base_sha*.

    A git timeout or OS error is a failed outcome with a reason code, never an escape.
    """
    try:
        return _publish(**kwargs)
    except subprocess.TimeoutExpired as exc:
        return PublishOutcome(False, "lane_git_timeout", detail=f"{exc.cmd!r} after {exc.timeout}s")
    except OSError as exc:
        return PublishOutcome(False, "lane_git_os_error", detail=f"{type(exc).__name__}: {exc}")


def _publish(
    *, dispatch_id: str, wt_path: Path, repo_root: Path, ref: str,
    base_sha: Optional[str] = None, draft: bool = False,
) -> PublishOutcome:
    head = _git("rev-parse", "HEAD", cwd=wt_path)
    sha = head.stdout.strip()
    if head.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        return PublishOutcome(False, "pinned_head_unreadable")
    if sha == base_sha:
        return PublishOutcome(True, sha=sha, detail="nothing_to_publish")
    reason = check_pinned_tree(wt_path, sha)
    if reason:
        return PublishOutcome(False, reason, sha=sha)
    err = trusted_push(wt_path=wt_path, repo_root=repo_root, sha=sha, ref=ref)
    if err:
        return PublishOutcome(False, "lane_push_failed", sha=sha, detail=err)
    title, body_text, detail = read_pr_metadata(wt_path, dispatch_id)
    fallback = f"Opened by the VNX lane for dispatch `{dispatch_id}`; the worker supplied no usable PR body."
    # gh gets a lane-owned copy outside the worktree, never the worker-controlled path.
    with tempfile.TemporaryDirectory(prefix="vnx-lane-pr-") as tmp:
        body_file = None
        if body_text is not None:
            body_file = Path(tmp) / "body.md"
            body_file.write_text(body_text, encoding="utf-8")
        pr = ensure_pr(ref, repo_root, title=title, draft=draft, body_file=body_file, body=fallback)
    if pr["pr_number"] is None:
        return PublishOutcome(False, "lane_pr_failed", sha=sha, detail=str(pr["reason"]))
    return PublishOutcome(True, pr_number=pr["pr_number"], sha=sha, detail=detail)
