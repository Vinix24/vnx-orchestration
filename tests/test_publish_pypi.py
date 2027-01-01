"""``scripts/release/publish_pypi.py`` against a made-up wheel, origin, index and twine."""
import importlib.util
import io
import json
import subprocess
import urllib.error
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release" / "publish_pypi.py"


def _git(folder: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.check_output(["git", "-C", str(folder), *identity, *args], text=True).strip()


def _wheel(folder: Path, commit, name="vnx_orchestration", version="1.2.3") -> Path:
    path = folder / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as wheel:
        wheel.writestr(f"{name}-{version}.dist-info/METADATA",
                       f"Name: {name.replace('_', '-')}\nVersion: {version}\n")
        if commit is not None:
            wheel.writestr("vnx_orchestration/BUILD_COMMIT", commit)
    return path


class World:
    def __init__(self, tmp_path: Path, monkeypatch):
        assert SCRIPT.is_file(), "there is no upload command"
        spec = importlib.util.spec_from_file_location("publish_pypi", SCRIPT)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.tmp, self.patch = tmp_path, monkeypatch
        origin, self.repo = tmp_path / "origin", tmp_path / "repo"
        origin.mkdir()
        _git(origin, "init", "-q", "-b", "main")
        _git(origin, "commit", "-q", "--allow-empty", "-m", "release")
        self.commit = _git(origin, "rev-parse", "HEAD")
        _git(origin, "tag", "-a", "v1.2.3", "-m", "tag")
        subprocess.run(["git", "clone", "-q", str(origin), str(self.repo)], check=True)
        self.origin = origin
        monkeypatch.setattr(self.module, "ROOT", self.repo)
        self.index(b'{"releases": {"1.2.2": []}}')
        twine = tmp_path / "fake" / "twine"
        twine.mkdir(parents=True)
        (twine / "__init__.py").touch()
        self.log = tmp_path / "twine.json"
        (twine / "__main__.py").write_text(
            f"import json, sys\nopen({str(self.log)!r}, 'w').write(json.dumps(sys.argv[1:]))\nsys.exit(7)\n")
        monkeypatch.setenv("PYTHONPATH", str(twine.parent))
        monkeypatch.syspath_prepend(str(twine.parent))

    def index(self, answer):
        def urlopen(url, timeout):
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(answer)

        self.patch.setattr(self.module.urllib.request, "urlopen", urlopen)

    def run(self, *wheels, version="1.2.3", upload=True) -> int:
        wheels = wheels or (_wheel(self.tmp, self.commit + "\n"),)
        flags = ["--upload"] if upload else []
        return self.module.main(["--wheel", *map(str, wheels), "--version", version, *flags])


def _sdist(w):
    path = w.tmp / "vnx_orchestration-1.2.3.tar.gz"
    return path.touch() or w.run(path)


def _off_main(w):
    _git(w.origin, "checkout", "-q", "-b", "side")
    _git(w.origin, "commit", "-q", "--allow-empty", "-m", "side")
    _git(w.origin, "tag", "-f", "v1.2.3")
    return w.run(_wheel(w.tmp, _git(w.origin, "rev-parse", "HEAD")))


def _moved_tag(w):
    _git(w.origin, "commit", "-q", "--allow-empty", "-m", "later")
    _git(w.origin, "tag", "-f", "v1.2.3")
    return w.run()


def _index(answer):
    def case(w):
        w.index(answer)
        return w.run()
    return case


REFUSALS = {
    "sdist": ("wheel", _sdist),
    "two files": ("one file", lambda w: w.run("a.whl", "b.whl")),
    "other project": ("wheel name", lambda w: w.run(_wheel(w.tmp, w.commit, name="other"))),
    "other version": ("wheel name", lambda w: w.run(_wheel(w.tmp, w.commit, version="1.2.4"))),
    "no commit file": ("build commit", lambda w: w.run(_wheel(w.tmp, None))),
    "short commit": ("build commit", lambda w: w.run(_wheel(w.tmp, w.commit[:12]))),
    "two commits": ("build commit", lambda w: w.run(_wheel(w.tmp, f"{w.commit}\n{w.commit}"))),
    "tag elsewhere": ("tag", _moved_tag),
    "not on main": ("main", _off_main),
    "prerelease": ("version", lambda w: w.run(_wheel(w.tmp, w.commit, version="1.2.3rc1"), version="1.2.3rc1")),
    "renamed": ("wheel metadata", lambda w: w.run(_wheel(w.tmp, w.commit, version="1.2.4").rename(
        w.tmp / "vnx_orchestration-1.2.3-py3-none-any.whl"))),
    "fetch fails": ("tag", lambda w: _git(w.repo, "remote", "set-url", "origin", "gone") or w.run()),
    "already there": ("index", _index(b'{"releases": {"1.2.3": []}}')),
    "unreachable": ("index", _index(urllib.error.URLError("down"))),
    "not found": ("index", _index(urllib.error.HTTPError("u", 404, "no", None, None))),
    "not json": ("index", _index(b"<html>")),
    "no releases": ("index", _index(b"{}")),
    "releases null": ("index", _index(b'{"releases": null}')),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_refused_with_one_line_and_twine_never_starts(tmp_path, monkeypatch, capsys, case):
    w = World(tmp_path, monkeypatch)
    check, act = REFUSALS[case]
    code = act(w)
    error = capsys.readouterr().err.splitlines()
    assert code == 1 and len(error) == 1 and error[0].startswith(f"REFUSED {check}: ")
    assert not w.log.exists()


def test_without_upload_it_only_checks(tmp_path, monkeypatch, capsys):
    w = World(tmp_path, monkeypatch)
    assert w.run(upload=False) == 0
    out = capsys.readouterr().out
    assert [line.split(":")[0] for line in out.splitlines()[:4]] == ["OK wheel", "OK tag", "OK main", "OK index"]
    assert "-m twine upload" in out and not w.log.exists()


def test_upload_gives_twine_one_file_and_passes_its_exit_code(tmp_path, monkeypatch, capfd):
    w = World(tmp_path, monkeypatch)
    token = "made-up-" + "value-for-this-test"
    monkeypatch.setenv("TWINE_PASSWORD", token)
    wheel = _wheel(w.tmp, w.commit)
    assert w.run(wheel) == 7  # the exit code of the stand-in
    assert json.loads(w.log.read_text()) == ["upload", str(wheel.resolve())]
    assert token not in "".join(capfd.readouterr())


def test_missing_twine_is_named_before_any_check(tmp_path, monkeypatch, capsys):
    w = World(tmp_path, monkeypatch)
    monkeypatch.setattr(w.module.importlib.util, "find_spec", lambda name: None)
    assert w.run() == 1
    out = capsys.readouterr()
    assert "pip install twine" in out.err and out.out == ""
