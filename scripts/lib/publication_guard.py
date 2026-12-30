"""The reading of ``lane_publication`` for every other push and text that VNX sends to GitHub (ADR-100 A2).

Both functions give ``(reason, detail)``, ``(None, "")`` when it may go, and never raise: an exception refuses.
No detail and no log line holds a name, a domain, a secret, a path or the text itself.
"""
import logging
from pathlib import Path
from typing import Callable, Iterable, Optional, Tuple, Union

import lane_publication as lane
import publication_names
import secret_patterns

SECRET, RANGE_UNKNOWN, FAILED = "secret_in_publication", "publication_range_unknown", "publication_check_failed"
logger = logging.getLogger(__name__)
Verdict = Tuple[Optional[str], str]


def origin_push_url(root: Union[Path, str]) -> Callable[[], str]:
    """Asked only when needed: the one address ``git push origin`` in *root* goes to; ``""`` when that is not one address."""
    def ask() -> str:
        done = lane._git("remote", "get-url", "--push", "--all", "origin", cwd=root)
        urls = done.stdout.splitlines()
        return urls[0] if done.returncode == 0 and len(urls) == 1 else ""
    return ask


def _merge_base(wt_path: Path, sha: str, url: str) -> Verdict:
    """``(merge base with the remote main, "")`` or ``(None, why)``. The remote is asked: a local ref can be old or moved."""
    with lane._trusted_bare(wt_path) as (env, _hooks, tmp, error):
        if error:
            return None, error
        main, why = lane._remote_main(env, tmp, url)
        if why == "main_object_missing":  # main moved on since the last fetch; the objects stay in the temporary repository
            got = lane._git("-c", "protocol.ext.allow=never", "fetch", "-q", "--no-tags", url, "refs/heads/main",
                            cwd=tmp, env=env, timeout=lane.PUSH_TIMEOUT_S)
            fetched = lane._git("rev-parse", "--verify", "FETCH_HEAD^{commit}", cwd=tmp, env=env)
            main = fetched.stdout.strip() if got.returncode == 0 and fetched.returncode == 0 else None
        if main is None:
            return None, why
        base = lane._git("-c", "core.commitGraph=false", "merge-base", sha, main, cwd=tmp, env=env)
        found = base.stdout.strip()
        return (found, "") if base.returncode == 0 and lane._SHA_RE.fullmatch(found) else (None, "no_merge_base")


def _push_verdict(wt_path: Path, ref: str, source: str) -> Verdict:
    url = origin_push_url(wt_path)()
    if not url:
        return RANGE_UNKNOWN, "push_url_unresolved"
    head = lane._git("rev-parse", "--verify", f"{source}^{{commit}}", cwd=wt_path)
    sha = head.stdout.strip()
    if head.returncode != 0 or not lane._SHA_RE.fullmatch(sha):
        return RANGE_UNKNOWN, "pushed_commit_unreadable"
    base, why = _merge_base(wt_path, sha, url)
    if base is None:
        return RANGE_UNKNOWN, why
    ref = ref.removeprefix("refs/heads/")
    reason, detail = lane.find_published_secrets(wt_path, base, sha, "", "", ref, url)
    if reason == SECRET:  # its places are paths, and a path can hold a name: only the kinds are shown
        detail = ", ".join(p.name for p in secret_patterns.PATTERNS if f": {p.name}" in detail)
    return (reason, detail) if reason else lane._find_published_names(wt_path, base, sha, "", "", ref, url)


def _checked(what: str, verdict: Callable[[], Verdict]) -> Verdict:
    try:
        reason, detail = verdict()
    except Exception as exc:  # fail closed; a message can hold a path or a value, so only its type
        reason, detail = FAILED, type(exc).__name__
    if reason:
        logger.warning("%s refused: %s (%s)", what, reason, detail)
        return reason, detail
    return None, ""


def push_refusal(wt_path: Union[Path, str], ref: str, *, source: str = "HEAD") -> Verdict:
    """Why the push of *source* to *ref* on ``origin`` may not go. A caller that pushes a branch by name gives that name."""
    return _checked("push", lambda: _push_verdict(Path(wt_path), ref, source))


def text_refusal(texts: Iterable[Tuple[str, str]], push_url: Callable[[], str]) -> Verdict:
    """Why these ``(place, text)`` pairs may not go to the repository of *push_url*; a place is a fixed word of the caller."""
    def verdict() -> Verdict:
        pairs = [(place, text, None) for place, text in texts]
        # long_value masks and names no refusal (ADR-076 decision 9): the review-cap marker line would always hit it
        if hits := [f"{place}: {name}" for place, text, _ in pairs
                    for name in lane._hit_names(text, None) if name != "long_value"]:
            return SECRET, "; ".join(hits)
        return publication_names.refusal(pairs, lambda: publication_names.is_private(push_url))
    return _checked("text", verdict)
