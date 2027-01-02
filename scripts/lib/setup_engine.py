"""The engine of ``vnx setup`` (ADR-131, decision 1): the row of steps, run up to where a person is needed, and from
there the next time. It holds no step of its own: each row calls the function that exists, and only when that function
makes something and overwrites nothing. What a step says is masked before the user or ``logs/setup.log`` gets it."""
from __future__ import annotations

import contextlib
import filecmp
import fcntl
import io
import json
import os
import re
import shlex
import sys
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict, Iterator, List, Mapping, Optional, Tuple

import project_contract
import readiness
import secret_patterns
import setup_settings as settings
import setup_steps
from atomic_io import atomic_write_text
from setup_steps import Question, SetupRefused, StepContext, StepResult
from vnx_paths import refuse_real_central_store_write_under_test_runner

sys.path.append(str(Path(__file__).resolve().parents[2]))  # a checkout: the package stands beside `scripts/`
from vnx_cli import _engine  # noqa: E402

SetupResult = namedtuple("SetupResult", "stages open_steps command")
# ``names``: the only answers the step sees, because another answer starts a step again. ``needs`` gives its open questions.
_Row = namedtuple("_Row", "id act measure names needs", defaults=((), lambda project, answers: ()))
_COLOUR = re.compile(r"\x1b\[[0-9;]*m")  # a colour code glued to a secret hides where the secret begins
# Two lines that tell a user nothing, for the log alone: a project that is new has no database or no table yet.
_LOG_ONLY = re.compile(r"config_runtime: no runtime_coordination\.db under state_dir=|doctor: runtime_schema_version query failed: no such table")
_T0 = Path(".claude", "terminals", "T0")
_ORDINARY = ("It knows your plan and starts the builders. An agent that you start in the project folder is an ordinary agent: "
             "it does not know the plan and starts no builders.")


class _Voice:
    """The one way out for text: masked as a whole, so that a secret over more lines goes too, then line by line."""
    def __init__(self, say: Callable[[str], None], clock, project: Path):
        self._say, self._clock, self._project, self._log, self._waiting = say, clock, project, None, []

    def open_log(self, project: Path) -> None:
        """The log stands in the data folder, which ``init`` makes: until then the lines wait, and no folder is made."""
        if (project / _engine.PROJECT_FILE_NAME).is_file() and (data_root := self.hear(_engine.resolve_data_root, project)).is_dir():
            self._log = data_root / "logs" / "setup.log"
            self.tell(f"The log of the setup: {self._log}")

    def _masked(self, text: str) -> str:
        """Masked, but for three folders, whose long path can look like a secret. A mark stands for each: characters that a
        secret can have, and a slash at the end, so that a secret behind it is still found; then the whole word goes."""
        known, marks = {str(self._project), str(_engine.engine_root())}, []
        # vnx-silent-except: a data folder that cannot be resolved is masked as before
        with contextlib.suppress(Exception), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            known.add(str(_engine.resolve_data_root(self._project)))
        for folder in sorted(known, reverse=True):  # a folder in another one comes before it
            if (mark := f"/+{len(marks)}+/") not in text:
                text, marks = text.replace(folder, mark), [(mark, folder), *marks]
        text = secret_patterns.mask(text)
        for mark, folder in marks:
            text = text.replace(mark, folder)
        return text

    def tell(self, text: str, screen: bool = True) -> None:
        lines = [line for line in self._masked(_COLOUR.sub("", text)).splitlines() if line.strip()]
        self._waiting += [f"{self._clock().isoformat()} {line}\n" for line in lines]
        if self._log and self._waiting:
            refuse_real_central_store_write_under_test_runner(self._log)
            try:
                self._log.parent.mkdir(exist_ok=True)
                with self._log.open("a", encoding="utf-8") as log:
                    log.writelines(self._waiting)
            except OSError as exc:  # the step itself went on: the user hears that the log did not
                lines.append(f"logs/setup.log cannot be written ({type(exc).__name__}).")
            self._waiting = []
        for line in lines:
            if screen and not _LOG_ONLY.match(line):
                self._say(line)

    def hear(self, call: Callable, *args, well: Callable = lambda got: False):
        """Call it, and tell what it printed and the text of its exception, also when it does not come back.
        When its result is ``well``, the log alone gets its stdout, a report; its stderr is always for the user too."""
        said, warned, screen = io.StringIO(), io.StringIO(), True
        try:
            with contextlib.redirect_stdout(said), contextlib.redirect_stderr(warned):
                got = call(*args)
            screen = not well(got)
            return got
        except Exception as exc:
            warned.write(f"\n{type(exc).__name__}: {exc}")
            raise
        finally:
            self.tell(said.getvalue(), screen)
            self.tell(warned.getvalue())


