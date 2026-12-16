"""The env-read check (config-een-oppervlak PR-9a): five layers, every V3.7 read form, and the real tree."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "ci"))

import check_env_reads as chk  # imported after the path insert

CFG = chk.Config(
    registry=frozenset({"VNX_REG"}),
    allowlist={"VNX_ALLOWED": "reason"},
    markers={"VNX_PREFIX_": "prefix"},
    wrappers={"wrap": (0, "name"), "table": (2, "env")},
    dynamic={"a.py:composed": "reason"},
)


def findings(source: str, cfg: chk.Config = CFG, rel: str = "a.py"):
    return chk.check_source(source, rel, cfg)


def layers(source: str, **kw):
    return [(f.layer, f.name) for f in findings(source, **kw)]


READ_FORMS = [
    'import os\nos.environ.get("{n}")', 'import os\nos.environ["{n}"]', 'import os\nos.getenv("{n}", "0")',
    'import os\nos.environ.setdefault("{n}", "1")', 'import os\nos.environ.pop("{n}", None)',
    'import os\n"{n}" in os.environ', 'import os\n"{n}" not in os.environ',
    'from os import environ\nenviron.get("{n}")', 'from os import environ\nenviron["{n}"]',
    'from os import environ as e\ne.get("{n}")',
    'from os import getenv\ngetenv("{n}")', 'from os import getenv as g\ng("{n}")',
]


@pytest.mark.parametrize("form", READ_FORMS)
def test_every_read_form_is_caught_for_an_unknown_name(form):
    assert (1, "VNX_UNKNOWN") in layers(form.format(n="VNX_UNKNOWN"))


@pytest.mark.parametrize("form", READ_FORMS)
def test_allowlisted_name_passes_in_every_read_form(form):
    assert findings(form.format(n="VNX_ALLOWED")) == []


@pytest.mark.parametrize("form", READ_FORMS)
def test_register_key_read_from_the_environment_fails_outside_the_register_modules(form):
    found = findings(form.format(n="VNX_REG"))
    assert [f.layer for f in found] == [1] and "config_runtime" in found[0].message
    assert findings(form.format(n="VNX_REG"), rel="scripts/lib/config_runtime.py") == []


@pytest.mark.parametrize("source", [
    'import os as env\nenv.getenv("VNX_REG")',
    'import os as env\nenv.environ.get("VNX_REG")',
    'import os as env\nenv.environ["VNX_REG"]',
    'import os as env\n"VNX_REG" in env.environ',
    'def f():\n    import os as env\n    return env.getenv("VNX_REG")',
    'def f():\n    import os\n    return os.getenv("VNX_REG")',
    'from os import *\ngetenv("VNX_REG")',
    'from os import *\nenviron["VNX_REG"]',
])
def test_a_module_alias_of_os_is_a_read(source):
    found = findings(source)
    assert [f.layer for f in found] == [1] and "config_runtime" in found[0].message


def test_register_key_on_the_allowlist_may_still_be_read_from_the_environment():
    cfg = chk.Config(registry=frozenset({"VNX_REG"}), allowlist={"VNX_REG": "open delivery"})
    assert findings('import os\nos.environ.get("VNX_REG")', cfg) == []


def test_layer_1_quoted_names():
    assert layers('X = {"VNX_UNKNOWN": 1}') == [(1, "VNX_UNKNOWN")]
    assert findings('X = ("VNX_REG", "VNX_ALLOWED", "VNX_PREFIX_")') == []
    assert findings('X = "VNX_OVERRIDE_REG"') == []
    assert layers('X = "VNX_OVERRIDE_NOT_A_KEY"') == [(1, "VNX_OVERRIDE_NOT_A_KEY")]
    assert findings('"""VNX_UNKNOWN in a docstring with prose"""\nmsg = "VNX_UNKNOWN is not set"') == []


def test_layer_2_wrapper_calls_and_tables():
    assert set(layers('wrap("VNX_UNKNOWN")')) == {(1, "VNX_UNKNOWN"), (2, "VNX_UNKNOWN")}
    assert (2, "VNX_UNKNOWN") in layers('table(1, 2, "VNX_UNKNOWN")')
    assert findings('wrap("VNX_ALLOWED")\ntable(1, 2, "VNX_REG")') == []
    assert findings('mod.wrap("VNX_ALLOWED")') == []
    assert (2, "VNX_UNKNOWN") in layers('mod.wrap("VNX_UNKNOWN")')


def test_layer_3_mapping_reads():
    assert (3, "VNX_UNKNOWN") in layers('env.get("VNX_UNKNOWN")')
    assert (3, "VNX_UNKNOWN") in layers('self._env.get("VNX_UNKNOWN", "")')
    assert findings('env.get("VNX_ALLOWED")\nenv.get("VNX_REG")') == []
    assert findings('d.get("other")') == []


@pytest.mark.parametrize("expr", ["name", 'f"VNX_{tid}_X"', '"VNX_" + tid', "mod.attr", "name.upper()"])
def test_layer_4_unresolved_names_fail(expr):
    found = findings(f"import os\ndef reader(name, tid, mod):\n    return os.environ.get({expr})")
    assert [f.layer for f in found] == [4]
    wrapped = findings(f"def reader(name, tid, mod):\n    return wrap({expr})")
    assert [f.layer for f in wrapped] == [4]


def test_layer_4_unresolved_name_passes_only_when_file_and_function_are_listed():
    source = "import os\ndef composed(name):\n    return os.environ.get(name)\ndef other(name):\n    return os.environ.get(name)"
    found = findings(source)
    assert [(f.layer, f.line) for f in found] == [(4, 5)]
    assert [f.line for f in findings(source, rel="b.py")] == [3, 5]
    assert [f.layer for f in findings("import os\ndef f(k):\n    return os.environ[k]")] == [4]
    assert [f.layer for f in findings("import os\ndef f(k):\n    return k in os.environ")] == [4]


@pytest.mark.parametrize("call", ['os.getenv(key = "VNX_REG")', "os.getenv(key = name)", 'os.environ.get(key = "VNX_REG", default="x")', "os.getenv(**opts)", "wrap(name=name)"])
def test_a_keyword_or_splat_key_is_a_read(call):
    assert len(findings(f"import os\ndef f(name, opts):\n    return {call}")) == 1
    assert findings("import os\ndef composed(opts):\n    return os.getenv(**opts)") == []


def test_layer_4_module_constants_resolve_to_their_value():
    known = 'import os\nENV = "VNX_ALLOWED"\ndef f():\n    return os.environ.get(ENV)'
    assert findings(known) == []
    unknown = 'import os\nENV = "VNX_UNKNOWN"\ndef f():\n    return os.environ.get(ENV)'
    assert sorted(layers(unknown)) == [(1, "VNX_UNKNOWN"), (1, "VNX_UNKNOWN")]
    assert findings('import os\n_ENV = "HOME"\ndef f():\n    return os.environ.get(_ENV)') == []


def test_layer_5_config_runtime_needs_a_registered_literal():
    assert set(layers('config_runtime.get("VNX_UNKNOWN")')) == {(1, "VNX_UNKNOWN"), (5, "VNX_UNKNOWN")}
    assert (5, "VNX_ALLOWED") in layers('config_runtime.get_bool("VNX_ALLOWED")')
    assert findings('config_runtime.get("VNX_REG")\nconfig_runtime.get_bool("VNX_REG", False)') == []
    assert (5, "VNX_UNKNOWN") in layers('config_runtime.get_with_source("VNX_UNKNOWN")')


def test_list_files_and_a_file_that_does_not_parse_fail_closed(tmp_path):
    with pytest.raises(SyntaxError):
        findings("def broken(:\n")
    good = tmp_path / "good.txt"
    good.write_text("# comment\n\nVNX_A why\nVNX_B  more words here \n", encoding="utf-8")
    assert chk.load_list(good) == {"VNX_A": "why", "VNX_B": "more words here"}
    no_reason = tmp_path / "no_reason.txt"
    no_reason.write_text("VNX_A\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no reason"):
        chk.load_list(no_reason)
    twice = tmp_path / "twice.txt"
    twice.write_text("VNX_A one\nVNX_A two\n", encoding="utf-8")
    with pytest.raises(ValueError, match="twice"):
        chk.load_list(twice)
    with pytest.raises(FileNotFoundError):
        chk.load_list(tmp_path / "missing.txt")
    assert chk._wrapper_args({"wrap:0:name": "r", "table:2:env": "r"}) == {"wrap": (0, "name"), "table": (2, "env")}
    with pytest.raises(ValueError):
        chk._wrapper_args({"table:x:env": "r"})


def make_tree(tmp_path: Path, files: dict) -> list:
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    return sorted(files)


def test_a_stale_allowlist_entry_is_reported_and_does_not_fail(tmp_path):
    files = make_tree(tmp_path, {
        "src/a.py": 'import os\nos.environ.get("VNX_ALLOWED")\n',
        "tests/t.py": "VNX_STALE_A = 1\n",
        "docs/d.md": "VNX_STALE_B is described here\n",
        "run.sh": 'echo "$VNX_BASH_ONLY"\n',
    })
    cfg = chk.Config(registry=frozenset(), allowlist={
        "VNX_ALLOWED": "r", "VNX_STALE_A": "r", "VNX_STALE_B": "r", "VNX_BASH_ONLY": "r", "VNX_GONE": "r"})
    report = chk.run(tmp_path, cfg, files)
    assert report.findings == []
    assert report.stale == ["VNX_GONE", "VNX_STALE_A", "VNX_STALE_B"]


def test_run_scans_tracked_python_outside_tests_and_reports_findings(tmp_path):
    files = make_tree(tmp_path, {
        "src/a.py": 'import os\nos.environ.get("VNX_UNKNOWN")\n',
        "tests/test_a.py": 'import os\nos.environ.get("VNX_UNKNOWN_IN_TEST")\n',
        "notes.txt": "VNX_UNKNOWN_IN_TEXT\n",
    })
    report = chk.run(tmp_path, chk.Config(registry=frozenset()), files)
    assert {f.name for f in report.findings} == {"VNX_UNKNOWN"}
    assert all(f.path == "src/a.py" for f in report.findings)


_READ = "import os\nos.environ.get(ENV)\n"


@pytest.mark.parametrize("source,expected", [
    ('ENV = "HOME"\n' + _READ, []), ('ENV = "VNX_REG"\n' + _READ, [1]), ("from b import ENV\n" + _READ, [1]),
    ("from gone import ENV\n" + _READ, [4]), (_READ, [4]), ("ENV = None\n" + _READ, [4]),
    ('ENV = "HOME"\nENV += suffix\n' + _READ, [4]), ('ENV = "HOME"\nfrom b import *\n' + _READ, [4]),
    ("import os\ndef f(ENV):\n    return os.environ.get(ENV)", [4]),
    ('import os\nENV = "HOME"\ndef f():\n    ENV = g()\n    return os.environ.get(ENV)', [4]),
    ("import os, b\nos.environ.get(b.ENV)", [4]),
])
def test_a_constant_resolves_only_through_bindings_visible_at_the_read(tmp_path, source, expected):
    files = make_tree(tmp_path, {"b.py": 'ENV = "VNX_REG"\n', "z.py": 'ENV = "VNX_ALLOWED"\n', "a.py": source})
    assert [f.layer for f in chk.run(tmp_path, CFG, files).findings] == expected


def test_main_exit_code_follows_the_findings(monkeypatch, capsys):
    monkeypatch.setattr(chk, "run", lambda: chk.Report([chk.Finding("a.py", 1, 1, "VNX_X", "bad")], ["VNX_OLD"]))
    assert chk.main() == 1
    out = capsys.readouterr().out
    assert "a.py:1: layer 1: VNX_X: bad" in out and "notice: allowlist name VNX_OLD" in out
    monkeypatch.setattr(chk, "run", lambda: chk.Report([], ["VNX_OLD"]))
    assert chk.main() == 0


@pytest.mark.parametrize("source,code", [
    ('import os\nos.environ.get("VNX_ALLOWED")\n', 0),
    ('import os\nos.environ.get("VNX_UNKNOWN")\n', 1),
    ('X = "VNX_PREFIX_"\n', 1),
    ("import os\ndef f(k):\n    return os.environ.get(k)\n", 1),
])
def test_without_the_three_optional_lists_the_allowlist_alone_decides(tmp_path, monkeypatch, source, code):
    files = make_tree(tmp_path, {"a.py": source, "env_read_allowlist.txt": "VNX_ALLOWED reason\n"})
    cfg, run = chk.load_config(tmp_path), chk.run
    assert (cfg.markers, cfg.wrappers, cfg.dynamic) == ({}, {}, {})
    monkeypatch.setattr(chk, "run", lambda: run(tmp_path, cfg, files))
    assert chk.main() == code


def test_a_missing_allowlist_or_an_unreadable_optional_list_still_fails(tmp_path):
    with pytest.raises(FileNotFoundError):
        chk.load_config(tmp_path)
    (tmp_path / "env_read_allowlist.txt").write_text("VNX_ALLOWED reason\n", encoding="utf-8")
    (tmp_path / "env_read_markers.txt").symlink_to(tmp_path / "gone.txt")
    with pytest.raises(FileNotFoundError):
        chk.load_config(tmp_path)


@pytest.mark.parametrize("source,expected", [
    ('os.environ["VNX_REG"] = "1"', 0), ('del os.environ["VNX_REG"]', 0), ('os.environ["VNX_REG"] += "x"', 1),
    ('"HOME" != "VNX_REG" in os.environ', 1), ('"VNX_REG" in os.environ', 1), ('"VNX_REG" not in os.environ', 1),
])
def test_a_write_is_no_read_and_a_chained_membership_test_checks_its_own_operands(source, expected):
    found = findings("import os\n" + source)
    assert [(f.layer, f.name) for f in found] == [(1, "VNX_REG")] * expected


@pytest.mark.parametrize("error,cause", [
    (FileNotFoundError(2, "No such file or directory", "git"), "No such file or directory"),
    (subprocess.CalledProcessError(128, ["git", "ls-files"], stderr=b"fatal: not a git repository\nsecond line\n"), "exit 128: fatal: not a git repository second line"),
    (subprocess.CalledProcessError(1, ["git", "ls-files"], stderr=b""), "exit 1: no stderr"),
    (subprocess.CalledProcessError(1, ["git", "ls-files"]), "exit 1: no stderr"),
    (subprocess.CalledProcessError(1, ["git", "ls-files"], stderr=b"bad \xff byte"), "exit 1: bad \ufffd byte"),
])
def test_a_git_failure_is_one_line_and_a_non_zero_exit(monkeypatch, capsys, error, cause):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(chk.subprocess, "check_output", fail)
    assert chk.main() == 2
    captured = capsys.readouterr()
    lines = captured.err.splitlines()
    assert len(lines) == 1 and lines[0].startswith("check_env_reads: git ls-files failed: ") and cause in lines[0]
    assert captured.out == ""


def test_the_real_list_files_are_well_formed():
    cfg = chk.load_config()
    for entries in (cfg.allowlist, cfg.markers):
        assert all(chk._NAME.fullmatch(name) for name in entries)
    assert not set(cfg.allowlist) & set(cfg.markers)
    assert all(":" in key for key in cfg.dynamic)
    assert "_env_seconds" in cfg.wrappers


def test_the_real_tree_has_no_unregistered_unreasoned_env_read():
    report = chk.run()
    assert report.findings == [], "\n".join(str(f) for f in report.findings)
