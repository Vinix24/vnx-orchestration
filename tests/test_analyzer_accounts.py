"""The Claude account follows the client group of a session (OI-3572); ``claude`` is a stand-in that records its environment."""

import json
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_analyzer_inhoudsgrens import (  # noqa: E402
    ConversationAnalyzer, DeepAnalyzer, _by_session, _run, _write_session, da_module, world,  # noqa: F401
)
import content_class  # noqa: E402
DECISION = "B-20261224-0a1b2c3d"
SCRUBBED = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
STAND_IN = """#!{python}
import json, os, sys, uuid
env = dict(os.environ)
with open(os.path.join({log!r}, uuid.uuid4().hex), "w") as fh:
    json.dump({{"env": env, "prompt": sys.stdin.read()}}, fh)
if env.get("CLAUDE_CONFIG_DIR", "").endswith({fail!r}):
    sys.exit(1)
print(json.dumps({{"result": json.dumps({{"patterns": [], "bottlenecks": [], "suggestions": []}})}}))
"""


@pytest.fixture
def accounts(world, monkeypatch):
    second, third = world["home"] / ".claude-second", world["home"] / ".claude-third"
    calls, bin_dir = world["tmp"] / "calls", world["tmp"] / "bin"
    groups = {name: world["client"] / name for name in ("group-a", "group-b", "group-c")}
    groups["inner"] = groups["group-a"] / "internal"
    for folder in (second, third, calls, bin_dir, *groups.values()):
        folder.mkdir(parents=True, exist_ok=True)

    def stand_in(fail="never"):
        script = bin_dir / "claude"
        script.write_text(STAND_IN.format(python=sys.executable, log=str(calls), fail=fail))
        script.chmod(script.stat().st_mode | stat.S_IXUSR)

    stand_in()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(da_module, "resolve_claude_cli", lambda: str(bin_dir / "claude"))
    monkeypatch.setattr(da_module, "llm_strategy", lambda: "claude-only")
    for name, value in [*((name, "inherited") for name in SCRUBBED), ("CLAUDE_CONFIG_DIR", str(second))]:
        monkeypatch.setenv(name, value)

    def rows(value):
        data = json.loads(world["boundary_file"].read_text())
        data.pop("session_accounts", None)
        world["boundary_file"].write_text(json.dumps(data | ({} if value is None else {"session_accounts": value})))

    def row(group, config):
        return {"root": str(groups[group]), "config_dir": str(config), "decision": DECISION}

    rows([row("group-a", "~/.claude-second"), row("group-b", third), row("inner", "default")])

    def session(sid, cwd, *texts):
        _write_session(world["projects"], f"-{sid}", sid, cwd=cwd, texts=texts or ("hello",))

    def started():
        """Session id -> the config dir its child got (None: none set)."""
        made = [json.loads(path.read_text()) for path in calls.iterdir()]
        assert not [name for call in made for name in SCRUBBED if name in call["env"]]
        return {c["prompt"].split("Session: ", 1)[1].split("\n", 1)[0]: c["env"].get("CLAUDE_CONFIG_DIR") for c in made}

    return {**world, "groups": groups, "second": str(second), "third": str(third), "rows": rows,
            "row": row, "session": session, "started": started, "stand_in": stand_in}


def _reasons(world):
    return {sid: row["deep_deferred_reason"] for sid, row in _by_session(world["db"]).items()}


def test_each_group_starts_with_its_own_config_dir(accounts):
    groups = accounts["groups"]
    accounts["session"]("s-a", groups["group-a"])
    accounts["session"]("s-b", groups["group-b"])
    accounts["session"]("s-personal", accounts["personal"] / "health")
    accounts["session"]("s-named", accounts["fabric"], f"read {groups['group-b']}/notes.md")
    stats = _run(accounts)
    second, third = accounts["second"], accounts["third"]
    assert accounts["started"]() == {"s-a": second, "s-b": third, "s-personal": None, "s-named": third}
    assert stats.account_counts == {"row 1 -> ~/.claude-second": 1, "row 2 -> ~/.claude-third": 2,
                                    "no group -> default": 1}


