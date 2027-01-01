"""Co-change contracts mined from version history.

Follows Zimmermann et al., "Mining Version Histories to Guide Software Changes"
(ICSE 2004 / TSE 2005, the ROSE tool): every non-merge commit is a transaction, and a
rule ``A => B`` has *support* (commits that changed both) and *confidence* (support /
commits that changed ``A``). Transactions that touch more than 30 files (mass
reformatting, vendoring, big moves) are dropped, as ROSE does.

Renames are followed: a file's older commits are counted under its current name, so a
contract survives ``git mv``. Only files that still exist in ``HEAD`` take part.

The result is cached in the user's cache folder, keyed by the ``HEAD`` commit and the
mining parameters. The cache is plain JSON (never pickle), written atomically, and a
corrupt or foreign cache is ignored and rebuilt.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .config import cache_dir
from .gitdiff import PYTHON_SUFFIXES, GitError, _git, _path, _run, has_commits, toplevel

CACHE_FILE = "history.json"
CACHE_VERSION = 1
# Pairs seen together only once are never a contract; not storing them keeps the cache
# small on large histories.
MIN_STORED_SUPPORT = 2
_MARK = "\x01"

PARTNER_SUFFIXES = (
    *PYTHON_SUFFIXES,
    ".pyi",
    ".sql",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".html",
    ".jinja",
    ".jinja2",
    ".j2",
    ".proto",
    ".graphql",
    ".gql",
)


def default_include(path: str) -> bool:
    """Python files and the file types that usually change with them."""
    return path.lower().endswith(PARTNER_SUFFIXES)


def is_antecedent(path: str) -> bool:
    return path.endswith(PYTHON_SUFFIXES)


@dataclass
class CoChangeRule:
    antecedent: str  # repo-relative path
    consequent: str  # repo-relative path
    support: int  # commits containing both
    confidence: float  # support / commits containing antecedent


@dataclass
class History:
    commits_used: int
    rules: dict[str, list[CoChangeRule]]  # antecedent -> rules sorted by confidence desc
    file_commits: dict[str, int] = field(default_factory=dict)  # path -> commits that changed it
    head: str | None = None
    commits_skipped: int = 0  # commits dropped for touching too many files
    from_cache: bool = False

    def partners(self, path: str, min_support: int = 3, min_confidence: float = 0.8) -> list[CoChangeRule]:
        """Files that changed together with ``path`` in at least ``min_support`` commits and
        in at least ``min_confidence`` of the commits that changed ``path``."""
        return [
            r for r in self.rules.get(path, ()) if r.support >= min_support and r.confidence >= min_confidence - 1e-12
        ]

    def missed_partners(
        self, changed: set[str] | list[str], min_support: int = 3, min_confidence: float = 0.8
    ) -> list[CoChangeRule]:
        """Rules ``A => B`` where ``A`` is in ``changed`` and ``B`` is not (one per ``B``, best first)."""
        changed = set(changed)
        best: dict[str, CoChangeRule] = {}
        for a in sorted(changed):
            for r in self.partners(a, min_support, min_confidence):
                if r.consequent in changed:
                    continue
                cur = best.get(r.consequent)
                if cur is None or (r.confidence, r.support) > (cur.confidence, cur.support):
                    best[r.consequent] = r
        return sorted(best.values(), key=lambda r: (-r.confidence, -r.support, r.consequent))

    # ------------------------------------------------------------------ JSON form

    def to_json(self) -> dict:
        return {
            "commits_used": self.commits_used,
            "commits_skipped": self.commits_skipped,
            "head": self.head,
            "file_commits": self.file_commits,
            "rules": {a: [[r.consequent, r.support] for r in rs] for a, rs in self.rules.items()},
        }

    @classmethod
    def from_json(cls, data: dict) -> History:
        file_commits = {str(k): int(v) for k, v in data["file_commits"].items()}
        rules: dict[str, list[CoChangeRule]] = {}
        for a, rows in data["rules"].items():
            total = file_commits[a]
            rules[a] = [CoChangeRule(a, str(b), int(s), int(s) / total) for b, s in rows]
        return cls(
            commits_used=int(data["commits_used"]),
            rules=rules,
            file_commits=file_commits,
            head=data.get("head"),
            commits_skipped=int(data.get("commits_skipped", 0)),
        )


# --------------------------------------------------------------------------- git log


def _is_partial_clone(top: Path) -> bool:
    try:
        return bool(_run(top, "config", "--get", "extensions.partialclone").strip())
    except GitError:
        return False


def read_transactions(top: Path, rev: str = "HEAD", max_commits: int = 2000) -> list[tuple[str, list[str]]]:
    """``[(sha, [touched paths, renames resolved to their newest names]), ...]`` newest first.

    One ``git log`` call. Rename pairs are followed: from the commit that renamed
    ``old`` to ``new`` downwards in time, ``old`` is counted as the current name of
    ``new``. In a partial (blob-less) clone only exact renames are detected, so git
    never has to download file contents.
    """
    if max_commits <= 0:
        return []
    rename_flag = "-M100%" if _is_partial_clone(top) else "-M"
    out = _git(
        top,
        "log",
        "--no-merges",
        "--no-color",
        "--no-ext-diff",
        "--no-relative",
        "--ignore-submodules=all",
        "-z",
        "--name-status",
        rename_flag,
        f"--format={_MARK}%H",
        "-n",
        str(max_commits),
        rev,
        "--",
        timeout=1800,
    )
    toks = out.split(b"\0")
    alias: dict[str, str] = {}  # older path -> its newest name
    result: list[tuple[str, list[str]]] = []
    files: list[str] | None = None
    renames: list[tuple[str, str]] = []

    def flush() -> None:
        # Renames apply to commits older than this one, so register them only afterwards.
        for old, new in renames:
            alias[old] = alias.get(new, new)
        renames.clear()

    i, n = 0, len(toks)
    while i < n:
        tok = toks[i].lstrip(b"\n")
        i += 1
        if not tok:
            continue
        if tok.startswith(_MARK.encode()):
            flush()
            files = []
            result.append((tok[1:].decode("ascii", "replace"), files))
            continue
        if files is None:
            continue
        status = tok[:1]
        try:
            if status in (b"R", b"C"):
                old, new = _path(toks[i]), _path(toks[i + 1])
                i += 2
                files.append(alias.get(new, new))
                if status == b"R":
                    renames.append((old, new))
            else:
                p = _path(toks[i])
                i += 1
                files.append(alias.get(p, p))
        except IndexError:
            break
    flush()
    return result


def _head_files(top: Path) -> set[str]:
    out = _git(top, "ls-tree", "-r", "-z", "--full-tree", "HEAD")
    files = set()
    for rec in out.split(b"\0"):
        if not rec:
            continue
        meta, _, name = rec.partition(b"\t")
        if meta.startswith(b"160000") or meta.startswith(b"120000"):
            continue  # submodules and symlinks
        files.add(_path(name))
    return files


# --------------------------------------------------------------------------- mining


def mine_transactions(
    transactions: list[list[str]] | list[set[str]],
    max_files_per_commit: int = 30,
    include: Callable[[str], bool] | None = None,
    existing: set[str] | None = None,
) -> History:
    """Mine rules from transactions (lists of touched paths, any order)."""
    include = include or default_include
    file_commits: dict[str, int] = {}
    pairs: dict[str, dict[str, int]] = {}
    used = skipped = 0
    for touched in transactions:
        all_files = set(touched)
        if not all_files:
            continue
        if len(all_files) > max_files_per_commit:
            skipped += 1
            continue
        files = [f for f in all_files if include(f) and (existing is None or f in existing)]
        used += 1
        if not files:
            continue
        for f in files:
            file_commits[f] = file_commits.get(f, 0) + 1
        if len(files) < 2:
            continue
        for a in files:
            if not is_antecedent(a):
                continue
            row = pairs.get(a)
            if row is None:
                row = pairs[a] = {}
            for b in files:
                if b != a:
                    row[b] = row.get(b, 0) + 1
    rules: dict[str, list[CoChangeRule]] = {}
    for a, row in pairs.items():
        total = file_commits[a]
        rs = [CoChangeRule(a, b, s, s / total) for b, s in row.items() if s >= MIN_STORED_SUPPORT]
        if rs:
            rs.sort(key=lambda r: (-r.confidence, -r.support, r.consequent))
            rules[a] = rs
    return History(commits_used=used, rules=rules, file_commits=file_commits, commits_skipped=skipped)


def _cache_key(head: str, max_commits: int, max_files_per_commit: int) -> dict:
    return {
        "version": CACHE_VERSION,
        "head": head,
        "max_commits": max_commits,
        "max_files_per_commit": max_files_per_commit,
        "min_stored_support": MIN_STORED_SUPPORT,
        "suffixes": list(PARTNER_SUFFIXES),
    }


def _load_cache(path: Path, key: dict) -> History | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("key") != key:
            return None
        hist = History.from_json(data["history"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ZeroDivisionError):
        return None
    hist.from_cache = True
    return hist


def _save_cache(path: Path, key: dict, hist: History) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".history-", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"key": key, "history": hist.to_json()}, fh, separators=(",", ":"))
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    except OSError:
        pass  # a read-only home simply goes without a cache


def mine_history(
    root: Path,
    max_commits: int = 2000,
    max_files_per_commit: int = 30,
    include: Callable[[str], bool] | None = None,
    use_cache: bool = True,
) -> History:
    """Mine co-change rules ``A => B`` (``A`` a Python file) from the last ``max_commits``
    non-merge commits reachable from ``HEAD``.

    A custom ``include`` predicate bypasses the cache, since a function cannot be part of
    a cache key.
    """
    try:
        top = toplevel(Path(root))
    except GitError:
        return History(commits_used=0, rules={})
    if not has_commits(top):
        return History(commits_used=0, rules={})
    head = _run(top, "rev-parse", "HEAD").strip()
    cache_path = cache_dir(top) / CACHE_FILE
    cacheable = use_cache and include is None
    key = _cache_key(head, max_commits, max_files_per_commit)
    if cacheable:
        cached = _load_cache(cache_path, key)
        if cached is not None:
            return cached
    txs = read_transactions(top, head, max_commits)
    hist = mine_transactions([files for _, files in txs], max_files_per_commit, include, _head_files(top))
    hist.head = head
    if cacheable:
        _save_cache(cache_path, key, hist)
    return hist
