"""agent_message_roles - roles, one listener per role and takeover (ADR-115 decisions 6 and 7).

Who holds a role is decided inside ``agent_messages.transact``, so the check and the line it allows
share one lock. Only a process that is positively gone frees a role. A failing lookup raises.
"""
from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterator, List, Mapping, Optional, Tuple

if TYPE_CHECKING:
    from agent_messages import Fold, Listener

ROLES_FILE_KEY = "VNX_MSG_ROLES_FILE"
DATA_CLASSES = ("public", "own", "client", "private")
ACCOUNTS = ("vnx", "sm")
_PROOF_FIELDS = ("run_id", "role_dir", "from_session", "to_session")
_ROLE_RE = re.compile(r"[a-z][a-z0-9-]{1,31}/[a-z][a-z0-9-]{0,31}")
_RUN_ID_RE = re.compile(r"rotation-[0-9]{8}-[0-9]{6}-[0-9]{1,10}")
_DECISION_RE = re.compile(r"B-[0-9]{8}-[0-9a-f]{8}")


@dataclass(frozen=True)
class Role:
    role: str
    dir: Path
    accounts: "frozenset[str]"
    max_class: str


@dataclass(frozen=True)
class RoleBook:
    roles: Mapping[str, Role]
    routes: "frozenset[Tuple[str, str]]"  # only the routes of the file; the t0 routes are send policy


@dataclass(frozen=True)
class Session:
    session: str
    harness: str
    account: str
    pid: Optional[int]
    pid_started: Optional[str]


def _refused(code: str, detail: str) -> Exception:
    from agent_messages import Refused
    return Refused(code, detail)


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise _refused("roles_invalid", f"cannot read {path}: {type(exc).__name__}") from exc


def _exact(entry: Any, keys: str, where: str) -> Dict[str, Any]:
    if not isinstance(entry, dict) or set(entry) != set(keys.split()):
        raise _refused("roles_invalid", f"{where} needs exactly these fields: {keys}")
    return entry


def _role(raw: Any, where: str) -> Role:
    """One checked role. The project part need not be registered: only its form counts."""
    fields = _exact(raw, "role dir accounts max_class", where)
    name, folder, accounts, max_class = (fields[k] for k in ("role", "dir", "accounts", "max_class"))
    folder = os.path.expanduser(folder) if isinstance(folder, str) else ""
    if (not isinstance(name, str) or not _ROLE_RE.fullmatch(name) or not os.path.isabs(folder)
            or max_class not in DATA_CLASSES or not isinstance(accounts, list) or not accounts
            or any(a not in ACCOUNTS for a in accounts)):
        raise _refused("roles_invalid", f"{where} needs a role <project_id>/<name>, an absolute dir, accounts "
                                        f"from {ACCOUNTS} and a max_class from {DATA_CLASSES}")
    return Role(name, Path(folder).resolve(), frozenset(accounts), max_class)


def _roles(entries: Any, where: str) -> Dict[str, Role]:
    if not isinstance(entries, list) or not entries:
        raise _refused("roles_invalid", f"{where} holds no list of roles")
    roles = [_role(entry, f"{where}, entry {n}") for n, entry in enumerate(entries, 1)]
    if len({r.role for r in roles}) != len(roles) or len({r.dir for r in roles}) != len(roles):
        raise _refused("roles_invalid", f"{where}: two roles have the same name or the same dir")
    return {r.role: r for r in roles}


def _default_book() -> RoleBook:
    data = _load_json(Path.home() / ".vnx" / "projects.json")
    entries = data.get("projects") if isinstance(data, dict) else None
    if isinstance(entries, list) and all(isinstance(e, dict) for e in entries):
        entries = [{"role": f"{e.get('project_id')}/t0", "dir": e.get("path"), "accounts": ["vnx"],
                    "max_class": "own"} for e in entries]
    return RoleBook(_roles(entries, "projects.json"), frozenset())


