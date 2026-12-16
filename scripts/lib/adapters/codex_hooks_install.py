#!/usr/bin/env python3
"""Register every Claude PreToolUse guard with codex through the hook adapter (HB-5b).

``install`` builds one codex ``PreToolUse`` entry per guard in ``.claude/settings.json`` (an adapter
call pinned to the guard's sha256) and merges them into ``$CODEX_HOME/hooks.json`` (else
``~/.codex/hooks.json``) under a lock, atomically; other entries are kept, a non-object file is refused.
``check`` exits 0 only when hooks.json holds exactly the entries ``install`` would write. Codex runs
an unmanaged hook only after it is reviewed (``/hooks`` in the codex TUI).
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from atomic_io import atomic_write_text

REPO = Path(__file__).resolve().parents[3]
ADAPTER = REPO / "scripts" / "hooks" / "codex_hook_adapter.py"
_GUARD = re.compile(r"scripts/hooks/([A-Za-z0-9_][A-Za-z0-9_.-]*\.sh)")


def codex_hooks_json(codex_home: Optional[Path] = None) -> Path:
    return Path(codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "hooks.json"


def expected_entries(settings: Path, repo: Path = REPO) -> list[dict]:
    """The codex entries for the Claude PreToolUse guards; ``ValueError`` on anything unproven."""
    try:
        claude = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"{settings}: no readable hooks.PreToolUse: {exc}") from exc
    entries = []
    for hook in (h for entry in claude for h in entry.get("hooks", [])):
        match = _GUARD.search(str(hook.get("command", "")))
        if not match:
            raise ValueError(f"PreToolUse hook names no guard in scripts/hooks/: {hook!r}")
        guard = repo / "scripts" / "hooks" / match.group(1)
        digest = hashlib.sha256(guard.read_bytes()).hexdigest()  # OSError: the caller refuses
        timeout = int(hook.get("timeout", 10))
        command = shlex.join(["python3", str(repo / "scripts" / "hooks" / ADAPTER.name), "--sha256", digest,
                              "--timeout", str(timeout), str(guard)])
        entries.append({"hooks": [{"type": "command", "command": command, "timeout": timeout + 10}]})
    if not entries:
        raise ValueError(f"{settings}: no PreToolUse guard")
    return entries


def _ours(entry: object) -> bool:
    return isinstance(entry, dict) and any(ADAPTER.name in str(h.get("command", ""))
                                           for h in entry.get("hooks", []) if isinstance(h, dict))


def _read(path: Path) -> tuple[str, dict]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "", {}
    doc = json.loads(text)
    if not isinstance(doc, dict) or not isinstance(doc.get("hooks", {}), dict) \
            or not isinstance(doc.get("hooks", {}).get("PreToolUse", []), list):
        raise ValueError(f"{path}: not a hooks object, refusing to overwrite it")
    return text, doc


def install(settings: Path, hooks_json: Path, repo: Path = REPO) -> bool:
    """Merge the entries in; ``True`` when the file changed, ``False`` on a no-op."""
    entries = expected_entries(settings, repo)
    hooks_json.parent.mkdir(parents=True, exist_ok=True)
    with open(hooks_json.with_name(hooks_json.name + ".lock"), "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old, doc = _read(hooks_json)
        hooks = doc.setdefault("hooks", {})
        hooks["PreToolUse"] = [e for e in hooks.get("PreToolUse", []) if not _ours(e)] + entries
        new = json.dumps(doc, indent=2) + "\n"
        if new != old:
            atomic_write_text(hooks_json, new)
        return new != old


def check(settings: Path, hooks_json: Path, repo: Path = REPO) -> Optional[str]:
    """``None`` when every guard has its current codex entry and nothing else calls the adapter."""
    try:
        entries = expected_entries(settings, repo)
        present = [e for e in _read(hooks_json)[1].get("hooks", {}).get("PreToolUse", []) if _ours(e)]
    except (OSError, ValueError) as exc:
        return str(exc)
    return None if present == entries else f"{hooks_json}: adapter entries differ from the {len(entries)} current"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Codex registration of the Claude guards (HB-5b).")
    parser.add_argument("action", choices=["install", "check"])
    parser.add_argument("--codex-home", type=Path)
    parser.add_argument("--settings", type=Path, default=REPO / ".claude" / "settings.json")
    args = parser.parse_args(argv)
    target = codex_hooks_json(args.codex_home)
    try:
        problem = check(args.settings, target) if args.action == "check" else None
        if args.action == "install":
            install(args.settings, target)
    except (OSError, ValueError) as exc:
        problem = f"install refused: {exc}"
    print(problem or f"{args.action} ok: {target} (codex runs new hooks after a review in /hooks)",
          file=sys.stderr if problem else sys.stdout)
    return 1 if problem else 0


if __name__ == "__main__":
    sys.exit(main())
