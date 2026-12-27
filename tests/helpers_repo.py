"""Build real git repositories for engine and rule tests."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from textwrap import dedent

from wirecheck.config import load_config
from wirecheck.engine import CheckResult, run_check

_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
    "HOME": "/nonexistent",
}


class Repo:
    """A throwaway git repository: write files, commit a baseline, then simulate an agent's edit."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        env = {**os.environ, **_ENV}
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        ).stdout

    def write(self, files: dict[str, str]) -> Repo:
        for rel, text in files.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(dedent(text).lstrip("\n"), encoding="utf-8", newline="\n")
        return self

    def delete(self, *rels: str) -> Repo:
        for rel in rels:
            (self.root / rel).unlink()
        return self

    def commit(self, message: str = "base") -> Repo:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self

    def check(self, **kwargs) -> CheckResult:
        kwargs.setdefault("use_cache", False)
        return run_check(self.root, **kwargs)

    def rules(self, **kwargs) -> list[str]:
        return [f.rule for f in self.check(**kwargs).findings]

    def config(self):
        return load_config(self.root)


def findings_for(result: CheckResult, rule: str):
    return [f for f in result.findings if f.rule == rule]
