"""Private names, client domains and forbidden paths in what the lane is about to publish (ADR-100 A2): a push cannot be taken back.
The lists and matchers are those of ``scripts/ci/private_names.py`` and ``client_name_check``; their limits hold here too.
Nothing of a list, and no text that holds a name, reaches a detail, a log line or an exception text.
"""
import json
import logging
import os
import subprocess
import sys
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Set, Tuple

KEY = "VNX_PUBLICATION_NAME_CHECK"
FOUND, UNAVAILABLE = "private_name_in_publication", "publication_names_unavailable"
PATHS_KEY = "VNX_PUBLICATION_FORBIDDEN_PATHS"
PATH_FOUND, PATHS_UNAVAILABLE = "forbidden_path_in_publication", "forbidden_paths_unavailable"
logger = logging.getLogger(__name__)
Text = Tuple[str, str, Optional[Set[int]]]  # place, text, zero-based numbers of the new lines (None: all of it is new)

class _Unusable(Exception):
    """A list that is there and cannot be used. The message holds no value and no path."""

def _guard():
    ci = str(Path(__file__).resolve().parents[1] / "ci")  # the wheel and a release ship it next to scripts/lib
    if ci not in sys.path:
        sys.path.append(ci)
    import private_names
    return private_names

def _mode() -> str:
    """``public``, ``off`` or ``refuse``; a value that cannot be read, or another one, is ``refuse``."""
    try:
        import config_registry, config_runtime
        strict = config_runtime.strict_resolver() if config_runtime.autowire() else None
        if strict is None and getattr(config_runtime.wire_status(), "cause", None) == "resolver_failed":
            return "refuse"
        resolver, project_id = strict or (None, None)
        value = config_registry.resolve_with_source(KEY, project_id, resolver, use_default_resolver=False, strict_resolver=True)[0]
    except Exception as exc:  # the strictest value, and the log says why
        logger.warning("%s cannot be read (%s); it counts as refuse", KEY, type(exc).__name__)
        return "refuse"
    return value if value in ("public", "off") else "refuse"

def is_private(push_url: Callable[[], str]) -> bool:
    """Only a clear yes of GitHub for the address that is pushed to is private; everything else counts as public."""
    try:
        from ci_snapshot import _ORIGIN
        repo = _ORIGIN.fullmatch(push_url())
        return repo is not None and _says_private(repo[1])
    except Exception as exc:  # no answer: the check goes on
        logger.warning("the visibility of the repository is unknown (%s); it counts as public", type(exc).__name__)
        return False

@lru_cache(maxsize=None)  # one question per repository and process; no answer is kept too, as public
def _says_private(repo: str) -> bool:
    try:
        done = subprocess.run(["gh", "api", "--hostname", "github.com", f"repos/{repo}"], capture_output=True, text=True, timeout=20)
        return done.returncode == 0 and json.loads(done.stdout)["private"] is True
    except Exception as exc:
        logger.warning("the visibility of the repository is unknown (%s); it counts as public", type(exc).__name__)
        return False

def _private_list() -> Optional[Path]:
    """The list of private names; None only when none is named and nothing stands at the default place."""
    from content_class import _failed_file_state
    named = os.environ.get("VNX_PRIVATE_NAMES_FILE")
    path = Path(os.path.expanduser(named or _guard().DEFAULT_LIST))
    try:
        path.stat()
    except OSError as exc:  # with any other error something is there, and reading it says what is wrong
        if not named and isinstance(exc, FileNotFoundError) and _failed_file_state(path, exc) == "missing":
            return None
    return path

def _load_private(path: Path) -> list:
    guard = _guard()
    try:
        names = guard.load_names(path) if path.is_file() else None  # a pipe would never answer
        problem = "" if names else "it holds no name" if names == [] else "it is absent or no file"
    except guard.ScanError as exc:
        problem = str(exc)
    except (OSError, UnicodeDecodeError) as exc:
        problem = type(exc).__name__
    if problem:
        raise _Unusable(f"the list of private names cannot be used ({problem})")
    return names

