"""The Linux credential files of the gate App (ADR-110). All keys are made here."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import claude_sandbox  # noqa: E402
import forge_check_run as fcr  # noqa: E402
import forge_credential_file as fcf  # noqa: E402

PEM = rsa.generate_private_key(65537, 2048).private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode("ascii")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Linux machine whose password database points at ``tmp_path``."""
    directory = tmp_path / ".config" / "vnx" / "gate-app"
    directory.mkdir(parents=True)
    directory.chmod(0o700)
    for name, content in (("private-key.pem", PEM), ("installation-id", "12345678\n")):
        (directory / name).write_text(content)
        (directory / name).chmod(0o600)
    monkeypatch.setattr(fcr, "_platform", lambda: "linux")
    monkeypatch.setattr(fcf.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(tmp_path)))
    monkeypatch.setattr(fcr.subprocess, "run", lambda *a, **k: pytest.fail("`security` was called"))
    return tmp_path


def _key(home: Path) -> Path:
    return home / ".config" / "vnx" / "gate-app" / "private-key.pem"


def test_linux_reads_both_values(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(home / "elsewhere"))
    assert fcr.read_private_key() == PEM.strip()
    assert fcr.read_installation_id() == "12345678"


def _link_file(key: Path) -> None:
    key.rename(key.with_name("real"))
    key.symlink_to("real")


def _link_dir(key: Path) -> None:
    key.parent.rename(key.parent.with_name("real"))
    key.parent.symlink_to("real")


def _fifo(key: Path) -> None:
    key.unlink()
    os.mkfifo(key, 0o600)


@pytest.mark.parametrize("damage,problem", [
    (lambda key: key.unlink(), "is missing"),
    (lambda key: shutil.rmtree(key.parent), "is missing"),
    (_link_file, "is a symlink"),
    (_link_dir, "is a symlink"),
    (_fifo, "is not a regular file"),
    (lambda key: key.chmod(0o640), "open to group or other"),
    (lambda key: key.chmod(0o601), "open to group or other"),
    (lambda key: key.parent.chmod(0o740), "open to group or other"),
    (lambda key: key.parent.chmod(0o702), "open to group or other"),
    (lambda key: key.write_text("  \n"), "is empty"),
    (lambda key: key.write_bytes(b"\xff" + PEM.encode()), "is not UTF-8"),
])
def test_every_unsafe_state_is_refused(home: Path, damage, problem: str) -> None:
    damage(_key(home))
    with pytest.raises(fcr.ForgeKeychainError) as caught:
        fcr.read_private_key()
    message = str(caught.value)
    assert problem in message and "gate-app" in message
    assert "Repair: " in message and "docs/operations/FORGE_GATE.md" in message
    assert not any(line in message for line in PEM.splitlines()[1:-1])


def test_a_foreign_owner_is_refused(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = os.geteuid() + 1
    monkeypatch.setattr(fcf.os, "geteuid", lambda: other)
    with pytest.raises(fcr.ForgeKeychainError, match="not owned by the effective user"):
        fcr.read_private_key()


def test_a_pem_in_the_installation_id_file_does_not_leak(home: Path) -> None:
    _key(home).with_name("installation-id").write_text(PEM)
    with pytest.raises(fcr.ForgeKeychainError, match="is not a number") as caught:
        fcr.read_installation_id()
    assert "BEGIN" not in str(caught.value) and PEM.splitlines()[1][:8] not in str(caught.value)


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_other_platforms_never_open_the_file(
    home: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    monkeypatch.setattr(fcr, "_platform", lambda: platform)
    monkeypatch.setattr(fcf, "read_credential", lambda _name: pytest.fail("the file was opened"))

    def no_keychain_item(*_args, **_kwargs):
        return SimpleNamespace(returncode=44, stdout="", stderr="")

    monkeypatch.setattr(fcr.subprocess, "run", no_keychain_item)
    with pytest.raises(fcr.ForgeKeychainError):
        fcr.read_private_key()


def test_the_sandbox_denies_both_files(home: Path) -> None:
    denied = [Path(p) for p in claude_sandbox.deny_read_paths(home=home)]
    for target in (_key(home), _key(home).with_name("installation-id")):
        assert any(path == target or path in target.parents for path in denied)
