"""OI-3322: the publication scan refuses what the pushed range adds, not what the remote already has.

Every secret-shaped sample is built from parts at runtime, so this file holds no matching value.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import lane_publication as lp
from test_lane_publication_followups import commit_files, publish, refused
from test_lane_trusted_publication import env, git, ok_pr  # noqa: F401  (fixture)
from test_secret_patterns import FIXTURES

NAME = "API_" + "KEY"
LITERAL = "q7Rm2xKp" * 3  # 24 characters
LINE = NAME + "=" + LITERAL
PEM_HEAD, PEM_TAIL = ("-----" + word + " PRIV" + "ATE KEY-----" for word in ("BEGIN", "END"))


def on_base(env, name, content):
    """Put *content* on the base commit, as something the remote already has."""
    (env["repo"] / name).write_text(content)
    git(env["repo"], "add", name), git(env["repo"], "commit", "-qm", "already on base")
    git(env["repo"], "push", "-q", "origin", "HEAD:main")  # a base is left out only when the remote holds it
    env["base"] = git(env["repo"], "rev-parse", "HEAD")
    git(env["wt"], "reset", "-q", "--hard", env["base"])


def published(env):
    with patch("lane_publication.ensure_pr", side_effect=ok_pr):
        out = publish(env)
    assert out.ok, out


def test_a_hit_on_an_unchanged_line_does_not_refuse(env):
    on_base(env, "f.py", f"{LINE}\nx = 1\n")
    commit_files(env, {"f.py": f"{LINE}\nx = 2\n"})
    published(env)


@pytest.mark.parametrize("name", list(FIXTURES))
def test_each_sample_in_an_added_line_refuses(env, name):
    on_base(env, "f.txt", "one\ntwo\n")
    commit_files(env, {"f.txt": f"one\n{FIXTURES[name][0]}\ntwo\n"})
    assert f"f.txt: {name}" in refused(env).detail


def test_added_and_removed_inside_the_range_refuses(env):
    on_base(env, "f.txt", "one\n")
    commit_files(env, {"f.txt": f"one\n{LINE}\n"})
    commit_files(env, {"f.txt": "one\n"})
    assert refused(env).detail == "f.txt: secret_assignment"


@pytest.mark.parametrize("value", [
    "lambda p: p.name", "lambda: None", "sorted(values)", 'os.environ.get("MY_SERVICE_NAME")',
    "{name}", '{canary}\\n")', "${NAME}", '$NAME"', "<secret>",
])
def test_a_code_value_does_not_refuse(env, value):
    commit_files(env, {"f.py": f"{NAME}={value}\n"})
    published(env)


@pytest.mark.parametrize("value", [
    LITERAL, f'"{LITERAL}"', f"lambda{LITERAL}", f"{{name}}{LITERAL}", f"$NAME:{LITERAL}",
    "${NAME:-" + LITERAL + "}", '{"v": "' + LITERAL + '"}', f'str("{LITERAL}")', f"lambda: '{LITERAL}'",
])
def test_a_literal_value_still_refuses(env, value):
    commit_files(env, {"f.py": f"{NAME}={value}\n"})
    assert "f.py: secret_assignment" in refused(env).detail


def test_the_code_rule_does_not_excuse_another_pattern(env):
    commit_files(env, {"f.py": f"{NAME}=wrap({FIXTURES['github_token'][1]})\n"})
    assert refused(env).detail == "f.py: github_token"


def test_every_line_of_a_new_file_is_read(env):
    commit_files(env, {"new.py": "ok\n" * 50 + LINE})
    assert refused(env).detail == "new.py: secret_assignment"


def test_a_new_body_inside_an_existing_key_block_refuses(env):
    on_base(env, "k.txt", f"{PEM_HEAD}\nplaceholder\n{PEM_TAIL}\n")
    commit_files(env, {"k.txt": f"{PEM_HEAD}\n{LITERAL}\n{PEM_TAIL}\n"})
    assert refused(env).detail == "k.txt: pem_block"


def merge_side(env, resolution=None):
    """Merge a side branch that only the remote's base knows; the merge may add its own line."""
    on_base(env, "m.txt", "one\n")
    on_base(env, "m.txt", f"one\n{LINE}\n")
    git(env["wt"], "reset", "-q", "--hard", "HEAD~1")
    commit_files(env, {"other.txt": "work\n"})
    git(env["wt"], "merge", "-q", "--no-ff", "--no-commit", env["base"])
    if resolution:
        (env["wt"] / "m.txt").write_text(resolution)
        git(env["wt"], "add", "m.txt")
    git(env["wt"], "commit", "-qm", "merge")


