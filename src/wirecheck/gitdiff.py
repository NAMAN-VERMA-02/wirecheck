"""What changed: added lines per file, new, deleted and renamed files, and the base version of each file.

All git output that carries paths is read with ``-z`` (NUL separated, never quoted), so
paths with spaces, quotes or non-ASCII characters survive. Hunk headers are parsed only
to learn which lines were added; a line the parser does not understand is skipped, never
fatal.
"""

from __future__ import annotations

import os
import re
import subprocess
import tokenize
from collections.abc import Iterable
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

PYTHON_SUFFIXES = (".py", ".pyw")

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_SUBMODULE_MODE = "160000"
_SYMLINK_MODE = "120000"
_NULL_MODE = "000000"
# Above this many paths the patch is read unrestricted and filtered afterwards, so the
# command line never grows without bound.
_MAX_PATHSPECS = 400


class GitError(RuntimeError):
    pass


def _env() -> dict[str, str]:
    env = dict(os.environ)
    # Read-only commands must not take the index lock: agents and editors may be
    # writing at the same time.
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env.setdefault("LC_ALL", "C")
    return env


def _git(root: Path, *args: str, check: bool = True, input: bytes | None = None, timeout: float = 300) -> bytes:
    """Run git in ``root`` and return raw stdout bytes."""
    cmd = ["git", "-C", str(root), "-c", "core.quotepath=false", *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, input=input, timeout=timeout, env=_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git {' '.join(args)} failed: {exc}") from exc
    if check and proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip()
        raise GitError(msg or f"git {' '.join(args)} exited {proc.returncode}")
    return proc.stdout


def _run(root: Path, *args: str, check: bool = True) -> str:
    return _git(root, *args, check=check).decode("utf-8", "surrogateescape")


def _path(raw: bytes) -> str:
    # surrogateescape keeps undecodable bytes round-trippable to the file system and git.
    return raw.decode("utf-8", "surrogateescape")


def decode_source(data: bytes) -> str:
    """Decode Python source bytes: UTF-8, else its PEP 263 cookie, else Latin-1."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        enc, _ = tokenize.detect_encoding(BytesIO(data).readline)
        return data.decode(enc, "replace")
    except (SyntaxError, LookupError):
        return data.decode("latin-1")


def is_notebook(path: str) -> bool:
    return path.endswith(".ipynb")


def has_code(path: str) -> bool:
    return path.endswith(PYTHON_SUFFIXES) or is_notebook(path)


_WORKFLOW_PATH = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$", re.IGNORECASE)


def is_workflow(path: str) -> bool:
    """A GitHub Actions workflow file: the one non-Python file whose text the checks read."""
    return bool(_WORKFLOW_PATH.match(path))


def is_gitlab_ci(path: str) -> bool:
    """GitLab CI configuration read as text by WC403."""
    return path.lower() == ".gitlab-ci.yml"


def is_recipe_file(path: str) -> bool:
    """Makefiles and justfiles read as text by WC403."""
    return path.rsplit("/", 1)[-1].lower() in {"makefile", "justfile"}


_PYTEST_SETTINGS_NAMES = frozenset({"pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", ".coveragerc"})


def is_linter_config(path: str) -> bool:
    return path.rsplit("/", 1)[-1] in {"ruff.toml", ".ruff.toml", "mypy.ini", ".mypy.ini", ".flake8"}


def is_pytest_settings(path: str) -> bool:
    """Pytest config files read as text by WC403."""
    return path.rsplit("/", 1)[-1] in _PYTEST_SETTINGS_NAMES


@dataclass
class ChangeSet:
    base: str | None
    # path -> added line numbers; a new file maps to every line in it
    added_lines: dict[str, set[int]] = field(default_factory=dict)
    new_files: set[str] = field(default_factory=set)
    deleted_files: set[str] = field(default_factory=set)
    # deleted or renamed-away non-Python regular files: old path -> new path ("" when deleted)
    deleted_other: dict[str, str] = field(default_factory=dict)
    renamed_from: dict[str, str] = field(default_factory=dict)  # new path -> old path
    base_sources: dict[str, str | None] = field(default_factory=dict)  # path at base (None = absent)
    # staged mode only: path -> staged (index) content; empty means "read the working tree"
    current_sources: dict[str, str] = field(default_factory=dict)
    root: Path | None = None  # repository top level the paths are relative to
    staged: bool = False
    touched: set[str] = field(default_factory=set)  # all file types, including both sides of renames

    @property
    def changed_files(self) -> list[str]:
        return sorted(p for p in self.added_lines if not is_notebook(p))

    @property
    def changed_notebooks(self) -> list[str]:
        """Kept apart from `changed_files`: their added lines are lines of JSON, not of Python."""
        return sorted(p for p in self.added_lines if is_notebook(p))

    def removed_paths(self) -> set[str]:
        """Paths that no longer exist after the change: deleted files and renamed-away paths."""
        return set(self.deleted_files) | set(self.renamed_from.values())

    def touches(self, path: str, start: int, end: int) -> bool:
        lines = self.added_lines.get(path)
        if not lines:
            return False
        return any(start <= ln <= end for ln in lines)

    def is_new_line(self, path: str, line: int) -> bool:
        return line in self.added_lines.get(path, set())


# --------------------------------------------------------------------------- repository


def is_git_repo(root: Path) -> bool:
    try:
        return _run(root, "rev-parse", "--is-inside-work-tree").strip() == "true"
    except GitError:
        return False


def toplevel(root: Path) -> Path:
    """The working tree's top level, so results never depend on the current subdirectory."""
    try:
        out = _run(root, "rev-parse", "--show-toplevel").strip()
    except GitError as exc:
        raise GitError(f"{root} is not inside a git working tree: {exc}") from exc
    if not out:
        raise GitError(f"{root} is not inside a git working tree")
    return Path(out).resolve()


def has_commits(root: Path) -> bool:
    try:
        _run(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        return True
    except GitError:
        return False


def _empty_tree_id(root: Path) -> str:
    # Works for SHA-1 and SHA-256 repositories alike.
    out = _git(root, "hash-object", "-t", "tree", "--stdin", input=b"")
    return out.decode().strip()


def _verify_commit(root: Path, rev: str) -> str:
    try:
        return _run(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}").strip()
    except GitError:
        pass
    # Older gits lack --end-of-options; a revision starting with "-" is never valid anyway.
    if not rev.startswith("-"):
        try:
            return _run(root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}").strip()
        except GitError:
            pass
    raise GitError(f"unknown base revision {rev!r}: no such commit in {root}")


def resolve_base(root: Path, base: str | None, merge_base: bool = True) -> str | None:
    """Pick the revision to diff against. None means "everything is new"."""
    if base is None:
        return "HEAD" if has_commits(root) else None
    _verify_commit(root, base)
    if merge_base and has_commits(root):
        try:
            mb = _run(root, "merge-base", base, "HEAD").strip()
            if mb:
                return mb
        except GitError:
            pass
    return base


# --------------------------------------------------------------------------- parsing


@dataclass
class _Entry:
    status: str  # one letter: A M D R T U ...
    old: str | None
    new: str | None
    old_mode: str
    new_mode: str
    binary: bool = False


def _parse_raw_numstat(out: bytes) -> list[_Entry]:
    """Parse ``git diff --raw --numstat -z`` output (raw records first, then numstat)."""
    toks = out.split(b"\0")
    entries: list[_Entry] = []
    binary_new: set[str] = set()
    i, n = 0, len(toks)
    while i < n:
        tok = toks[i].lstrip(b"\n")
        i += 1
        if not tok:
            continue
        try:
            if tok.startswith(b":"):
                parts = tok[1:].split()
                if len(parts) < 5:
                    continue
                old_mode, new_mode, status = parts[0].decode(), parts[1].decode(), parts[4].decode()[:1]
                if status in ("R", "C"):
                    old, new = _path(toks[i]), _path(toks[i + 1])
                    i += 2
                else:
                    p = _path(toks[i])
                    i += 1
                    old = None if status == "A" else p
                    new = None if status == "D" else p
                entries.append(_Entry(status, old, new, old_mode, new_mode))
            else:
                fields = tok.split(b"\t", 2)
                if len(fields) < 3:
                    continue
                is_bin = fields[0] == b"-" and fields[1] == b"-"
                if fields[2]:
                    path = _path(fields[2])
                else:  # rename: old and new follow as separate tokens
                    path = _path(toks[i + 1]) if i + 1 < n else ""
                    i += 2
                if is_bin:
                    binary_new.add(path)
        except (IndexError, UnicodeDecodeError, ValueError):
            continue
    for e in entries:
        key = e.new if e.new is not None else e.old
        if key in binary_new:
            e.binary = True
    return entries


def _unquote(s: str) -> str:
    """Undo git's C-style path quoting (used only for patch headers)."""
    if len(s) < 2 or not (s.startswith('"') and s.endswith('"')):
        return s
    body = s[1:-1]
    out = bytearray()
    simple = {"n": 10, "t": 9, '"': 34, "\\": 92, "a": 7, "b": 8, "f": 12, "r": 13, "v": 11}
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
            octal = body[i + 1 : i + 4]
            if len(octal) == 3 and all(c in "01234567" for c in octal):
                out.append(int(octal, 8) & 0xFF)
                i += 4
                continue
        out.extend(ch.encode("utf-8", "surrogateescape"))
        i += 1
    return out.decode("utf-8", "surrogateescape")


def _patch_path(rest: str) -> str | None:
    """The path of a ``+++ `` line, without prefix; None for /dev/null."""
    rest = rest.rstrip("\r")
    if rest.endswith("\t"):  # git appends a tab when the name contains a space
        rest = rest[:-1]
    rest = _unquote(rest)
    if rest == "/dev/null":
        return None
    return rest[2:] if rest.startswith("b/") else rest


def _parse_added_lines(patch: bytes, wanted: set[str]) -> dict[str, set[int]]:
    """Map new path -> added line numbers from a ``-U0`` patch. Unknown lines are ignored."""
    result: dict[str, set[int]] = {}
    current: str | None = None
    for raw in patch.split(b"\n"):
        if raw.startswith(b"diff "):
            current = None
            continue
        if raw.startswith(b"+++ "):
            p = _patch_path(_path(raw[4:]))
            current = p if p in wanted else None
            continue
        if current is None or not raw.startswith(b"@@"):
            continue
        m = _HUNK_RE.match(raw.decode("utf-8", "replace"))
        if not m:
            continue
        start = int(m.group(1))
        count = int(m.group(2)) if m.group(2) is not None else 1
        if count > 0:
            result.setdefault(current, set()).update(range(start, start + count))
    return result


def read_blobs(root: Path, specs: Iterable[str]) -> dict[str, bytes | None]:
    """Read many ``rev:path`` / ``:path`` objects with one ``git cat-file --batch``.

    Missing objects, and anything that is not a blob, map to None.
    """
    specs = list(dict.fromkeys(specs))
    result: dict[str, bytes | None] = {}
    batchable = [s for s in specs if "\n" not in s and "\r" not in s]
    for s in specs:
        if "\n" in s or "\r" in s:  # cannot travel through a line-based protocol
            try:
                result[s] = _git(root, "cat-file", "blob", s)
            except GitError:
                result[s] = None
    if not batchable:
        return result
    data = "".join(s + "\n" for s in batchable).encode("utf-8", "surrogateescape")
    try:
        out = _git(root, "cat-file", "--batch", input=data)
    except GitError:
        out = b""
    pos = 0
    for s in batchable:
        nl = out.find(b"\n", pos)
        if nl < 0:
            result[s] = None
            continue
        header = out[pos:nl].split()
        pos = nl + 1
        if len(header) == 3 and header[2].isdigit():
            size = int(header[2])
            body = out[pos : pos + size]
            pos += size + 1  # content is followed by a newline
            result[s] = body if header[1] == b"blob" else None
        else:  # "<spec> missing" / "ambiguous"
            result[s] = None
    return result


def decode_text(raw: bytes) -> str:
    """UTF-8, or UTF-16 when the file starts with its byte order mark (`pip freeze >` in PowerShell 5.1)."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", "replace")
    return raw.decode("utf-8-sig", "replace")


@dataclass
class StagedTree:
    """Regular files in the index, addressed by blob ID, independent of local edits."""

    root: Path
    blobs: dict[str, str]
    directories: set[str]

    @classmethod
    def load(cls, root: Path, *paths: str) -> StagedTree:
        blobs = {}
        directories: set[str] = set()
        for raw in _git(root, "ls-files", "--stage", "-z", "--", *paths).split(b"\0"):
            if not raw:
                continue
            meta, path = raw.split(b"\t", 1)
            mode, oid, stage = meta.split()
            if stage != b"0":
                raise GitError(f"resolve the merge conflict in {_path(path)} before checking --staged")
            if mode.startswith(b"100"):
                rel = _path(path)
                blobs[rel] = oid.decode("ascii")
                parent = rel.rpartition("/")[0]
                while parent and parent not in directories:
                    directories.add(parent)
                    parent = parent.rpartition("/")[0]
        return cls(root, blobs, directories)

    def read(self, paths: Iterable[str], max_bytes: int | None = None) -> dict[str, str]:
        """Read just the requested files in batches. Never substitute worktree bytes."""
        wanted = [p for p in paths if p in self.blobs]
        if wanted and max_bytes is not None:
            # Check sizes before asking Git to materialize potentially huge blobs.
            ids = "".join(self.blobs[p] + "\n" for p in wanted).encode("ascii")
            sizes = _git(self.root, "cat-file", "--batch-check=%(objectsize)", input=ids).splitlines()
            if len(sizes) != len(wanted) or not all(s.isdigit() for s in sizes):
                raise GitError("could not determine staged file sizes")
            wanted = [p for p, size in zip(wanted, sizes, strict=True) if int(size) <= max_bytes]
        texts = {}
        for pos in range(0, len(wanted), 128):
            chunk = wanted[pos : pos + 128]
            data = read_blobs(self.root, (self.blobs[p] for p in chunk))
            for p in chunk:
                raw = data[self.blobs[p]]
                if raw is None:
                    raise GitError(f"could not read staged file {p}")
                texts[p] = decode_source(raw) if p.endswith(PYTHON_SUFFIXES) else decode_text(raw)
        return texts


def _text(data: bytes | None) -> str | None:
    if data is None or b"\0" in data[:8000]:
        return None
    return decode_source(data)


def _line_range(text: str | None) -> set[int]:
    if text is None:
        return set()
    return set(range(1, text.count("\n") + 2))


def _file_lines(root: Path, rel: str) -> set[int]:
    try:
        n = (root / rel).read_bytes().count(b"\n") + 1
    except OSError:
        return set()
    return set(range(1, n + 1))


def _normalise_paths(top: Path, paths: Iterable[str] | None) -> list[str] | None:
    if paths is None:
        return None
    out = []
    for p in paths:
        pp = Path(p)
        if pp.is_absolute():
            try:
                rel = pp.resolve().relative_to(top).as_posix()
            except ValueError:
                continue
        else:
            rel = pp.as_posix()
        while rel.startswith("./"):
            rel = rel[2:]
        rel = rel.rstrip("/")
        if rel in ("", "."):
            return None  # the whole repository
        out.append(rel)
    return out


def _selected(path: str | None, wanted: list[str] | None) -> bool:
    if path is None:
        return False
    if wanted is None:
        return True
    return any(path == w or path.startswith(w + "/") for w in wanted)


def _diff_flags() -> list[str]:
    # Explicit everything, so user configuration (diff.noprefix, diff.relative,
    # external diff drivers, textconv, colour) cannot change the output format.
    return [
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--no-relative",
        "--ignore-submodules=all",
        "-M",
    ]


# --------------------------------------------------------------------------- main entry


def collect_changes(
    root: Path,
    base: str | None,
    only_python: bool = True,
    *,
    staged: bool = False,
    paths: list[str] | None = None,
) -> ChangeSet:
    """Collect what changed between ``base`` and the working tree (or the index).

    * ``base=None``: everything is new. In staged mode, a repository with commits is
      compared with ``HEAD`` instead, so a pre-commit check sees only the staged change.
    * ``staged=True``: compare the index with ``base`` (default ``HEAD``) and read the
      staged content of each changed file into ``current_sources``.
    * ``paths``: restrict the result to these repo-relative paths (files or directories)
      and the other side of their renames.

    Returned paths are relative to the repository top level, wherever ``root`` points.
    """
    return collect_at_root(toplevel(Path(root)), base, only_python, staged=staged, paths=paths)


def collect_at_root(
    top: Path, base: str | None, only_python: bool = True, *, staged: bool = False, paths: list[str] | None = None
) -> ChangeSet:
    """Like collect_changes when the caller has already located the repository root."""
    if staged and base is None:
        base = "HEAD"
    if base in ("HEAD", "@"):
        # rev-parse returns no output on an unborn branch.
        base_rev = _run(top, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False).strip() or None
    else:
        base_rev = _verify_commit(top, base) if base is not None else None
    cs = ChangeSet(base=base if base_rev is not None else None, root=top, staged=staged)
    wanted = _normalise_paths(top, paths)

    def keep(p: str | None) -> bool:
        return p is not None and (has_code(p) or not only_python)

    against = base_rev if base_rev is not None else _empty_tree_id(top)
    cmd = ["diff", *_diff_flags(), "--raw", "--numstat", "-z", "--no-abbrev"]
    if staged:
        cmd.append("--cached")
    cmd += [against, "--"]
    entries = _parse_raw_numstat(_git(top, *cmd))

    # Paths of the result and the files whose content we need.
    new_with_content: list[str] = []  # files in added_lines (current side exists)
    old_of: dict[str, str | None] = {}  # current path -> path at base (None = new)
    patch_paths: set[str] = set()
    for e in entries:
        cs.touched.update(p for p in (e.old, e.new) if p is not None)
        if e.new_mode == _SUBMODULE_MODE or (e.old_mode == _SUBMODULE_MODE and e.new is None):
            continue
        if not (_selected(e.new, wanted) or _selected(e.old, wanted)):
            continue
        old_is_file = e.old is not None and e.old_mode not in (_SUBMODULE_MODE, _SYMLINK_MODE, _NULL_MODE)
        new_is_file = e.new is not None and e.new_mode not in (_SUBMODULE_MODE, _SYMLINK_MODE, _NULL_MODE)
        if e.status == "U":  # unmerged: a modification of a file that exists on both sides
            old_is_file = new_is_file = e.new is not None
        if (
            e.status != "C"
            and old_is_file
            and e.old is not None
            and not e.old.endswith(PYTHON_SUFFIXES)
            and (e.new is None or e.new != e.old)
        ):
            cs.deleted_other[e.old] = e.new if (new_is_file and e.new != e.old) else ""
        old = e.old if old_is_file and keep(e.old) else None
        new = e.new if new_is_file and keep(e.new) else None
        if (
            old is not None
            and new is not None
            and Path(old).suffix != Path(new).suffix
            and (has_code(old) or has_code(new))
        ):
            # `a.py` renamed to `a.txt`, or converted to a notebook by jupytext: the module is gone, and the
            # new file is not a version of it.
            if old.endswith(PYTHON_SUFFIXES):
                cs.deleted_files.add(old)
                cs.base_sources[old] = None  # filled below
            old = None
        if new is None:
            if old is not None and not is_notebook(old) and (e.new != old or not new_is_file):
                cs.deleted_files.add(old)
                cs.base_sources[old] = None  # filled below
            continue
        if e.binary:
            continue
        if old is not None and old != new:
            cs.renamed_from[new] = old
        old_of[new] = old
        new_with_content.append(new)
        patch_paths.add(new)
        if old is not None:
            patch_paths.add(old)

    # Added lines from one -U0 patch.
    if patch_paths:
        pcmd = ["diff", *_diff_flags(), "--unified=0", "--src-prefix=a/", "--dst-prefix=b/"]
        if staged:
            pcmd.append("--cached")
        pcmd += [against, "--"]
        if len(patch_paths) <= _MAX_PATHSPECS and sum(map(len, patch_paths)) < 20000:
            pcmd += [f":(literal){p}" for p in sorted(patch_paths)]
        added = _parse_added_lines(_git(top, *pcmd), set(new_with_content))
    else:
        added = {}

    # Untracked files are new in working-tree mode.
    if not staged:
        listed = _git(top, "ls-files", "-z", "--others", "--exclude-standard", check=False)
        for raw in filter(None, listed.split(b"\0")):
            p = _path(raw)
            cs.touched.add(p)
            if keep(p) and _selected(p, wanted) and p not in old_of and (top / p).is_file():
                old_of[p] = None
                cs.new_files.add(p)
                new_with_content.append(p)

    # Contents: the base version of every changed or deleted file, and in staged mode the
    # staged version, read with one batch call each.
    migrated_configs = {p for p in cs.deleted_other if is_linter_config(p)}
    base_specs = {}
    if base_rev is not None:
        for p, old in old_of.items():
            if old is not None:
                base_specs[p] = f"{base_rev}:{old}"
        for p in cs.deleted_files | migrated_configs:
            base_specs[p] = f"{base_rev}:{p}"
    blobs = read_blobs(top, base_specs.values()) if base_specs else {}
    staged_blobs = read_blobs(top, (f":{p}" for p in new_with_content)) if staged else {}

    for p in new_with_content:
        if staged:
            cur = _text(staged_blobs.get(f":{p}"))
            if cur is None:
                if staged_blobs.get(f":{p}") is not None:
                    continue  # binary content
                raise GitError(f"could not read staged file {p}, check for unresolved conflicts")
            cs.current_sources[p] = cur
        old = old_of.get(p)
        if old is None or p not in base_specs:
            cs.new_files.add(p)
            cs.renamed_from.pop(p, None)
            cs.base_sources[p] = None
            cs.added_lines[p] = _line_range(cs.current_sources[p]) if staged else _file_lines(top, p)
            continue
        src = _text(blobs.get(base_specs[p]))
        if src is None and blobs.get(base_specs[p]) is None:
            # Base content unavailable: treat the file as new rather than guess.
            cs.new_files.add(p)
            cs.renamed_from.pop(p, None)
            cs.base_sources[p] = None
            cs.added_lines[p] = _line_range(cs.current_sources[p]) if staged else _file_lines(top, p)
            continue
        cs.base_sources[p] = src
        cs.added_lines[p] = added.get(p, set())
    for p in cs.deleted_files | migrated_configs:
        spec = base_specs.get(p)
        cs.base_sources[p] = _text(blobs.get(spec)) if spec else None
    return cs


def changes_for_files(root: Path, files: list[str]) -> ChangeSet:
    """Without git: treat the given files as entirely new code."""
    cs = ChangeSet(base=None, root=root.resolve())
    for f in files:
        path = cs.root / f
        try:
            # Only the folder is resolved: a link in the project that points outside keeps its own name.
            rel = (path.parent.resolve() / path.name).relative_to(cs.root).as_posix()
        except ValueError as exc:
            raise ValueError(f"--files: {f} is outside the project") from exc
        cs.added_lines[rel] = _file_lines(root, rel)
        cs.new_files.add(rel)
        cs.base_sources[rel] = None
    return cs
