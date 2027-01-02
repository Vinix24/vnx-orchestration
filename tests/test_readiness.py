"""The four stages of ADR-131 decision 3 and the first step after `vnx init`. No real store, provider, gh or launchctl."""
import importlib.util, json, logging, re, shlex, sqlite3, subprocess, sys  # noqa: E401
from contextlib import closing
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatch
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from vnx_cli.commands import doctor, init_cmd
import config_store_db
import provider_access

R = importlib.import_module("readiness") if importlib.util.find_spec("readiness") else None
ROOT, NOW, SECRET = Path(__file__).resolve().parent.parent, datetime(2026, 1, 9, tzinfo=timezone.utc), "sk-" + "invented" * 3
STAGES = ["installed", "project-ready", "plan-ready", "dispatch-ready"]
CHECKS = {name.replace("*", "x.db"): stage for stage, names in (R.STAGE_CHECKS if R else {}).items() for name in names}


def probe(model="opus", vendor="anthropic", age=1, **other):
    return json.dumps({"schema": "provider_probe/1", "ts": (NOW - timedelta(hours=age)).isoformat(), "project_id": "demo",
                       "vendor": vendor, "access": "subscription", "lane": "cli", "model": model, "result": "answered", "reason": None, **other})


@pytest.fixture
def ready(tmp_path, monkeypatch):
    assert R, "scripts/lib/readiness.py is not there"
    for name in ("_platform", "_contract", "_box", "_origin", "_ci_workflow"):
        monkeypatch.setattr(R, name, lambda *_: [])
    monkeypatch.setattr(R, "_needed", lambda *of: {
        "plan": [("anthropic", "opus")], "build": [R.BUILDER], "review": [("openai", "gpt-x")]}[of[3]])
    (tmp_path / ".vnx-project-id").write_text("demo\n")
    [(tmp_path / name).mkdir(parents=True) for name in ("state", ".claude/terminals/T0")]
    (tmp_path / ".claude/terminals/T0/CLAUDE.md").write_text("T0")
    with closing(sqlite3.connect(tmp_path / "state" / "runtime_coordination.db")) as conn:
        config_store_db.set_config(conn, "demo", "VNX_PROVIDER_ACCESS", json.dumps(
            {vendor: {"access": "subscription"} for vendor in ("anthropic", "openai")}), actor="test", approval_id="B-1")
    ledger = tmp_path / "state" / provider_access.LEDGER

    def run(*lines, **changed):
        ledger.write_text("\n".join(lines or (probe(), probe("sonnet"), probe("gpt-x", "openai"))))
        checks = [doctor.Check(name, *changed.get("checks", {}).get(name, ("PASS", ""))) for name in CHECKS]
        checks += [doctor.Check(name, "FAIL", "") for name in ("tool:jq", "launchd:x", "dream:job", "health:beacons")]
        return R.stages(tmp_path, tmp_path, [c for c in checks if c.name != changed.get("without")], now=NOW)
    return SimpleNamespace(run=run, root=tmp_path)


def test_red_checks_of_a_maintainer_hold_no_stage_back_and_a_look_that_fails_does(ready, monkeypatch):
    import dispatch_cli
    assert [tuple(stage) for stage in ready.run()] == [(name, "reached", ()) for name in STAGES]
    assert R.BUILDER == ("anthropic", dispatch_cli._DEFAULT_MODEL_PINS["T1"].model)
    assert {route[1:] for route in R.routes(ready.root, ready.root)} == {(False, "not_built")}
    monkeypatch.setattr(R, "_platform", lambda: 1 / 0)
    assert ready.run()[0] == ("installed", "unknown", ("platform_not_supported",)) and ready.run()[1].state == "not reached"
    adr = (ROOT / "docs/governance/decisions/ADR-131-from-install-to-first-result.md").read_text()
    rows = {row[1].strip(" `"): tuple(re.findall("`(.+?)`", row[2])) for row in (
        line.split("|") for line in adr.split("**3. Four stages")[1].splitlines()) if len(row) > 5}
    assert {name: rows[name] for name in STAGES} == R.STAGE_CHECKS


@pytest.mark.parametrize("found, state", [
    (("FAIL", ""), "not reached"), (("WARN", "", "holds"), "not reached"), (("WARN", "", "unmeasured"), "unknown"),
    (("WARN", "", "strange"), "unknown"), (("odd", ""), "unknown"), (("WARN", ""), "reached"), (None, "unknown")])
