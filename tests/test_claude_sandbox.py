"""ADR-100 decisions 1 and 6: the claude sandbox block, its preflight and the lane argv."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import claude_sandbox
import publication_names
from claude_sandbox import LaneUnsandboxed, apply_to_argv, build_sandbox, deny_args, deny_read_paths


@pytest.fixture(autouse=True)
def _sandbox_probe(monkeypatch) -> None:
    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: True)
    monkeypatch.delenv("VNX_DISPATCH_TMP_ROOT", raising=False)


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit",
                    "-q", "--allow-empty", "-m", "i"], check=True)
    wt = tmp_path / "outside-root" / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "b", str(wt)], check=True)
    return wt


def test_block_keys_and_values(worktree: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/acct/cfg")
    monkeypatch.setenv("SOME_API_TOKEN", "x")
    monkeypatch.setenv("VNX_PROJECT_ID", "vnx-dev")
    sb = build_sandbox(worktree, "d-1", home=Path("/home/u")).settings["sandbox"]
    assert sb["enabled"] is True and sb["failIfUnavailable"] is True
    assert sb["allowUnsandboxedCommands"] is False
    assert sb["network"]["allowedDomains"] == []
    assert sb["credentials"]["mode"] == "deny" and "env" not in sb["credentials"]
    entries = sb["credentials"]["envVars"]
    assert all(isinstance(item, dict) and set(item) == {"name", "mode"} for item in entries)
    assert all(isinstance(item["name"], str) and item["mode"] in {"deny", "mask"} for item in entries)
    names = [item["name"] for item in entries]
    assert names == sorted(set(names)) == claude_sandbox._env_deny_names()
    assert {"GH_TOKEN", "GITHUB_TOKEN", "SOME_API_TOKEN"} <= set(names)
    assert all(item["mode"] == "deny" for item in entries)
    deny = set(sb["filesystem"]["denyRead"])
    for p in ("/home/u/.codex", "/home/u/.config/gh", "/home/u/.ssh", "/home/u/.claude",
              "/home/u/.vnx-data", "/home/u/Library/Keychains", "/acct/cfg"):
        assert p in deny


def test_every_claude_config_location_is_denied(worktree: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude-other").mkdir()
    (home / ".claude.json").write_text("{}")
    (home / ".clauded").mkdir()
    deny = set(build_sandbox(worktree, "d-1", home=home).settings["sandbox"]["filesystem"]["denyRead"])
    assert {str(home / n) for n in (".claude", ".claude-other", ".claude.json")} <= deny


def test_claude_json_is_denied_even_before_it_exists(worktree: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    home = tmp_path / "empty-home"
    home.mkdir()
    target = home / ".claude.json"
    assert not target.exists()
    assert str(target) in deny_read_paths(home=home)
    sb = build_sandbox(worktree, "d-1", home=home)
    assert f"Read(/{target})" in sb.deny_rules
    assert f"Edit(/{target})" in sb.deny_rules


def test_deny_rules_use_absolute_double_slash_read_and_edit_only(worktree: Path) -> None:
    sb = build_sandbox(worktree, "d-1", home=Path("/home/u"))
    assert all(r.startswith(("Read(//", "Edit(//")) for r in sb.deny_rules)
    assert not any(r.startswith("Write(") for r in sb.deny_rules)
    assert "Read(//home/u/Library/Keychains/**)" in sb.deny_rules
    assert "Edit(//home/u/.ssh)" in sb.deny_rules
    assert deny_args(sb)[0] == "--disallowedTools"


@pytest.mark.parametrize("platform,volumes", [("darwin", ("", "/System/Volumes/Data")), ("linux", ("",))])
def test_builder_rules_hold_for_both_spellings_and_the_sandbox_block_stays(
        worktree: Path, tmp_path: Path, monkeypatch, platform, volumes) -> None:
    monkeypatch.setattr(claude_sandbox, "sys", SimpleNamespace(platform=platform))
    home = tmp_path.resolve() / "home"  # not /home: macOS resolves that one to the second spelling
    sb = build_sandbox(worktree, "d-1", home=home)
    denied = sb.settings["sandbox"]["filesystem"]["denyRead"]
    assert denied == deny_read_paths(home) and str(home / ".ssh") in denied
    pairs = [*((tool, p) for p in denied for tool in ("Read", "Edit")),
             *(("Edit", str(claude_sandbox.shared_temp_dir() / name)) for name in ("-*", "s"))]
    assert set(sb.deny_rules) == {f"{tool}(/{volume}{p}{suffix})" for tool, p in pairs
                                  for suffix in ("", "/**") for volume in volumes}


def test_allow_write_is_resolved_worktree_not_vnx_data_path(worktree: Path) -> None:
    allow = build_sandbox(worktree, "d-1").settings["sandbox"]["filesystem"]["allowWrite"]
    assert str(worktree.resolve()) in allow
    assert str((worktree.parent.parent / "repo" / ".git").resolve()) in allow
    assert not any(".vnx-data/worktrees" in p for p in allow)


def test_dispatch_tmp_dir_joins_allow_write(worktree: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("VNX_DISPATCH_TMP_ROOT", str(tmp_path / "{project}"))
    monkeypatch.setenv("VNX_PROJECT_ID", "vnx-dev")
    allow = build_sandbox(worktree, "d-1").settings["sandbox"]["filesystem"]["allowWrite"]
    assert str(tmp_path.resolve() / "vnx-dev" / "d-1") in allow


def test_unset_tmp_root_needs_no_project(worktree: Path, monkeypatch) -> None:
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)
    with patch("project_scope.resolve_stamp_project_id", side_effect=AssertionError("must not resolve")) as resolver:
        sb = build_sandbox(worktree, "d-1")
    resolver.assert_not_called()
    assert sb.settings["sandbox"]["enabled"] is True


def test_configured_tmp_root_without_project_refuses(worktree: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("VNX_DISPATCH_TMP_ROOT", str(tmp_path / "{project}"))
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)
    with pytest.raises(LaneUnsandboxed, match="lane_unsandboxed: tmp location unresolved: no project_id"):
        build_sandbox(worktree, "d-1")


def test_explicit_project_selects_tmp_dir(worktree: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("VNX_DISPATCH_TMP_ROOT", str(tmp_path / "{project}"))
    monkeypatch.setenv("VNX_PROJECT_ID", "other-project")
    with patch("project_scope.resolve_stamp_project_id", side_effect=AssertionError("must not resolve")) as resolver:
        allow = build_sandbox(worktree, "d-1", project_id="p1").settings["sandbox"]["filesystem"]["allowWrite"]
    resolver.assert_not_called()
    assert str(tmp_path.resolve() / "p1" / "d-1") in allow
    assert not (tmp_path / "other-project").exists()


@pytest.mark.parametrize("project_id", ["", "..", "/p1"])
def test_invalid_explicit_project_refuses(worktree: Path, tmp_path: Path, monkeypatch, project_id: str) -> None:
    monkeypatch.setenv("VNX_DISPATCH_TMP_ROOT", str(tmp_path / "{project}"))
    monkeypatch.setenv("VNX_PROJECT_ID", "valid-project")
    with pytest.raises(LaneUnsandboxed, match="lane_unsandboxed: tmp location unresolved: .*invalid project id"):
        build_sandbox(worktree, "d-1", project_id=project_id)


@pytest.mark.parametrize("target", ["worktree_location._read_key", "worktree_location.dispatch_tmp_dir",
                                   "project_scope.resolve_stamp_project_id"])
def test_unreadable_tmp_location_refuses(worktree: Path, tmp_path: Path, monkeypatch, target: str) -> None:
    monkeypatch.setenv("VNX_DISPATCH_TMP_ROOT", str(tmp_path / "{project}"))
    monkeypatch.setenv("VNX_PROJECT_ID", "vnx-dev")
    with patch(target, side_effect=RuntimeError("boom")):
        with pytest.raises(LaneUnsandboxed, match="lane_unsandboxed"):
            build_sandbox(worktree, "d-1")


@pytest.mark.parametrize("platform,exists", [("linux", True), ("darwin", False)])
def test_preflight_refuses(monkeypatch, platform: str, exists: bool) -> None:
    monkeypatch.undo()  # drop the autouse probe stub; patch the OS facts instead
    with patch.object(claude_sandbox.sys, "platform", platform), \
            patch.object(claude_sandbox.os.path, "exists", return_value=exists):
        with pytest.raises(LaneUnsandboxed) as ei:
            claude_sandbox.preflight()
    assert ei.value.reason == "lane_unsandboxed"


def test_apply_to_argv_one_settings_merged(worktree: Path) -> None:
    sb = build_sandbox(worktree, "d-1")
    own = json.dumps({"claudeMdExcludes": ["x"]})
    for given in (None, ["--settings", own, "--setting-sources", "project"]):
        out = apply_to_argv(given, sb)
        assert out.count("--settings") == 1
        merged = json.loads(out[out.index("--settings") + 1])
        assert merged["sandbox"]["enabled"] is True
        assert ("claudeMdExcludes" in merged) == (given is not None)


def test_file_path_gets_exact_and_descendant_deny_rules(worktree: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text("{}")
    rules = set(build_sandbox(worktree, "d-1", home=home).deny_rules)
    assert f"Read(/{home / '.claude.json'})" in rules
    for p in (home / ".claude.json", home / ".ssh"):
        for tool in ("Read", "Edit"):
            assert f"{tool}(/{p})" in rules
            assert f"{tool}(/{p}/**)" in rules
        assert f"Write({p})" not in rules


def _only_settings(out: list) -> dict:
    assert out.count("--settings") == 1 and not any(a.startswith("--settings=") for a in out)
    return json.loads(out[out.index("--settings") + 1])


def test_two_settings_collapse_to_one_and_sandbox_wins(worktree: Path) -> None:
    sb = build_sandbox(worktree, "d-1")
    given = ["--settings", json.dumps({"claudeMdExcludes": ["x"]}), "--model", "m",
             "--settings", json.dumps({"sandbox": {"enabled": False}})]
    out = apply_to_argv(given, sb)
    merged = _only_settings(out)
    assert merged["sandbox"]["enabled"] is True
    assert merged["claudeMdExcludes"] == ["x"]
    assert out[out.index("--model") + 1] == "m"


def test_equals_form_settings_is_merged(worktree: Path) -> None:
    sb = build_sandbox(worktree, "d-1")
    given = ["--settings={\"sandbox\": {\"enabled\": false}, \"k\": 1}", "--settings", "{\"j\": 2}"]
    merged = _only_settings(apply_to_argv(given, sb))
    assert merged["sandbox"]["enabled"] is True and merged["k"] == 1 and merged["j"] == 2


@pytest.mark.parametrize("given", [["--settings", "not json"], ["--settings", "[1]"], ["--settings"]])
def test_unreadable_settings_refuses(worktree: Path, given: list) -> None:
    with pytest.raises(LaneUnsandboxed, match="lane_unsandboxed"):
        apply_to_argv(given, build_sandbox(worktree, "d-1"))


_CANARY = "synthetic-canary-not-a-secret"


@pytest.fixture
def vnx_home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path.resolve() / "home"
    (home / ".config" / "vnx").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    for var in ("VNX_PROVIDER_ENV_FILE", "VNX_PRIVATE_NAMES_FILE", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)
    return home


def _canary(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"KEY={_CANARY}\n")
    return path


def _assert_denied(sb, *paths: Path) -> None:
    deny = sb.settings["sandbox"]["filesystem"]["denyRead"]
    for p in paths:
        assert str(p) in deny
        for tool in ("Read", "Edit"):
            assert f"{tool}(/{p})" in sb.deny_rules and f"{tool}(/{p}/**)" in sb.deny_rules


def _assert_readable(sb, path: Path) -> None:
    """Neither the path nor a directory above it is denied."""
    deny = sb.settings["sandbox"]["filesystem"]["denyRead"]
    for p in (path, *path.parents):
        assert str(p) not in deny
        assert f"Read(/{p})" not in sb.deny_rules and f"Read(/{p}/**)" not in sb.deny_rules


def test_vnx_secret_files_denied_names_list_stays_readable(worktree: Path, vnx_home: Path) -> None:
    config = vnx_home / ".config" / "vnx"
    secrets = [_canary(config / n) for n in ("provider-usage.env", "mc-api.env", "other-service.env")]
    nested = _canary(config / "app" / "tokens.json")
    names = _canary(config / "private-names.txt")
    sb = build_sandbox(worktree, "d-1", home=vnx_home)
    _assert_denied(sb, *secrets, nested.parent)
    _assert_readable(sb, names)


def test_the_builder_deny_list_is_exactly_this(worktree: Path, vnx_home: Path) -> None:
    _canary(vnx_home / ".config/vnx/private-names.txt")
    _canary(vnx_home / ".config/vnx/mc-api.env")
    names = (".claude", ".claude.json", ".codex", ".config/gh", ".config/vnx/mc-api.env", ".config/vnx/private-names.d",
             ".config/vnx/provider-usage.env",
             ".ssh", ".vnx-data", "Library/Keychains", "Library/Mail", "Library/Messages")
    sb = build_sandbox(worktree, "d-1", home=vnx_home)
    assert sb.settings["sandbox"]["filesystem"]["denyRead"] == [str(vnx_home / name) for name in names]


def test_provider_env_file_denied_before_it_exists(worktree: Path, vnx_home: Path) -> None:
    _assert_denied(build_sandbox(worktree, "d-1", home=vnx_home),
                   vnx_home / ".config" / "vnx" / "provider-usage.env")


@pytest.mark.parametrize("value", ["{tmp}/elsewhere/keys.env", "~/elsewhere/keys.env", "$HOME/elsewhere/keys.env"])
def test_provider_env_override_outside_config_dir_denied(worktree: Path, vnx_home: Path, monkeypatch, value) -> None:
    raw = value.replace("{tmp}", str(vnx_home))
    monkeypatch.setenv("VNX_PROVIDER_ENV_FILE", raw)
    target = _canary(vnx_home / "elsewhere" / "keys.env")
    _assert_denied(build_sandbox(worktree, "d-1", home=vnx_home), target)


def test_symlinked_secret_denies_its_target(worktree: Path, vnx_home: Path, monkeypatch) -> None:
    first = _canary(vnx_home / "store" / "a.env")
    second = _canary(vnx_home / "store" / "b.env")
    (vnx_home / ".config" / "vnx" / "linked.env").symlink_to(first)
    link = vnx_home / "override-link.env"
    link.symlink_to(second)
    monkeypatch.setenv("VNX_PROVIDER_ENV_FILE", str(link))
    _assert_denied(build_sandbox(worktree, "d-1", home=vnx_home), first, second, link)


@pytest.mark.parametrize("relative", ["other-names.txt", "lists/names.txt"])
def test_names_list_override_inside_config_dir_stays_readable(
        worktree: Path, vnx_home: Path, monkeypatch, relative: str) -> None:
    config = vnx_home / ".config" / "vnx"
    names = _canary(config / relative)
    sibling = _canary(names.parent / "secret.env")
    monkeypatch.setenv("VNX_PRIVATE_NAMES_FILE", str(names))
    sb = build_sandbox(worktree, "d-1", home=vnx_home)
    _assert_readable(sb, names)
    _assert_denied(sb, sibling)


def test_symlinked_names_list_target_stays_readable(worktree: Path, vnx_home: Path) -> None:
    config = vnx_home / ".config" / "vnx"
    real = _canary(config / "names-real.txt")
    (config / "private-names.txt").symlink_to(real)
    sb = build_sandbox(worktree, "d-1", home=vnx_home)
    _assert_readable(sb, real)
    _assert_readable(sb, config / "private-names.txt")


@pytest.mark.parametrize("present", [False, True])
def test_the_folder_of_name_lists_and_what_it_links_to_are_denied_to_a_builder(worktree: Path, vnx_home: Path, present) -> None:
    config = vnx_home / ".config" / "vnx"
    folder, default = config / "private-names.d", _canary(config / "private-names.txt")
    denied = [folder]
    if present:
        real = _canary(vnx_home / "other-project" / "names.txt")
        folder.mkdir()
        (folder / "a.txt").symlink_to(real), (folder / "b.txt").symlink_to(default)
        denied += [folder / "a.txt", real]
    sb = build_sandbox(worktree, "d-1", home=vnx_home)
    _assert_denied(sb, *denied)
    _assert_readable(sb, default)  # the commit check reads it, also when the folder links to it


@pytest.mark.parametrize("through", ["link", "link_to_a_link"])
@pytest.mark.parametrize("override", [False, True], ids=["default", "override"])
def test_an_entry_that_links_to_the_default_list_is_left_out_whole(vnx_home: Path, monkeypatch, override, through) -> None:
    """Claude Code denies the target of a denied link too, so the link on the list closes the default list."""
    config = vnx_home / ".config" / "vnx"
    folder, default = config / "private-names.d", _canary(config / "private-names.txt")
    other, real = folder / "other.txt", _canary(vnx_home / "other-project" / "names.txt")
    folder.mkdir()
    other.symlink_to(real)
    links = [folder / "own.txt"]
    if through == "link_to_a_link":
        links.append(vnx_home / "between.txt")
        links[1].symlink_to(default)
        links[0].symlink_to(links[1])
    else:
        links[0].symlink_to("../private-names.txt")
    if override:
        own = _canary(vnx_home / "own-names.txt")
        monkeypatch.setenv("VNX_PRIVATE_NAMES_FILE", str(own))
        links.append(folder / "to-override.txt")
        links[-1].symlink_to(own)
    denied = set(deny_read_paths(vnx_home))
    assert {str(folder), str(other), str(real)} <= denied
    assert not denied & {str(default), *map(str, links)}
    seat = set(claude_sandbox.seat_deny_read_paths(vnx_home))
    assert {str(folder), str(default)} <= seat


def test_a_folder_of_name_lists_that_is_a_link_is_denied_by_both_paths(worktree: Path, vnx_home: Path) -> None:
    folder, other = vnx_home / ".config" / "vnx" / "private-names.d", vnx_home / "lists"
    entry = _canary(other / "names.txt")
    folder.symlink_to(other)
    _assert_denied(build_sandbox(worktree, "d-1", home=vnx_home), folder, other, folder / "names.txt", entry)


# (the folder, the default list, the refusal of the start, the publication cannot list the folder)
NAME_FOLDER_CASES = {
    "link_to_nothing": ("dangling", "plain", "cannot be listed", True),
    "file": ("file", "plain", "cannot be listed", True),
    "link_to_folder": ("linked", "plain", None, False),
    "absent": ("absent", "plain", None, False),
    "default_links_into_folder": ("folder", "into", "outside that folder", False),
    "default_links_into_linked_folder": ("linked", "into", "outside that folder", False),
    "default_links_elsewhere": ("folder", "elsewhere", None, False),
}


@pytest.mark.parametrize("override", [False, True], ids=["default", "override"])
@pytest.mark.parametrize("case", list(NAME_FOLDER_CASES))
def test_the_start_and_the_publication_agree_on_the_folder(vnx_home: Path, monkeypatch, case, override) -> None:
    kind, default_kind, refusal, unlisted = NAME_FOLDER_CASES[case]
    config = vnx_home / ".config" / "vnx"
    folder, default, other = config / "private-names.d", config / "private-names.txt", vnx_home / "lists"
    if kind == "dangling":
        folder.symlink_to(vnx_home / "gone")
    elif kind == "file":
        _canary(folder)
    elif kind == "linked":
        other.mkdir(), folder.symlink_to(other)
    elif kind == "folder":
        folder.mkdir()
    if default_kind == "plain":
        _canary(default)
    else:
        default.symlink_to(_canary((folder if default_kind == "into" else vnx_home) / "a.txt"))
    if override:
        monkeypatch.setenv("VNX_PRIVATE_NAMES_FILE", str(_canary(vnx_home / "own.txt")))
    if refusal and not override:
        with pytest.raises(LaneUnsandboxed, match=refusal):
            deny_read_paths(vnx_home)
    else:
        assert str(folder) in deny_read_paths(vnx_home)
    assert bool(publication_names._folder_lists()[1]) is (unlisted and not override)


@pytest.mark.parametrize("override", [False, True], ids=["default", "override"])
def test_a_folder_of_name_lists_that_cannot_be_listed_refuses(vnx_home: Path, monkeypatch, override: bool) -> None:
    folder, real_iterdir = vnx_home / ".config/vnx/private-names.d", Path.iterdir
    folder.mkdir()
    if override:
        monkeypatch.setenv("VNX_PRIVATE_NAMES_FILE", str(_canary(vnx_home / "own.txt")))

    def iterdir(self):
        if self == folder:
            raise PermissionError("denied")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    for unlisted_ok in (False, True):
        with pytest.raises(LaneUnsandboxed, match="private-name lists cannot be listed"):
            deny_read_paths(vnx_home, unlisted_ok=unlisted_ok)


def test_unlistable_config_dir_refuses(worktree: Path, vnx_home: Path) -> None:
    config = vnx_home / ".config" / "vnx"
    real_iterdir = Path.iterdir

    def iterdir(self):
        if self == config:
            raise PermissionError("denied")
        return real_iterdir(self)

    with patch.object(Path, "iterdir", iterdir):
        with pytest.raises(LaneUnsandboxed, match="lane_unsandboxed: cannot list"):
            build_sandbox(worktree, "d-1", home=vnx_home)


@pytest.mark.parametrize("name", ["ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"])
def test_auth_tokens_denied_without_parent_env(worktree: Path, monkeypatch, name: str) -> None:
    monkeypatch.delenv(name, raising=False)
    entries = build_sandbox(worktree, "d-1").settings["sandbox"]["credentials"]["envVars"]
    assert {"name": name, "mode": "deny"} in entries


def test_shared_temp_dir_is_the_real_path_of_the_users_folder(monkeypatch) -> None:
    monkeypatch.setattr(os, "getuid", lambda: 4242)
    assert claude_sandbox.shared_temp_dir() == Path(os.path.realpath("/tmp")) / "claude-4242"


@pytest.mark.parametrize("stands", [(), ("-work-a", "-x),Read(y", "s", "bash-edit-diff")])
@pytest.mark.parametrize("seat", [False, True])
def test_folders_of_other_sessions_are_denied_by_pattern(
        worktree: Path, tmp_path: Path, monkeypatch, seat: bool, stands: tuple) -> None:
    shared = tmp_path.resolve() / "claude-4242"
    for name in stands:
        (shared / name).mkdir(parents=True)
    monkeypatch.setattr(claude_sandbox, "shared_temp_dir", lambda: shared)
    sb = build_sandbox(worktree, "d-1", **({"allow_write": [worktree]} if seat else {}))
    expected = [f"{shared}/-*", f"{shared}/-*/**", f"{shared}/s"]
    argv_settings = _only_settings(apply_to_argv(["--settings", "{}"], sb))
    assert argv_settings["sandbox"]["filesystem"]["denyWrite"] == expected
    for folder in (f"{shared}/-*", f"{shared}/s"):
        assert {f"Edit(/{folder})", f"Edit(/{folder}/**)"} <= set(sb.deny_rules)
    assert not any(r.startswith("Read(") and str(shared) in r for r in sb.deny_rules)
