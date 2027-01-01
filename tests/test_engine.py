"""Engine behaviour: modes of operation, robustness, cache, result helpers."""

import json
import subprocess

import pytest

from helpers_repo import Repo, findings_for
from wirecheck.engine import FAST_RULES, run_check
from wirecheck.index import _cache_path
from wirecheck.model import Severity

BASE = {
    "app/__init__.py": "",
    "app/core.py": "def real(x):\n    return x\n",
    "app/api.py": "from app.core import real\n\ndef go():\n    return real(1)\n",
}


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path / "r").write(BASE).commit()


def test_clean_tree_has_no_findings(repo):
    result = repo.check()
    assert result.findings == [] and result.files_checked == [] and not result.failed(Severity.INFO)


def test_working_tree_change_is_found_and_counts(repo):
    repo.write({"app/api.py": "from app.core import fake\n"})
    result = repo.check()
    assert [f.rule for f in result.findings] == ["WC101"]
    assert result.counts() == {"error": 1, "warning": 0, "info": 0}
    assert result.failed(Severity.ERROR) and result.base == "HEAD"


def test_staged_mode_reads_the_index_not_the_worktree(repo):
    repo.write({"app/api.py": "from app.core import fake\n"})
    repo.git("add", "app/api.py")
    repo.write({"app/api.py": "from app.core import real\n"})  # unstaged fix
    assert findings_for(repo.check(staged=True), "WC101")
    assert not findings_for(repo.check(), "WC101")


def test_paths_restricts_the_change_set(repo):
    repo.write({"app/api.py": "from app.core import fake\n", "app/other.py": "from app.core import nope\n"})
    result = repo.check(paths=["app/other.py"])
    assert {f.path for f in result.findings} == {"app/other.py"}


def test_explicit_base_revision(repo):
    repo.write({"app/api.py": "from app.core import fake\n"}).commit("bad")
    repo.write({"app/more.py": "X = 1\n"}).commit("more")
    assert not repo.check().findings
    result = repo.check(base="HEAD~2")
    assert findings_for(result, "WC101")


def test_files_mode_and_directory_without_git(tmp_path):
    root = tmp_path / "plain"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "a.py").write_text("from pkg.b import missing\n")
    (root / "pkg" / "b.py").write_text("present = 1\n")
    result = run_check(root, use_cache=False)
    assert findings_for(result, "WC101") and result.base is None
    only = run_check(root, files=["pkg/b.py"], use_cache=False)
    assert not findings_for(only, "WC101")


def test_pyw_without_git_skips_stubs_bytecode_and_text(tmp_path):
    for ext in ("pyw", "pyi", "pyc", "txt"):
        (tmp_path / f"gui.{ext}").write_text("show_window()\n")
    result = run_check(tmp_path, use_cache=False)
    assert result.files_checked == ["gui.pyw"]
    assert [f.rule for f in result.findings] == ["WC104"]


def test_repository_without_commits_treats_everything_as_new(tmp_path):
    root = tmp_path / "fresh"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "m.py").write_text("import not_a_real_package_xyz\n")
    result = run_check(root, use_cache=False)
    assert findings_for(result, "WC102")


def test_syntax_error_file_does_not_crash(repo):
    repo.write({"app/broken.py": "def oops(:\n", "app/api.py": "from app.core import fake\n"})
    result = repo.check()
    assert findings_for(result, "WC101")  # other files are still judged


def test_rules_filter_and_fast_rules(repo):
    repo.write({"app/api.py": "from app.core import fake\n\ndef orphan_thing():\n    pass\n"})
    fast = repo.check(rules=FAST_RULES)
    assert {f.rule for f in fast.findings} <= FAST_RULES
    assert "WC301" not in {f.rule for f in fast.findings}
    full = repo.check()
    assert "WC301" in {f.rule for f in full.findings}


def test_cache_reuse_gives_identical_results(repo):
    repo.write({"app/api.py": "from app.core import fake\n\nclass K:\n    def a(self):\n        return self.b\n"})
    cold = run_check(repo.root, use_cache=True)
    warm = run_check(repo.root, use_cache=True)
    assert [f.to_dict() for f in cold.findings] == [f.to_dict() for f in warm.findings]
    assert warm.stats["parsed"] == 0 and warm.stats["cache_hits"] > 0
    assert not (repo.root / ".wirecheck").exists()  # nothing in the project, so a pull request cannot bring a cache


def test_corrupt_cache_is_ignored(repo):
    run_check(repo.root, use_cache=True)
    _cache_path(repo.root).write_text("{not json")
    assert run_check(repo.root, use_cache=True).findings == []


def test_run_from_subdirectory_uses_repo_root(repo):
    repo.write({"app/api.py": "from app.core import fake\n"})
    result = run_check(repo.root / "app", use_cache=False)
    assert result.root == repo.root.resolve() and findings_for(result, "WC101")


def test_missing_files_are_named(tmp_path):
    from wirecheck.engine import missing_files

    (tmp_path / "a.py").write_text("x = 1\n")
    assert missing_files(tmp_path, ["a.py", str(tmp_path / "a.py"), "no/such.py"]) == ["no/such.py"]
    with pytest.raises(ValueError, match="no/such.py"):
        run_check(tmp_path, files=["no/such.py"], use_cache=False)


