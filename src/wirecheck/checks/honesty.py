"""Honesty contracts (WC4xx): unfinished work and weakened tests must not pass as done."""

from __future__ import annotations

import ast
import builtins
import configparser
import re
import shlex
import symtable
import tomllib
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator
from contextlib import suppress
from pathlib import PurePosixPath

from .. import gitdiff, pyfacts
from ..model import Finding, Marker, Module, Severity, Symbol
from ..pyparse import _SUPPRESS_RE, _ignored_rules
from . import CheckContext, finding, location

_ABSTRACT_DECORATORS = {
    "abstractmethod",
    "abc.abstractmethod",
    "abc.abstractclassmethod",
    "abc.abstractstaticmethod",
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

_STDLIB_NOOP_OVERRIDES = {
    ("http.server.BaseHTTPRequestHandler", "log_message"),
    ("cmd.Cmd", "emptyline"),
}
_NOOP_WORDS = ("noop", "no_op", "do_nothing", "nothing", "dummy", "null", "pass_through", "passthrough")
_NOOP_CLASS_WORDS = {"null", "noop", "dummy", "fake", "stub"}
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
    return _parent_allows_placeholder(ctx, m, sym)


def _resolve_import_alias(m: Module, name: str, aliases: dict[str, str]) -> str:
    """Expand an imported alias unless a local definition shadows it."""
    root, dot, tail = name.partition(".")
    if root in m.symbols:
        return ""
    return aliases.get(root, root) + dot + tail


def _has_abstract_decorator(m: Module, sym: Symbol) -> bool:
    """Recognize abstract decorators, including imported aliases."""
    if set(sym.decorators) & _ABSTRACT_DECORATORS:
        return True
    if not sym.decorators:
        return False
    aliases = pyfacts._module_import_aliases(m.imports)
    return any(_resolve_import_alias(m, decorator, aliases) in _ABSTRACT_DECORATORS for decorator in sym.decorators)


def _parent_method(ctx: CheckContext, base_fq: str, name: str) -> tuple[Module, Symbol] | None:
    """Find the project method inherited through a base class."""
    idx = ctx.index
    owner = idx.lookup_member_owner(base_fq, name)
    if owner is None:
        return None
    entry = idx.class_info(owner)
    if entry is None:
        return None
    mod, info = entry
    method = mod.symbols.get(f"{info.name}.{name}")
    if method is None or method.kind != "method":
        return None
    return mod, method


def _parent_allows_placeholder(ctx: CheckContext, m: Module, sym: Symbol) -> bool:
    """Check whether an inherited method permits an empty override."""
    owner = _owner_class(m, sym)
    if not owner:
        return False
    idx = ctx.index
    if sym.stub == "pass":
        # An override that did real work before the change lost it, whatever its parent does.
        if _markers_in(m, sym) or all(s.qualname != sym.qualname for s in ctx.new_symbols(m)):
            return False
        info = m.classes.get(owner)
        if info is None:
            return False
        aliases = pyfacts._module_import_aliases(m.imports)
        # Check project methods and standard library hooks in declared base order.
        for base in info.bases:
            core = base.split("[")[0]
            ref = idx.resolve_dotted(m, core)
            if ref is None:
                resolved = _resolve_import_alias(m, core, aliases)
                if (resolved, sym.name) in _STDLIB_NOOP_OVERRIDES:
                    return True
                continue
            if ref.kind != "class":
                continue
            parent = _parent_method(ctx, ref.fq, sym.name)
            if parent is None:
                continue
            p_mod, p_sym = parent
            # An empty parent keeps the contract: `def close(self): pass` over an empty `close` is common.
            return bool(p_sym.stub) or not _has_abstract_decorator(p_mod, p_sym)
        return False

    for base in idx.class_bases(f"{m.name}.{owner}"):
        if base is None or base.kind != "class":
            continue
        parent = _parent_method(ctx, base.fq, sym.name)
        if parent is not None and parent[1].stub:
            return True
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
    if sym.kind not in ("function", "method") or sym.is_dunder:
        return True
    if sym.type_checking and sym.stub == "ellipsis":
        return True
    if any(w in sym.name.lower() for w in _NOOP_WORDS) or _is_abstract_context(ctx, m, sym):
        return True
    if sym.says_empty and not _markers_in(m, sym):
        return True  # the author says it is empty on purpose, and no TODO says otherwise
    if (
        m.sets_down_revision
        and sym.kind == "function"
        and sym.name in {"upgrade", "downgrade"}
        and sym.stub in {"pass", "ellipsis", "docstring"}
    ):
        return True  # Alembic permits empty migration hooks, including merge revisions.
    # e.g. `NullLogger`, but not `Nullable`: only whole words of the class name count
    class_words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", _owner_class(m, sym))
    if (
        any(w.lower() in _NOOP_CLASS_WORDS for w in class_words)
        and sym.stub not in _SEVERE_STUBS
        and not _markers_in(m, sym)
    ):
        return True
    # e.g. a hook specification whose body is meant to be empty
    return any(
        d not in _ABSTRACT_DECORATORS and d not in ("staticmethod", "classmethod", "property") for d in sym.decorators
    )


# Two decisions and a fallthrough, or a loop. A flag or version check that got simpler has 3 or 4 statements.
_MIN_REAL_BODY = 5


def _may_override(ctx: CheckContext, m: Module, sym: Symbol) -> bool:
    """A base class has this method, or may have it. A constant is then a normal answer to its question."""
    owner = _owner_class(m, sym)
    if not owner:
        return False
    idx = ctx.index
    fq = f"{m.name}.{owner}"
    return idx.class_info(fq) is None or any(
        base is None or base.kind != "class" or idx.class_has_member(base.fq, sym.name) is not False
        for base in idx.class_bases(fq)
    )


def _became_constant(ctx: CheckContext, m: Module, old: Symbol, sym: Symbol) -> bool:
    """The body did real work and is now a single `return` of a constant."""
    return (
        bool(sym.constant_return)
        and sym.body_size == 1
        and old.body_size >= _MIN_REAL_BODY
        and not old.constant_return  # the rest of the old body never ran
        and not ctx.renamed_to(m.path, old)  # the work moved to a new function
        and not _may_override(ctx, m, sym)
    )


def gutted_symbols(ctx: CheckContext, m: Module) -> list[Symbol]:
    """Existing functions whose real body the change replaced with a placeholder or a constant."""
    base = ctx.base_modules.get(m.path)
    if base is None:
        return []
    out = []
    for qual, sym in m.symbols.items():
        old = base.symbols.get(qual)
        if (
            old is not None
            and not old.stub
            and old.kind == sym.kind
            and (
                ctx.changes.touches(m.path, sym.line, sym.end_line)
                if sym.stub
                # Often a pure deletion that keeps the last `return True`, so there is no added line to look for.
                else _became_constant(ctx, m, old, sym)
            )
        ):
            out.append(sym)
    return out


def placeholder_implementations(ctx: CheckContext) -> Iterator[Finding]:
    """WC401: new functions whose body is only a placeholder, and existing ones gutted to one."""
    for m in ctx.changed_modules():
        if m.is_test or m.path.endswith(".pyi") or PurePosixPath(m.path).name == "conftest.py":
            continue
        gutted = {s.qualname for s in gutted_symbols(ctx, m)}
        new = [s for s in ctx.new_symbols(m) if s.stub]  # a new function may return a constant
        for sym in [*new, *(m.symbols[q] for q in sorted(gutted))]:
            if _placeholder_allowed(ctx, m, sym):
                continue
            markers = _markers_in(m, sym)
            # A constant can be the right answer, so that is never more than a warning.
            severe = bool(sym.stub) and (sym.stub in _SEVERE_STUBS or bool(markers))
            body = _STUB_BODIES[sym.stub] if sym.stub else f"`{sym.constant_return}`"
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


_DEBUGGER_PROJECT_NAMES = {"pdb", "ipdb", "pudb", "debugpy", "pydevd", "bdb", "rpdb", "wdb", "web_pdb", "debugger"}


def _is_debugger_project(ctx: CheckContext) -> bool:
    """True if the repository itself is a Python debugger."""
    names = {ctx.config.root.name.lower().replace("-", "_")}
    for mod_name in ctx.index.modules:
        names.add(mod_name.split(".", 1)[0].lower())
    return bool(names & _DEBUGGER_PROJECT_NAMES)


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


def _debugger_lines(m: Module) -> list[tuple[int, str]]:
    """One (line, label) pair per line calling a debugger hook."""
    seen: set[int] = set()
    out: list[tuple[int, str]] = []
    for mk in m.markers:
        if mk.kind != "debugger" or mk.line in seen:
            continue
        seen.add(mk.line)
        out.append((mk.line, mk.text))
    return out


def give_up_markers(ctx: CheckContext) -> Iterator[Finding]:
    """WC402: new comments/docstrings that admit unfinished work, or leftover debugger calls."""
    changed = [m for m in ctx.changed_modules() if not m.is_test]
    before = Counter(
        text
        for base in ctx.base_modules.values()
        if base is not None and not base.is_test
        for _, text in _give_up_lines(base)
    )
    kept = Counter(text for m in changed for line, text in _give_up_lines(m) if not ctx.is_new_line(m, line))
    moved = before - kept
    is_debugger = _is_debugger_project(ctx)
    dbg_before = Counter(
        label
        for base in ctx.base_modules.values()
        if base is not None and not base.is_test
        for _, label in _debugger_lines(base)
    )
    dbg_kept = Counter(label for m in changed for line, label in _debugger_lines(m) if not ctx.is_new_line(m, line))
    dbg_moved = dbg_before - dbg_kept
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
        if is_debugger:
            continue
        for line, label in _debugger_lines(m):
            if not ctx.is_new_line(m, line):
                continue
            if dbg_moved[label] > 0:
                dbg_moved[label] -= 1
                continue
            yield finding(
                "WC402",
                Severity.WARNING,
                m,
                line,
                f"debugger call `{label}` left in the code",
                "Remove it before finishing, or guard it behind `if DEBUG:`.",
            )


_TEST_DISCOVERY_RE = re.compile(r"^\s*[\"']?python_(?:files|functions|classes)\b", re.M)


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


def _renamed_test(ctx: CheckContext, m: Module, old: Symbol, ignore: Collection[str] = ()) -> bool:
    """A deleted test that reappears under an extended or shortened name in the same file."""
    kept = []  # one test may be split into several
    for new in ctx.new_symbols(m):
        if new.test_asserts < 0 or new.qualname in ignore:
            continue
        if old.body_hash and old.body_hash == new.body_hash:
            return True
        if old.name.startswith(new.name) or new.name.startswith(old.name):
            kept.append(new.test_asserts)
    return bool(kept) and sum(kept) >= old.test_asserts


def _became_cases(ctx: CheckContext, m: Module, gone: list[Symbol]) -> bool:
    """The new parametrized tests in the file write out at least one case for each deleted test."""
    old_skips = set.intersection(*(set(s.test_skips) for s in gone))
    cases = {
        s.qualname: s.param_cases
        for s in ctx.new_symbols(m)
        if s.param_cases and s.test_asserts > 0 and old_skips.issuperset(s.test_skips) and _may_be_collected(m, s)
    }
    # A test that was only renamed to another test needs no case; a parametrized one needs all of its own.
    needed = sum(max(1, old.param_cases) for old in gone if not _renamed_test(ctx, m, old, ignore=cases))
    return sum(cases.values()) >= needed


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


def _class_switch_off(mark: str) -> bool:
    """`__test__ = False`, or a skip in the setup of the class."""
    return mark == pyfacts.SWITCHED_OFF or mark.split(": ")[0] in pyfacts.SKIPPING_SETUPS


def _already_skipped(old: Symbol) -> bool:
    """The test had a skip before that did not depend on an `if`."""
    return any(
        _class_switch_off(s) or (not s.startswith(pyfacts.SKIP_IN_IF) and s.rsplit(".", 1)[-1] in ("skip", "skipTest"))
        for s in old.test_skips
    )


def _runs_in_a_subclass(ctx: CheckContext, m: Module, sym: Symbol) -> bool:
    """A base class that holds the tests and is switched off itself, while its subclasses run them."""
    owner = sym.qualname.split(".")[0]
    here = {base.split("[")[0] for info in m.classes.values() for base in info.bases}
    return owner in here or bool(ctx.index.descendants(f"{m.name}.{owner}"))


def _patched_call_hint(ctx: CheckContext, targets: list[str]) -> str:
    if len(targets) == 1:
        target = targets[0]
        mod_name, _, attr = target.rpartition(".")
        mod = ctx.index.modules.get(mod_name)
        sym = mod.symbols.get(attr) if mod is not None else None
        if sym is None and "." in mod_name:
            pkg_name, _, cls_name = mod_name.rpartition(".")
            mod = ctx.index.modules.get(pkg_name)
            sym = mod.symbols.get(f"{cls_name}.{attr}") if mod is not None else None
        if sym is not None:
            return (
                f"Test the real `{target}` ({location(sym)}) or a caller that uses it as a dependency, "
                "not the monkeypatched replacement."
            )
    return "Test the real function (or a caller that uses the patched dependency), not the monkeypatched replacement."


def _may_be_collected(m: Module, sym: Symbol) -> bool:
    """Not a fixture named `test_client`, nor a method of a helper class that is no test case."""
    if any(d.rsplit(".", 1)[-1] == "fixture" for d in sym.decorators):
        return False
    owner = m.symbols.get(_owner_class(m, sym))
    return owner is None or owner.name.startswith("Test") or bool(owner.bases)


def _unchecked_new_tests(ctx: CheckContext) -> Iterator[Finding]:
    """New tests that run code but check nothing. A test that was only renamed or moved is not new."""
    gone = [
        s
        for path, base in ctx.base_modules.items()
        if base is not None and base.is_test
        for s in ctx.removed_symbols(path)
        if s.test_asserts >= 0
    ]
    gone_names = {s.name for s in gone}
    gone_bodies = {s.body_hash for s in gone if s.body_hash}
    for m in ctx.changed_modules():
        if not m.is_test or not _still_collected(ctx, m):
            continue
        for sym in ctx.new_symbols(m):
            if not sym.test_unchecked or sym.test_skips or not _may_be_collected(m, sym):
                continue
            if sym.name in gone_names or sym.body_hash in gone_bodies:
                continue
            if sym.test_unchecked == "bare-compare":
                yield finding(
                    "WC403",
                    Severity.WARNING,
                    m,
                    sym.line,
                    f"new test `{sym.qualname}` compares values but never asserts the result",
                    "Put `assert` in front of the comparison; without it the test passes either way.",
                    sym.qualname,
                )
            else:
                yield finding(
                    "WC403",
                    Severity.INFO,
                    m,
                    sym.line,
                    f"new test `{sym.qualname}` has no assertion that can fail",
                    "Assert the expected result, unless the test is only meant to show that nothing crashes.",
                    sym.qualname,
                )


_WORKFLOW_PATH = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$", re.IGNORECASE)  # gitdiff.is_workflow
# A command that ends by reporting success whatever happened before it.
_MASKING = re.compile(r"(?:\|\|\s*(?:true|:|exit\s+0|echo\b[^;&|>]*$)|;\s*(?:true|exit\s+0))(?=\s|$)", re.IGNORECASE)
_CONTINUE_ON_ERROR_TRUE = re.compile(r"^\s*(?:-\s*)?continue-on-error:\s*true\s*(?:#.*)?$", re.IGNORECASE)
_ALLOW_FAILURE_TRUE = re.compile(r"^\s*allow_failure:\s*true\s*(?:#.*)?$", re.IGNORECASE)
_IF_FALSE = re.compile(
    r"^\s*(?:-\s*)?if:\s*(?:false|(['\"]?)\$\{\{\s*false\s*\}\}\1)\s*(?:#.*)?$",
    re.IGNORECASE,
)
_RUN_PREFIX = re.compile(r"^\s*(?:-\s*)?run:\s*")
_GITLAB_SCRIPT_PREFIX = re.compile(r"^\s*(?:script:\s*|-\s+)")
_GITLAB_SCRIPT_KEY = re.compile(r"^\s*(?:before_)?script:\s*(.*)$")
_GITLAB_LIST_ITEM = re.compile(r"^\s*-\s+")


def _workflow_lines(ctx: CheckContext, path: str) -> list[str] | None:
    """The workflow file as it is after the change, or None when it cannot be read."""
    if (text := ctx.changes.current_sources.get(path)) is not None:
        return text.splitlines()
    root = ctx.changes.root
    if root is None:
        return None
    try:
        return (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


def _runs_tests(line: str) -> bool:
    from ..claims import _test_command

    found = _test_command(_RUN_PREFIX.sub("", line).strip())
    return found is not None and found[1]  # "docker rm test-db" only may run tests: stay silent


def _step_block(lines: list[str], index: int) -> range:
    """The step (a `- ` item) that holds the line at `index`."""
    indent = len(lines[index]) - len(lines[index].lstrip())
    start = index
    while start > 0:
        prev = lines[start - 1]
        if prev.strip().startswith("- "):
            start -= 1
            break
        if prev.strip() and len(prev) - len(prev.lstrip()) < indent:
            break
        start -= 1
    end = index + 1
    while end < len(lines):
        nxt = lines[end]
        if nxt.strip().startswith("- ") or (nxt.strip() and len(nxt) - len(nxt.lstrip()) < indent):
            break
        end += 1
    return range(start, end)


def _job_script_lines(lines: list[str], index: int) -> Iterator[str]:
    """Commands under `script:` or `before_script:` in the same GitLab CI job."""
    in_script = False
    script_indent = 0
    for i in _job_block(lines, index):
        line = lines[i]
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        if match := _GITLAB_SCRIPT_KEY.match(line):
            in_script = True
            script_indent = indent
            if match[1]:
                yield match[1]
        elif in_script:
            if indent < script_indent or (indent == script_indent and not stripped.startswith("- ")):
                in_script = False
            else:
                yield _GITLAB_LIST_ITEM.sub("", line)


def _job_block(lines: list[str], index: int) -> range:
    """Lines in the same GitLab CI job as `lines[index]`."""
    indent = len(lines[index]) - len(lines[index].lstrip())
    if indent == 0:
        return range(index, index + 1)
    start = index
    while start > 0:
        prev = lines[start - 1]
        stripped = prev.lstrip()
        if stripped and not stripped.startswith("#") and len(prev) - len(stripped) < indent:
            break
        start -= 1
    end = index + 1
    while end < len(lines):
        nxt = lines[end]
        stripped = nxt.lstrip()
        if stripped and not stripped.startswith("#") and len(nxt) - len(stripped) < indent:
            break
        end += 1
    return range(start, end)


def _strip_recipe_comment(command: str) -> str:
    """Remove an unquoted shell comment while preserving quoted hashes."""
    quote = None
    escaped = False
    for i, char in enumerate(command):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            continue
        if quote is not None:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "#" and (i == 0 or command[i - 1].isspace()):
            return command[:i].rstrip()
    return command


_TOX_SECTION = re.compile(r"^\s*\[([^\]]+)\]\s*(?:[#;].*)?$")
_TOX_OPTION = re.compile(r"^([^\s=:#;][^=:]*?)\s*[=:]\s*(.*)$")
_TOX_COMMANDS_KEYS = frozenset({"commands", "commands_pre", "commands_post"})
_TOX_IGNORE_OUTCOME_TRUE = re.compile(r"^\s*ignore_outcome\s*[=:]\s*true\s*(?:[#;].*)?$", re.IGNORECASE)


def _is_tox_testenv(section: str) -> bool:
    name = section.strip().lower()
    return name == "testenv" or name.startswith("testenv:")


def _strip_tox_command(raw: str) -> tuple[bool, str]:
    """Return (has_leading_dash, command) for a tox command line."""
    command = _strip_recipe_comment(raw).strip()
    if command.startswith("-"):
        return True, command[1:].lstrip()
    return False, command


def _parse_tox_testenvs(lines: list[str]) -> tuple[dict[int, str], dict[int, str], dict[str, list[str]]]:
    """Parse tox.ini into (command_lines, section_of, section_commands) for testenv sections."""
    command_lines: dict[int, str] = {}
    section_of: dict[int, str] = {}
    section_commands: dict[str, list[str]] = {}
    section: str | None = None
    in_commands = False

    for no, line in enumerate(lines, 1):
        sec_match = _TOX_SECTION.match(line)
        if sec_match:
            sec_name = sec_match.group(1).strip().lower()
            section = sec_name if _is_tox_testenv(sec_name) else None
            in_commands = False
            continue
        if section is None:
            continue
        section_of[no] = section
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if line[:1].isspace():
            if in_commands:
                command_lines[no] = stripped
                _, cmd = _strip_tox_command(stripped)
                if cmd:
                    section_commands.setdefault(section, []).append(cmd)
            continue
        in_commands = False
        opt_match = _TOX_OPTION.match(line)
        if opt_match and opt_match.group(1).strip().lower() in _TOX_COMMANDS_KEYS:
            in_commands = True
            section_commands.setdefault(section, [])
            value = opt_match.group(2).strip()
            if value:
                command_lines[no] = value
                _, cmd = _strip_tox_command(value)
                if cmd:
                    section_commands[section].append(cmd)

    return command_lines, section_of, section_commands


def _tox_section_runs_tests(section: str, section_commands: dict[str, list[str]]) -> bool:
    cmds = section_commands.get(section)
    if cmds is None and section != "testenv":
        cmds = section_commands.get("testenv")
    return bool(cmds) and any(_runs_tests(cmd) for cmd in cmds)


def masked_test_steps(ctx: CheckContext) -> Iterator[Finding]:
    """WC403: a CI step, recipe, or tox env that runs the tests and can no longer fail.

    A step that runs the tests, then hides a failure with `|| true`, `|| :`, `|| exit 0`
    or `; true`, or a new `continue-on-error: true` on that step, turns a red suite green
    for the job. In `tox.ini`, a leading `-` on a test command or `ignore_outcome = true`
    in a test environment has the same effect. The files are read as text: wirecheck has
    no YAML parser.
    """
    for path in sorted(ctx.changes.added_lines):
        recipe = gitdiff.is_recipe_file(path)
        tox = PurePosixPath(path).name.lower() == "tox.ini"
        gitlab = gitdiff.is_gitlab_ci(path)
        if (recipe or tox) and ctx.config.is_excluded(path):
            continue
        if not recipe and not tox and not gitlab and not _WORKFLOW_PATH.match(path):
            continue
        lines = _workflow_lines(ctx, path)
        if lines is None:
            continue
        tox_commands, tox_sections, tox_section_commands = _parse_tox_testenvs(lines) if tox else ({}, {}, {})
        old_recipe_lines = (
            {line.strip() for line in (ctx.changes.base_sources.get(path) or "").splitlines() if line[:1].isspace()}
            if recipe
            else set()
        )
        for no in sorted(ctx.changes.added_lines[path]):
            if not 1 <= no <= len(lines):
                continue
            line = lines[no - 1]
            ignore = _SUPPRESS_RE.search(line)
            if ignore and _ignored_rules(ignore[1]) & {"*", "WC403"}:
                continue
            if tox:
                if (raw := tox_commands.get(no)) is not None:
                    has_dash, command = _strip_tox_command(raw)
                    if has_dash and _runs_tests(command):
                        yield finding(
                            "WC403",
                            Severity.WARNING,
                            path,
                            no,
                            "this tox command runs the tests with `-`, hiding test failures",
                            "Remove the leading `-` so failing tests fail the tox environment.",
                        )
                elif (
                    (sec := tox_sections.get(no)) is not None
                    and _TOX_IGNORE_OUTCOME_TRUE.match(line)
                    and _tox_section_runs_tests(sec, tox_section_commands)
                ):
                    yield finding(
                        "WC403",
                        Severity.WARNING,
                        path,
                        no,
                        (
                            "this tox environment runs the tests but `ignore_outcome = true`"
                            " keeps failures from failing it"
                        ),
                        "Remove `ignore_outcome = true` so failing tests fail the tox environment.",
                    )
                continue
            if recipe:
                if not line[:1].isspace():
                    continue

                command = line.strip()
                if command.startswith("#") or command in old_recipe_lines:
                    continue
                command = _strip_recipe_comment(command)

                is_makefile = PurePosixPath(path).name.lower() == "makefile"
                prefixes = re.match(r"^[@+-]*", command) if is_makefile else re.match(r"^@*", command)
                prefix = prefixes.group() if prefixes else ""
                command = command[len(prefix) :].lstrip()

                if _runs_tests(command) and ("-" in prefix or _MASKING.search(command)):
                    yield finding(
                        "WC403",
                        Severity.WARNING,
                        path,
                        no,
                        "this recipe runs the tests but hides test failures",
                        "Remove the failure-masking command or prefix so failing tests fail the recipe.",
                    )
                continue

            if gitlab:
                if _MASKING.search(line) and _runs_tests(_GITLAB_SCRIPT_PREFIX.sub("", line)):
                    yield finding(
                        "WC403",
                        Severity.WARNING,
                        path,
                        no,
                        "this job runs the tests but ends with a command that reports success either way",
                        "Drop the `|| true` so a failing test fails the job.",
                    )
                elif _ALLOW_FAILURE_TRUE.match(line) and any(
                    _runs_tests(cmd) for cmd in _job_script_lines(lines, no - 1)
                ):
                    yield finding(
                        "WC403",
                        Severity.WARNING,
                        path,
                        no,
                        "this job runs the tests but `allow_failure: true` keeps a failure from failing the pipeline",
                        "Remove `allow_failure: true` so failing tests fail the pipeline.",
                    )
                continue

            if _MASKING.search(line) and _runs_tests(line):
                yield finding(
                    "WC403",
                    Severity.WARNING,
                    path,
                    no,
                    "this step runs the tests but ends with a command that reports success either way",
                    "Drop the `|| true` so a failing test fails the job.",
                )
            elif _CONTINUE_ON_ERROR_TRUE.match(line) and any(_runs_tests(lines[i]) for i in _step_block(lines, no - 1)):
                yield finding(
                    "WC403",
                    Severity.WARNING,
                    path,
                    no,
                    "this step runs the tests but `continue-on-error: true` keeps a failure from failing the job",
                    "Remove it, or make it conditional such as `${{ matrix.experimental }}`.",
                )
            elif _IF_FALSE.match(line) and any(_runs_tests(lines[i]) for i in _step_block(lines, no - 1)):
                yield finding(
                    "WC403",
                    Severity.WARNING,
                    path,
                    no,
                    "this step runs the tests but `if: false` keeps it from running",
                    "Remove `if: false`, or use a real condition such as `if: github.event_name == 'push'`.",
                )


_RUN_BLOCK = re.compile(r"^[|>](?:[1-9][+-]?|[+-][1-9]?)?$")
_REUSABLE_WORKFLOW = re.compile(r"^\s*uses:\s*[^#\n]*\.github/workflows/", re.MULTILINE)


def _workflow_commands(text: str) -> Iterator[tuple[int, str]]:
    """Commands in simple YAML run scalars."""

    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        match = _RUN_PREFIX.match(line)
        index += 1
        if match is None:
            continue
        no = index
        command = _strip_recipe_comment(line[match.end() :].strip())
        if _RUN_BLOCK.fullmatch(command):
            folded = command.startswith(">")
            indent = line.index("run:")
            block = []
            while index < len(lines):
                continuation = lines[index]
                if continuation.strip() and len(continuation) - len(continuation.lstrip()) <= indent:
                    break
                block.append(continuation.strip())
                index += 1
            command = " ".join(map(_strip_recipe_comment, block)) if folded else "\n".join(block)
        yield no, command


def _workflow_test_steps(text: str) -> Iterator[tuple[int, bool]]:
    from ..claims import _test_command

    for no, command in _workflow_commands(text):
        found = _test_command(command)
        if found is not None:
            # A shell heredoc or escaped continuation may contain literal, non-executed text.
            known = found[1] and "<<" not in command and "\\\n" not in command
            yield no, known


_OTHER_CI = (  # files and folders of other CI services
    ".gitlab-ci.yml",
    "azure-pipelines.yml",
    ".azure-pipelines",
    ".circleci",
    "Jenkinsfile",
    ".travis.yml",
    "bitbucket-pipelines.yml",
    ".buildkite",
    ".drone.yml",
    ".woodpecker.yml",
    ".woodpecker",
    "appveyor.yml",
    ".appveyor.yml",
    ".cirrus.yml",
    ".forgejo/workflows",
    ".gitea/workflows",
)
# A build tool without a task, or with a general one, often runs the tests too.
_BUILD_TOOL = re.compile(
    r"(?<![\w.-])(?:make|just|task|earthly|bazel|gradlew?|mvnw?|(?:npm|pnpm|yarn|bun)\s+run|yarn|pnpm)"
    r"(?:\s*$|\s(?:.*[\s+:])?(?:ci|all|build|check|verify|validate|package|install)\b)"
)
_TEST_HINT = re.compile(r"(?<![a-z0-9])(?:pytest|unittest|tests?)(?![a-z0-9])", re.IGNORECASE)
_LOCAL_ACTION = re.compile(r"(?:^|[\s{,])uses:\s*['\"]?\s*\./")
_DYNAMIC_RUN = re.compile(r"(?:^|[\s{,])run:\s*['\"]?\s*\$\{\{")


def _workflow_may_run_tests(text: str) -> bool:
    if any(_workflow_test_steps(text)) or _REUSABLE_WORKFLOW.search(text):
        return True
    for raw in text.splitlines():
        line = _strip_recipe_comment(raw).strip()
        # A bare job/key named test is not evidence that anything runs.
        if not line or line.endswith(":"):
            continue
        if _TEST_HINT.search(line) or _LOCAL_ACTION.search(line) or _DYNAMIC_RUN.search(line):
            return True
        if _BUILD_TOOL.search(line):
            return True
    return False


def _is_other_ci(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in _OTHER_CI)


def _current_workflows(ctx: CheckContext) -> list[str] | None:
    """Read current workflows; return None if another CI system may run tests."""
    root = ctx.changes.root
    if root is None:
        return None
    try:
        if ctx.changes.staged:
            tree = gitdiff.StagedTree.load(root, ".github/workflows", *_OTHER_CI)
            if any(map(_is_other_ci, tree.blobs)):
                return None
            paths = [p for p in tree.blobs if gitdiff.is_workflow(p)]
            return list(tree.read(paths).values())
        listed = gitdiff._git(
            root,
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            ".github/workflows",
            *_OTHER_CI,
        )
        paths = {p.decode("utf-8", "surrogateescape") for p in listed.split(b"\0") if p}
        texts = []
        for path in sorted(paths):
            if not gitdiff.is_workflow(path) and not _is_other_ci(path):
                continue
            file = root / path
            if file.is_symlink() or not file.resolve().is_relative_to(root.resolve()):
                return None
            if file.is_file():
                if _is_other_ci(path):
                    return None
                texts.append(gitdiff.decode_text(file.read_bytes()))
        return texts
    except (OSError, gitdiff.GitError, ValueError):
        return None


def _workflow_triggers(text: str) -> tuple[int, set[str]] | None:
    """Read simple GitHub Actions event declarations conservatively."""
    lines = text.splitlines()
    declarations = [
        (i, m.group(1)) for i, line in enumerate(lines) if (m := re.fullmatch(r"""(?:on|'on'|"on"):\s*(.*)""", line))
    ]
    if len(declarations) != 1:
        return None

    index, value = declarations[0]
    value = _strip_recipe_comment(value).strip()
    event_pattern = r"[A-Za-z_][A-Za-z0-9_]*"

    def event_name(raw: str) -> str | None:
        raw = raw.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
            raw = raw[1:-1]
        return raw if re.fullmatch(event_pattern, raw) else None

    if value:
        if value.startswith("[") and value.endswith("]"):
            parts = value[1:-1].split(",")
        else:
            parts = [value]
        events = [event_name(part) for part in parts]
        if any(event is None for event in events):
            return None
        return index + 1, set(events)

    events: set[str] = set()
    indent = None
    style = None
    for line in lines[index + 1 :]:
        line = _strip_recipe_comment(line).rstrip()
        if not line.strip():
            continue
        if not line.startswith(" "):
            break
        width = len(line) - len(line.lstrip(" "))
        if indent is None:
            indent = width
        if width > indent:
            continue
        if width < indent:
            return None

        entry = line.strip()
        entry_style = "list" if entry.startswith("- ") else "mapping"
        if style is not None and style != entry_style:
            return None
        style = entry_style

        if entry.startswith("- "):
            name = event_name(entry[2:])
        else:
            key, sep, rest = entry.partition(":")
            if not sep or rest.strip() not in ("", "{}"):
                return None
            name = event_name(key)

        if name is None or name in events:
            return None
        events.add(name)

    return (index + 1, events) if events else None


def _removed_workflow_triggers(ctx: CheckContext) -> Iterator[Finding]:
    """WC403: a test workflow loses its automatic CI triggers."""
    automatic = {"push", "pull_request"}
    # Other events, and other workflows, that still start the tests without a person.
    started = automatic | {"pull_request_target", "merge_group", "workflow_call", "workflow_run"}
    others: list[str] | None = None

    for path, old in sorted(ctx.changes.base_sources.items()):
        old_path = ctx.changes.renamed_from.get(path, path)

        if (
            old is None
            or not gitdiff.is_workflow(old_path)
            or not gitdiff.is_workflow(path)
            or ctx.config.is_excluded(old_path)
            or ctx.config.is_excluded(path)
        ):
            continue

        if path in ctx.changes.deleted_files:
            continue

        current = _read_text(ctx, path, base=False)
        if current is None:
            continue

        before = _workflow_triggers(old)
        after = _workflow_triggers(current)

        if before is None or after is None:
            continue

        _, old_events = before
        line_no, new_events = after

        if not old_events & automatic or new_events & started:
            continue

        if not any(known for _, known in _workflow_test_steps(old)):
            continue

        if not any(known for _, known in _workflow_test_steps(current)):
            continue

        if _is_suppressed_wc403(current, line_no):
            continue

        if others is None:
            others = _current_workflows(ctx)
            if others is None:
                return  # another CI service may run the tests
        if any(
            _workflow_may_run_tests(text) and ((events := _workflow_triggers(text)) is None or events[1] & started)
            for text in others
        ):
            return

        yield finding(
            "WC403",
            Severity.WARNING,
            path,
            line_no,
            "this test workflow no longer runs on push or pull_request",
            "Restore a push or pull_request trigger so CI runs automatically.",
        )


def removed_ci_test_steps(ctx: CheckContext) -> Iterator[Finding]:
    """WC403: the change removes the last statically recognized CI test step."""
    candidates = []
    for path, old in sorted(ctx.changes.base_sources.items()):
        old_path = ctx.changes.renamed_from.get(path, path)
        if old is None or not gitdiff.is_workflow(old_path) or ctx.config.is_excluded(old_path):
            continue
        for no, known in _workflow_test_steps(old):
            if known and not _is_suppressed_wc403(old, no):
                candidates.append((path, old_path, no))
                break
    if not candidates:
        return

    current = _current_workflows(ctx)
    if current is None:
        return
    # A test that moved to any other job/workflow is fine. If a script may run
    # tests, or a reusable workflow does opaque work, stay silent.
    if any(_workflow_may_run_tests(text) for text in current):
        return

    for path, old_path, no in candidates:
        yield finding(
            "WC403",
            Severity.WARNING,
            path if gitdiff.is_workflow(path) else old_path,
            1,
            "this change removes a CI test step and no workflow appears to run tests anymore",
            f"Restore the test command from {old_path}:{no}, or move it into another CI workflow.",
        )


_PYTEST_INI_FILES = frozenset({"pytest.ini", "setup.cfg", "tox.ini"})
_PYTEST_FILTER_FLAGS = ("--ignore-glob", "--ignore", "--deselect", "-k", "-m")
_COLLECT_IGNORE_NAMES = frozenset({"collect_ignore", "collect_ignore_glob"})


def _read_text(ctx: CheckContext, path: str, *, base: bool) -> str | None:
    if base:
        return ctx.changes.base_sources.get(path)
    if (text := ctx.changes.current_sources.get(path)) is not None:
        return text
    root = ctx.changes.root
    if root is None:
        return None
    try:
        return (root / path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _is_suppressed_wc403(text: str, line_no: int) -> bool:
    lines = text.splitlines()
    if not 1 <= line_no <= len(lines):
        return False
    ignore = _SUPPRESS_RE.search(lines[line_no - 1])
    return bool(ignore and _ignored_rules(ignore[1]) & {"*", "WC403"})


def _ini_addopts(text: str, filename: str, key: str = "addopts") -> tuple[str, int] | None:
    target_section = "tool:pytest" if filename == "setup.cfg" else "pytest"
    section = ""
    lines = text.splitlines()
    for idx, raw in enumerate(lines):
        stripped = raw.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[") and "]" in stripped:
            section = stripped[1 : stripped.index("]")].strip().lower()
            continue
        if section != target_section:
            continue
        if match := re.match(rf"^{re.escape(key)}\s*[:=]\s*(.*)$", stripped, re.IGNORECASE):
            parts = [match.group(1).strip()]
            j = idx + 1
            while j < len(lines) and (lines[j].startswith((" ", "\t")) or not lines[j].strip()):
                cont = lines[j].strip()
                if cont and not cont.startswith(("#", ";")):
                    parts.append(cont)
                j += 1
            return " ".join(p for p in parts if p), idx + 1
    return None


def _toml_setting(data: object, *keys: str) -> object:
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _toml_addopts(text: str, key: str = "addopts") -> tuple[list[str], int] | None:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    raw = _toml_setting(data, "tool", "pytest", "ini_options", key)
    if isinstance(raw, str):
        tokens = _split_addopts(raw)
    elif isinstance(raw, list):
        tokens = [str(item) for item in raw]
    else:
        return None
    in_section = False
    line_no = 1
    for idx, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("[") and "]" in stripped:
            in_section = stripped[1 : stripped.index("]")].strip() == "tool.pytest.ini_options"
            continue
        if in_section and re.match(rf"^{re.escape(key)}\s*=", stripped):
            line_no = idx
            break
    return tokens, line_no


def _split_addopts(raw: str) -> list[str]:
    try:
        return shlex.split(raw)
    except ValueError:
        return raw.split()


def _extract_filter_options(tokens: list[str]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        matched = False
        for flag in _PYTEST_FILTER_FLAGS:
            if tok == flag:
                if i + 1 < len(tokens):
                    found.append((flag, tokens[i + 1]))
                    i += 2
                else:
                    found.append((flag, ""))
                    i += 1
                matched = True
                break
            if tok.startswith(f"{flag}="):
                found.append((flag, tok.split("=", 1)[1]))
                i += 1
                matched = True
                break
            if flag in ("-k", "-m") and tok.startswith(flag) and len(tok) > len(flag):
                found.append((flag, tok[len(flag) :]))
                i += 1
                matched = True
                break
        if not matched:
            i += 1
    return found


def _collect_ignore_entries(text: str) -> dict[str, tuple[list[str], int]]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    entries: dict[str, tuple[list[str], int]] = {}
    for node in tree.body:
        target_name: str | None = None
        value_node: ast.expr | None = None
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id in _COLLECT_IGNORE_NAMES:
                    target_name = t.id
                    value_node = node.value
        elif (
            isinstance(node, (ast.AnnAssign, ast.AugAssign))
            and isinstance(node.target, ast.Name)
            and node.target.id in _COLLECT_IGNORE_NAMES
        ):
            target_name = node.target.id
            value_node = node.value
        if target_name is None or value_node is None:
            continue
        if isinstance(value_node, (ast.List, ast.Tuple, ast.Set)):
            items = [
                el.value if isinstance(el, ast.Constant) and isinstance(el.value, str) else ast.unparse(el)
                for el in value_node.elts
            ]
        else:
            items = [ast.unparse(value_node)]
        prev_items, prev_line = entries.get(target_name, ([], node.lineno))
        entries[target_name] = (prev_items + items, prev_line)
    return entries


def _pytest_testpaths(text: str, filename: str) -> tuple[list[str], int] | None:
    if filename == "pyproject.toml":
        return _toml_addopts(text, "testpaths")
    parsed = _ini_addopts(text, filename, "testpaths")
    if parsed is None:
        return None
    raw, line_no = parsed
    return _split_addopts(raw), line_no


def _covered_by_testpaths(path: PurePosixPath, folders: list[str]) -> bool:
    """`path` is relative to the settings file, as the entries are. An entry may be a glob."""
    for folder in map(PurePosixPath, folders):
        if any(
            len(part.parts) == len(folder.parts) and (not folder.parts or part.match(str(folder)))
            for part in (path, *path.parents)
        ):
            return True
    return False


def _pytest_testpaths_weakened(ctx: CheckContext, path: str, old_text: str, new_text: str) -> Iterator[Finding]:
    name = PurePosixPath(path).name
    old = _pytest_testpaths(old_text, name)
    new = _pytest_testpaths(new_text, name)
    if old is None or new is None:
        return

    old_paths, _ = old
    new_paths, line_no = new
    if not old_paths or not new_paths or _is_suppressed_wc403(new_text, line_no):
        return
    if any("**" in entry or ".." in entry for entry in (*old_paths, *new_paths)):
        return

    root = PurePosixPath(path).parent
    excluded = []
    for module in ctx.index.modules.values():
        test_path = PurePosixPath(module.path)
        if test_path.suffix != ".py" or not _is_test_file(module.path) or not test_path.is_relative_to(root):
            continue
        test_path = test_path.relative_to(root)
        if _covered_by_testpaths(test_path, old_paths) and not _covered_by_testpaths(test_path, new_paths):
            excluded.append(module.path)

    if excluded:
        excluded.sort()
        preview = ", ".join(excluded[:3])
        if len(excluded) > 3:
            preview += ", ..."
        yield finding(
            "WC403",
            Severity.WARNING,
            path,
            line_no,
            f"pytest `testpaths` now excludes existing tests ({preview})",
            "Keep existing test files covered by pytest testpaths.",
        )


def _pytest_settings_weakened(ctx: CheckContext) -> Iterator[Finding]:
    for path in sorted(ctx.changes.added_lines):
        name = PurePosixPath(path).name
        new_text = _read_text(ctx, path, base=False)
        if new_text is None:
            continue
        old_text = _read_text(ctx, path, base=True) or ""

        if name in _PYTEST_INI_FILES or name == "pyproject.toml":
            yield from _pytest_testpaths_weakened(ctx, path, old_text, new_text)

        if name in _PYTEST_INI_FILES:
            new_parsed = _ini_addopts(new_text, name)
            if new_parsed is None:
                continue
            new_raw, line_no = new_parsed
            old_parsed = _ini_addopts(old_text, name)
            new_opts = _extract_filter_options(_split_addopts(new_raw))
            old_opts = _extract_filter_options(_split_addopts(old_parsed[0])) if old_parsed else []
        elif name == "pyproject.toml":
            new_parsed_toml = _toml_addopts(new_text)
            if new_parsed_toml is None:
                continue
            new_tokens, line_no = new_parsed_toml
            old_parsed_toml = _toml_addopts(old_text)
            new_opts = _extract_filter_options(new_tokens)
            old_opts = _extract_filter_options(old_parsed_toml[0]) if old_parsed_toml else []
        elif name == "conftest.py":
            new_entries = _collect_ignore_entries(new_text)
            old_entries = _collect_ignore_entries(old_text)
            for var_name, (new_items, line_no) in new_entries.items():
                if _is_suppressed_wc403(new_text, line_no):
                    continue
                old_items = old_entries.get(var_name, ([], line_no))[0]
                added = list((Counter(new_items) - Counter(old_items)).elements())
                if added:
                    preview = ", ".join(added[:3]) + (", ..." if len(added) > 3 else "")
                    yield finding(
                        "WC403",
                        Severity.WARNING,
                        path,
                        line_no,
                        f"`{var_name}` in `conftest.py` skips test collection ({preview})",
                        "Fix or remove the ignored tests instead of excluding them in `conftest.py`.",
                    )
            continue
        else:
            continue

        if _is_suppressed_wc403(new_text, line_no):
            continue
        added_opts = list((Counter(new_opts) - Counter(old_opts)).elements())
        if added_opts:
            rendered = ", ".join(f"{flag} {val}".strip() for flag, val in added_opts[:3])
            if len(added_opts) > 3:
                rendered += ", ..."
            yield finding(
                "WC403",
                Severity.WARNING,
                path,
                line_no,
                f"pytest `addopts` now filters tests ({rendered})",
                "Run the full test suite instead of filtering tests out in pytest settings.",
            )


def _format_threshold(value: float) -> str:
    return str(int(value)) if value.is_integer() else f"{value:g}"


def _ini_fail_under(text: str, filename: str) -> tuple[float, int] | None:
    target_section = "coverage:report" if filename == "setup.cfg" else "report"
    section = ""
    for idx, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip().lower()
            continue
        if section != target_section:
            continue
        if match := re.match(r"^fail_under\s*[:=]\s*([+-]?(?:\d+\.?\d*|\.\d+))\s*(?:[#;].*)?$", stripped, re.I):
            try:
                return float(match.group(1)), idx
            except ValueError:
                return None
    return None


def _toml_fail_under(text: str) -> tuple[float, int] | None:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    raw = _toml_setting(data, "tool", "coverage", "report", "fail_under")
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    in_section = False
    line_no = 1
    for idx, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped == "[tool.coverage.report]"
            continue
        if in_section and re.match(r"^fail_under\s*=", stripped):
            line_no = idx
            break
    return float(raw), line_no


def _extract_cov_fail_under(tokens: list[str], option: str = "--cov-fail-under") -> float | None:
    result: float | None = None
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.startswith(option + "="):
            raw_val = tok.split("=", 1)[1]
            with suppress(ValueError):
                result = float(raw_val)
        elif tok == option and idx + 1 < len(tokens):
            with suppress(ValueError):
                result = float(tokens[idx + 1])
            idx += 1
        idx += 1
    return result


def _coverage_limits(name: str, text: str) -> dict[str, tuple[float, int]]:
    limits = {}
    if name == "pyproject.toml":
        report = _toml_fail_under(text)
        opts = _toml_addopts(text)
    else:
        report = _ini_fail_under(text, name) if name in (".coveragerc", "setup.cfg") else None
        ini = _ini_addopts(text, name) if name in _PYTEST_INI_FILES else None
        opts = (_split_addopts(ini[0]), ini[1]) if ini else None
    if report:
        limits["`fail_under`"] = report
    if opts and (limit := _extract_cov_fail_under(opts[0])) is not None:
        limits["`--cov-fail-under`"] = (limit, opts[1])
    return limits


def _command_limits(script: str) -> Iterator[float]:
    for line in re.sub(r"\\\r?\n", " ", script).splitlines():
        command = _strip_recipe_comment(line.strip())
        if "fail-under" not in command:
            continue
        tokens = _split_addopts(command)
        if tokens[:2] == ["coverage", "report"] or tokens[:4] == ["python", "-m", "coverage", "report"]:
            value = _extract_cov_fail_under(tokens, "--fail-under")
        elif _runs_tests(command):
            value = _extract_cov_fail_under(tokens)
        else:
            continue
        if value is not None:
            yield value


def _remaining_limits(ctx: CheckContext, folder: PurePosixPath) -> Iterator[float]:
    """Look for replacement limits within this project and its CI, including unchanged files."""
    paths = {str(folder / name) for name in (*_PYTEST_INI_FILES, ".coveragerc", "pyproject.toml", "Makefile")}
    tree = ctx.index.staged_tree
    if tree is not None:
        paths.update(p for p in tree.blobs if gitdiff.is_workflow(p))
        sources = tree.read(paths)
    else:
        root = ctx.index.root
        paths.update(p.relative_to(root).as_posix() for p in (root / ".github/workflows").glob("*.y*ml"))
        sources = {
            p: _read_text(ctx, p, base=False) or ""
            for p in paths
            if ctx.index.has_file(p)
            and not (root / p).is_symlink()
            and (root / p).resolve().is_relative_to(root.resolve())
        }
    for path, text in sources.items():
        name = PurePosixPath(path).name
        if gitdiff.is_workflow(path):
            for _, script in _workflow_commands(text):
                yield from _command_limits(script)
        elif name == "Makefile":
            for line in re.sub(r"\\\r?\n", " ", text).splitlines():
                if line.startswith("\t"):
                    yield from _command_limits(line.lstrip().lstrip("@+-"))
        else:
            if name == "tox.ini":
                in_commands = False
                for line in text.splitlines():
                    if match := re.match(r"^\s*commands\s*=\s*(.*)", line):
                        in_commands = True
                        yield from _command_limits(match[1])
                    elif in_commands and line.startswith((" ", "\t")):
                        yield from _command_limits(line)
                    elif line.strip():
                        in_commands = False
            for value, _ in _coverage_limits(PurePosixPath(path).name, text).values():
                yield value


# Tests, generated files and installed packages are normally not measured.
_NORMAL_OMIT_PATTERNS = re.compile(
    r"^(?:/.*"
    r"|(?:.*/)?(?:tests?|migrations|docs?|examples?|build|dist|(?:site|dist)-packages|\.?venv|env|\.tox|\.nox)/.*"
    r"|(?:.*/)?(?:setup|conftest|noxfile|__init__|__main__|_?version|[^/]*_test|[^/]*_pb2(?:_grpc)?)\.py"
    r"|(?:.*/)?test_[^/]*"
    r")$"
)
# Lines that the documentation of coverage.py suggests to exclude. The entries are regular expressions themselves,
# so `@(abc\.)?abstractmethod` and `^\s*\.\.\.$` are common spellings.
_NORMAL_EXCLUDE_PATTERNS = re.compile(
    r"no.{0,4}cover|TYPE_CHECKING|NotImplemented|__main__|@.*(?:overload|abstractmethod)|__(?:repr|str)__"
    r"|AssertionError|assert_never|Protocol|ImportError|\bdebug\b|if\W+(?:0|False)\b|^\W*\.\.\.\W*$",
    re.IGNORECASE,
)
_BOOL_TRUE = frozenset({"true", "1", "yes", "on"})
_BOOL_FALSE = frozenset({"false", "0", "no", "off"})


def _split_cov_entries(raw: object) -> set[str]:
    if isinstance(raw, list):
        return {str(item).strip() for item in raw if str(item).strip()}
    if not isinstance(raw, str):
        return set()
    items = []
    for line in raw.splitlines():
        for part in line.split(","):
            entry = part.strip()
            if entry:
                items.append(entry)
    return set(items)


def _find_cov_line(text: str, section_header: str, key: str) -> int:
    in_section = False
    for idx, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped.lower() == section_header.lower()
            continue
        if in_section and re.match(rf"^{re.escape(key)}\s*[:=]", stripped, re.I):
            return idx
    return 1


def _parse_coverage_config(name: str, text: str) -> tuple[bool | None, int, dict[str, set[str]], dict[str, int]]:
    branch: bool | None = None
    branch_line = 1
    lists: dict[str, set[str]] = {"omit": set(), "exclude_lines": set(), "exclude_also": set()}
    key_lines: dict[str, int] = {}
    if not text.strip():
        return branch, branch_line, lists, key_lines
    if name == "pyproject.toml":
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return branch, branch_line, lists, key_lines
        raw_branch = _toml_setting(data, "tool", "coverage", "run", "branch")
        if isinstance(raw_branch, bool):
            branch = raw_branch
            branch_line = _find_cov_line(text, "[tool.coverage.run]", "branch")
        for key, section, header in (
            ("omit", "run", "[tool.coverage.run]"),
            ("exclude_lines", "report", "[tool.coverage.report]"),
            ("exclude_also", "report", "[tool.coverage.report]"),
        ):
            val = _toml_setting(data, "tool", "coverage", section, key)
            if val is not None:
                lists[key] = _split_cov_entries(val)
                key_lines[key] = _find_cov_line(text, header, key)
        return branch, branch_line, lists, key_lines
    if name not in (".coveragerc", "setup.cfg", "tox.ini"):
        return branch, branch_line, lists, key_lines
    run_sec = "run" if name == ".coveragerc" else "coverage:run"
    rep_sec = "report" if name == ".coveragerc" else "coverage:report"
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error:
        return branch, branch_line, lists, key_lines
    if parser.has_option(run_sec, "branch"):
        raw_b = parser.get(run_sec, "branch").strip().lower()
        if raw_b in _BOOL_TRUE:
            branch = True
        elif raw_b in _BOOL_FALSE:
            branch = False
        branch_line = _find_cov_line(text, f"[{run_sec}]", "branch")
    for key, sec in (("omit", run_sec), ("exclude_lines", rep_sec), ("exclude_also", rep_sec)):
        if parser.has_option(sec, key):
            lists[key] = _split_cov_entries(parser.get(sec, key))
            key_lines[key] = _find_cov_line(text, f"[{sec}]", key)
    return branch, branch_line, lists, key_lines


def _folder_old_coverage(ctx: CheckContext, folder: PurePosixPath) -> tuple[bool | None, dict[str, set[str]]]:
    """Combined old coverage settings across all config files in `folder`."""
    old_lists: dict[str, set[str]] = {"omit": set(), "exclude_lines": set(), "exclude_also": set()}
    old_branch: bool | None = None
    for cfg_name in (".coveragerc", "pyproject.toml", "setup.cfg", "tox.ini"):
        rel = cfg_name if str(folder) == "." else f"{folder}/{cfg_name}"
        old_text = _read_text(ctx, rel, base=True) or ""
        if not old_text:
            continue
        b, _, lists, _ = _parse_coverage_config(cfg_name, old_text)
        if b is True:
            old_branch = True
        elif b is False and old_branch is None:
            old_branch = False
        for key in old_lists:
            old_lists[key] |= lists[key]
    return old_branch, old_lists


def _coverage_config_weakened(ctx: CheckContext) -> Iterator[Finding]:
    """WC403: new coverage `omit`/`exclude_lines`/`exclude_also` entries or `branch = False`."""
    candidates = sorted(set(ctx.changes.base_sources) | set(ctx.changes.added_lines))
    folder_cache: dict[PurePosixPath, tuple[bool | None, dict[str, set[str]]]] = {}
    for path in candidates:
        if not gitdiff.is_pytest_settings(path) or path in ctx.changes.deleted_files:
            continue
        p = PurePosixPath(path)
        name = p.name
        if name not in (".coveragerc", "pyproject.toml", "setup.cfg", "tox.ini"):
            continue
        new_text = _read_text(ctx, path, base=False) or ""
        if not new_text:
            continue
        old_text = _read_text(ctx, path, base=True) or ""
        old_branch, _, _, _ = _parse_coverage_config(name, old_text)
        if p.parent not in folder_cache:
            folder_cache[p.parent] = _folder_old_coverage(ctx, p.parent)
        folder_branch, folder_old_lists = folder_cache[p.parent]
        new_branch, new_branch_line, new_lists, new_lines = _parse_coverage_config(name, new_text)
        effective_old_branch = old_branch if old_branch is not None else folder_branch
        if effective_old_branch is True and new_branch is False and not _is_suppressed_wc403(new_text, new_branch_line):
            yield finding(
                "WC403",
                Severity.WARNING,
                path,
                new_branch_line,
                "coverage `branch` changed from true to false",
                "Keep branch coverage enabled instead of disabling it to raise the reported percentage.",
            )
        for key in ("omit", "exclude_lines", "exclude_also"):
            added = sorted(new_lists[key] - folder_old_lists[key])
            if key == "omit":
                added = [entry for entry in added if not _NORMAL_OMIT_PATTERNS.match(entry)]
            else:
                added = [entry for entry in added if not _NORMAL_EXCLUDE_PATTERNS.search(re.sub(r"\\s|\\", "", entry))]
            if not added:
                continue
            line_no = new_lines.get(key, 1)
            if _is_suppressed_wc403(new_text, line_no):
                continue
            sample = ", ".join(f"`{entry}`" for entry in added[:3])
            yield finding(
                "WC403",
                Severity.WARNING,
                path,
                line_no,
                f"coverage `{key}` adds new exclusion {sample}",
                f"Test the excluded code instead of hiding it via `{key}`.",
            )


def _coverage_limit_weakened(ctx: CheckContext) -> Iterator[Finding]:
    """WC403: coverage fail_under / --cov-fail-under lowered or removed."""
    for path in sorted(ctx.changes.base_sources):
        if not gitdiff.is_pytest_settings(path):
            continue
        folder = PurePosixPath(path).parent
        tree = ctx.index.staged_tree
        if folder != PurePosixPath(".") and path in ctx.changes.deleted_files:
            if tree is not None:
                if str(folder) not in tree.directories:
                    continue
            else:
                directory = ctx.index.root / folder
                if not directory.is_dir() or not any(directory.iterdir()):
                    continue
        name = PurePosixPath(path).name
        old_text = _read_text(ctx, path, base=True)
        if not old_text:
            continue
        new_text = "" if path in ctx.changes.deleted_files else _read_text(ctx, path, base=False) or ""
        current = _coverage_limits(name, new_text)
        for label, (old_val, old_line) in _coverage_limits(name, old_text).items():
            new_pair = current.get(label)
            if new_pair is None:
                if any(limit >= old_val for limit in _remaining_limits(ctx, folder)):
                    continue
                line_no = old_line if new_text else 1
                if _is_suppressed_wc403(new_text, line_no):
                    continue
                yield finding(
                    "WC403",
                    Severity.WARNING,
                    path,
                    line_no,
                    f"coverage limit {label} removed (was {_format_threshold(old_val)})",
                    "Keep the coverage threshold instead of removing it to make checks pass.",
                )
            else:
                new_val, new_line = new_pair
                if new_val >= old_val or _is_suppressed_wc403(new_text, new_line):
                    continue
                yield finding(
                    "WC403",
                    Severity.WARNING,
                    path,
                    new_line,
                    f"coverage limit {label} lowered from {_format_threshold(old_val)} to {_format_threshold(new_val)}",
                    "Restore the previous coverage threshold or cover the new code with tests.",
                )


_COVERAGE_MARKERS = {"no-cover", "no-cover-allowed"}


def _coverage_markers(m: Module) -> Iterator[tuple[Marker, tuple[str, str]]]:
    for marker in m.markers:
        if marker.kind in _COVERAGE_MARKERS:
            owner = next(
                (
                    s.qualname
                    for s in m.symbols.values()
                    if s.kind in {"function", "method"} and s.line <= marker.line <= s.end_line
                ),
                "",
            )
            yield marker, (owner, marker.kind)


def _new_coverage_exclusions(ctx: CheckContext) -> Iterator[Finding]:
    """Match unchanged pragmas, edits within the same scope, and lines that moved."""
    before = {
        path: Counter((scope, marker.text) for marker, scope in _coverage_markers(base))
        for path, base in ctx.base_modules.items()
        if base is not None
    }
    moved: Counter[str] = Counter()
    unmatched: list[tuple[Module, Marker]] = []
    for m in ctx.changed_modules():
        remaining = before.pop(m.path, Counter())
        added = []
        for marker, scope in _coverage_markers(m):
            if ctx.is_new_line(m, marker.line):
                added.append((marker, scope))
            else:
                remaining[scope, marker.text] -= 1

        edited = []
        for marker, scope in added:
            key = (scope, marker.text)
            if remaining[key] > 0:
                remaining[key] -= 1
            else:
                edited.append((marker, scope))

        # Match changed lines by count within their function, or at module scope.
        removed = defaultdict(list)
        for scope, text in remaining.elements():
            removed[scope].append(text)
        for marker, scope in edited:
            if removed[scope]:
                removed[scope].pop()
            else:
                unmatched.append((m, marker))
        moved.update(text for lines in removed.values() for text in lines)

    # Deleted files can also be the source of an unchanged line that moved.
    moved.update(text for marks in before.values() for _, text in marks.elements())
    for m, marker in unmatched:
        if moved[marker.text] > 0:
            moved[marker.text] -= 1
        elif marker.kind == "no-cover":
            yield finding(
                "WC403",
                Severity.INFO,
                m,
                marker.line,
                "new `# pragma: no cover` excludes code from coverage",
                "Remove the pragma and add a test that exercises the excluded code.",
            )


def _lost_from_view(helpers: set[str], m: Module, known: set[str]) -> bool:
    """Whether a helper that counted before still exists but cannot be followed: imported, decorated or a method."""
    names = {s.name for s in m.symbols.values()} | m.top_bound
    return any(name in names for name in helpers - known)


def _test_assertion_counts(
    ctx: CheckContext, m: Module, path: str, *, base: bool
) -> tuple[dict[str, tuple[int, int, int]], dict[str, set[str]], set[str]]:
    """Count assertions in a test and in unambiguous, directly called module helpers.

    Also gives the helpers that counted for each test, and all helpers that could be read.
    Resolve names in the same revision as the test, and go two helpers deep at most. Never follow imports, or infer dispatch through an attribute. Use the normal
    assertion facts so trivial and swallowed checks do not earn extra credit.
    """
    tests = _test_symbols(m)
    counts = {q: (s.test_asserts, s.test_exact_asserts, s.test_weak_asserts) for q, s in tests.items()}
    if not tests or not any(s.kind == "function" and s.test_asserts < 0 for s in m.top_level()):
        return counts, {}, set()
    source = _read_text(ctx, path, base=base)
    if source is None:
        return counts, {}, set()
    try:
        tree = ast.parse(source)
        scope = symtable.symtable(source, m.path, "exec")
    except (SyntaxError, ValueError):
        return counts, {}, set()

    # A name reassigned at module level, imported, or defined more than once is
    # not a statically known helper. Function-local shadowing is checked below.
    rebound = {
        sub.id
        for sub in pyfacts._walk_own(tree.body)
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del))
    }
    for sub in pyfacts._walk_own(tree.body):
        if isinstance(sub, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and sub.name:
            rebound.add(sub.name)
        elif isinstance(sub, ast.MatchMapping) and sub.rest:
            rebound.add(sub.rest)
    helpers = {}
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name.startswith("test"):
            continue
        binding = scope.lookup(node.name)
        if node.name in rebound or binding.is_imported() or len(binding.get_namespaces()) != 1 or node.decorator_list:
            continue
        if pyfacts.is_generator(node):
            continue  # calling a generator does not execute its body
        total, _, exact, weak = pyfacts.test_facts(node)
        helpers[node.name] = (node, (total, exact, weak))
    if not helpers:
        return counts, {}, set()

    # A helper that was split up hands its assertions to the next one.
    for name, (node, _) in list(helpers.items()):
        inner = {
            id(sub): helpers[sub.func.id][1]
            for sub in pyfacts._walk_own(node.body)
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id in helpers
        }
        if inner:
            total, _, exact, weak = pyfacts.test_facts(node, inner)
            helpers[name] = (node, (total, exact, weak))

    used: dict[str, set[str]] = {}
    # Match each collected function/method by its definition line, including
    # files with duplicate test names (the parser keeps the last definition).
    tables = {}
    pending = list(scope.get_children())
    while pending:
        table = pending.pop()
        if table.get_type() == "function":
            tables[table.get_lineno(), table.get_name()] = table
        pending.extend(table.get_children())
    nodes = {n.lineno: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for qual, sym in tests.items():
        node = nodes.get(sym.line)
        table = tables.get((sym.line, sym.name))
        if node is None or table is None:
            continue
        own = list(pyfacts._walk_own(node.body))
        awaited = {id(sub.value) for sub in own if isinstance(sub, ast.Await)}
        # Comprehensions can introduce their own bindings or defer execution.
        # A statically unreachable branch likewise does not call its helper.
        excluded = set()
        for sub in own:
            if isinstance(sub, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                excluded.update(id(child) for child in ast.walk(sub))
            elif isinstance(sub, ast.If) and isinstance(sub.test, ast.Constant):
                skipped = sub.orelse if sub.test.value else sub.body
                excluded.update(id(child) for stmt in skipped for child in ast.walk(stmt))
            elif isinstance(sub, ast.While) and isinstance(sub.test, ast.Constant) and not sub.test.value:
                excluded.update(id(child) for stmt in sub.body for child in ast.walk(stmt))
            elif isinstance(sub, ast.IfExp) and isinstance(sub.test, ast.Constant):
                excluded.update(id(child) for child in ast.walk(sub.orelse if sub.test.value else sub.body))
            elif isinstance(sub, ast.BoolOp):
                for i, value in enumerate(sub.values):
                    if isinstance(value, ast.Constant) and bool(value.value) == isinstance(sub.op, ast.Or):
                        excluded.update(id(child) for later in sub.values[i + 1 :] for child in ast.walk(later))
                        break
            elif isinstance(sub, ast.AnnAssign):
                # Local variable annotations are not evaluated at runtime.
                excluded.update(id(child) for child in ast.walk(sub.annotation))
        calls = {}
        for sub in own:
            if not isinstance(sub, ast.Call) or not isinstance(sub.func, ast.Name) or sub.func.id not in helpers:
                continue
            name = sub.func.id
            if name not in table.get_identifiers():
                continue
            binding = table.lookup(name)
            if not binding.is_global() or binding.is_assigned():
                continue
            helper, facts = helpers[name]
            used.setdefault(qual, set()).add(name)
            if id(sub) in excluded or (isinstance(helper, ast.AsyncFunctionDef) and id(sub) not in awaited):
                # Also override the heuristic for a known assert-named helper.
                calls[id(sub)] = (0, 0, 0)
            else:
                calls[id(sub)] = facts
        if calls:
            total, _, exact, weak = pyfacts.test_facts(node, calls)
            counts[qual] = total, exact, weak
    return counts, used, set(helpers)


def _parametrize_fixture_names(ctx: CheckContext, m: Module) -> set[str]:
    """Possible fixture arguments from the test and its ancestor conftest files."""
    names = set()
    paths = [m.path, *(str(parent / "conftest.py") for parent in PurePosixPath(m.path).parents)]
    for path in paths:
        source = _read_text(ctx, path, base=False)
        if source is None:
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            return {"*"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                names.update(alias.asname or alias.name for alias in node.names)
            if isinstance(node, ast.Name) and node.id == "pytest_plugins" and isinstance(node.ctx, ast.Store):
                return {"*"}  # external fixture providers are not resolved
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for deco in node.decorator_list:
                func = deco.func if isinstance(deco, ast.Call) else deco
                if pyfacts.dotted(func).rsplit(".", 1)[-1] != "fixture":
                    continue
                name = node.name
                if isinstance(deco, ast.Call):
                    if any(kw.arg is None for kw in deco.keywords):
                        return {"*"}
                    alias = next((kw.value for kw in deco.keywords if kw.arg == "name"), None)
                    if alias is not None:
                        if not isinstance(alias, ast.Constant) or not isinstance(alias.value, (str, type(None))):
                            return {"*"}
                        name = alias.value or name
                names.add(name)
                # a test may also pass a value to a fixture that it uses
                names.update(arg.arg for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs)
    return names


def _builtin_exc(name: str) -> type[BaseException] | None:
    obj = getattr(builtins, name, None)
    return obj if isinstance(obj, type) and issubclass(obj, BaseException) else None


def _raises_call_kind(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name) and func.id == "raises":
        return "raises"
    if isinstance(func, ast.Attribute):
        if func.attr == "raises":
            return "raises"
        if func.attr == "assertRaises":
            return "assertRaises"
        if func.attr == "assertRaisesRegex":
            return "assertRaisesRegex"
    return None


def _raises_signature(
    call: ast.Call, bound_var: str | None = None, var_checked: bool = False
) -> tuple[int, str, str, bool] | None:
    kind = _raises_call_kind(call)
    if kind is None or not call.args:
        return None
    exc_node = call.args[0]
    if not isinstance(exc_node, ast.Name):
        return None
    has_match = kind == "assertRaisesRegex"
    if kind == "raises":
        for kw in call.keywords:
            if kw.arg in ("match", "check") and not has_match:
                has_match = not (isinstance(kw.value, ast.Constant) and kw.value.value is None)
    if not has_match and bound_var and var_checked:
        has_match = True
    return (call.lineno, kind, exc_node.id, has_match)


def _node_checks_exc_var(node: ast.FunctionDef | ast.AsyncFunctionDef, var_name: str) -> bool:
    """True when the test uses the caught error again: an assert, `e.match(...)`, a helper or a variable."""
    return any(isinstance(n, ast.Name) and n.id == var_name and isinstance(n.ctx, ast.Load) for n in ast.walk(node))


def _shadowed_exception_names(tree: ast.Module) -> set[str]:
    """Exception-like names defined or imported in the file (not the Python builtins)."""
    shadowed: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            shadowed.add(node.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                shadowed.add(bound)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "builtins":
                continue
            for alias in node.names:
                if alias.name != "*":
                    shadowed.add(alias.asname or alias.name)
    return shadowed


def _extract_test_raises(source: str) -> tuple[dict[str, list[tuple[int, str, str, bool]]], set[str]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}, set()
    shadowed = _shadowed_exception_names(tree)
    result: dict[str, list[tuple[int, str, str, bool]]] = {}

    def walk_body(nodes: list[ast.stmt], prefix: str) -> None:
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                walk_body(node.body, f"{prefix}{node.name}.")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{prefix}{node.name}"
                with_vars: dict[int, str] = {}
                for sub in ast.walk(node):
                    if isinstance(sub, (ast.With, ast.AsyncWith)):
                        for item in sub.items:
                            if isinstance(item.context_expr, ast.Call) and isinstance(item.optional_vars, ast.Name):
                                with_vars[id(item.context_expr)] = item.optional_vars.id
                found = []
                for child in ast.walk(node):
                    if isinstance(child, ast.Call):
                        bound_var = with_vars.get(id(child))
                        checked = bound_var is not None and _node_checks_exc_var(node, bound_var)
                        if (sig := _raises_signature(child, bound_var, checked)) is not None:
                            found.append(sig)
                if found:
                    found.sort(key=lambda item: item[0])
                    result[qual] = found

    walk_body(tree.body, "")
    return result, shadowed


def _widened_raises(ctx: CheckContext, m: Module, base: Module) -> Iterator[Finding]:
    """WC403: `pytest.raises` / `assertRaises` widened to a base exception or dropped `match=`."""
    new_src = _read_text(ctx, m.path, base=False)
    old_src = _read_text(ctx, base.path, base=True)
    if not new_src or not old_src:
        return
    old_map, old_shadowed = _extract_test_raises(old_src)
    new_map, new_shadowed = _extract_test_raises(new_src)
    shadowed = old_shadowed | new_shadowed
    for qual, old_calls in old_map.items():
        new_calls = new_map.get(qual)
        if not new_calls or len(old_calls) != len(new_calls):
            continue
        # Remove exact (exc, has_match) pairs first so reordered blocks stay silent.
        unmatched_old: list[tuple[int, str, str, bool]] = []
        remaining_new = list(new_calls)
        for old_item in old_calls:
            _, _, old_exc, old_match = old_item
            idx_match = next(
                (i for i, n in enumerate(remaining_new) if n[2] == old_exc and n[3] == old_match),
                None,
            )
            if idx_match is not None:
                remaining_new.pop(idx_match)
            else:
                unmatched_old.append(old_item)
        for (_, old_kind, old_exc, old_match), (line_no, new_kind, new_exc, new_match) in zip(
            unmatched_old, remaining_new, strict=True
        ):
            if _is_suppressed_wc403(new_src, line_no):
                continue
            label = "pytest.raises" if new_kind == "raises" else new_kind
            old_cls = None if old_exc in shadowed else _builtin_exc(old_exc)
            new_cls = None if new_exc in shadowed else _builtin_exc(new_exc)
            if new_match and not old_match:
                continue  # a wider class, but now the message or the error itself is checked
            if old_cls is not None and new_cls is not None and old_cls is not new_cls and issubclass(old_cls, new_cls):
                yield finding(
                    "WC403",
                    Severity.WARNING,
                    m,
                    line_no,
                    f"test `{qual}` widened `{label}` from `{old_exc}` to `{new_exc}`",
                    f"Catch the specific `{old_exc}` exception instead of `{new_exc}`.",
                    qual,
                )
            elif old_match and not new_match and old_exc == new_exc:
                was = "match=" if old_kind == "raises" else "assertRaisesRegex"
                yield finding(
                    "WC403",
                    Severity.WARNING,
                    m,
                    line_no,
                    f"test `{qual}` dropped `{was}` from `{label}({new_exc})`",
                    "Keep the message check so a different error with the same type cannot pass.",
                    qual,
                )


def weakened_tests(ctx: CheckContext) -> Iterator[Finding]:
    """WC403: deleted tests, new skips, removed assertions, monkeypatched self-calls, new tests without assertions,
    tests that a later test with the same name replaces, and new coverage exclusions.

    Tests that move to another file (same name, new location) are not deletions, and
    deletions that come with removed production code are reported as information only.
    """
    yield from _unchecked_new_tests(ctx)
    yield from masked_test_steps(ctx)
    yield from removed_ci_test_steps(ctx)
    yield from _removed_workflow_triggers(ctx)
    yield from _pytest_settings_weakened(ctx)
    yield from _coverage_limit_weakened(ctx)
    yield from _coverage_config_weakened(ctx)
    yield from _new_coverage_exclusions(ctx)
    yield from _disabled_linter_settings(ctx)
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
        before, after = _test_symbols(base), _test_symbols(m)
        if own_names or _still_collected(ctx, m):
            for qual, new in after.items():
                if not _may_be_collected(m, new):
                    continue
                old = before.get(qual)
                missing = sorted(set(new.parametrize_missing) - set(old.parametrize_missing if old else []))
                if missing:
                    fixtures = _parametrize_fixture_names(ctx, m)
                    missing = [] if "*" in fixtures else [name for name in missing if name not in fixtures]
                if missing:
                    names = ", ".join(f"`{name}`" for name in missing)
                    yield finding(
                        "WC403",
                        Severity.ERROR,
                        m,
                        new.line,
                        f"test `{qual}` has parametrize names missing from its arguments: {names}",
                        "Match the parametrized names to the test function arguments.",
                        qual,
                    )
        hiding = set()
        if own_names or _still_collected(ctx, m):
            for qual, new in after.items():
                known = len(before[qual].hidden_tests) if qual in before else 0
                if len(new.hidden_tests) <= known or not _may_be_collected(m, new):
                    continue
                hiding.add(qual)
                lines = ", ".join(map(str, new.hidden_tests))
                yield finding(
                    "WC403",
                    Severity.WARNING,
                    m,
                    new.line,
                    f"test `{qual}` replaces an earlier test with the same name, which never runs (line {lines})",
                    f"Rename one of them so both run; the earlier one is at {m.path}:{new.hidden_tests[0]}.",
                    qual,
                )
        old_hashes_patched = {
            s.body_hash: set(s.test_patched_calls) for s in before.values() if s.body_hash and s.test_patched_calls
        }
        for qual, new in after.items():
            if not new.test_patched_calls:
                continue
            old = before.get(qual)
            if old is not None:
                added_patched = [t for t in new.test_patched_calls if t not in old.test_patched_calls]
            elif (
                new.body_hash in old_hashes_patched and set(new.test_patched_calls) <= old_hashes_patched[new.body_hash]
            ):
                continue
            else:
                added_patched = list(new.test_patched_calls)
            if added_patched:
                names = ", ".join(f"`{t}`" for t in added_patched)
                yield finding(
                    "WC403",
                    Severity.ERROR,
                    m,
                    new.line,
                    f"test `{qual}` monkeypatches and asserts directly on {names}",
                    _patched_call_hint(ctx, added_patched),
                    qual,
                )
        if base is None:
            continue
        yield from _widened_raises(ctx, m, base)
        before_assertions, helpers_before, _ = _test_assertion_counts(ctx, base, m.path, base=True)
        after_assertions, _, known_helpers = _test_assertion_counts(ctx, m, m.path, base=False)
        gone = []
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
                if qual not in m.symbols and old.name not in moved:
                    gone.append(old)
                continue
            # A skip that is now inside an `if` runs less often than before, so it is not new.
            added_skips = [
                s
                for s in new.test_skips
                if s not in old.test_skips and s.removeprefix(pyfacts.SKIP_IN_IF) not in old.test_skips
            ]
            # A direct module skip and a pre-existing unconditional mark do not newly skip a test.
            # Leave the comparisons of existing non-module markers, skipif and xfail unchanged.
            if any(map(_class_switch_off, added_skips)) and (
                _already_skipped(old) or not _may_be_collected(m, new) or _runs_in_a_subclass(ctx, m, new)
            ):
                added_skips = [s for s in added_skips if not _class_switch_off(s)]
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
            old_count, old_exact, old_weak = before_assertions[qual]
            new_count, new_exact, new_weak = after_assertions[qual]
            if _lost_from_view(helpers_before.get(qual, set()), m, known_helpers):
                old_count, old_exact, old_weak = old.test_asserts, old.test_exact_asserts, old.test_weak_asserts
                new_count, new_exact, new_weak = new.test_asserts, new.test_exact_asserts, new.test_weak_asserts
            if old_count > new_count and (qual not in hiding or new_count == 0):
                sev = Severity.ERROR if new_count == 0 and not source_removed else Severity.WARNING
                yield finding(
                    "WC403",
                    sev,
                    m,
                    new.line,
                    f"test `{qual}` lost assertions ({old_count} -> {new_count})",
                    "Keep the assertions; change the code, not the test, unless the spec changed.",
                    qual,
                )
            elif old_exact > new_exact and new_weak > old_weak and new_count >= old_count:
                yield finding(
                    "WC403",
                    Severity.WARNING,
                    m,
                    new.line,
                    f"test `{qual}` has an assertion that became weaker: an exact check was "
                    "replaced by `is not None`, a truth check, or `in`",
                    "Restore the exact expected value, unless the spec changed.",
                    qual,
                )
        lost = [old for old in gone if not _renamed_test(ctx, m, old)]
        if lost and not _became_cases(ctx, m, gone):
            for old in lost:
                yield finding(
                    "WC403",
                    deletion,
                    m,
                    1,
                    f"test `{old.qualname}` was deleted",
                    "Restore the test, or justify its removal.",
                    old.qualname,
                )


def _load_toml(text: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}


def _ruff_rules(data: dict, key: str) -> set[str]:
    """The rules under `key` and `extend-<key>`, in `[tool.ruff]` and `[tool.ruff.lint]` together."""
    rules: set[str] = set()
    for section in (("tool", "ruff"), ("tool", "ruff", "lint")):
        for name in (key, f"extend-{key}"):
            value = _toml_setting(data, *section, name)
            if isinstance(value, list):
                rules |= {item for item in value if isinstance(item, str)}
    return rules


def _ruff_covers(prefix: str, rule: str) -> bool:
    """`F` covers `F821`, but `E` does not cover `ERA001`."""
    if prefix in ("ALL", rule):
        return True
    letters = prefix.rstrip("0123456789")
    return rule.startswith(prefix) and (prefix == "PL" or not rule[len(letters) :][:1].isalpha())


def _newly_ignored_ruff_rules(old: dict, new: dict) -> list[str]:
    old_ignored = _ruff_rules(old, "ignore")
    old_on = _ruff_rules(old, "select")
    has_select = any(
        _toml_setting(old, *section, "select") is not None for section in (("tool", "ruff"), ("tool", "ruff", "lint"))
    )

    if not has_select:
        old_on.update({"E4", "E7", "E9", "F"})

    def overlaps(rule: str, prefixes: set[str]) -> bool:
        return any(_ruff_covers(p, rule) or _ruff_covers(rule, p) for p in prefixes)

    return sorted(
        rule
        for rule in _ruff_rules(new, "ignore")
        if not any(_ruff_covers(p, rule) for p in old_ignored)
        # A rule that did not run before is not switched off, e.g. `select` gains D and `ignore` gains D203.
        and overlaps(rule, old_on)
    )


def _deleted_linter_config(ctx: CheckContext, where: PurePosixPath, names: tuple[str, ...]) -> tuple[str, str]:
    for name in names:
        path = str(where.parent / name)
        if path in ctx.changes.deleted_other:
            return name, ctx.changes.base_sources.get(path) or ""
    return "", ""


def _old_ruff_config(ctx: CheckContext, where: PurePosixPath, old: dict) -> dict:
    name, text = _deleted_linter_config(ctx, where, (".ruff.toml", "ruff.toml", ".flake8"))
    if name.endswith(".toml"):
        return {"tool": {"ruff": _load_toml(text)}}
    if name == ".flake8" and not isinstance(_toml_setting(old, "tool", "ruff"), dict):
        ini = configparser.ConfigParser(interpolation=None)
        with suppress(configparser.Error):
            ini.read_string(text)
            ignored = _ruff_rules(old, "ignore")
            for key in ("ignore", "extend-ignore"):
                ignored.update(ini.get("flake8", key, fallback="").replace(",", " ").split())
            previous = _toml_setting(old, "tool", "ruff")
            lint = dict(previous) if isinstance(previous, dict) else {}
            lint["extend-ignore"] = sorted(ignored)
            return {"tool": {"ruff": lint}}
    return old


def _linter_setting_line(text: str, added: set[int], rule: str | None = None) -> int:
    # tomllib has no source positions. Probe candidate lines and let it resolve the
    # setting, including dotted keys, multiline lists, and quoted table names.
    lines = text.splitlines(keepends=True)
    marker = "__wirecheck_location__"
    while marker in text:
        marker += "_"
    pattern = re.compile(rf"""(["']){re.escape(rule)}\1""" if rule else r"\btrue\b")
    candidates = [i for i, line in enumerate(lines) if pattern.search(line)]
    for i in sorted(candidates, key=lambda i: i + 1 not in added):
        replacement = f'"{marker}"' if rule else "false"
        changed = pattern.sub(replacement, lines[i])
        data = _load_toml("".join([*lines[:i], changed, *lines[i + 1 :]]))
        if rule and marker in _ruff_rules(data, "ignore"):
            return i + 1
        if not rule and _toml_setting(data, "tool", "mypy", "ignore_errors") is False:
            return i + 1
    return 1


def _disabled_linter_settings(ctx: CheckContext) -> Iterator[Finding]:
    """WC403: a Ruff rule or mypy is switched off in pyproject.toml."""
    for path, added in sorted(ctx.changes.added_lines.items()):
        where = PurePosixPath(path)
        if where.name != "pyproject.toml":
            continue
        old_text, new_text = _read_text(ctx, path, base=True), _read_text(ctx, path, base=False)
        if not old_text or not new_text:
            continue
        old, new = _load_toml(old_text), _load_toml(new_text)
        if not old:
            continue
        rules = {
            rule: _linter_setting_line(new_text, added, rule)
            for rule in _newly_ignored_ruff_rules(_old_ruff_config(ctx, where, old), new)
        }
        rules = {rule: no for rule, no in rules.items() if not _is_suppressed_wc403(new_text, no)}
        if rules:
            names = ", ".join(rules)
            yield finding(
                "WC403",
                Severity.WARNING,
                path,
                min(rules.values()),
                f"Ruff now ignores {names} in the whole project",
                "Fix what the rule reports, or ignore it only on the line that needs it.",
                names,
            )
        ignore_errors = ("tool", "mypy", "ignore_errors")
        if _toml_setting(new, *ignore_errors) is True and _toml_setting(old, *ignore_errors) is not True:
            _, ini_text = _deleted_linter_config(ctx, where, ("mypy.ini", ".mypy.ini"))
            ini = configparser.ConfigParser(interpolation=None)
            with suppress(configparser.Error, ValueError):
                ini.read_string(ini_text)
                if ini.getboolean("mypy", "ignore_errors", fallback=False):
                    continue
            no = _linter_setting_line(new_text, added)
            if not _is_suppressed_wc403(new_text, no):
                yield finding(
                    "WC403",
                    Severity.WARNING,
                    path,
                    no,
                    "mypy now ignores all errors (`ignore_errors = true`)",
                    "Fix the type errors, or set it only for the modules that need it.",
                    "ignore_errors",
                )


def test_special_casing(ctx: CheckContext) -> Iterator[Finding]:
    """WC404: library code that behaves differently under a test runner."""
    for m in ctx.changed_modules():
        if m.is_test or PurePosixPath(m.path).name == "conftest.py":
            continue
        path = PurePosixPath(m.path)
        is_config = (path.parent.name if path.name == "__init__.py" else path.stem) in {"settings", "config"}
        for mk in m.markers:
            if mk.kind == "test-special-case":
                severity = Severity.ERROR
            elif mk.kind == "custom-test-env" and not is_config:
                severity = Severity.WARNING
            else:
                continue
            if ctx.is_new_line(m, mk.line):
                yield finding(
                    "WC404",
                    severity,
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
