# docs-style-file

Appends a configured writing-style file when staging documentation or design tasks, or dispatches whose non-changelog paths are all documentation.
An empty setting disables it; an unusable configured file refuses staging, while a usable file contributes its resolved path and appended-text hash to the spec.

## Failure it prevents

A documentation dispatch would run without the project's writing rules, or run with a style file that silently failed to load, so the worker writes in the wrong register and nobody can tell which text it was given. This module appends the configured style file only to documentation work and records the resolved path and a SHA-256 of the appended text in the spec. It fails closed: a relative path, an unreadable file, a non-UTF-8 file or an empty file raises `ValueError` and no spec is staged; only an empty setting disables it. Other staging refusals in the same file are [D-22](../core/safeguards/dispatch.md#d-22), [D-24](../core/safeguards/dispatch.md#d-24), [D-25](../core/safeguards/dispatch.md#d-25) and [D-26](../core/safeguards/dispatch.md#d-26). No catalogue row yet for the style file itself.

## Entry points

- [`scripts/lib/dispatch_bridge.py::is_docs_dispatch`](../../scripts/lib/dispatch_bridge.py)
- [`scripts/lib/dispatch_bridge.py::_apply_doc_style`](../../scripts/lib/dispatch_bridge.py)

## Tests

- [tests/test_doc_style_file.py](../../tests/test_doc_style_file.py)

## Decisions

[ADR-087](../governance/decisions/ADR-087-een-configuratie-oppervlak.md)

## Flag

`VNX_DOC_STYLE_FILE`
