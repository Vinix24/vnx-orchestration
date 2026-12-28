"""ADR-116 SG-3, "the whole chain": a standing grant as the operator and the T0 use it, with commands only.

Every step is a new process of ``bin/vnx``, started by the shim of an install, in an invented project with a home of its own.
Nothing of VNX is replaced: the switch, the role, the clock, the ledgers and the door are the real ones. The two stand-ins are
``claude`` and ``gh``, so that no model and no network is reached; ``origin`` is a folder.
"""
import json
import os
import pwd
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT, SWITCH = Path(__file__).resolve().parent.parent, "VNX_STANDING_GRANTS_ENABLED"
WHY = ("--reason", "test", "--approval-id", "B-20261228-0a1b2c3d")
PLAN = "first line\nsecond line\n"
ITEMS = [{"id": "lines", "argv": ["wc", "-l", "docs/plan.md"], "times": 1, "timeout_s": 30},
         {"id": "seconds", "argv": ["grep", "-c", "--", "second", "docs/plan.md"], "times": 1, "timeout_s": 30}]


def script(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{text}\n")
    path.chmod(0o755)


class Project:
    """The files of a real project and of the home of its user; what a command can make, a command makes."""

    def __init__(self, base):
        self.base, self.home, self.root, self.nested = base, base / "home", base / "alpha", base / "alpha/nested"
        self.state, self.starts = self.home / ".vnx-data/alpha/state", base / "starts.log"
        self.ledger, self.inbox = self.state / "standing_grants.ndjson", self.state / "operator_queue.ndjson"
        for folder in (self.home / ".vnx", self.root / "docs", self.nested, self.state.parent):
            folder.mkdir(parents=True)
        for name in ("claude", "gh"):  # each start is one line, and it fails without a word
            script(base / "bin" / name, f'echo "{name} $1 $(pwd -P)" >> "{self.starts}"\nexit 1')
        for name, real in (("python3", sys.executable), ("git", shutil.which("git"))):
            script(base / "bin" / name, f'exec "{real}" "$@"')
        self.vnx = self.home / ".vnx-system/bin/vnx"
        self.vnx.parent.mkdir(parents=True)
        shutil.copy(ROOT / "scripts/templates/vnx_shim.sh.tpl", self.vnx)
        self.vnx.chmod(0o755)
        (self.home / ".vnx-system/current").symlink_to(ROOT)
        (self.home / ".gitconfig").write_text("[user]\nname = T\nemail = t@example.invalid\n[gc]\nauto = 0\n[maintenance]\nauto = false\n")
        (self.state.parent / "mode.json").write_text('{"mode": "operator"}')
        (self.home / ".vnx/content_boundary.json").write_text('{"version": 1, "client_roots": [], "personal_roots": []}')
        (self.home / ".vnx/projects.json").write_text(json.dumps({"projects": [  # beta/t0 is the role of a folder in alpha
            {"project_id": "alpha", "path": str(self.root)}, {"project_id": "beta", "path": str(self.nested)}]}))
        (self.root / ".vnx-project-id").write_text("alpha\n")
        (self.root / "docs/plan.md").write_text(PLAN)
        for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "plan"], ["init", "-q", "--bare", "../origin.git"],
                     ["remote", "add", "origin", "../origin.git"], ["push", "-q", "origin", "main"]):
            self.run(0, "git", *args)
        self("migrate")  # makes the stores
        self("config", "set", "VNX_MSG_ENABLED", "1", "--global", *WHY)
        self("msg", "sweep", "--runner", "test")
        self("msg", "listen")
        self.switch(1)

    def run(self, code, *argv, cwd=None, **more):
        """(stdout, stderr) of one process that has to end with ``code``. It leads a group, and nothing of that group stays behind."""
        env = {"PATH": f"{self.base}/bin:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(self.home), "TMPDIR": str(self.base),
               "CLAUDE_CODE_SESSION_ID": "s-1", "CLAUDE_PID": str(os.getpid()), "CLAUDE_ROLE": "orchestrator",
               "VNX_STATE_REBUILD_TRIGGER": "0", **more}  # else the end of a dispatch starts a build that outlives the door
        live = pwd.getpwuid(os.getuid()).pw_dir
        assert not [name for name, value in env.items() if live in value.replace(str(self.base), "")]
        with subprocess.Popen(argv, cwd=cwd or self.root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, start_new_session=True) as child:
            try:
                out, err = child.communicate(timeout=60)
            finally:
                with suppress(ProcessLookupError, PermissionError):  # an empty group; macOS says EPERM when only ended ones are left
                    os.killpg(child.pid, signal.SIGKILL)
        assert child.returncode == code, f"{argv}: {child.returncode}\n{out}\n{err}"
        return out, err

    def __call__(self, *argv, code=0, **more):
        return self.run(code, str(self.vnx), *argv, **more)

    def switch(self, value):
        self("config", "set", SWITCH, str(value), *WHY)

    def lines(self, event):
        return [line for line in map(json.loads, self.ledger.read_text().splitlines()) if line["event"] == event]

    def propose(self, action, *items):
        """Propose, and read the point and the copy block where the operator reads them. (point, copy block)"""
        until = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self("grant", "propose", "--holder", "alpha/t0", "--action", action, "--scope-ref", "docs/plan.md", "--max-uses", "2",
             "--expires-at", until, *items)
        shown = re.findall(r"^  ([0-9a-f]{16})  Standing grant: may alpha/t0 do (\w+) on docs/plan\.md, 2 items, .*\n    (grant .*)$",
                           self("inbox")[0], re.M)
        assert [one[1] for one in shown] == [action]
        return shown[0][0], shown[0][2]

    def measurement(self):
        (self.base / "items.json").write_text(json.dumps(ITEMS))
        return self.propose("read_only_measurement", "--items-file", str(self.base / "items.json"))

    def answer(self, point, block, code=0):  # without --logdir the decision goes to the daily log of the checkout of VNX
        return self("inbox", "--logdir", str(self.base / "log"), "answer", point, "--quote", block, code=code)

    def grant(self, point, block):
        self("inbox", "--present", "--channel", "kickoff")
        time.sleep(1.1)  # the presentation has to be from an earlier second than the answer
        self.answer(point, block)
        return json.loads(self("grant", "accept", point, "--json")[0])["grant_id"]


