"""The scratch-volume rollout runbook (SV-5) is held to the code it tells an operator to run."""
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import worktree_location  # noqa: E402
from config_registry import CONFIG_REGISTRY  # noqa: E402

RUNBOOK = REPO / "docs" / "operations" / "SCRATCH_VOLUME.md"
KEYS = {worktree_location.WORKTREE_ROOT_KEY, worktree_location.DISPATCH_TMP_ROOT_KEY}
_WRITE_RE = re.compile(r"^vnx config (set|unset) +(\S+)(.*)$", re.MULTILINE)
_REASON_RE = re.compile(r"`((?:worktree|git_common)_[a-z_]+)`")


def _text() -> str:
    assert RUNBOOK.is_file(), f"runbook missing: {RUNBOOK.relative_to(REPO)}"
    return RUNBOOK.read_text(encoding="utf-8")


def _writes(verb: str) -> list:
    return [(key, rest) for found, key, rest in _WRITE_RE.findall(_text()) if found == verb]


def test_every_config_write_names_a_registered_key_and_a_reason():
    writes = _writes("set") + _writes("unset")
    assert writes
    for key, rest in writes:
        assert key in CONFIG_REGISTRY, f"{key} is not a registered key"
        assert "--reason" in rest, f"the CLI refuses a write of {key} without --reason"


def test_both_keys_are_switched_and_rolled_back():
    assert {key for key, _ in _writes("set")} == KEYS
    assert {key for key, _ in _writes("unset")} == KEYS


def test_the_set_values_have_the_form_the_resolver_expands():
    for key, rest in _writes("set"):
        value = re.match(r" +'([^']+)'", rest)
        assert value, f"{key}: the value must be single-quoted so the shell keeps {{project}}"
        root, parent, has_project_dir = worktree_location._expand(key, value.group(1), "demo")
        assert has_project_dir and root == parent / "demo" and parent.is_absolute()


def test_every_named_reason_code_exists_and_both_refusals_are_named():
    named = set(_REASON_RE.findall(_text()))
    source = Path(worktree_location.__file__).read_text(encoding="utf-8")
    for code in named:
        assert f'"{code}"' in source, f"{code} is not a reason code of worktree_location.py"
    assert {"worktree_root_parent_missing", "worktree_root_unreadable"} <= named


def test_the_operations_index_links_the_runbook():
    index = (REPO / "docs" / "operations" / "README.md").read_text(encoding="utf-8")
    assert RUNBOOK.name in index