def _measure(project: Path, voice: _Voice, clock) -> Tuple[readiness.Stage, ...]:
    try:
        return voice.hear(lambda: readiness.measure(project, _engine.resolve_data_root(project), now=clock()))
    except Exception:  # vnx-silent-except: not silent, its text is told and every stage is unknown, which is not reached
        return tuple(readiness.Stage(name, "unknown", ("readiness",)) for name in readiness.STAGE_CHECKS)


def _go_on(stage: readiness.Stage) -> str:
    return f"Missing: {', '.join(stage.missing)}. Go on with: {readiness.command(stage) or 'vnx doctor'}"


def _tell_stages(stages: Tuple[readiness.Stage, ...], routes: Tuple[readiness.Route, ...], voice: _Voice) -> None:
    for before, stage in zip((None, *stages), stages):
        voice.tell(f"[{stage.state}] {stage.name}  {readiness.sentence(stage, before)}".rstrip())
        if stage.state != readiness.REACHED and (before is None or before.state == readiness.REACHED):  # only the first
            voice.tell(f"  {_go_on(stage)}")
    voice.tell("Not offered: " + ", ".join(f"{route.name} ({route.reason})" for route in routes if not route.offered))


def _installed(project: Path, voice: _Voice, clock) -> None:
    stage = _measure(project, voice, clock)[0]
    if stage.state == readiness.REACHED:
        return
    stage = stage._replace(missing=stage.missing or ("installed",))  # without a name it is not ready either
    voice.tell(readiness.sentence(stage))
    if "platform_not_supported" in stage.missing:
        voice.tell("VNX runs on macOS, on Linux and, on Windows, on WSL2. WSL1 is not enough: WSL2 is needed.")
        raise SetupRefused("platform_not_supported")
    voice.tell(_go_on(stage))
    raise SetupRefused("prerequisite_missing", stage.missing[0])


def _init(project: Path, voice: _Voice) -> None:
    """The init of the pip command. Its lock is on the project folder itself: ``setup.lock`` has no place yet."""
    pin = project / ".vnx-version"
    if pin.exists():
        return
    from vnx_cli.commands import init_cmd
    args, folder = SimpleNamespace(project_dir=str(project)), None
    try:
        voice.hear(lambda: project.mkdir(parents=True, exist_ok=True))
        folder = os.open(project, os.O_RDONLY)
        fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code = 0 if pin.exists() else voice.hear(init_cmd.vnx_init, args, well=lambda code: type(code) is int and code == 0 and pin.exists())
    except BlockingIOError:
        raise SetupRefused("run_active", "unknown since unknown") from None
    except Exception:  # its text is told already, and can hold a secret
        code = None
    finally:
        if folder is not None:
            os.close(folder)
    if type(code) is not int or code != 0 or not pin.exists():
        raise SetupRefused("init_failed")
    voice.tell("init: done")


def _unshipped(path: Path, shipped: Path) -> Iterator[Path]:
    """Each file or link at ``path`` that is not the shipped one. A folder that cannot be read raises: its files are unknown."""
    if path.is_dir() and not path.is_symlink():
        for one in sorted(path.iterdir()):
            if one.name != "__pycache__":
                yield from _unshipped(one, shipped / one.name)
    elif os.path.lexists(path) and (
            path.is_symlink() or not shipped.is_file() or not filecmp.cmp(shipped, path, shallow=False)):
        yield path