@pytest.mark.parametrize("name", CHECKS or ["none"])
def test_each_check_in_each_state(ready, name, found, state):
    stages = ready.run(checks={name: found}) if found else ready.run(without=name)
    at = STAGES.index(CHECKS[name])
    after = "reached" if state == "reached" else "not reached"
    assert [stage.state for stage in stages] == ["reached"] * at + [state] + [after] * (3 - at)
    if state != "reached":
        assert stages[at].missing == (name if found else name.replace("x.db", "*"),)
        assert R.sentence(stages[at], stages[at - 1] if at else None) == [
            "VNX is not complete on this computer.", f"This project is not set up yet: {stages[at].missing[0]}.",
            "No model can read your plan yet.", "Planning works. Building does not yet."][at]
        assert at == 3 or R.sentence(stages[3], stages[2]) == "Comes after plan-ready."


@pytest.mark.parametrize("lines, state", [
    ([" "], "unknown"), ([probe(age=169)], "unknown"), ([probe(age=-1)], "unknown"), ([probe(), "{"], "unknown"),
    ([probe(), probe(ts=None)], "unknown"), ([probe(project_id="demo-2")], "unknown"), ([probe(result=None)], "unknown"),
    ([probe(result="strange")], "unknown"), ([probe("opus-x")], "unknown"), ([probe(vendor="openai")], "unknown"),
    ([probe(), probe(result="refused", reason=SECRET)], "not reached"), (["{", probe()], "reached")])
def test_only_the_newest_fresh_answer_of_the_seat_counts(ready, lines, state):
    assert ready.run(*lines)[2] == ("plan-ready", state, () if state == "reached" else ("seat_unmeasured:anthropic/opus",))


@pytest.mark.parametrize("damage", [f"UPDATE project_config SET config_value = '{SECRET}'", "DROP TABLE project_config"])
def test_an_access_that_cannot_be_read_measures_no_seat_and_no_builder(ready, damage):
    with closing(sqlite3.connect(ready.root / "state" / "runtime_coordination.db")) as conn, conn:
        conn.execute(damage)
    stages = ready.run()
    assert [stage[1:] for stage in stages[2:]] == [
        ("unknown", ("seat_unmeasured:anthropic/opus",)),
        ("not reached", ("builder_unmeasured:anthropic/sonnet", "seat_unmeasured:openai/gpt-x"))]
    assert SECRET not in repr(stages)


def test_the_looks_of_readiness_itself(tmp_path, monkeypatch):
    import action_settings, content_class, login_notice  # noqa: E401
    wrong = R and R.Stage("project-ready", "not reached", ("contract_bad_value:kind",))
    assert R and (R.sentence(wrong), R.command(wrong)) == ("kind is wrong in .vnx/project.yml.", "${EDITOR:-vi} .vnx/project.yml")
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/x")
    for status, stage in {"good": "", "ending": "", "ended": "holds", "unseen": "unmeasured", "odd": "unmeasured"}.items():
        monkeypatch.setattr(login_notice, "measure", lambda **_: {"status": status, "line": ""})
        assert doctor._check_claude_login().stage == stage
    for mode, folder, file, expected in (("shadow", tmp_path, "good", []), ("off", tmp_path, "good", [("box_not_ready", True)]),
                                         ("on", None, "missing", [("box_not_ready", True), ("boundary_missing", True)])):
        monkeypatch.setattr(action_settings, "read", lambda *_: Mock(mode=mode, content_dir=folder))
        monkeypatch.setattr(content_class, "load_boundary", lambda: Mock(file_state=file))
        assert R._box("demo", tmp_path) == expected
    (tmp_path / ".github/workflows").mkdir(parents=True)
    for text, expected in (("name: Other", [("ci_workflow_missing", True)]), ("[", [("ci_workflow_missing", False)]), ("name: VNX CI", [])):
        (tmp_path / ".github/workflows/ci.yml").write_text(text)
        assert R._ci_workflow(tmp_path) == expected


@pytest.mark.parametrize("rows, plan, build", [
    (("single", "openai"), (), ("not_built:openai",)), (("single", "anthropic"), (), ()),
    (("single", None), ("vendors_unreadable",), ("vendors_unreadable",)), (("odd", None), ("vendors_unreadable",), ("vendors_unreadable",))])
def test_one_vendor(ready, monkeypatch, rows, plan, build):
    access = config_store_db.read_approved(ready.root / "state", "demo", "VNX_PROVIDER_ACCESS")
    monkeypatch.setattr(config_store_db, "read_approved", lambda _dir, _id, key: access if key == "VNX_PROVIDER_ACCESS" else rows[key == "VNX_SINGLE_VENDOR"])
    shown = {"vendors": "single", "single_vendor": "openai"}
    monkeypatch.setattr(R.project_contract, "read", lambda _: SimpleNamespace(shown=shown))
    assert R.shown_differences(ready.root, ready.root) == {"openai": (), "anthropic": ("single_vendor",)}.get(rows[1], ("vendors", "single_vendor"))
    assert [stage.missing for stage in ready.run()[2:]] == [plan, build]


