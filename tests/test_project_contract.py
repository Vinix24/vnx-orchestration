"""``.vnx/project.yml`` (ADR-131 decision 2), with invented content in ``tmp_path``."""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

C = importlib.import_module("project_contract") if importlib.util.find_spec("project_contract") else None
LIB, SECRET = Path(__file__).resolve().parents[1] / "scripts" / "lib", "sk-" + "invented" * 3
CODE = {"schema": "vnx-project/1", "goal": "A shop", "done_when": ["an order is paid"], "kind": "code",
        "test_command": "pytest", "ends_in": "pull_request"}
BUSINESS = {**CODE, "kind": "business", "test_command": None, "ends_in": "document", "shown": {"vendors": "multi"}}


def put(project, text):
    assert C, "scripts/lib/project_contract.py is not there"
    (project / ".vnx").mkdir(exist_ok=True)
    (project / C.FILE).write_text(text, encoding="utf-8")


def refusal(project):
    with pytest.raises(C.ContractRefused) as caught:
        C.read(project)
    assert SECRET not in f"{caught.value} {caught.value.field}" and caught.value.__cause__ is None
    return f"{caught.value.code}:{caught.value.field or ''}"


@pytest.mark.parametrize("values", [CODE, BUSINESS, {**CODE, "ends_in": "local_merge"},
                                    {**BUSINESS, "test_command": "make", "ends_in": "approval_box"}])
def test_a_good_file_of_each_kind_is_written_and_read(tmp_path, values):
    assert C and C.write_new(tmp_path, values) is True
    assert C.read(tmp_path)._asdict() == {"shown": {}, **values}


@pytest.mark.parametrize("change, expected", [
    ({"extra": 1}, "unknown_key:extra"), ({SECRET: 1}, "unknown_key:"), ({"shown": {"x": "y"}}, "unknown_key:shown.x"),
    ({"goal": 7}, "bad_value:goal"), ({"goal": ""}, "bad_value:goal"), ({"goal": " "}, "bad_value:goal"),
    ({"goal": None}, "bad_value:goal"), ({"goal": "x" * 501}, "bad_value:goal"), ({"schema": "vnx-project/2"}, "bad_value:schema"),
    ({"done_when": []}, "bad_value:done_when"), ({"done_when": "x"}, "bad_value:done_when"),
    ({"done_when": ["x"] * 11}, "bad_value:done_when"), ({"done_when": ["x" * 301]}, "bad_value:done_when"),
    ({"done_when": [None]}, "bad_value:done_when"), ({"kind": "other"}, "bad_value:kind"),
    ({"test_command": None}, "bad_value:test_command"), ({"ends_in": "document"}, "bad_value:ends_in"),
    ({"kind": "business"}, "bad_value:ends_in"), ({"shown": None}, "bad_value:shown"), ({"shown": {"vendors": 1}}, "bad_value:shown.vendors"),
    *[({key: SECRET}, f"holds_secret:{key}") for key in ("schema", "goal", "kind", "test_command", "ends_in")],
    ({"done_when": [SECRET]}, "holds_secret:done_when"), ({"shown": {"vendors": SECRET}}, "holds_secret:shown.vendors"),
    ("goal: a\ngoal: " + SECRET, "bad_value:goal"), ("<<: {goal: a}", "bad_value:<<"), ("schema: vnx-project/1", "key_missing:goal"),
    ("", "unreadable:"), ("[]", "unreadable:"), (f"goal: [{SECRET}", "unreadable:"), pytest.param("#" * 300_000, "unreadable:", id="300 kB")])
def test_a_wrong_field_is_refused_by_name_and_never_by_value(tmp_path, change, expected):
    put(tmp_path, change if isinstance(change, str) else yaml.safe_dump({**CODE, **change}))
    assert refusal(tmp_path) == f"contract_{expected}"


def test_absent_a_folder_and_a_link_out_of_the_project_are_three_answers(tmp_path):
    project, outside = tmp_path / "p", tmp_path / "outside"
    [(folder / ".vnx").mkdir(parents=True) for folder in (project, outside)]
    assert C and refusal(project) == "contract_missing:"
    (project / C.FILE).mkdir()
    assert refusal(project) == "contract_unreadable:"
    (project / C.FILE).rmdir()
    C.write_new(outside, CODE)
    (project / C.FILE).symlink_to(outside / C.FILE)
    assert refusal(project) == "contract_unreadable:"
    with pytest.raises(C.ContractRefused):
        C.write_new(project, CODE)


def test_two_writers_at_once_give_one_whole_file(tmp_path):
    code = "import sys, project_contract as C; print(C.write_new(sys.argv[1], {'goal': sys.argv[2] * 400}))"
    runs = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path), letter], stdout=subprocess.PIPE, text=True,
                             cwd=LIB) for letter in "abcdef"]
    assert C and sorted(run.communicate(timeout=60)[0].strip() for run in runs) == ["False"] * 5 + ["True"]
    assert sum(letter * 400 in (tmp_path / C.FILE).read_text() for letter in "abcdef") == 1 and len(list((tmp_path / ".vnx").iterdir())) == 1
    assert refusal(tmp_path) == "contract_bad_value:done_when"  # an unfinished contract never reads as a finished one
