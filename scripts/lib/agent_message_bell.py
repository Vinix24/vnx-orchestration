"""The doorbell of agent-messages (ADR-115, decision 10): ring a listener, and the session hooks.

A failing hook prints one line on stderr and exits 1, which blocks nothing. ``changed`` runs in the
background (``asyncRewake``), where the documentation does not say where that line goes. The backstop for
a ring lost there is the sweep: no ``ack`` rings again, then a point in ``vnx inbox`` (ADR-115, decision 12).
"""
from __future__ import annotations

import io, json, os, re, subprocess, sys, time  # noqa: E401
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from actor_class import DISPATCH_MARKERS
from atomic_io import atomic_write_text

TEXT = 'Post for {role}: run "vnx msg inbox"'
RING_EXIT = 42  # the shell maps it to 2, so a broken interpreter (exit 2) never rings
_ROLE = re.compile(r"[a-z][a-z0-9-]{1,31}/[a-z][a-z0-9-]{0,31}")
_THREAD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_CODE = re.compile(r"[a-z_]+")
MSG_TIMEOUT_S = 8
HINT_UNREADABLE = '[vnx msg] The list of roles could not be read; "vnx msg status" tells more.'


class HookFailed(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def bell_path(directory: Path, role: str) -> Path:
    if not _ROLE.fullmatch(role):
        raise ValueError("invalid role")
    return Path(directory) / "bells" / (role.replace("/", "__") + ".bell")


def ring(directory: Path, listener, *, timeout_s: float = 10.0) -> tuple[str, str]:
    """(outcome, detail): "failed" or "unverified", never "rung", never raises."""
    try:
        if listener is None or listener.action == "released":
            return "failed", "listener_gone"
        if listener.harness == "claude_code":
            bell = bell_path(directory, listener.role)
            if bell.parent.is_symlink():
                return "failed", "bell_unwritable"
            bell.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write_text(bell, f"{time.time_ns()}\n")
            return "unverified", "none"
        if listener.harness == "codex" and _THREAD.fullmatch(listener.session):
            argv = ["codex", "queue", "--thread", listener.session, "--message", TEXT.format(role=listener.role)]
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout_s)
            return ("unverified", "none") if done.returncode == 0 else ("failed", "command_failed")
        return "failed", "listener_gone"  # no bell for this harness: nobody is there to hear it
    except FileNotFoundError:
        return "failed", "command_missing"
    except subprocess.TimeoutExpired:
        return "failed", "timeout"
    except OSError:
        return "failed", "bell_unwritable" if listener.harness == "claude_code" else "command_failed"
    except Exception:  # vnx-silent-except: ring never raises into its caller; the outcome says failed
        return "failed", "command_failed"


def _held(session: str) -> list:
    """(directory, role, listener line) for every role this session holds; raises when that cannot be read."""
    import agent_messages

    directory = agent_messages.msg_dir()
    listeners = agent_messages.read_fold(directory).listeners
    return [(directory, role, line) for role, line in listeners.items() if line.session == session]