@pytest.fixture
def project(tmp_path):
    return Project(tmp_path.resolve())


def use_and_revoke(project, grant, used, unused, outcome, code):
    """Run, run again, report, revoke, run after the revocation, report. The claimed and result line of the use, the first stderr."""
    since = ("grant", "report", "--since", (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d"))
    first, said = project("grant", "run", grant, "--item", used, code=code)
    after, starts = project.ledger.read_bytes(), project.starts.read_bytes() if project.starts.exists() else b""
    assert f"{grant} {used}#1 {outcome}, " in first and project("grant", "run", grant, "--item", used, code=code)[0] == first
    assert project.ledger.read_bytes() == after
    (claimed,), (result,) = project.lines("claimed"), project.lines("use_result")
    report = project(*since)[0]
    assert report.splitlines() == [f"{claimed['ts']} alpha/t0 {project.lines('proposed')[0]['proposal']['action']} {used} {grant}#1 "
                                   f"{outcome} {result['reference']}", "used 1 times"]
    project("grant", "revoke", grant, "--reason", "no longer needed")
    revoked = project.ledger.read_bytes()
    out, err = project("grant", "run", grant, "--item", unused, code=3)
    assert (out, err.split()[0]) == ("", "revoked")
    assert project("grant", "run", grant, "--item", used, code=code)[0] == first  # ADR-116, decision 3: also after a revocation
    assert project(*since)[0] == report and project.ledger.read_bytes() == revoked
    assert (project.starts.read_bytes() if project.starts.exists() else b"") == starts
    return claimed, result, said


def test_the_chain_of_a_measurement(project):
    grant = project.grant(*project.measurement())
    _, result, _ = use_and_revoke(project, grant, "lines", "seconds", "done", 0)
    (output,) = (project.state / "standing_grants_output").iterdir()
    assert (result["exit_code"], result["reference"]) == (0, f"standing_grants_output/{output.name}")
    assert output.read_text().split() == ["2", "docs/plan.md"] and output.stat().st_mode & 0o777 == 0o600


def test_the_chain_of_a_plan_task(project):
    """The door is the real one. It starts the stand-in worker, which fails, so the door ends with exit 1. ``failed`` and exit 7
    are therefore the right outcome here: ``done`` would need a model and a pull request. Only macOS with ``sandbox-exec`` starts
    that worker: elsewhere the door refuses the start, because a builder never runs without its sandbox (ADR-100)."""
    project("objective", "add", "trk-1", "A track", "the plan has a third line", "--plan-scope", "light")
    (project.base / "task.md").write_text("Add a third line to docs/plan.md.\n")
    tasks = []
    for title in ("one", "two"):
        out, _ = project("deliverable", "add", "--objective", "trk-1", "--output-kind", "pr", "--title", title)
        tasks += re.findall(r"^Deliverable created: (dlv-[0-9a-f]+)$", out, re.M)
        project("dispatch", "stage", "--instruction", str(project.base / "task.md"), "--dispatch-id", tasks[-1],
                "--role", "backend-developer", "--slot", "T1", "--track", "trk-1")
    used, unused = tasks
    grant = project.grant(*project.propose("next_plan_task", "--item", used, "--item", unused))
    claimed, result, said = use_and_revoke(project, grant, used, unused, "failed", 7)
    assert (result["reason"], result["exit_code"], result["reference"]) == ("door_failed", 1, f"dispatch:{used}")
    workers = [line for line in project.starts.read_text().splitlines() if line.startswith("claude -p ")]
    receipts = map(json.loads, (project.state / "t0_receipts.ndjson").read_text().splitlines())
    (cost_source,) = [one["cost_source"] for one in receipts if one["event_type"] == "dispatch_governed"]
    if sys.platform == "darwin" and os.path.exists("/usr/bin/sandbox-exec"):  # the condition of `claude_sandbox._probe_sandbox`
        assert len(workers) == 1 and workers[0].endswith(f"/dispatch-{used}")
        assert cost_source != "unavailable:spawn_refused" and "lane_unsandboxed" not in said
    else:  # the receipt says that no process started, and only the door's stderr says why
        assert (workers, cost_source) == ([], "unavailable:spawn_refused")
        assert "deliver() failed for ephemeral \u2014 lane_unsandboxed: needs macOS" in said
    with sqlite3.connect(project.state / "runtime_coordination.db") as conn:
        states = dict(conn.execute("SELECT dispatch_id, state FROM dispatches"))
        events = conn.execute("SELECT event_type, entity_id, actor, metadata_json FROM coordination_events WHERE event_type IN "
                              "('deliverable_promoted', 'dispatch_claimed', 'dispatch_failed_delivery') ORDER BY id").fetchall()
    conn.close()
    assert states == {used: "failed_delivery", unused: "proposed"}
    assert [one[:3] for one in events] == [("deliverable_promoted", used, "t0"), ("dispatch_claimed", used, "door"),
                                           ("dispatch_failed_delivery", used, "lifecycle")]
    assert json.loads(events[0][3])["standing_grant"] == {"grant_id": grant, "execution": claimed["execution"]}


def test_off_is_off_and_no_variable_of_the_caller_turns_it_on(project):
    grant = project.grant(*project.measurement())
    project.switch(0)
    before, run = project.ledger.read_bytes(), ("grant", "run", grant, "--item", "lines")
    for more in ({}, {SWITCH: "1"}, {"VNX_OVERRIDE_STANDING_GRANTS_ENABLED": "1"}, {SWITCH: "1", "VNX_OVERRIDE_STANDING_GRANTS_ENABLED": "1"}):
        out, err = project(*run, code=6, **more)
        assert (out, err.split()[0], project.ledger.read_bytes()) == ("", "disabled", before)
    report = project("grant", "report", "--since", datetime.now().strftime("%Y-%m-%d"))[0].splitlines()
    assert (report[0].startswith("standing grants are off"), report[1:]) == (True, ["used 0 times"])
    project.switch(1)
    project(*run)  # so it was the switch that refused


def test_an_answer_that_was_not_presented_gives_no_grant(project):
    point, block = project.measurement()
    project("inbox", "--present")  # the channel is `cli`: only the agent saw it
    assert "presented to the operator" in project.answer(point, block, code=2)[1]
    before = project.ledger.read_bytes()
    assert project("grant", "accept", point, code=2)[1].split()[0] == "not_answered"
    stamp = (datetime.now(timezone.utc) + timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with project.inbox.open("a") as file:  # an agent that writes the answer past the command
        file.write(json.dumps({"citaat": block, "kind": "answer", "point_id": point, "project_id": "alpha", "ts": stamp,
                               "vastgelegd_door": "T0"}) + "\n")
    out, err = project("grant", "accept", point, code=2)
    assert (out, err.split()[0], project.ledger.read_bytes()) == ("", "not_presented", before)


def test_the_folder_of_another_role_cannot_use_the_grant(project):
    grant = project.grant(*project.measurement())
    before, run = project.ledger.read_bytes(), ("grant", "run", grant, "--item", "lines")
    other = {"cwd": project.nested, "CLAUDE_CODE_SESSION_ID": "s-2"}
    assert project(*run, code=3, cwd=project.nested)[1].split()[0] == "role_unknown"  # this session holds alpha/t0, not beta/t0
    project("msg", "listen", **other)
    assert project(*run, code=3, **other)[1].split()[0] == "wrong_role" and project.ledger.read_bytes() == before
    project(*run)  # so it was the folder that refused