def _skill_files(project: Path, home: Path, state_dir: Path) -> Tuple[List[Path], bool]:
    """What the refresh would overwrite or delete, in each place it writes to, and whether something shipped is absent.
    It replaces a shipped skill folder as a whole; a folder with another name it never touches."""
    import project_harnesses
    import vnx_init
    names, folders = project_harnesses.declared_in(project, str(state_dir)), list(vnx_init.iter_skill_dirs(home / "skills"))
    own: List[Path] = []
    absent = not folders
    for harness, place in ("claude", ".claude"), ("codex", ".agents"), ("gemini", ".gemini"):
        target = project / place / "skills"
        if harness in names and target.is_symlink():  # over a link the refresh would put a folder
            own.append(target)
        if harness in names:
            absent |= not all((target / name).is_file() for name in vnx_init.SKILLS_REGISTRY_FILES)
            for folder in folders:
                if not vnx_init.is_opted_out(target / folder.name):
                    own += () if target.is_symlink() else _unshipped(target / folder.name, folder)
                    absent |= any(path.is_file() and "__pycache__" not in path.parts and
                                  not (target / path.relative_to(home / "skills")).is_file() for path in folder.rglob("*"))
    return own, absent


def _skills(project: Path, home: Path, state_dir: Path) -> str:
    own, absent = _skill_files(project, home, state_dir)
    return "there" if not absent else "keep" if own else "make"


def _terminals(project: Path) -> str:
    """Without a role file the function also rewrites ``.mcp.json``, and keeps only the servers of a file it can read."""
    role, mcp = (project / _T0 / name for name in ("CLAUDE.md", ".mcp.json"))
    if role.is_file() and mcp.is_file():
        return "there"
    if not os.path.lexists(mcp):
        return "make"
    found = None
    with contextlib.suppress(ValueError):  # vnx-silent-except: not JSON, so not ours: ``keep``, which the user reads
        found = None if mcp.is_symlink() else json.loads(mcp.read_bytes())
    return "make" if isinstance(found, dict) and [*found] == ["mcpServers"] and isinstance(found["mcpServers"], dict) else "keep"


def _hooks(project: Path, home: Path) -> str:
    """``make`` only while ``settings.json`` is absent or what ``init`` wrote: the merge rewrites the whole file,
    and ``worker_permissions.yaml`` too, which only the project itself makes.
    ``copy``: the settings start our script already and it is gone, so only the script comes back."""
    from vnx_cli.commands import init_cmd
    settings = project / ".claude" / "settings.json"
    script, permissions = project / ".claude" / "hooks" / "sessionstart.sh", project / ".vnx" / "worker_permissions.yaml"
    hook = "keep" if [*_unshipped(script, home / "hooks" / script.name)] else "there" if script.is_file() else "make"
    fresh = [init_cmd._render_template(init_cmd._templates_root(name) / "settings.json.j2", {"engine_root": str(home)})
             for name in sorted(init_cmd._VALID_TEMPLATES)]
    if hook != "keep" and not os.path.lexists(permissions) and (
            not os.path.lexists(settings) or settings.read_bytes() in [text.encode() for text in fresh]):
        return "make"
    if hook == "make" and os.path.lexists(settings) and b"/.claude/hooks/sessionstart.sh" in settings.read_bytes():
        return "copy"
    return "there" if script.is_file() and os.path.lexists(settings) else "keep"


def _tri_files(project: Path, home: Path) -> str:
    """The copies of the block in ``CLAUDE.md``; over a copy without that block the function would write."""
    import vnx_init
    text, *copies = ((project / name).read_bytes() if (project / name).exists() else None
                     for name in ("CLAUDE.md", "AGENTS.md", "GEMINI.md"))
    start, end = ((text or b"").find(mark.encode()) for mark in (vnx_init._BOOTSTRAP_START, vnx_init._BOOTSTRAP_END))
    if -1 in (start, end) or None not in copies:
        return "there"
    return "make" if all(copy is None or text[start:end + len(vnx_init._BOOTSTRAP_END)] in copy for copy in copies) else "keep"


def _bootstrap_work(ctx: StepContext) -> Dict[str, str]:
    project, home = Path(ctx.project_dir), _engine.ensure_engine_on_path()
    return {"skills": _skills(project, home, Path(ctx.state_dir)), "hooks": _hooks(project, home),
            "tri_files": _tri_files(project, home), "terminals": _terminals(project)}


def _tell_kept(ctx: StepContext, work: Mapping[str, str]) -> None:
    """Each run says it: something that VNX ships is absent here, and a file of the project keeps it away."""
    project = Path(ctx.project_dir)
    for name in (name for name, state in work.items() if state == "keep"):
        own = _skill_files(project, _engine.engine_root(), Path(ctx.state_dir))[0] if name == "skills" else []
        first = f" ({own[0].relative_to(project)})" if own else ""
        print(f"{name}: this project has files of its own here{first}. They stay as they are, and nothing is added.", file=sys.stderr)