def test_origin_and_the_login_of_gh(tmp_path, monkeypatch):
    assert R and R._origin(tmp_path)[0].name == "origin_missing:repository"
    git = lambda *args: subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)
    git("init", "-q"), git("remote", "add", "origin", "https://example.invalid/github.com/x")
    [monkeypatch.setenv(f"GIT_{who}_{what}", "a@example.invalid") for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")]
    (tmp_path / ".vnx").mkdir()
    [(tmp_path / name).write_text("x") for name in (".gitignore", ".vnx/project.yml", ".env")]
    stage = R.Stage("dispatch-ready", "not reached", ("project:git", R._origin(tmp_path)[0].name))
    subprocess.run(R.command(stage), shell=True, cwd=tmp_path, check=True, capture_output=True)  # what doctor prints, as it stands
    assert stage.missing[1] == "origin_missing:commit" and git("ls-files").stdout.split() == [b".gitignore", b".vnx/project.yml"]
    assert R._origin(tmp_path)[0].name == "origin_missing"
    git("remote", "set-url", "origin", "git@github.com:a/b.git")
    for answer, expected in ((0, []), (1, [("gh_not_logged_in", True)]), (OSError, [("gh_not_logged_in", False)])):
        gh = Mock(side_effect=answer) if answer is OSError else Mock(return_value=Mock(returncode=answer))
        monkeypatch.setattr(R, "subprocess", Mock(run=gh, SubprocessError=OSError))
        assert R._origin(tmp_path) == expected


@pytest.fixture
def machine(tmp_path):
    [(tmp_path / name).mkdir() for name in ("home", "shop", "bin")]
    for name in ("gh", "launchctl"):
        (tmp_path / "bin" / name).write_text("#!/bin/sh\nexit 1\n")
        (tmp_path / "bin" / name).chmod(0o755)
    env = {"HOME": str(tmp_path / "home"), "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "PYTHONPATH": str(ROOT)}
    return lambda *args: subprocess.run([sys.executable, "-m", "vnx_cli.main", *args], cwd=tmp_path / "shop", env=env,
                                        capture_output=True, text=True, timeout=120)


def test_an_empty_project_from_init_to_the_first_track(machine, tmp_path):
    said = (first := machine("init", "--project-id", "shop")).stdout + first.stderr
    assert first.returncode == 0 and not re.search(r"composite|migration|table|database|_coordination|schema", said, re.I), said
    contract = tmp_path / "shop" / ".vnx" / "project.yml"
    assert contract.is_file() and "project.yml" not in (tmp_path / "shop" / ".gitignore").read_text()
    contract.write_text(f"goal: {SECRET}\n")
    assert (machine("init").returncode, machine("init", "--force").returncode, contract.read_text()) == (1, 0, f"goal: {SECRET}\n")
    root_text = (tmp_path / "shop" / "CLAUDE.md").read_text()  # a file of the repository: no path of this computer in it
    assert "`cd .claude/terminals/T0 && claude`" in root_text and str(tmp_path) not in root_text
    listed = machine("horizon", "list").stdout
    (printed,) = re.findall(r"`(vnx horizon add .*)`", first.stdout)
    assert printed in listed and printed in root_text and "scripts/" not in listed
    assert machine(*shlex.split(printed)[1:]).returncode == 0 and "first-track" in machine("horizon", "list").stdout
    text, data = machine("doctor"), json.loads(machine("doctor", "--json").stdout)
    assert SECRET not in text.stdout + text.stderr + json.dumps(data)
    assert set(data) == {"project_dir", "strict", "summary", "checks", "stages"}
    assert all(set(check) == {"name", "status", "detail"} for check in data["checks"])
    assert all(any(fnmatch(check["name"], name.replace("x.db", "*")) for check in data["checks"]) for name in CHECKS)
    assert [stage["name"] for stage in data["stages"]] == STAGES and "seat_unmeasured:anthropic/opus" in data["stages"][2]["missing"]
    assert text.stdout.index("dispatch-ready") < text.stdout.index("for a maintainer") < text.stdout.index("tool:jq")
    assert contract.unlink() or (machine("init").returncode == 0 and contract.is_file())  # what doctor names for it


def test_a_failed_bootstrap_shows_what_was_held_back(capsys):
    with pytest.raises(OSError), getattr(init_cmd, "_quiet_tables")():
        print("Bootstrapping")
        logging.getLogger("coordination_db").warning("composite-keys: skipped %s — table does not exist", "t1")
        assert capsys.readouterr() == ("", "")
        raise OSError("full")
    assert capsys.readouterr().err == "Bootstrapping\n\ncomposite-keys: skipped t1 — table does not exist\n"
