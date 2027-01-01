"""gitdiff on real temporary git repositories."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from wirecheck.gitdiff import (
    ChangeSet,
    GitError,
    StagedTree,
    _parse_added_lines,
    _parse_raw_numstat,
    _unquote,
    changes_for_files,
    collect_changes,
    read_blobs,
    resolve_base,
)


@pytest.fixture(autouse=True)
def _isolated_git(tmp_path, monkeypatch):
    home = tmp_path / "_home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)
    for k, v in {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }.items():
        monkeypatch.setenv(k, v)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def make_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "commit.gpgsign", "false")
    return repo


def write(repo: Path, rel: str, text: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")  # no CRLF translation on Windows


def commit(repo: Path, msg: str = "c") -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD").strip()


SRC = "".join(f"line{i} = {i}\n" for i in range(1, 21))


def test_modified_file_added_lines_and_base_source(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "pkg/a.py", "x = 1\ny = 2\n")
    commit(repo)
    write(repo, "pkg/a.py", "x = 1\nz = 3\ny = 2\nw = 4\n")
    cs = collect_changes(repo, "HEAD")
    assert cs.changed_files == ["pkg/a.py"]
    assert cs.added_lines["pkg/a.py"] == {2, 4}
    assert cs.base_sources["pkg/a.py"] == "x = 1\ny = 2\n"
    assert not cs.new_files and not cs.deleted_files
    assert cs.current_sources == {}
    assert cs.root == repo.resolve()


def test_untracked_and_new_files(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "a.py", "a = 1\n")
    commit(repo)
    write(repo, "new.py", "n = 1\nm = 2\n")
    write(repo, "notes.txt", "hello\n")
    cs = collect_changes(repo, "HEAD")
    assert cs.new_files == {"new.py"}
    assert cs.added_lines["new.py"] >= {1, 2}
    assert cs.base_sources["new.py"] is None
    assert "notes.txt" not in cs.added_lines
    cs_all = collect_changes(repo, "HEAD", only_python=False)
    assert "notes.txt" in cs_all.new_files


def test_deleted_file_and_removed_paths(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "gone.py", "def f():\n    return 1\n")
    write(repo, "keep.py", "k = 1\n")
    commit(repo)
    (repo / "gone.py").unlink()
    cs = collect_changes(repo, "HEAD")
    assert cs.deleted_files == {"gone.py"}
    assert cs.base_sources["gone.py"].startswith("def f")
    assert "gone.py" not in cs.added_lines
    assert cs.removed_paths() == {"gone.py"}


def test_rename_with_edit(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "old_name.py", SRC)
    commit(repo)
    git(repo, "mv", "old_name.py", "new_name.py")
    write(repo, "new_name.py", SRC + "extra = 99\n")
    cs = collect_changes(repo, "HEAD")
    assert cs.renamed_from == {"new_name.py": "old_name.py"}
    assert cs.added_lines["new_name.py"] == {21}
    assert cs.base_sources["new_name.py"] == SRC
    assert "new_name.py" not in cs.new_files
    assert cs.removed_paths() == {"old_name.py"}


def test_paths_with_spaces_and_non_ascii(tmp_path):
    repo = make_repo(tmp_path)
    names = ["my dir/my file.py", "ünïcødé/模块.py"]
    if os.name != "nt":  # `"` cannot appear in a Windows file name
        names.append('we"ird.py')
    for n in names:
        write(repo, n, "a = 1\n")
    write(repo, "sp ace old.py", SRC)
    commit(repo)
    for n in names:
        write(repo, n, "a = 1\nb = 2\n")
    git(repo, "mv", "sp ace old.py", "sp ace new.py")
    write(repo, "sp ace new.py", SRC + "z = 0\n")
    cs = collect_changes(repo, "HEAD")
    for n in names:
        assert cs.added_lines[n] == {2}, n
        assert cs.base_sources[n] == "a = 1\n"
    assert cs.renamed_from["sp ace new.py"] == "sp ace old.py"
    assert cs.added_lines["sp ace new.py"] == {21}


def test_binary_files_are_ignored(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "blob.py").write_bytes(b"\x00\x01\x02")
    write(repo, "a.py", "a = 1\n")
    commit(repo)
    (repo / "blob.py").write_bytes(b"\x00\x01\x03\x04")
    (repo / "fresh.bin").write_bytes(b"\x00\xff")
    write(repo, "a.py", "a = 2\n")
    cs = collect_changes(repo, "HEAD", only_python=False)
    assert "blob.py" not in cs.added_lines
    assert cs.added_lines["a.py"] == {1}


def test_staged_pyw_is_python_source(tmp_path):
    repo = make_repo(tmp_path)
    for ext in ("pyw", "pyi", "pyc", "txt"):
        (repo / f"gui.{ext}").write_bytes(b"# coding: cp1252\ntitle = '\x80'\n")
    git(repo, "add", "-f", "gui.pyw", "gui.pyi", "gui.pyc", "gui.txt")
    cs = collect_changes(repo, "HEAD", only_python=True, staged=True)
    assert cs.changed_files == ["gui.pyw"]
    assert "€" in StagedTree.load(repo).read(cs.changed_files, 1024)["gui.pyw"]


def test_staged_mode_reads_the_index(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "a.py", "a = 1\n")
    write(repo, "b.py", "b = 1\n")
    commit(repo)
    write(repo, "a.py", "a = 1\nstaged = True\n")
    git(repo, "add", "a.py")
    write(repo, "a.py", "a = 1\nstaged = True\nunstaged = True\n")  # not staged
    write(repo, "b.py", "b = 2\n")  # modified, not staged
    write(repo, "c.py", "c = 1\n")
    git(repo, "add", "c.py")
    write(repo, "untracked.py", "u = 1\n")
    cs = collect_changes(repo, None, staged=True)
    assert cs.base == "HEAD"
    assert set(cs.changed_files) == {"a.py", "c.py"}
    assert cs.added_lines["a.py"] == {2}
    assert cs.current_sources["a.py"] == "a = 1\nstaged = True\n"
    assert cs.current_sources["c.py"] == "c = 1\n"
    assert cs.new_files == {"c.py"}
    assert cs.added_lines["c.py"] == {1, 2}
    # working-tree mode sees everything, and leaves current_sources empty
    wt = collect_changes(repo, "HEAD")
    assert set(wt.changed_files) == {"a.py", "b.py", "c.py", "untracked.py"}
    assert wt.added_lines["a.py"] == {2, 3}
    assert wt.current_sources == {}


def test_staged_deletion_and_rename(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "x.py", SRC)
    write(repo, "y.py", "y = 1\n")
    commit(repo)
    git(repo, "mv", "x.py", "z.py")
    git(repo, "rm", "-q", "y.py")
    cs = collect_changes(repo, "HEAD", staged=True)
    assert cs.renamed_from == {"z.py": "x.py"}
    assert cs.deleted_files == {"y.py"}
    assert cs.removed_paths() == {"x.py", "y.py"}
    assert cs.current_sources["z.py"] == SRC
    assert cs.added_lines["z.py"] == set()


def test_staged_in_repo_without_commits(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "first.py", "a = 1\nb = 2\n")
    write(repo, "later.py", "c = 1\n")
    git(repo, "add", "first.py")
    cs = collect_changes(repo, "HEAD", staged=True)
    assert cs.base is None
    assert cs.changed_files == ["first.py"]
    assert cs.new_files == {"first.py"}
    assert cs.current_sources["first.py"] == "a = 1\nb = 2\n"
    assert {1, 2} <= cs.added_lines["first.py"]


def test_repo_without_commits_everything_new(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "a.py", "a = 1\n")
    write(repo, "sub/b.py", "b = 1\n")
    git(repo, "add", "a.py")
    assert resolve_base(repo, None) is None
    cs = collect_changes(repo, None)
    assert cs.new_files == {"a.py", "sub/b.py"}
    assert all(cs.base_sources[p] is None for p in cs.new_files)


def test_unknown_base_raises_clear_error(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "a.py", "a = 1\n")
    commit(repo)
    with pytest.raises(GitError, match="unknown base revision 'no-such-branch'"):
        collect_changes(repo, "no-such-branch")
    with pytest.raises(GitError, match="unknown base revision"):
        resolve_base(repo, "deadbeef" * 5)
    with pytest.raises(GitError, match="unknown base revision"):
        collect_changes(repo, "--output=/tmp/x")


def test_not_a_repository(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(GitError):
        collect_changes(plain, None)


def test_detached_head_and_explicit_base(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "a.py", "a = 1\n")
    first = commit(repo)
    write(repo, "a.py", "a = 1\nb = 2\n")
    write(repo, "c.py", "c = 1\n")
    commit(repo)
    git(repo, "checkout", "-q", "--detach", "HEAD")
    cs = collect_changes(repo, first)
    assert cs.added_lines["a.py"] == {2}
    assert cs.new_files == {"c.py"}
    assert resolve_base(repo, first) == first


def test_run_from_subdirectory_returns_toplevel_paths(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "pkg/sub/a.py", "a = 1\n")
    write(repo, "top.py", "t = 1\n")
    commit(repo)
    write(repo, "pkg/sub/a.py", "a = 2\n")
    write(repo, "top.py", "t = 2\n")
    write(repo, "pkg/new.py", "n = 1\n")
    cs = collect_changes(repo / "pkg" / "sub", "HEAD")
    assert cs.root == repo.resolve()
    assert set(cs.changed_files) == {"pkg/sub/a.py", "top.py", "pkg/new.py"}


def test_paths_restriction_includes_renames(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "a.py", SRC)
    write(repo, "b.py", "b = 1\n")
    write(repo, "dir/c.py", "c = 1\n")
    commit(repo)
    git(repo, "mv", "a.py", "a2.py")
    write(repo, "a2.py", SRC + "q = 1\n")
    write(repo, "b.py", "b = 2\n")
    write(repo, "dir/c.py", "c = 2\n")
    write(repo, "dir/d.py", "d = 1\n")
    cs = collect_changes(repo, "HEAD", paths=["a2.py"])
    assert cs.changed_files == ["a2.py"]
    assert cs.renamed_from == {"a2.py": "a.py"}
    assert cs.added_lines["a2.py"] == {21}
    by_old = collect_changes(repo, "HEAD", paths=["a.py"])
    assert by_old.renamed_from == {"a2.py": "a.py"}
    by_dir = collect_changes(repo, "HEAD", paths=["dir"])
    assert set(by_dir.changed_files) == {"dir/c.py", "dir/d.py"}
    by_abs = collect_changes(repo, "HEAD", paths=[str(repo / "b.py")])
    assert by_abs.changed_files == ["b.py"]


def test_submodules_are_ignored(tmp_path):
    sub = make_repo(tmp_path, "subrepo")
    write(sub, "s.py", "s = 1\n")
    commit(sub)
    repo = make_repo(tmp_path)
    write(repo, "a.py", "a = 1\n")
    commit(repo)
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "vendor/sub")
    write(repo, "a.py", "a = 2\n")
    cs = collect_changes(repo, "HEAD", only_python=False)
    assert "vendor/sub" not in cs.added_lines
    assert "a.py" in cs.added_lines
    assert not any(p.startswith("vendor/sub/") for p in cs.added_lines)


def test_merge_base_for_branches(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "a.py", "a = 1\n")
    commit(repo)
    git(repo, "checkout", "-q", "-b", "feature")
    write(repo, "f.py", "f = 1\n")
    commit(repo)
    git(repo, "checkout", "-q", "main")
    write(repo, "m.py", "m = 1\n")
    commit(repo)
    git(repo, "checkout", "-q", "feature")
    base = resolve_base(repo, "main")
    cs = collect_changes(repo, base)
    assert cs.changed_files == ["f.py"]  # main's own new file is not part of the change


def test_parse_helpers_never_crash():
    assert _parse_raw_numstat(b"garbage\0:bad\0\0\n\0") == []
    assert _parse_added_lines(b"@@ nonsense\n+++ \n@@ -1 +x @@\n", {"a.py"}) == {}
    assert _unquote('"a\\tb\\303\\251\\"c"') == 'a\tbé"c'
    assert _unquote("plain") == "plain"


def test_read_blobs_batch(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "a b.py", "x = 1\n")
    write(repo, "c.py", "")
    head = commit(repo)
    got = read_blobs(repo, [f"{head}:a b.py", f"{head}:missing.py", f"{head}:c.py", f"{head}:"])
    assert got[f"{head}:a b.py"] == b"x = 1\n"
    assert got[f"{head}:missing.py"] is None
    assert got[f"{head}:c.py"] == b""
    assert got[f"{head}:"] is None  # a tree, not a blob


def test_non_utf8_source_with_coding_cookie(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "latin.py").write_bytes("# -*- coding: latin-1 -*-\ns = 'caf\xe9'\n".encode("latin-1"))
    commit(repo)
    (repo / "latin.py").write_bytes("# -*- coding: latin-1 -*-\ns = 'caf\xe9'\nt = 1\n".encode("latin-1"))
    cs = collect_changes(repo, "HEAD")
    assert "café" in cs.base_sources["latin.py"]
    assert cs.added_lines["latin.py"] == {3}


def test_user_config_cannot_change_output(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "pkg/a.py", "a = 1\n")
    commit(repo)
    for key, val in [
        ("diff.noprefix", "true"),
        ("diff.relative", "true"),
        ("color.ui", "always"),
        ("diff.renames", "false"),
    ]:
        git(repo, "config", key, val)
    write(repo, "pkg/a.py", "a = 1\nb = 2\n")
    cs = collect_changes(repo / "pkg", "HEAD")
    assert cs.added_lines == {"pkg/a.py": {2}}


def test_changes_for_files_and_changeset_helpers(tmp_path):
    write(tmp_path, "x.py", "a\nb\n")
    cs = changes_for_files(tmp_path, ["x.py"])
    assert cs.new_files == {"x.py"} and cs.is_new_line("x.py", 2)
    assert cs.touches("x.py", 1, 1) and not cs.touches("y.py", 1, 5)
    assert ChangeSet(base=None).removed_paths() == set()


def test_git_optional_locks_not_needed(tmp_path):
    # A held index lock (another process staging) must not break a read.
    repo = make_repo(tmp_path)
    write(repo, "a.py", "a = 1\n")
    commit(repo)
    write(repo, "a.py", "a = 2\n")
    lock = repo / ".git" / "index.lock"
    lock.write_text("")
    try:
        cs = collect_changes(repo, "HEAD")
    finally:
        os.unlink(lock)
    assert cs.added_lines["a.py"] == {1}


def test_deleted_other_tracks_non_python_delete_rename_and_binary(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "data/rates.json", '{"usd": 1}\n' * 10)
    write(repo, "data/old.json", '{"legacy": true}\n' * 10)
    (repo / "data/model.bin").write_bytes(b"\x00\x01\x02\x03")
    write(repo, "app/gone.py", "x = 1\n")
    write(repo, "app/gui.pyw", "import tkinter as tk\n")
    commit(repo)

    (repo / "data/rates.json").unlink()
    (repo / "data/model.bin").unlink()
    (repo / "app/gone.py").unlink()
    (repo / "app/gui.pyw").unlink()
    git(repo, "mv", "data/old.json", "data/new.json")

    cs_py = collect_changes(repo, "HEAD", only_python=True)
    assert cs_py.deleted_files == {"app/gone.py", "app/gui.pyw"}
    assert cs_py.deleted_other == {
        "data/rates.json": "",
        "data/model.bin": "",
        "data/old.json": "data/new.json",
    }

    cs_all = collect_changes(repo, "HEAD", only_python=False)
    assert cs_all.deleted_files == {"app/gone.py", "app/gui.pyw", "data/rates.json", "data/model.bin"}
    assert cs_all.deleted_other == cs_py.deleted_other

    # `paths` filtering restricts `deleted_other` just like Python changes.
    cs_filtered = collect_changes(repo, "HEAD", paths=["app"])
    assert cs_filtered.deleted_files == {"app/gone.py", "app/gui.pyw"}
    assert cs_filtered.deleted_other == {}
    cs_data = collect_changes(repo, "HEAD", paths=["data/old.json"])
    assert cs_data.deleted_other == {"data/old.json": "data/new.json"}


def test_deleted_other_ignores_symlink_replacement_same_path(tmp_path):
    repo = make_repo(tmp_path)
    write(repo, "data/rates.json", '{"usd": 1}\n')
    commit(repo)

    # Replace `data/rates.json` with a symlink at the same path in the Git index (no OS symlink privilege needed).
    target_sha = (
        subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
            input=b"other/rates.json",
            check=True,
            capture_output=True,
        )
        .stdout.decode()
        .strip()
    )
    git(repo, "update-index", "--cacheinfo", f"120000,{target_sha},data/rates.json")

    cs = collect_changes(repo, "HEAD", staged=True)
    assert cs.deleted_other == {}


def test_deleted_other_handles_copy_and_rename_to_symlink(tmp_path, monkeypatch):
    from wirecheck import gitdiff

    repo = make_repo(tmp_path)
    write(repo, "data/rates.json", '{"usd": 1}\n')
    commit(repo)

    entries = [
        gitdiff._Entry("C", "data/rates.json", "data/copy.json", "100644", "100644"),
        gitdiff._Entry("R", "data/moved.json", "data/link.json", "100644", "120000"),
    ]
    monkeypatch.setattr(gitdiff, "_parse_raw_numstat", lambda _out: entries)

    cs = collect_changes(repo, "HEAD")
    # Copies keep the original path; renames to a symlink remove the old path without a regular replacement.
    assert cs.deleted_other == {"data/moved.json": ""}