def _bootstrap(ctx: StepContext) -> StepResult:
    import vnx_init
    project = Path(ctx.project_dir)
    paths = {"PROJECT_ROOT": str(project), "VNX_HOME": str(_engine.engine_root()), "VNX_STATE_DIR": str(ctx.state_dir)}
    calls = {"skills": vnx_init.bootstrap_skills, "hooks": vnx_init.bootstrap_hooks, "tri_files": vnx_init.generate_tri_files,
             "terminals": lambda paths: vnx_init.bootstrap_terminals(paths, terminal_ids=["T0"])}
    work = _bootstrap_work(ctx)
    _tell_kept(ctx, work)
    for name in ("hooks", "skills", "terminals", "tri_files"):  # hooks first: it refuses another pin before a file is made
        if work[name] == "copy":
            own = Path(project, ".claude", "hooks", "sessionstart.sh")
            atomic_write_text(own, (_engine.engine_root() / "hooks" / own.name).read_text(encoding="utf-8"))
            own.chmod(0o755)
        elif work[name] == "make":
            result = calls[name](paths)
            print(f"{name}: {result.message}", *result.details, sep="\n")
            if result.status not in (vnx_init.PASS, vnx_init.SKIP):
                return StepResult("failed" if result.status == vnx_init.FAIL else "unknown", f"{name}_failed")
    return _bootstrapped(ctx, told=True)


def _bootstrapped(ctx: StepContext, told: bool = False) -> StepResult:
    work = _bootstrap_work(ctx)
    if left := [name for name, state in work.items() if state in ("make", "copy")]:
        print(f"Not in this project: {', '.join(left)}")
    elif not told:  # with something left, the step runs again and tells it
        _tell_kept(ctx, work)
    return StepResult("failed", f"{left[0]}_failed") if left else StepResult("done")


def _contract_needs(project: Path, answers: Mapping[str, str]) -> Tuple[Question, ...]:
    """For an empty contract. What depends on ``kind`` comes after it; an answer that is none of the choices is no answer."""
    if not project_contract.is_empty(project):
        return ()
    kind, kinds = answers.get("kind"), project_contract.ENDS_IN
    choices: Dict[str, tuple] = {"goal": (), "done_when": (), "kind": tuple(kinds)}
    if kind in kinds:
        choices.update({"test_command": ()} if kind == "code" else {}, ends_in=kinds[kind])
    text = {**project_contract._KEYS, "done_when": project_contract._KEYS["done_when"] + " One on each line."}
    return tuple(
        Question(name, "contract", text[name], allowed) for name, allowed in choices.items()
        if (answers.get(name) not in allowed if allowed else not answers.get(name, "").strip()))


def _contract(ctx: StepContext) -> StepResult:
    lines = [line.strip() for line in ctx.answers.get("done_when", "").splitlines() if line.strip()]
    values = {**ctx.answers, "done_when": lines, "test_command": ctx.answers.get("test_command") or None}
    try:
        written = project_contract.fill(ctx.project_dir, values)
    except project_contract.ContractRefused as exc:
        print(exc)
        return StepResult("failed", exc.code)
    if not written:
        print(f"{project_contract.FILE}: it has text already and stays as it is", file=sys.stderr)
    return _contract_there(ctx)


def _contract_there(ctx: StepContext) -> StepResult:
    try:
        project_contract.read(ctx.project_dir)
    except project_contract.ContractRefused as exc:
        print(exc)
        return StepResult("unknown" if exc.code == "contract_unreadable" else "failed", exc.code)
    return StepResult("done")


def _orchestrator(ctx: StepContext) -> StepResult:
    return StepResult("done") if (Path(ctx.project_dir) / _T0 / "CLAUDE.md").is_file() else StepResult("failed", "t0_folder_missing")


_ROW = (
    _Row("bootstraps", _bootstrap, _bootstrapped),
    _Row("contract", _contract, _contract_there, ("goal", "done_when", "kind", "test_command", "ends_in"), _contract_needs),
    _Row("providers", settings.providers, settings.providers_there, settings.VENDORS, settings.providers_needs),
    _Row("orchestrator", _orchestrator, _orchestrator),
)


