"""The central mirror never writes an unchained line into a sealed ledger (ADR-119 decision 12, V-3)."""
import json
import multiprocessing as mp
import sys
from pathlib import Path

import pytest

import append_receipt_internals.payload as payload
import dispatch_register
import dual_writer
import ndjson_hash_chain as chain
from governance_receipts import emit_governance_receipt

VALID = (True, [], "verified-segmented")


@pytest.fixture
def stores(tmp_path, monkeypatch):
    """``(local, central)``: the ledger of a worktree-like store and the central one of its project."""
    monkeypatch.delenv("VNX_HASH_CHAIN_REQUIRED", raising=False)
    central, local = (tmp_path / name / "state" / "t0_receipts.ndjson" for name in ("central", "worktree"))
    central.parent.mkdir(parents=True)
    local.parent.mkdir(parents=True)
    central.write_bytes(b'{"a":1}\n')
    monkeypatch.setenv("VNX_STATE_DIR", str(central.parent))
    return local, central


def _emit(ledger: Path, name: str, project_id: str = "vnx-dev", **kwargs) -> None:
    assert emit_governance_receipt(
        "cost_ledger_renumbered", receipt_kind="state_mutation", status="success", source="test", record_id=name,
        section=name, receipts_file=str(ledger), project_id=project_id, run_id=f"{project_id}:dispatch:r:2",
        renumbered_from=f"{project_id}:dispatch:r:1", **kwargs)["append_status"] == "appended"


def _sections(ledger: Path) -> list:
    return [line["section"] for line in map(json.loads, ledger.read_bytes().splitlines()) if "section" in line]


def _queued(local: Path) -> list:
    queue = local.parent / "pending_mirrors.ndjson"
    return [json.loads(line)["receipt"]["section"] for line in queue.read_bytes().splitlines()] if queue.exists() else []


def _last(ledger: Path) -> dict:
    return json.loads(ledger.read_bytes().splitlines()[-1])


def test_a_mirror_into_a_sealed_ledger_links_and_a_normal_append_follows(stores):
    local, central = stores
    marker_hash = chain.append_epoch_marker(central, 1)
    _emit(local, "mirrored")
    assert chain.verify_chain(central) == VALID
    assert _last(central)["prev_hash"] == marker_hash
    _emit(central, "direct")
    assert _sections(central) == ["mirrored", "direct"] and chain.verify_chain(central) == VALID


def test_a_torn_tail_on_a_sealed_ledger_does_not_swallow_the_line(stores):
    local, central = stores
    marker_hash = chain.append_epoch_marker(central, 1)
    central.write_bytes(central.read_bytes() + b'{"torn": "fr')
    _emit(local, "mirrored")
    assert (_last(central)["section"], _last(central)["prev_hash"]) == ("mirrored", marker_hash)


def test_an_unsealed_ledger_gets_the_same_bytes_without_a_foreign_link(stores):
    record = {"b": 2, "prev_hash": "f" * 64, "a": "\u00e9"}
    dual_writer.append_record_locked(stores[1], record, lock_filename="append_receipt.lock")
    assert stores[1].read_bytes() == b'{"a":1}\n{"b":2,"a":"\\u00e9"}\n'
    assert record["prev_hash"] == "f" * 64 and chain.read_ledger_tail(stores[1])[0] == "unchained"


def test_the_variable_counts_for_the_central_project_and_never_for_the_register(stores, monkeypatch):
    local, central = stores
    on_for = local.parent
    monkeypatch.setattr(chain, "chain_receipts_variable_on", lambda state_dir=None: state_dir == on_for)
    _emit(local, "other-project")
    assert "prev_hash" in _last(local) and "prev_hash" not in _last(central)
    on_for, tail_hash = central.parent, chain.compute_entry_hash(_last(central))
    _emit(local, "own-project")
    assert _last(central)["prev_hash"] == tail_hash
    monkeypatch.setattr(dispatch_register, "_resolve_central_data_dir", lambda _pid: central.parent.parent)
    dispatch_register._mirror_event_to_central({"event": "e"}, local.parent / "dispatch_register.ndjson", "vnx-dev")
    assert (central.parent / "dispatch_register.ndjson").read_bytes() == b'{"event":"e"}\n'


@pytest.mark.parametrize("state, tail", [("ambiguous", b"x" * 65537), ("sealed", b'{"stray":1}'), ("unreadable", None)],
                         ids=["ambiguous", "sealed", "unreadable"])
