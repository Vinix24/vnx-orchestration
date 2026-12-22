# ADR-110 - The gate App credentials outside the macOS keychain

**Status:** Accepted 2026-12-22 (track `linux-gebruikerspad`, LX-3, dispatch `dlv-4c3c5b26e1ad`).
**Date:** 2026-12-22
**Cross-refs:** ADR-061 (the merge door), ADR-100 (builder sandbox), `docs/operations/FORGE_GATE.md`.

## Context

The merge door publishes its check-run with the `vnx-gate` App's private key and installation id. Both were read through the macOS `security` command only, so on Linux the door could not publish.

## Decision

1. **macOS keeps the keychain as its only source.** There is no file fallback: a second source would let a planted file replace the key.
2. **Linux reads two files:** `~/.config/vnx/gate-app/private-key.pem` and `~/.config/vnx/gate-app/installation-id`. The reader refuses a missing, symlinked, non-regular, foreign-owned, empty or non-UTF-8 file, a file with any group or other bit, and a directory that group or other can read or write. It judges the opened descriptor.
3. **No environment variable** carries the key, its path or a choice of source: a builder inherits the environment.
4. Home comes from the password database, not from `$HOME`.
5. Any other platform refuses with `ForgeKeychainError`.

## Alternatives refused

- An environment variable: inherited by every child, and a path in it is an override.
- `secret-tool` / libsecret: needs a desktop session.
- A file on macOS: a second source next to the keychain.

## Not protected against

- Any process of the same user outside the sandbox can read the files.
- `claude_sandbox` refuses to run on Linux today, so no sandboxed Linux builder exists yet. Its deny list covers these files, but it is built from `$HOME` and from the entries of `~/.config/vnx` that exist at spawn. Both points must be settled before the sandbox is opened to Linux.
