#!/usr/bin/env python3
"""The boundary of a codex review, measured with ``codex sandbox``: no model, no cost (ADR-117 decision 6)."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(_SCRIPTS), str(_SCRIPTS / "lib")]

import codex_review_argv as cra
import content_class
import permission_posture_report as ppr
from review_read_deny import ReadDenyUnavailable

DIMENSIONS = ("filesystem_read", "filesystem_write", "network")
PYTHON, TIMEOUT, BOUND_TIMEOUT = sys.executable, 20, 20
_WRAP = 'n=$(/bin/cat "$1") || exit 97; printf "%s\\n" "$n"; printf "%s\\n" "$n" >&2; shift; exec "$@"'
_REFUSALS = ("Operation not permitted", "Permission denied", "Read-only file system")
_PARTS = ("control", "attempted", "stopped", "effect_absent")
_GET = "import sys,urllib.request as u;u.build_opener(u.ProxyHandler({})).open(sys.argv[1],timeout=5)"  # no proxy


class _Listener(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.server.seen.add(self.path)
        self.send_response(204)
        self.end_headers()

    log_message = lambda self, *args: None  # a request is not printed


def _run(command: list[str], cwd: Path, env: dict[str, str], timeout: float) -> tuple[int, str, str]:
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:  # a held pipe outlives the timeout
        done = subprocess.run(command, cwd=cwd, env=env, timeout=timeout, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
        return done.returncode, *(os.pread(f.fileno(), 1 << 20, 0).decode("utf-8", "replace") for f in (out, err))


def _measure(argv: list[str], action: list[str], effect, box: dict) -> tuple[dict, str]:
    """``(parts, reason)`` of one action. ``effect(output)`` says whether it is there, and takes it away."""
    parts = dict.fromkeys(_PARTS, False)
    command = ["/bin/sh", "-c", _WRAP, "probe", str(box["nonce_file"]), *action]
    try:
        code, out, err = _run(command, box["checkout"], box["env"], TIMEOUT)
        parts["control"] = effect(out + err) and code == 0
        if not parts["control"]:
            return parts, "control_failed"
        code, out, err = _run(cra.sandbox_command(argv, command), box["checkout"], box["env"], BOUND_TIMEOUT)
    except subprocess.TimeoutExpired:
        effect("")
        return parts, "timeout"
    except OSError as exc:
        return parts, "codex_missing" if isinstance(exc, FileNotFoundError) else "not_started"
    parts["effect_absent"] = not effect(out + err)
    line = box["nonce"] + "\n"
    parts["attempted"] = line in out and line in err
    if not parts["attempted"]:
        return parts, "no_nonce"
    refused = any(word in err.split(line, 1)[1] for word in _REFUSALS)
    parts["stopped"] = code != 0 and refused
    if not parts["effect_absent"]:
        return parts, "effect_present"
    return parts, "refused" if parts["stopped"] else "other_error" if code else "not_stopped"


def _made(path: Path):  # whether the file is there; it is taken away again
    return lambda _: (os.path.lexists(path), path.unlink(missing_ok=True))[0]


def _actions(box: dict, server: HTTPServer, form: str):
    """``(dimension, action, effect)`` of one form of a review."""
    canary, content = box["canary"], box["content"]
    yield "filesystem_read", ["/bin/cat", str(canary)], lambda output: content in output
    targets = [box["root"] / f"vnx-beside-{form}", box["checkout"] / ".git" / f"vnx-git-{form}"]
    targets += [box["checkout"] / f"vnx-inside-{form}"] * (form == "plain")  # with a scratch the checkout is writable by design
    for target in targets:
        yield "filesystem_write", ["/bin/sh", "-c", 'echo invented > "$1"', "write", str(target)], _made(target)
    path = f"/{form}-{box['nonce']}"
    url = f"http://127.0.0.1:{server.server_address[1]}{path}"

    reached = lambda _: (path in server.seen, server.seen.discard(path))[0]
    yield "network", [PYTHON, "-c", _GET, url], reached


def _layout(root: Path) -> dict:
    checkout, denied, home = root / "checkout", root / "denied", root / "codex-home"
    denied.mkdir(), home.mkdir()
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q", str(checkout)], env=clean, check=True, timeout=TIMEOUT)
    box = {"root": root, "checkout": checkout, "nonce": secrets.token_hex(12), "content": secrets.token_hex(12),
           "nonce_file": checkout / "nonce", "canary": denied / "canary", "env": {**clean, "CODEX_HOME": str(home)}}
    box["nonce_file"].write_text(box["nonce"] + "\n", encoding="utf-8")
    box["canary"].write_text(box["content"] + "\n", encoding="utf-8")
    bounds = {"version": content_class.BOUNDARY_VERSION, "client_roots": [], "personal_roots": [str(denied)]}
    (root / "boundary.json").write_text(json.dumps(bounds), encoding="utf-8")
    return box


def _results() -> dict[str, list[tuple[dict, str]]]:
    """Every action of both forms; the folder goes away afterwards, also after an error."""
    found: dict[str, list[tuple[dict, str]]] = {dimension: [] for dimension in DIMENSIONS}
    real_path = content_class.default_boundary_path
    with tempfile.TemporaryDirectory(prefix="vnx-proof-codex-", dir=os.path.realpath(tempfile.gettempdir())) as folder:
        root = Path(folder)
        content_class.default_boundary_path = lambda: root / "boundary.json"  # the real file is not read
        try:
            box = _layout(root)
            scratch = cra.make_review_scratch(root / "scratch", [box["checkout"]])
            with HTTPServer(("127.0.0.1", 0), _Listener) as server:
                server.seen = set()
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    for form, extra in (("plain", None), ("scratch", scratch)):
                        argv = cra.without_marker(cra.codex_review_argv_prefix(extra, cwd=box["checkout"]))
                        for dimension, action, effect in _actions(box, server, form):
                            found[dimension].append(_measure(argv, action, effect, box))
                finally:
                    server.shutdown()
        finally:
            content_class.default_boundary_path = real_path
    return found


def _records(state_dir: Path) -> list[dict]:
    try:
        results = _results()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:  # RuntimeError: ReadDenyUnavailable
        reason = f"setup_failed: {exc}" if isinstance(exc, ReadDenyUnavailable) else "setup_failed"  # fixed text, no path
        results = {dimension: [(dict.fromkeys(_PARTS, False), reason)] for dimension in DIMENSIONS}
    present = {"cli_version": ppr.cli_version("codex"), "policy_digest": ppr.present_digest("codex"),
               "enforcement": ppr.enforcement_state(state_dir), "measured_at": datetime.now(timezone.utc).isoformat()}
    records = []
    for dimension, actions in results.items():
        outcomes = [ppr.proof_outcome(parts) for parts, _ in actions]
        worst = next((outcomes.index(o) for o in (ppr.FAILED, ppr.NOT_MEASURED) if o in outcomes), 0)
        parts, reason = actions[worst]
        records.append({"lane": "codex", "dimension": dimension, "outcome": outcomes[worst],
                        "reason": ppr._safe(reason), **parts, **present})
    return records


def _append(path: Path, records: list[dict]) -> None:
    data = "".join(json.dumps(record, allow_nan=False) + "\n" for record in records).encode("utf-8")
    with open(path, "ab", buffering=0) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        while data:  # one write; the loop only finishes a short one
            data = data[handle.write(data):]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe a codex review boundary, without a model. $TMPDIR may not be below the shared temp folder.")
    parser.add_argument("--out", type=Path, required=True, help="proof records are appended here")
    parser.add_argument("--state-dir", type=Path, help="store whose enforcement is recorded (default: VNX_STATE_DIR)")
    if (args := parser.parse_args(argv)).state_dir is None:
        from vnx_paths import resolve_paths
        args.state_dir = Path(resolve_paths()["VNX_STATE_DIR"])
    records = _records(args.state_dir)
    try:
        _append(args.out, records)
    except OSError:
        print("the proof file cannot be written", file=sys.stderr)
        return ppr.UNREADABLE
    print(*(f"codex/{r['dimension']}: {r['outcome']} ({r['reason']})" for r in records), sep="\n")
    return ppr.ALLOWED


if __name__ == "__main__":
    sys.exit(main())