def test_merging_in_what_the_base_already_has_does_not_refuse(env):
    merge_side(env)
    published(env)


def test_a_line_the_merge_itself_adds_refuses(env):
    merge_side(env, f"one\n{LINE}\nTOKEN" + f"={LITERAL}\n")
    assert refused(env).detail == "m.txt: secret_assignment"


@pytest.mark.parametrize("code,out", [(128, b""), (0, b""), (0, b"@@ garbage\n")],
                         ids=["fails", "empty", "malformed"])
def test_an_unusable_line_diff_is_a_failed_scan(env, code, out):
    on_base(env, "f.txt", "one\n")
    commit_files(env, {"f.txt": "two\n"})
    real = subprocess.run

    def broken(cmd, **kw):
        if "--unified=0" in cmd:
            return subprocess.CompletedProcess(cmd, code, out, b"")
        return real(cmd, **kw)

    with patch("lane_publication.subprocess.run", side_effect=broken), \
         patch("lane_publication.trusted_push") as push:
        result = publish(env)
    assert (result.ok, result.reason, result.detail) == (False, "secret_scan_failed", "line_diff")
    assert push.call_count == 0


def test_a_new_value_on_a_continuation_line_refuses(env):
    on_base(env, "f.sh", f'{NAME}="\nold\n"\n')
    commit_files(env, {"f.sh": f'{NAME}="\n{LITERAL}\n"\n'})
    assert refused(env).detail == "f.sh: secret_assignment"


@pytest.mark.parametrize("value", [
    f'str(\n    "{LITERAL}"\n)', f'str(  # don\'t )\n    "{LITERAL}")', f'str("""\n{LITERAL}\n""")',
    f"lambda: \\\n    '{LITERAL}'", f'$NAME"\n{LITERAL}\n"',
])
def test_a_literal_on_a_later_line_of_the_value_refuses(value):
    assert "secret_assignment" in lp._hit_names(f"{NAME}={value}\n", None)


@pytest.mark.parametrize("value,line", [
    ("str(\n", 1), ("str(]\n", 1), ('str("open\nmore\n', 2), ("str(\n" + "a,\n" * 60 + ")\n", 50),
    ("str(" + "a, " * 2000 + ")\n", 0),
], ids=["open_call", "mismatched", "open_string", "too_many_lines", "too_long"])
def test_a_value_without_a_found_end_counts(value, line):
    text = f"{NAME}={value}"
    assert "secret_assignment" in lp._hit_names(text, None)
    assert "secret_assignment" in lp._hit_names(text + "x\n", {line})


@pytest.mark.parametrize("text", [
    f"{NAME}=str(\n    name,\n)\n", f'x(f"{NAME}={{canary}}\\n")\ny = "{LITERAL}"\n',
    f"{NAME}=sorted(values)  # don't\ny = '{LITERAL}'\n",
], ids=["multiline_call", "inside_a_string", "comment_quote"])
def test_a_code_value_stops_at_its_own_end(text):
    assert lp._hit_names(text, None) == []


def test_a_new_continuation_of_a_long_value_refuses():
    assert lp._hit_names(f"v={LITERAL * 2}\\\n{LITERAL}\n", {1}) == ["long_value"]
