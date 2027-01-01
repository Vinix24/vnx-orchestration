"""S9a6: a keyword argument or f-string field whose name holds key/token is code, not a secret.

Every secret-shaped sample is built from parts at runtime, so this file holds no matching value.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import lane_publication as lp
from test_lane_publication_followups import commit_files
from test_lane_trusted_publication import DID, env, git  # noqa: F401  (fixture)

KEY, TOKEN, PASS = "API_" + "KEY", "to" + "ken", "PASS" + "WORD"


def kw(name, value):
    return f"{name}={value}"


DUMPS, SHAPED = "json.dumps(x, ", '"' + "a1" * 10 + '"'
USAGE = TOKEN + "_usage"
PLAIN = [DUMPS + kw("sort_keys", "True") + ").encode()\n", "f(" + kw(USAGE, "{}") + ")\n"]
PLAIN += [DUMPS + kw("sort_keys", v) + ").encode()\n" for v in ("[]", "()", '""', "None", "-1", "1.5")]
PLAIN += [
    "f(" + kw(USAGE, "{}") + ").encode().hex()\n",
    "f(" + kw(USAGE, "{}") + ")[0]\n",
    "f(\n    a,\n    " + kw(USAGE, "{}") + "\n).encode()\n",
    'f("é€", ' + kw(USAGE, "{}") + ").encode()\n",
]

NO_HIT = [
    *PLAIN,
    "json.dump(claim, fh, indent=2, " + kw("sort_keys", "True") + ")\n",
    "x = f(" + kw("max_tokens", "4096") + ")\n",
    "s = f\"" + kw("tokens", "{s['tokens']}") + " " + kw("duration", "1") + "\"\n",
    "run(" + kw("key", '"VNX_REG"') + ")\n",
    "f(" + kw("primary_key", "None") + ")\n",
    "f(" + kw("max_tokens", "-1") + ")\n",
    "f(" + kw("timeout", "1_800") + ")\n",
    "f(" + kw("x_token", "1.5") + ")\n",
    'log(f"' + kw(TOKEN, "{" + TOKEN + "!r}") + '")\n',
    'log(f"' + kw(TOKEN, "{a." + TOKEN + ":>8}") + '")\n',
    'log(f"' + kw(TOKEN, "{d[0]}") + ' ok")\n',
    "run(" + kw("key", '"VNX_TOKEN_FILE"') + ")\n",
    "f(" + kw("max_tokens", "4096") + ")\n",
    "f(a, " + kw("sort_keys", "True") + ")\n",
    "run(" + kw("key", '"VNX_REG"') + ")\n",
    "f(" + kw("max_tokens", "4096 ") + ")\n",
    "f(a, " + kw("sort_keys", "True") + ", " + kw("indent", "2") + ")\n",
    "f(\n    " + kw("max_tokens", "4096") + "\n)\n",
    "obj.method(a, " + kw("sort_keys", "True") + ")\n",
    'f(a, b={"x": 1}, ' + kw("max_tokens", "4096") + ")\n",
    "g()(a, " + kw("max_tokens", "4096") + ")\n",
    "f(a,\n  b=1,\n  " + kw("max_tokens", "4096") + ",\n)\n",
    'f("é€", ' + kw("max_tokens", "4096") + ")\n",
    'x = 1\r\nf("é", ' + kw("max_tokens", "4096") + ")\r\n",
]
STILL_HIT = [
    *("def (\n" + line for line in PLAIN),  # a text that is no Python
    DUMPS + kw("sort_keys", '"hunter2x"') + ").encode()\n",
    "f(" + kw(TOKEN, "True") + "," + kw(PASS.lower(), '"hunter2x"') + ")\n",
    "f(" + kw(TOKEN, "{}") + "," + kw("key", SHAPED) + ")\n",
    "f(" + kw(TOKEN, '{"a": ' + SHAPED + "}") + ")\n",
    "f(" + kw(PASS.lower() + "_keys", "{}") + ").encode()\n",
    "f(" + kw("secret_" + "keys", "None") + ").encode()\n",
    kw(TOKEN, "{}") + "\n",
    "f(" + kw(TOKEN, "0x" + "ab12" * 16) + ")\n",  # a key can be a number in another base
    *("f(" + kw(TOKEN, a + "#hunter2x\n" + b) + ")\n" for a, b in ("()", "[]", "{}")),
    *("f(" + kw(TOKEN, "None") + tail + ")\n" for tail in (",#hunter2x\n" + kw("b", "1"), ',*["hunter2x"]', "," + kw("b", "hunter2x"))),
    "connect(" + kw("api_key", '"VNX_REG" "hunter2"') + ")\n",
    "f(" + kw("key", '"VNX_REG" + pw') + ")\n",
    "f(" + kw("max_tokens", "4096 + secret") + ")\n",
    "f(" + kw("key", '1 "x"') + ")\n",
    kw(KEY, "sk-" + "a" * 22) + "\n",
    kw(PASS, "hunter2") + "\n",
    kw("api_key", '"abcd1234efgh5678ijkl"') + "\n",
    kw(TOKEN, '"ghp_' + "a1" * 18 + '"') + "\n",
    kw("SECRET_" + "KEY", "TrueButNotReally") + "\n",
    kw(PASS.lower(), '"VNX_REG"x') + "\n",
    kw("key", '"vnx_reg"') + "\n",
    kw("SECRET_" + "KEY", "1234abcd") + "\n",
    kw(TOKEN, "{" + TOKEN + "}x") + "\n",
    kw(PASS, "12345678") + "\n",
    kw(PASS, '"CORRECT_HORSE_BATTERY_STAPLE"') + "\n",
    kw(KEY, "1234") + "\n",
    "    " + kw(KEY, "1234") + "\n",
    "connect(" + kw(PASS.lower(), "12345678") + ")\n",
    "f(" + kw("secret_" + "key", "True") + ")\n",
    'credentials = { user="alice", ' + kw("api_key", '"CORRECT_HORSE"') + ", enabled=true }\n",
    'd = {"user": 1, ' + kw("api_key", '"CORRECT_HORSE"') + "}\n",
    "x = [a, " + kw("api_key", '"CORRECT_HORSE"') + "]\n",
    "x = (a, " + kw("api_key", "1") + ")\n",
    "x = {a, " + kw("api_key", "1") + "}\n",
    "hosts = [a, b,\n" + kw(KEY, "1234") + "\n",
    "a = b,\n" + kw(KEY, "1234") + "\n",
    "f(\n    # " + kw("api_key", "12345678") + ",\n)\n",
    "f(\n    # " + kw("api_key", '"CORRECT_HORSE"') + ",\n)\n",
    "x = 1  # f(\n" + kw("api_key", "12345678") + ",\n",
    "f(\n    " + kw("api_key", "12345678") + ",\n",
    "def connect(" + kw("api_key", "12345678") + "):\n    pass\n",
    "async def connect(" + kw("api_key", "12345678") + "):\n    pass\n",
    "f = lambda " + kw("api_key", "12345678") + ": 0\n",
    "class C(Base, " + kw("api_key", "12345678") + "):\n    pass\n",
]


@pytest.mark.parametrize("line", NO_HIT)
def test_code_values_do_not_count(line):
    assert lp._hit_names(line, None) == []
    assert lp._hit_names(line, {0}) == []


@pytest.mark.parametrize("line", STILL_HIT)
def test_secret_values_still_count(line):
    assert "secret_assignment" in lp._hit_names(line, None)


@pytest.mark.parametrize("error", [SyntaxError, ValueError, RecursionError, MemoryError])
def test_a_text_the_parser_rejects_excuses_no_literal(monkeypatch, error):
    def refuse(*args, **kwargs):
        raise error

    with monkeypatch.context() as patch:  # undone before the assert: pytest parses source itself
        patch.setattr(ast, "parse", refuse)
        names = lp._hit_names("f(" + kw("max_tokens", "4096") + ")\n", None)
    assert "secret_assignment" in names


def _scan(env):
    sha = git(env["wt"], "rev-parse", "HEAD")
    return lp.find_published_secrets(env["wt"], env["base"], sha, "t", "b", f"dispatch/{DID}", str(env["origin"]))


def test_the_table_rows_through_a_real_repo(env):
    commit_files(env, {"code.py": "".join(NO_HIT)})
    assert _scan(env) == (None, "")


def test_a_secret_row_is_refused_through_a_real_repo(env):
    commit_files(env, {"code.py": DUMPS + kw("sort_keys", '"hunter2"') + ").encode()\n"})
    reason, detail = _scan(env)
    assert reason == "secret_in_publication" and "secret_assignment" in detail
    assert "hunter2" not in detail


@pytest.mark.parametrize("line", [
    kw("smtp" + "_pass", "pass" + "word"),
    "mail" + "_passphrase: " + " ".join(c * 4 for c in "qzxv"),
])
def test_the_pass_forms_are_refused_through_a_real_repo(env, line):
    commit_files(env, {"code.py": line + "\n"})
    reason, detail = _scan(env)
    assert reason == "secret_in_publication" and "secret_assignment" in detail
