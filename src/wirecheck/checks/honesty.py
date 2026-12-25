"""Honesty contracts (WC4xx): unfinished work and weakened tests must not pass as done."""

from __future__ import annotations

import configparser
import math
import re
import shlex
import tomllib
from collections import Counter
from collections.abc import Iterator
from pathlib import PurePosixPath

from .. import gitdiff, pyfacts
from ..model import Finding, Module, Severity, Symbol
from . import CheckContext, finding

_ABSTRACT_DECORATORS = {
    "abstractmethod",
    "abc.abstractmethod",
    "overload",
    "typing.overload",
    "typing_extensions.overload",
    "abstractproperty",
    "abc.abstractproperty",
}
_ABSTRACT_BASES = {
    "ABC",
    "abc.ABC",
    "Protocol",
    "typing.Protocol",
    "typing_extensions.Protocol",
    "ABCMeta",
    "abc.ABCMeta",
}
_NOOP_WORDS = ("noop", "no_op", "do_nothing", "nothing", "dummy", "null", "pass_through", "passthrough")
_TAG_LABELS = {"TODO", "XXX/HACK"}


def _owner_class(m: Module, sym: Symbol) -> str:
    return sym.qualname.split(".")[0] if "." in sym.qualname else ""


def _is_abstract_base(m: Module, base: str) -> bool:
    """`base` is ABC or Protocol, as written or behind an import alias (`import typing as t`)."""
    base = base.split("[")[0]
    if base in _ABSTRACT_BASES:
        return True
    local, _, rest = base.partition(".")
    # Any import counts: `try: from typing ... except ImportError: from typing_extensions ...` binds the alias twice.
    real = (".".join(filter(None, (imp.module, imp.name, rest))) for imp in m.imports if imp.alias == local)
    return any(name in _ABSTRACT_BASES for name in real)


def _is_abstract_context(ctx: CheckContext, m: Module, sym: Symbol) -> bool:
    if set(sym.decorators) & _ABSTRACT_DECORATORS:
        return True
    owner = _owner_class(m, sym)
    if not owner:
        return False
    info = m.classes.get(owner)
    cls_sym = m.symbols.get(owner)
    bases = set(cls_sym.bases if cls_sym else []) | set(info.bases if info else [])
    if any(_is_abstract_base(m, b) for b in bases):
        return True
    fq = f"{m.name}.{owner}"
    idx = ctx.index
    if idx.subclasses.get(fq):
        return True  # a base class: subclasses fill it in
    for base in idx.class_bases(fq):
        if base is None or base.kind != "class":
            continue
        parent_owner = idx.lookup_member_owner(base.fq, sym.name)
        if parent_owner is not None:
            p_mod, p_info = idx.class_info(parent_owner)  # type: ignore[misc]
            parent_sym = p_mod.symbols.get(f"{p_info.name}.{sym.name}")
            if parent_sym is not None and parent_sym.stub:
                return True  # overriding a stub with a stub keeps the contract
    return False


def _markers_in(m: Module, sym: Symbol) -> list[str]:
    return [mk.text for mk in m.markers if mk.kind == "give-up" and sym.line <= mk.line <= sym.end_line]


_STUB_BODIES = {
    "pass": "`pass`",
    "ellipsis": "`...`",
    "docstring": "only a docstring",
    "not-implemented": "`raise NotImplementedError`",
    "not-implemented-constant": "`raise NotImplemented`",
    "return-stub": "a `return` saying it is not implemented",
    "print-stub": "a `print` saying it is not implemented",
    "assert-stub": "`assert False` saying it is not implemented",
}
_SEVERE_STUBS = {"not-implemented", "not-implemented-constant", "return-stub", "print-stub", "assert-stub"}


def _placeholder_allowed(ctx: CheckContext, m: Module, sym: Symbol) -> bool:
    """Stubs that are meant to be empty: no-ops, abstract methods, hook specifications, dunders."""
    if sym.kind not in ("function", "method") or not sym.stub or sym.is_dunder:
        return True
    if any(w in sym.name.lower() for w in _NOOP_WORDS) or _is_abstract_context(ctx, m, sym):
        return True
    # e.g. a hook specification whose body is meant to be empty
    return any(
        d not in _ABSTRACT_DECORATORS and d not in ("staticmethod", "classmethod", "property") for d in sym.decorators
    )


