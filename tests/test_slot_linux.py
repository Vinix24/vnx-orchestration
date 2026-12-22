"""LX-4: host paths, the Linux memory sample and the Linux store rights, on any platform."""
import importlib
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import slot_cli
from process_tree_load import parse_meminfo
from slot import host_paths, slot_memory, slot_store
from slot.slot_store import SlotError, SlotStore

SWAP_LINES = "MemTotal: 8000000 kB\nSwapTotal:       2097148 kB\nSwapFree:        1048572 kB\n"
ZSWAP = SWAP_LINES + "Zswap:              2048 kB\nZswapped:           9999 kB\n"


def test_paths_per_platform():
    assert host_paths.default_paths("darwin") == (
        Path("/Users/Shared/vnx-slots"), Path("/Users/Shared/vnx-slots-policy/host.json"))
    assert host_paths.default_paths("linux") == (
        Path("/var/lib/vnx-slots"), Path("/etc/vnx/slots-policy/host.json"))


def test_unknown_platform_raises_on_use_not_on_import(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "sunos5")
    importlib.reload(host_paths)
    importlib.reload(importlib.import_module("process_tree_load"))
    with pytest.raises(host_paths.UnsupportedPlatform, match="sunos5"):
        host_paths.default_paths()
    monkeypatch.setattr(slot_store, "UnsupportedPlatform", host_paths.UnsupportedPlatform)
    monkeypatch.setattr(slot_store, "default_paths", host_paths.default_paths)
    with pytest.raises(SlotError, match="sunos5"):
        SlotStore()
    assert slot_cli.main(["status"]) == 78
    assert "sunos5" in capsys.readouterr().err


def test_meminfo_with_and_without_zswap():
    used = (2097148 - 1048572) * 1024
    assert parse_meminfo(ZSWAP) == (used, 2048 * 1024)
    assert parse_meminfo(SWAP_LINES) == (used, 0)


@pytest.mark.parametrize("text", [
    "", "SwapTotal: 2097148 kB\n", "SwapFree: 1 kB\n",
    SWAP_LINES.replace("1048572", "abc"), SWAP_LINES.replace("1048572 kB", "1048572"),
    SWAP_LINES + "Zswap: n/a kB\n", SWAP_LINES.replace("1048572", "3000000")])
def test_meminfo_unreadable_is_none(text):
    assert parse_meminfo(text) is None


def test_linux_sample_reads_meminfo():
    seen = []
    taken = slot_memory.take_sample(lambda a: seen.append(a) or ZSWAP, now=100, platform="linux")
    assert seen == [["cat", "/proc/meminfo"]]
    assert taken == {"measured_at": 100, "swap_used_mb": round((2097148 - 1048572) / 1024, 3),
                     "compressor_gb": round(2048 / 1024 ** 2, 3), "status": "ok"}


def _boom(argv):
    raise OSError("unreadable")


@pytest.mark.parametrize("run,platform", [
    (_boom, "linux"), (lambda a: None, "linux"), (lambda a: "", "linux"), (lambda a: ZSWAP, "sunos5")])
def test_sample_without_a_measurement_is_unavailable(run, platform):
    assert slot_memory.take_sample(run, now=100, platform=platform) == {
        "measured_at": 100, "swap_used_mb": None, "compressor_gb": None, "status": "unavailable"}


@pytest.mark.parametrize("argv", [["doctor"], ["status"], ["mode", "show"], ["mode", "set", "off", "--project-id", "p"]])
def test_missing_store_on_linux_is_one_line_with_the_path(tmp_path, monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, "platform", "linux")
    store = SlotStore(tmp_path / "absent", tmp_path / "policy" / "host.json")
    assert slot_cli.main(argv, store=store) == 78
    out = capsys.readouterr()
    lines = (out.out + out.err).strip().splitlines()
    assert len(lines) == 1 and f"{tmp_path / 'absent'} does not exist; the operator creates it" in lines[0]


def test_missing_store_on_macos_keeps_the_rights_reasons(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    code, reasons = SlotStore(tmp_path / "absent", tmp_path / "host.json").doctor()
    assert code == 78 and reasons[0].startswith("store_invalid: rights unreadable")


def _posix(mode=0o2770, acl=""):
    return {"uid": 1, "group": "vnxslot", "mode": mode, "acl": acl, "acl_kind": "posix"}


@pytest.mark.parametrize("rights,ok", [
    (_posix(), True), (_posix(mode=0o770), False), (_posix(mode=0o2750), False), (_posix(mode=0o2771), False),
    (_posix(mode=None), False), (_posix(acl="system.posix_acl_access"), False), (_posix(acl=None), False),
    ({**_posix(), "acl_kind": "other"}, False), ({**_posix(), "acl_kind": None}, False)])
def test_linux_store_rights(tmp_path, rights, ok):
    store = SlotStore(tmp_path, tmp_path / "host.json", stat_fn=lambda p: rights)
    assert (store.check_store() == []) is ok


def test_stat_path_on_linux_reads_acl_xattrs(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    names = ["user.note", "system.posix_acl_default"]
    monkeypatch.setattr(os, "listxattr", lambda p: names, raising=False)
    got = slot_store.stat_path(tmp_path)
    assert (got["acl"], got["acl_kind"]) == ("system.posix_acl_default", "posix")

    def unreadable(p):
        raise OSError("xattrs not supported")

    monkeypatch.setattr(os, "listxattr", unreadable, raising=False)
    reasons = SlotStore(tmp_path, tmp_path / "host.json").check_store()
    assert len(reasons) == 1 and reasons[0].startswith("store_invalid: rights unreadable")


@pytest.mark.parametrize("start,calls", [(0o660, 0), (0o600, 1)])
def test_lock_is_chmodded_only_when_its_mode_is_wrong(tmp_path, monkeypatch, start, calls):
    """A second user does not own the lock, so an unneeded fchmod raises EPERM on Linux."""
    lock = tmp_path / "ledger.lock"
    lock.touch()
    lock.chmod(start)
    seen = []
    real = os.fchmod
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: seen.append(mode) or real(fd, mode))
    fd = os.open(lock, os.O_RDWR)
    try:
        slot_store._share_mode(fd)
    finally:
        os.close(fd)
    assert len(seen) == calls and stat.S_IMODE(lock.stat().st_mode) == 0o660
