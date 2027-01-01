"""Style contracts (WC5xx): new code should look like the rest of this project."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import PurePosixPath

from ..conventions import OTHER, naming_style, test_name_candidates
from ..model import Finding, Module, Severity, Symbol
from . import CheckContext, finding


def _name_from_a_base(ctx: CheckContext, m: Module, sym: Symbol) -> bool:
    """True when a base class gives the method its name, or may give it: renaming would break it."""
    owner = sym.qualname.rpartition(".")[0]
    return any(
        base is None or (base.kind == "class" and ctx.index.class_has_member(base.fq, sym.name) is not False)
        for base in ctx.index.class_bases(f"{m.name}.{owner}")
    )


def naming_drift(ctx: CheckContext) -> Iterator[Finding]:
    """WC501: a new name breaks the project's naming style for its kind."""
    for m in ctx.changed_modules():
        if m.is_test:
            continue
        for sym in ctx.new_symbols(m):
            if sym.kind not in ("function", "method", "class") or sym.is_dunder:
                continue
            conv = ctx.trusted(f"naming.{sym.kind}")
            if not conv:
                continue
            style = naming_style(sym.name)
            if style not in (OTHER, conv.value) and not _name_from_a_base(ctx, m, sym):
                yield finding(
                    "WC501",
                    Severity.WARNING,
                    m,
                    sym.line,
                    f"{sym.kind} `{sym.name}` is {style}, but this project writes {sym.kind} names in {conv.value} "
                    f"({conv.confidence:.0%} of {conv.support})",
                    "Rename it to match the project's style.",
                    sym.qualname,
                )


def print_in_logging_codebase(ctx: CheckContext) -> Iterator[Finding]:
    """WC502: new print() in library code of a project that logs."""
    conv = ctx.trusted("output.library")
    if not conv or conv.value != "logging":
        return
    for m in ctx.changed_modules():
        if not ctx.is_library(m):
            continue
        for line in m.print_calls:
            if ctx.is_new_line(m, line):
                yield finding(
                    "WC502",
                    Severity.WARNING,
                    m,
                    line,
                    f"`print()` in library code; this project logs ({conv.confidence:.0%} of {conv.support} modules)",
                    "Use the module's logger: `logger = logging.getLogger(__name__)`.",
                )


def bare_except_drift(ctx: CheckContext) -> Iterator[Finding]:
    """WC503: new bare except, or a broad one that does nothing, in a project that avoids them."""
    bare = ctx.trusted("errors.bare_except")
    swallowed = ctx.trusted("errors.swallowed")
    for m in ctx.changed_modules():
        for line in m.bare_excepts:
            if bare and bare.value == "no_bare_except" and ctx.is_new_line(m, line):
                yield finding(
                    "WC503",
                    Severity.WARNING,
                    m,
                    line,
                    "bare `except:` swallows every error; this project does not use them "
                    f"({bare.confidence:.0%} of {bare.support} modules)",
                    "Catch the specific exception you expect.",
                )
        for line in m.swallowed_excepts:
            if swallowed and swallowed.value == "not_swallowed" and ctx.is_new_line(m, line):
                yield finding(
                    "WC503",
                    Severity.WARNING,
                    m,
                    line,
                    "this `except` catches every error and does nothing; this project avoids that "
                    f"({swallowed.confidence:.0%} of {swallowed.support} modules with an `except`)",
                    "Catch the specific exception you expect, or log the error.",
                )
        for line in m.suppressed_excepts:
            if swallowed and swallowed.value == "not_swallowed" and ctx.is_new_line(m, line):
                yield finding(
                    "WC503",
                    Severity.WARNING,
                    m,
                    line,
                    "this `with suppress(Exception)` catches every error and does nothing; this project avoids that "
                    f"({swallowed.confidence:.0%} of {swallowed.support} modules with an `except`)",
                    "Catch the specific exception you expect, or log the error.",
                )


