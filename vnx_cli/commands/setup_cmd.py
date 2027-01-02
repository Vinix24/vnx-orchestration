"""``vnx setup`` (ADR-131, decisions 1 and 5): the terminal in front of ``setup_engine``, which holds the steps, and
``vnx setup status``: the steps that stand still, from ``setup_steps.open_steps``. An answer is never printed back."""
import argparse
import json
import sys
from datetime import datetime, timezone

from vnx_cli import _engine

_WORDS = {"stored": "it is running now", "failed": "it did not happen", "unknown": "nobody knows whether it happened"}
_ANSWERS = {  # one option for each answer of ``setup_engine.questions``
    "goal": "what this project is for", "done_when": "a thing one can check when it is done; give the option once for each",
    "kind": "code or business", "test_command": "how the tests run",
    "ends_in": "pull_request or local_merge (code), document or approval_box (business)",
    "anthropic": "subscription, not_used, or own_key:NAME with the name of the variable that holds the key",
    "openai": "as for --anthropic"}
_GONE = {
    "--starter": "There are no modes here any more: `vnx setup` is the whole setup.",
    "--operator": "There are no modes here any more: use `vnx setup`, and in a checkout `bin/vnx init --operator` for the tmux grid.",
    "--skip-doctor": "The stages are always measured: use `vnx setup`, and `vnx doctor` for every check.",
    "--skip-register": "Setup does not register the project, so there is nothing to skip: use `vnx setup`."}
_EXITS = {"answer_invalid": 2, "step_unknown": 2, "answer_missing": 3, "needs_person": 3, "run_active": 4}  # else 1


class _Gone(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        parser.exit(2, f"{self.option_strings[0]}: {self.const}\n")


def register_setup_subparser(subparsers) -> None:
    setup = subparsers.add_parser("setup", help="set up this project, or go on where the setup stopped")
    setup.error = lambda message: setup.exit(2, "vnx setup: " + (
        "a word without an option; put quotes around an answer with spaces" if "invalid choice" in message else message) + "\n")
    setup.add_argument("--project-dir", default=".", help="project directory (default: here)")
    setup.add_argument("--json", action="store_true", help="one JSON object; asks nothing")
    setup.add_argument("--retry", metavar="STEP", help="run this step again, also when it waits for you")
    for name, text in _ANSWERS.items():
        setup.add_argument("--" + name.replace("_", "-"), action="append", metavar="TEXT", help=text)
    for name, text in _GONE.items():
        setup.add_argument(name, action=_Gone, nargs=0, const=text, help=argparse.SUPPRESS)
    setup.set_defaults(func=vnx_setup)
    status = setup.add_subparsers(metavar="VERB").add_parser("status", help="show each setup step that is not done, and why")
    for name, how in ("--project-dir", {}), ("--json", {"action": "store_true"}):  # no default: it would undo the one before VERB
        status.add_argument(name, default=argparse.SUPPRESS, help="as for setup", **how)
    status.set_defaults(func=vnx_setup_status)


def _shown(question) -> str:
    return question.text + (f" ({' / '.join(question.choices)})" if question.choices else "")


def _ask(question) -> str:
    more = question.name == "done_when"
    print(_shown(question) + (" An empty line ends it." if more else ""))
    lines = [input("> ").strip()]
    while more and lines[-1]:
        lines.append(input("> ").strip())
    return "\n".join(lines)


def _run(engine, args, answers, say):
    if wrong := [one.name for one in engine.questions(args.project_dir, answers) if one.name in answers]:
        raise engine.SetupRefused("answer_invalid", "--" + wrong[0].replace("_", "-"))
    if not args.json and all(stream and stream.isatty() for stream in (sys.stdin, sys.stdout)):
        try:
            while open_ := engine.questions(args.project_dir, answers):
                answers[open_[0].name] = _ask(open_[0])
        except (EOFError, KeyboardInterrupt):
            raise engine.SetupRefused("answer_missing", open_[0].name) from None
    return engine.run(args.project_dir, face="terminal", answers=answers, retry=args.retry,
                      clock=lambda: datetime.now(timezone.utc), say=say)


def vnx_setup(args) -> int:
    _engine.ensure_engine_on_path()
    import setup_engine as engine
    answers = {name: "\n".join(getattr(args, name)) for name in _ANSWERS if getattr(args, name) is not None}
    say = lambda line: print(line, file=sys.stderr if args.json else sys.stdout, flush=True)  # noqa: E731
    shown = {"error": None, "field": None, "questions": [], "stages": [], "open_steps": [], "command": None}
    try:
        end = _run(engine, args, answers, say)
        waits = any("--retry" in row.command for row in end.open_steps)
        code = 3 if waits else 0 if end.command and not end.open_steps else 1
        shown.update({key: [one._asdict() for one in getattr(end, key)] for key in ("stages", "open_steps")}, command=end.command)
    except Exception as exc:  # the engine told its text, masked; here only its type
        if not isinstance(exc, engine.SetupRefused):
            exc = engine.SetupRefused("setup_failed", type(exc).__name__)
        code, open_ = _EXITS.get(exc.code, 1), engine.questions(args.project_dir, answers) if exc.code == "answer_missing" else ()
        shown.update(error=exc.code, field=exc.field, questions=[one._asdict() for one in open_])
        say({"answer_missing": "Setup waits for an answer. Go on with: vnx setup, and these options:",
             "needs_person": f"{exc.field} waits for you. Go on with: vnx setup --retry {exc.field}",
             "answer_invalid": f"{exc.field}: this answer is empty or is none of its choices; see: vnx setup --help",
             "run_active": f"Another run holds the lock: {exc.field}."}.get(exc.code, f"Setup stopped: {exc}"))
        for one in open_:
            say(f"  --{one.name.replace('_', '-')}  {_shown(one)}")
    if args.json:
        print(json.dumps(shown))
    return code


def vnx_setup_status(args) -> int:
    where = _engine.resolve_data_root(args.project_dir) / "state", _engine.derive_project_id(args.project_dir)
    import setup_steps
    try:
        started = bool(setup_steps.read_rows(*where))
        rows = setup_steps.open_steps(*where, now=datetime.now(timezone.utc))
    except setup_steps.SetupRefused as exc:
        print(json.dumps({"error": exc.code, "field": exc.field}) if args.json
              else f"The setup ledger in {where[0]} cannot be read ({exc}). No step runs until it is repaired.")
        return 1
    text = [f"{row.step}: {_WORDS[row.state]} ({row.reason or 'no cause known'}), since {row.since}. "
            f"{'It waits for you. ' if '--retry' in row.command else ''}Go on with: {row.command}" for row in rows]
    nothing = "No setup step is open." if started else "Setup has not started. Start it with: vnx setup"
    print(json.dumps({"started": started, "open_steps": [row._asdict() for row in rows]}) if args.json
          else "\n".join(text) or nothing)
    return 0
