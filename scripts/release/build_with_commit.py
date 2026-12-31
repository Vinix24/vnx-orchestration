"""The ``build_py`` of the wheel (``[tool.setuptools.cmdclass]``): it writes the source commit into the package."""
from __future__ import annotations

import sys
from pathlib import Path

from setuptools.command.build_py import build_py

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from engine_commit import COMMIT_FILE, source_commit  # noqa: E402


class BuildWithCommit(build_py):
    def run(self) -> None:
        super().run()
        if self.editable_mode:
            return  # an editable install runs from the checkout, where git answers
        target = Path(self.build_lib) / "vnx_orchestration" / COMMIT_FILE
        target.unlink(missing_ok=True)  # build/ can hold the file of an earlier build
        commit, why = source_commit(Path.cwd())
        if commit is None:
            print(f"vnx build: NO COMMIT in this package ({why}): it refuses every dispatch", file=sys.stderr)
            return
        target.write_text(commit + "\n", encoding="utf-8")
        print(f"vnx build: commit {commit}", file=sys.stderr)