def _msg(args: list, cwd: str) -> tuple[int, str]:
    vnx = Path(__file__).resolve().parents[2] / "bin" / "vnx"
    done = subprocess.run(["bash", str(vnx), "msg", *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=MSG_TIMEOUT_S)
    return done.returncode, done.stderr


def _proves(path: Path, session: str) -> bool:
    try:
        if not 0 <= time.time() - path.stat().st_mtime <= 3600:
            return False
        proof = json.loads(path.read_text(encoding="utf-8"))
        named = proof["to_session"]
    except (FileNotFoundError, NotADirectoryError):
        return False  # no proof here, or it disappeared after the directory was listed
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HookFailed("rotation_proof_unreadable") from exc
    if not isinstance(named, str) or not named or (named == session and proof.get("run_id") != path.parent.name):
        raise HookFailed("rotation_proof_unreadable")
    return named == session


def _rotation_run_id(cwd: str, session: str):
    """The run id of the one takeover.json of the last hour that names this session, or ``None``. A failure raises, so
    no ``listen`` moves taken messages to ``unknown``; the user can run ``vnx msg listen --run-id <id>`` by hand."""
    import t0_rotation_state

    try:
        state = t0_rotation_state.state_dir(cwd)
    except RuntimeError:
        return None  # no project id: a role directory need not be a VNX project
    try:  # not glob: it hides a directory that cannot be read
        runs = [run for run in state.iterdir() if run.name.startswith("rotation-")]
    except FileNotFoundError:
        return None
    found = [run.name for run in runs if _proves(run / "takeover.json", session)]
    if len(found) > 1:
        raise HookFailed("rotation_proof_ambiguous")
    return found[0] if found else None


def _reason(status: int, err: str) -> str:
    """The reason code of a failed ``vnx msg``: by exit code for the ledger, else the first word of stderr."""
    word = (err.split() or [""])[0].rstrip(":")
    code = word if _CODE.fullmatch(word) else "listener_unavailable"
    return {4: "ledger_not_written", 5: "ledger_unreadable"}.get(status, code)


def _switch(key: str) -> bool:
    import config_registry

    return config_registry.get_bool(key)


def _tell(directory: Path, listener) -> None:
    """One JSON object for the session that holds its role: the start text and, with the doorbell on, the watch."""
    said = {"hookEventName": "SessionStart"}
    if _switch("VNX_MSG_DOORBELL"):
        said["watchPaths"] = [str(bell_path(directory, listener.role))]
    try:
        import agent_message_hint
        import agent_message_roles as roles

        said["additionalContext"] = agent_message_hint.start_text(
            listener, roles.load_roles(), _switch("VNX_MSG_CROSS_ACCOUNT"),
            directory=directory, now=datetime.now(timezone.utc))
    except Exception:  # vnx-silent-except: the bell must survive; the text says that the list could not be read
        said["additionalContext"] = HINT_UNREADABLE
    print(json.dumps({"hookSpecificOutput": said}))


def _start(cwd: str, session: str) -> None:
    import agent_message_roles as roles
    from agent_messages import Refused

    try:
        role = roles.role_for(Path(cwd), roles.load_roles()).role
    except Refused as refusal:
        if refusal.code != "role_unknown":
            raise
        return  # a directory without a role has no doorbell
    run_id = _rotation_run_id(cwd, session)
    status, err = _msg(["listen", *(["--run-id", run_id] if run_id else [])], cwd)
    code = _reason(status, err) if status else "listener_unavailable"
    if status == 0:
        for directory, held, listener in _held(session):
            if held == role:
                _tell(directory, listener)
                return
    missing = "" if os.environ.get("CLAUDE_PID") else " (CLAUDE_PID is not set)"
    print(f"[vnx msg] {role}: {code}{missing}. This session does not hold the role and gets no ring.")


def _refuses(message, directory: Path, fold, book, route: tuple) -> tuple[bool, str | None]:
    """(refuse, code of why that could not be decided, else ``None``). A call without text stays: no notice."""
    if not isinstance(message, str) or not message.strip():
        return False, None
    try:
        import agent_messages

        return agent_messages.refuses_sendmessage(directory, fold, book, *route, now=datetime.now(timezone.utc)), None
    except Exception as exc:  # vnx-silent-except: every failure lets the message through; the hint names it
        code = getattr(exc, "code", None)  # never the text of the exception, it can hold a path
        return False, code if isinstance(code, str) and _CODE.fullmatch(code) else type(exc).__name__


def _recorded(directory: Path, route: tuple) -> str | None:
    """Put the refusal on disk before it is said. ``None`` when it is there, else why the message must go through."""
    try:
        import agent_messages

        agent_messages.record_refusal(directory, *route, now=datetime.now(timezone.utc))
    except Exception:  # vnx-silent-except: no line, no refusal; the hint names it
        return "ledger_not_written"
    return None


def _sent(session: str, payload: dict) -> None:
    """``PreToolUse`` of ``SendMessage``: one hint when the mailbox takes this route. With
    ``VNX_MSG_REFUSE_SENDMESSAGE`` on and the mailbox certain to take it now, the refusal is recorded and the call
    is denied."""
    tool_input = payload.get("tool_input")
    to = tool_input.get("to") if isinstance(tool_input, dict) else None
    if "agent_id" in payload or not isinstance(to, str):  # ``agent_id``: a subagent holds no role of its own
        return
    import agent_message_hint
    import agent_message_roles as roles
    import agent_messages

    directory = agent_messages.msg_dir()
    fold = agent_messages.read_fold(directory)
    if not any(line.session == session for line in fold.listeners.values()):
        return
    book = roles.load_roles()
    route = agent_message_hint.send_route(to, session, fold.listeners, book, _switch("VNX_MSG_CROSS_ACCOUNT"))
    if not route:
        return
    refuse, undecided = _refuses(tool_input.get("message"), directory, fold, book, route)
    if refuse:
        undecided = _recorded(directory, route)
        refuse = undecided is None
    if refuse:
        said = {"permissionDecision": "deny", "permissionDecisionReason": agent_message_hint.refusal_text(route[1])}
    else:
        text = agent_message_hint.send_text(route[1])
        if undecided:
            text += f"\nThe refusal is on or unreadable, and could not be decided: {undecided}."
        said = {"additionalContext": text}
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **said}}))