def import_style_drift(ctx: CheckContext) -> Iterator[Finding]:
    """WC504: relative vs absolute intra-project imports against the project's habit."""
    conv = ctx.trusted("imports.intra_project")
    if not conv:
        return
    for m in ctx.changed_modules(importable_only=True):
        if m.is_test or "." not in m.name:
            continue
        for imp in m.imports:
            if not ctx.is_new_line(m, imp.line):
                continue
            if imp.level > 0 and conv.value == "absolute":
                yield finding(
                    "WC504",
                    Severity.INFO,
                    m,
                    imp.line,
                    f"relative import, but this project uses absolute imports ({conv.confidence:.0%} of {conv.support})",
                    f"Write `from {imp.module} import ...`.",
                )
            elif imp.level == 0 and conv.value == "relative" and ctx.index.is_project_module(imp.module):
                yield finding(
                    "WC504",
                    Severity.INFO,
                    m,
                    imp.line,
                    "absolute import of project code, but this project uses relative imports "
                    f"({conv.confidence:.0%} of {conv.support})",
                    "Use a relative import like its neighbours.",
                )


def _tests_import(ctx: CheckContext, m: Module) -> bool:
    """Some test file imports the module, whatever the file is called; fixtures alone are not a test."""
    importers = (mod for name in ctx.index.importers_of(m.name) if (mod := ctx.index.resolve(name)))
    return any(t.is_test and PurePosixPath(t.path).name != "conftest.py" for t in importers)


def missing_tests(ctx: CheckContext) -> Iterator[Finding]:
    """WC505: a new module without its paired test where the project pairs them."""
    conv = ctx.trusted("tests.per_module")
    if not conv or conv.value != "paired":
        return
    test_names = {PurePosixPath(m.path).name for m in ctx.index.by_path.values() if m.is_test}
    for m in ctx.changed_modules():
        if m.path not in ctx.changes.new_files or not ctx.is_library(m) or m.is_package:
            continue
        stem = PurePosixPath(m.path).stem
        if stem.startswith("_") or not any(not s.is_private for s in m.top_level()):
            continue
        if test_name_candidates(m.path) & test_names or _tests_import(ctx, m):
            continue
        yield finding(
            "WC505",
            Severity.WARNING,
            m,
            1,
            f"new module `{m.name}` has no `test_{stem}.py`; this project pairs modules with tests "
            f"({conv.confidence:.0%} of {conv.support})",
            f"Add `test_{stem}.py` next to the other tests.",
            m.name,
        )


def docstring_drift(ctx: CheckContext) -> Iterator[Finding]:
    """WC506 (off by default): new public function without a docstring in a documented codebase."""
    conv = ctx.trusted("docs.public_functions")
    if not conv or conv.value != "documented":
        return
    for m in ctx.changed_modules():
        if not ctx.is_library(m):
            continue
        for sym in ctx.new_symbols(m):
            if sym.kind in ("function", "method") and not (sym.is_private or sym.is_dunder or sym.has_docstring):
                yield finding(
                    "WC506",
                    Severity.INFO,
                    m,
                    sym.line,
                    f"public `{sym.qualname}` has no docstring; {conv.confidence:.0%} of this project's "
                    "public functions have one",
                    "Add a one-line docstring.",
                    sym.qualname,
                )


def type_hint_drift(ctx: CheckContext) -> Iterator[Finding]:
    """WC507 (off by default): new public function without annotations in an annotated codebase."""
    conv = ctx.trusted("types.public_functions")
    if not conv or conv.value != "annotated":
        return
    for m in ctx.changed_modules():
        if not ctx.is_library(m):
            continue
        for sym in ctx.new_symbols(m):
            if sym.kind in ("function", "method") and not (sym.is_private or sym.is_dunder or sym.annotated):
                yield finding(
                    "WC507",
                    Severity.INFO,
                    m,
                    sym.line,
                    f"public `{sym.qualname}` is not fully type-annotated; {conv.confidence:.0%} of this "
                    "project's public functions are",
                    "Annotate its parameters and return type.",
                    sym.qualname,
                )


RULES = {
    "WC501": naming_drift,
    "WC502": print_in_logging_codebase,
    "WC503": bare_except_drift,
    "WC504": import_style_drift,
    "WC505": missing_tests,
    "WC506": docstring_drift,
    "WC507": type_hint_drift,
}
