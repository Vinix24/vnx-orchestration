"""Shell side of scripts/ci/check_env_reads.py (PR-9b)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "ci"))

import check_env_reads as cer
import env_reads_shell


def _cfg(**kwargs):
    return cer.Config(registry=frozenset({"VNX_REGISTERED"}), **kwargs)


def _run(tmp_path, text, name="s.sh", cfg=None):
    (tmp_path / name).write_text(text, encoding="utf-8")
    return cer.run(tmp_path, cfg or _cfg(), [name])


@pytest.mark.parametrize("text", [
    "echo $VNX_X", "echo ${VNX_X}", "a=${VNX_X:-d}", ": ${VNX_X:=d}", "a=${VNX_X:+d}", ": ${VNX_X:?d}",
    "a=${VNX_X#p}", "a=${VNX_X%s}", "a=${VNX_X/a/b}", "a=${#VNX_X}", "a=${VNX_X[0]}", 'echo "v=$VNX_X"',
    'echo "$(echo "$VNX_X")"', "a=${Y:-$VNX_X}", "echo `echo $VNX_X`", "a=$((VNX_X + 1))", "((VNX_X > 0))",
    "cat <<EOF\n# '$VNX_X'\nEOF", "cat <<-EOF\n\t$VNX_X\n\tEOF", "VNX_X=1\necho $VNX_X",
    "[[ -v VNX_X ]]", "printenv VNX_X",
])
def test_every_read_form_fails(tmp_path, text):
    findings = _run(tmp_path, f"true\n{text}\n").findings
    assert {f.name for f in findings} == {"VNX_X"}
    assert all(f.path == "s.sh" and f.line >= 2 for f in findings)


@pytest.mark.parametrize("text", [
    "VNX_X=1", "export VNX_X", "export VNX_X=1", "unset VNX_X", "# $VNX_X", "true # $VNX_X",
    "echo '$VNX_X'", "echo \\$VNX_X", "((VNX_X = 1))", "cat <<'EOF'\n$VNX_X\nEOF", "cat <<\\EOF\n$VNX_X\nEOF",
])
def test_non_reads_pass(tmp_path, text):
    assert _run(tmp_path, f"{text}\n").findings == []


@pytest.mark.parametrize("text", [
    'python3 - <<\'PY\'\nimport os\nos.environ.get("VNX_NEW")\nPY\n',
    '"$PY" - <<EOF\nimport os\nos.getenv("VNX_NEW")\nEOF\n',
    'python3 -c \'import os; os.environ["VNX_NEW"]\'\n',
    'x=$("$PYTHON" -c "import os; print(os.getenv(\\"VNX_NEW\\"))")\n',
    "python3 - <<EOF\nx = $VALUE\ny = 'VNX_NEW'\nEOF\n",
    "python3 -c \"x = $VALUE; y = 'VNX_NEW'\"\n",
])
def test_python_in_shell_fails_on_new_name(tmp_path, text):
    assert {f.name for f in _run(tmp_path, text).findings} == {"VNX_NEW"}


def test_unparsed_python_is_reported_and_register_reads_are_counted(tmp_path):
    report = _run(tmp_path, "python3 - <<EOF\nx = $V\nEOF\necho $VNX_REGISTERED\n"
                  "python3 -c 'import os; os.getenv(\"VNX_REGISTERED\")'\n")
    assert (report.findings, report.unparsed, report.shell_register) == ([], ["s.sh:2"], 2)


@pytest.mark.parametrize("text", [
    'f() {\n  echo "${!name}"\n}\n', 'f() {\n  echo "${VNX_${x}}"\n}\n',
    'f() {\n  eval "v=\\$VNX_${x}"\n}\n', 'f() {\n  printenv "VNX_$x"\n}\n',
])
def test_composed_name_needs_a_dynamic_entry(tmp_path, text):
    assert [f.layer for f in _run(tmp_path, text).findings] == [4]
    assert _run(tmp_path, text, cfg=_cfg(dynamic={"s.sh:f": "r"})).findings == []
    assert _run(tmp_path, text, cfg=_cfg(dynamic={"s.sh:g": "r", "other.sh:f": "r"})).findings


def test_array_keys_are_not_composed_and_listed_names_pass(tmp_path):
    cfg = _cfg(allowlist={"VNX_X": "r"}, markers={"VNX_M": "r"})
    assert _run(tmp_path, 'echo "${!arr[@]}" $VNX_X $VNX_M $VNX_OVERRIDE_REGISTERED\n', cfg=cfg).findings == []


@pytest.mark.parametrize("text", ["echo 'open\n", 'echo "open\n', "cat <<EOF\nbody\n", "a=$(echo\n", "a=$'x\n"])
def test_text_the_scanner_cannot_follow_fails(tmp_path, text):
    assert _run(tmp_path, text).findings


def test_shebang_file_without_extension_is_read(tmp_path):
    assert _run(tmp_path, "#!/usr/bin/env bash\necho $VNX_NEW\n", name="tool").findings
    assert not _run(tmp_path, "#!/usr/bin/env node\n$VNX_NEW\n", name="other").findings


def test_tracked_file_that_cannot_be_read_raises(tmp_path):
    with pytest.raises(OSError):
        cer.run(tmp_path, _cfg(), ["gone"])


def test_repository_passes():
    report = cer.run()
    assert [str(f) for f in report.findings] == []


@pytest.mark.parametrize("text", [
    "python3 -c $'import os; print(os.getenv(\"VNX_NEW\"))'", "python3 -c $\"import os; os.getenv('VNX_NEW')\"",
    "python3 -c 'import os;'$'\\nos.getenv(\\'VNX\\x5fNEW\\')'", "python3 -c 'import os; os.getenv(\"'VNX_NEW'\")'",
    "python3 -c'import os; os.getenv(\"VNX_NEW\")'", "x=`python3 -c 'import os; os.getenv(\"VNX_NEW\")'`",
    "python3 -c \"import os; x='$(date +%s)'; os.getenv('VNX_NEW')\"", "cat <<EOF\n$VNX_\\\nNEW\nEOF",
    "echo $VNX_\\\nNEW", "echo $\\\n{VNX_NEW}", "echo ${VNX_\\\nNEW}", "echo \"$VNX_\\\nNEW\"", "((VNX_\\\nNEW > 0))",
    "python3 \\\n -c 'import os; os.getenv(\"VNX_NEW\")'", "python3 \\\n - <<'EOF'\nimport os; os.getenv('VNX_NEW')\nEOF",
    "printenv VNX_\\\nNEW", "printenv $'VNX_NEW'", "printenv VNX_\"NEW\"", "[[ -v 'VNX_'NEW ]]", "test -v $\"VNX_\"\"NEW\"",
])
def test_quote_and_continuation_forms_are_read(tmp_path, text):
    findings = _run(tmp_path, f"true\n{text}\n").findings
    assert {f.name for f in findings} == {"VNX_NEW"}
    assert findings[0].line == 2 + ("<<" in text) + text.startswith("python3 \\\n")


@pytest.mark.parametrize("text", ["echo '$VNX_\\\nNEW'", "echo $'$VNX_\\\nNEW'", "cat <<'EOF'\n$VNX_\\\nNEW\nEOF",
                                  "echo $VNX_\\\\\nNEW", "# c \\\necho VNX_NEW"])
def test_text_the_shell_does_not_join_is_not_a_read(tmp_path, text):
    assert "VNX_NEW" not in {f.name for f in _run(tmp_path, f"{text}\n").findings}


def test_python_line_stays_after_a_continuation(tmp_path):
    findings = _run(tmp_path, "python3 - <<EOF\nimport os\nx = 1 + \\\n 2\nos.getenv('VNX_NEW')\nEOF\n").findings
    assert {f.line for f in findings} == {5}


@pytest.mark.parametrize("escape", ["\\cA", "\\0", "\\x00", "\\UFFFFFFFF"])
def test_ansi_escape_that_is_not_decoded_is_a_finding(tmp_path, escape):
    assert [(f.layer, f.line) for f in _run(tmp_path, f"python3 -c $'x = 1 {escape}'\n").findings] == [(6, 1)]


@pytest.mark.parametrize("text", [
    "printenv VNX_REGISTERED VNX_NEW", "printenv -- VNX_NEW", "printenv -0 VNX_NEW", "printenv --null VNX_NEW",
    "printenv VNX_REGISTERED 'VNX_NEW'", "printenv \"$x\" \"VNX_\"NEW", "printenv VNX_REGISTERED \\\n VNX_NEW",
    "x=`printenv VNX_NEW`"])
def test_every_printenv_operand_is_read(tmp_path, text):
    assert [(f.layer, f.name, f.line) for f in _run(tmp_path, f"{text}\n").findings] == [(6, "VNX_NEW", 1)]


@pytest.mark.parametrize("end", [";", " |", " &&", "\n", " >", " 2>/dev/null;", " <", " #", ")", "`"])
def test_printenv_operands_stop_at_the_end_of_the_command(tmp_path, end):
    assert _run(tmp_path, f"{ {')': '(', '`': '`'}.get(end, '')}printenv VNX_REGISTERED{end} VNX_NEW=1\n").findings == []


@pytest.mark.parametrize("text", ["echo $VNX_\\\nREGISTERED\nVNX_NEW=1", "echo \"$VNX_\\\nREGISTERED\"\nVNX_NEW=1",
                                  "# c \\\nprintenv VNX_REGISTERED"])
def test_a_line_end_that_is_not_escaped_stays_a_boundary(tmp_path, text):
    report = _run(tmp_path, f"{text}\n")
    assert ([str(f) for f in report.findings], report.shell_register) == ([], 1)


class _Counted(str):
    """A text that counts the characters which its slices and counts visit."""
    visited = 0
    def __getitem__(self, key):
        part = super().__getitem__(key)
        _Counted.visited += len(part)
        return part
    def count(self, *args):
        _Counted.visited += args[2] - args[1] if len(args) == 3 else len(self)
        return super().count(*args)


def _cost(lines: int):  # steps and characters for one logical line of ``lines`` continuation lines
    text, steps, previous = _Counted('echo "$VNX_REGISTERED" \\\n' * lines + "done\n"), [], sys.getprofile()
    _Counted.visited = 0
    sys.setprofile(lambda *_: steps.append(None))
    try:
        assert len(env_reads_shell.scan(text)) == lines
    finally:
        sys.setprofile(previous)
    return len(steps), _Counted.visited


def test_scan_cost_grows_with_the_text_not_with_its_square():
    (steps, chars), (steps_4, chars_4) = _cost(50), _cost(200)
    assert steps_4 < 8 * steps and chars_4 < 8 * chars  # linear is 4, quadratic is 16


@pytest.mark.parametrize("text", [
    "echo printenv VNX_NEW", 'echo "x" printenv VNX_NEW', "echo test -v VNX_NEW", "echo [ -v VNX_NEW ]",
    "log printenv VNX_NEW", "echo [[ -v VNX_NEW ]]", "echo a \\\n printenv VNX_NEW", "echo 'x;' printenv VNX_NEW",
    'echo "a\nb" printenv VNX_NEW', "echo \\; printenv VNX_NEW", "echo >&2 printenv VNX_NEW",
    "echo &>f printenv VNX_NEW", "echo >|f printenv VNX_NEW", "echo $(date) printenv VNX_NEW",
    "echo `date` printenv VNX_NEW", "echo <(date) printenv VNX_NEW", "echo then printenv VNX_NEW",
    "echo A=1 printenv VNX_NEW", "cat <<EOF printenv VNX_NEW\nb\nEOF", "env -u -u echo printenv VNX_NEW",
])
def test_an_argument_is_no_read(tmp_path, text):
    assert _run(tmp_path, f"{text}\n").findings == []


@pytest.mark.parametrize("text", [
    "printenv VNX_NEW", "  printenv VNX_NEW", "true; printenv VNX_NEW", "true | printenv VNX_NEW",
    "true & printenv VNX_NEW", "true && [[ -v VNX_NEW ]]", "false || [ -v VNX_NEW ]", "(printenv VNX_NEW)",
    "{ printenv VNX_NEW; }", "x=`printenv VNX_NEW`", "x=$(printenv VNX_NEW)", 'echo "$(printenv VNX_NEW)"',
    "diff <(printenv VNX_NEW) f", "case $1 in\n  a) printenv VNX_NEW ;;\nesac", "case $1 in (a) printenv VNX_NEW;; esac",
    "x=$(case $1 in a) printenv VNX_NEW;; esac)", "f() { printenv VNX_NEW; }", "f() printenv VNX_NEW",
    "! test -v VNX_NEW", "if ! test -v VNX_NEW; then :; fi", "if true; then printenv VNX_NEW; fi",
    "if a; then b; else printenv VNX_NEW; fi", "if a; then b; elif [ -v VNX_NEW ]; then :; fi",
    "for i in 1; do printenv VNX_NEW; done", "while test -v VNX_NEW; do :; done",
    "until [[ ! -v VNX_NEW ]]; do :; done", "time -p printenv VNX_NEW", "command printenv VNX_NEW",
    "builtin test -v VNX_NEW", "exec -a n printenv VNX_NEW", "env -i printenv VNX_NEW",
    "env -u HOME B=2 printenv VNX_NEW", "nohup printenv VNX_NEW", "ls | xargs -0 -n 1 printenv VNX_NEW",
    "xargs -I {} printenv VNX_NEW", "A=1 printenv VNX_NEW", 'A="a b" B+=$(date) printenv VNX_NEW',
    "A=$((1+1)) printenv VNX_NEW", "then_ \\\n  ; printenv VNX_NEW", "env \\\n -i printenv VNX_NEW",
    "cat <<EOF\nb\nEOF\nprintenv VNX_NEW", "cat <<EOF\n$(printenv VNX_NEW)\nEOF",
])
def test_every_command_start_is_read(tmp_path, text):
    assert {(f.layer, f.name) for f in _run(tmp_path, f"{text}\n").findings} == {(6, "VNX_NEW")}


def test_a_dollar_in_an_argument_stays_a_read(tmp_path):
    assert [f.name for f in _run(tmp_path, "echo printenv $VNX_NEW\n").findings] == ["VNX_NEW"]


@pytest.mark.parametrize("body,name", [("echo $VNX_NEW", "VNX_NEW"), ("echo 'open", "<file>")])
def test_a_listed_key_allows_its_own_finding_only(tmp_path, body, name, capsys, monkeypatch):
    text = f"f() {{\n  {body}\n}}\n"
    [finding] = _run(tmp_path, text).findings
    assert finding.message.endswith(f"list s.sh:f:{name} in env_read_dynamic.txt")
    allowed = _run(tmp_path, text, cfg=_cfg(dynamic={f"s.sh:f:{name}": "r"}))
    assert (allowed.findings, allowed.allowed) == ([], 1)
    for other in (f"s.sh:g:{name}", "s.sh:f:VNX_OTHER", f"o.sh:f:{name}", "s.sh:f"):
        report = _run(tmp_path, text, cfg=_cfg(dynamic={other: "r"}))
        assert (report.findings, report.allowed) == ([finding], 0)
    monkeypatch.setattr(cer, "run", lambda: allowed)
    assert cer.main() == 0
    assert "notice: 1 shell finding(s) allowed by env_read_dynamic.txt" in capsys.readouterr().out


def test_a_key_without_a_reason_is_refused(tmp_path):
    (tmp_path / "list.txt").write_text("s.sh:f:VNX_NEW\n", encoding="utf-8")
    with pytest.raises(ValueError, match="has no reason"):
        cer.load_list(tmp_path / "list.txt")