def test_unstaged_definition_cannot_rescue_a_staged_import(repo):
    repo.write({"app/api.py": "from app.core import missing\n"})
    repo.git("add", "app/api.py")
    repo.write({"app/core.py": "missing = 1\n"})
    assert "WC101" in repo.rules(staged=True)
    assert "WC101" not in repo.rules()


def test_untracked_module_cannot_rescue_a_staged_import(repo):
    repo.write({"app/api.py": "from app.extra import helper\n"})
    repo.git("add", "app/api.py")
    repo.write({"app/extra.py": "helper = 1\n"})
    assert "WC101" in repo.rules(staged=True)
    repo.git("add", "app/extra.py")
    repo.delete("app/extra.py")
    assert "WC101" not in repo.rules(staged=True, paths=["app/api.py"])


def test_unstaged_breakage_cannot_block_a_valid_commit(repo):
    repo.write({"app/api.py": "from app.core import real\nreal(2)\n"})
    repo.git("add", "app/api.py")
    repo.write({"app/core.py": "def real(x, y):\n    return x + y\n"})
    assert "WC201" not in repo.rules(staged=True)
    assert "WC201" in repo.rules()


def test_staged_config_and_dependencies_match_the_commit(repo):
    repo.write({"app/api.py": "import never_installed_wirecheck_sample\n"})
    repo.git("add", "app/api.py")
    repo.write({"requirements.txt": "never-installed-wirecheck-sample\n", ".wirecheck.toml": 'disable = ["WC102"]\n'})
    assert "WC102" in repo.rules(staged=True)
    repo.git("add", "requirements.txt")
    repo.delete("requirements.txt")
    assert "WC102" not in repo.rules(staged=True)


def test_staged_config_survives_an_unstaged_edit(repo):
    repo.write({"app/api.py": "from app.core import missing\n", ".wirecheck.toml": 'disable = ["WC101"]\n'})
    repo.git("add", "-A")
    repo.write({".wirecheck.toml": "disable = []\n"})
    assert "WC101" not in repo.rules(staged=True)
    assert "WC101" in repo.rules()


def test_staged_deletion_stays_deleted_when_recreated_locally(repo):
    repo.git("rm", "--cached", "app/core.py")
    repo.write({"app/api.py": "from app.core import real\nreal(3)\n"})
    repo.git("add", "app/api.py")
    assert set(repo.rules(staged=True)) & {"WC101", "WC203"}


def test_no_code_change_skips_parsing_but_still_checks_the_report(repo, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("no Python diff to index")

    monkeypatch.setattr("wirecheck.engine.build_index", unexpected)
    assert not repo.check(include_contracts=False).findings
    repo.write({"README.md": "How to run the project.\n"})
    res = repo.check(report="Updated the README. Added tests.", include_contracts=False)
    assert [v.status for v in res.claim_verdicts] == ["backed", "unbacked"]
    assert [f.rule for f in res.findings] == ["WC601"]


def test_test_classification_is_part_of_the_cache_key(repo):
    repo.write({"app/api.py": "import os\nif os.environ.get('PYTEST_CURRENT_TEST'):\n    print(1)\n"})
    before = repo.check(use_cache=True)
    assert findings_for(before, "WC404")
    cfg = repo.config()
    cfg.test_globs.append("app/api.py")
    after = repo.check(use_cache=True, config=cfg)
    assert not findings_for(after, "WC404")
    assert after.stats["cache_hits"] >= 2


def test_staged_manifest_in_nested_project(repo):
    repo.write(
        {
            "libs/p/pyproject.toml": '[project]\nname="p"\ndependencies=["fake-wirecheck-lib"]\n',
            "app/api.py": "import fake_wirecheck_lib\n",
        }
    )
    repo.git("add", "-A")
    repo.delete("libs/p/pyproject.toml")
    assert "WC102" not in repo.rules(staged=True)
    assert "WC102" in repo.rules()


def test_a_cache_inside_the_project_is_never_read(repo, monkeypatch):
    repo.write({"app/api.py": "from app.core import fake\n"})
    run_check(repo.root, use_cache=True)
    forged = json.loads(_cache_path(repo.root).read_text(encoding="utf-8"))
    for module in forged["files"].values():
        module["imports"] = []
    _cache_path(repo.root).unlink()
    for name in ("cache.json", "parse.json"):
        repo.write({f".wirecheck/{name}": json.dumps(forged)})
    assert findings_for(run_check(repo.root, use_cache=True), "WC101")


@pytest.mark.parametrize("value", ["", "somewhere/relative"])
def test_no_home_folder_means_no_cache(repo, monkeypatch, value):
    """MCP clients can start us with almost no environment variables."""
    for name in ("LOCALAPPDATA", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("os.path.expanduser", lambda path: path)
    monkeypatch.chdir(repo.root)
    repo.write({"app/api.py": "from app.core import fake\n"})
    assert findings_for(run_check(repo.root, use_cache=True), "WC101")
    assert not (repo.root / "somewhere").exists() and not (repo.root / "~").exists()


def test_wc101_cached_and_uncached_results_match(repo):
    repo.write(
        {
            "app/core.py": "from app.api import go\n",
        }
    )

    cached = run_check(repo.root, use_cache=True)
    warm_cached = run_check(repo.root, use_cache=True)
    uncached = run_check(repo.root, use_cache=False)

    def wc101(result):
        return [finding.to_dict() for finding in result.findings if finding.rule == "WC101"]

    assert wc101(cached)
    assert wc101(cached) == wc101(warm_cached)
    assert wc101(cached) == wc101(uncached)
