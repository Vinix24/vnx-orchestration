#!/usr/bin/env python3
"""Tests for scripts/hooks/pretooluse_worker_scope_enforce.{py,sh}.

Dispatch 20260724-worker-scope-enforce-hook. Covers the required 5-case matrix:
  (a) a bash_deny command is blocked
  (b) an out-of-scope file write is blocked
  (c) an in-scope write + an allowed command pass
  (d) explicit opt-out (a falsy VNX_ENFORCE_WORKER_PERMISSIONS) => guaranteed no-op for all of the above
  (e) a block emits the worker_scope_block audit receipt

Since 15-08 enforcement is OFF by default (the flip was reverted pending a
remeasurement with directory matching repaired): an unset flag means a pure
no-op, and a truthy VNX_ENFORCE_WORKER_PERMISSIONS opts back in. Both postures
are covered by TestDefaultEnforcement.

Plus unit coverage of evaluate() semantics (role resolution, path relativizing,
malformed payloads) and the JSON/exit-code hook contract (exit 0 always,
{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":
"deny","permissionDecisionReason":...}} on stdout only for blocks — OI-1644,
same class as OI-1643/#1789).

Audit side effects are redirected to a tmp dir via VNX_DATA_DIR +
VNX_DATA_DIR_EXPLICIT=1 so no test ever writes into real .vnx-data state.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_DIR = REPO_ROOT / "scripts" / "hooks"
HOOK_SH = HOOK_DIR / "pretooluse_worker_scope_enforce.sh"
HOOK_PY = HOOK_DIR / "pretooluse_worker_scope_enforce.py"

sys.path.insert(0, str(HOOK_DIR))
import pretooluse_worker_scope_enforce as hook  # noqa: E402

ROLE = "quality-engineer"  # bash_deny: git push*; file_write_scope: tests/**, scripts/check_*


def make_payload(
    tool_name: str,
    tool_input: dict,
    cwd: str = "/wt",
) -> str:
    return json.dumps(
        {
            "tool_name": tool_name,
            "tool_input": tool_input,
            "session_id": "test-session-worker-scope",
            "cwd": cwd,
            "transcript_path": "/tmp/test.jsonl",
        }
    )


def run_hook(
    payload: str,
    *,
    enforce: "bool | None" = True,
    role: "str | None" = ROLE,
    data_dir: "Path | None" = None,
    extra_env: "dict | None" = None,
) -> subprocess.CompletedProcess:
    """Run the .sh launcher end-to-end with a controlled environment.

    ``enforce`` tri-state:
      True  -> set VNX_ENFORCE_WORKER_PERMISSIONS=1 (explicit opt-IN)
      None  -> leave the flag unset (the 15-08 DEFAULT posture, which is OFF —
               a pure no-op)
      False -> leave the flag unset too; the explicit opt-OUT posture is
               expressed via extra_env (a falsy
               VNX_ENFORCE_WORKER_PERMISSIONS), never by "unset".
    """
    env = dict(os.environ)
    # Deterministic baseline: the gate flags must never leak in from the shell.
    env.pop("VNX_ENFORCE_WORKER_PERMISSIONS", None)
    env.pop("VNX_WORKER_ROLE", None)
    # Prevent repo-level env vars from steering YAML resolution to the main
    # repo instead of the worktree-local .vnx/worker_permissions.yaml.
    for _steer in ("PROJECT_ROOT", "VNX_PROJECT_ROOT", "VNX_HOME"):
        env.pop(_steer, None)
    if enforce is True:
        env["VNX_ENFORCE_WORKER_PERMISSIONS"] = "1"
    if role is not None:
        env["VNX_WORKER_ROLE"] = role
    if data_dir is not None:
        env["VNX_DATA_DIR"] = str(data_dir)
        env["VNX_DATA_DIR_EXPLICIT"] = "1"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(HOOK_SH)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def parse_block(stdout: str) -> dict:
    """Assert stdout is exactly one deny decision (PreToolUse hookSpecificOutput
    contract, OI-1644) and return it unwrapped as {"decision": "block",
    "reason": ...} so existing callers keep reading it unchanged."""
    lines = [ln for ln in stdout.strip().splitlines() if ln.strip()]
    assert len(lines) == 1, f"expected exactly one JSON line on stdout, got: {stdout!r}"
    data = json.loads(lines[0])
    assert "decision" not in data, "deprecated flat form must not reappear"
    hso = data["hookSpecificOutput"]
    assert hso.get("hookEventName") == "PreToolUse"
    assert hso.get("permissionDecision") == "deny"
    assert hso.get("permissionDecisionReason")
    return {"decision": "block", "reason": hso["permissionDecisionReason"]}


class HookTestCase(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.data_dir = self.tmp / "vnx-data"
        self.wt = self.tmp / "wt"
        self.wt.mkdir()


class TestEnforcementMatrix(HookTestCase):
    """The required 5-case test matrix, end-to-end through the .sh launcher."""

    def test_a_bash_deny_command_is_blocked(self):
        # git push --force is denied by quality-engineer's bash_deny_patterns
        # (W2 resolution: git push* is NOT denied for this build role — only
        # git push --force* and git push -f*).
        res = run_hook(
            make_payload("Bash", {"command": "git push --force origin main"}),
            enforce=True,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        decision = parse_block(res.stdout)
        self.assertIn("git push --force*", decision["reason"])
        self.assertIn(ROLE, decision["reason"])

    def test_b_out_of_scope_file_write_is_blocked(self):
        target = self.wt / "docs" / "x.md"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        decision = parse_block(res.stdout)
        self.assertIn("docs/x.md", decision["reason"])
        self.assertIn("file_write_scope", decision["reason"])

    def test_c_in_scope_write_and_allowed_command_pass(self):
        # In-scope write (tests/** for test-engineer) -> allow (empty stdout).
        target = self.wt / "tests" / "test_x.py"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "", res.stdout)

        # Allowed command (no bash_deny_patterns match) -> allow.
        res = run_hook(
            make_payload("Bash", {"command": "pytest -q"}),
            enforce=True,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "", res.stdout)

    def test_d_explicit_optout_is_noop(self):
        """The explicit opt-out (a falsy VNX_ENFORCE_WORKER_PERMISSIONS) makes every case pass untouched."""
        payloads = [
            make_payload("Bash", {"command": "git push origin main"}),
            make_payload(
                "Write",
                {"file_path": str(self.wt / "docs" / "x.md")},
                cwd=str(self.wt),
            ),
            make_payload("Bash", {"command": "pytest -q"}),
        ]
        for extra in ({"VNX_ENFORCE_WORKER_PERMISSIONS": "0"},):
            for payload in payloads:
                res = run_hook(
                    payload,
                    enforce=False,
                    data_dir=self.data_dir,
                    extra_env=extra,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(
                    res.stdout.strip(),
                    "",
                    f"opt-out ({extra!r}) must be a no-op, got stdout: {res.stdout!r}",
                )
        # No audit events may be emitted when enforcement is opted out.
        self.assertFalse((self.data_dir / "events").exists())

    def test_e_block_emits_audit_receipt(self):
        res = run_hook(
            make_payload("Bash", {"command": "git push --force origin main"}),
            enforce=True,
            data_dir=self.data_dir,
            extra_env={"VNX_CURRENT_DISPATCH_ID": "20260724-test-dispatch"},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        parse_block(res.stdout)

        events_file = self.data_dir / "events" / "worker_scope_block.ndjson"
        self.assertTrue(events_file.exists(), "block must emit a worker_scope_block audit event")
        records = [
            json.loads(ln)
            for ln in events_file.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["event_type"], "worker_scope_block")
        self.assertEqual(record["decision"], "block")
        self.assertEqual(record["tool_name"], "Bash")
        self.assertEqual(record["role"], ROLE)
        self.assertEqual(record["dispatch_id"], "20260724-test-dispatch")
        self.assertIn("git push --force*", record["reason"])


class TestEvaluateUnit(HookTestCase):
    """Unit coverage of evaluate() — in-process, no subprocess."""

    def _env(self, **overrides):
        env = {
            "VNX_ENFORCE_WORKER_PERMISSIONS": "1",
            "VNX_WORKER_ROLE": ROLE,
            # Prevent repo-level env vars from steering YAML resolution to the
            # main repo instead of the worktree-local .vnx/worker_permissions.yaml.
            "PROJECT_ROOT": "",
            "VNX_PROJECT_ROOT": "",
            "VNX_HOME": "",
        }
        env.update(overrides)
        return patch.dict(os.environ, env, clear=False)

    def test_flag_off_allows_deny_matching_command(self):
        payload = json.loads(make_payload("Bash", {"command": "git push origin main"}))
        with patch.dict(os.environ, {"VNX_ENFORCE_WORKER_PERMISSIONS": "0"}, clear=False):
            self.assertEqual(hook.evaluate(payload), ("allow", None))

    def test_bash_deny_block(self):
        payload = json.loads(make_payload("Bash", {"command": "git push -f origin x"}))
        with self._env():
            decision, reason = hook.evaluate(payload)
        self.assertEqual(decision, "block")
        self.assertIn("bash_deny_patterns", reason)

    def test_multiedit_out_of_scope_block(self):
        payload = json.loads(
            make_payload("MultiEdit", {"file_path": "/wt/dashboard/app.py"}, cwd="/wt")
        )
        with self._env():
            decision, reason = hook.evaluate(payload)
        self.assertEqual(decision, "block")
        self.assertIn("dashboard/app.py", reason)

    def test_edit_in_scope_allow(self):
        payload = json.loads(
            make_payload("Edit", {"file_path": "/wt/tests/test_y.py"}, cwd="/wt")
        )
        with self._env():
            self.assertEqual(hook.evaluate(payload), ("allow", None))

    def test_write_outside_cwd_tree_is_blocked(self):
        """An absolute path outside the worktree can never match a project-relative scope glob."""
        payload = json.loads(
            make_payload("Write", {"file_path": "/etc/passwd"}, cwd="/wt")
        )
        with self._env():
            decision, _ = hook.evaluate(payload)
        self.assertEqual(decision, "block")

    def test_role_unset_falls_back_to_default_profile(self):
        """Without VNX_WORKER_ROLE the role-agnostic default profile carries no
        fine-grained deny/scope lists — the hook never invents restrictions."""
        payload = json.loads(make_payload("Bash", {"command": "git push origin main"}))
        with patch.dict(os.environ, {"VNX_ENFORCE_WORKER_PERMISSIONS": "1"}, clear=False):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("VNX_WORKER_ROLE", None)
                self.assertEqual(hook.evaluate(payload), ("allow", None))

    def test_malformed_payloads_allow(self):
        with self._env():
            self.assertEqual(hook.evaluate({}), ("allow", None))
            self.assertEqual(hook.evaluate({"tool_name": "Bash"}), ("allow", None))
            self.assertEqual(
                hook.evaluate({"tool_name": "Bash", "tool_input": "nope"}),
                ("allow", None),
            )
            self.assertEqual(
                hook.evaluate({"tool_name": "Bash", "tool_input": {}}),
                ("allow", None),
            )

    def test_unrelated_tool_allow(self):
        payload = json.loads(make_payload("Read", {"file_path": "/wt/docs/x.md"}, cwd="/wt"))
        with self._env():
            self.assertEqual(hook.evaluate(payload), ("allow", None))

    def test_relative_to_cwd(self):
        self.assertEqual(
            hook._relative_to_cwd("/wt/scripts/a.py", "/wt"), "scripts/a.py"
        )
        # Outside cwd stays absolute so no project-relative glob can match it.
        self.assertEqual(
            hook._relative_to_cwd("/other/a.py", "/wt"), "/other/a.py"
        )
        # Relative paths and empty inputs pass through untouched.
        self.assertEqual(hook._relative_to_cwd("scripts/a.py", "/wt"), "scripts/a.py")
        self.assertEqual(hook._relative_to_cwd("/wt/a.py", ""), "/wt/a.py")


class TestSymlinkedPaths(HookTestCase):
    """OI-2666: cwd and target are compared on their real paths.

    ROLE (quality-engineer) file_write_scope: tests/**, scripts/check_*.
    """

    def setUp(self) -> None:
        super().setUp()
        self.real = (self.tmp / "real").resolve()
        (self.real / "tests").mkdir(parents=True)
        (self.real / "scripts").mkdir()
        self.link = self.tmp / "link"
        self.link.symlink_to(self.real)

    def _decide(self, target: str, cwd: str, dispatch_paths=None):
        payload = json.loads(make_payload("Write", {"file_path": target}, cwd=cwd))
        env = {
            "VNX_ENFORCE_WORKER_PERMISSIONS": "1",
            "VNX_WORKER_ROLE": ROLE,
            "PROJECT_ROOT": "",
            "VNX_PROJECT_ROOT": "",
            "VNX_HOME": "",
        }
        if dispatch_paths is not None:
            env["VNX_DISPATCH_PATHS"] = json.dumps(dispatch_paths)
        with patch.dict(os.environ, env, clear=False):
            if dispatch_paths is None:
                os.environ.pop("VNX_DISPATCH_PATHS", None)
            return hook.evaluate(payload)

    def test_symlinked_target_with_real_cwd_in_scope_allowed(self):
        target = str(self.link / "tests" / "test_x.py")
        self.assertEqual(self._decide(target, str(self.real)), ("allow", None))

    def test_symlinked_target_in_scope_allowed_under_dispatch_paths(self):
        target = str(self.link / "tests" / "test_x.py")
        self.assertEqual(
            self._decide(target, str(self.real), ["tests/"]), ("allow", None)
        )

    def test_symlinked_target_outside_scope_still_blocked(self):
        target = str(self.link / "docs" / "x.md")
        (self.real / "docs").mkdir()
        decision, reason = self._decide(target, str(self.real))
        self.assertEqual(decision, "block")
        self.assertIn("docs/x.md", reason)
        decision, _ = self._decide(
            str(self.link / "scripts" / "x.py"), str(self.real), ["tests/"]
        )
        self.assertEqual(decision, "block")

    def test_directory_symlink_pointing_outside_is_blocked(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.real / "tests").rmdir()
        (self.real / "tests").symlink_to(outside)
        decision, reason = self._decide(
            str(self.real / "tests" / "test_x.py"), str(self.real)
        )
        self.assertEqual(decision, "block")
        self.assertIn("outside", reason)
        decision, _ = self._decide(
            str(self.link / "tests" / "test_x.py"), str(self.link)
        )
        self.assertEqual(decision, "block")

    def test_target_outside_cwd_keeps_the_existing_reason(self):
        decision, reason = self._decide(str(self.tmp / "elsewhere.py"), str(self.real))
        self.assertEqual(decision, "block")
        self.assertIn(
            f"worker-scope: write target '{self.tmp / 'elsewhere.py'}' is outside "
            f"file_write_scope for role '{ROLE}'",
            reason,
        )

    def test_final_component_symlink_stays_visible(self):
        """A symlink as the last component is not resolved: the name is what the scope sees."""
        (self.real / "scripts" / "evil.py").symlink_to(self.real / "tests")
        rel = hook._relative_to_cwd(
            str(self.link / "scripts" / "evil.py"), str(self.real)
        )
        self.assertEqual(rel, "scripts/evil.py")

    def test_relative_to_cwd_resolves_both_sides(self):
        self.assertEqual(
            hook._relative_to_cwd(str(self.link / "tests" / "a.py"), str(self.real)),
            "tests/a.py",
        )
        self.assertEqual(
            hook._relative_to_cwd(str(self.real / "tests" / "a.py"), str(self.link)),
            "tests/a.py",
        )
        outside = str(self.tmp / "nope" / "a.py")
        self.assertEqual(hook._relative_to_cwd(outside, str(self.real)), outside)


class TestDefaultEnforcement(HookTestCase):
    """15-08 flip REVERTED: enforcement is OFF by default — no env flag means a
    pure no-op. A truthy VNX_ENFORCE_WORKER_PERMISSIONS opts back in and
    re-activates the boundary. These call hook.evaluate() directly (no
    subprocess) and assert on the returned decision.
    """

    @contextmanager
    def _env(self, **overrides):
        env = {
            "VNX_WORKER_ROLE": ROLE,
            # Prevent repo-level env vars from steering YAML resolution.
            "PROJECT_ROOT": "",
            "VNX_PROJECT_ROOT": "",
            "VNX_HOME": "",
        }
        env.update(overrides)
        with patch.dict(os.environ, env, clear=False):
            if "VNX_ENFORCE_WORKER_PERMISSIONS" not in overrides:
                os.environ.pop("VNX_ENFORCE_WORKER_PERMISSIONS", None)
            yield

    def test_default_off_allows_write_outside_dispatch_paths(self):
        # Unset flag → enforcement OFF → the hook is a no-op, even for a write
        # that WOULD be blocked under enforcement (in role scope tests/** but
        # outside the dispatch's declared tests/test_x.py).
        payload = json.loads(
            make_payload("Write", {"file_path": "/wt/tests/test_other.py"}, cwd="/wt")
        )
        with self._env(VNX_DISPATCH_PATHS=json.dumps(["tests/test_x.py"])):
            self.assertEqual(hook.evaluate(payload), ("allow", None))

    def test_explicit_optin_blocks_write_outside_dispatch_paths(self):
        payload = json.loads(
            make_payload("Write", {"file_path": "/wt/tests/test_other.py"}, cwd="/wt")
        )
        with self._env(
            VNX_DISPATCH_PATHS=json.dumps(["tests/test_x.py"]),
            VNX_ENFORCE_WORKER_PERMISSIONS="1",
        ):
            decision, reason = hook.evaluate(payload)
        self.assertEqual(decision, "block")
        self.assertIn("tests/test_other.py", reason)

    def test_explicit_optin_allows_write_within_dispatch_paths(self):
        payload = json.loads(
            make_payload("Write", {"file_path": "/wt/tests/test_x.py"}, cwd="/wt")
        )
        with self._env(
            VNX_DISPATCH_PATHS=json.dumps(["tests/test_x.py"]),
            VNX_ENFORCE_WORKER_PERMISSIONS="1",
        ):
            self.assertEqual(hook.evaluate(payload), ("allow", None))

    def test_report_write_allowed_default_and_optin(self):
        target = self.data_dir / "unified_reports" / "dispatch-X.md"
        payload = json.loads(make_payload("Write", {"file_path": str(target)}, cwd="/wt"))
        # Allowed under the default-OFF no-op AND under an explicit opt-in.
        with self._env(
            VNX_DATA_DIR=str(self.data_dir),
            VNX_DATA_DIR_EXPLICIT="1",
        ):
            self.assertEqual(hook.evaluate(payload), ("allow", None))
        with self._env(
            VNX_DATA_DIR=str(self.data_dir),
            VNX_DATA_DIR_EXPLICIT="1",
            VNX_ENFORCE_WORKER_PERMISSIONS="1",
        ):
            self.assertEqual(hook.evaluate(payload), ("allow", None))


class TestLaneReportPath(HookTestCase):
    """VNX_REPORT_PATH: the lane-assigned report file (and its junit sibling) is writable."""

    def setUp(self) -> None:
        super().setUp()
        self.rdir = self.tmp / ".vnx" / "report"
        self.rdir.mkdir(parents=True)

    def _decide(self, path, tool="Write", report_path="UNSET"):
        key = "file_path"
        payload = {"tool_name": tool, "tool_input": {key: str(path)}, "cwd": "/wt"}
        env = {
            "VNX_WORKER_ROLE": ROLE,
            "PROJECT_ROOT": "",
            "VNX_PROJECT_ROOT": "",
            "VNX_HOME": "",
            "VNX_DATA_DIR": str(self.data_dir),
            "VNX_DATA_DIR_EXPLICIT": "1",
            "VNX_ENFORCE_WORKER_PERMISSIONS": "1",
        }
        if report_path != "UNSET":
            env["VNX_REPORT_PATH"] = report_path
        with patch.dict(os.environ, env, clear=False):
            if report_path == "UNSET":
                os.environ.pop("VNX_REPORT_PATH", None)
            return hook.evaluate(payload)[0]

    def test_a_report_and_junit_allowed(self):
        rp = str(self.rdir / "d-1.md")
        self.assertEqual(self._decide(rp, report_path=rp), "allow")
        self.assertEqual(self._decide(self.rdir / "d-1.junit.xml", report_path=rp), "allow")
        self.assertEqual(self._decide(rp, tool="Edit", report_path=rp), "allow")

    def test_b_everything_else_refused(self):
        rp = str(self.rdir / "d-1.md")
        for name in ("d-2.md", "other.txt", "d-1.md.bak", "d-2.junit.xml"):
            self.assertEqual(self._decide(self.rdir / name, report_path=rp), "block", name)
        self.assertEqual(self._decide(self.rdir, report_path=rp), "block")
        self.assertEqual(self._decide(self.tmp / ".vnx" / "d-1.md", report_path=rp), "block")

    def test_c_dotdot_and_symlinks_judged_by_target(self):
        rp = str(self.rdir / "d-1.md")
        same = self.rdir / "sub" / ".." / "d-1.md"
        self.assertEqual(self._decide(same, report_path=rp), "allow")
        other = self.rdir / "sub" / ".." / "d-2.md"
        self.assertEqual(self._decide(other, report_path=rp), "block")
        elsewhere = self.tmp / "elsewhere.txt"
        evil = self.rdir / "evil.md"
        evil.symlink_to(elsewhere)
        self.assertEqual(self._decide(evil, report_path=rp), "block")
        alias = self.rdir / "alias.md"
        alias.symlink_to(self.rdir / "d-1.md")
        self.assertEqual(self._decide(alias, report_path=rp), "allow")

    def test_d_unset_or_empty_refused_as_before(self):
        target = self.rdir / "d-1.md"
        self.assertEqual(self._decide(target), "block")
        self.assertEqual(self._decide(target, report_path=""), "block")

    def test_e_unified_reports_exemption_holds(self):
        target = self.data_dir / "unified_reports" / "d-1.md"
        self.assertEqual(self._decide(target), "allow")
        self.assertEqual(self._decide(target, report_path=str(self.rdir / "d-1.md")), "allow")


class TestHookContract(HookTestCase):
    """Hook contract: exit 0 always; stdout empty unless blocking."""

    def test_block_uses_hookspecificoutput_envelope(self):
        """OI-1644 regression guard: PreToolUse must use hookSpecificOutput.
        permissionDecision, not the deprecated flat {"decision":"block"} form
        (that form is the PostToolUse/Stop/UserPromptSubmit contract and is
        silently ignored for PreToolUse — the bug this fix closes; same class
        as OI-1643, fixed for the other two hooks in #1789).
        """
        res = run_hook(
            make_payload("Bash", {"command": "git push --force origin main"}),
            enforce=True,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = [ln for ln in res.stdout.strip().splitlines() if ln.strip()]
        self.assertEqual(
            len(lines), 1, f"expected exactly one JSON line on stdout, got: {res.stdout!r}"
        )
        data = json.loads(lines[0])
        self.assertNotIn("decision", data, "deprecated flat form must not reappear")
        hso = data["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertEqual(hso["permissionDecision"], "deny")
        self.assertTrue(hso["permissionDecisionReason"])

    def test_malformed_json_stdin_allow(self):
        res = run_hook("not json at all", enforce=True, data_dir=self.data_dir)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), "")

    def test_empty_stdin_allow(self):
        res = run_hook("", enforce=True, data_dir=self.data_dir)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), "")

    def test_core_missing_fails_open(self):
        """If the .py core is absent the launcher must exit 0 with no output."""
        import shutil
        import stat
        import tempfile as _tempfile

        with _tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            shutil.copy(HOOK_SH, td_path / HOOK_SH.name)
            (td_path / HOOK_SH.name).chmod(
                (td_path / HOOK_SH.name).stat().st_mode | stat.S_IXUSR
            )
            res = subprocess.run(
                ["bash", str(td_path / HOOK_SH.name)],
                input=make_payload("Bash", {"command": "git push origin main"}),
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "VNX_ENFORCE_WORKER_PERMISSIONS": "1",
                    "VNX_WORKER_ROLE": ROLE,
                },
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "")


class TestUnknownRoleFallback(HookTestCase):
    """Unknown role → fallback code-worker profile with restrictive file_write_scope.

    Proves the fallback is genuinely restrictive on the file-write dimension
    (depth-limited patterns, no blank-check empty list) while remaining
    functional for in-scope worktree writes and report-path writes.
    """

    UNKNOWN = "nonexistent-role-fallback-test"

    def test_out_of_scope_file_write_is_blocked_for_unknown_role(self):
        """An unknown role must NOT silently allow writes outside the depth-limited scope."""
        # 7 segments — the deepest pattern is */*/*/*/*/* (6 segments).
        target = self.wt / "a" / "b" / "c" / "d" / "e" / "f" / "out.md"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            role=self.UNKNOWN,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        decision = parse_block(res.stdout)
        self.assertIn("file_write_scope", decision["reason"])
        self.assertIn("code-worker", decision["reason"])

    def test_in_scope_worktree_write_allowed_for_unknown_role(self):
        """An unknown role can still write within the depth-limited scope."""
        target = self.wt / "src" / "app.py"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            role=self.UNKNOWN,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "", res.stdout)

    def test_absolute_path_write_blocked_for_unknown_role(self):
        """An absolute path outside the worktree cannot match depth-limited patterns."""
        res = run_hook(
            make_payload("Write", {"file_path": "/etc/passwd"}, cwd=str(self.wt)),
            enforce=True,
            role=self.UNKNOWN,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        decision = parse_block(res.stdout)
        self.assertIn("file_write_scope", decision["reason"])

    def test_report_path_write_exempt_for_unknown_role(self):
        """A write to VNX_DATA_DIR/unified_reports/ is exempt from scope (report obligation)."""
        reports_dir = self.data_dir / "unified_reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        target = reports_dir / "dispatch-X.md"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            role=self.UNKNOWN,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "", res.stdout)

    def test_fallback_warning_fires_for_unknown_role(self):
        """The WARNING fires when falling back to code-worker for an unknown role."""
        res = run_hook(
            make_payload("Bash", {"command": "pytest -q"}),
            enforce=True,
            role=self.UNKNOWN,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("code-worker", res.stderr)

    def test_git_push_not_blocked_by_fallback_no_bash_deny(self):
        """The fallback profile has no bash_deny_patterns — git push is allowed.

        This is by design: the fallback code-worker needs to push. The restriction
        is on file_write_scope, not on bash commands.
        """
        res = run_hook(
            make_payload("Bash", {"command": "git push origin main"}),
            enforce=True,
            role=self.UNKNOWN,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "", res.stdout)


class TestRefusedPolicyFailsClosed(HookTestCase):
    """A refused policy of a known role blocks the tool call (permissions P2 r3).

    The code-worker fallback can write, so a read-only role with a broken policy
    source must not receive it: Bash and every write-like tool block with the
    reason slug. Only ``UnknownRoleError`` keeps the code-worker fallback.
    """

    REASONS = ("source-empty", "source-broken-yaml", "yaml-unavailable",
               "source-malformed", "unknown-source-key")
    WRITE_TOOLS = ("Write", "Edit", "MultiEdit")

    def _decide(self, tool, tool_input, role, *, raises=None, yaml_text=None,
                no_yaml_module=False):
        root = self.tmp / "proj"
        (root / ".vnx").mkdir(parents=True, exist_ok=True)
        if yaml_text is not None:
            (root / ".vnx" / "worker_permissions.yaml").write_text(yaml_text)
        payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(self.wt)}
        env = {
            "VNX_ENFORCE_WORKER_PERMISSIONS": "1",
            "VNX_WORKER_ROLE": role,
            "VNX_PROJECT_ROOT": str(root),
            "PROJECT_ROOT": "",
            "VNX_HOME": "",
        }
        mods = {"yaml": None} if no_yaml_module else {}
        with patch.dict(os.environ, env, clear=False), patch.dict(sys.modules, mods):
            if raises is None:
                return hook.evaluate(payload)
            exc = hook.PermissionPolicyRefused("refused", raises)
            with patch.object(hook, "resolve_worker_profile", side_effect=exc):
                return hook.evaluate(payload)

    def _all_blocked(self, role, **kw):
        in_scope = str(self.wt / "src" / "app.py")
        calls = [("Bash", {"command": "pytest -q"})] + [
            (t, {"file_path": in_scope}) for t in self.WRITE_TOOLS]
        for tool, tool_input in calls:
            decision, reason = self._decide(tool, tool_input, role, **kw)
            self.assertEqual(decision, "block", (tool, reason))
            self.assertIn(f"for role '{role}'; tool call blocked", reason)
            self.assertNotIn("code-worker", reason)
            yield reason

    def test_every_reason_blocks_bash_and_writes_for_read_only_and_code_roles(self):
        for role in ("code-reviewer", "backend-developer"):
            for slug in self.REASONS:
                for reason in self._all_blocked(role, raises=slug):
                    self.assertIn(f"permission policy refused ({slug})", reason)

    def test_real_sources_block_with_their_slug(self):
        cases = (
            ("source-empty", dict(yaml_text="")),
            ("source-broken-yaml", dict(yaml_text="profiles: [unclosed")),
            ("yaml-unavailable", dict(yaml_text="profiles: {}\n", no_yaml_module=True)),
        )
        for slug, kw in cases:
            for reason in self._all_blocked("code-reviewer", **kw):
                self.assertIn(f"({slug})", reason)

    def test_write_with_no_path_still_blocks(self):
        decision, _ = self._decide("Write", {}, "code-reviewer", raises="source-empty")
        self.assertEqual(decision, "block")

    def test_read_only_tools_stay_allowed(self):
        for tool in ("Read", "Grep", "Glob", "WebFetch", "TodoWrite"):
            decision, reason = self._decide(
                tool, {"file_path": "x"}, "code-reviewer", raises="source-empty")
            self.assertEqual((decision, reason), ("allow", None), tool)

    def test_message_carries_no_policy_content(self):
        _, reason = self._decide("Bash", {"command": "ls"}, "code-reviewer",
                                 raises="source-empty")
        self.assertNotIn("allowed_tools", reason)

    def test_end_to_end_empty_source_blocks_through_the_launcher(self):
        root = self.tmp / "proj-e2e"
        (root / ".vnx").mkdir(parents=True)
        (root / ".vnx" / "worker_permissions.yaml").write_text("")
        target = self.wt / "src" / "out.md"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            role="backend-developer",
            data_dir=self.data_dir,
            extra_env={"VNX_PROJECT_ROOT": str(root)},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("permission policy refused (source-empty)", parse_block(res.stdout)["reason"])

    def _resolve_decide(self, tool, tool_input, role):
        env = {"VNX_ENFORCE_WORKER_PERMISSIONS": "1", "VNX_WORKER_ROLE": role}
        payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(self.wt)}
        with patch.dict(os.environ, env, clear=False):
            return hook.evaluate(payload)

    def test_any_other_resolution_exception_blocks_with_policy_resolution_error(self):
        for tool, tool_input in (("Bash", {"command": "ls"}),
                                 ("Write", {"file_path": str(self.wt / "src" / "a.py")})):
            for role in ("code-reviewer", "backend-developer"):
                with patch.object(hook, "resolve_worker_profile",
                                  side_effect=RuntimeError("secret policy text")):
                    decision, reason = self._resolve_decide(tool, tool_input, role)
                self.assertEqual(decision, "block", (tool, role))
                self.assertIn("policy-resolution-error: RuntimeError", reason)
                self.assertNotIn("secret policy text", reason)

    def test_resolution_exception_keeps_read_only_tools_allowed(self):
        with patch.object(hook, "resolve_worker_profile", side_effect=RuntimeError("x")):
            decision, _ = self._resolve_decide("Read", {"file_path": "x"}, "code-reviewer")
        self.assertEqual(decision, "allow")

    def test_non_string_key_source_blocks_the_in_scope_write(self):
        decision, reason = self._decide(
            "Write", {"file_path": str(self.wt / "src" / "app.py")}, "code-reviewer",
            yaml_text="profiles:\n  code-reviewer:\n    1: []\n    unexpected: []\n")
        self.assertEqual(decision, "block")
        self.assertIn("(source-malformed)", reason)

    def test_unknown_role_error_keeps_the_fallback_when_patched(self):
        exc = hook.UnknownRoleError("absent")
        with patch.object(hook, "resolve_worker_profile", side_effect=exc):
            decision, _ = self._resolve_decide(
                "Write", {"file_path": str(self.wt / "src" / "app.py")}, "ghost-role")
        self.assertEqual(decision, "allow")

    def test_malformed_payload_stays_fail_open(self):
        with patch.object(hook, "resolve_worker_profile", side_effect=RuntimeError("x")):
            decision, _ = self._resolve_decide(None, "not-a-dict", "code-reviewer")
        self.assertEqual(decision, "allow")

    def test_unknown_role_still_falls_back_to_the_code_worker(self):
        root = self.tmp / "proj2"
        (root / ".vnx").mkdir(parents=True)
        (root / ".vnx" / "worker_permissions.yaml").write_text("profiles: {}\n")
        far = self.wt / "a" / "b" / "c" / "d" / "e" / "f" / "out.md"
        env = {
            "VNX_ENFORCE_WORKER_PERMISSIONS": "1",
            "VNX_WORKER_ROLE": "nonexistent-role-fallback-test",
            "VNX_PROJECT_ROOT": str(root),
            "PROJECT_ROOT": "",
            "VNX_HOME": "",
        }
        with patch.dict(os.environ, env, clear=False):
            near = hook.evaluate({"tool_name": "Write", "cwd": str(self.wt),
                                  "tool_input": {"file_path": str(self.wt / "src" / "a.py")}})
            out = hook.evaluate({"tool_name": "Write", "cwd": str(self.wt),
                                 "tool_input": {"file_path": str(far)}})
        self.assertEqual(near, ("allow", None))
        self.assertEqual(out[0], "block")
        self.assertIn("code-worker", out[1])


class TestDispatchPathsNarrowing(HookTestCase):
    """OI-1196: VNX_DISPATCH_PATHS narrows file_write_scope, never widens it.

    ROLE (quality-engineer) file_write_scope: tests/**, scripts/check_*.
    """

    def test_write_within_dispatch_scope_and_role_scope_allowed(self):
        target = self.wt / "tests" / "test_x.py"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            data_dir=self.data_dir,
            extra_env={"VNX_DISPATCH_PATHS": json.dumps(["tests/test_x.py"])},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "", res.stdout)

    def test_write_within_role_scope_but_outside_dispatch_scope_blocked(self):
        """In role scope (tests/**) but not declared by this dispatch -> blocked."""
        target = self.wt / "tests" / "test_other.py"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            data_dir=self.data_dir,
            extra_env={"VNX_DISPATCH_PATHS": json.dumps(["tests/test_x.py"])},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        decision = parse_block(res.stdout)
        self.assertIn("tests/test_other.py", decision["reason"])
        self.assertIn("narrowed by this dispatch", decision["reason"])

    def test_dispatch_scope_wider_than_role_scope_never_widens(self):
        """docs/** is outside quality-engineer's role scope entirely — declaring it
        in dispatch_paths must NOT unlock it (OI-1196 hard rule)."""
        target = self.wt / "docs" / "x.md"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            data_dir=self.data_dir,
            extra_env={"VNX_DISPATCH_PATHS": json.dumps(["docs/x.md"])},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        decision = parse_block(res.stdout)
        self.assertIn("docs/x.md", decision["reason"])

    def test_read_access_dispatch_path_does_not_grant_write(self):
        """A dispatch path declared access=read must not open up write there."""
        target = self.wt / "tests" / "test_x.py"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            data_dir=self.data_dir,
            extra_env={"VNX_DISPATCH_PATHS": json.dumps(["tests/test_x.py:read"])},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        decision = parse_block(res.stdout)
        self.assertIn("tests/test_x.py", decision["reason"])

    def test_no_dispatch_paths_env_var_is_unchanged_behavior(self):
        """No VNX_DISPATCH_PATHS at all -> identical to pre-OI-1196 role-only check."""
        target = self.wt / "tests" / "test_x.py"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "", res.stdout)

    def test_malformed_dispatch_paths_env_fails_open_to_role_scope_only(self):
        """Malformed VNX_DISPATCH_PATHS must not crash or widen — it degrades to
        'no extra narrowing', with the role check still fully enforced."""
        # In-scope write still allowed (role check alone still applies).
        target = self.wt / "tests" / "test_x.py"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            data_dir=self.data_dir,
            extra_env={"VNX_DISPATCH_PATHS": "not json"},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "", res.stdout)

        # Out-of-role-scope write is still blocked — malformed data never widens.
        target2 = self.wt / "docs" / "x.md"
        res2 = run_hook(
            make_payload("Write", {"file_path": str(target2)}, cwd=str(self.wt)),
            enforce=True,
            data_dir=self.data_dir,
            extra_env={"VNX_DISPATCH_PATHS": "not json"},
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        decision = parse_block(res2.stdout)
        self.assertIn("docs/x.md", decision["reason"])


class TestReportPathExemption(HookTestCase):
    """Report obligation: writes to $VNX_DATA_DIR/unified_reports/ are exempt from scope."""

    def test_known_role_report_write_exempt(self):
        """Even with a restrictive file_write_scope, report writes are allowed."""
        reports_dir = self.data_dir / "unified_reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        target = reports_dir / "dispatch-X.md"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            role=ROLE,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "", res.stdout)

    def test_known_role_non_report_outside_scope_still_blocked(self):
        """The exemption is narrow: non-report writes outside scope are still blocked."""
        target = self.wt / "docs" / "x.md"
        res = run_hook(
            make_payload("Write", {"file_path": str(target)}, cwd=str(self.wt)),
            enforce=True,
            role=ROLE,
            data_dir=self.data_dir,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        decision = parse_block(res.stdout)
        self.assertIn("docs/x.md", decision["reason"])


class TestSubprocessLaneMarker(HookTestCase):
    """E4 marker — subprocess lane (``claude -p``) hook discoverability.

    What this test proves (statically, in-PR):
      1. The subprocess lane (scripts/lib/subprocess_adapter.py) never passes a
         ``--settings`` flag, so a headless ``claude -p`` spawn falls back to the
         same cwd-based settings discovery that the spike proved live for the
         tmux lane (E1/E2) — the discovery mechanism is identical by construction.
      2. The hook assets exist and are executable.

    The tmux lane's registration test (the hook command anchored at the fabric
    install root, OI-1089 finding 1) went with that lane on 2026-09-18; the
    registration function lived in it.

    What remains DEFERRED (explicit, per spike E4 recommendation): a live-fire
    marker test proving a PreToolUse hook actually fires inside a real
    ``claude -p`` process. That cannot be proven in this PR: it requires spawning
    a live provider subprocess, which (a) is blocked by design inside this repo by
    scripts/hooks/pretooluse_block_raw_claude_spawn.sh (raw claude -p spawns are
    governance-bypass blocks), and (b) consumes provider quota for a question the
    spike already scoped to a dedicated subprocess-lane dispatch. Until that
    dispatch runs, treat subprocess-lane enforcement as assume-until-proven: the
    coarse launch-time posture (--allowedTools/--permission-mode, ADR-012) remains
    the enforcement layer of record for that lane.
    """

    def test_subprocess_lane_has_no_settings_flag(self):
        src = (REPO_ROOT / "scripts" / "lib" / "subprocess_adapter.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn(
            "--settings",
            src,
            "subprocess lane must not override settings discovery with --settings; "
            "cwd-based discovery is the mechanism the worktree hook wiring relies on",
        )

    def test_hook_assets_exist_and_launcher_is_executable(self):
        self.assertTrue(HOOK_PY.exists())
        self.assertTrue(HOOK_SH.exists())
        self.assertTrue(
            os.access(HOOK_SH, os.X_OK),
            "launcher must be executable for the settings registration to work",
        )


class TestBashWriteTargetsFailClosed(HookTestCase):
    """OI-3389 (HB-11): under VNX_GUARD_FAIL_CLOSED a Bash redirect/tee target is judged as a Write."""

    BLOCKED = ["echo probe > outside_scope.txt", "echo x >> /abs/path/outside.txt",
               "printf x | tee -a out.txt", "cat a 2> err.log", 'echo "unterminated > x']

    @contextmanager
    def _env(self, fail_closed: bool):
        env = {"VNX_ENFORCE_WORKER_PERMISSIONS": "1", "VNX_DISPATCH_PATHS": json.dumps(["claudedocs"]),
               "VNX_DATA_DIR": str(self.data_dir), "VNX_DATA_DIR_EXPLICIT": "1",
               "PROJECT_ROOT": "", "VNX_PROJECT_ROOT": "", "VNX_HOME": ""}
        with patch.dict(os.environ, env, clear=False):
            for name in ("VNX_WORKER_ROLE", "VNX_GUARD_FAIL_CLOSED", "VNX_REPORT_PATH", "VNX_DISPATCH_TMPDIR"):
                os.environ.pop(name, None)
            if fail_closed:
                os.environ["VNX_GUARD_FAIL_CLOSED"] = "1"
            yield

    def _allowed(self):
        report = self.data_dir / "unified_reports" / "r.md"
        return ["echo x > claudedocs/ok.md", "echo x 2>&1", "echo x > /dev/null", f"echo x > {report}",
                f"echo x | tee {self.wt}/claudedocs/a.md", "ls >&2"]

    def _decide(self, command: str, fail_closed: bool):
        payload = json.loads(make_payload("Bash", {"command": command}, cwd=str(self.wt)))
        with self._env(fail_closed):
            return hook.evaluate(payload)

    def test_out_of_scope_targets_and_unparseable_commands_block(self):
        for command in self.BLOCKED:
            with self.subTest(command=command):
                decision, reason = self._decide(command, True)
                self.assertEqual(decision, "block")
                if "unterminated" in command:
                    self.assertIn("cannot be tokenized", reason)
                else:
                    self.assertIn("is outside file_write_scope narrowed by this dispatch", reason)
        self.assertIn("'outside_scope.txt'", self._decide(self.BLOCKED[0], True)[1])
        self.assertIn("'/abs/path/outside.txt'", self._decide(self.BLOCKED[1], True)[1])

    def test_in_scope_streams_fd_dup_and_report_dir_allow(self):
        for command in self._allowed():
            with self.subTest(command=command):
                self.assertEqual(self._decide(command, True), ("allow", None))

    def test_bypass_shapes_block(self):
        for command in ["true;>out", "echo x &> out", "echo x >| out", "x >& out",
                        "echo x > claudedocs/../out", "cd .. && echo x > claudedocs/a.md",
                        "echo x > $HOME/a", "echo x | tee -- -a", "ls\ntee out"]:
            with self.subTest(command=command):
                self.assertEqual(self._decide(command, True)[0], "block")

    UNINSPECTABLE = {'echo "$(printf replaced > outside.txt)"': "command substitution",
                     "echo $(printf replaced > outside.txt)": "command substitution",
                     "echo `printf x > outside.txt`": "command substitution", "echo $((1+2))": "command substitution",
                     "cat <(echo x)": "process substitution", "echo x > >(cat)": "process substitution",
                     "bash -c 'echo x > outside.txt'": "nested shell 'bash -c'",
                     "/bin/sh -ec 'echo x > outside.txt'": "nested shell '/bin/sh -ec'",
                     "eval 'echo x > outside.txt'": "eval", "true && env eval 'echo x > o'": "eval",
                     "> /dev/null X=1 eval 'echo x > o'": "eval"}
    UNRESOLVED = ["printf replaced | tee claudedocs/{../outside.txt,ok.md}", "echo x > claudedocs/*.md",
                  "echo x > claudedocs/a?.md", "echo x > claudedocs/[ab].md", "echo x > 'claudedocs/{a}.md'"]

    def test_uninspectable_commands_block_and_name_what_was_found(self):
        for command, found in self.UNINSPECTABLE.items():
            with self.subTest(command=command):
                decision, reason = self._decide(command, True)
                self.assertEqual((decision, f"contains {found}" in reason), ("block", True), reason)

    def test_glob_brace_and_dotdot_targets_block_as_unresolvable(self):
        for command in self.UNRESOLVED + ["echo x | tee claudedocs/a/../../out.txt"]:
            with self.subTest(command=command):
                decision, reason = self._decide(command, True)
                self.assertEqual((decision, "cannot be resolved before the command runs" in reason), ("block", True))

    def test_braces_and_shell_names_outside_targets_still_allow(self):
        for command in ["echo '{a,b}'", "ls claudedocs", "grep -c bash claudedocs/a.md", "echo eval",
                        "echo x > claudedocs/a..b.md"]:
            with self.subTest(command=command):
                self.assertEqual(self._decide(command, True), ("allow", None))

    def test_without_the_flag_every_decision_is_unchanged(self):
        for command in self.BLOCKED + self._allowed() + list(self.UNINSPECTABLE) + self.UNRESOLVED:
            with self.subTest(command=command):
                self.assertEqual(self._decide(command, False), ("allow", None))

    def test_codex_adapter_denies_exec_command_redirect_with_the_guard_tag(self):
        import hashlib

        event = {"tool_name": "exec_command", "tool_input": {"cmd": "echo probe > outside_scope.txt"},
                 "cwd": str(self.wt)}
        env = {k: v for k, v in os.environ.items()
               if k not in ("VNX_WORKER_ROLE", "VNX_GUARD_FAIL_CLOSED", "PROJECT_ROOT", "VNX_PROJECT_ROOT", "VNX_HOME")}
        env.update({"VNX_ENFORCE_WORKER_PERMISSIONS": "1", "VNX_DISPATCH_PATHS": json.dumps(["claudedocs"]),
                    "VNX_DATA_DIR": str(self.data_dir), "VNX_DATA_DIR_EXPLICIT": "1",
                    "VNX_STATE_DIR": str(self.tmp / "state")})
        done = subprocess.run(
            [sys.executable, str(HOOK_DIR / "codex_hook_adapter.py"), "--sha256",
             hashlib.sha256(HOOK_SH.read_bytes()).hexdigest(), "--timeout", "20", str(HOOK_SH)],
            input=json.dumps(event), capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertTrue(out["permissionDecisionReason"].startswith(
            "[vnx-guard pretooluse_worker_scope_enforce.sh] worker-scope: write target 'outside_scope.txt'"),
            out["permissionDecisionReason"])


if __name__ == "__main__":
    unittest.main()