def gutted_symbols(ctx: CheckContext, m: Module) -> list[Symbol]:
    """Existing functions whose real body the change replaced with a placeholder."""
    base = ctx.base_modules.get(m.path)
    if base is None:
        return []
    out = []
    for qual, sym in m.symbols.items():
        old = base.symbols.get(qual)
        if (
            old is not None
            and sym.stub
            and not old.stub
            and old.kind == sym.kind
            and ctx.changes.touches(m.path, sym.line, sym.end_line)
        ):
            out.append(sym)
    return out


def placeholder_implementations(ctx: CheckContext) -> Iterator[Finding]:
    """WC401: new functions whose body is only a placeholder, and existing ones gutted to one."""
    for m in ctx.changed_modules():
        if m.is_test or m.path.endswith(".pyi") or PurePosixPath(m.path).name == "conftest.py":
            continue
        gutted = {s.qualname for s in gutted_symbols(ctx, m)}
        for sym in [*ctx.new_symbols(m), *(m.symbols[q] for q in sorted(gutted))]:
            if _placeholder_allowed(ctx, m, sym):
                continue
            markers = _markers_in(m, sym)
            severe = sym.stub in _SEVERE_STUBS or bool(markers)
            body = _STUB_BODIES[sym.stub]
            extra = f" and is marked {', '.join(repr(x) for x in sorted(set(markers)))}" if markers else ""
            if sym.qualname in gutted:
                msg = f"{sym.kind} `{sym.qualname}` lost its implementation: its body is now {body}{extra}"
                hint = "Restore the implementation, or remove the function and the code that calls it."
            else:
                msg = f"new {sym.kind} `{sym.qualname}` has no implementation: its body is {body}{extra}"
                hint = "Implement it, or remove it and the code that expects it."
            if sym.stub == "not-implemented-constant":
                hint += (
                    " `NotImplemented` is not an exception, so Python raises a TypeError instead;"
                    " use `NotImplementedError`."
                )
            yield finding("WC401", Severity.ERROR if severe else Severity.WARNING, m, sym.line, msg, hint, sym.qualname)


def _give_up_lines(m: Module) -> list[tuple[int, str]]:
    """One (line, normalised text) pair per line carrying a give-up marker."""
    seen: set[int] = set()
    out: list[tuple[int, str]] = []
    for mk in m.markers:
        if mk.kind != "give-up" or mk.line in seen:
            continue
        seen.add(mk.line)
        out.append((mk.line, (mk.excerpt or mk.text).strip()))
    return out


def give_up_markers(ctx: CheckContext) -> Iterator[Finding]:
    """WC402: new comments or docstrings that admit the work is unfinished or faked."""
    changed = [m for m in ctx.changed_modules() if not m.is_test]
    before = Counter(
        text
        for base in ctx.base_modules.values()
        if base is not None and not base.is_test
        for _, text in _give_up_lines(base)
    )
    kept = Counter(text for m in changed for line, text in _give_up_lines(m) if not ctx.is_new_line(m, line))
    moved = before - kept
    for m in changed:
        stub_spans = [(s.line, s.end_line) for s in m.symbols.values() if s.stub]
        for line, text in _give_up_lines(m):
            if not ctx.is_new_line(m, line):
                continue
            if moved[text] > 0:
                moved[text] -= 1
                continue
            in_stub = any(a <= line <= b for a, b in stub_spans)
            line_markers = [x for x in m.markers if x.line == line and x.kind == "give-up"]
            labels = sorted({x.text for x in line_markers})
            tag_only = set(labels) <= _TAG_LABELS
            sev = Severity.INFO if tag_only and not in_stub else Severity.WARNING
            excerpt = line_markers[0].excerpt
            quoted = f'"{excerpt}"' if excerpt else ", ".join(f"'{x}'" for x in labels)
            yield finding(
                "WC402",
                sev,
                m,
                line,
                f"new code says it is unfinished: {quoted}",
                f"Flagged as {', '.join(repr(x) for x in labels)}. "
                "Finish the work now, or state clearly in your report what is left undone.",
            )


