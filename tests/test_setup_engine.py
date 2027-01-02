"""The engine of ``vnx setup`` (ADR-131, O8 part a): the real steps on a project in ``tmp_path``, no launchctl, no model."""
import importlib.util
import json
import logging
import re
import shutil
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from vnx_cli.commands import init_cmd, setup_cmd

E = importlib.import_module("setup_engine") if importlib.util.find_spec("setup_engine") else None
NOW, SECRET = datetime(2026, 1, 1, tzinfo=timezone.utc), "sk-" + "invented" * 3
GOOD = {"goal": "Sell tea", "done_when": "an order is paid\n\nthe tests pass", "kind": "code", "test_command": "pytest",
        "ends_in": "local_merge"}
STEPS = ["bootstraps", "contract", "orchestrator"]
LEFT_OUT = re.compile(rb"\d{4}-\d\d-\d\dT[\d:.]+(\+00:00|Z)")  # a time
Killed = type("Killed", (BaseException,), {})


@pytest.fixture
def shop(tmp_path, temp_lock_home, monkeypatch, capsys):
    assert E, "scripts/lib/setup_engine.py is not there"
    monkeypatch.setattr(E, "_ROW", tuple(row for row in E._ROW if row.id in STEPS))  # the settings: test_setup_settings.py
    monkeypatch.setattr(init_cmd, "_install_launchd_agent", lambda *_, **__: False)
    monkeypatch.chdir(tmp_path)  # not the project: a step that looks at the folder of the caller goes wrong here
    project, data, said = tmp_path / "my shop", tmp_path / "_vnx_test_data", []

    def run(retry=None, say=said.append, **answers):
        try:
            return E.run(project, face="terminal", answers=answers, retry=retry, clock=lambda: NOW, say=say)
        except E.SetupRefused as exc:
            return f"{exc.code}:{exc.field}"

    def status():
        capsys.readouterr()
        setup_cmd.vnx_setup_status(SimpleNamespace(project_dir=project, json=False))
        return capsys.readouterr().out

    def files(*roots):
        return {str(path): LEFT_OUT.sub(b"", path.read_bytes()) for root in roots or (project, temp_lock_home)
                for path in root.rglob("*") if path.is_file()}
    states = lambda: {row.step: row.state for row in E.setup_steps.read_rows(data / "state", "my-shop")}  # noqa: E731
    return SimpleNamespace(run=run, states=states, status=status, files=files, project=project, data=data, said=said,
                           home=temp_lock_home)


def test_a_new_project_from_nothing_and_once_more(shop):
    end = shop.run(**GOOD)
    assert shop.states() == dict.fromkeys(STEPS, "done") and end.open_steps == ()
    assert end.stages == E.readiness.measure(shop.project, shop.data, now=NOW)
    assert [stage.state for stage in end.stages[:2]] == ["reached", "reached"]
    assert end.command == f"cd '{shop.project}/.claude/terminals/T0' && claude" and end.command in shop.said[-1]
    assert E.project_contract.read(shop.project).done_when == ["an order is paid", "the tests pass"]
    assert "_vnx_meta" in json.loads((shop.project / ".claude/settings.json").read_text())  # the merge was in this project
    assert [path.name for path in (shop.project / ".claude/terminals").iterdir()] == ["T0"]
    before, ledger = shop.files(), (shop.data / "state/setup_steps.ndjson").read_bytes()
    assert E.questions(shop.project, {}) == () and shop.run() == end  # a step that is done asks nothing
    assert shop.files() == before and (shop.data / "state/setup_steps.ndjson").read_bytes() == ledger


@pytest.mark.parametrize("step, gone", [
    ("bootstraps", ".claude/terminals/T0"), ("bootstraps", ".claude/skills"), ("bootstraps", ".claude/hooks"),
    ("bootstraps", ".claude/settings.json"), ("contract", ".vnx/project.yml"), ("orchestrator", ".claude/terminals/T0/CLAUDE.md")])
def test_what_a_finished_step_made_is_made_again(shop, step, gone):
    end, path, maker = shop.run(**GOOD), shop.project / gone, "contract" if step == "contract" else "bootstraps"
    before = shop.files(shop.project).keys()  # the names: init and this step have a template each
    shutil.rmtree(path) if path.is_dir() else path.unlink()
    if step == "contract":
        assert [one.name for one in E.questions(shop.project, {})] == ["goal", "done_when", "kind"]
        assert shop.run() == "answer_missing:contract.goal"
    assert shop.run(**GOOD if step == "contract" else {}) == end and shop.files(shop.project).keys() == before
    assert f"{maker}: this step was done, but what it made is gone" in "\n".join(shop.said)
    assert [row.step for row in E.setup_steps.read_rows(shop.data / "state", "my-shop")[6:]] == [maker] * 2  # no other ran