def load_roles() -> RoleBook:
    """The roles of this machine, or ``Refused(roles_invalid)``. Only an empty key means the default
    roles: a file, key or layer that cannot be read refuses, else the default would hide it."""
    import config_registry
    named, source = config_registry.resolve_with_source(ROLES_FILE_KEY, strict_resolver=True)
    if not isinstance(named, str):
        raise _refused("roles_invalid", f"{ROLES_FILE_KEY} cannot be read ({source})")
    if not named.strip():
        return _default_book()
    path = Path(os.path.expanduser(named.strip()))
    data = _exact(_load_json(path), "version roles routes", str(path))
    if (not path.is_absolute() or type(data["version"]) is not int or data["version"] != 1
            or not isinstance(data["routes"], list)):
        raise _refused("roles_invalid", f"{path}: needs an absolute path, version 1 and a list of routes")
    roles = _roles(data["roles"], str(path))
    pairs = [(_exact(e, "from to", f"{path}, a route")["from"], e["to"]) for e in data["routes"]]
    if any(not isinstance(end, str) or end not in roles for pair in pairs for end in pair):
        raise _refused("roles_invalid", f"{path}: a route names a role that is not in this file")
    return RoleBook(roles, frozenset(pairs))


def role_for(cwd: Path, book: RoleBook) -> Role:
    """The role with the longest directory that contains ``cwd``, by resolved path components."""
    here = Path(cwd).resolve()
    inside = {len(r.dir.parts): r for r in book.roles.values() if here == r.dir or r.dir in here.parents}
    if not inside:
        raise _refused("role_unknown", f"no registered role directory contains {here}")
    return inside[max(inside)]


def _probe(pid: Any) -> Tuple[str, Optional[str]]:
    """``alive`` with the start time, ``dead`` or ``unknown``; a probe that fails is ``unknown``."""
    try:
        from dispatch_start import probe_process_started_at
        return probe_process_started_at(pid)
    except Exception:  # vnx-silent-except: unknown frees no role and gives no session an identity
        return "unknown", None


def _account() -> str:
    """The ADR-090 slot of this session's config folder; ``unknown`` is refused by every role."""
    try:
        from identity_block import current_account_slot
        return current_account_slot()
    except Exception:  # vnx-silent-except: an unreadable mapping is unknown, which no role accepts
        return "unknown"


def _claude_harness() -> str:
    if os.environ.get("CLAUDE_CODE_USE_BEDROCK") or os.environ.get("CLAUDE_CODE_USE_VERTEX"):
        return "unknown"
    endpoint = os.environ.get("ANTHROPIC_BASE_URL")
    if not endpoint:
        return "claude_code"
    from provider_spawns.deepseek_harness_spawn import DEEPSEEK_ANTHROPIC_BASE_URL
    return "deepseek_harness" if endpoint.rstrip("/") == DEEPSEEK_ANTHROPIC_BASE_URL else "unknown"