def _own(row: _Row, answers: Mapping[str, str]) -> Dict[str, str]:
    return {name: answers[name] for name in row.names if isinstance(answers.get(name), str)}


def _is_done(state_dir: Path, project_id: str, step: str) -> bool:
    return [row.state for row in setup_steps.read_rows(state_dir, project_id) if row.step == step][-1:] == ["done"]


def questions(project_dir, answers: Mapping[str, str]) -> Tuple[Question, ...]:
    """What the steps still need, by the files: what a finished step made can be gone. Ask again until it is empty."""
    return tuple(question for row in _ROW for question in row.needs(Path(project_dir).resolve(), _own(row, answers)))


def _go(run_: setup_steps.Run, row: _Row, ctx: StepContext, voice: _Voice, again: bool) -> bool:
    hear = lambda call: lambda ctx: voice.hear(call, ctx, well=lambda got: got.state == "done")  # noqa: E731
    step = setup_steps.Step(row.id, hear(row.act), hear(row.measure))
    if not again and _is_done(ctx.state_dir, ctx.project_id, row.id):
        found = run_._ask(step.measure, ctx)
        if found.state != "done":  # also ``unknown``: each act looks first and overwrites nothing
            voice.tell(f"{row.id}: this step was done, but what it made is gone or changed ({found.reason or found.state}). "
                       "It has to run again.")
            run_.retry(row.id)
        elif not ctx.answers:
            return True  # it is still there and nobody gave it another input
    if open_ := row.needs(Path(ctx.project_dir), ctx.answers):
        raise SetupRefused("answer_missing", f"{row.id}.{open_[0].name}")
    end = run_.do(step, ctx)
    voice.tell(f"{row.id}: {end.state}" + (f" ({end.reason})" if end.reason else ""))
    return end.state == "done"


@contextlib.contextmanager
def _this_project(project: Path) -> Iterator[None]:
    """`bin/vnx` takes the folder of the caller, and outside a repository its own checkout: here it gets the project."""
    before = os.environ.get("VNX_PROJECT_ROOT")
    os.environ["VNX_PROJECT_ROOT"] = str(project)
    try:
        yield
    finally:
        os.environ.update({"VNX_PROJECT_ROOT": before}) if before is not None else os.environ.pop("VNX_PROJECT_ROOT")


def run(project_dir, *, face: str, answers: Mapping[str, str], retry: Optional[str], clock,
        say: Callable[[str], None] = print) -> SetupResult:
    """Run the row. It ends at the first step that is not ``done``, and ``command`` is then None.
    The stages are measured after the last step that ran, so they also say where a run that stopped stands.
    Raises ``SetupRefused``: for a stop before a step acts, and for a step that waits for a person."""
    project, voice = Path(project_dir).resolve(), _Voice(say, clock, Path(project_dir).resolve())
    with _this_project(project):
        try:
            _installed(project, voice, clock)
            _init(project, voice)
        finally:
            voice.open_log(project)
        state_dir, project_id = voice.hear(_engine.resolve_data_root, project) / "state", _engine.derive_project_id(project)
        if not state_dir.is_dir():  # a clone: `.vnx-version` is in the repository and the data folder is not
            voice.tell("This project is set up, but its data folder is not on this computer. Go on with: vnx migrate")
            raise SetupRefused("init_failed", "state")
        with setup_steps.held(state_dir, project_id, face=face, clock=clock) as run_:
            if retry is not None:
                run_.retry(retry)
            stopped = next((row.id for row in _ROW if not _go(run_, row, StepContext(
                project, project_id, state_dir, face, _own(row, answers), clock), voice, row.id == retry)), None)
            stages, folder = _measure(project, voice, clock), project / _T0
            command = f"cd {shlex.quote(str(folder))} && claude" if not stopped and (folder / "CLAUDE.md").is_file() else None
            open_ = setup_steps.open_steps(state_dir, project_id, now=clock())
            if not stopped:
                _tell_stages(stages, readiness.routes(project, state_dir.parent), voice)
            voice.tell(f"Your orchestrator has its own folder. Start it there: `{command}`. {_ORDINARY}" if command else
                       f"Setup stopped here, at {stopped}. Go on with: {next(row.command for row in open_ if row.step == stopped)}" if stopped else
                       f"Every step is done, but {folder / 'CLAUDE.md'} is not there, so there is no command. Go on with: vnx setup")
            return SetupResult(stages, open_, command)
