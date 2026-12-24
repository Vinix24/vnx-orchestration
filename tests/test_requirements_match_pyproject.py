"""requirements.txt lists exactly the runtime dependencies of pyproject.toml."""

import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]


def _specifiers(lines):
    found = {}
    for line in lines:
        text = line.split("#", 1)[0].strip()
        if not text:
            continue
        req = Requirement(text)
        name = canonicalize_name(req.name)
        assert name not in found, f"{name} is listed twice"
        found[name] = str(req.specifier)
    return found


def test_requirements_match_pyproject():
    with (ROOT / "pyproject.toml").open("rb") as handle:
        declared = _specifiers(tomllib.load(handle)["project"]["dependencies"])
    listed = _specifiers((ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines())
    assert declared, "pyproject.toml declares no runtime dependencies"

    differences = [
        f"{name}: pyproject.toml {declared.get(name, 'absent')!r}, "
        f"requirements.txt {listed.get(name, 'absent')!r}"
        for name in sorted(declared.keys() | listed.keys())
        if declared.get(name) != listed.get(name)
    ]
    assert not differences, "requirements.txt differs from pyproject.toml:\n" + "\n".join(differences)