def test_retry_runs_a_step_that_is_done_and_a_missing_command_is_named(shop, monkeypatch):
    shop.run(**GOOD)
    assert shop.run(retry="contract").command and "contract: done" in shop.said
    assert len(E.setup_steps.read_rows(shop.data / "state", "my-shop")) == 8
    measure, role = E._measure, shop.project / ".claude/terminals/T0/CLAUDE.md"
    monkeypatch.setattr(E, "_measure", lambda *args: (measure(*args), role.unlink())[0])  # gone after the last step
    assert shop.run().command is None and f"Every step is done, but {role} is not there" in shop.said[-1]


@pytest.mark.parametrize("text, code", [("goal: 7", "contract_key_missing"), ("[", "contract_unreadable")])
def test_a_finished_contract_that_the_user_broke_is_named_and_kept(shop, text, code):
    shop.run(**GOOD)
    (path := shop.project / E.project_contract.FILE).write_text(text)
    assert shop.run().open_steps[0][:3:2] == ("contract", code) and path.read_text() == text
    assert f"gone or changed ({code})" in "".join(shop.said) and shop.said[-1].startswith("Setup stopped here, at contract.")


def test_the_three_folders_stay_readable_and_a_secret_behind_them_does_not(tmp_path, monkeypatch):
    project, data, engine = (tmp_path / f"klanten/2027-website-vernieuwing-van-de-winkel/{name}" for name in ("p", "p/data", "e"))
    monkeypatch.setattr(E._engine, "resolve_data_root", lambda _: data)
    monkeypatch.setattr(E._engine, "engine_root", lambda: engine)
    voice, opaque, name = E._Voice((said := []).append, lambda: NOW, project), "Ab1" * 14, "TOKEN"
    for folder in project, data, engine:
        assert voice.tell(f"at: {folder}\nfile: {folder}/.claude/x") or said[-2:] == [f"at: {folder}", f"file: {folder}/.claude/x"]
        for hidden in f"{folder}{SECRET}", f"{folder}/{SECRET}.txt", f"at: {folder}/{opaque}", f"{name}={folder}/hunter2":
            voice.tell(hidden)
            assert "<secret>" in said[-1] and not re.search(f"{SECRET}|{opaque}|hunter2", said[-1])
    voice.tell(f"at: {tmp_path}/klanten/2027-website-vernieuwing-van-de-winkel/other")
    assert said[-1] == "at: <secret>"  # no other folder


@pytest.mark.parametrize("step", STEPS)
def test_killed_in_each_step_the_next_run_ends_the_same(shop, monkeypatch, step):
    shop.run(**GOOD)
    whole, write = shop.files(), E.setup_steps.Run._write
    for before_act in True, False:
        [shutil.rmtree(folder) for folder in (shop.project, shop.data, shop.home)]
        shop.home.mkdir(), shop.data.mkdir()

        def dies(self, name, digest, attempt, result):
            if name == step and result.state != "stored":
                raise Killed  # the step acted, and its end is not on disk
            row = write(self, name, digest, attempt, result)
            if name == step and before_act:
                raise Killed
            return row
        with monkeypatch.context() as patch, pytest.raises(Killed):
            patch.setattr(E.setup_steps.Run, "_write", dies)
            shop.run(**GOOD)
        assert shop.status().startswith(f"{step}: nobody knows")
        assert shop.run(**GOOD).open_steps == () and shop.states() == dict.fromkeys(STEPS, "done")
        assert shop.files() == whole


def test_a_step_that_fails_twice_waits_and_only_its_own_retry_starts_it(shop):
    bad = {**GOOD, "goal": SECRET}
    assert [shop.run(**bad).open_steps[0][:3] for _ in "12"] == [
        ("contract", "failed", "contract_holds_secret")] * 2 and "orchestrator" not in shop.states()
    for other in {}, {"retry": "bootstraps"}:
        assert shop.run(**other, **GOOD) == "needs_person:contract"
    assert shop.run(retry="orchestrator", **GOOD) == "step_unknown:orchestrator"
    assert shop.run(retry="contract", **GOOD).open_steps == ()
    kept = b"".join(path.read_bytes() for path in shop.data.rglob("*") if path.is_file())
    assert SECRET.encode() not in kept and SECRET not in "".join(shop.said)


def test_a_missing_answer_leaves_no_line_and_the_next_call_goes_on(shop):
    names = lambda **answers: [one.name for one in E.questions(shop.project, answers)]  # noqa: E731
    assert names() == ["goal", "done_when", "kind"] and shop.run() == "answer_missing:contract.goal"
    assert shop.states() == {"bootstraps": "done"} and E.project_contract.is_empty(shop.project)
    for name in GOOD:
        for nothing in (None, "", " ", *(["other"] if name in ("kind", "ends_in") else [])):
            assert names(**{**GOOD, name: nothing}) == [name]
            assert shop.run(**{**GOOD, name: nothing}) == f"answer_missing:contract.{name}"
    asked = E.questions(shop.project, {"kind": "business"})
    assert [one.name for one in asked] == ["goal", "done_when", "ends_in"] and asked[2].choices == ("document", "approval_box")
    assert shop.run(**GOOD).open_steps == () and list(shop.states()) == STEPS
    assert (shop.data / "state/setup_steps.ndjson").read_text().count("bootstraps") == 2  # no other answer starts it again