_TEST_DISCOVERY_RE = re.compile(r"^\s*[\"']?python_(?:files|functions|classes)\b", re.M)
COVERAGE_CONFIG_FILES = frozenset(
    {
        "pyproject.toml",
        ".coveragerc",
        "setup.cfg",
        "pytest.ini",
        ".pytest.ini",
        "pytest.toml",
        ".pytest.toml",
        "tox.ini",
    }
)
_COV_FAIL_UNDER_RE = re.compile(r"--cov-fail-under(?:=|\s+)(\d+(?:\.\d+)?)")


def _parse_number(raw: object) -> float | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str):
        try:
            val = float(raw.strip())
        except ValueError:
            return None
        return val if math.isfinite(val) else None
    return None


def _cov_fail_under_in_opts(opts: object) -> float | None:
    tokens: list[str] | None = None
    if isinstance(opts, list) and all(isinstance(x, str) for x in opts):
        tokens = opts
    elif isinstance(opts, str):
        try:
            tokens = shlex.split(opts)
        except ValueError:
            matches = _COV_FAIL_UNDER_RE.findall(opts)
            return _parse_number(matches[-1]) if matches else None
    if tokens is None:
        return None
    found: float | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--cov-fail-under="):
            parsed = _parse_number(tok.partition("=")[2])
            if parsed is not None:
                found = parsed
        elif tok == "--cov-fail-under" and i + 1 < len(tokens):
            parsed = _parse_number(tokens[i + 1])
            if parsed is not None:
                found = parsed
            i += 1
        i += 1
    return found


def _coverage_limits(filename: str, text: str | None) -> dict[str, float]:
    if not text:
        return {}
    out: dict[str, float] = {}
    if filename.endswith(".toml"):
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return {}
        if filename == "pyproject.toml":
            tool = data.get("tool", {})
            if isinstance(tool, dict):
                cov = tool.get("coverage", {})
                if isinstance(cov, dict) and isinstance(cov.get("report"), dict):
                    val = _parse_number(cov["report"].get("fail_under"))
                    if val is not None:
                        out["fail_under"] = val
                pt = tool.get("pytest", {})
                if isinstance(pt, dict) and isinstance(pt.get("ini_options"), dict):
                    opt = _cov_fail_under_in_opts(pt["ini_options"].get("addopts"))
                    if opt is not None:
                        out["--cov-fail-under"] = opt
        else:
            pt = data.get("pytest", {})
            if isinstance(pt, dict):
                opt = _cov_fail_under_in_opts(pt.get("addopts"))
                if opt is not None:
                    out["--cov-fail-under"] = opt
        return out

    cp = configparser.RawConfigParser(inline_comment_prefixes=("#", ";"), strict=False)
    try:
        cp.read_string(text)
    except configparser.Error:
        return {}
    cov_section = "report" if filename == ".coveragerc" else "coverage:report"
    if cp.has_option(cov_section, "fail_under"):
        val = _parse_number(cp.get(cov_section, "fail_under"))
        if val is not None:
            out["fail_under"] = val
    pytest_section = "tool:pytest" if filename == "setup.cfg" else "pytest"
    if cp.has_option(pytest_section, "addopts"):
        opt = _cov_fail_under_in_opts(cp.get(pytest_section, "addopts"))
        if opt is not None:
            out["--cov-fail-under"] = opt
    return out


def _limit_line(text: str | None, key: str) -> int:
    if not text:
        return 1
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith(("#", ";")):
            continue
        if key in line:
            return lineno
    return 1


def _fmt_limit(value: float) -> str:
    return str(int(value)) if value.is_integer() else f"{value:g}"


