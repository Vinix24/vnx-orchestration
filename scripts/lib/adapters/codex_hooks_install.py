#!/usr/bin/env python3
"""Register every Claude PreToolUse guard with codex through the hook adapter (HB-5d).

``install`` builds one codex ``PreToolUse`` entry per guard in ``.claude/settings.json`` (an adapter
call pinned to the guard's sha256) and merges them into ``$CODEX_HOME/hooks.json`` (else
``~/.codex/hooks.json``) under a lock, atomically. Only the adapter's own commands are removed, one
by one inside each entry: every other command and every other field of an entry stays, and an entry
is dropped only when no command is left; a command is the adapter's only in the shape ``install`` writes
(``_is_adapter_command``). A non-object file, or an entry with such a command in a shape that cannot be
filtered per command, is refused. ``check`` exits 0 only when the entries that
call the adapter are exactly the ones ``install`` would write. Codex runs a new or changed hook only
after it is reviewed (``/hooks`` in the codex TUI).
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
_HEX64, _DECIMAL = re.compile(r"[0-9a-f]{64}"), re.compile(r"[0-9]+")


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
        command = shlex.join(_adapter_tokens(repo, digest, timeout, guard))
        entries.append({"hooks": [{"type": "command", "command": command, "timeout": timeout + 10}]})
    if not entries:
        raise ValueError(f"{settings}: no PreToolUse guard")
    return entries


def _adapter_tokens(repo: Path, digest: str, timeout: int, guard: Path) -> list[str]:
    """The one token list an adapter call has; ``expected_entries`` and ``_is_adapter_command`` both use it."""
    return ["python3", str(repo / "scripts" / "hooks" / ADAPTER.name), "--sha256", digest,
            "--timeout", str(timeout), str(guard)]


def _is_adapter_command(command: object) -> bool:
    """Exactly ``python3 <A> --sha256 <64 lowercase hex> --timeout <decimal> <G>``, seven tokens.

    ``<A>`` is an absolute ``<root>/scripts/hooks/codex_hook_adapter.py`` (any root, so a registration
    from another checkout is replaced) and ``<G>`` an absolute ``*.sh`` in that same directory. Any other
    command, or one ``shlex`` cannot parse, is someone else's.
    """
    try:
        tokens = shlex.split(command) if isinstance(command, str) else []
    except ValueError:
        return False
    if len(tokens) != 7 or not _HEX64.fullmatch(tokens[3]) or not _DECIMAL.fullmatch(tokens[5]):
        return False
    adapter, guard = Path(tokens[1]), Path(tokens[6])
    return (adapter.is_absolute() and adapter.parts[-3:] == ("scripts", "hooks", ADAPTER.name)
            and guard.parent == adapter.parent and guard.name.endswith(".sh")
            and tokens == _adapter_tokens(adapter.parents[2], tokens[3], int(tokens[5]), guard))


def _strings(value: object) -> list[str]:
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [value] if isinstance(value, str) else []


def _split(entry: object) -> tuple[object, list]:
    """``(entry without adapter commands or None when none is left, the adapter commands)``.

    An entry with an adapter command (``_is_adapter_command``) in any string that is not
    ``{"hooks": [<object>, ...]}`` is a ``ValueError``: it cannot be filtered per command, and keeping
    it whole would leave an unregistered adapter call. Without one it passes through untouched.
    """
    commands = entry.get("hooks") if isinstance(entry, dict) else None
    if not isinstance(commands, list) or not all(isinstance(h, dict) for h in commands):
        if any(_is_adapter_command(s) for s in _strings(entry)):
            raise ValueError(f"hooks.json entry holds an adapter call in an unfilterable shape: {entry!r}")
        return entry, []
    ours = [h for h in commands if _is_adapter_command(h.get("command"))]
    if not ours:
        return entry, []
    kept = [h for h in commands if h not in ours]
    return ({**entry, "hooks": kept} if kept else None), ours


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
        kept = [_split(e)[0] for e in hooks.get("PreToolUse", [])]
        hooks["PreToolUse"] = [e for e in kept if e is not None] + entries
        new = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        if new != old:
            atomic_write_text(hooks_json, new)
        return new != old


def check(settings: Path, hooks_json: Path, repo: Path = REPO) -> Optional[str]:
    """``None`` when every guard has its current codex entry and nothing else calls the adapter."""
    try:
        entries = expected_entries(settings, repo)
        present = [e for e in _read(hooks_json)[1].get("hooks", {}).get("PreToolUse", []) if _split(e)[1]]
    except (OSError, ValueError) as exc:
        return str(exc)
    missing = [e for e in entries if e not in present]
    stray = [e for e in present if e not in entries]
    if missing or stray or len(present) != len(entries):
        return (f"{hooks_json}: adapter entries differ from the {len(entries)} current "
                f"({len(missing)} missing, {len(stray)} stale or mixed, {len(present)} present)")
    return None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Codex registration of the Claude guards (HB-5d).")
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
