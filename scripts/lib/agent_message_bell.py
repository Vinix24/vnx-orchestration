"""The doorbell of agent-messages (ADR-115, decision 10): ring a listener, and the session hooks."""
from __future__ import annotations

import contextlib, json, os, re, subprocess, sys, time  # noqa: E401
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from atomic_io import atomic_write_text

TEXT = 'Post for {role}: run "vnx msg inbox"'
RING_EXIT = 42  # the shell maps it to 2, so a broken interpreter (exit 2) never rings
_ROLE = re.compile(r"[a-z][a-z0-9-]{1,31}/[a-z][a-z0-9-]{0,31}")
_THREAD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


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
    """(directory, role) for every role this session holds; raises when that cannot be read."""
    import agent_messages

    directory = agent_messages.msg_dir()
    listeners = agent_messages.read_fold(directory).listeners
    return [(directory, role) for role, line in listeners.items() if line.session == session]


def _msg(args: list, cwd: str) -> tuple[int, str]:
    vnx = Path(__file__).resolve().parents[2] / "bin" / "vnx"
    done = subprocess.run(["bash", str(vnx), "msg", *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8)
    return done.returncode, done.stderr


def _rotation_run_id(cwd: str, session: str):
    """The run id of the takeover.json of the last hour that names this session, when there is exactly one."""
    import t0_rotation_state

    found = []
    for path in t0_rotation_state.state_dir(cwd).glob("rotation-*/takeover.json"):
        try:
            proof = json.loads(path.read_text(encoding="utf-8"))
            recent = 0 <= time.time() - path.stat().st_mtime <= 3600
        except (OSError, ValueError):
            continue  # an unreadable proof is no match; listen then decides without a run id
        if recent and isinstance(proof, dict) and proof.get("to_session") == session \
                and proof.get("run_id") == path.parent.name:
            found.append(path.parent.name)
    return found[0] if len(found) == 1 else None


def _start(cwd: str, session: str) -> None:
    import agent_message_roles as roles

    try:
        role = roles.role_for(Path(cwd), roles.load_roles()).role
    except Exception:  # vnx-silent-except: a directory without a known role stays silent
        return
    code = "listener_unavailable"
    try:
        run_id = None
        with contextlib.suppress(Exception):  # vnx-silent-except: no readable run directory means no run id
            run_id = _rotation_run_id(cwd, session)
        status, err = _msg(["listen", *(["--run-id", run_id] if run_id else [])], cwd)
        if status == 0:
            for directory, held in _held(session):
                if held == role:
                    print(json.dumps({"hookSpecificOutput": {
                        "hookEventName": "SessionStart", "watchPaths": [str(bell_path(directory, role))]}}))
                    return
        else:
            word = (err.split() or [""])[0].rstrip(":")
            code = word if re.fullmatch(r"[a-z_]+", word) else code
    except Exception:  # vnx-silent-except: the fixed line below shows the failure
        pass
    missing = "" if os.environ.get("CLAUDE_PID") else " (CLAUDE_PID is not set)"
    print(f"[vnx msg] {role}: {code}{missing}. This session does not hold the role and gets no ring.")


def hook(event: str, payload: dict) -> int:
    import config_registry

    if os.environ.get("VNX_DISPATCH_ID") or not all(
            config_registry.get_bool(key) for key in ("VNX_MSG_ENABLED", "VNX_MSG_DOORBELL")):
        return 0
    session, cwd = payload.get("session_id"), payload.get("cwd") or os.getcwd()
    if not isinstance(session, str) or not session or os.environ.get("CLAUDE_CODE_SESSION_ID", session) != session:
        return 0
    os.environ["CLAUDE_CODE_SESSION_ID"] = session
    if event == "start":
        _start(cwd, session)
    elif event == "end" and payload.get("reason") != "clear" and _held(session):
        _msg(["release"], cwd)
    elif event == "changed" and isinstance(payload.get("file_path"), str):
        changed = Path(payload["file_path"]).resolve()
        for directory, role in _held(session):
            if bell_path(directory, role).resolve() == changed:
                print(TEXT.format(role=role), file=sys.stderr)
                return RING_EXIT
    return 0


if __name__ == "__main__":
    try:
        sys.exit(hook(sys.argv[1], json.load(sys.stdin)))
    except Exception:  # vnx-silent-except: a hook never blocks a session
        sys.exit(0)