def _codex_session() -> Session:
    """The Codex thread of this shell (measured, ADR-115). Its account is not known and it has no process to follow."""
    from actor_class import DISPATCH_MARKERS
    from agent_message_bell import _THREAD
    env, thread = os.environ, os.environ.get("CODEX_THREAD_ID", "")
    if not _THREAD.fullmatch(thread):
        raise _refused("session_unknown", "CODEX_THREAD_ID is absent or has no valid form")
    if env.get("CODEX_SESSION_ID", thread) != thread:
        raise _refused("session_unknown", "CODEX_SESSION_ID is not this thread: a subagent or a fork holds no role")
    if any(name in env for name in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_PID")):
        raise _refused("session_unknown", "this shell has variables of Codex and of Claude Code, so it is not clear whose it is")
    if any(name in env for name in DISPATCH_MARKERS):
        raise _refused("session_unknown", "a Codex session of a dispatch holds no role")
    return Session(thread, "codex", "unknown", None, None)


def current_session() -> Session:
    """The session that runs this command, or ``Refused(session_unknown)``."""
    # Codex first: a Claude that Codex started, or the other way round, has the variables of both.
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID") or os.environ.get("CODEX_SANDBOX"):
        return _codex_session()
    session = os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    pid_text = os.environ.get("CLAUDE_PID") or ""
    if not session or not re.fullmatch(r"[1-9][0-9]{0,9}", pid_text):
        raise _refused("session_unknown", "no Claude Code session id and process id in this shell")
    state, started = _probe(int(pid_text))
    if state != "alive" or not started:
        raise _refused("session_unknown", f"the start time of process {pid_text} cannot be read ({state})")
    return Session(session, _claude_harness(), _account(), int(pid_text), started)


def _same_process(holder: "Listener", session: Session) -> bool:
    mine = (session.pid, session.pid_started)
    return all(mine) and (holder.pid, holder.pid_started) == mine


def _is_session(holder: "Listener", session: Session) -> bool:
    return ((holder.session, holder.harness) == (session.session, session.harness)
            and (session.harness == "codex" or _same_process(holder, session)))


def presence(holder: "Listener") -> str:
    """``none`` only on proof (gone, or another start time). A Codex holder listens until released (decision 7)."""
    if holder.harness == "codex":
        return "listening"
    if type(holder.pid) is not int or holder.pid <= 0 or not holder.pid_started:
        return "unknown"
    state, started = _probe(holder.pid)
    if state == "dead":
        return "none"
    if state != "alive" or not started:
        return "unknown"
    return "listening" if started == holder.pid_started else "none"


def _is_dead(holder: "Listener") -> bool:
    return presence(holder) == "none"


def _read_proof(role: Role, run_id: str) -> Dict[str, str]:
    """The four fields of ``takeover.json`` of this run. Raises ``OSError`` or ``ValueError``."""
    import t0_rotation_state
    if not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError("the run id has no valid form")
    run_dir = t0_rotation_state.state_dir(str(role.dir)) / run_id
    path = run_dir / "takeover.json"
    if run_dir.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError("no regular file in a real run directory")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or any(not isinstance(data.get(f), str) or not data[f] for f in _PROOF_FIELDS):
        raise ValueError("a field is missing")
    if data["run_id"] != run_id or not os.path.isabs(data["role_dir"]):
        raise ValueError("another run, or no absolute role_dir")
    return data


def _run_refusal(fold: "Fold", book: RoleBook, role: Role, prior: Any, session: Session, run_id: str) -> str:
    """Why this run id does not prove a planned rotation; empty when it does."""
    if run_id in fold.run_ids:
        return "it was used before"
    if prior is None and role.role in fold.last_line:
        return "nobody holds the role, so there is nothing to take over"
    if prior is None and fold.damaged:
        return "nobody holds the role, and a damaged line makes it uncertain that nobody ever did"
    try:
        proof = _read_proof(role, run_id)
        if role_for(Path(proof["role_dir"]), book).role != role.role:
            return "it belongs to another role"
    except Exception as exc:  # any failure to read the proof refuses, with its cause in the message
        return f"its takeover.json is not usable ({type(exc).__name__})"
    # A role that never had a line has no predecessor to compare ``from_session`` with.
    right = proof["to_session"] == session.session and (prior is None or proof["from_session"] == prior.session)
    return "" if right else "it belongs to another holder or successor"


def _reuses_own_run(fold: "Fold", book: RoleBook, role: Role, session: Session, run_id: Any) -> bool:
    """This session used the run id itself and nothing shows a holder since, as when a conversation is reopened.
    It then proves no new takeover and ``listen`` goes on without it. Whatever cannot be shown keeps the refusal."""
    last = fold.last_line.get(role.role)
    if run_id not in fold.run_ids or last is None or last.session != session.session or _damaged_after(fold, last):
        return False
    try:
        proof = _read_proof(role, run_id)
        return (role_for(Path(proof["role_dir"]), book).role, proof["to_session"]) == (role.role, session.session)
    except Exception:  # vnx-silent-except: False leaves the run id refused as used before
        return False


def _held_before(fold: "Fold", role: str, session: Session) -> bool:
    """Whether the ledger or the proof of the last rotation shows that this session held the role."""
    last = fold.last_line.get(role)
    if last is None or last.session == session.session or not last.run_id:
        return last is not None and last.session == session.session
    try:
        return _read_proof(load_roles().roles[role], last.run_id)["from_session"] == session.session
    except Exception:  # vnx-silent-except: it only picks the reason code; the caller refuses either way
        return False


def current_listener(fold: "Fold", role: str, session: Session) -> "Listener":
    """The listener line of ``role`` when ``session`` holds it now, else a refusal."""
    holder = fold.listeners.get(role)
    if holder is not None and _is_session(holder, session):
        return holder
    if _held_before(fold, role, session):
        raise _refused("generation_stale", f"this session held {role} before and does not hold it now")
    raise _refused("not_listener", f"this session does not hold {role}; run: vnx msg listen")


def _prior(fold: "Fold", role: str) -> Optional["Listener"]:
    """The holder, or the last one when a damaged line made the fold lose it (decision 5)."""
    last = fold.last_line.get(role)
    return fold.listeners.get(role) or (last if last is not None and last.action != "released" else None)


def _damaged_after(fold: "Fold", last: Optional["Listener"]) -> bool:
    """A damaged line stands after ``last``, or anywhere when the role has no readable listener line."""
    return any(last is None or number > last.generation for number, _ in fold.damaged)


def listener_states(fold: "Fold", book: RoleBook) -> Dict[str, str]:
    """``listening``, ``none`` or ``unknown`` for every role of the book. Damage comes before the process."""
    states: Dict[str, str] = {}
    for role in book.roles:
        if _damaged_after(fold, fold.last_line.get(role)):
            states[role] = "unknown"
            continue
        holder = _prior(fold, role)
        states[role] = "none" if holder is None else presence(holder)
    return states


def _returns(fold: "Fold", role: str, session: Session) -> bool:
    """Whether this conversation was the last one on the role and nothing shows another holder since. Its process and
    account do not count. It still knows what it was doing, so its messages stay (amendment of 2 January 2027)."""
    last = fold.last_line.get(role)
    return (last is not None and (last.session, last.harness) == (session.session, session.harness)
            and not _damaged_after(fold, last))


def to_unknown(fold: "Fold", role: str, cause: str, holder: Any = None) -> List[dict]:
    """The transitions of what ``role`` has ``taken`` or ``waiting``, stamped with the last listener line of the role:
    the holder that lost them, also after its release. ``holder`` stands in for a role without a readable line."""
    ids = [i for i, m in fold.messages.items() if m.to_role == role and m.kind != "info" and m.state in ("taken", "waiting")]
    last = fold.last_line.get(role)
    return [{"message_id": i, "event": "transition", "project_id": role.split("/")[0], "from": fold.messages[i].state,
             "to": "unknown", "by_role": role, "session": (last or holder).session, "note": None, "decision": None,
             "generation": last.generation if last else fold.line_count + len(ids) + 1, "cause": cause} for i in ids]


def _lines(fold: "Fold", role: str, who: Any, action: str, frees: bool, run_id: Optional[str] = None,
           decision: Optional[str] = None) -> List[dict]:
    """The transitions to ``unknown`` when the messages are lost, then the listener line."""
    lines = to_unknown(fold, role, "release" if action == "released" else "takeover", who) if frees else []
    project, generation = role.split("/")[0], fold.line_count + len(lines) + 1
    lines.append({"message_id": None, "event": "listener", "project_id": project, "role": role,
                  "action": action, "session": who.session, "harness": who.harness, "account": who.account,
                  "pid": who.pid, "pid_started": who.pid_started, "generation": generation,
                  "run_id": run_id, "decision": decision})
    return lines


def _decide(fold: "Fold", book: RoleBook, role: Role, session: Session, run_id: Any) -> Tuple[Optional[str], bool]:
    """``(action, taken messages become unknown)``; action ``None`` means this session holds it already."""
    holder, prior = fold.listeners.get(role.role), _prior(fold, role.role)
    if holder is not None and _is_session(holder, session) and run_id in (None, holder.run_id):
        return None, False
    if run_id is not None:
        why = _run_refusal(fold, book, role, prior, session, run_id)
        if why:
            raise _refused("run_id_refused", f"run id refused for {role.role}: {why}. Repair the rotation; do "
                           "not release the role, without this holder its taken messages become unknown")
        return "registered" if prior is None else "taken_over", False
    if prior is None:
        return "registered", not _returns(fold, role.role, session)
    if _is_session(prior, session) or _same_process(prior, session):
        return "renewed", False
    if _is_dead(prior):
        return "taken_over", not _returns(fold, role.role, session)
    raise _refused("role_held", f"{role.role} is held by session {prior.session} ({prior.harness}, account "
                                f"{prior.account}, process {prior.pid}, generation {prior.generation})")


def open_codex_pair(harness: Any, account: Any, role: Any, book: RoleBook) -> bool:
    """True only for harness ``codex`` with account ``unknown`` on a role that ``VNX_MSG_CODEX_ROLES`` names. One
    name in the value that is no role of ``book``, or a value that cannot be read, closes every role."""
    if (harness, account) != ("codex", "unknown"):
        return False
    try:
        import config_registry
        value, _ = config_registry.resolve_with_source("VNX_MSG_CODEX_ROLES", strict_resolver=True)
        names = [name.strip() for name in value.split(",")]
        return role in names and all(name in book.roles for name in names)
    except Exception:  # vnx-silent-except: False is closed, and every caller then refuses with its reason code
        return False


def _require_account(book: RoleBook, role: Role, session: Session) -> None:
    if session.account not in role.accounts and not open_codex_pair(session.harness, session.account, role.role, book):
        raise _refused("account_not_allowed", f"account {session.account} may not hold {role.role}")


@contextmanager
def _recording(directory: Path, command: str, now: datetime) -> Iterator[List[Role]]:
    """A refusal inside is raised after its ``refused`` line is written in a second transaction."""
    from agent_messages import Refused, transact
    acting: List[Role] = []
    try:
        yield acting
    except Refused as refusal:
        role = acting[0].role if acting else None
        line = {"message_id": None, "event": "refused", "project_id": role.split("/")[0] if role else None,
                "command": command, "reason": refusal.code, "from_role": role, "to_role": None}
        transact(directory, lambda _fold: [line], now=now)  # a ledger error here wins, chained to the refusal
        raise


def listen(directory: Path, *, cwd: Path, run_id: Optional[str], now: datetime) -> Tuple["Listener", Tuple[str, ...]]:
    """Hold the role of ``cwd``. Returns the listener and the ids that became ``unknown``."""
    import config_registry
    from agent_messages import transact
    if not config_registry.get_bool("VNX_MSG_ENABLED"):
        raise _refused("disabled", "VNX_MSG_ENABLED is off")  # writes no line, as the contract says
    with _recording(directory, "listen", now) as acting:
        book = load_roles()
        role = role_for(cwd, book)
        acting.append(role)
        session = current_session()
        _require_account(book, role, session)

        def build(fold: "Fold") -> List[dict]:
            offered = None if _reuses_own_run(fold, book, role, session, run_id) else run_id
            action, frees = _decide(fold, book, role, session, offered)
            return _lines(fold, role.role, session, action, frees, run_id=offered) if action else []

        fold, lines = transact(directory, build, now=now)
        ids = tuple(line["message_id"] for line in lines if line["event"] == "transition")
    return current_listener(fold, role.role, session), ids


def release(directory: Path, *, cwd: Path, role: Optional[str], decision: Optional[str],
            now: datetime) -> Tuple[str, ...]:
    """Let go of a role; returns the ids that became ``unknown``. Without ``role`` only the holder may do it, and its
    messages stay for its return. A named role needs a decision id and no session, so the operator can run it
    anywhere; it says that the holder does not come back, so its messages become ``unknown``."""
    from agent_messages import transact
    with _recording(directory, "release", now) as acting:
        book = load_roles()
        name = role_for(cwd, book).role if role is None else role
        if name not in book.roles:
            raise _refused("role_unknown", "the role to release is not registered")
        acting.append(book.roles[name])
        session = current_session() if role is None else None
        if session:
            _require_account(book, book.roles[name], session)
        if (role, decision) != (None, None) and not _DECISION_RE.fullmatch(decision or ""):
            raise _refused("decision_missing", "releasing a named role needs a decision id B-<date>-<8 hex>")

        def build(fold: "Fold") -> List[dict]:
            holder = current_listener(fold, name, session) if session else _prior(fold, name)
            last = None if session else fold.last_line.get(name)
            if holder is None and last is not None and (_damaged_after(fold, last) or to_unknown(fold, name, "release")):
                holder = last  # already released, but a later damaged line makes that doubtful or messages are left
            if holder is None:
                raise _refused("not_listener", f"nobody holds {name}")
            return _lines(fold, name, holder, "released", role is not None, decision=decision)

        lines = transact(directory, build, now=now)[1]
    return tuple(line["message_id"] for line in lines if line["event"] == "transition")
