"""Wiring contracts (WC3xx): new code must be connected to the project, not beside it."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import PurePosixPath

from ..model import Finding, Module, Severity, Symbol
from . import CheckContext, finding, location

# Decorators that wrap or describe a function without registering it anywhere.
NON_REGISTERING_DECORATORS = {
    "dataclass",
    "dataclasses.dataclass",
    "functools.wraps",
    "wraps",
    "functools.cache",
    "cache",
    "functools.lru_cache",
    "lru_cache",
    "functools.cached_property",
    "cached_property",
    "property",
    "staticmethod",
    "classmethod",
    "typing.overload",
    "overload",
    "typing.final",
    "final",
    "abstractmethod",
    "abc.abstractmethod",
    "contextmanager",
    "contextlib.contextmanager",
    "asynccontextmanager",
    "contextlib.asynccontextmanager",
    "total_ordering",
    "functools.total_ordering",
    "deprecated",
    "typing_extensions.deprecated",
    "warnings.deprecated",
    "unique",
    "enum.unique",
}
_ENTRY_NAMES = {"main", "cli", "app", "run", "application", "handler", "lambda_handler", "setup", "teardown"}


def _registers(decorators: list[str]) -> bool:
    return any(d and d not in NON_REGISTERING_DECORATORS for d in decorators)


def _has_external_base(ctx: CheckContext, m: Module, sym: Symbol) -> bool:
    """True when a class extends something outside the project (frameworks often auto-register those)."""
    bases = ctx.index.class_bases(f"{m.name}.{sym.name}")
    return any(b is None for b in bases)


def _reference_kind(ctx: CheckContext, m: Module, sym: Symbol) -> str:
    """'none', 'tests' (only tests use it) or 'code'."""
    idx = ctx.index
    if (m.dunder_all and sym.name in m.dunder_all) or idx.config_mentions(m.name, sym.name):
        return "code"
    users = set(idx.referencing_modules(sym.name))
    for other in idx.modules.values():  # `from m import name as alias` uses it under another name
        if any(imp.name == sym.name and imp.module == m.name for imp in other.imports):
            users.add(other.name)
    if not users:
        return "none"
    if all(idx.modules[u].is_test for u in users if u in idx.modules):
        return "tests"
    return "code"


def _dynamic_discovery_near(ctx: CheckContext, m: Module) -> bool:
    pkg_dir = str(PurePosixPath(m.path).parent)
    parent_dir = str(PurePosixPath(pkg_dir).parent)
    return any(
        other.dynamic_imports and str(PurePosixPath(other.path).parent) in (pkg_dir, parent_dir)
        for other in ctx.index.by_path.values()
    )


def _imports_of(m: Module | None) -> set[str]:
    if m is None:
        return set()
    out: set[str] = set()
    for imp in m.imports:
        out.add(imp.module)
        if imp.name and imp.name != "*":
            out.add(f"{imp.module}.{imp.name}")
    return out


def _new_library_modules(ctx: CheckContext) -> Iterator[Module]:
    for m in ctx.changed_modules():
        is_new = m.path in ctx.changes.new_files and m.path not in ctx.changes.renamed_from
        if is_new and ctx.is_library(m) and not m.is_package:
            yield m


def _missed_hub(ctx: CheckContext, m: Module):
    """The hub a new module should be registered in, when it is not (and nothing else uses it)."""
    if PurePosixPath(m.path).name.startswith("_"):
        return None  # private helpers are imported by siblings, not registered
    hub = ctx.hubs.get(str(PurePosixPath(m.path).parent))
    if hub is None or m.name in _imports_of(ctx.index.modules.get(hub.hub_module)):
        return None
    idx = ctx.index
    if any(i in idx.modules and not idx.modules[i].is_test for i in idx.importers_of(m.name)):
        return None  # used directly by other code: a helper, not a plugin
    return hub


def missed_registrations(ctx: CheckContext) -> Iterator[Finding]:
    """WC303: a new module missing from the hub that registers all its siblings."""
    for m in _new_library_modules(ctx):
        hub = _missed_hub(ctx, m)
        if hub is None:
            continue
        examples = ", ".join(f"`{s.rsplit('.', 1)[-1]}`" for s in sorted(hub.registered)[:3])
        yield finding(
            "WC303",
            Severity.ERROR,
            m,
            1,
            f"new module `{m.name}` is not registered in `{hub.hub_path}`, "
            f"which registers {len(hub.registered)} of its {len(hub.siblings)} sibling modules",
            f"Register it in `{hub.hub_path}` the way {examples} are.",
            m.name,
        )


def _unwired_kind(ctx: CheckContext, m: Module) -> str:
    """'none' (nothing imports it), 'tests' (only tests do) or '' (wired or unknowable)."""
    idx = ctx.index
    if idx.config_mentions(m.name) or _dynamic_discovery_near(ctx, m):
        return ""
    importers = idx.importers_of(m.name)
    if any(i in idx.modules and not idx.modules[i].is_test for i in importers):
        return ""
    return "tests" if importers else "none"


def _sibling_wiring(ctx: CheckContext, m: Module) -> tuple[int, int]:
    """(existing sibling modules, how many of them application code imports)."""
    idx = ctx.index
    here = str(PurePosixPath(m.path).parent)
    new = set(ctx.changes.new_files)
    total = wired = 0
    for other in idx.by_path.values():
        if (
            other is m
            or other.path in new
            or other.is_package
            or other.is_test
            or str(PurePosixPath(other.path).parent) != here
            or PurePosixPath(other.path).name.startswith("_")
        ):
            continue
        total += 1
        importers = idx.importers_of(other.name)
        if idx.config_mentions(other.name) or any(i in idx.modules and not idx.modules[i].is_test for i in importers):
            wired += 1
    return total, wired


def unwired_modules(ctx: CheckContext) -> Iterator[Finding]:
    """WC302: a new module that nothing imports or loads.

    How sure we are depends on the module's neighbours: if the other modules in the
    directory are imported by application code, an unimported newcomer is an error; if
    most of them are not imported either, the directory is loaded some other way (a
    plugin folder walked at runtime, a set of scripts) and wirecheck stays silent.
    """
    for m in _new_library_modules(ctx):
        if _missed_hub(ctx, m) is not None:
            continue  # WC303 says it more precisely
        kind = _unwired_kind(ctx, m)
        if not kind:
            continue
        total, wired = _sibling_wiring(ctx, m)
        if total >= 2 and wired / total < 0.5:
            continue  # neighbours are not imported statically either
        strong = total >= 2 and wired / total >= 0.8
        if kind == "tests":
            yield finding(
                "WC302",
                Severity.WARNING,
                m,
                1,
                f"new module `{m.name}` is only imported by tests; no application code uses it",
                "Import it where the feature needs it.",
                m.name,
            )
        elif kind == "none":
            evidence = f" ({wired} of its {total} sibling modules are)" if strong else ""
            yield finding(
                "WC302",
                Severity.ERROR if strong else Severity.WARNING,
                m,
                1,
                f"new module `{m.name}` is not imported anywhere in the project{evidence}",
                "Import it from the code that should use it, or list it under `entry_points` in "
                "[tool.wirecheck] if a framework loads it.",
                m.name,
            )


def _reported_modules(ctx: CheckContext) -> set[str]:
    return {m.name for m in _new_library_modules(ctx) if _missed_hub(ctx, m) is not None or _unwired_kind(ctx, m)}


def _unread_new_params(ctx: CheckContext) -> Iterator[Finding]:
    """WC301: a parameter that a change adds to an existing function, and the body never reads."""
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if base is None or not ctx.is_library(m):
            continue
        for qual, sym in m.symbols.items():
            old = base.symbols.get(qual)
            if (
                old is None
                or old.params is None
                or sym.params is None
                or sym.kind not in ("function", "method")
                or old.kind != sym.kind
                or sym.decorators
                or sym.stub
                or sym.is_dunder
            ):
                continue
            if sym.kind == "method" and ctx.index.class_bases(f"{m.name}.{qual.split('.')[0]}"):
                continue  # may override a method of a base class, which is called from outside
            before = set(old.params.positional + old.params.kwonly)
            for param in sym.unread_params:
                if param in sym.params.positional + sym.params.kwonly and param not in before:
                    yield finding(
                        "WC301",
                        Severity.INFO,
                        m,
                        sym.line,
                        f"`{sym.qualname}` takes a new parameter `{param}` that its body never reads",
                        f"Use `{param}` in the body, or remove it from the signature.",
                        sym.qualname,
                    )


def orphan_symbols(ctx: CheckContext) -> Iterator[Finding]:
    """WC301: new top-level functions and classes that nothing uses, and new parameters nothing reads."""
    yield from _unread_new_params(ctx)
    cfg = ctx.config
    skip = _reported_modules(ctx)
    for m in ctx.changed_modules():
        if not ctx.is_library(m) or m.name in skip:
            continue
        for sym in ctx.new_symbols(m):
            if sym.kind not in ("function", "class") or sym.is_dunder or sym.name in _ENTRY_NAMES:
                continue
            if cfg.decorated_is_wired and _registers(sym.decorators):
                continue
            if sym.kind == "class" and _has_external_base(ctx, m, sym):
                continue
            kind = _reference_kind(ctx, m, sym)
            if kind == "none":
                yield finding(
                    "WC301",
                    Severity.WARNING,
                    m,
                    sym.line,
                    f"new {sym.kind} `{sym.name}` is never used anywhere in the project",
                    "Call it from the code path that needs it, export it, or remove it.",
                    sym.qualname,
                )
            elif kind == "tests":
                yield finding(
                    "WC301",
                    Severity.INFO,
                    m,
                    sym.line,
                    f"new {sym.kind} `{sym.name}` is only used by tests; no application code calls it",
                    "Wire it into the feature it was written for.",
                    sym.qualname,
                )


def co_change_missed(ctx: CheckContext) -> Iterator[Finding]:
    """WC304: files that history says change together, changed apart."""
    if not ctx.changes.changed_files:
        return
    history = ctx.history
    if history is None:
        return
    touched = ctx.touched_paths()
    for rule in history.missed_partners(touched, min_support=5, min_confidence=0.9):
        partner = rule.consequent
        if partner in touched or not ctx.index.has_file(partner) or rule.antecedent in ctx.changes.new_files:
            continue
        code = partner.endswith(".py")
        yield finding(
            "WC304",
            Severity.WARNING if code else Severity.INFO,
            rule.antecedent,
            1,
            f"`{partner}` changed together with `{rule.antecedent}` in {rule.support} past commits "
            f"({rule.confidence:.0%} of the commits that touched it), but not in this change",
            f"Check whether `{partner}` needs the matching update.",
            partner,
        )


def orphan_methods(ctx: CheckContext) -> Iterator[Finding]:
    """WC305: new methods whose name is used nowhere."""
    idx = ctx.index
    method_counts: dict[str, int] = {}
    for s in idx.all_symbols():
        if s.kind == "method":
            method_counts[s.name] = method_counts.get(s.name, 0) + 1
    for m in ctx.changed_modules():
        if not ctx.is_library(m):
            continue
        for sym in ctx.new_symbols(m):
            if sym.kind != "method" or sym.is_dunder or sym.decorators or method_counts.get(sym.name, 0) > 1:
                continue
            owner = sym.qualname.split(".")[0]
            if owner in m.classes and any(b is None for b in idx.class_bases(f"{m.name}.{owner}")):
                continue  # likely a framework hook such as `get` or `handle`
            if idx.referencing_modules(sym.name):
                continue
            yield finding(
                "WC305",
                Severity.INFO,
                m,
                sym.line,
                f"new method `{sym.qualname}` is never called anywhere in the project",
                "Call it, or remove it if it was speculative.",
                sym.qualname,
            )


def _existing_callables(ctx: CheckContext) -> tuple[dict[str, list[Symbol]], dict[str, list[Symbol]]]:
    new_keys = {(s.path, s.qualname) for m in ctx.changed_modules() for s in ctx.new_symbols(m)}
    by_hash: dict[str, list[Symbol]] = {}
    by_name: dict[str, list[Symbol]] = {}
    for mod in ctx.index.by_path.values():
        if mod.is_test:
            continue
        for s in mod.symbols.values():
            if (s.path, s.qualname) in new_keys or s.kind not in ("function", "method") or s.stub:
                continue
            if s.body_hash and s.body_size >= 3:
                by_hash.setdefault(s.body_hash, []).append(s)
            if s.kind == "function":
                by_name.setdefault(s.name, []).append(s)
    return by_hash, by_name


def duplicate_helpers(ctx: CheckContext) -> Iterator[Finding]:
    """WC306: new functions structurally identical to existing or earlier new ones."""
    by_hash, _ = _existing_callables(ctx)
    for m in ctx.changed_modules(importable_only=True):
        if m.is_test:
            continue
        for sym in ctx.new_symbols(m):
            if sym.kind not in ("function", "method") or sym.body_size < 3:
                continue
            twins = by_hash.get(sym.body_hash, [])
            if twins:
                t = twins[0]
                yield finding(
                    "WC306",
                    Severity.WARNING,
                    m,
                    sym.line,
                    f"`{sym.qualname}` duplicates the logic of existing `{t.qualname}` ({location(t)})",
                    f"Reuse `{t.module}.{t.qualname}` instead of a copy.",
                    sym.qualname,
                )
            elif sym.body_hash and not sym.stub:
                by_hash[sym.body_hash] = [sym]


def reinvented_helpers(ctx: CheckContext) -> Iterator[Finding]:
    """WC307: new functions with the name and arity of an existing project function elsewhere."""
    by_hash, by_name = _existing_callables(ctx)
    for m in ctx.changed_modules(importable_only=True):
        if m.is_test:
            continue
        imported = {imp.name for imp in m.imports if imp.name}
        for sym in ctx.new_symbols(m):
            if sym.kind != "function" or sym.name in imported or by_hash.get(sym.body_hash):
                continue
            if "_" not in sym.name.strip("_") and len(sym.name) < 10:
                continue
            same = [
                s
                for s in by_name.get(sym.name, [])
                if s.module != m.name and s.arg_count == sym.arg_count and _similar_params(s, sym)
            ]
            if same:
                t = same[0]
                yield finding(
                    "WC307",
                    Severity.INFO,
                    m,
                    sym.line,
                    f"`{sym.name}` already exists in `{t.module}` ({location(t)}) with the same arguments",
                    f"Import `{t.module}.{t.name}` if it does the same job: `{t.signature}`.",
                    sym.qualname,
                )


def _similar_params(a: Symbol, b: Symbol) -> bool:
    """Same parameter names, mostly: two functions that share a name by accident rarely do."""
    pa = set(a.params.positional + a.params.kwonly) if a.params else set()
    pb = set(b.params.positional + b.params.kwonly) if b.params else set()
    if not pa and not pb:
        return True
    return len(pa & pb) / max(1, len(pa | pb)) >= 0.5


RULES = {
    "WC301": orphan_symbols,
    "WC302": unwired_modules,
    "WC303": missed_registrations,
    "WC304": co_change_missed,
    "WC305": orphan_methods,
    "WC306": duplicate_helpers,
    "WC307": reinvented_helpers,
}