@pytest.mark.parametrize("where, name", [("vnx_cli.commands.init_cmd", "_claim_identity"), ("vnx_init", "bootstrap_terminals")])
def test_of_two_runs_at_once_one_works(shop, monkeypatch, where, name):  # inside init, and inside a step
    module, others = importlib.import_module(where), []
    real = getattr(module, name)
    monkeypatch.setattr(module, name, lambda *args, **more: others.append(shop.run(**GOOD)) or real(*args, **more))
    end = shop.run(**GOOD)
    assert end.open_steps == () and len(others) == 1 and others[0].startswith("run_active:")


def test_the_files_of_an_existing_project_stay_as_they_are(shop):
    import vnx_init
    block = f"{vnx_init._BOOTSTRAP_START}\nrules\n{vnx_init._BOOTSTRAP_END}\n"
    own = {"CLAUDE.md": block, "AGENTS.md": "mine", ".claude/settings.json": '{"hooks":{}}', ".claude/hooks/sessionstart.sh": "mine",
           ".claude/skills/debugger/SKILL.md": "mine", ".claude/terminals/T0/CLAUDE.md": "mine"}
    for name, text in own.items():
        (shop.project / name).parent.mkdir(parents=True, exist_ok=True) or (shop.project / name).write_text(text)
    E.project_contract.write_new(shop.project, {**GOOD, "done_when": ["x"]})
    before = shop.files(shop.project)
    assert E.questions(shop.project, {}) == () and shop.run().open_steps == ()
    assert shop.states() == dict.fromkeys(STEPS, "done") and before.items() <= shop.files(shop.project).items()


@pytest.mark.parametrize("rsync", [True, False])
@pytest.mark.parametrize("place, harness", [(".claude", ""), (".agents", ",codex"), (".gemini", ",gemini")])
def test_an_own_file_in_a_shipped_skill_folder_stays_and_is_named(shop, monkeypatch, place, harness, rsync):
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *more, **other: which(name, *more, **other) if rsync or name != "rsync" else None)
    monkeypatch.setenv("VNX_PROJECT_HARNESSES", "claude" + harness)
    (own := shop.project / place / "skills/debugger/notes/mine.md").parent.mkdir(parents=True)
    own.write_bytes(b"mine\r\n\xff")  # and no skills.yaml
    shop.run(), shop.run()
    assert shop.states() == {"bootstraps": "done"}
    assert shop.files(shop.project / ".claude/skills", shop.project / place / "skills") == {str(own): b"mine\r\n\xff"}
    assert shop.said.count(f"skills: this project has files of its own here ({place}/skills/debugger/notes/mine.md). "
                           "They stay as they are, and nothing is added.") == 2  # once in each run


def test_what_the_project_only_changed_is_silent(shop):
    shop.run()
    for name in ".claude/skills/debugger/SKILL.md", ".claude/skills/debugger/mine.md", ".claude/hooks/sessionstart.sh":
        (shop.project / name).write_text("mine")
    before = shop.files(shop.project)
    shop.run(), shop.run(retry="bootstraps")
    (skills := shop.project / ".claude/skills").rename(shop.project / "elsewhere") and skills.symlink_to("../elsewhere")
    shop.run()
    assert "of its own" not in "".join(shop.said) and before.items() - shop.files(shop.project).items() == {
        (name, text) for name, text in before.items() if "/.claude/skills/" in name}
    (shop.project / "elsewhere/skills.yaml").unlink()
    shop.run()
    assert "skills: this project has files of its own here (.claude/skills)." in "".join(shop.said)