@pytest.mark.parametrize("written", ["default", "~/.claude", "~/.claude/"])
def test_default_group_never_starts_with_another_config_dir(accounts, written):
    """Also with the second account in the caller's environment and on the root around it."""
    accounts["rows"]([accounts["row"]("group-a", "~/.claude-second"), accounts["row"]("inner", written)])
    accounts["session"]("s-inner", accounts["groups"]["inner"])
    accounts["session"]("s-named", accounts["fabric"], "see ~/BUSINESS/clients/group-a/internal.")
    _run(accounts)
    assert accounts["started"]() == {"s-inner": None, "s-named": None}


def test_client_session_without_a_row_and_two_groups_start_nothing(accounts, capsys):
    groups = accounts["groups"]
    a = groups["group-a"]
    accounts["session"]("s-norow", groups["group-c"])
    for sid, text in (("s-two", f"{a}/x and {groups['group-b']}/y"), ("s-half", f"{a}/x and {groups['group-c']}/y"),
                      ("s-climb", f"{a}/../group-b/y"), ("s-alike", f"{a}.old/y")):
        accounts["session"](sid, accounts["fabric"], text)
    analyzer = ConversationAnalyzer(accounts["db"])
    analyzer.connect()
    analyzer.run(dry_run=True)
    assert "no row deferred: 3" in capsys.readouterr().out
    stats = _run(accounts)
    assert accounts["started"]() == {}
    assert _reasons(accounts) == {"s-norow": "no_account_row", "s-two": "mixed_accounts",
                                  "s-half": "mixed_accounts", "s-climb": "no_account_row",
                                  "s-alike": "no_account_row"}
    assert stats.account_counts == {"no row deferred": 3, "several groups deferred": 2}


def test_a_failed_account_does_not_stop_the_other_and_asks_no_other_provider(accounts, monkeypatch):
    accounts["stand_in"](fail=".claude-second")
    for name in ("_try_deepseek_harness", "_try_ollama"):
        monkeypatch.setattr(DeepAnalyzer, name, lambda *a, **k: pytest.fail("another provider"))
    groups = accounts["groups"]
    for sid, group in (("s-a1", "group-a"), ("s-a2", "group-a"), ("s-b", "group-b")):
        accounts["session"](sid, groups[group])
    stats = _run(accounts)
    started = accounts["started"]()
    assert started["s-b"] == accounts["third"] and len(started) == 2
    assert stats.account_counts == {"row 1 deferred": 2, "row 2 -> ~/.claude-third": 1}


def test_missing_config_dir_starts_nothing_and_warns_once_by_position(accounts, capsys):
    accounts["rows"]([accounts["row"]("group-a", accounts["home"] / ".claude-gone")])
    for sid in ("s-1", "s-2"):
        accounts["session"](sid, accounts["groups"]["group-a"])
    _run(accounts)
    assert accounts["started"]() == {}
    assert set(_reasons(accounts).values()) == {"account_dir_missing"}
    warned = [line for line in capsys.readouterr().out.splitlines() if "session_accounts row 1" in line]
    assert len(warned) == 1 and ".claude-gone" not in warned[0]


BAD = {"root": "~/x", "config_dir": "default", "decision": DECISION}


@pytest.mark.parametrize("value", [None, "text", [], [{"root": "~/x", "config_dir": "default"}], [BAD, BAD],
                                   *([BAD | bad] for bad in ({"root": "rel"}, {"config_dir": "rel"}, {"config_dir": None}))])
def test_no_key_or_a_malformed_key_defers_every_client_session(accounts, value):
    accounts["rows"](value)
    boundary = content_class.load_boundary()
    assert not boundary.session_accounts and bool(boundary.session_accounts_error) == (value is not None)
    accounts["session"]("s-a", accounts["groups"]["group-a"])
    accounts["session"]("s-personal", accounts["personal"] / "health")
    accounts["session"]("s-unknown", Path("/"))
    _run(accounts)
    assert accounts["started"]() == {"s-personal": None, "s-unknown": None}
    assert _reasons(accounts)["s-a"] == "no_account_row"


def test_cost_line_finds_the_transcript_of_another_config_dir(accounts, monkeypatch):
    seen = []
    monkeypatch.setattr(da_module.harness_run_cost, "record_classifier_run",
                        lambda **kwargs: seen.append(kwargs["claude_projects_dir"]))
    DeepAnalyzer._try_claude_max("Session: s", config_dir=Path(accounts["second"]))
    DeepAnalyzer._try_claude_max("Session: s")
    assert seen == [Path(accounts["second"]) / "projects", None]
