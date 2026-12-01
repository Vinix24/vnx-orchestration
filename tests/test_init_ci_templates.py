"""M7b: the JUnit upload templates parse, and their reporter output path feeds M3b's reader."""
import io
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / "templates" / "init" / "ci"
FIXTURES = ROOT / "tests" / "fixtures" / "junit"
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
from daily_metrics.sources.ci_junit import parse_junit_zip  # noqa: E402

NAMES = ["pytest", "vitest", "jest"]


def steps(name):
    path = CI / f"junit-{name}.yml"
    assert path.is_file(), f"{path} missing"
    return yaml.safe_load(path.read_text())


def upload(name):
    found = [s for s in steps(name) if str(s.get("uses", "")).startswith("actions/upload-artifact@v4")]
    assert len(found) == 1
    return found[0]


def zip_dir(directory):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for item in sorted(Path(directory).rglob("*")):
            if item.is_file():
                archive.write(item, item.relative_to(directory).as_posix())
    return buffer.getvalue()


@pytest.mark.parametrize("name", NAMES)
def test_upload_step_shape(name):
    step = upload(name)
    assert step["if"] == "always()"
    assert step["with"]["name"] == "vnx-junit"
    assert step["with"]["overwrite"] is True
    assert step["with"]["retention-days"] >= 7
    assert step["with"]["path"].rstrip("/") == "junit-report"


@pytest.mark.parametrize("name,marker", [("pytest", "--junitxml=junit-report/"),
                                         ("vitest", "--outputFile=junit-report/"),
                                         ("jest", None)])
def test_reporter_writes_under_upload_path(name, marker):
    run = next(s for s in steps(name) if "run" in s)
    if marker:
        assert marker in run["run"]
    else:
        assert run["env"]["JEST_JUNIT_OUTPUT_DIR"] == "junit-report"
        assert "jest-junit" in run["run"]


def test_missing_template_is_refused():
    with pytest.raises(AssertionError):
        steps("nonexistent")


def test_pytest_template_output_is_read_by_m3b(tmp_path):
    command = next(s for s in steps("pytest") if "run" in s)["run"].split()
    option = next(c for c in command if c.startswith("--junitxml="))
    project = tmp_path / "proj"
    project.mkdir()
    (project / "test_sample.py").write_text("def test_ok():\n    pass\n\ndef test_bad():\n    assert 1 == 2\n")
    result = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", option, "test_sample.py"],
                            cwd=project, capture_output=True, text=True)
    assert result.returncode == 1, result.stdout
    failed, passed, marked, files = parse_junit_zip(zip_dir(project / "junit-report"))
    assert any(i.endswith("test_bad") for i in failed)
    assert any(i.endswith("test_ok") for i in passed)


@pytest.mark.parametrize("fixture,failing,passing", [("vitest.xml", "sum > fails", "sum > adds"),
                                                     ("jest.xml", "sum fails", "sum adds")])
def test_node_reporters_output_is_read_by_m3b(tmp_path, fixture, failing, passing):
    out = tmp_path / "junit-report"
    out.mkdir()
    (out / "report.xml").write_bytes((FIXTURES / fixture).read_bytes())
    failed, passed, _marked, _files = parse_junit_zip(zip_dir(out))
    assert any(i.endswith(f"::{failing}") for i in failed)
    assert any(i.endswith(f"::{passing}") for i in passed)
