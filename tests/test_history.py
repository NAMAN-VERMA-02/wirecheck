"""History miner (ROSE-style co-change rules) on synthetic git repositories."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from wirecheck.config import cache_dir
from wirecheck.history import (
    CACHE_FILE,
    CoChangeRule,
    History,
    default_include,
    mine_history,
    mine_transactions,
    read_transactions,
)


@pytest.fixture(autouse=True)
def _isolated_git(tmp_path, monkeypatch):
    home = tmp_path / "_home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(k, raising=False)
    for k, v in {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }.items():
        monkeypatch.setenv(k, v)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


class Repo:
    def __init__(self, path: Path):
        self.path = path
        path.mkdir()
        git(path, "init", "-q", "-b", "main")
        git(path, "config", "commit.gpgsign", "false")
        self.n = 0

    def touch(self, *files: str, msg: str = "c") -> str:
        """Commit a change to every file in ``files``."""
        self.n += 1
        for rel in files:
            p = self.path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as fh:
                fh.write(f"# change {self.n}\n")
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", f"{msg} {self.n}")
        return git(self.path, "rev-parse", "HEAD").strip()


@pytest.fixture
def repo(tmp_path) -> Repo:
    return Repo(tmp_path / "repo")


def _rule(hist: History, a: str, b: str) -> CoChangeRule | None:
    return next((r for r in hist.rules.get(a, []) if r.consequent == b), None)


def test_support_and_confidence(repo):
    for _ in range(4):
        repo.touch("app/models.py", "app/serializers.py")
    repo.touch("app/models.py")  # models alone once: confidence 4/5
    for _ in range(3):
        repo.touch("app/views.py")
    hist = mine_history(repo.path, use_cache=False)
    r = _rule(hist, "app/models.py", "app/serializers.py")
    assert r is not None and r.support == 4 and r.confidence == pytest.approx(0.8)
    back = _rule(hist, "app/serializers.py", "app/models.py")
    assert back.support == 4 and back.confidence == pytest.approx(1.0)
    assert hist.file_commits["app/models.py"] == 5
    assert hist.commits_used == 8
    assert [p.consequent for p in hist.partners("app/models.py")] == ["app/serializers.py"]
    assert hist.partners("app/models.py", min_confidence=0.81) == []
    assert hist.partners("app/models.py", min_support=5) == []
    assert hist.partners("app/views.py") == []
    assert hist.partners("unknown.py") == []


def test_only_python_antecedents_but_any_partner_type(repo):
    for _ in range(3):
        repo.touch("db/models.py", "db/schema.sql", "templates/page.html", "README.md")
    hist = mine_history(repo.path, use_cache=False)
    partners = {r.consequent for r in hist.partners("db/models.py")}
    assert partners == {"db/schema.sql", "templates/page.html"}  # .md is not a partner type
    assert "db/schema.sql" not in hist.rules  # antecedents are Python files only


def test_large_commits_are_skipped(repo):
    many = [f"pkg/m{i}.py" for i in range(31)]
    for _ in range(3):
        repo.touch(*many)
    hist = mine_history(repo.path, use_cache=False)
    assert hist.rules == {}
    assert hist.commits_skipped == 3
    hist2 = mine_history(repo.path, max_files_per_commit=40, use_cache=False)
    assert hist2.partners("pkg/m0.py")


def test_files_missing_from_head_are_ignored(repo):
    for _ in range(3):
        repo.touch("a.py", "b.py")
    git(repo.path, "rm", "-q", "b.py")
    git(repo.path, "commit", "-q", "-m", "drop b")
    hist = mine_history(repo.path, use_cache=False)
    assert hist.partners("a.py") == []
    assert "b.py" not in hist.rules


def test_renames_are_followed(repo):
    for _ in range(3):
        repo.touch("old_models.py", "serializers.py")
    git(repo.path, "mv", "old_models.py", "models.py")
    git(repo.path, "commit", "-q", "-m", "rename")
    repo.touch("models.py", "serializers.py")
    hist = mine_history(repo.path, use_cache=False)
    r = _rule(hist, "models.py", "serializers.py")
    assert r is not None and r.support == 4
    assert "old_models.py" not in hist.rules


def test_rename_chain_and_reused_name(repo):
    for _ in range(2):
        repo.touch("a.py", "partner.py")
    git(repo.path, "mv", "a.py", "b.py")
    git(repo.path, "commit", "-q", "-m", "a->b")
    git(repo.path, "mv", "b.py", "c.py")
    git(repo.path, "commit", "-q", "-m", "b->c")
    repo.touch("c.py", "partner.py")
    txs = read_transactions(repo.path)
    names = {f for _, files in txs for f in files}
    assert "a.py" not in names and "b.py" not in names
    hist = mine_history(repo.path, use_cache=False)
    assert _rule(hist, "c.py", "partner.py").support == 3


def test_merges_are_not_transactions(repo):
    repo.touch("base.py")
    git(repo.path, "checkout", "-q", "-b", "side")
    repo.touch("x.py", "y.py")
    git(repo.path, "checkout", "-q", "main")
    repo.touch("z.py")
    git(repo.path, "merge", "-q", "--no-ff", "-m", "merge", "side")
    txs = read_transactions(repo.path)
    assert len(txs) == 3  # base, side commit, main commit; the merge is skipped


def test_custom_include_and_max_commits(repo):
    for _ in range(3):
        repo.touch("a.py", "notes.txt")
    hist = mine_history(repo.path, include=lambda p: p.endswith((".py", ".txt")))
    assert {r.consequent for r in hist.partners("a.py")} == {"notes.txt"}
    assert not (cache_dir(repo.path) / CACHE_FILE).exists()  # custom predicates are not cached
    assert mine_history(repo.path, max_commits=2, use_cache=False).commits_used == 2
    assert mine_history(repo.path, max_commits=0, use_cache=False).commits_used == 0


def test_cache_roundtrip_and_invalidation(repo):
    for _ in range(3):
        repo.touch("a.py", "b.py")
    first = mine_history(repo.path)
    cache = cache_dir(repo.path) / CACHE_FILE
    assert cache.exists() and not first.from_cache
    data = json.loads(cache.read_text())
    assert data["key"]["head"] == first.head
    second = mine_history(repo.path)
    assert second.from_cache
    assert second.rules == first.rules and second.file_commits == first.file_commits
    # the cache directory is ignored, so it never shows up as a change
    assert git(repo.path, "status", "--porcelain") == ""
    # a new commit invalidates the cache
    repo.touch("a.py", "b.py")
    third = mine_history(repo.path)
    assert not third.from_cache and _rule(third, "a.py", "b.py").support == 4
    # different parameters do not reuse the entry
    assert not mine_history(repo.path, max_commits=3).from_cache


@pytest.mark.parametrize("garbage", ["{not json", "[]", '{"key": 1}', ""])
def test_corrupt_cache_is_rebuilt(repo, garbage):
    for _ in range(3):
        repo.touch("a.py", "b.py")
    mine_history(repo.path)
    cache = cache_dir(repo.path) / CACHE_FILE
    cache.write_text(garbage)
    hist = mine_history(repo.path)
    assert not hist.from_cache and hist.partners("a.py")
    assert json.loads(cache.read_text())["key"]["head"] == hist.head


def test_cache_with_matching_key_but_bad_body_is_rebuilt(repo):
    for _ in range(3):
        repo.touch("a.py", "b.py")
    mine_history(repo.path)
    cache = cache_dir(repo.path) / CACHE_FILE
    data = json.loads(cache.read_text())
    data["history"]["rules"] = {"a.py": [["b.py", "x"]]}
    cache.write_text(json.dumps(data))
    hist = mine_history(repo.path)
    assert not hist.from_cache and _rule(hist, "a.py", "b.py").support == 3


def test_empty_repo_and_non_repo(tmp_path):
    empty = Repo(tmp_path / "empty")
    hist = mine_history(empty.path)
    assert hist.commits_used == 0 and hist.rules == {}
    plain = tmp_path / "plain"
    plain.mkdir()
    assert mine_history(plain).rules == {}


def test_subdirectory_and_odd_paths(repo):
    for _ in range(3):
        repo.touch("pkg dir/módulo.py", "pkg dir/esquema.sql")
    hist = mine_history(repo.path / "pkg dir", use_cache=False)
    assert [r.consequent for r in hist.partners("pkg dir/módulo.py")] == ["pkg dir/esquema.sql"]


def test_missed_partners(repo):
    for _ in range(3):
        repo.touch("models.py", "serializers.py", "admin.py")
    hist = mine_history(repo.path, use_cache=False)
    missed = hist.missed_partners({"models.py", "admin.py"})
    assert [r.consequent for r in missed] == ["serializers.py"]
    assert hist.missed_partners({"models.py", "admin.py", "serializers.py"}) == []


def test_mine_transactions_directly():
    txs = [["a.py", "b.py"]] * 5 + [["a.py"]] * 5 + [["b.py", "c.yaml"]] * 3
    hist = mine_transactions(txs)
    r = _rule(hist, "a.py", "b.py")
    assert r.support == 5 and r.confidence == pytest.approx(0.5)
    assert _rule(hist, "b.py", "c.yaml").confidence == pytest.approx(3 / 8)
    assert hist.partners("a.py", min_confidence=0.5)[0].consequent == "b.py"
    # pairs seen once are never stored
    assert mine_transactions([["x.py", "y.py"]]).rules == {}


def test_pyw_can_trigger_and_receive_co_change_checks():
    hist = mine_transactions([["gui.pyw", "app.py"]] * 3)
    assert _rule(hist, "gui.pyw", "app.py").support == 3
    assert _rule(hist, "app.py", "gui.pyw").support == 3


def test_default_include():
    for ok in ["a.py", "a.pyi", "s.sql", "c.yaml", "c.yml", "d.json", "p.toml", "t.html", "t.jinja", "t.j2", "x.proto"]:
        assert default_include(ok), ok
    for bad in ["README.md", "img.png", "Makefile", "a.txt"]:
        assert not default_include(bad), bad


def test_history_json_roundtrip():
    hist = mine_transactions([["a.py", "b.py", "c.sql"]] * 3 + [["a.py"]])
    again = History.from_json(json.loads(json.dumps(hist.to_json())))
    assert again.rules == hist.rules and again.commits_used == hist.commits_used