def test_a_skill_of_the_project_itself_does_not_stop_the_shipped_ones(shop, monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_HARNESSES", "claude,codex")
    own = [shop.project / name for name in (".claude/skills/my-skill/SKILL.md", ".agents/skills/my-skill/SKILL.md",
                                            ".gemini/skills/debugger/SKILL.md")]  # gemini is not declared: no refresh there
    for path in own:
        path.parent.mkdir(parents=True)
        path.write_text("mine")
    shop.run()
    whole = shop.files(shop.project)
    for gone in ".claude/skills/skills.yaml", ".claude/skills/debugger/SKILL.md", ".agents/skills/debugger/SKILL.md":
        (shop.project / gone).unlink()
        shop.run()
        assert shop.files(shop.project) == whole and {path.read_text() for path in own} == {"mine"}


@pytest.mark.parametrize("fault, named", [("harness", "HarnessesUnreadable"), ("folder", "PermissionError")])
def test_skills_that_cannot_be_judged_are_not_refreshed(shop, monkeypatch, fault, named):
    (folder := shop.project / ".claude/skills/debugger/own").mkdir(parents=True)
    (folder / "mine.md").write_text("mine")
    monkeypatch.setenv("VNX_PROJECT_HARNESSES", "codex" if fault == "harness" else "claude")
    folder.chmod(0o755 if fault == "harness" else 0)
    end = shop.run()
    folder.chmod(0o755)
    assert end.open_steps[0][:2] == ("bootstraps", "unknown") and named in "".join(shop.said)
    assert shop.files(shop.project / ".claude/skills") == {str(folder / "mine.md"): b"mine"}


def test_the_other_work_replaces_no_file_of_the_project_either(shop):
    import vnx_init
    shop.run()
    block = f"{vnx_init._BOOTSTRAP_START}\nrules\n"
    own = {"CLAUDE.md": block + vnx_init._BOOTSTRAP_END, "AGENTS.md": block + "mine",  # a copy without the end mark
           ".claude/terminals/T0/.mcp.json": '{"mcpServers": {}, "mine": 1}', ".vnx/worker_permissions.yaml": "# mine\nprofiles: {}\n"}
    for name, text in own.items():
        (shop.project / name).write_text(text)
    for gone in ".claude/terminals/T0/CLAUDE.md", ".claude/settings.json":  # and there is no GEMINI.md
        (shop.project / gone).unlink()
    shop.run(retry="bootstraps"), shop.run()
    assert {name: (shop.project / name).read_text() for name in own} == own
    for name in "terminals", "hooks", "tri_files":
        assert shop.said.count(f"{name}: this project has files of its own here. They stay as they are, and nothing is added.") == 2


@pytest.mark.parametrize("change", ["one character", "unreadable"])
def test_only_the_untouched_empty_contract_is_filled(shop, change):
    path = shop.project / E.project_contract.FILE
    shop.run()
    text = path.read_text().replace("goal: ''", "goal: 'x'")
    path.write_text(text) and path.chmod(0 if change == "unreadable" else 0o644)
    end = shop.run(**GOOD)
    path.chmod(0o600)
    assert end.open_steps[0].reason == ("contract_unreadable" if change == "unreadable" else "contract_bad_value")
    assert path.read_text() == text and end.command is None


def test_a_secret_in_what_a_step_says_reaches_nobody(shop, monkeypatch):
    import vnx_init
    init, pem = init_cmd.vnx_init, "-----{} KEY-----\nhiddenline\n-----{} KEY-----".format("BEGIN", "END")
    monkeypatch.setattr(init_cmd, "vnx_init", lambda args: print(f"\x1b[32m{SECRET}\x1b[0m {pem}") or init(args))

    def breaks(*_, **__):
        raise RuntimeError("no luck with " + SECRET)
    monkeypatch.setattr(vnx_init, "bootstrap_terminals", breaks)
    monkeypatch.setattr(logging.root, "handlers", [])
    assert shop.run(**GOOD).open_steps[0][:2] == ("bootstraps", "unknown") and not logging.root.handlers
    log = (shop.data / "logs/setup.log").read_text()
    for text in "\n".join(shop.said), log:
        assert "RuntimeError: no luck with <secret>" in text and ("VNX project initialised." in text) == (text is log)  # it went well: no line for the user
    for path in shop.data.rglob("*"):
        assert not path.is_file() or not re.search(f"{SECRET}|hiddenline".encode(), path.read_bytes()), path


@pytest.mark.parametrize("found, code", [
    (("platform_not_supported",), "platform_not_supported:None"), (("tool:git",), "prerequisite_missing:tool:git"),
    ((), "prerequisite_missing:installed"), (None, "prerequisite_missing:readiness")])
def test_a_computer_that_is_not_ready_starts_nothing(shop, monkeypatch, found, code):
    for state in "not reached", "unknown", None:
        answer = lambda *_, **__: 1 / 0 if found is None else [E.readiness.Stage("installed", state, found)]  # noqa: E731, B023
        monkeypatch.setattr(E.readiness, "measure", answer)
        assert shop.run(**GOOD) == code and not shop.project.exists()
    assert ("WSL2 is needed" in "".join(shop.said)) == code.startswith("platform")


def test_an_answer_of_init_that_is_no_proof(shop, monkeypatch):
    for answer in 1, None, True, 0:  # 0 without the file that init ends with
        monkeypatch.setattr(init_cmd, "vnx_init", lambda args: print("because") or answer)  # noqa: B023
        assert shop.run(**GOOD) == "init_failed:None" and shop.said.pop() == "because"
