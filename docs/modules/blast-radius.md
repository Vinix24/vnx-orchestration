# blast-radius

Compares a proposed fire's paths with live work and open PR scopes. Incomplete scope or unavailable evidence remains unknown; the door holds one lock across the check and dispatch claim so concurrent fires see earlier claims.
Background: [subsystem register](../core/SUBSYSTEMS.md).

## Failure it prevents

Without it, two live builds edit the same files and the later PR hits conflicts, or an unreadable scope is taken as "no overlap". `judge` compares the candidate's paths with live work and open PR scopes; an incomplete scope or unavailable evidence is `unknown`, never `clear`, and `section` holds one lock across the check and the dispatch claim so concurrent fires see each other. It fails closed only in `refuse` mode and stays open in the default `warn` mode. Rows: [D-38](../core/safeguards/dispatch.md#d-38), [D-39](../core/safeguards/dispatch.md#d-39).

## Entry points
[`scripts/lib/blast_radius_gate.py::judge`](../../scripts/lib/blast_radius_gate.py), [`scripts/lib/blast_radius_gate.py::section`](../../scripts/lib/blast_radius_gate.py).

## Tests
[tests/test_blast_radius_gate.py](../../tests/test_blast_radius_gate.py), [tests/test_blast_radius_section.py](../../tests/test_blast_radius_section.py).

## Decisions
[ADR-096](../governance/decisions/ADR-096-dependency-per-deliverable-and-blast-radius.md).

## Flag
`VNX_BLAST_RADIUS_MODE`