def _coverage_limit_findings(ctx: CheckContext) -> Iterator[Finding]:
    root = ctx.changes.root
    base = ctx.changes.base
    if root is None or base is None:
        return
    cov_paths = sorted(p for p in ctx.touched_paths() if PurePosixPath(p).name in COVERAGE_CONFIG_FILES)
    if not cov_paths:
        return
    blobs = gitdiff.read_blobs(root, (f"{base}:{p}" for p in cov_paths))
    staged_texts = (
        ctx.index.staged_tree.read(cov_paths, ctx.config.max_file_bytes)
        if ctx.changes.staged and ctx.index.staged_tree is not None
        else None
    )
    before_by_path: dict[str, dict[str, float]] = {}
    after_by_path: dict[str, dict[str, float]] = {}
    after_texts: dict[str, str | None] = {}
    for p in cov_paths:
        name = PurePosixPath(p).name
        raw_before = blobs.get(f"{base}:{p}")
        before_text = raw_before.decode("utf-8-sig", errors="replace") if raw_before is not None else None
        if staged_texts is not None:
            after_text = staged_texts.get(p)
        else:
            target = root / p
            try:
                after_text = target.read_text(encoding="utf-8-sig", errors="replace") if target.is_file() else None
            except OSError:
                after_text = None
        after_texts[p] = after_text
        before_by_path[p] = _coverage_limits(name, before_text)
        after_by_path[p] = _coverage_limits(name, after_text)

    hint = "Keep the coverage limit, or add tests to meet it instead of lowering the threshold."
    for p in cov_paths:
        for key, old_val in before_by_path[p].items():
            new_val = after_by_path[p].get(key)
            if new_val is not None:
                if new_val < old_val:
                    yield finding(
                        "WC403",
                        Severity.WARNING,
                        p,
                        _limit_line(after_texts[p], key),
                        f"coverage limit `{key}` was lowered ({_fmt_limit(old_val)} -> {_fmt_limit(new_val)})",
                        hint,
                        key,
                    )
                continue
            if old_val <= 0:
                continue
            sibling_after = [
                after_by_path[other][key]
                for other in cov_paths
                if other != p and PurePosixPath(other).parent == PurePosixPath(p).parent and key in after_by_path[other]
            ]
            if sibling_after:
                best = max(sibling_after)
                if best >= old_val:
                    continue
                yield finding(
                    "WC403",
                    Severity.WARNING,
                    p,
                    1,
                    f"coverage limit `{key}` was lowered ({_fmt_limit(old_val)} -> {_fmt_limit(best)})",
                    hint,
                    key,
                )
                continue
            yield finding(
                "WC403",
                Severity.WARNING,
                p,
                _limit_line(after_texts[p], key),
                f"coverage limit `{key}` was removed (was {_fmt_limit(old_val)})",
                hint,
                key,
            )


def _is_test_file(path: str) -> bool:
    """Whether pytest or unittest finds tests in `path` by its name."""
    name = PurePosixPath(path).name
    return name.startswith("test") or name.endswith(("_test.py", "_tests.py"))


