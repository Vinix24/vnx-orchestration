"""``vnx state`` on the pip CLI: a child that cannot start is one line, not a traceback."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from vnx_cli.commands import state


@pytest.mark.parametrize("error", [OSError(7, "Argument list too long", "planted"), subprocess.SubprocessError("planted")])
def test_a_child_that_cannot_start_is_one_line_without_the_arguments(monkeypatch, capsys, error):
    def refuse(*args, **kwargs):
        raise error
    monkeypatch.setattr(state.subprocess, "run", refuse)
    assert state.vnx_state(SimpleNamespace(state_args=["planted"])) == 1
    assert capsys.readouterr().err == f"vnx state: could not start state_cli.py: {type(error).__name__}\n"