def test_a_ledger_that_refuses_leaves_the_line_queued_and_named(stores, capsys, state, tail):
    local, central = stores
    chain.append_epoch_marker(central, 1)
    before = central.read_bytes() + (tail or b"") + b"\n"
    central.write_bytes(before)
    if tail is None:  # a folder in its place: unreadable for root too
        central.unlink()
        central.mkdir()
    _emit(local, "refused")
    assert list(central.iterdir()) == [] if tail is None else central.read_bytes() == before
    assert _sections(local) == _queued(local) == ["refused"]
    warnings = [json.loads(line) for line in capsys.readouterr().err.splitlines() if "mirror_pending" in line]
    assert [warning["refused"] for warning in warnings] == [{str(central): state}]


def test_one_look_per_drain_and_the_repaired_ledger_gets_the_lines_in_order(stores, monkeypatch):
    local, central = stores
    data, looks, look = central.parent.parent, [], chain.carries_epoch_marker
    monkeypatch.setattr(payload, "resolve_central_data_dir", lambda pid: data / "other" if pid == "other" else data)
    monkeypatch.setattr(chain, "carries_epoch_marker", lambda path: looks.append(path) or look(path))
    chain.append_epoch_marker(central, 1)
    sealed = central.read_bytes()
    central.write_bytes(sealed + b'{"stray":1}\n')
    for name, project_id in (("one", "vnx-dev"), ("two", "vnx-dev"), ("elsewhere", "other")):
        _emit(local, name, project_id, lock_timeout=30)  # a bounded append only queues
    _emit(local, "three")
    assert looks == [central] and _queued(local) == ["one", "two", "three"]
    assert _sections(data / "other" / "state" / "t0_receipts.ndjson") == ["elsewhere"]
    central.write_bytes(sealed)
    _emit(local, "four")
    assert _sections(central) == ["one", "two", "three", "four"] and _queued(local) == []
    assert chain.verify_chain(central) == VALID


def test_only_a_real_marker_counts_wherever_the_blocks_fall(stores, monkeypatch):
    local, central = stores
    quoted = b'{"text":"{\\"type\\":\\"chain_epoch_start\\"}","in":{"type":"chain_epoch_start"}}\n'
    central.write_bytes(quoted)
    _emit(local, "mirrored")
    assert _sections(central) == ["mirrored"]
    sealed = quoted + b'{"type": "chain_epoch_start", "epoch": 1}\n{"stray":1}\n'
    for block in range(1, len(sealed) + 1):
        monkeypatch.setattr(chain, "MARKER_SCAN_BLOCK", block)
        for content, expected in ((quoted * 2, False), (sealed, True)):
            central.write_bytes(content)
            assert chain.carries_epoch_marker(central) is expected, block


def test_a_failed_import_of_the_writer_queues_the_line(stores, monkeypatch):
    monkeypatch.setitem(sys.modules, "dual_writer", None)
    _emit(stores[0], "queued")
    assert stores[1].read_bytes() == b'{"a":1}\n' and _queued(stores[0]) == ["queued"]


@pytest.mark.parametrize("project_id", ["unknown", "UNKNOWN"])
def test_an_unknown_project_is_no_target_and_leaves_the_queue(stores, monkeypatch, tmp_path, project_id):
    monkeypatch.setattr(payload, "resolve_central_data_dir", lambda pid: tmp_path / "stores" / pid)
    receipt = {"project_id": project_id, "section": "x"}
    queue = stores[0].parent / "pending_mirrors.ndjson"
    payload._write_pending_mirrors(queue, [{"idempotency_key": "k", "receipt": receipt}])
    assert payload._drain_pending_mirrors_and_mirror_current(receipt, stores[0], "current") == 0
    assert not queue.exists() and not (tmp_path / "stores").exists()
    assert dual_writer.resolve_central_ndjson_path(project_id, "t0_receipts.ndjson") is None


def _mirror_ten(barrier, ledger: Path) -> None:
    barrier.wait(timeout=60)
    for number in range(10):
        _emit(ledger, f"{ledger.parent.name}{number}")


def test_two_processes_that_mirror_at_the_same_time_do_not_fork(stores, tmp_path):
    chain.append_epoch_marker(stores[1], 1)
    context = mp.get_context("spawn")
    barrier = context.Barrier(2)
    children = [context.Process(target=_mirror_ten, args=(barrier, tmp_path / name / "r.ndjson")) for name in "pq"]
    for child in children:
        child.start()
    for child in children:
        child.join(timeout=120)
    assert [child.exitcode for child in children] == [0, 0]
    assert sorted(_sections(stores[1])) == [f"{name}{number}" for name in "pq" for number in range(10)]
    assert chain.verify_chain(stores[1]) == VALID
