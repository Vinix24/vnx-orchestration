"""HB-2: codex operator rules generated from the Claude source."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

from adapters import codex_instructions as ci

CLI = ROOT / "scripts" / "codex_instructions_sync.py"
# Built at run time so no secret-looking literal sits in the repository.
SECRET_VALUE = "sk-" + "a1B2" * 8


@pytest.fixture
def env(tmp_path, monkeypatch):
    source, home = tmp_path / "claude", tmp_path / "codex"
    (source / "rules").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(source))
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("VNX_GLOBAL_CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.delenv(f"VNX_OVERRIDE_{ci.ALLOW_KEY[4:]}", raising=False)
    monkeypatch.setenv(ci.ALLOW_KEY, "rules/*.md")
    (source / "CLAUDE.md").write_text("ROOT-PROSE\n@rules/a.md\n@private.md\n")
    (source / "rules" / "a.md").write_text("ALLOWED-RULE\n")
    (source / "private.md").write_text("PRIVATE-CONTENT\n")
    return source, home / "AGENTS.md", monkeypatch


def run(command):
    return subprocess.run(
        [sys.executable, str(CLI), command], capture_output=True, text=True, env=dict(os.environ))


def test_allowed_import_is_inlined_and_other_becomes_pointer(env):
    source, target, _ = env
    assert run("generate").returncode == 0
    text = target.read_text()
    digest = ci.hashlib.sha256((source / "rules" / "a.md").read_bytes()).hexdigest()
    assert "ALLOWED-RULE" in text
    assert f"source rules/a.md sha256 {digest} canary vnx-canary-{digest[:12]}" in text
    assert "(not shared with codex: private.md)" in text
    assert "PRIVATE-CONTENT" not in text and "ROOT-PROSE" not in text


def test_root_prose_is_shared_only_when_listed(env):
    _, target, monkeypatch = env
    monkeypatch.setenv(ci.ALLOW_KEY, "CLAUDE.md,rules/*.md")
    ci.generate()
    assert "ROOT-PROSE" in target.read_text()


def test_empty_allow_list_refuses_and_writes_nothing_private(env):
    _, target, monkeypatch = env
    ci.generate()
    monkeypatch.setenv(ci.ALLOW_KEY, "")
    result = run("generate")
    assert result.returncode == 3 and "refused: no allow-list" in result.stderr
    text = target.read_text()
    assert "Nothing is shared with codex" in text
    assert not any(s in text for s in ("ALLOWED-RULE", "PRIVATE", "private.md", "ROOT-PROSE"))
    assert ci.check()[0] == "refused"


def test_unreadable_global_config_is_unverified_and_writes_nothing(env):
    _, target, _ = env
    Path(os.environ["VNX_GLOBAL_CONFIG_FILE"]).write_text("{broken")
    assert run("generate").returncode == 4
    assert not target.exists()


@pytest.mark.parametrize("name", ["CLAUDE.md", "rules/a.md"])
def test_secret_refuses_write_and_is_never_printed(env, name):
    source, target, monkeypatch = env
    monkeypatch.setenv(ci.ALLOW_KEY, "CLAUDE.md,rules/*.md")
    ci.generate()
    before = target.read_bytes()
    (source / name).write_text(f"use {SECRET_VALUE}\n@rules/a.md\n" if name == "CLAUDE.md"
                               else f"use {SECRET_VALUE}\n")
    for command in ("generate", "check"):
        result = run(command)
        assert result.returncode == 3
        assert "sk_key" in result.stderr and name in result.stderr
        assert SECRET_VALUE not in result.stdout + result.stderr
    assert target.read_bytes() == before


def test_long_pointer_path_is_not_taken_for_a_secret(env):
    source, target, _ = env
    long_rel = "a-rather-long-directory-name/and-another-long-one/notes.md"
    (source / "CLAUDE.md").write_text(f"@{long_rel}\n")
    ci.generate()
    assert f"(not shared with codex: {long_rel})" in target.read_text()


def test_cycle_terminates(env):
    source, target, _ = env
    (source / "rules" / "a.md").write_text("A-RULE\n@b.md\n")
    (source / "rules" / "b.md").write_text("B-RULE\n@a.md\n")
    ci.generate()
    text = target.read_text()
    assert text.count("A-RULE") == 1 and text.count("B-RULE") == 1
    assert "(already included above rules/a.md)" in text


def test_code_spans_and_fences_are_not_imports(env):
    source, target, monkeypatch = env
    monkeypatch.setenv(ci.ALLOW_KEY, "CLAUDE.md,rules/*.md")
    (source / "CLAUDE.md").write_text("`@rules/a.md`\n```\n@rules/a.md\n```\n")
    ci.generate()
    assert "ALLOWED-RULE" not in target.read_text()


@pytest.mark.parametrize("escape", ["absolute", "dotdot", "symlink"])
def test_paths_outside_the_list_are_never_read(env, escape):
    source, target, _ = env
    outside = source.parent / "outside.md"
    outside.write_text("OUTSIDE-CONTENT\n")
    if escape == "symlink":
        (source / "rules" / "link.md").symlink_to(outside)
        line = "@rules/link.md"
    else:
        line = f"@{outside}" if escape == "absolute" else "@rules/../../outside.md"
    (source / "CLAUDE.md").write_text(line + "\n")
    result = run("generate")
    assert result.returncode == (3 if escape == "symlink" else 0)
    assert not target.exists() or "OUTSIDE-CONTENT" not in target.read_text()


def test_check_states_and_exit_codes(env):
    source, target, monkeypatch = env
    expect = lambda state, code: (lambda r: (r.stdout.strip(), r.returncode) == (state, code))(run("check"))
    assert expect("missing", 2)
    target.parent.mkdir()
    target.write_text("hand written\n")
    assert expect("missing", 2)
    ci.generate()
    assert expect("current", 0)
    (source / "rules" / "a.md").write_text("CHANGED\n")
    assert expect("stale", 1)
    ci.generate()
    other = source.parent / "other"
    source.rename(other)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    assert expect("stale", 1)
    (other / "rules" / "a.md").unlink()
    assert expect("unverified", 4)
    (other / "rules" / "a.md").write_bytes(b"\xff\xfe")
    assert expect("unverified", 4)
    (other / "CLAUDE.md").unlink()
    assert expect("unverified", 4)


def test_text_outside_markers_survives_byte_for_byte(env):
    source, target, _ = env
    target.parent.mkdir()
    head, tail = b"mine\r\n\xc3\xa9\n", b"\nafter without newline"
    target.write_bytes(head + f"{ci.BEGIN}\nold\n{ci.END}".encode() + tail)
    ci.generate()
    data = target.read_bytes()
    assert data.startswith(head + ci.BEGIN.encode()) and data.endswith(ci.END.encode() + tail)
    assert b"\nold\n" not in data


@pytest.mark.parametrize("broken", [f"{ci.BEGIN}\n", f"{ci.END}\n{ci.BEGIN}\n",
                                    f"{ci.BEGIN}\n{ci.END}\n{ci.BEGIN}\n{ci.END}\n"])
def test_broken_markers_are_refused_and_left_alone(env, broken):
    _, target, _ = env
    target.parent.mkdir()
    target.write_text(broken)
    assert run("generate").returncode == 3
    assert target.read_text() == broken
    assert ci.check()[0] == "refused"


@pytest.mark.parametrize("linked", [False, True])
def test_target_in_git_work_tree_is_refused(env, linked):
    source, target, monkeypatch = env
    repo = source.parent / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    if linked:
        target.parent.mkdir()
        target.symlink_to(repo / "AGENTS.md")
    else:
        monkeypatch.setenv("CODEX_HOME", str(repo / "home"))
    result = run("generate")
    assert result.returncode == 3 and "git work tree" in result.stderr
    assert not (repo / "AGENTS.md").exists() and not (repo / "home").exists()
    assert ci.check()[0] == "refused"


def test_crash_between_temp_write_and_rename_keeps_old_file(env):
    source, target, monkeypatch = env
    ci.generate()
    before = target.read_bytes()
    (source / "rules" / "a.md").write_text("NEW\n")

    def crash(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(KeyboardInterrupt):
        ci.generate()
    assert target.read_bytes() == before
    assert sorted(p.name for p in target.parent.iterdir()) == [".AGENTS.md.lock", "AGENTS.md"]
