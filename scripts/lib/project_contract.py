"""The project contract ``.vnx/project.yml`` (ADR-131 decision 2). A file of the user: VNX writes it once and never
overwrites it, and never reads a permission or a vendor from it. A refusal names a code and a field, never a value."""
from __future__ import annotations

import os
import tempfile
from collections import namedtuple
from pathlib import Path
from typing import Mapping, Optional

import yaml

import secret_patterns
from atomic_io import atomic_write_text

FILE = ".vnx/project.yml"
SCHEMA = "vnx-project/1"
ENDS_IN = {"code": ("pull_request", "local_merge"), "business": ("document", "approval_box")}
SHOWN = ("vendors", "single_vendor", "governance_profile")
Contract = namedtuple("Contract", "schema goal done_when kind test_command ends_in shown")
_MAX_BYTES = 262_144  # far above the largest valid file: 11 texts of 500 characters
_KEYS = {  # key -> the line of comment that `vnx init` writes above it
    "schema": "The form of this file. Do not change it.",
    "goal": "What this project is for, in 1 to 500 characters.",
    "done_when": "1 to 10 lines, each a thing one can check.",
    "kind": "code (the result is a change in this repository) or business (the result is a document or an action).",
    "test_command": "How the tests run. It is text for a brief: VNX never runs it. null only with kind business.",
    "ends_in": "With code: pull_request or local_merge. With business: document or approval_box.",
    "shown": f"Optional: {', '.join(SHOWN)}. For reading only: the configuration decides.",
}
_BLANK = {"schema": SCHEMA, "goal": "", "done_when": [], "kind": "", "test_command": "", "ends_in": "", "shown": {}}


class ContractRefused(Exception):
    """``code`` is one of the O5 codes of ADR-131, ``field`` the key that is wrong or None."""
    def __init__(self, code: str, field: Optional[str] = None) -> None:
        super().__init__(f"{FILE}: {code}" + (f" ({field})" if field else ""))
        self.code, self.field = code, field


class _Loader(yaml.SafeLoader):
    """A double key is refused, and so is ``<<``, which hides one; plain YAML keeps the last one."""
    def construct_mapping(self, node, deep=False):
        seen = {"<<"}
        for key_node, _ in node.value:
            if not isinstance(key_node, yaml.ScalarNode) or key_node.value in seen:
                raise ContractRefused("contract_bad_value", _name(key_node.value))
            seen.add(key_node.value)
        return super().construct_mapping(node, deep)


def _name(key: object) -> Optional[str]:
    """A key as a refusal may name it: a key can hold a secret too, and it can be anything."""
    return key if isinstance(key, str) and key.isprintable() and not secret_patterns.find(key) else None


def _text(name: str, value: object, most: int, blank: bool, allowed: "Optional[tuple[str, ...]]" = None) -> str:
    if not isinstance(value, str):
        raise ContractRefused("contract_bad_value", name)
    if secret_patterns.find(value):
        raise ContractRefused("contract_holds_secret", name)
    if blank and value == "":
        return value
    if len(value) > most or not value.strip() or (allowed is not None and value not in allowed):
        raise ContractRefused("contract_bad_value", name)
    return value


def _checked(values: object, *, blank: bool = False) -> Contract:
    """The contract, or a refusal. With ``blank`` an empty value passes: `vnx init` writes a file without answers."""
    if not isinstance(values, Mapping):
        raise ContractRefused("contract_unreadable")
    for key in [*values, *_BLANK]:
        if key not in _BLANK or (key not in values and key != "shown"):
            raise ContractRefused("contract_key_missing" if key in _BLANK else "contract_unknown_key", _name(key))
    schema = _text("schema", values["schema"], 500, False, (SCHEMA,))
    goal = _text("goal", values["goal"], 500, blank)
    lines = values["done_when"]
    if not isinstance(lines, (list, tuple)) or len(lines) > 10 or not (lines or blank):
        raise ContractRefused("contract_bad_value", "done_when")
    done_when = [_text("done_when", line, 300, False) for line in lines]
    kind = _text("kind", values["kind"], 500, blank, tuple(ENDS_IN))
    test_command = values["test_command"]
    if test_command is not None or kind != "business":
        test_command = _text("test_command", test_command, 500, blank)
    ends_in = _text("ends_in", values["ends_in"], 500, blank, ENDS_IN.get(kind, ()))
    shown = values.get("shown", {})
    if not isinstance(shown, Mapping):
        raise ContractRefused("contract_bad_value", "shown")
    for key in set(shown) - set(SHOWN):
        raise ContractRefused("contract_unknown_key", f"shown.{_name(key)}" if _name(key) else "shown")
    shown = {key: _text(f"shown.{key}", value, 500, False) for key, value in shown.items()}
    return Contract(schema, goal, done_when, kind, test_command, ends_in, shown)


def _inside(project_dir: Path) -> Path:
    real = Path(os.path.realpath(Path(project_dir) / FILE))  # never raises; a loop is found when the file is opened
    if not real.is_relative_to(os.path.realpath(project_dir)):
        raise ContractRefused("contract_unreadable")
    return real


def read(project_dir) -> Contract:
    """The finished contract. Absent, unreadable and wrong are three different codes."""
    real = _inside(project_dir)
    try:
        os.lstat(Path(project_dir) / FILE)
        good = real.is_file() and real.stat().st_size <= _MAX_BYTES  # no folder, no pipe, no link to nothing
        values = yaml.load(real.read_text(encoding="utf-8"), Loader=_Loader) if good else None  # a SafeLoader
    except FileNotFoundError:  # and no other error: a folder that cannot be opened is not an absent file
        raise ContractRefused("contract_missing") from None
    except (OSError, ValueError, yaml.YAMLError, RecursionError):
        raise ContractRefused("contract_unreadable") from None  # the text of the parser quotes the file
    return _checked(values)


def _rendered(values: Mapping[str, object], *, blank: bool) -> str:
    contract, text = _checked({**_BLANK, **values}, blank=blank), "# The contract of this project (ADR-131). Put no secret in it.\n"
    for key, comment in _KEYS.items():
        value = getattr(contract, key)
        line = yaml.safe_dump({key: value}, allow_unicode=True, width=10**6) if key != "shown" or value else ""
        text += f"\n# {comment}\n{line}"
    return text


def is_empty(project_dir) -> bool:
    """True when the file is absent or has exactly the bytes that ``write_new`` writes without answers. A file that
    cannot be read is not empty: nobody may fill it, and ``read`` says what is wrong with it."""
    try:
        real, blank = _inside(project_dir), _rendered({}, blank=True).encode()
        return not os.path.lexists(Path(project_dir) / FILE) or (
            real.is_file() and real.read_bytes() == blank)
    except (OSError, ContractRefused):
        return False


def fill(project_dir, values: Mapping[str, object]) -> bool:
    """Put finished answers in a file that ``is_empty``; False, and nothing changes, when it is not."""
    if not is_empty(project_dir):
        return False
    text, real = _rendered(values, blank=False), _inside(project_dir)
    if not real.exists():
        return write_new(project_dir, values)
    atomic_write_text(real, text)
    return True


def write_new(project_dir, values: Mapping[str, object]) -> bool:
    """Write the file when it is absent; False when it exists. A key that is left out is written empty."""
    text = _rendered(values, blank=True)
    _inside(project_dir)
    path = Path(project_dir).resolve() / FILE
    if os.path.lexists(path):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=".project.yml.") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
        os.chmod(handle.name, 0o644)  # a file of the repository, not a private one
        try:
            os.link(handle.name, path)  # the whole file or nothing: of two writers one wins
        except FileExistsError:
            return False
    return True