def _project_rings(folder: str, word: str) -> bool:
    """Whether it is certain that the project's own settings run the hook with ``word`` for this call."""
    import guard_install as gi
    try:
        trees = [gi.read_settings(Path(folder, ".claude", name))[1].get("hooks", {})
                 for name in ("settings.json", "settings.local.json")]
    except gi.GuardInstallError as exc:
        raise HookFailed("project_settings_unreadable") from exc
    called = re.compile(rf"""(?:\.sh|\$\w+|\$\{{\w+\}})["']?\s+{word}(?![\w-])""")  # after the file or its variable
    known = {"type", "command", "timeout", "asyncRewake", "statusMessage"}  # another field, as `if`, may stop a hook
    return any(gi.BELL_HOOK in (line := str(entry.get("command"))) and called.search(line) and not gi.is_bell_hook(entry)
               and entry.get("type") == "command" and set(entry) <= known
               and (word != "changed" or entry.get("asyncRewake") is True)  # without it the ring wakes nobody
               for event, said in gi.BELL_EVENTS if said == word for tree in trees for group in tree.get(event, [])
               if group.get("matcher", "") in ("", "*") for entry in group.get("hooks", []))


def _user_level(stream):
    """The payload again when a user-level call may act; until the folder is that of a role, nothing is reported."""
    try:
        import agent_message_roles as roles
        import config_registry
        raw = stream.read()
        try:
            cwd = json.loads(raw).get("cwd") or os.getcwd()
        except (ValueError, AttributeError):
            cwd = os.getcwd()  # in the folder of a role, ``hook`` reports the broken payload
        named, _ = config_registry.resolve_with_source(roles.ROLES_FILE_KEY, strict_resolver=True)
        if not named or not named.strip():
            return None  # the default roles are for `vnx msg`, not for a hook that runs everywhere
        roles.role_for(Path(cwd), roles.load_roles())
    except Exception:  # vnx-silent-except: no proof of a role folder, and there a report is a leak; see vnx msg status
        return None
    return io.StringIO(raw)


def _held_or_report(session: str, payload: dict, event: str, user: bool) -> list:
    """``_held`` for ``_watch``. A failure is raised to ``main`` in the folder of a role only, once per call."""
    try:
        return _held(session)
    except Exception:  # vnx-silent-except: outside a role folder a report is a leak; inside one it is raised
        if _user_level(io.StringIO(json.dumps(payload))) is None:
            return []
        if user and _project_rings(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or os.getcwd(), event):
            return []  # the project's own hook reports it
        raise


def _watch(event: str, stream, user: bool) -> int:
    """``changed`` and ``moved``: the ledger decides, not the directory. Without proof that this session holds a role,
    silence; a ledger that cannot be read is reported in the folder of a role."""
    try:
        if any(os.environ.get(k) for k in DISPATCH_MARKERS) or not _switch("VNX_MSG_ENABLED") or not _switch("VNX_MSG_DOORBELL"):
            return 0
        payload = json.load(stream)
        session = payload.get("session_id")
        if not isinstance(session, str) or not session or os.environ.get("CLAUDE_CODE_SESSION_ID", session) != session:
            return 0
    except Exception:  # vnx-silent-except: a broken payload or switch, as quiet as a call that is not ours
        return 0
    held = _held_or_report(session, payload, event, user)
    if not held or (user and _project_rings(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or os.getcwd(), event)):
        return 0
    if event == "moved":
        watch = [str(bell_path(directory, role)) for directory, role, _ in held]
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "CwdChanged", "watchPaths": watch}}))
    elif isinstance(payload.get("file_path"), str):
        for directory, role, _ in held:
            if bell_path(directory, role).resolve() == Path(payload["file_path"]).resolve():
                print(TEXT.format(role=role), file=sys.stderr)
                return RING_EXIT
    return 0


def hook(event: str, stream, user: bool = False) -> int:
    if event in ("changed", "moved"):
        return _watch(event, stream, user)
    if user and (stream := _user_level(stream)) is None:
        return 0
    # The switches come before stdin: with messages off, nothing about the input can fail.
    if any(os.environ.get(k) for k in DISPATCH_MARKERS) or not _switch("VNX_MSG_ENABLED"):
        return 0
    payload = json.load(stream)
    session, cwd = payload.get("session_id"), payload.get("cwd") or os.getcwd()
    if user and _project_rings(os.environ.get("CLAUDE_PROJECT_DIR") or cwd, event):
        return 0
    if not isinstance(session, str) or not session or os.environ.get("CLAUDE_CODE_SESSION_ID", session) != session:
        return 0
    os.environ["CLAUDE_CODE_SESSION_ID"] = session
    if event == "start":
        _start(cwd, session)
    elif event == "send":
        _sent(session, payload)
    elif event == "end" and payload.get("reason") != "clear" and _held(session):
        status, err = _msg(["release"], cwd)
        if status and _held(session):  # holds nothing now: the other call released first
            raise HookFailed(_reason(status, err))
    return 0


def main(argv: list) -> int:
    event = argv[0] if argv and argv[0] in ("start", "end", "changed", "moved", "send") else "unknown"
    try:
        return hook(event, sys.stdin, user=argv[1:] == ["user"])
    except Exception as exc:  # reported below; never the text of the exception, it can hold a path
        code = getattr(exc, "code", None)
        what = code if isinstance(code, str) and _CODE.fullmatch(code) else type(exc).__name__
        print(f"[vnx msg] doorbell {event} failed: {what}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
