"""validate_skill.py --list prints one description line per skill (t0-context-diet CD-9)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "validate_skill.py"


def _tree(tmp_path: Path, skills: dict[str, str | None]) -> Path:
    """Skills tree in tmp_path; a None body means the skill has no SKILL.md."""
    tree = tmp_path / "proj" / ".claude" / "skills"
    lines = ["skills:"]
    for name, body in skills.items():
        (tree / name).mkdir(parents=True, exist_ok=True)
        if body is not None:
            (tree / name / "SKILL.md").write_text(body, encoding="utf-8")
        lines += [f"  {name}:", f'    name: "@{name}"', "    type: implementation"]
    (tree / "skills.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return tree


def _list(tmp_path: Path, tree: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("VNX") and k != "PROJECT_ROOT"}
    env.update(PROJECT_ROOT=str(tmp_path / "proj"), VNX_HOME=str(tmp_path / "home"),
               VNX_SKILLS_DIR=str(tree), VNX_DATA_DIR=str(tmp_path / "data"), VNX_DATA_DIR_GUARD="off")
    return subprocess.run([sys.executable, str(SCRIPT), "--list"], env=env, capture_output=True, text=True)


def _after(out: str, header: str) -> list[str]:
    lines = out.splitlines()
    return lines[lines.index(next(l for l in lines if l.startswith(header))) + 1:]


def test_single_line_description(tmp_path):
    tree = _tree(tmp_path, {"alpha": "---\nname: alpha\ndescription: Does alpha things.\n---\nbody\n"})
    result = _list(tmp_path, tree)
    assert result.returncode == 0, result.stderr
    assert _after(result.stdout, "  @alpha")[0] == "    Does alpha things."


def test_folded_multiline_description_is_one_line(tmp_path):
    body = "---\nname: beta\ndescription: >\n  First part\n  second part.\n\n  Third.\n---\nx\n"
    literal = "---\nname: gamma\ndescription: |\n  Line one\n  line two\n---\nx\n"
    result = _list(tmp_path, _tree(tmp_path, {"beta": body, "gamma": literal}))
    assert "    First part second part. Third." in result.stdout.splitlines()
    assert "    Line one line two" in result.stdout.splitlines()


def test_long_description_is_cut_to_160_with_ellipsis(tmp_path):
    tree = _tree(tmp_path, {"delta": "---\ndescription: " + "word " * 60 + "\n---\n"})
    line = _after(_list(tmp_path, tree).stdout, "  @delta")[0]
    assert line.startswith("    ") and line.endswith("…")
    assert len(line.strip()) <= 160


def test_exactly_160_characters_is_not_cut(tmp_path):
    text = "a" * 160
    tree = _tree(tmp_path, {"eps": f"---\ndescription: {text}\n---\n"})
    assert f"    {text}" in _list(tmp_path, tree).stdout.splitlines()


def test_missing_description_frontmatter_or_file_print_no_extra_line(tmp_path):
    tree = _tree(tmp_path, {
        "nodesc": "---\nname: nodesc\n---\nbody\n",
        "nofm": "just text, no frontmatter\n",
        "badyaml": "---\ndescription: [unclosed\n---\n",
        "unclosed": "---\ndescription: never closed\n",
        "nonstr": "---\ndescription: [a, b]\n---\n",
        "nofile": None,
    })
    result = _list(tmp_path, tree)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    for name in ("nodesc", "nofm", "badyaml", "unclosed", "nonstr", "nofile"):
        idx = next(i for i, l in enumerate(lines) if l.startswith(f"  @{name}"))
        assert not lines[idx + 1].startswith("    "), (name, lines[idx + 1])
    assert "[MISSING]" in result.stdout