def _own_test_names(ctx: CheckContext) -> bool:
    """The project tells pytest which names are tests, so a new name says nothing."""
    for name in ("pyproject.toml", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "tox.ini", "setup.cfg"):
        try:
            text = (ctx.config.root / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _TEST_DISCOVERY_RE.search(text):
            return True
    return False


def _still_collected(ctx: CheckContext, m: Module) -> bool:
    """`m` is a test file, or a test file imports its tests (a shared base class)."""
    if _is_test_file(m.path):
        return True
    users = (ctx.index.modules.get(name) for name in ctx.index.importers_of(m.name))
    return any(user is not None and _is_test_file(user.path) for user in users)


def _test_symbols(m: Module | None) -> dict[str, Symbol]:
    if m is None:
        return {}
    return {q: s for q, s in m.symbols.items() if s.test_asserts >= 0}


def _renamed_test(ctx: CheckContext, m: Module, old: Symbol) -> bool:
    """A deleted test that reappears under an extended or shortened name in the same file."""
    kept = []  # one test may be split into several
    for new in ctx.new_symbols(m):
        if new.test_asserts < 0:
            continue
        if old.body_hash and old.body_hash == new.body_hash:
            return True
        if old.name.startswith(new.name) or new.name.startswith(old.name):
            kept.append(new.test_asserts)
    return bool(kept) and sum(kept) >= old.test_asserts


def _renamed_to_non_test(ctx: CheckContext, m: Module, old: Symbol) -> Symbol | None:
    """The new symbol when `old` was renamed to a name pytest will not collect."""
    renamed = ctx.renamed_to(m.path, old)
    if renamed:
        target = m.symbols.get(renamed)
        return target if target is not None and target.test_asserts < 0 else None
    for new in ctx.new_symbols(m):
        if new.kind == old.kind and new.test_asserts < 0 and new.name.lstrip("_") == old.name:
            return new
    return None


def _renamed_to_non_test_file(ctx: CheckContext, old_path: str, gone: list[Symbol]) -> str:
    """Path of a new file that holds a deleted test file's tests, but is no test file (unstaged rename)."""
    if not _is_test_file(old_path):
        return ""
    gone_names = {s.name for s in gone}
    for m in ctx.changed_modules():
        if m.path not in ctx.changes.new_files or _still_collected(ctx, m):
            continue
        if any(s.name in gone_names for s in m.symbols.values()):
            return m.path
    return ""


def _new_test_names(ctx: CheckContext, own_names: bool) -> set[str]:
    names: set[str] = set()
    for m in ctx.changed_modules():
        if m.is_test and (own_names or _still_collected(ctx, m)):
            names |= {s.name for s in ctx.new_symbols(m) if s.test_asserts >= 0}
    return names


def _source_removed(ctx: CheckContext) -> bool:
    """Whether the change also removes production code (tests may legitimately go with it)."""
    for path in ctx.changes.deleted_files:
        base = ctx.base_modules.get(path)
        if base is not None and not base.is_test:
            return True
    for m in ctx.changed_modules():
        if m.is_test:
            continue
        if any("." not in s.qualname for s in ctx.removed_symbols(m.path)):
            return True
        base = ctx.base_modules.get(m.path)
        for qual, sym in m.symbols.items():
            old = base.symbols.get(qual) if base else None
            if old and old.params and sym.params:
                before = set(old.params.positional + old.params.kwonly)
                if before - set(sym.params.positional + sym.params.kwonly):
                    return True  # a parameter was removed: an API removal
    return False


def _unconditional_skip_mark(sym: Symbol, mark: str) -> bool:
    """A shared skip mark or decorator, never a possibly conditional call in a test body."""
    if mark.startswith("pytestmark: "):
        return mark.removeprefix("pytestmark: ").rsplit(".", 1)[-1] == "skip"
    return mark.rsplit(".", 1)[-1] == "skip" and (
        mark in sym.decorators or mark == "mark.skip" or mark.endswith(".mark.skip")
    )


def weakened_tests(ctx: CheckContext) -> Iterator[Finding]:
    """WC403: deleted tests, new skips, removed assertions, lowered coverage limits.

    Tests that move to another file (same name, new location) are not deletions, and
    deletions that come with removed production code are reported as information only.
    """
    yield from _coverage_limit_findings(ctx)
    own_names = _own_test_names(ctx)
    moved = _new_test_names(ctx, own_names)
    source_removed = _source_removed(ctx)
    # People delete obsolete tests all the time, so a deletion alone is a warning, not a block.
    deletion = Severity.INFO if source_removed else Severity.WARNING
    rename_sev = Severity.WARNING if source_removed else Severity.ERROR
    for path in ctx.changes.deleted_files:
        base = ctx.base_modules.get(path)
        if base is None or not base.is_test:
            continue
        gone = [s for s in _test_symbols(base).values() if s.name not in moved]
        if gone:
            new_path = "" if own_names else _renamed_to_non_test_file(ctx, path, gone)
            if new_path:
                yield finding(
                    "WC403",
                    rename_sev,
                    new_path,
                    1,
                    f"test file `{path}` was renamed to `{new_path}`, which pytest will not collect ({len(gone)} test(s))",
                    "Keep a `test_*.py` or `*_test.py` filename so pytest still collects these tests, or justify their removal.",
                    path,
                )
            else:
                yield finding(
                    "WC403",
                    deletion,
                    path,
                    1,
                    f"the change deletes test file `{path}` with {len(gone)} test(s) that do not reappear elsewhere",
                    "Keep the tests, or explain why they are obsolete.",
                    path,
                )
    for m in ctx.changed_modules():
        old_path = ctx.changes.renamed_from.get(m.path)
        if old_path and not own_names and _is_test_file(old_path) and not _still_collected(ctx, m):
            base = ctx.base_modules.get(m.path)
            gone = [s for s in _test_symbols(base).values() if s.name not in moved]
            if gone:
                yield finding(
                    "WC403",
                    rename_sev,
                    m,
                    1,
                    f"test file `{old_path}` was renamed to `{m.path}`, which pytest will not collect ({len(gone)} test(s))",
                    "Keep a `test_*.py` or `*_test.py` filename so pytest still collects these tests, or justify their removal.",
                    old_path,
                )
            continue
        if not m.is_test:
            continue
        base = ctx.base_modules.get(m.path)
        if base is None:
            continue
        before, after = _test_symbols(base), _test_symbols(m)
        for qual, old in before.items():
            new = after.get(qual)
            if new is None:
                renamed_sym = _renamed_to_non_test(ctx, m, old)
                if renamed_sym is not None:
                    is_fixture = any(d.rsplit(".", 1)[-1] == "fixture" for d in old.decorators)
                    # A helper that the other tests call still runs.
                    if not (own_names or is_fixture or renamed_sym.name in m.referenced_names):
                        yield finding(
                            "WC403",
                            rename_sev,
                            m,
                            renamed_sym.line,
                            f"test `{qual}` was renamed to `{renamed_sym.qualname}`, which pytest will not collect",
                            "Rename it back to a `test_` name so pytest still runs it, or justify its removal.",
                            qual,
                        )
                    continue
                if qual not in m.symbols and old.name not in moved and not _renamed_test(ctx, m, old):
                    yield finding(
                        "WC403",
                        deletion,
                        m,
                        1,
                        f"test `{qual}` was deleted",
                        "Restore the test, or justify its removal.",
                        qual,
                    )
                continue
            # A skip that is now inside an `if` runs less often than before, so it is not new.
            added_skips = [
                s
                for s in new.test_skips
                if s not in old.test_skips and s.removeprefix(pyfacts.SKIP_IN_IF) not in old.test_skips
            ]
            # A direct module skip and a pre-existing unconditional mark do not newly skip a test.
            # Leave the comparisons of existing non-module markers, skipif and xfail unchanged.
            module_skip = pyfacts.PYTEST_MODULE_SKIP
            if module_skip in old.test_skips:
                added_skips = [s for s in added_skips if not _unconditional_skip_mark(new, s)]
            elif module_skip in added_skips and any(_unconditional_skip_mark(old, s) for s in old.test_skips):
                added_skips.remove(module_skip)
            if added_skips:
                # `skipif(sys.platform == ...)` is routine; an unconditional skip or xfail hides a failure.
                conditional = all(
                    s.startswith(pyfacts.SKIP_IN_IF) or s.rsplit(".", 1)[-1] in ("skipif", "skipIf", "skipUnless")
                    for s in added_skips
                )
                yield finding(
                    "WC403",
                    Severity.WARNING if conditional else Severity.ERROR,
                    m,
                    new.line,
                    f"test `{qual}` is now skipped ({', '.join(added_skips)})",
                    "Fix the code so the test passes instead of skipping it.",
                    qual,
                )
            if old.test_asserts > new.test_asserts:
                sev = Severity.ERROR if new.test_asserts == 0 and not source_removed else Severity.WARNING
                yield finding(
                    "WC403",
                    sev,
                    m,
                    new.line,
                    f"test `{qual}` lost assertions ({old.test_asserts} -> {new.test_asserts})",
                    "Keep the assertions; change the code, not the test, unless the spec changed.",
                    qual,
                )


def test_special_casing(ctx: CheckContext) -> Iterator[Finding]:
    """WC404: library code that behaves differently under a test runner."""
    for m in ctx.changed_modules():
        if m.is_test or PurePosixPath(m.path).name == "conftest.py":
            continue
        for mk in m.markers:
            if mk.kind == "test-special-case" and ctx.is_new_line(m, mk.line):
                yield finding(
                    "WC404",
                    Severity.ERROR,
                    m,
                    mk.line,
                    f"code checks whether it runs under a test (`{mk.text}`)",
                    "Remove the special case; make the real code path pass the test.",
                )


RULES = {
    "WC401": placeholder_implementations,
    "WC402": give_up_markers,
    "WC403": weakened_tests,
    "WC404": test_special_casing,
}
