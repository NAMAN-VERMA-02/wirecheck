"""Keep throwaway repositories isolated, even under a Git-managed home directory."""

import os

import pytest


@pytest.fixture(autouse=True)
def isolate_git_discovery(tmp_path_factory, monkeypatch):
    # A test without a .git directory must not start indexing an ancestor repository.
    ceiling = str(tmp_path_factory.getbasetemp())
    previous = os.environ.get("GIT_CEILING_DIRECTORIES")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", ceiling + os.pathsep + previous if previous else ceiling)


@pytest.fixture(autouse=True)
def user_cache(tmp_path_factory, monkeypatch):
    """Caches live in the user's folder; keep the real one out of the tests."""
    folder = str(tmp_path_factory.mktemp("cache"))
    monkeypatch.setenv("LOCALAPPDATA", folder)
    monkeypatch.setenv("XDG_CACHE_HOME", folder)


@pytest.fixture(autouse=True)
def claude_home(tmp_path_factory, monkeypatch):
    """An empty Claude Code folder, so that no test reads the real logs or settings."""
    home = tmp_path_factory.mktemp("claude")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    return home