def _load_client(boundary):
    import client_name_check
    problem = "the content boundary file cannot be used" if boundary.file_state == "unusable" else boundary.client_name_lists_error
    try:
        if not problem:
            return client_name_check.load_names(boundary.client_name_lists or ())
    except client_name_check.NameListUnusable as exc:
        problem = f"a list of client_name_lists cannot be used ({exc})"
    raise _Unusable(problem)

def _new_names(text: str, added: Optional[Set[int]], names: list) -> List[str]:
    """``private name #k`` per match that touches a new line, each judged by its own span; an overlapping match counts too."""
    hits = set()
    for k, pattern in names:
        line = pos = 0
        while match := pattern.search(text, pos):  # a lookbehind still sees the character before pos
            line, pos = line + text.count("\n", pos, match.start()), match.start() + 1
            if added is None or not added.isdisjoint(range(line, line + match[0].count("\n") + 1)):
                hits.add((line, k))
    return [f"private name #{k}" for _, k in sorted(hits)]

def _found(texts: Iterable[Text], names: list, domains) -> List[str]:
    from client_name_check import client_places
    guard, hits, places = _guard(), {}, Counter()
    for place, text, added in texts:
        shown = "/".join(guard.WITHHELD if client_places(part, domains) else part for part in guard.safe_path(place, names).split("/"))
        hits.update(dict.fromkeys(f"{shown}: {hit}" for hit in _new_names(text, added, names)))
        new = text if added is None else "\n".join(line for n, line in enumerate(text.split("\n")) if n in added)
        places[shown] += client_places(new, domains)
    return [*hits, *(f"{shown}: client domain, places={count}" for shown, count in places.items() if count)]

@lru_cache(maxsize=None)  # one line per process
def _notice_absent() -> None:
    print("warning: this machine has no list of private names or client domains; no publication is checked for them", file=sys.stderr)

def path_refusal(paths: Callable[[], Iterable[str]], private: Callable[[], bool]) -> Tuple[Optional[str], str]:
    """``(reason, detail)`` when one of *paths* is on the project's list, else ``(None, "")``. Never raises: an exception refuses.
    The detail holds the number of an entry in the sorted list, never the entry or a path."""
    try:
        if (mode := _mode()) == "off":
            return None, ""
        from review_risk_class import ProjectPaths, project_paths
        listed = project_paths(PATHS_KEY)
        if listed.error:  # its text can hold the entry
            return PATHS_UNAVAILABLE, f"{PATHS_KEY} cannot be read or holds an entry that can never be right"
        if not listed.entries or (mode == "public" and private()):
            return None, ""
        names = set(paths())
        counts = [sum(map(ProjectPaths((entry,)).matches, names)) for entry in listed.entries]
    except Exception as exc:  # fail closed, and only the type: a message can hold a path
        return PATHS_UNAVAILABLE, f"the check stopped: {type(exc).__name__}"
    found = [f"forbidden path #{k}, paths={count}" for k, count in enumerate(counts, 1) if count]
    return (PATH_FOUND, "; ".join(found)) if found else (None, "")

def refusal(texts: Iterable[Text], private: Callable[[], bool]) -> Tuple[Optional[str], str]:
    """``(reason, detail)`` why *texts* may not be published, else ``(None, "")``. Never raises: an exception refuses.
    *private* is asked, and *texts* is read, only when the setting and the lists ask for it."""
    try:
        if (mode := _mode()) == "off":
            return None, ""
        from content_class import load_boundary
        boundary, path = load_boundary(), _private_list()
        client = boundary.file_state == "unusable" or boundary.client_name_lists is not None or boundary.client_name_lists_error
        if path is None and not client:
            if mode == "refuse":
                return UNAVAILABLE, "this machine has no list of private names or client domains"
            _notice_absent()
            return None, ""
        if mode == "public" and private():
            return None, ""
        found = _found(texts, _load_private(path) if path else [], _load_client(boundary))
    except Exception as exc:  # fail closed, and of a foreign one only its type: a message can hold a path or a value
        return UNAVAILABLE, str(exc) if isinstance(exc, _Unusable) else f"the check stopped: {type(exc).__name__}"
    return (FOUND, "; ".join(found)) if found else (None, "")
