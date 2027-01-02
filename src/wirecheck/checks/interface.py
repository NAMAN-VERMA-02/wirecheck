"""Interface contracts (WC2xx): calls must fit signatures, and changes must not strand callers."""

from __future__ import annotations

import argparse
import ast
import builtins
import io
import re
import tokenize
import tomllib
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, replace
from itertools import chain
from pathlib import PurePosixPath

from .. import gitdiff
from ..index import (
    _DICT_BASES,
    _NON_SYMBOL_EXTS,
    SIGNATURE_PRESERVING_DECORATORS,
    ProjectIndex,
    Ref,
    _signature_trusted,
    list_files,
)
from ..model import CallSite, Finding, ImportRef, MemberAccess, Module, ParamSpec, Severity, Symbol
from ..pyfacts import (
    _expects_attribute_error,
    _expects_raise,
    _walk_own,
    annotation_type,
    dotted,
    excerpt,
    local_types,
    normalise_data_path,
)
from ..pyparse import _SUPPRESS_RE, _dotted, _ignored_rules
from . import CheckContext, bound_spec, did_you_mean, finding, signature_hint
from .existence import _BINDS_BY_STRING, _script_entry_line, defined_in_any_copy
from .wiring import _catches_key_error, _read_text, _suppresses_key_error


@dataclass
class Target:
    """A resolved callable and how a call site binds to it."""

    label: str  # human name, e.g. "create_user" or "UserRepo.get"
    spec: ParamSpec
    skip_first: bool
    mode: str  # "call" | "fields" | "dict" | "none"
    sym: Symbol | None
    fq: str  # identity used to match changed definitions
    via_instance: bool = False
    is_method: bool = False


_BUILTIN_SPECS = {
    "len": ParamSpec(
        positional=["obj"],
        n_required=1,
        posonly=1,
    ),
    "isinstance": ParamSpec(
        positional=["obj", "classinfo"],
        n_required=2,
        posonly=2,
    ),
    "getattr": ParamSpec(
        positional=["obj", "name", "default"],
        n_required=2,
        posonly=3,
    ),
    "sorted": ParamSpec(
        positional=["iterable"],
        n_required=1,
        posonly=1,
        kwonly=["key", "reverse"],
    ),
}


def _function_target(idx: ProjectIndex, ref: Ref) -> Target | None:
    mod = idx.resolve(ref.module)
    sym = mod.symbols.get(ref.qual) if mod else None
    if sym is None or sym.params is None or not _signature_trusted(sym, mod):
        return None
    return Target(ref.qual, sym.params, False, "call", sym, ref.fq)


def _module_lambda_target(idx: ProjectIndex, m: Module, name: str, call: CallSite) -> Target | None:
    spec = m.module_lambdas[name]
    sym = m.symbols.get(name)
    if spec is None or sym is None or call.line <= sym.end_line:
        return None
    if (
        m.has_star_import
        or m.referenced_names & {"exec", "globals", "locals", "setattr", "vars"}
        or _uses_module_registry(m)
        or {name, "__code__", "__defaults__", "__kwdefaults__"} & idx.foreign_attr_stores
    ):
        return None
    return Target(name, spec, False, "call", sym, f"{m.name}.{name}")


def _class_target(idx: ProjectIndex, ref: Ref, *, direct_init: bool = False) -> Target | None:
    got = idx.constructor_spec(ref.fq, direct_init=direct_init)
    if got is None:
        return None
    spec, mode = got
    mod, info = idx.class_info(ref.fq)  # type: ignore[misc]
    owner = idx.lookup_member_owner(ref.fq, "__init__") if mode == "init" else None
    sym = None
    if owner is not None:
        o_mod, o_info = idx.class_info(owner)  # type: ignore[misc]
        sym = o_mod.symbols.get(f"{o_info.name}.__init__")
    if mode == "init":
        return Target(info.name, spec, True, "call", sym, f"{owner}.__init__" if owner else ref.fq)
    return Target(info.name, spec, False, mode, mod.symbols.get(info.name), ref.fq)


def _skip_first(kind: str, via_instance: bool) -> bool:
    return kind == "class" or (kind == "instance" and via_instance)


def _method_target(idx: ProjectIndex, class_fq: str, name: str, via_instance: bool) -> Target | None:
    got = idx.method_spec(class_fq, name)
    if got is None:
        return None
    owner, spec, kind, sym = got
    if kind == "property":
        return None
    skip = _skip_first(kind, via_instance)
    owner_name = owner.rsplit(".", 1)[-1]
    return Target(f"{owner_name}.{name}", spec, skip, "call", sym, f"{owner}.{name}", via_instance, True)


def _super_search_known(idx: ProjectIndex, base: str, name: str) -> bool:
    """Whether the search for `name` that starts at `base` ends where we can see it."""
    for fq in (base, *_ancestors(idx, base)):
        mod, info = idx.class_info(fq)  # type: ignore[misc]
        if any(imp.alias == info.name for imp in mod.imports):
            return False  # a fallback for a failed import: the imported class may be the one that runs
        if name in info.methods:
            break
        if name in info.class_attrs or len(idx.class_bases(fq)) > 1:
            return False  # made at run time, or the order of several bases decides which one runs
        if name == "__init__" and any(b.split("[")[0].endswith("Protocol") for b in info.bases):
            return False  # Python gives a protocol an `__init__` that accepts anything
    return True


# Python passes the class or nothing to these without a decorator that says so.
_IMPLICIT_METHODS = {"__new__", "__init_subclass__", "__class_getitem__"}


def _super_method_target(idx: ProjectIndex, m: Module, acc: MemberAccess) -> Target | None:
    """What `super().method(...)` runs, when the one base class and the method are known."""
    name = acc.type_expr.removeprefix("@super:")
    info = m.classes.get(name)  # missing when another file has the same module name
    base = idx.super_class(m, name)
    if info is None or base is None or acc.attr in _IMPLICIT_METHODS or not _super_search_known(idx, base, acc.attr):
        return None
    for caller in info.methods:
        sym = m.symbols.get(f"{name}.{caller}")
        if sym is not None and sym.line <= acc.line <= sym.end_line:
            break
    else:
        return None
    kind = info.method_kinds.get(caller)
    # A static method has no object for `super()`, and an unknown decorator may change what it gets.
    if caller in _IMPLICIT_METHODS or kind == "static" or not _signature_trusted(sym, m):
        return None
    return _method_target(idx, base, acc.attr, via_instance=kind != "class")


def _super_init_target(idx: ProjectIndex, m: Module, acc: MemberAccess) -> Target | None:
    """What `super().__init__(...)` runs, when the one base class and its initializer are known."""
    name = acc.type_expr.removeprefix("@super:")
    init = m.symbols.get(f"{name}.__init__")
    if init is None or not init.line <= acc.line <= init.end_line:
        return None  # `__new__` or a classmethod passes the object itself as the first argument
    base = idx.super_class(m, name)
    if base is None or not _super_search_known(idx, base, "__init__"):
        return None
    mod, info = idx.class_info(base)  # type: ignore[misc]
    target = _class_target(idx, Ref("class", base, mod.name, info.name), direct_init=True)
    return replace(target, label=f"{target.label}.__init__") if target is not None else None


def resolve_name_call(idx: ProjectIndex, m: Module, callee: str) -> Target | None:
    """What `callee(...)` calls, when it is a project callable with a trustworthy signature."""
    ref = idx.resolve_dotted(m, callee)
    if ref is None:
        return None
    if ref.kind == "function":
        return _function_target(idx, ref)
    if ref.kind == "class":
        return _class_target(idx, ref)
    if ref.kind == "method":
        class_fq = ref.fq.rsplit(".", 1)[0]
        return _method_target(idx, class_fq, ref.fq.rsplit(".", 1)[1], via_instance=False)
    return None


def bind_problem(target: Target, call: CallSite, spec: ParamSpec | None = None) -> str | None:
    """Why `call` cannot bind to `target` (optionally against another spec), or None."""
    spec = spec or target.spec
    if not call.checkable:
        return None
    if target.mode == "none":
        if call.nargs or call.kwnames:
            return "takes no arguments"
        return None
    if target.mode in ("fields", "dict"):
        unknown = [k for k in call.kwnames if k not in spec.positional and k not in spec.kwonly and not spec.varkw]
        if unknown:
            return f"has no field `{unknown[0]}`"
        if target.mode == "fields" and call.nargs > len(spec.positional):
            return f"takes at most {len(spec.positional)} positional argument(s) but {call.nargs} were given"
        return None
    return spec.bind_error(call.nargs, call.kwnames, skip_first=target.skip_first)


def _member_target(idx: ProjectIndex, m: Module, acc: MemberAccess) -> Target | None:
    if acc.type_expr.startswith("@super:"):
        find = _super_init_target if acc.attr == "__init__" else _super_method_target
        return find(idx, m, acc)
    cls = idx.resolve_type(m, acc.type_expr)
    if cls is None:
        return None
    return _method_target(idx, cls, acc.attr, via_instance=True)


def _call_targets(ctx: CheckContext, m: Module) -> Iterator[tuple[CallSite, Target]]:
    idx = ctx.index
    for nc in m.name_calls:
        if not nc.call.checkable:
            continue

        if nc.callee in m.module_lambdas:
            target = _module_lambda_target(idx, m, nc.callee, nc.call)
        else:
            target = resolve_name_call(idx, m, nc.callee)

        if (
            target is None
            and m.language == "python"
            and nc.callee in _BUILTIN_SPECS
            and nc.callee not in m.bound_names
            and not m.has_star_import
        ):
            target = Target(
                label=nc.callee,
                spec=_BUILTIN_SPECS[nc.callee],
                skip_first=False,
                mode="call",
                sym=None,
                fq=f"builtins.{nc.callee}",
            )

        if target is not None:
            yield nc.call, target

    for acc in m.member_accesses:
        if acc.call is None or not acc.call.checkable:
            continue
        target = _member_target(idx, m, acc)
        if target is not None:
            yield acc.call, target


def _none_result_misuses(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: calls whose known-None result is newly used as an attribute, subscript or iterable."""
    idx = ctx.index
    usage_names = {
        "attribute": "attribute access",
        "subscript": "subscripting",
        "iteration": "iteration",
    }
    for m in ctx.changed_modules():
        if m.is_test:
            continue  # the function may be patched, and a wrong use fails the test itself
        for call, target in _call_targets(ctx, m):
            sym = target.sym
            if sym is None or not sym.returns_only_none or (sym.kind != "function" and not target.is_method):
                continue
            if sym.name in idx.foreign_attr_stores:
                continue
            if target.is_method:
                owner, _, name = target.fq.rpartition(".")
                overridden = False
                for child in idx.descendants(owner):
                    child_info = idx.class_info(child)
                    if child_info is not None and name in child_info[1].own_members():
                        overridden = True
                        break
                if overridden:
                    continue
            for kind, line in call.none_result_uses:
                if ctx.is_new_line(m, line):
                    usage = usage_names[kind]
                    yield finding(
                        "WC201",
                        Severity.ERROR,
                        m,
                        line,
                        f"`{target.label}(...)` returns None; its result is used for {usage}",
                        f"{signature_hint(target.label, _display_spec(target), sym)}. "
                        "Use a value that supports this operation, or make the function return one.",
                        target.fq,
                    )


def _uses_module_registry(m: Module) -> bool:
    # A read can be followed by a write through an alias, or by changing a module's __class__.
    return "modules" in m.referenced_names or any(imp.module == "sys" and imp.name == "modules" for imp in m.imports)


def _known_module_call(idx: ProjectIndex, m: Module, callee: str, imp: ImportRef) -> Module | None:
    """Resolve a directly imported module without guessing about package attributes."""
    ref = idx.resolve_dotted(m, callee)
    if ref is None or ref.kind != "module":
        return None
    edge_count = 0
    if imp.name is not None:
        if callee != imp.alias or ref.fq != f"{imp.module}.{imp.name}":
            return None
        edge_count = 1
    elif "." in callee:
        if imp.alias != imp.module or not (callee == imp.module or imp.module.startswith(callee + ".")):
            return None
        edge_count = callee.count(".")

    parts = ref.fq.split(".")
    for depth in range(1, len(parts) + 1):
        mod = idx.modules.get(".".join(parts[:depth]))
        if mod is None:  # namespace package
            continue
        if mod.parse_error or _uses_module_registry(mod) or mod.referenced_names & {"globals", "setattr"}:
            return None
        if len(parts) - edge_count <= depth < len(parts):
            member = parts[depth]
            if (
                mod.has_module_getattr
                or mod.has_star_import
                or member in mod.top_bound
                or member in idx.foreign_attr_stores
            ):
                return None
    return idx.modules[ref.fq]


def _calls_to_modules(ctx: CheckContext, m: Module) -> Iterator[Finding]:
    if m.language != "python" or m.has_star_import or _uses_module_registry(m):
        return
    idx = ctx.index
    base = ctx.base_modules.get(m.path)
    for nc in m.name_calls:
        call = nc.call
        if call.expects_error:
            continue
        root = nc.callee.split(".", 1)[0]
        imp = idx._import_binding(m, root)
        if imp is None or imp.in_function or imp.type_checking or imp.in_try:
            continue
        if not ctx.changes.touches(m.path, call.line, call.end_line or call.line):
            old = idx._import_binding(base, root) if base is not None else None
            if old is not None and (old.module, old.name, old.alias) == (imp.module, imp.name, imp.alias):
                continue
        target = _known_module_call(idx, m, nc.callee, imp)
        if target is not None:
            yield finding(
                "WC201",
                Severity.ERROR,
                m,
                call.line,
                f"`{nc.callee}` is the project module `{target.name}`, which is not callable",
                f"Import a callable from `{target.name}` ({target.path}), or call one of its members explicitly.",
                target.name,
            )


def _awaits_plain_value(idx: ProjectIndex, m: Module, call: CallSite, target: Target) -> bool:
    """`await f()` where `f` is a plain function that only gives values nobody can await."""
    sym = target.sym
    if call.result_use != "await" or m.is_test:
        return False  # a test may patch the function, and a wrong `await` fails the test itself
    if sym is None or not sym.returns_plain_value or sym.name in idx.foreign_attr_stores:
        return False
    if not target.is_method:
        return sym.kind == "function"  # for a class, `sym` is its `__init__`
    # The object may be of a subclass that gets an `async def` of this name, its own or from another base.
    owner = target.fq.rpartition(".")[0]
    info = idx.classes[owner][1]
    if info.dynamic or idx.is_mixin(owner) or sym.name in info.instance_attrs | info.class_attrs:
        return False
    return all(
        idx.lookup_member_owner(child, sym.name) == owner and None not in idx.class_bases(child)
        for child in idx.descendants(owner)
    )


def _loop_callee(expr: ast.expr) -> str | None:
    """Dotted name of a simple direct call `f(...)` / `mod.f(...)`, or None."""
    if not isinstance(expr, ast.Call):
        return None
    name = _dotted(expr.func)
    return name or None


def _visit_for_loops(
    ctx: CheckContext,
    m: Module,
    node: ast.AST,
    local_bound: frozenset[str],
    tried: bool,
) -> Iterator[Finding]:
    idx = ctx.index
    if isinstance(node, (ast.Try, ast.TryStar)) and any(
        isinstance(h.type, ast.Name) and h.type.id in {"TypeError", "Exception", "BaseException"} for h in node.handlers
    ):
        for stmt in node.body:
            yield from _visit_for_loops(ctx, m, stmt, local_bound, True)
        for other in (*node.handlers, *node.orelse, *node.finalbody):
            yield from _visit_for_loops(ctx, m, other, local_bound, tried)
        return

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        params = {a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
        if node.args.vararg:
            params.add(node.args.vararg.arg)
        if node.args.kwarg:
            params.add(node.args.kwarg.arg)
        body_bound = set(params)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for sub in _walk_own(node.body):
                if isinstance(sub, ast.Name) and not isinstance(sub.ctx, ast.Load):
                    body_bound.add(sub.id)
                elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    body_bound.add(sub.name)
        next_bound = local_bound | body_bound
        for child in ast.iter_child_nodes(node):
            if child in getattr(node, "decorator_list", ()) or child in getattr(node.args, "defaults", ()):
                yield from _visit_for_loops(ctx, m, child, local_bound, tried)
            else:
                yield from _visit_for_loops(ctx, m, child, next_bound, tried)
        return

    loop_info: tuple[bool, ast.expr, int] | None = None
    if isinstance(node, ast.For):
        loop_info = (False, node.iter, node.lineno)
    elif isinstance(node, ast.AsyncFor):
        loop_info = (True, node.iter, node.lineno)
    elif isinstance(node, ast.comprehension):
        loop_info = (bool(node.is_async), node.iter, node.iter.lineno)

    if loop_info is not None and not tried:
        is_async_loop, iter_expr, line = loop_info
        if ctx.is_new_line(m, line):
            callee = _loop_callee(iter_expr)
            if callee is not None and callee.split(".", 1)[0] not in local_bound:
                target = resolve_name_call(idx, m, callee)
                sym = target.sym if target is not None else None
                if (
                    target is not None
                    and sym is not None
                    and sym.kind == "function"
                    and not sym.decorators
                    and sym.name not in idx.foreign_attr_stores
                ):
                    where = f"{sym.path}:{sym.line}"
                    if not is_async_loop and sym.is_generator and sym.call_result == "async generator":
                        yield finding(
                            "WC201",
                            Severity.ERROR,
                            m,
                            line,
                            f"`{target.label}(...)` is an async generator; use `async for` instead of `for`",
                            f"Defined at {where}. Change this loop to `async for` (inside an `async def`).",
                            target.fq,
                        )
                    elif is_async_loop and not sym.is_generator and sym.returns_plain_value:
                        yield finding(
                            "WC201",
                            Severity.ERROR,
                            m,
                            line,
                            f"`{target.label}(...)` returns a plain value, not an async iterable; "
                            "use `for` instead of `async for`",
                            f"Defined at {where}. Change this loop to `for`.",
                            target.fq,
                        )

    for child in ast.iter_child_nodes(node):
        yield from _visit_for_loops(ctx, m, child, local_bound, tried)


def _bad_for_loops(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: `for` over an async generator, or `async for` over a plain sync function (and comprehensions)."""
    for m in ctx.changed_modules():
        if m.language != "python" or m.parse_error or m.is_test or m.has_star_import or _uses_module_registry(m):
            continue
        source = _read_text(ctx, m.path, encoding="utf-8-sig")
        if source is None:
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        yield from _visit_for_loops(ctx, m, tree, frozenset(), False)


def _direct_fixture_calls(ctx: CheckContext, m: Module) -> Iterator[Finding]:
    if m.language != "python" or m.has_star_import:
        return
    # name_calls already excludes local bindings, including injected fixture parameters.
    for nc in m.name_calls:
        if nc.call.expects_error or not ctx.is_new_line(m, nc.call.line):
            continue
        ref = ctx.index.resolve_dotted(m, nc.callee)
        if ref is None or ref.kind != "function":
            continue
        owner = ctx.index.resolve(ref.module)
        if owner is None or owner.has_star_import:
            continue
        sym = owner.symbols[ref.qual]
        if not sym.decorators:
            continue
        root, _, attr = sym.decorators[0].partition(".")
        imp = ctx.index._import_binding(owner, root)
        if root in owner.symbols or not imp or imp.in_function or imp.type_checking or imp.module != "pytest":
            continue
        if (imp.name, attr) not in {(None, "fixture"), ("fixture", "")}:
            continue
        yield finding(
            "WC201",
            Severity.ERROR,
            m,
            nc.call.line,
            f"pytest fixture `{nc.callee}` cannot be called directly",
            f"Request the fixture as a test parameter and use its value instead. "
            f"Defined as {signature_hint(sym.name, sym.params, sym)}.",
            ref.fq,
        )


def bad_calls(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: calls to modules, calls with incompatible arguments, `await` on a plain function,
    `for`/`async for` on the wrong kind of function, or a method that is tested without calling it."""
    yield from _none_result_misuses(ctx)
    yield from _unawaited_calls(ctx)
    yield from _uncalled_methods(ctx)
    yield from methods_without_self(ctx)
    yield from _bad_for_loops(ctx)
    for m in ctx.changed_modules():
        yield from _calls_to_modules(ctx, m)
        yield from _direct_fixture_calls(ctx, m)
        for call, target in _call_targets(ctx, m):
            if not ctx.is_new_line(m, call.line):
                continue
            problem = bind_problem(target, call)
            if problem is None:
                if _awaits_plain_value(ctx.index, m, call, target):
                    yield finding(
                        "WC201",
                        Severity.ERROR,
                        m,
                        call.line,
                        f"`{target.label}(...)` is not async and its result cannot be awaited",
                        "Remove the `await`, or make it an `async def`. "
                        f"Signature: {signature_hint(target.label, _display_spec(target), target.sym)}",
                        target.fq,
                    )
                continue
            hint = "Signature: " + signature_hint(target.label, _display_spec(target), target.sym)
            if "has no parameter" in problem or "has no field" in problem:
                bad = problem.split("`")[1]
                names = target.spec.positional[1 if target.skip_first else 0 :] + target.spec.kwonly
                close = did_you_mean(bad, names)
                if close:
                    hint = f"{close} {hint}"
            yield finding("WC201", Severity.ERROR, m, call.line, f"`{target.label}(...)` {problem}", hint, target.fq)


# Click decorators that do not add a parameter we would have to work out.
_CLICK_PLAIN = {"argument", "confirmation_option", "help_option", "pass_context", "pass_obj", "version_option"}


def _click_names(tree: ast.Module) -> dict[str, str]:
    """Local name -> what it is in click ("" for the module itself)."""
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update({a.asname or a.name: "" for a in node.names if a.name == "click"})
        elif isinstance(node, ast.ImportFrom) and node.module == "click" and not node.level:
            out.update({a.asname or a.name: a.name for a in node.names})
    return out


def _click_member(node: ast.expr, names: dict[str, str]) -> str:
    """ "option" for `click.option(...)` or an imported `option(...)`; "" when it is not click's."""
    func = node.func if isinstance(node, ast.Call) else node
    if isinstance(func, ast.Name):
        return names.get(func.id, "")
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and names.get(func.value.id) == "":
        return func.attr
    return ""


def _click_parameter(call: ast.Call) -> str | None:
    """The keyword click passes for this option, following `click.Option`; None when unknown or not passed."""
    keywords = {kw.arg: kw.value for kw in call.keywords}
    if None in keywords or "cls" in keywords:
        return None
    expose = keywords.get("expose_value")
    if expose is not None and not (isinstance(expose, ast.Constant) and expose.value is True):
        return None
    decls: list[str] = []
    for arg in call.args:
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            return None
        decls.append(arg.value)
    for decl in decls:
        if decl.isidentifier():
            return decl
    flags: list[tuple[int, str]] = []  # (prefix length, name)
    for decl in decls:
        first = decl.split(";" if decl.startswith("/") else "/", 1)[0].rstrip()
        if not first or first[0].isalnum():
            return None
        width = 2 if first[1:2] == first[0] else 1
        flags.append((width, first[width:]))
    if not flags:
        return None
    # The longest prefix wins, then the first one written: `--from --since` gives `from`.
    name = max(flags, key=lambda flag: flag[0])[1].replace("-", "_").lower()
    return name if name.isidentifier() else None


def bad_click_options(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: a click option whose name the command function does not accept, so every call fails."""
    if ctx.index.resolve("click") is not None:
        return  # a project module called `click`
    for m in ctx.changed_modules():
        if m.language != "python" or m.path in ctx.notebooks:
            continue
        source = _read_text(ctx, m.path, encoding="utf-8-sig")
        if not source or "click" not in source:
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        names = _click_names(tree)
        if not names:
            continue
        functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
        groups: set[str] = set()
        for node in sorted(functions, key=lambda n: n.lineno):
            options: list[ast.Call] = []
            kind = ""
            for deco in node.decorator_list:
                member = _click_member(deco, names)
                func = deco.func if isinstance(deco, ast.Call) else deco
                if (
                    not member
                    and isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id in groups
                    and func.attr in ("command", "group")
                ):
                    member = func.attr
                if member in ("command", "group"):
                    if isinstance(deco, ast.Call) and any(kw.arg in (None, "cls") for kw in deco.keywords):
                        break
                    kind = member
                elif member == "option" and isinstance(deco, ast.Call):
                    options.append(deco)
                elif member not in _CLICK_PLAIN:
                    break  # an unknown decorator may add or remove arguments
            else:
                if kind == "group":
                    groups.add(node.name)
                if not kind or node.args.kwarg is not None:
                    continue
                accepted = [a.arg for a in (*node.args.args, *node.args.kwonlyargs)]
                signature = range(node.lineno, node.body[0].lineno)
                for option in options:
                    name = _click_parameter(option)
                    lines = [*range(option.lineno, (option.end_lineno or option.lineno) + 1), *signature]
                    if name is None or name in accepted or not any(ctx.is_new_line(m, n) for n in lines):
                        continue
                    close = did_you_mean(name, accepted)
                    hint = f"Add a `{name}` parameter to `{node.name}`, or name it in the option."
                    yield finding(
                        "WC201",
                        Severity.ERROR,
                        m,
                        option.lineno,
                        f"click passes `{name}` to `{node.name}`, which has no such parameter",
                        f"{close} {hint}" if close else hint,
                        f"{m.name}.{node.name}",
                    )


_ARGPARSE_ACTIONS = {"store", "store_const", "store_true", "store_false", "append", "append_const", "count", "extend"}
_ARGPARSE_GROUPS = {"add_argument_group", "add_mutually_exclusive_group"}
_PARSER_CALLS = _ARGPARSE_GROUPS | {
    "add_argument",
    "parse_args",
    "error",
    "exit",
    "print_help",
    "print_usage",
    "format_help",
    "format_usage",
}
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _argument_name(call: ast.Call) -> tuple[bool, str | None]:
    """(known, name): the attribute one `add_argument` call creates, None for help and version."""
    keywords = {kw.arg: kw.value for kw in call.keywords}
    flags = [a.value for a in call.args if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value]
    if None in keywords or len(flags) != len(call.args):
        return False, None
    action = keywords.get("action")
    if action is not None:
        if isinstance(action, ast.Constant) and action.value in ("help", "version"):
            return True, None
        standard = isinstance(action, ast.Constant) and action.value in _ARGPARSE_ACTIONS
        if not standard and ast.unparse(action) not in ("argparse.BooleanOptionalAction", "BooleanOptionalAction"):
            return False, None  # a custom action may set any attribute
    if "dest" in keywords:
        dest = keywords["dest"]
        if isinstance(dest, ast.Constant) and isinstance(dest.value, str):
            return True, dest.value
        if not (isinstance(dest, ast.Constant) and dest.value is None):
            return False, None
    if not flags:
        return False, None
    if not flags[0].startswith("-"):
        return True, flags[0]  # a positional keeps its dashes
    flag = next((f for f in flags if f.startswith("--")), flags[0])
    return True, flag.lstrip("-").replace("-", "_")


def _argparse_reads(
    function: ast.FunctionDef | ast.AsyncFunctionDef, constructors: set[str]
) -> Iterator[tuple[ast.Attribute, str, set[str]]]:
    """(read, parser name, option names) for each `args.x` that the parser of this function never sets."""
    nodes = list(ast.walk(function))
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    bound: dict[str, int] = {}
    for node in nodes:
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            bound[node.id] = bound.get(node.id, 0) + 1
        elif isinstance(node, ast.arg):
            bound[node.arg] = bound.get(node.arg, 0) + 1
        elif isinstance(node, ast.Global | ast.Nonlocal):
            for name in node.names:
                bound[name] = bound.get(name, 0) + 2

    if any(isinstance(n, ast.Attribute) and n.attr == "dest" and isinstance(n.ctx, ast.Store) for n in nodes):
        return  # `action = parser.add_argument(...)` followed by `action.dest = ...` renames the option

    def assigned_name(node: ast.AST) -> str:
        """The one name that takes the value of `node`, if it is bound only once."""
        parent = parents.get(node)
        if isinstance(parent, ast.Assign) and len(parent.targets) == 1:
            target = parent.targets[0]
        elif isinstance(parent, ast.AnnAssign):
            target = parent.target
        else:
            return ""
        return target.id if isinstance(target, ast.Name) and bound[target.id] == 1 else ""

    def uses(name: str) -> list[ast.Name]:
        return [n for n in nodes if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load)]

    for node in nodes:
        if not (isinstance(node, ast.Call) and ast.unparse(node.func) in constructors):
            continue
        parser = assigned_name(node)
        if not parser or any(kw.arg in (None, "parents", "prefix_chars") for kw in node.keywords):
            continue
        options: set[str] = set()
        results: list[str] = []
        holders, known = [parser], True
        for holder in holders:  # the parser, then every argument group found on the way
            todo: list[ast.expr] = list(uses(holder))
            while todo and known:
                use = todo.pop()
                method = parents.get(use)
                call = parents.get(method) if method is not None else None
                if not (isinstance(method, ast.Attribute) and isinstance(call, ast.Call) and call.func is method):
                    known = False  # passed on, returned or stored: anything can add options
                elif method.attr not in (_PARSER_CALLS if holder == parser else _ARGPARSE_GROUPS | {"add_argument"}):
                    known = False  # subparsers, set_defaults and the like
                elif method.attr == "add_argument":
                    known, name = _argument_name(call)
                    if name:
                        options.add(name)
                elif method.attr in _ARGPARSE_GROUPS:
                    if group := assigned_name(call):
                        holders.append(group)
                    elif isinstance(parents.get(call), ast.Attribute):
                        todo.append(call)  # `parser.add_argument_group().add_argument(...)`
                    else:
                        known = False
                elif method.attr == "parse_args":
                    result = assigned_name(call)
                    if len(call.args) > 1 or any(kw.arg != "args" for kw in call.keywords):
                        known = False  # `namespace=` brings its own attributes
                    elif result:
                        results.append(result)
        if not known:
            continue
        for result in results:
            yield from _unknown_reads(function, parents, uses(result), parser, options)


def _unknown_reads(
    function: ast.AST,
    parents: dict[ast.AST, ast.AST],
    uses: list[ast.Name],
    parser: str,
    options: set[str],
) -> Iterator[tuple[ast.Attribute, str, set[str]]]:
    """The reads of the parsed arguments that no option and no assignment explains."""
    reads: list[ast.Attribute] = []
    stored: set[str] = set()
    escapes: list[int] = []  # from these lines on, other code may have added attributes
    for use in uses:
        parent = parents[use]
        if isinstance(parent, ast.Attribute) and parent.attr != "__dict__":
            if isinstance(parent.ctx, ast.Load):
                reads.append(parent)
            else:
                stored.add(parent.attr)
            continue
        asks = isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name) and parent.args[:1] == [use]
        if asks and parent.func.id in ("hasattr", "getattr"):
            name = parent.args[1] if len(parent.args) > 1 else None
            if isinstance(name, ast.Constant) and parent.func.id == "hasattr":
                stored.add(str(name.value))  # the code asks first
            continue
        if (
            isinstance(parent, ast.Compare)
            and isinstance(parent.ops[0], ast.In | ast.NotIn)
            and use in parent.comparators
            and isinstance(parent.left, ast.Constant)
        ):
            stored.add(str(parent.left.value))  # `"x" in args`
            continue
        line, node = use.lineno, parent
        while node is not function:
            if isinstance(node, ast.For | ast.AsyncFor | ast.While):
                line = node.lineno  # a later pass of the loop reads after this line
            node = parents[node]
        escapes.append(line)

    for read in reads:
        if read.attr in options or read.attr in stored or hasattr(argparse.Namespace, read.attr):
            continue
        if read.attr.startswith("__"):
            continue
        node, safe = read, True
        while node is not function and safe:
            parent = parents[node]
            if isinstance(parent, ast.Try | ast.TryStar) and node in parent.body:
                safe = not parent.handlers
            elif isinstance(parent, ast.With | ast.AsyncWith) and node in parent.body:
                safe = not any(_expects_attribute_error(item.context_expr) for item in parent.items)
            elif isinstance(parent, (*_DEFINITIONS, ast.Lambda)) and parent is not function:
                safe = not escapes  # it may run at any time
            node = parent
        if safe and (not escapes or read.lineno < min(escapes)):
            yield read, parser, options


def _argparse_problems(tree: ast.Module) -> Iterator[tuple[str, ast.Attribute, str, set[str]]]:
    constructors: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            constructors |= {f"{a.asname or a.name}.ArgumentParser" for a in node.names if a.name == "argparse"}
        elif isinstance(node, ast.ImportFrom) and node.module == "argparse" and not node.level:
            constructors |= {a.asname or a.name for a in node.names if a.name == "ArgumentParser"}
    if not constructors:
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for read, parser, options in _argparse_reads(node, constructors):
                yield node.name, read, parser, options


def bad_argparse_reads(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: an argparse option read under a name the parser never sets, which raises AttributeError."""
    if ctx.index.resolve("argparse") is not None:
        return  # a project module called `argparse`
    for m in ctx.changed_modules():
        if m.language != "python" or m.path in ctx.notebooks:
            continue
        source = _read_text(ctx, m.path, encoding="utf-8-sig")
        if not source or "argparse" not in source:
            continue
        try:
            problems = list(_argparse_problems(ast.parse(source)))
        except SyntaxError:
            continue
        if not problems:
            continue
        before: set[tuple[str, str]] = set()
        try:
            base = ast.parse((ctx.changes.base_sources.get(m.path) or "").removeprefix("\ufeff"))
            before = {(function, read.attr) for function, read, _, _ in _argparse_problems(base)}
        except SyntaxError:
            pass
        reported: set[tuple[str, str]] = set()
        for function, read, parser, options in sorted(problems, key=lambda problem: problem[1].lineno):
            key = (function, read.attr)
            # An old read counts too when this change renamed or removed the option.
            if key in reported or (key in before and not ctx.is_new_line(m, read.lineno)):
                continue
            reported.add(key)
            written = f"{ast.unparse(read.value)}.{read.attr}"
            close = did_you_mean(read.attr, options)
            listed = ", ".join(f"`{name}`" for name in sorted(options)[:8])
            hint = close or (f"`{parser}` sets: {listed}." if listed else f"`{parser}` has no options.")
            yield finding(
                "WC201",
                Severity.ERROR,
                m,
                read.lineno,
                f"`{written}`: no option of `{parser}` is stored as `{read.attr}`",
                hint,
                f"{m.name}.{function}",
            )


_ROUTE_METHODS = {"route", "get", "post", "put", "delete", "patch"}
_PATH_NAME = re.compile(r"<(?:[^<>]*:)?(\w+)>")


def _flask_apps(tree: ast.Module) -> tuple[set[str], set[str]] | None:
    """(names assigned from `Flask(...)`, names from another call but `Blueprint(...)`); None without a Flask import."""
    imports_flask, constructors, blueprints = False, set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "flask":
                    imports_flask = True
                    constructors.add(f"{alias.asname or alias.name}.Flask")
                    blueprints.add(f"{alias.asname or alias.name}.Blueprint")
        elif isinstance(node, ast.ImportFrom) and node.module == "flask" and not node.level:
            imports_flask = True
            constructors.update(a.asname or a.name for a in node.names if a.name == "Flask")
            blueprints.update(a.asname or a.name for a in node.names if a.name == "Blueprint")
    if not imports_flask:
        return None
    made = [
        (target.id, _dotted(node.value.func))
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign | ast.AnnAssign) and isinstance(node.value, ast.Call)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name)
    ]
    # flask_openapi3 and similar classes pass the path values in their own way.
    others = {name for name, call in made if call not in constructors | blueprints}
    return {name for name, call in made if call in constructors}, others


def _routes(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[tuple[ast.Call, str, str]]:
    """(decorator, receiver, path) for each route; empty when the arguments cannot be worked out."""
    routes = []
    for deco in node.decorator_list:
        if not (
            isinstance(deco, ast.Call)
            and isinstance(deco.func, ast.Attribute)
            and isinstance(deco.func.value, ast.Name)
            and deco.func.attr in _ROUTE_METHODS
        ):
            return []  # another decorator may add or take arguments
        keywords = {kw.arg: kw.value for kw in deco.keywords}
        path = deco.args[0] if deco.args else keywords.get("rule")
        if keywords.keys() & {None, "defaults", "host", "subdomain"}:
            return []
        if not (isinstance(path, ast.Constant) and isinstance(path.value, str) and path.value.startswith("/")):
            return []
        routes.append((deco, deco.func.value.id, path.value))
    return routes


def bad_flask_routes(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: a Flask route whose path and function parameters do not have the same names."""
    idx = ctx.index
    if idx.resolve("flask") is not None:
        return  # a project module called `flask`
    if idx.referencing_modules("url_value_preprocessor") or idx.referencing_modules("app_url_value_preprocessor"):
        return  # a hook that rewrites the arguments
    for m in ctx.changed_modules():
        if m.language != "python" or m.path in ctx.notebooks:
            continue
        source = _read_text(ctx, m.path, encoding="utf-8-sig")
        if not source or "flask" not in source:
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        found = _flask_apps(tree)
        if found is None:
            continue
        apps, others = found
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) or node.args.kwarg is not None:
                continue
            args = node.args
            accepted = [a.arg for a in (*args.args, *args.kwonlyargs)]
            positional = [*args.posonlyargs, *args.args]
            required = [a.arg for a in positional[: len(positional) - len(args.defaults)]]
            required += [a.arg for a, default in zip(args.kwonlyargs, args.kw_defaults, strict=True) if default is None]
            signature = range(node.lineno, max(node.body[0].lineno, node.lineno + 1))
            for deco, receiver, path in _routes(node):
                lines = [*range(deco.lineno, (deco.end_lineno or deco.lineno) + 1), *signature]
                if receiver in others or not any(ctx.is_new_line(m, n) for n in lines):
                    continue
                passed = _PATH_NAME.findall(path)
                problems = [
                    (name, f"the route `{path}` passes `{name}` to `{node.name}`, which has no such parameter")
                    for name in passed
                    if name not in accepted
                ]
                if not problems and receiver in apps:  # a blueprint prefix can fill the other parameters
                    problems = [
                        (name, f"`{node.name}` needs `{name}`, which the route `{path}` does not pass")
                        for name in required
                        if name not in passed
                    ]
                for name, message in problems:
                    hint = (
                        f"Use the same names in the path and in `{node.name}({', '.join(accepted)})` "
                        f"at {m.path}:{node.lineno}."
                    )
                    close = did_you_mean(name, accepted if name in passed else passed)
                    yield finding(
                        "WC201",
                        Severity.ERROR,
                        m,
                        deco.lineno,
                        message,
                        f"{close} {hint}" if close else hint,
                        f"{m.name}.{node.name}",
                    )


def methods_without_self(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: a method that takes no parameter at all, so `instance.method()` raises TypeError."""
    idx = ctx.index
    for m in ctx.changed_modules():
        if {"getattr", "setattr", "vars", "globals", "locals"} & m.referenced_names:
            continue  # a name looked up at run time may be a method this class never calls directly
        # A bare `total` is the class body calling it, or an alias. `Cart.total` is not bare: a class
        # used as a namespace is legal, so it is looked for as an attribute instead.
        bare = {use.name for use in m.name_loads}
        for cls in m.classes.values():
            if cls.dynamic or not _plain_mro(idx, f"{m.name}.{cls.name}"):
                continue  # a metaclass or a base we do not know may turn the name into something else
            for name, spec in cls.methods.items():
                if spec is None or name.startswith("__") or name in bare:
                    continue
                if cls.method_kinds.get(name, "instance") != "instance":
                    continue
                if spec.positional or spec.kwonly or spec.vararg or spec.varkw:
                    continue
                sym = m.symbols.get(f"{cls.name}.{name}")
                if sym is None or sym.decorators or sym.stub or not ctx.is_new_line(m, sym.line):
                    continue  # a stub is a placeholder that a subclass or a later change fills in
                if _read_on_the_class(idx, cls.name, name):
                    continue  # `Cart.total()` from this or another module: the class is used as a namespace
                yield finding(
                    "WC201",
                    Severity.ERROR,
                    m,
                    sym.line,
                    f"`{cls.name}.{name}` takes no `self`",
                    f"`{cls.name}().{name}()` raises `TypeError`, because an instance method gets the instance as its "
                    "first parameter. Add `self`, or decorate the method with `@staticmethod` if it never uses the "
                    "instance.",
                    f"{cls.name}.{name}",
                )


def _read_on_the_class(idx: ProjectIndex, cls: str, name: str) -> bool:
    """Some module may read `Cart.total` on the class itself, also as `C.total` or `cart.Cart.total`."""
    for mod in idx.modules.values():
        if name not in mod.referenced_names:
            continue
        local = {cls, *(imp.alias for imp in mod.imports if imp.name == cls)}
        if any(ref.attr == name and ref.base in local for ref in mod.attr_refs):
            return True
        if cls in mod.referenced_names and cls not in {use.name for use in mod.name_loads}:
            return True  # reached through its module
    return False


def _plain_mro(idx: ProjectIndex, fq: str) -> bool:
    """Every class up the bases is a plain project class: no metaclass, no base we cannot resolve.

    A metaclass on any ancestor can make an attribute mean something else, so the whole chain has
    to be plain before a method with no parameters is called wrong.
    """
    seen: set[str] = set()
    stack = [fq]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        for base in idx.class_bases(current):
            if base is None:
                return False
            if base.kind != "class":
                continue
            entry = idx.class_info(base.fq)
            if entry is None or entry[1].dynamic:
                return False
            stack.append(base.fq)
    return True


def _names(m: Module, written: str, target: str) -> bool:
    """`written` names `target` (`module.attribute`) through this module's imports."""
    head, _, rest = written.partition(".")
    for imp in m.imports:
        if imp.alias != head or imp.level:
            continue
        if imp.name is None:
            return f"{imp.module}.{rest}" == target
        return not rest and f"{imp.module}.{imp.name}" == target
    return False


def _replace_calls(ctx: CheckContext, m: Module) -> Iterator[tuple[CallSite, str, str]]:
    """(call, class fq, label) for `dataclasses.replace(obj, ...)` and `obj._replace(...)` on a typed `obj`."""
    idx = ctx.index
    for nc in m.name_calls:
        if nc.arg_type and nc.call.checkable and _names(m, nc.callee, "dataclasses.replace"):
            cls = idx.resolve_type(m, nc.arg_type)
            if cls is not None:
                yield nc.call, cls, f"dataclasses.replace({cls.rsplit('.', 1)[-1]}, ...)"
    for acc in m.member_accesses:
        if acc.attr == "_replace" and acc.call is not None and acc.call.checkable:
            cls = idx.resolve_type(m, acc.type_expr)
            if cls is not None and idx.lookup_member_owner(cls, "_replace") is None:  # not the class's own method
                yield acc.call, cls, f"{cls.rsplit('.', 1)[-1]}._replace(...)"


def bad_replace_calls(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: `replace`/`_replace` with keywords that are not fields of a project dataclass or NamedTuple."""
    idx = ctx.index
    for m in ctx.changed_modules():
        for call, cls, label in _replace_calls(ctx, m):
            got = idx.constructor_spec(cls)
            if got is None or got[1] != "fields" or not ctx.is_new_line(m, call.line):
                continue
            names = got[0].positional + got[0].kwonly
            # `obj` may be a subclass here (`isinstance` in a branch), so its fields count too.
            unknown = [
                k
                for k in call.kwnames
                if k not in names and all(idx.class_has_member(d, k) is False for d in idx.descendants(cls))
            ]
            if not unknown:
                continue
            hint = f"Fields: {', '.join(names)}."
            if close := did_you_mean(unknown[0], names):
                hint = f"{close} {hint}"
            yield finding("WC201", Severity.ERROR, m, call.line, f"`{label}` has no field `{unknown[0]}`", hint, cls)


def _display_spec(target: Target) -> ParamSpec:
    return bound_spec(target.spec, target.skip_first)


def _method_kind(module: Module, qual: str) -> str:
    cls_name, sep, name = qual.partition(".")
    if not sep:
        return ""
    info = module.classes.get(cls_name)
    return info.method_kinds.get(name, "") if info is not None else ""


def _changed_signatures(ctx: CheckContext) -> dict[str, tuple[ParamSpec, Symbol, str]]:
    """fq of every callable whose parameters or method kind changed -> (old spec, new symbol, old kind)."""
    out: dict[str, tuple[ParamSpec, Symbol, str]] = {}
    method_kinds = {"instance", "class", "static"}
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if base is None:
            continue
        for qual, sym in m.symbols.items():
            old = base.symbols.get(qual)
            if old is None or old.params is None or sym.params is None:
                continue
            old_kind, new_kind = _method_kind(base, qual), _method_kind(m, qual)
            kind_changed = old_kind in method_kinds and new_kind in method_kinds and old_kind != new_kind
            if old.params == sym.params and not kind_changed:
                continue
            out[f"{m.name}.{qual}"] = (old.params, sym, old_kind)
    return out


def _changed_properties(ctx: CheckContext) -> dict[str, tuple[Symbol, ParamSpec | None, str]]:
    """Only methods converted into a known non-callable property."""
    changed: dict[str, tuple[Symbol, ParamSpec | None, str]] = {}
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if (base and base.parse_error) or "property" in m.top_bound or m.has_star_import:
            continue
        for cls, info in m.classes.items():
            if info.dynamic or "property" in info.own_members():
                continue
            old_info = base.classes.get(cls) if base else None
            for name, kind in info.method_kinds.items():
                if kind != "property":
                    continue
                old_kind = old_info.method_kinds.get(name, "") if old_info else ""
                # Newly introduced properties are a separate WC201 concern; WC202
                # detects changed method contracts, not pre-existing or new properties.
                if old_kind not in ("instance", "class", "static"):
                    continue
                sym = m.symbols.get(f"{cls}.{name}")
                if sym is None or not sym.property_value or name in info.class_attrs or name in info.instance_attrs:
                    continue
                if sym.property_value != "literal" and (
                    sym.property_value in m.top_bound or sym.property_value in info.own_members()
                ):
                    continue
                old_spec = old_info.methods.get(name) if old_info else None
                old_sym = base.symbols.get(f"{cls}.{name}")
                if old_spec is None or old_sym is None or not _signature_trusted(old_sym, base):
                    continue
                changed[f"{m.name}.{cls}.{name}"] = sym, old_spec, old_kind
    return changed


def _static_member_owner(idx: ProjectIndex, cls: str, name: str, kinds: tuple[str, ...]) -> str | None:
    """Resolve a member only through known, non-dynamic single inheritance."""
    seen: set[str] = set()
    owner = None
    while cls not in seen:
        seen.add(cls)
        entry = idx.class_info(cls)
        if entry is None:
            return None
        _, info = entry
        bases = idx.class_bases(cls)
        if info.dynamic or len(bases) > 1:
            return None
        if owner is None and name in info.own_members():
            if info.method_kinds.get(name) not in kinds or name in info.class_attrs or name in info.instance_attrs:
                return None
            owner = cls
        if not bases:
            return owner
        parent = bases[0]
        if parent is None or parent.kind != "class":
            return None
        cls = parent.fq
    return None


def _known_dispatch_owner(idx: ProjectIndex, cls: str, name: str, kinds: tuple[str, ...]) -> str | None:
    owner = _static_member_owner(idx, cls, name, kinds)
    if owner and all(_static_member_owner(idx, d, name, kinds) == owner for d in idx.descendants(cls)):
        return owner
    return None


def _property_calls(ctx: CheckContext) -> Iterator[Finding]:
    """Report calls to newly non-callable properties, leaving unknown dispatch alone."""
    changed = _changed_properties(ctx)
    if not changed:
        return
    idx = ctx.index
    wanted = {fq.rsplit(".", 1)[-1] for fq in changed}
    owners: dict[tuple[str, str], str | None] = {}
    for m in idx.every_module():
        if m.parse_error:
            continue
        for acc in m.member_accesses:
            if acc.attr not in wanted or acc.call is None or not acc.call.checkable:
                continue
            cls = idx.resolve_type(m, acc.type_expr)
            if cls is None:
                continue
            # A typed receiver can be a subclass; only report where dispatch is known.
            key = (cls, acc.attr)
            if key not in owners:
                owners[key] = _known_dispatch_owner(idx, cls, acc.attr, ("property",))
            owner = owners[key]
            fq = f"{owner}.{acc.attr}"
            if fq not in changed:
                continue
            sym, old_spec, old_kind = changed[fq]
            if not ctx.is_new_line(m, acc.call.line) and (
                old_spec is None
                or old_spec.bind_error(acc.call.nargs, acc.call.kwnames, skip_first=old_kind in ("instance", "class"))
                is not None
            ):
                continue
            label = sym.qualname
            yield finding(
                "WC202",
                Severity.ERROR,
                m,
                acc.call.line,
                f"`{label}` is now a property, not a callable method",
                f"Access `{label}` without parentheses (defined at {sym.path}:{sym.line}).",
                fq,
            )


_METHOD_KINDS = ("instance", "static", "class")
# `MemberAccess.value_use` kinds that test a value, which a method object never answers.
_TEST_USES = ("if", "while", "<", "<=", ">", ">=", "==")


def _former_properties(ctx: CheckContext) -> dict[str, tuple[Symbol, bool]]:
    """Methods which were definitely ordinary properties in the base revision."""
    out: dict[str, tuple[Symbol, bool]] = {}
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if not base or base.parse_error or base.has_star_import or "property" in base.top_bound:
            continue
        for cls, info in m.classes.items():
            old_info = base.classes.get(cls)
            if not old_info or old_info.dynamic or info.dynamic or "property" in old_info.own_members():
                continue
            for name, kind in info.method_kinds.items():
                if kind not in _METHOD_KINDS or old_info.method_kinds.get(name) != "property":
                    continue
                old, sym = base.symbols.get(f"{cls}.{name}"), m.symbols.get(f"{cls}.{name}")
                if not old or old.decorators != ["property"] or not sym or not sym.params:
                    continue
                if (
                    not old.params
                    or old.params.bind_error(1, [])
                    or sym.decorators not in ([], ["classmethod"], ["staticmethod"])
                ):
                    continue
                if any(d in m.top_bound or d in info.own_members() or m.has_star_import for d in sym.decorators):
                    continue
                if (
                    name in old_info.class_attrs
                    or name in old_info.instance_attrs
                    or name in ctx.index.foreign_attr_stores
                ):
                    continue
                value = old.property_value
                non_callable = bool(value) and (
                    value == "literal" or value not in base.top_bound | old_info.own_members()
                )
                out[f"{m.name}.{cls}.{name}"] = sym, non_callable
    return out


def _before_index(ctx: CheckContext) -> ProjectIndex:
    """Resolve old receivers against the old classes/imports, reusing the modules already parsed."""
    idx = ctx.index
    before = ProjectIndex(root=idx.root, config=idx.config, source_roots=idx.source_roots)
    modules = {m.path: m for m in idx.every_module() if m.path not in ctx.base_modules}
    modules.update((m.path, m) for m in ctx.base_modules.values() if m is not None)
    for path, mod in sorted(modules.items()):
        if not mod.importable:
            before.scripts[path] = mod
        else:
            before.by_path[path] = mod
            existing = before.modules.get(mod.name)
            if existing is None or (existing.is_test and not mod.is_test):
                before.modules[mod.name] = mod
    return before


def _former_property_reads(ctx: CheckContext) -> Iterator[Finding]:
    changed = _former_properties(ctx)
    if not changed:
        return
    idx = ctx.index
    names = {fq.rsplit(".", 1)[-1] for fq in changed}
    owners: dict[tuple[str, str], str | None] = {}
    old_owners: dict[tuple[str, str], str | None] = {}
    before = _before_index(ctx)

    def old_owner(module: Module, typ: str, name: str) -> str | None:
        cls = before.resolve_type(module, typ)
        if cls is None:
            return None
        key = (cls, name)
        if key not in old_owners:
            old_owners[key] = _known_dispatch_owner(before, cls, name, ("property",))
        return old_owners[key]

    for m in idx.every_module():
        old = ctx.base_modules.get(m.path, m)
        if m.parse_error or not old or old.parse_error:
            continue
        # A read line can be unchanged even when a parameter annotation or import changed.
        # Ambiguous old receivers are safe only if *all* dispatch to the same old property.
        old_types: dict[tuple[str, str, str], set[str]] = {}
        if old is not m:
            for previous in old.member_accesses:
                if previous.attr in names and previous.value_use:
                    key = (previous.receiver, previous.attr, previous.value_use[0])
                    old_types.setdefault(key, set()).add(previous.type_expr)
        for acc in m.member_accesses:
            if acc.attr not in names or not acc.value_use or acc.value_use[0] in _TEST_USES:
                continue
            kind, start, end = acc.value_use
            if ctx.changes.touches(m.path, start, end):
                continue
            cls = idx.resolve_type(m, acc.type_expr)
            if cls is None:
                continue
            if acc.type_expr.startswith("@class:") and any(
                "classmethod" in s.decorators and s.line <= acc.line <= s.end_line for s in m.symbols.values()
            ):
                continue  # cls.member accesses the class, not a property value on an instance
            key = (cls, acc.attr)
            if key not in owners:
                owners[key] = _known_dispatch_owner(idx, cls, acc.attr, _METHOD_KINDS)
            fq = f"{owners[key]}.{acc.attr}"
            if fq not in changed:
                continue
            types = old_types.get((acc.receiver, acc.attr, kind), set()) if old is not m else {acc.type_expr}
            if not types:
                continue
            if any(old_owner(old, typ, acc.attr) != owners[key] for typ in types):
                continue
            sym, non_callable = changed[fq]
            if kind == "result" and not non_callable:
                continue  # forwarding a callable (or an unknown value) can still be correct
            spec = bound_spec(sym.params, "staticmethod" not in sym.decorators)
            yield finding(
                "WC202",
                Severity.ERROR,
                m,
                acc.line,
                f"`{sym.qualname}` changed from a property to a method; this reads the method instead of its value",
                f"Call the method to obtain its value. New signature: {signature_hint(sym.qualname, spec, sym)}.",
                fq,
            )


def _swapped_arguments(target: Target, call: CallSite, old: ParamSpec) -> list[tuple[str, str]]:
    """(meant for, now goes to) for positional arguments that reordered parameters send elsewhere."""
    new = target.spec.positional
    common = set(old.positional) & set(new)
    if [n for n in old.positional if n in common] == [n for n in new if n in common]:
        return []  # same order: parameters were only renamed, added or removed
    start = 1 if target.skip_first else 0
    passed = zip(old.positional[start : start + call.nargs], new[start:], strict=False)
    moved = [(was, now) for was, now in passed if was != now and was in common]
    return moved if len(moved) >= 2 else []


def _swap_finding(m: Module, call: CallSite, target: Target, moved: list[tuple[str, str]], new_sym: Symbol) -> Finding:
    keywords = target.spec.positional[target.spec.posonly :]
    if all(was in keywords for was, _ in moved):
        fix = f"Pass them by keyword ({', '.join(f'`{was}=`' for was, _ in moved)}), or reorder the arguments."
    else:
        fix = "Reorder the arguments."
    return finding(
        "WC202",
        Severity.WARNING,
        m,
        call.line,
        f"this call to `{target.label}` passes arguments in the old order: "
        + ", ".join(f"the one for `{was}` now goes to `{now}`" for was, now in moved),
        f"{fix} New signature: {signature_hint(target.label, _display_spec(target), new_sym)}",
        target.fq,
    )


def _uncalled_methods(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: a new condition or comparison that uses a method without calling it."""
    idx = ctx.index
    patched: set[str] | None = None
    for m in ctx.changed_modules():
        for acc in m.member_accesses:
            if not acc.value_use or acc.value_use[0] not in _TEST_USES or not ctx.is_new_line(m, acc.line):
                continue
            cls = idx.resolve_type(m, acc.type_expr)
            # "" is nobody's member, so only a fully known class and ancestry answers False.
            if cls is None or acc.via_property or idx.class_has_member(cls, "") is not False:
                continue
            owner = _known_dispatch_owner(idx, cls, acc.attr, _METHOD_KINDS)
            if owner is None or acc.attr in idx.foreign_attr_stores:
                continue
            infos = [idx.class_info(fq)[1] for fq in (cls, *_ancestors(idx, cls))]  # type: ignore[index]
            # `self.x = ...` in a base hides the method, and a Protocol's implementation may use a plain attribute.
            if any(
                acc.attr in info.instance_attrs or any(b.split("[")[0].endswith("Protocol") for b in info.bases)
                for info in infos
            ):
                continue
            if patched is None:
                patched = {p.target.rsplit(".", 1)[-1] for mod in idx.every_module() for p in mod.patch_targets}
            o_mod, info = idx.class_info(owner)  # type: ignore[misc]
            sym = o_mod.symbols.get(f"{info.name}.{acc.attr}")
            # A test may patch it by a dotted string, which `patch_targets` does not keep for `monkeypatch`.
            if acc.attr in patched or (m.is_test and acc.attr in m.string_refs):
                continue
            if sym is None or sym.decorators not in ([], ["classmethod"], ["staticmethod"]):
                continue
            op = acc.value_use[0]
            if op in ("if", "while"):
                effect = f"the `{op}` condition is always true"
            elif op == "==":
                effect = "`==` is always False"
            else:
                effect = f"`{op}` raises TypeError"
            spec = bound_spec(sym.params, "staticmethod" not in sym.decorators)
            yield finding(
                "WC201",
                Severity.ERROR,
                m,
                acc.line,
                f"`{acc.receiver}.{acc.attr}` is a method that is not called, so {effect}",
                f"Call it. Signature: {signature_hint(sym.qualname, spec, sym)}",
                f"{owner}.{acc.attr}",
            )


def _unawaited_calls(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: a new call of an `async` function whose coroutine is dropped or used as the result."""
    idx = ctx.index
    for m in ctx.changed_modules():
        if m.language != "python":
            continue
        calls = [(nc.callee.rsplit(".", 1)[-1], nc.call) for nc in m.name_calls]
        calls += [(acc.attr, acc.call) for acc in m.member_accesses if acc.call is not None]
        names = {name for name, call in calls if call.result_use == "value" and ctx.is_new_line(m, call.line)}
        if not names:
            continue
        # A test may have put a plain function in the place of the `async` one.
        patched = {p.target.rsplit(".", 1)[-1] for p in m.patch_targets} if m.is_test else set()
        for call, target, cls in _calls_of(ctx, m, names):
            if call.result_use != "value" or call.expects_error or not ctx.is_new_line(m, call.line):
                continue
            sym = target.sym
            if sym is None or sym.call_result != "coroutine" or sym.type_checking:
                continue
            # `@asynccontextmanager` and unknown decorators give something other than a coroutine.
            if not set(sym.decorators) <= SIGNATURE_PRESERVING_DECORATORS:
                continue
            if sym.name in patched or sym.name in idx.foreign_attr_stores:
                continue
            if target.is_method:
                info = idx.class_info(target.fq.rpartition(".")[0])
                if info is None or sym.name in info[1].class_attrs | info[1].instance_attrs:
                    continue  # `load = sync(load)` in the class body, or `self.load = ...`
                if cls and _may_dispatch_elsewhere(idx, cls, sym.name, sym.call_result):
                    continue
            yield finding(
                "WC201",
                Severity.ERROR,
                m,
                call.line,
                f"`{target.label}` is async ({sym.path}:{sym.line}), but this call does not await it",
                f"Write `await {target.label}(...)`; outside an async function, `asyncio.run({target.label}(...))`.",
                target.fq,
            )


def _async_changes(ctx: CheckContext) -> dict[str, Symbol]:
    """fq of every callable that became async, or stopped being async -> its new symbol."""
    out: dict[str, Symbol] = {}
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if base is None or base.parse_error:
            continue
        for qual, sym in m.symbols.items():
            old = base.symbols.get(qual)
            if old is None or old.params is None or sym.params is None:
                continue
            became_async = sym.call_result == "coroutine" and old.call_result in ("value", "")
            no_longer = sym.call_result == "value" and old.call_result == "coroutine" and _signature_trusted(old)
            if became_async or no_longer:
                out[f"{m.name}.{qual}"] = sym
    return out


def _may_dispatch_elsewhere(idx: ProjectIndex, cls: str, name: str, call_result: str) -> bool:
    """An object of class `cls` may have another `name`: one that a subclass defines or that is set from outside."""
    if name in idx.foreign_attr_stores:
        return True
    for child in idx.descendants(cls):
        mod, info = idx.class_info(child)  # type: ignore[misc]
        if name in info.own_members():
            sym = mod.symbols.get(f"{info.name}.{name}")
            if sym is None or sym.call_result != call_result:
                return True
    return False


def _calls_of(ctx: CheckContext, m: Module, names: set[str]) -> Iterator[tuple[CallSite, Target, str]]:
    """(call, target, class of the receiver or "") for every call of these names, whatever its arguments."""
    idx = ctx.index
    aliases = {imp.alias for imp in m.imports if imp.name in names}  # `from app.store import load as fetch`
    for nc in m.name_calls:
        known = nc.callee in aliases or nc.callee.rsplit(".", 1)[-1] in names
        if known and (target := resolve_name_call(idx, m, nc.callee)):
            yield nc.call, target, ""
    for acc in m.member_accesses:
        if acc.call is None or acc.attr not in names:
            continue
        cls = idx.resolve_type(m, acc.type_expr)
        if cls is not None and (target := _method_target(idx, cls, acc.attr, via_instance=True)):
            yield acc.call, target, cls


def _async_callers(ctx: CheckContext) -> Iterator[Finding]:
    """Old calls that do not await a function that became async, or await one that no longer is."""
    changed = _async_changes(ctx)
    if not changed:
        return
    wanted = {fq.rsplit(".", 1)[-1] for fq in changed}
    for m in ctx.index.every_module():
        if m.parse_error:
            continue
        for call, target, cls in _calls_of(ctx, m, wanted):
            sym = changed.get(target.fq)
            if sym is None or call.expects_error or ctx.is_new_line(m, call.line):
                continue
            wrong_use = "value" if sym.call_result == "coroutine" else "await"
            if call.result_use != wrong_use:
                continue
            if cls and _may_dispatch_elsewhere(ctx.index, cls, sym.name, sym.call_result):
                continue
            where = f"({sym.path}:{sym.line})"
            if wrong_use == "value":
                message = f"`{target.label}` is now async {where}, but this call does not await it"
                hint = (
                    f"Write `await {target.label}(...)`; outside an async function, `asyncio.run({target.label}(...))`. "
                    "Or keep it a plain function."
                )
            else:
                message = f"`{target.label}` is no longer async {where}, but this call still awaits it"
                hint = "Remove the `await`, or keep it an `async def`."
            yield finding("WC202", Severity.ERROR, m, call.line, message, hint, target.fq)


_CONTEXT_DECORATORS = {"with": "contextlib.contextmanager", "async with": "contextlib.asynccontextmanager"}


def _lost_context_managers(ctx: CheckContext) -> dict[str, tuple[Symbol, str, str]]:
    """fq -> (new symbol, statement that worked, decorator as written) for a bare generator that was a manager."""
    out: dict[str, tuple[Symbol, str, str]] = {}
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if base is None or _BINDS_BY_STRING & m.referenced_names:
            continue
        for qual, sym in m.symbols.items():
            old = base.symbols.get(qual)
            # Any other decorator may turn the generator back into a context manager.
            if old is None or not sym.is_generator or not set(sym.decorators) <= {"staticmethod", "classmethod"}:
                continue
            cls, _, name = qual.rpartition(".")
            if cls and (
                name in ctx.index.foreign_attr_stores
                or _known_dispatch_owner(ctx.index, f"{m.name}.{cls}", name, _METHOD_KINDS) is None
            ):
                continue
            for statement, decorator in _CONTEXT_DECORATORS.items():
                for written in old.decorators:
                    if _names(base, written, decorator):
                        out[f"{m.name}.{qual}"] = sym, statement, written
    return out


def _lost_context_manager_uses(ctx: CheckContext) -> Iterator[Finding]:
    changed = _lost_context_managers(ctx)
    if not changed:
        return
    names = {fq.rsplit(".", 1)[-1] for fq in changed}
    for m in ctx.index.every_module():
        if m.parse_error:
            continue
        written = names | {imp.alias for imp in m.imports if imp.name in names}  # `import session as s`
        for call, target in _call_targets_filtered(ctx, m, written, any_arguments=True):
            if target.fq not in changed or ctx.is_new_line(m, call.line):
                continue
            sym, statement, decorator = changed[target.fq]
            if call.with_statement != statement:
                continue
            yield finding(
                "WC202",
                Severity.ERROR,
                m,
                call.line,
                f"`{target.label}` lost `@{decorator}`, so this `{statement}` raises TypeError",
                f"Put `@{decorator}` back, or change this `{statement}`. Now: "
                f"{signature_hint(target.label, _display_spec(target), sym)}",
                target.fq,
            )


def _new_generators(ctx: CheckContext) -> dict[str, Symbol]:
    """fq -> new symbol of every function that returned its result before and has a `yield` now."""
    out: dict[str, Symbol] = {}
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if base is None or _BINDS_BY_STRING & m.referenced_names:
            continue
        for qual, sym in m.symbols.items():
            old = base.symbols.get(qual)
            if old is None or old.kind not in ("function", "method") or old.is_generator or not sym.is_generator:
                continue
            # Any other decorator may turn the generator into something with a length.
            if not {*old.decorators, *sym.decorators} <= {"staticmethod", "classmethod"}:
                continue
            if old.call_result == "coroutine" or old.stub or old.returns_only_none:
                continue  # `len()` of the old result failed already
            out[f"{m.name}.{qual}"] = sym
    return out


def _generator_callers(ctx: CheckContext) -> Iterator[Finding]:
    """Old `len(load())` and `load()[0]` on a function that now returns a generator."""
    changed = _new_generators(ctx)
    if not changed:
        return
    idx = ctx.index
    wanted = {sym.name for sym in changed.values()}
    for m in idx.every_module():
        if m.parse_error:
            continue
        for call, target, cls in _calls_of(ctx, m, wanted):
            sym = changed.get(target.fq)
            if sym is None or not call.sequence_use or call.expects_error or ctx.is_new_line(m, call.line):
                continue
            if sym.name in idx.foreign_attr_stores:
                continue  # it may be replaced from outside
            if target.is_method:
                owner = target.fq.rpartition(".")[0]
                if _known_dispatch_owner(idx, cls or owner, sym.name, _METHOD_KINDS) != owner:
                    continue
            fix = "[x async for x in ...]" if sym.call_result == "async generator" else "list(...)"
            yield finding(
                "WC202",
                Severity.ERROR,
                m,
                call.line,
                f"`{target.label}` now has a `yield` ({sym.path}:{sym.line}), so `{call.sequence_use}` "
                "on its result raises TypeError",
                f"Collect the items first with `{fix}` around this call, or return them from "
                f"`{target.label}` without `yield`.",
                target.fq,
            )


def _lost_return_values(ctx: CheckContext) -> dict[str, Symbol]:
    """fq -> new symbol of every function that always returned a value before and never does now."""
    out: dict[str, Symbol] = {}
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if base is None or _BINDS_BY_STRING & m.referenced_names:
            continue
        for qual, sym in m.symbols.items():
            old = base.symbols.get(qual)
            if old is None or old.kind not in ("function", "method"):
                continue
            if old.return_kind != "value" or sym.return_kind != "none":
                continue
            # Any other decorator may give the caller something else than what the body returns.
            if {*old.decorators, *sym.decorators} <= {"staticmethod", "classmethod"}:
                out[f"{m.name}.{qual}"] = sym
    return out


_NONE_USES = {
    "len()": "passes it to `len()`",
    "[...]": "subscripts it",
    "subscript": "subscripts it",
    "attribute": "reads an attribute of it",
    "iteration": "iterates over it",
}


def _lost_return_callers(ctx: CheckContext) -> Iterator[Finding]:
    """Old calls that use the result of a function which no longer returns one."""
    changed = _lost_return_values(ctx)
    if not changed:
        return
    idx = ctx.index
    wanted = {sym.name for sym in changed.values()}
    for m in idx.every_module():
        if m.parse_error or m.is_test:  # a test may patch the function, and fails by itself if not
            continue
        for call, target, cls in _calls_of(ctx, m, wanted):
            sym = changed.get(target.fq)
            if sym is None or call.expects_error or ctx.is_new_line(m, call.line):
                continue
            if sym.name in idx.foreign_attr_stores:
                continue  # it may be replaced from outside
            if target.is_method:
                owner = target.fq.rpartition(".")[0]
                if _known_dispatch_owner(idx, cls or owner, sym.name, _METHOD_KINDS) != owner:
                    continue
            uses = [(call.sequence_use, call.line)] if call.sequence_use else []
            # A newly written use of a plain `None` function is already a WC201 finding.
            uses += [
                (kind, line)
                for kind, line in call.none_result_uses
                if not (sym.returns_only_none and ctx.is_new_line(m, line))
            ]
            if not uses:
                continue
            kind, line = uses[0]
            yield finding(
                "WC202",
                Severity.ERROR,
                m,
                line,
                f"`{target.label}` no longer returns a value ({sym.path}:{sym.line}), but this code {_NONE_USES[kind]}",
                f"Return the value from `{target.label}` again, or change this caller.",
                target.fq,
            )


def _abstract_methods(m: Module, cls: str) -> dict[str, Symbol]:
    return {
        sym.name: sym
        for name in m.classes[cls].methods
        if (sym := m.symbols.get(f"{cls}.{name}")) is not None
        and any(
            _names(m, decorator, target)
            for decorator in sym.decorators
            for target in ("abc.abstractmethod", "abc.abstractproperty")
        )
    }


@dataclass
class _AbstractContract:
    has_abc: bool
    linearization: list[str]
    required: dict[str, Symbol]


def _abstract_contract(
    idx: ProjectIndex, cls: str, cache: dict[str, _AbstractContract | None]
) -> _AbstractContract | None:
    """Find the outstanding abstract methods under a statically known ABC hierarchy."""
    if cls in cache:
        return cache[cls]
    cache[cls] = None  # an inheritance cycle has no usable contract
    entry = idx.class_info(cls)
    if entry is None:
        return None
    m, info = entry
    if info.dynamic or "__new__" in info.methods or "__abstractmethods__" in info.class_attrs:
        return None

    has_abc = False
    parents: list[str] = []
    contracts: list[_AbstractContract] = []
    for written in info.bases:
        base = written.split("[", 1)[0]
        if _names(m, base, "abc.ABC"):
            has_abc = True
            continue
        if base == "object" and base not in m.top_bound:
            continue
        ref = idx.resolve_dotted(m, base)
        if ref is None or ref.kind != "class":
            return None
        parent = _abstract_contract(idx, ref.fq, cache)
        if parent is None:
            return None
        parents.append(ref.fq)
        contracts.append(parent)
        has_abc |= parent.has_abc

    # C3 lookup keeps a base's implementation ahead of its own ancestors, including diamonds.
    remaining = [parent.linearization.copy() for parent in contracts] + [parents]
    mro = [cls]
    while remaining := [row for row in remaining if row]:
        head = next((row[0] for row in remaining if all(row[0] not in other[1:] for other in remaining)), None)
        if head is None:
            return None
        mro.append(head)
        for row in remaining:
            if row[0] == head:
                row.pop(0)

    required = _abstract_methods(m, info.name) if has_abc else {}
    inherited = {name for parent in contracts for name in parent.required}
    for name in inherited - required.keys():
        for ancestor in mro:
            owner_mod, owner = idx.classes[ancestor]
            if name in owner.class_attrs:
                break
            if name in owner.methods:
                if abstract := _abstract_methods(owner_mod, owner.name).get(name):
                    required[name] = abstract
                break
    contract = _AbstractContract(has_abc, mro, required)
    cache[cls] = contract
    return contract


def _broken_abstract_constructors(ctx: CheckContext) -> Iterator[Finding]:
    """Report instantiated subclasses made abstract by a changed base class."""
    added: set[str] = set()
    descendants: set[str] = set()
    idx = ctx.index
    cache: dict[str, _AbstractContract | None] = {}
    for m in ctx.changed_modules(importable_only=True):
        base = ctx.base_modules.get(m.path)
        if base is None:
            continue
        for name in m.classes.keys() & base.classes.keys():
            new_methods = _abstract_methods(m, name)
            if not new_methods:
                continue
            owner = f"{m.name}.{name}"
            contract = _abstract_contract(idx, owner, cache)
            if contract is None or not contract.has_abc:
                continue
            methods = new_methods.keys() - _abstract_methods(base, name).keys()
            if methods:
                added.update(f"{owner}.{method}" for method in methods)
                descendants.update(idx.descendants(owner))
    if not added:
        return

    before = _before_index(ctx)
    old_cache: dict[str, _AbstractContract | None] = {}
    checked: set[str] = set()
    for caller in idx.every_module():
        if caller.parse_error:
            continue
        for nc in caller.name_calls:
            if nc.call.expects_error:
                continue
            ref = idx.resolve_dotted(caller, nc.callee)
            if ref is None or ref.kind != "class" or ref.fq not in descendants or ref.fq in checked:
                continue
            checked.add(ref.fq)
            current = _abstract_contract(idx, ref.fq, cache)
            if current is None or not current.required:
                continue
            missing = [
                sym
                for sym in current.required.values()
                if (fq := f"{sym.module}.{sym.qualname}") in added and fq.rsplit(".", 1)[0] != ref.fq
            ]
            if len(missing) != len(current.required):
                continue
            old = _abstract_contract(before, ref.fq, old_cache)
            if old is None or old.required:
                continue
            m, info = idx.classes[ref.fq]
            for method in sorted(missing, key=lambda sym: sym.name):
                yield finding(
                    "WC202",
                    Severity.ERROR,
                    m,
                    info.line,
                    f"`{info.name}` is instantiated at {caller.path}:{nc.call.line} but lacks "
                    f"the new abstract method `{method.qualname}`",
                    f"Implement `{method.name}` on `{info.name}` to satisfy {method.path}:{method.line}.",
                    ref.fq,
                )


def _is_plain_literal_expr(node: ast.expr) -> bool:
    """True when an expression definitely produces a non-callable plain value."""
    if isinstance(node, (ast.Constant, ast.JoinedStr)):
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_plain_literal_expr(elt) for elt in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            k is not None and _is_plain_literal_expr(k) and _is_plain_literal_expr(v)
            for k, v in zip(node.keys, node.values, strict=True)
        )
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Invert, ast.Not)):
        return _is_plain_literal_expr(node.operand)
    if isinstance(node, ast.BinOp):
        return _is_plain_literal_expr(node.left) and _is_plain_literal_expr(node.right)
    return False


def _plain_literal_bindings(source: str | None) -> set[str]:
    """Top-level names assigned exactly once to a definitely non-callable literal."""
    if source is None:
        return set()
    try:
        tree = ast.parse(source.removeprefix("\ufeff"))
    except SyntaxError:
        return set()
    counts: Counter[str] = Counter()
    literals: dict[str, bool] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    counts[target.id] += 1
                    literals[target.id] = _is_plain_literal_expr(stmt.value)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            counts[stmt.target.id] += 1
            literals[stmt.target.id] = _is_plain_literal_expr(stmt.value)
        else:
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Name) and not isinstance(sub.ctx, ast.Load):
                    counts[sub.id] += 1
    return {name for name, is_lit in literals.items() if is_lit and counts[name] == 1}


def _handlers_catch_type_error(handlers: list[ast.ExceptHandler]) -> bool:
    """True when any handler catches TypeError, Exception, BaseException or everything (single or tuple)."""
    caught = {"TypeError", "Exception", "BaseException"}
    for h in handlers:
        t = h.type
        if t is None or (isinstance(t, ast.Name) and t.id in caught):
            return True
        if isinstance(t, ast.Tuple) and any(isinstance(elt, ast.Name) and elt.id in caught for elt in t.elts):
            return True
    return False


def _with_expects_type_error(items: list[ast.withitem]) -> bool:
    """True for `with pytest.raises(TypeError)`, `assertRaises(TypeError)` and `suppress(TypeError)`."""
    caught = {"TypeError", "Exception", "BaseException"}
    for item in items:
        expr = item.context_expr
        if not isinstance(expr, ast.Call):
            continue
        name = _dotted(expr.func) or ""
        if name.rsplit(".", 1)[-1] not in {"raises", "assertRaises", "assertRaisesRegex", "suppress"}:
            continue
        for arg in expr.args:
            if isinstance(arg, ast.Name) and arg.id in caught:
                return True
            if isinstance(arg, ast.Tuple) and any(isinstance(e, ast.Name) and e.id in caught for e in arg.elts):
                return True
    return False


def _names_with_unknown_use(m: Module, tree: ast.Module) -> set[str]:
    """Names that a module tests with `callable` or `isinstance`, patches, or binds again outside functions.

    Which value they hold at one place depends on the program flow, so their uses stay silent.
    """
    names = {p.target.rsplit(".", 1)[-1] for p in m.patch_targets}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args and _dotted(node.func) in ("callable", "isinstance"):
            names.add(_dotted(node.args[0]) or "")
    scopes = [tree.body, *(node.body for node in ast.walk(tree) if isinstance(node, ast.ClassDef))]
    return names | {name for body in scopes for name in _scope_bindings(body)}


def _scope_bindings(body: list[ast.stmt]) -> set[str]:
    """Names that a scope binds by assignment, loop, `match` pattern or `except ... as`."""
    names: set[str] = set()
    for node in _walk_own(body):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            names.add(node.id)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar, ast.ExceptHandler)) and node.name:
            names.add(node.name)
    return names


def _guarded_call_lines(tree: ast.Module) -> set[tuple[int, str]]:
    """Call `(line, callee)` whose TypeError the code expects."""
    guarded: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if (isinstance(node, (ast.Try, ast.TryStar)) and _handlers_catch_type_error(node.handlers)) or (
            isinstance(node, (ast.With, ast.AsyncWith)) and _with_expects_type_error(node.items)
        ):
            for stmt in node.body:
                guarded |= {(c.lineno, _dotted(c.func) or "") for c in ast.walk(stmt) if isinstance(c, ast.Call)}
    return guarded


def _conditionally_defined_names(source: str | None) -> set[str]:
    """Top-level names defined inside `if`/`try`/`match` branches where either branch may run."""
    if source is None:
        return set()
    try:
        tree = ast.parse(source.removeprefix("\ufeff"))
    except SyntaxError:
        return set()
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, (ast.If, ast.Try, ast.TryStar, ast.Match)):
            for sub in ast.walk(stmt):
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.add(sub.name)
                elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    names.add(sub.id)
    return names


def _comp_target_names(target: ast.AST) -> set[str]:
    return {sub.id for sub in ast.walk(target) if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store)}


def _non_call_value_use(node: ast.AST, parent: ast.AST | None) -> str | None:
    """Short label when `node` is used as a value that fails or breaks for a function."""
    if isinstance(parent, ast.BinOp) and (parent.left is node or parent.right is node):
        if (
            isinstance(parent.op, ast.Mod)
            and parent.right is node
            and not (isinstance(parent.left, ast.Constant) and isinstance(parent.left.value, (int, float)))
        ):
            return None  # the left side may be a format string
        return "arithmetic/binary operator"
    if isinstance(parent, ast.UnaryOp) and parent.operand is node and not isinstance(parent.op, ast.Not):
        return "unary operator"
    if isinstance(parent, ast.AugAssign) and parent.value is node:
        return "augmented assignment"
    if isinstance(parent, ast.Compare):
        operands = [parent.left, *parent.comparators]
        ordered = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
        for i, op in enumerate(parent.ops):
            # `LIMIT in rows` works with a function, `x in LIMIT` does not.
            if (isinstance(op, ordered) and node in operands[i : i + 2]) or (
                isinstance(op, (ast.In, ast.NotIn)) and operands[i + 1] is node
            ):
                return "comparison"
    if isinstance(parent, ast.Subscript) and parent.value is node:
        return "subscripting"
    if isinstance(parent, (ast.For, ast.AsyncFor, ast.comprehension)) and parent.iter is node:
        return "iteration"
    return None


def _visit_value_uses(
    ctx: CheckContext,
    m: Module,
    node: ast.AST,
    parent: ast.AST | None,
    local_bound: frozenset[str],
    tried: bool,
    to_func: dict[str, Symbol],
    names: set[str],
    reported: set[tuple[int, str]],
) -> Iterator[Finding]:
    idx = ctx.index
    if isinstance(node, (ast.Try, ast.TryStar)) and _handlers_catch_type_error(node.handlers):
        for stmt in node.body:
            yield from _visit_value_uses(ctx, m, stmt, node, local_bound, True, to_func, names, reported)
        for other in (*node.handlers, *node.orelse, *node.finalbody):
            yield from _visit_value_uses(ctx, m, other, node, local_bound, tried, to_func, names, reported)
        return

    if isinstance(node, (ast.With, ast.AsyncWith)) and _with_expects_type_error(node.items):
        for item in node.items:
            yield from _visit_value_uses(ctx, m, item, node, local_bound, tried, to_func, names, reported)
        for stmt in node.body:
            yield from _visit_value_uses(ctx, m, stmt, node, local_bound, True, to_func, names, reported)
        return

    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        comp_bound = set(local_bound)
        for gen in node.generators:
            yield from _visit_value_uses(ctx, m, gen.iter, gen, frozenset(comp_bound), tried, to_func, names, reported)
            comp_bound |= _comp_target_names(gen.target)
            for cond in gen.ifs:
                yield from _visit_value_uses(ctx, m, cond, gen, frozenset(comp_bound), tried, to_func, names, reported)
        frozen = frozenset(comp_bound)
        if isinstance(node, ast.DictComp):
            yield from _visit_value_uses(ctx, m, node.key, node, frozen, tried, to_func, names, reported)
            yield from _visit_value_uses(ctx, m, node.value, node, frozen, tried, to_func, names, reported)
        else:
            yield from _visit_value_uses(ctx, m, node.elt, node, frozen, tried, to_func, names, reported)
        return

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        params = {a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
        if node.args.vararg:
            params.add(node.args.vararg.arg)
        if node.args.kwarg:
            params.add(node.args.kwarg.arg)
        body_bound = set(params)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body_bound |= _scope_bindings(node.body)
            for sub in _walk_own(node.body):
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    body_bound.add(sub.name)
        next_bound = local_bound | body_bound
        for child in ast.iter_child_nodes(node):
            if child in getattr(node, "decorator_list", ()) or child in getattr(node.args, "defaults", ()):
                yield from _visit_value_uses(ctx, m, child, node, local_bound, tried, to_func, names, reported)
            else:
                yield from _visit_value_uses(ctx, m, child, node, next_bound, tried, to_func, names, reported)
        return

    if not tried and isinstance(node, (ast.Name, ast.Attribute)):
        dotted_name = _dotted(node)
        if dotted_name and dotted_name.rsplit(".", 1)[-1] in names and dotted_name.split(".", 1)[0] not in local_bound:
            use = _non_call_value_use(node, parent)
            line = getattr(node, "lineno", 0)
            if use is not None and line and not ctx.is_new_line(m, line):
                ref = idx.resolve_dotted(m, dotted_name)
                if ref is not None and ref.fq in to_func and (line, ref.fq) not in reported:
                    reported.add((line, ref.fq))
                    sym = to_func[ref.fq]
                    yield finding(
                        "WC202",
                        Severity.ERROR,
                        m,
                        line,
                        f"`{sym.name}` is now a function ({sym.path}:{sym.line}), not a plain value (used in {use})",
                        f"Call `{dotted_name}()` here, or keep `{sym.name}` as a plain value.",
                        ref.fq,
                    )
            if dotted_name and isinstance(node, ast.Attribute):
                # Do not separately flag the attribute's receiver Name when the attribute itself matched.
                return

    for child in ast.iter_child_nodes(node):
        yield from _visit_value_uses(ctx, m, child, node, local_bound, tried, to_func, names, reported)


def _function_value_swaps(ctx: CheckContext) -> Iterator[Finding]:
    """WC202: callers broken when a top-level function becomes a plain value or vice versa."""
    idx = ctx.index
    to_value: dict[str, Symbol] = {}
    to_func: dict[str, Symbol] = {}
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if (
            base is None
            or m.language != "python"
            or m.parse_error
            or m.has_star_import
            or _BINDS_BY_STRING & m.referenced_names
        ):
            continue
        new_literals: set[str] | None = None
        old_literals: set[str] | None = None
        new_source = _read_text(ctx, m.path, encoding="utf-8-sig")
        conditional = _conditionally_defined_names(new_source)
        for qual, sym in m.symbols.items():
            if "." in qual or sym.name in idx.foreign_attr_stores or sym.name in conditional:
                continue
            old = base.symbols.get(qual)
            if old is None:
                continue
            fq = f"{m.name}.{qual}"
            if (
                old.kind == "function"
                and not old.decorators
                and sym.kind in ("constant", "variable")
                and sym.name not in m.module_lambdas
            ):
                if new_literals is None:
                    new_literals = _plain_literal_bindings(new_source)
                if sym.name in new_literals:
                    to_value[fq] = sym
            elif old.kind in ("constant", "variable") and sym.kind == "function" and not sym.decorators:
                if old_literals is None:
                    old_literals = _plain_literal_bindings(ctx.changes.base_sources.get(m.path))
                if old.name in old_literals:
                    to_func[fq] = sym

    if to_value:
        for m in idx.every_module():
            if m.language != "python" or m.parse_error or m.has_star_import:
                continue
            guarded: set[tuple[int, str]] | None = None
            unknown: set[str] = set()
            for nc in m.name_calls:
                if nc.call.expects_error or ctx.is_new_line(m, nc.call.line):
                    continue
                ref = idx.resolve_dotted(m, nc.callee)
                if ref is not None and ref.fq in to_value:
                    if guarded is None:
                        try:
                            tree = ast.parse(_read_text(ctx, m.path, encoding="utf-8-sig") or "")
                        except SyntaxError:
                            break
                        guarded, unknown = _guarded_call_lines(tree), _names_with_unknown_use(m, tree)
                    if (nc.call.line, nc.callee) in guarded or nc.callee in unknown:
                        continue
                    sym = to_value[ref.fq]
                    yield finding(
                        "WC202",
                        Severity.ERROR,
                        m,
                        nc.call.line,
                        f"`{sym.name}` is now a plain value ({sym.path}:{sym.line}), not a function, "
                        "so this call raises TypeError",
                        f"Remove the call parentheses on `{nc.callee}`, or keep `{sym.name}` as a function.",
                        ref.fq,
                    )

    if to_func:
        func_names = {sym.name for sym in to_func.values()}
        for m in idx.every_module():
            if m.language != "python" or m.parse_error or m.has_star_import:
                continue
            aliases = {imp.alias for imp in m.imports if imp.name in func_names}
            written = func_names | aliases
            source = _read_text(ctx, m.path, encoding="utf-8-sig")
            if source is None:
                continue
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue
            unknown = _names_with_unknown_use(m, tree)
            yield from _visit_value_uses(ctx, m, tree, None, frozenset(unknown), False, to_func, written, set())


def broken_callers(ctx: CheckContext) -> Iterator[Finding]:
    """WC202: callers broken by a new signature, a property/method change, a lost context manager or return value,
    a function/value swap, or a function that became or stopped being async or became a generator."""
    yield from _property_calls(ctx)
    yield from _former_property_reads(ctx)
    yield from _async_callers(ctx)
    yield from _lost_context_manager_uses(ctx)
    yield from _generator_callers(ctx)
    yield from _function_value_swaps(ctx)
    yield from _lost_return_callers(ctx)
    yield from _broken_abstract_constructors(ctx)
    changed = _changed_signatures(ctx)
    if not changed:
        return
    wanted = {fq.rsplit(".", 1)[-1] for fq in changed} | {
        fq.rsplit(".", 2)[-2] for fq in changed if fq.endswith(".__init__")
    }
    idx = ctx.index
    for m in idx.every_module():
        if m.parse_error:
            continue
        for call, target in _call_targets_filtered(ctx, m, wanted):
            if target.fq not in changed or ctx.is_new_line(m, call.line):
                continue
            old_spec, new_sym, old_kind = changed[target.fq]
            old_skip = _skip_first(old_kind, target.via_instance) if target.is_method else target.skip_first
            old_target = replace(target, spec=old_spec, skip_first=old_skip)
            if bind_problem(old_target, call) is not None:
                continue
            new_problem = bind_problem(target, call)
            if new_problem is None:
                # The call still fits. Unless its arguments were edited too, it may now mean something else.
                edited = any(ctx.is_new_line(m, n) for n in range(call.line + 1, call.end_line + 1))
                if not edited and (moved := _swapped_arguments(target, call, old_spec)):
                    yield _swap_finding(m, call, target, moved, new_sym)
                continue
            yield finding(
                "WC202",
                Severity.ERROR,
                m,
                call.line,
                f"this call to `{target.label}` no longer fits its changed signature: {new_problem}",
                f"Update this call, or keep the old parameters. New signature: "
                f"{signature_hint(target.label, _display_spec(target), new_sym)}",
                target.fq,
            )


def _call_targets_filtered(
    ctx: CheckContext, m: Module, names: set[str], any_arguments: bool = False
) -> Iterator[tuple[CallSite, Target]]:
    """Calls of these names. `any_arguments` keeps calls with `*args`, whose fit cannot be checked."""

    def wanted(call: CallSite) -> bool:
        return call.checkable or (any_arguments and not call.expects_error)

    idx = ctx.index
    for nc in m.name_calls:
        if wanted(nc.call) and nc.callee.rsplit(".", 1)[-1] in names:
            target = resolve_name_call(idx, m, nc.callee)
            if target is not None:
                yield nc.call, target
    for acc in m.member_accesses:
        if acc.call is not None and wanted(acc.call) and acc.attr in names:
            target = _member_target(idx, m, acc)
            if target is not None:
                yield acc.call, target


def _removed_from_module_but_in_all(ctx: CheckContext) -> Iterator[Finding]:
    """Names a change takes out of a module whose `__all__` still lists them: `import *` fails."""
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if base is None or m.dunder_all_partial or _BINDS_BY_STRING & m.referenced_names:
            continue
        for name, line in m.dunder_all_lines.items():
            old = base.symbols.get(name)
            if (old is None and name not in base.top_bound) or ctx.index.module_binds(m, name) is not False:
                continue
            new_name = ctx.renamed_to(m.path, old) if old else ""
            what = f"renamed to `{new_name}`" if new_name else "removes"
            fix = f"List `{new_name}` instead" if new_name else f"Take `{name}` out of `__all__`, or put `{name}` back"
            yield finding(
                "WC203",
                Severity.ERROR,
                m,
                line,
                f"`__all__` lists `{name}`, which this change {what}",
                f"{fix}. `from {m.name} import *` fails until then.",
                f"{m.name}.{name}",
            )


# A test that uses one of these reads from another folder, or no real file at all.
_OTHER_FOLDER_OR_FILES = {"chdir", "isolated_filesystem", "mock_open"}


# A line that only opens or looks for the file, and the mode or method that writes it.
_READS_FILE = re.compile(r"\bopen\b|\b(?:exists|isfile|is_file|access|read_text|read_bytes)\(")
_WRITES_FILE = re.compile(r"""['"][rbt+]*[wax][bt+]*['"]|\bwrite_(?:text|bytes)\(""")


def _code_texts(ctx: CheckContext) -> dict[str, str]:
    """Source text of every non-test module, read from the staged tree when there is one."""
    code = {m.path for m in ctx.index.every_module() if not m.is_test}
    if (tree := ctx.index.staged_tree) is not None:
        return tree.read(code, ctx.config.max_file_bytes)
    return {path: _read_text(ctx, path) or "" for path in code}


def _made_at_run_time(ctx: CheckContext, paths: set[str], passes_on: bool = True) -> set[str]:
    """Deleted paths that the program makes itself: git ignores them now, or its code writes (or, if `passes_on`, passes them on)."""
    made: set[str] = set()
    asked = "\0".join(sorted(paths)).encode()
    try:
        ignored = gitdiff._git(ctx.index.root, "check-ignore", "--no-index", "-z", "--stdin", check=False, input=asked)
        made.update(p.decode("utf-8", "replace") for p in ignored.split(b"\0") if p)
    except gitdiff.GitError:
        pass
    texts = list(_code_texts(ctx).values())
    quoted = re.compile(r"""(['"])(?:\./)?(""" + "|".join(map(re.escape, sorted(paths))) + r")\1")
    for text in texts:
        for line in text.splitlines() if quoted.search(text) else ():
            if _WRITES_FILE.search(line) or (passes_on and not _READS_FILE.search(line)):
                made.update(match[2] for match in quoted.finditer(line))
    return made


def _dangling_data_files(ctx: CheckContext) -> Iterator[Finding]:
    """WC203 (warning): deleted or renamed non-Python files still read by exact repo-relative path."""
    deleted = ctx.changes.deleted_other
    if not deleted:
        return
    # Only paths with a `/` are matched, and paths still present in the working tree are skipped.
    gone = {
        norm: new
        for old, new in deleted.items()
        if "/" in (norm := normalise_data_path(old)) and (ctx.changes.staged or not (ctx.index.root / old).exists())
    }
    modules = [m for m in ctx.index.every_module() if not m.parse_error]
    read = {norm for m in modules for ref in m.path_refs if (norm := normalise_data_path(ref.name)) in gone}
    if not read:
        return
    made = _made_at_run_time(ctx, read)
    for m in modules:
        if m.is_test and m.referenced_names & _OTHER_FOLDER_OR_FILES:
            continue
        reported: set[tuple[int, str]] = set()
        for ref in m.path_refs:
            norm = normalise_data_path(ref.name)
            if norm not in gone or norm in made or (ref.line, norm) in reported:
                continue
            if any((ctx.index.root / folder / norm).exists() for folder in PurePosixPath(m.path).parents[:-1]):
                continue  # a project in a subfolder, which runs from there
            reported.add((ref.line, norm))
            new_path = gone[norm]
            if new_path:
                msg = f"references `{norm}`, which this change renames to `{new_path}`"
                hint = f"Update this path to `{new_path}`."
            else:
                msg = f"references `{norm}`, which this change deletes"
                hint = f"Remove or update this reference, or restore `{norm}`."
            yield finding("WC203", Severity.WARNING, m, ref.line, msg, hint, norm)


# Calls whose string argument names a template: Flask, Jinja, Django and Starlette.
_TEMPLATE_CALLS = {"render_template", "get_template", "render", "TemplateResponse"}


def _template_names(text: str, names: set[str]) -> Iterator[tuple[int, str]]:
    """Line and name of each string in `names` that a template call takes; comments and log messages never match."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return
    # `try: render_template(...) except TemplateNotFound:` expects that the file may be missing.
    tried = {id(n) for t in ast.walk(tree) if isinstance(t, ast.Try) for stmt in t.body for n in ast.walk(stmt)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in tried:
            continue
        callee = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        # A bare `render(request, name)` takes the name second; other libraries' `render(name)` is not a template call.
        args = node.args[1:2] if callee == "render" else node.args if callee in _TEMPLATE_CALLS else []
        for arg in [*args, *(kw.value for kw in node.keywords if kw.arg == "template_name")]:
            if isinstance(arg, ast.Constant) and arg.value in names:
                yield arg.lineno, arg.value


def _dangling_templates(ctx: CheckContext) -> Iterator[Finding]:
    """WC203 (warning): a deleted template that code still renders by its name below the `templates` folder."""
    gone: dict[str, str] = {}  # name below `templates/` -> deleted path
    for old in ctx.changes.deleted_other:
        parts = PurePosixPath(old).parts
        if "templates" not in parts[:-1] or not (ctx.changes.staged or not (ctx.index.root / old).exists()):
            continue
        i = max(k for k in range(len(parts) - 1) if parts[k] == "templates")
        gone["/".join(parts[i + 1 :])] = old
    if not gone:
        return
    # Another templates folder that still has the same name serves it, so stay silent. A loader can also read a
    # folder with any other name (`FileSystemLoader("app/emails")`), so such a file counts too.
    deleted = set(ctx.changes.deleted_other)
    try:
        listing = gitdiff._git(ctx.index.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    except gitdiff.GitError:
        return
    present = [p for p in listing.decode("utf-8", "replace").split("\0") if p and p not in deleted]
    wanted = {
        name: old
        for name, old in gone.items()
        if not any(
            f"/{p}".endswith(f"/templates/{name}")
            or (f"/{p}".endswith(f"/{name}") and "templates" not in PurePosixPath(p).parts)
            for p in present
        )
    }
    if not wanted:
        return
    # A name passed to a template call is not made by the program, so only git ignore rules and writes count.
    made = _made_at_run_time(ctx, set(wanted), passes_on=False)
    for path, text in _code_texts(ctx).items():
        m = ctx.index.module_at(path)
        if m is None or not any(name in text for name in wanted):
            continue
        for line, name in _template_names(text, set(wanted)):
            if name in made:
                continue
            old = wanted[name]
            msg = f"renders `{name}`, but this change deletes `{old}`"
            hint = f"Restore `{old}`, or render a template that still exists."
            yield finding("WC203", Severity.WARNING, m, line, msg, hint, name)


def _removed_methods(ctx: CheckContext) -> dict[str, dict[str, str]]:
    """method name -> {class_fq: new_method_name or ""} for methods the change deleted or renamed."""
    idx = ctx.index
    gone: dict[str, dict[str, str]] = {}
    for path in ctx.changes.changed_files:
        m = idx.module_at(path)
        if m is None or m.parse_error or not m.importable:
            continue
        for s in ctx.removed_symbols(path):
            if "." not in s.qualname or s.kind != "method":
                continue
            cls_qname, _, method_name = s.qualname.rpartition(".")
            cls_fq = f"{m.name}.{cls_qname}"
            if idx.class_has_member(cls_fq, method_name) is not False:
                continue
            new_qual = ctx.renamed_to(path, s)
            new_name = new_qual.rsplit(".", 1)[-1] if new_qual.rpartition(".")[0] == cls_qname else ""
            gone.setdefault(method_name, {})[cls_fq] = new_name
    return gone


def _dangling_methods(ctx: CheckContext, gone: dict[str, dict[str, str]]) -> Iterator[Finding]:
    """WC203: calls to methods that the change deleted or renamed."""
    if not gone:
        return
    idx = ctx.index
    for m in idx.every_module():
        if m.parse_error:
            continue
        reported: set[tuple[int, str]] = set()
        for acc in m.member_accesses:
            if acc.call is None or acc.call.expects_error or acc.attr not in gone or ctx.is_new_line(m, acc.line):
                continue
            cls = idx.resolve_type(m, acc.type_expr)
            if cls is None or idx.class_has_member(cls, acc.attr) is not False:
                continue
            if idx.is_mixin(cls) or any(idx.class_has_member(d, acc.attr) for d in idx.descendants(cls)):
                continue
            owners = gone[acc.attr]
            owner = cls if cls in owners else next((b for b in _ancestors(idx, cls) if b in owners), None)
            if owner is None or (acc.line, acc.attr) in reported:
                continue
            reported.add((acc.line, acc.attr))
            yield _dangling(m, acc.line, owner, acc.attr, owners[owner])


def _ancestors(idx: ProjectIndex, cls: str) -> Iterator[str]:
    todo, seen = [cls], set()
    while todo:
        fq = todo.pop(0)
        if fq in seen:
            continue
        seen.add(fq)
        for base in idx.class_bases(fq):
            if base is not None and base.kind == "class":
                yield base.fq
                todo.append(base.fq)


def dangling_references(ctx: CheckContext) -> Iterator[Finding]:
    """WC203: removed or renamed symbols, modules, and data files that other code still uses."""
    yield from _removed_from_module_but_in_all(ctx)
    yield from _dangling_data_files(ctx)
    yield from _dangling_templates(ctx)
    yield from _still_started(ctx)
    gone_methods = _removed_methods(ctx)
    yield from _dangling_methods(ctx, gone_methods)
    idx = ctx.index
    gone: dict[str, dict[str, str]] = {}  # module name -> {removed name: new name or ""}
    for path in ctx.changes.changed_files:
        m = idx.module_at(path)
        if m is None or m.parse_error or not m.importable:
            continue
        removed = {
            s.name: ctx.renamed_to(path, s)
            for s in ctx.removed_symbols(path)
            if "." not in s.qualname and idx.module_defines(m, s.name) is False
        }
        if removed:
            gone[m.name] = removed
    yield from _dangling_entry_points(ctx, gone)
    moved = _moved_modules(ctx)
    yield from _dangling_sphinx_docs(ctx, gone, gone_methods, moved)
    if not gone and not moved:
        return
    for m in idx.every_module():
        if m.parse_error:
            continue
        yield from _dangling_in_module(ctx, m, gone, moved)


@dataclass
class MovedModule:
    """A module the change deletes or renames."""

    old_path: str
    new_path: str  # "" when the file was deleted
    new_name: str  # where its code went: the renamed module, or a new module defining the name ("")


def _moved_modules(ctx: CheckContext) -> dict[str, MovedModule]:
    """Old module name -> what became of it, for every module the change deletes or renames away."""
    idx = ctx.index
    new_path_of = {old: new for new, old in ctx.changes.renamed_from.items()}
    out: dict[str, MovedModule] = {}
    for old_path in sorted(ctx.changes.removed_paths()):
        new_path = new_path_of.get(old_path, "")
        base = ctx.base_modules.get(new_path or old_path)
        if base is None or not base.importable or base.name in idx.modules:
            continue
        new_mod = idx.module_at(new_path) if new_path else None
        new_name = new_mod.name if new_mod is not None and new_mod.importable else ""
        out[base.name] = MovedModule(old_path, new_path, new_name)
    return out


def _new_home(ctx: CheckContext, name: str | None) -> str:
    """The one new module of the change that defines `name`, or ""."""
    if not name:
        return ""
    homes = [
        m.name
        for p in sorted(ctx.changes.new_files)
        if (m := ctx.index.module_at(p)) is not None and m.importable and not m.parse_error and name in m.top_bound
    ]
    return homes[0] if len(homes) == 1 else ""


def _redirected_import(imp: ImportRef, dead: str, new: str) -> str:
    """The import statement `imp` should become when module `dead` now lives at `new`."""
    if imp.name is None:
        target = new + imp.module[len(dead) :]
        return f"import {target}" + (f" as {imp.alias}" if imp.alias != imp.module else "")
    if imp.module == dead or imp.module.startswith(dead + "."):
        stmt = f"from {new + imp.module[len(dead) :]} import {imp.name}"
        return stmt + (f" as {imp.alias}" if imp.alias != imp.name else "")
    parent, _, last = new.rpartition(".")  # `from pkg import dead_module`
    stmt = f"from {parent} import {last}" if parent else f"import {last}"
    return stmt + (f" as {imp.alias}" if imp.alias != last else "")


def _moved_module_finding(ctx: CheckContext, m: Module, imp: ImportRef, dead: str, moved: MovedModule) -> Finding:
    new = moved.new_name or (_new_home(ctx, imp.name) if imp.module == dead else "")
    if moved.new_path:
        msg = f"imports `{dead}`, which this change renames to `{moved.new_name or moved.new_path}`"
    else:
        msg = f"imports `{dead}`, which this change deletes ({moved.old_path})"
    if new:
        verb = "was renamed to" if moved.new_path else "moved to"
        hint = f"`{dead}` {verb} `{new}`; change the import to `{_redirected_import(imp, dead, new)}`."
    else:
        hint = "Remove or redirect this import."
    return finding("WC203", Severity.ERROR, m, imp.line, msg, hint, dead)


def _dangling_in_module(
    ctx: CheckContext, m: Module, gone: dict[str, dict[str, str]], moved: dict[str, MovedModule]
) -> Iterator[Finding]:
    for imp in m.imports:
        if ctx.is_new_line(m, imp.line) or imp.in_try:
            continue
        full = f"{imp.module}.{imp.name}" if imp.name and imp.name != "*" else imp.module
        for dead, info in moved.items():
            if imp.module == dead or full == dead or imp.module.startswith(dead + "."):
                yield _moved_module_finding(ctx, m, imp, dead, info)
        removed = gone.get(imp.module, {})
        if imp.name and imp.name in removed:
            yield _dangling(m, imp.line, imp.module, imp.name, removed[imp.name])
    own = gone.get(m.name, {})
    aliases = {
        imp.alias: imp.module if imp.name is None else f"{imp.module}.{imp.name}"
        for imp in m.imports
        if "." not in imp.alias  # after `import app.store`, `app.store` may also be a name of the package
    }
    reported: set[tuple[int, str]] = set()
    for ref in m.attr_refs:
        target = aliases.get(ref.base)
        if target not in gone or ref.attr not in gone[target] or ctx.is_new_line(m, ref.line):
            continue
        if (ref.line, ref.attr) not in reported:
            reported.add((ref.line, ref.attr))
            yield _dangling(m, ref.line, target, ref.attr, gone[target][ref.attr])
    if own:
        for use in m.name_loads:
            if use.name not in own or use.name in m.bound_names or ctx.is_new_line(m, use.line):
                continue
            if (use.line, use.name) not in reported:
                reported.add((use.line, use.name))
                yield _dangling(m, use.line, m.name, use.name, own[use.name])
    yield from _dangling_patch_targets(ctx, m, gone, moved, reported)


def _dangling_patch_targets(
    ctx: CheckContext,
    m: Module,
    gone: dict[str, dict[str, str]],
    moved: dict[str, MovedModule],
    reported: set[tuple[int, str]],
) -> Iterator[Finding]:
    """WC203: `patch(...)` and `monkeypatch.setattr("...")` targets deleted or renamed by the change."""
    for patch in m.patch_targets:
        if patch.receiver or patch.in_try or ctx.is_new_line(m, patch.line):
            continue
        mod_name, _, name = patch.target.rpartition(".")
        if mod_name in gone and name in gone[mod_name]:
            if (patch.line, name) not in reported:
                reported.add((patch.line, name))
                yield _dangling(m, patch.line, mod_name, name, gone[mod_name][name])
            continue
        dead = next(
            (d for d in sorted(moved, key=len, reverse=True) if patch.target == d or patch.target.startswith(d + ".")),
            None,
        )
        if dead is not None and (patch.line, dead) not in reported:
            reported.add((patch.line, dead))
            info = moved[dead]
            if info.new_path:
                new = info.new_name or info.new_path
                msg = f"uses `{dead}`, which this change renames to `{new}`"
                hint = f"Update this reference to `{new}`."
            else:
                msg = f"uses `{dead}`, which this change deletes ({info.old_path})"
                hint = "Remove or redirect this reference."
            yield finding("WC203", Severity.ERROR, m, patch.line, msg, hint, dead)


# Files that start programs. Other settings also name files and modules (coverage, linters), which starts nothing.
_START_FILE_RE = re.compile(
    r"(^|/)(Dockerfile|Procfile|Makefile|tox\.ini|\.gitlab-ci\.yml|(docker-)?compose[\w.-]*\.ya?ml)$"
    r"|^\.github/workflows/[^/]+\.ya?ml$"
)
_ENTRY_POINT_FILES = ("pyproject.toml", "setup.cfg")  # only their `module:function` values start something
_GAP = r"[\"',\s]+"  # between two words of a command, also in the form `["python", "x.py"]`
_PYTHON = rf"\bpython[\d.]*(?:{_GAP}-[A-Za-z]+)*{_GAP}"


@dataclass
class RemovedFile:
    """A Python file the change removes, as far as a command can still name it."""

    path: str
    path_gone: bool  # no file is left at this path, or deeper under another folder
    module: str  # its module name when that no longer resolves, else ""
    main_of: str  # the package that `python -m` started through this `__main__.py`, else ""
    new_path: str
    new_module: str


def _removed_files(ctx: CheckContext) -> list[RemovedFile]:
    idx = ctx.index
    new_path_of = {old: new for new, old in ctx.changes.renamed_from.items()}
    removed = [p for p in sorted(ctx.changes.removed_paths()) if p.endswith(gitdiff.PYTHON_SUFFIXES)]
    if not removed:
        return []
    # Built once: a change may remove hundreds of files from a large project.
    tails: set[str] = set()  # every path of a file, and every end of it that starts at a folder
    for path in (*idx.by_path, *idx.scripts):
        parts = path.split("/")
        tails.update("/".join(parts[i:]) for i in range(len(parts)))
    packages = {name[:i] for name in idx.modules for i, char in enumerate(name) if char == "."}

    def resolves(name: str) -> bool:
        rel = name.replace(".", "/")
        return (
            name in idx.modules
            or name in packages  # a namespace package
            or f"{rel}.py" in tails
            or f"{rel}/__init__.py" in tails
            or ctx.deps.is_stdlib(name.split(".")[0])
            or ctx.deps.is_external(name.split(".")[0])
        )

    out = []
    for old in removed:
        new = new_path_of.get(old, "")
        base = ctx.base_modules.get(new or old)
        if base is None:
            continue
        name = base.name if base.importable else ""
        package = name.removesuffix(".__main__") if name.endswith(".__main__") else ""
        new_mod = idx.module_at(new) if new else None
        out.append(
            RemovedFile(
                path=old,
                path_gone=not idx.has_file(old) and old not in tails,
                module="" if package or not name or resolves(name) else name,
                main_of=package if package and not resolves(name) else "",
                new_path=new,
                new_module=new_mod.name if new_mod is not None and new_mod.importable else "",
            )
        )
    return out


def _started(idx: ProjectIndex, code: str, gone: RemovedFile, config: str) -> tuple[str, str] | None:
    """(what `code` starts, its new name or "") when that is the removed file."""
    entry_points = PurePosixPath(config).name in _ENTRY_POINT_FILES
    if (name := gone.module) and name in code:
        escaped = re.escape(name)
        if entry_points:
            if re.search(rf"=\s*[\"']?{escaped}:[A-Za-z_]", code):
                return name, gone.new_module
        else:
            if re.search(rf"{_PYTHON}-m{_GAP}{escaped}(?![\w.-])", code):
                return name, gone.new_module
            # A dotted name is unmistakable: `gunicorn app.web:app`, `celery -A app.worker`.
            for found in re.finditer(rf"(?<![\w./-]){escaped}(?![\w-])", code) if "." in name else ():
                after = re.match(r"\.(\w+)", code[found.end() :])
                if not after or not (after[1] in _NON_SYMBOL_EXTS or f"{name}.{after[1]}" in idx.modules):
                    return name, gone.new_module
    if entry_points:
        return None
    if gone.main_of and re.search(rf"{_PYTHON}-m{_GAP}{re.escape(gone.main_of)}(?![\w.-])", code):
        return gone.main_of, ""
    if not gone.path_gone or gone.path not in code:
        return None
    path = re.escape(gone.path)
    launched = rf"(?:{_PYTHON}|\b(?:uv|poetry){_GAP}run{_GAP})(?:\./)?{path}(?![\w./-])"
    if not (re.search(launched, code) or re.search(rf"(?<![\w./-])\./{path}(?![\w./-])", code)):
        return None
    # A command may run next to its config file, where a file of this path still exists.
    if idx.has_file((PurePosixPath(config).parent / gone.path).as_posix()):
        return None
    return gone.path, gone.new_path


def _config_lines(idx: ProjectIndex, rel: str) -> list[str]:
    try:
        if idx.staged_tree is not None:
            return idx.staged_tree.read([rel], idx.config.max_file_bytes).get(rel, "").splitlines()
        if (idx.root / rel).stat().st_size > idx.config.max_file_bytes:
            return []
        return (idx.root / rel).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _still_started(ctx: CheckContext) -> Iterator[Finding]:
    """A Dockerfile, workflow or entry point that still starts a removed file or module."""
    removed = _removed_files(ctx)
    if not removed:
        return
    for rel in ctx.index.text_files:
        if not (PurePosixPath(rel).name in _ENTRY_POINT_FILES or _START_FILE_RE.search(rel)):
            continue
        for number, line in enumerate(_config_lines(ctx.index, rel), 1):
            ignore = _SUPPRESS_RE.search(line)
            if ignore and {"*", "WC203"} & set(_ignored_rules(ignore[1])):
                continue
            code = re.sub(r"(^\s*;|(^|\s)#).*", "", line)
            started = [(gone, *found) for gone in removed if (found := _started(ctx.index, code, gone, rel))]
            for gone, name, new in started:
                if any(other.startswith(name + ".") for _, other, _ in started):
                    continue  # the line starts `a.b.c`: not also a finding for the package `a.b`
                what = f"renames to `{new}`" if new else f"deletes ({gone.path})"
                hint = f"Change `{name}` to `{new}` here." if new else "Remove this command, or keep the file."
                yield finding(
                    "WC203", Severity.ERROR, rel, number, f"still starts `{name}`, which this change {what}", hint, name
                )


def _entry_points(text: str) -> dict[tuple[str, str], str]:
    """{(table, command): target} for everything `pyproject.toml` installs as a command, a GUI command or a plugin."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}
    project = data.get("project")
    poetry = data.get("tool", {}).get("poetry") if isinstance(data.get("tool"), dict) else None
    tables = {}
    if isinstance(project, dict):
        tables = {f"project.{key}": project.get(key) for key in ("scripts", "gui-scripts")}
        groups = project.get("entry-points")
        if isinstance(groups, dict):
            tables.update({f"project.entry-points.{group}": values for group, values in groups.items()})
    if isinstance(poetry, dict):
        tables["tool.poetry.scripts"] = poetry.get("scripts")
    return {
        (table, name): target
        for table, values in tables.items()
        if isinstance(values, dict)
        for name, target in values.items()
        if isinstance(target, str)
    }


def _dangling_entry_points(ctx: CheckContext, gone: dict[str, dict[str, str]]) -> Iterator[Finding]:
    """An entry point in `pyproject.toml` whose function the change removes, while its module stays."""
    if not gone:
        return
    for rel in ctx.index.text_files:
        if PurePosixPath(rel).name != "pyproject.toml" or ctx.is_test_data(rel):
            continue
        lines = _config_lines(ctx.index, rel)
        before = _entry_points(ctx.changes.base_sources.get(rel) or "")
        for entry, value in _entry_points("\n".join(lines)).items():
            if before.get(entry, value) != value:
                continue  # a target that this change wrote: WC101
            # `app.cli:main`, `app.cli:App.run` (the class is what the module has to define), `app.cli:main [extra]`
            module, _, attr = value.partition("[")[0].partition(":")
            module, name = module.strip(), attr.strip().split(".")[0]
            if name not in gone.get(module, {}) or defined_in_any_copy(ctx, module, name):
                continue
            line = _script_entry_line(lines, entry, value, _entry_points)
            ignore = _SUPPRESS_RE.search(lines[line - 1])
            if ignore and {"*", "WC203"} & set(_ignored_rules(ignore[1])):
                continue
            new = gone[module][name]
            yield finding(
                "WC203",
                Severity.ERROR,
                rel,
                line,
                f"`{entry[1]}` still starts `{module}:{name}`, which this change "
                + (f"renamed to `{new}`" if new else "removes"),
                f"Change it to `{module}:{new}` here." if new else f"Remove this entry, or keep `{name}`.",
                f"{module}.{name}",
            )


# `module` and `automodule` also change the module that a short name belongs to.
_SPHINX_CURRENTMODULE_RE = re.compile(
    r"^[ \t]*\.\.[ \t]+(?:(?:py:)?(?:current)?module|automodule)::[ \t]*([A-Za-z_][\w.]*|None)?[ \t]*$"
)
_SPHINX_AUTODOC_RE = re.compile(
    r"^[ \t]*\.\.[ \t]+(autofunction|autoclass|automethod|automodule)::[ \t]+([A-Za-z_][\w.]*)(?=$|[\s(])"
)


def _sphinx_removed_message(symbol: str, new_name: str) -> tuple[str, str, str]:
    if new_name:
        return (
            symbol,
            f"references `{symbol}`, which this change renamed to `{new_name}`",
            f"Update this reference to `{new_name}`.",
        )
    return (
        symbol,
        f"references `{symbol}`, which this change removes",
        "Remove or update this reference, or keep the removed definition.",
    )


def _sphinx_moved_message(dead: str, info: MovedModule) -> tuple[str, str, str]:
    if info.new_path:
        target = info.new_name or info.new_path
        return (
            dead,
            f"references `{dead}`, which this change renames to `{target}`",
            f"Update this reference to `{target}`.",
        )
    return (
        dead,
        f"references `{dead}`, which this change deletes ({info.old_path})",
        f"Remove or update this reference, or restore `{info.old_path}`.",
    )


def _sphinx_dangling_target(
    ctx: CheckContext,
    directive: str,
    name: str,
    current_module: str,
    gone: dict[str, dict[str, str]],
    gone_methods: dict[str, dict[str, str]],
    moved: dict[str, MovedModule],
) -> tuple[str, str, str] | None:
    """(symbol, message, hint) when a Sphinx autodoc directive names a removed item, else None."""
    if directive == "automodule":
        for dead, info in moved.items():
            if name == dead or name.startswith(dead + "."):
                return _sphinx_moved_message(dead, info)
        return None
    candidates = [name, f"{current_module}.{name}"] if current_module else [name]
    for full in candidates:
        if "." not in full:
            continue
        owner, _, attr = full.rpartition(".")
        if directive == "automethod" and owner in gone_methods.get(attr, {}):
            return _sphinx_removed_message(full, gone_methods[attr][owner])
        if attr in gone.get(owner, {}) and not defined_in_any_copy(ctx, owner, attr):
            return _sphinx_removed_message(full, gone[owner][attr])
        if directive == "automethod" and "." in owner:
            cls_mod, _, cls_name = owner.rpartition(".")
            if cls_name in gone.get(cls_mod, {}) and not defined_in_any_copy(ctx, cls_mod, cls_name):
                return _sphinx_removed_message(owner, gone[cls_mod][cls_name])
        for dead, info in moved.items():
            if owner == dead or owner.startswith(dead + "."):
                return _sphinx_moved_message(dead, info)
    return None


def _dangling_sphinx_docs(
    ctx: CheckContext,
    gone: dict[str, dict[str, str]],
    gone_methods: dict[str, dict[str, str]],
    moved: dict[str, MovedModule],
) -> Iterator[Finding]:
    """WC203 (warning): Sphinx autodoc directives in `.rst` files that still name a removed item."""
    if not gone and not gone_methods and not moved:
        return
    idx = ctx.index
    if idx.staged_tree is not None:
        rst_files = sorted(
            p for p in idx.staged_tree.blobs if p.lower().endswith(".rst") and not ctx.config.is_excluded(p)
        )
    else:
        rst_files = [p for p in list_files(idx.root, ctx.config) if p.lower().endswith(".rst")]
    for rel in rst_files:
        if ctx.is_test_data(rel):
            continue
        current_module = ""
        for number, line in enumerate(_config_lines(idx, rel), 1):
            cur = _SPHINX_CURRENTMODULE_RE.match(line)
            if cur:
                mod = cur[1] or ""
                current_module = "" if mod == "None" else mod
            match = _SPHINX_AUTODOC_RE.match(line)
            if not match:
                continue
            ignore = _SUPPRESS_RE.search(line)
            if ignore and {"*", "WC203"} & set(_ignored_rules(ignore[1])):
                continue
            hit = _sphinx_dangling_target(ctx, match[1], match[2], current_module, gone, gone_methods, moved)
            if hit is not None:
                symbol, msg, hint = hit
                yield finding("WC203", Severity.WARNING, rel, number, msg, hint, symbol)


def _dangling(m: Module, line: int, module: str, name: str, new_name: str) -> Finding:
    if new_name:
        msg = f"uses `{module}.{name}`, which this change renamed to `{new_name}`"
        hint = f"Use `{new_name}` here."
    else:
        msg = f"uses `{module}.{name}`, which this change removes"
        hint = "Update this reference, or keep the removed definition."
    return finding("WC203", Severity.ERROR, m, line, msg, hint, f"{module}.{name}")


def bad_non_exception_raise_or_except(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: `raise` with a literal, or `raise`/`except` with a project class that does not inherit from `BaseException`."""
    known: dict[str, bool] = {}  # class -> it is certainly no exception
    for m in ctx.changed_modules():
        source = _read_text(ctx, m.path, encoding="utf-8-sig")
        if not source or ("raise" not in source and "except" not in source):
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Raise) and node.exc is not None:
                if not ctx.is_new_line(m, node.lineno):
                    continue
                if isinstance(node.exc, (ast.Constant, ast.JoinedStr)):
                    shown = excerpt(ast.unparse(node.exc))
                    yield finding(
                        "WC201",
                        Severity.ERROR,
                        m,
                        node.lineno,
                        f"`raise` uses literal `{shown}`, which is not an exception",
                        "Raise an exception instance (a subclass of `BaseException`), such as `raise ValueError(...)`.",
                        "raise",
                    )
                    continue
                target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
                yield from _check_exception_target(ctx, m, node.lineno, "raise", target, tree, known)
            elif isinstance(node, ast.ExceptHandler) and node.type is not None:
                if not ctx.is_new_line(m, node.lineno):
                    continue
                targets = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
                for target in targets:
                    yield from _check_exception_target(ctx, m, node.lineno, "except", target, tree, known)


def _bound_names(tree: ast.Module) -> Counter[str]:
    """How often each name is bound anywhere in the file: definitions, imports, assignments, parameters, ..."""
    names: Counter[str] = Counter()
    for node in ast.walk(tree):
        match node:
            case ast.ClassDef(name=name) | ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name):
                names[name] += 1
            case ast.alias(name=name, asname=asname):
                names[asname or name.split(".")[0]] += 1
            case ast.Name(id=name, ctx=ast.Store() | ast.Del()) | ast.arg(arg=name):
                names[name] += 1
            case ast.ExceptHandler(name=str(name)) | ast.MatchAs(name=str(name)) | ast.MatchStar(name=str(name)):
                names[name] += 1
            case ast.MatchMapping(rest=str(name)):
                names[name] += 1
            case ast.Global(names=declared) | ast.Nonlocal(names=declared):
                names.update(declared)
    return names


def _check_exception_target(
    ctx: CheckContext,
    m: Module,
    line: int,
    kind: str,
    target: ast.AST,
    tree: ast.Module,
    known: dict[str, bool],
) -> Iterator[Finding]:
    dotted = _dotted(target)
    if not dotted:
        return
    ref = ctx.index.resolve_dotted(m, dotted)
    if ref is None or ref.kind != "class":
        return
    if ref.fq not in known:
        known[ref.fq] = _is_provably_non_exception(ctx, ref.fq)
    if not known[ref.fq] or _bound_names(tree)[dotted.split(".")[0]] != 1:
        return  # a local name, or one with a second definition, may be another class
    fix_action = "raise an exception instance" if kind == "raise" else "catch an exception class"
    yield finding(
        "WC201",
        Severity.ERROR,
        m,
        line,
        f"`{kind}` uses `{dotted}`, which does not inherit from `BaseException`",
        f"Make `{dotted}` inherit from `Exception` (or `BaseException`), or {fix_action}.",
        ref.fq,
    )


def _is_provably_non_exception(ctx: CheckContext, fq: str) -> bool:
    """True when `fq` and all its bases are plain in-project classes with no `BaseException` ancestor."""
    idx = ctx.index
    seen: set[str] = set()
    stack = [fq]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        entry = idx.class_info(current)
        # `Bad()` may give an exception when the class has its own `__new__`.
        if entry is None or entry[1].dynamic or "__new__" in entry[1].methods:
            return False
        mod, cls_info = entry
        try:
            tree = ast.parse(_read_text(ctx, mod.path, encoding="utf-8-sig") or "")
        except SyntaxError:
            return False
        if _bound_names(tree)[cls_info.name] != 1:
            return False  # defined twice, e.g. in `if` and `else`
        for raw_base in cls_info.bases:
            core = raw_base.split("[")[0]
            obj = getattr(builtins, core, None)
            if isinstance(obj, type) and issubclass(obj, BaseException) and core not in mod.top_bound:
                return False
        for base in idx.class_bases(current):
            if base is None:
                return False
            if base.kind == "builtin":
                obj = getattr(builtins, base.qual, None)
                if isinstance(obj, type) and issubclass(obj, BaseException):
                    return False
                continue
            if base.kind == "class":
                stack.append(base.fq)
    return True


_KEY_ERRORS = {"KeyError", "LookupError", "Exception", "BaseException"}
_TYPED_DICT_MODULES = {"typing", "typing_extensions"}
_TYPE_IGNORE_RE = re.compile(r"#\s*type:\s*ignore(?:\s*\[([^\]]*)\])?(?![\w-])")


def _typed_dict_type_ignored_lines(source: str) -> set[int]:
    """Lines with a real `# type: ignore` or `# type: ignore[..., typeddict-item, ...]` comment."""
    lines: set[int] = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type != tokenize.COMMENT:
                continue
            m = _TYPE_IGNORE_RE.search(tok.string)
            if not m:
                continue
            bracket = m.group(1)
            if bracket is None or "typeddict-item" in {part.strip() for part in bracket.split(",")}:
                lines.add(tok.start[0])
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return lines


def _membership_guards(body: list[ast.stmt]) -> set[tuple[str, str]]:
    """(var, key) pairs probed or populated via `in`, `not in`, `.keys()`, `.get()`, or `.update()` in one scope."""
    guards: set[tuple[str, str]] = set()
    for node in _walk_own(body):
        if isinstance(node, ast.Compare):
            left = node.left
            for op, right in zip(node.ops, node.comparators, strict=True):
                if (
                    isinstance(op, (ast.In, ast.NotIn))
                    and isinstance(left, ast.Constant)
                    and isinstance(left.value, str)
                ):
                    if isinstance(right, ast.Name):
                        guards.add((right.id, left.value))
                    elif (
                        isinstance(right, ast.Call)
                        and isinstance(right.func, ast.Attribute)
                        and isinstance(right.func.value, ast.Name)
                        and right.func.attr == "keys"
                        and not right.args
                        and not right.keywords
                    ):
                        guards.add((right.func.value.id, left.value))
                left = right
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
        ):
            if (
                node.func.attr == "get"
                and 1 <= len(node.args) <= 2
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                guards.add((node.func.value.id, node.args[0].value))
            elif node.func.attr == "update":
                if node.args and isinstance(node.args[0], ast.Dict):
                    for key in node.args[0].keys:
                        if isinstance(key, ast.Constant) and isinstance(key.value, str):
                            guards.add((node.func.value.id, key.value))
                for kw in node.keywords:
                    if kw.arg is not None:
                        guards.add((node.func.value.id, kw.arg))
    return guards


def _module_level_nodes(body: list[ast.stmt]) -> Iterator[ast.AST]:
    """Walk module-level statements (including if/try blocks) without entering defs, classes or lambdas."""
    stack: list[ast.AST] = list(reversed(body))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        for child in ast.iter_child_nodes(node):
            stack.append(child)


def _module_typed_dict_bindings(tree: ast.Module) -> dict[str, set[str]]:
    """Module-level name -> {"typing.TypedDict" | "typing_mod" | "other"}."""
    bindings: dict[str, set[str]] = {}
    for node in _module_level_nodes(tree.body):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                if node.level == 0 and node.module in _TYPED_DICT_MODULES and alias.name == "TypedDict":
                    bindings.setdefault(local, set()).add("typing.TypedDict")
                else:
                    bindings.setdefault(local, set()).add("other")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                if alias.name in _TYPED_DICT_MODULES:
                    bindings.setdefault(local, set()).add("typing_mod")
                else:
                    bindings.setdefault(local, set()).add("other")
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bindings.setdefault(node.id, set()).add("other")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings.setdefault(node.name, set()).add("other")
    return bindings


def _is_real_typed_dict_base(base: ast.expr, bindings: dict[str, set[str]]) -> bool:
    name = dotted(base)
    if name == "TypedDict":
        return bindings.get("TypedDict") == {"typing.TypedDict"}
    if name in ("typing.TypedDict", "typing_extensions.TypedDict"):
        mod_name = name.split(".", 1)[0]
        return bindings.get(mod_name) == {"typing_mod"}
    return False


def _validate_typed_dict_def(tree: ast.Module, cls_name: str, bindings: dict[str, set[str]]) -> bool | None:
    """Validate a TypedDict or local base class AST.

    Returns True if it has a verified typing/typing_extensions.TypedDict base,
    False if it is a closed plain base class, or None if it must be silenced.
    """
    top_defs = [s for s in tree.body if isinstance(s, ast.ClassDef) and s.name == cls_name]
    if len(top_defs) != 1:
        return None
    cls_def = top_defs[0]
    # Also reject a second class definition of the same name inside module-level if/try/etc.
    if any(
        isinstance(n, ast.ClassDef) and n.name == cls_name and n is not cls_def for n in _module_level_nodes(tree.body)
    ):
        return None
    # Reject any class keyword other than `total` (e.g. `extra_items=`, `closed=`, `**kwargs`).
    if any(kw.arg != "total" for kw in cls_def.keywords):
        return None
    # Reject anything in the body other than plain `name: T` fields, pass, docstrings, or Ellipsis.
    for stmt in cls_def.body:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            continue
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and (isinstance(stmt.value.value, str) or stmt.value.value is Ellipsis)
        ):
            continue
        return None
    has_typed_dict_base = False
    for base in cls_def.bases:
        if dotted(base) in _DICT_BASES:
            if not _is_real_typed_dict_base(base, bindings):
                return None
            has_typed_dict_base = True
    return has_typed_dict_base


def _typed_dict_keys(
    ctx: CheckContext,
    class_fq: str,
    ast_cache: dict[str, tuple[ast.Module, dict[str, set[str]]] | None],
) -> set[str] | None:
    """All keys of a project TypedDict across its local bases, or None if not a closed TypedDict."""
    idx = ctx.index
    keys: set[str] = set()
    is_typed_dict = False
    seen: set[str] = set()
    stack = [class_fq]
    while stack:
        fq = stack.pop()
        if fq in seen:
            continue
        seen.add(fq)
        entry = idx.class_info(fq)
        if entry is None:
            return None
        mod, info = entry
        if info.dynamic or "__init__" in info.methods or "__new__" in info.methods:
            return None
        if mod.path not in ast_cache:
            source = _read_text(ctx, mod.path, encoding="utf-8-sig")
            parsed: tuple[ast.Module, dict[str, set[str]]] | None = None
            if source:
                try:
                    mod_tree = ast.parse(source)
                    parsed = (mod_tree, _module_typed_dict_bindings(mod_tree))
                except SyntaxError:
                    pass
            ast_cache[mod.path] = parsed
        mod_data = ast_cache[mod.path]
        if mod_data is None:
            return None
        valid = _validate_typed_dict_def(mod_data[0], info.name, mod_data[1])
        if valid is None:
            return None
        if valid:
            is_typed_dict = True
        keys.update(info.fields)
        for base in idx.class_bases(fq):
            if base is None:
                return None  # external or unresolvable base
            if base.kind == "builtin":
                if base.fq in _DICT_BASES:
                    if not valid:
                        return None
                    is_typed_dict = True
                else:
                    return None
            else:
                stack.append(base.fq)
    return keys if is_typed_dict else None


def _lookup_type(
    name: str,
    envs: list[tuple[str, dict[str, str], set[str]]],
    global_rebound: set[str],
) -> str:
    """Look up a variable's type annotation following Python's scoping rules (skipping enclosing class bodies)."""
    allow_class = True
    for kind, env, nonlocal_rebound in reversed(envs):
        if kind == "class" and not allow_class:
            continue
        if name in env:
            if kind == "module" and name in global_rebound:
                return ""
            if kind == "function" and name in nonlocal_rebound:
                return ""
            return env[name]
        allow_class = False
    return ""


def _shadowed_locally(name: str, envs: list[tuple[str, dict[str, str], set[str]]]) -> bool:
    """True if a visible non-module scope binds the head of `name`, hiding any module-level type."""
    head = name.split(".")[0]
    allow_class = True
    for kind, env, _ in reversed(envs[1:]):
        if kind == "class" and not allow_class:
            continue
        if head in env:
            return True
        allow_class = False
    return False


def _resolve_typed_dict(
    idx: ProjectIndex,
    m: Module,
    type_name: str,
    envs: list[tuple[str, dict[str, str], set[str]]],
) -> str | None:
    if not type_name or _shadowed_locally(type_name, envs):
        return None
    return idx.resolve_type(m, type_name)


def _typed_dict_finding(m: Module, line: int, cls_fq: str, cls_name: str, bad_key: str, keys: set[str]) -> Finding:
    hint = f"Keys: {', '.join(f'`{k}`' for k in sorted(keys))}." if keys else f"`{cls_name}` defines no keys."
    if close := did_you_mean(bad_key, keys):
        hint = f"{close} {hint}"
    return finding("WC201", Severity.ERROR, m, line, f"`{cls_name}` has no key `{bad_key}`", hint, cls_fq)


def bad_typed_dict_keys(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: a constant string key that a project TypedDict does not define."""
    idx = ctx.index
    typed_dicts = [
        fq
        for fq in idx.classes
        if any(base is not None and base.kind == "builtin" and base.fq in _DICT_BASES for base in idx.class_bases(fq))
    ]
    if not typed_dicts:
        return
    class_names = {name.rsplit(".", 1)[-1] for fq in typed_dicts for name in (fq, *idx.descendants(fq))}
    keys_cache: dict[str, set[str] | None] = {}
    ast_cache: dict[str, tuple[ast.Module, dict[str, set[str]]] | None] = {}

    def get_keys(cls_fq: str) -> set[str] | None:
        if cls_fq not in keys_cache:
            keys_cache[cls_fq] = _typed_dict_keys(ctx, cls_fq, ast_cache)
        return keys_cache[cls_fq]

    def walk(
        node: ast.AST,
        m: Module,
        envs: list[tuple[str, dict[str, str], set[str]]],
        guards: set[tuple[str, str]],
        in_keyerror_guard: bool,
        global_rebound: set[str],
        ignored_lines: set[int],
    ) -> Iterator[Finding]:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for deco in node.decorator_list:
                yield from walk(deco, m, envs, guards, in_keyerror_guard, global_rebound, ignored_lines)
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is not None:
                    yield from walk(default, m, envs, guards, in_keyerror_guard, global_rebound, ignored_lines)
            nonlocals = {
                n for stmt in node.body for sub in ast.walk(stmt) if isinstance(sub, ast.Nonlocal) for n in sub.names
            }
            inner = [*envs, ("function", local_types(node, node.body), nonlocals)]
            inner_guards = _membership_guards(node.body)
            for stmt in node.body:
                yield from walk(stmt, m, inner, inner_guards, False, global_rebound, ignored_lines)
            return
        if isinstance(node, ast.ClassDef):
            for deco in node.decorator_list:
                yield from walk(deco, m, envs, guards, in_keyerror_guard, global_rebound, ignored_lines)
            for base in node.bases:
                yield from walk(base, m, envs, guards, in_keyerror_guard, global_rebound, ignored_lines)
            for kw in node.keywords:
                yield from walk(kw.value, m, envs, guards, in_keyerror_guard, global_rebound, ignored_lines)
            inner = [*envs, ("class", local_types(None, node.body), set())]
            inner_guards = _membership_guards(node.body)
            for stmt in node.body:
                yield from walk(stmt, m, inner, inner_guards, False, global_rebound, ignored_lines)
            return
        if isinstance(node, ast.Lambda):
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is not None:
                    yield from walk(default, m, envs, guards, in_keyerror_guard, global_rebound, ignored_lines)
            params = {
                a.arg: ""
                for a in (
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                    node.args.vararg,
                    node.args.kwarg,
                )
                if a is not None
            }
            inner_guards = _membership_guards([ast.Expr(node.body)])
            yield from walk(
                node.body, m, [*envs, ("function", params, set())], inner_guards, False, global_rebound, ignored_lines
            )
            return
        if isinstance(node, (ast.Try, ast.TryStar)):
            body_guarded = in_keyerror_guard or _catches_key_error(node.handlers)
            for stmt in node.body:
                yield from walk(stmt, m, envs, guards, body_guarded, global_rebound, ignored_lines)
            for handler in node.handlers:
                yield from walk(handler, m, envs, guards, in_keyerror_guard, global_rebound, ignored_lines)
            for stmt in (*node.orelse, *node.finalbody):
                yield from walk(stmt, m, envs, guards, in_keyerror_guard, global_rebound, ignored_lines)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                yield from walk(item, m, envs, guards, in_keyerror_guard, global_rebound, ignored_lines)
            body_guarded = in_keyerror_guard or _suppresses_key_error(node.items) or _expects_raise(node, _KEY_ERRORS)
            for stmt in node.body:
                yield from walk(stmt, m, envs, guards, body_guarded, global_rebound, ignored_lines)
            return
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and isinstance(node.value, ast.Dict):
            cls_fq = _resolve_typed_dict(idx, m, annotation_type(node.annotation), envs)
            if cls_fq is not None and (keys := get_keys(cls_fq)) is not None:
                cls_name = cls_fq.rsplit(".", 1)[-1]
                for key in node.value.keys:
                    if (
                        isinstance(key, ast.Constant)
                        and isinstance(key.value, str)
                        and ctx.is_new_line(m, key.lineno)
                        and key.lineno not in ignored_lines
                        and key.value not in keys
                    ):
                        yield _typed_dict_finding(m, key.lineno, cls_fq, cls_name, key.value, keys)
            yield from walk(node.value, m, envs, guards, in_keyerror_guard, global_rebound, ignored_lines)
            return
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
            and not in_keyerror_guard
            and (node.value.id, node.slice.value) not in guards
            and node.lineno not in ignored_lines
            and ctx.is_new_line(m, node.lineno)
        ):
            cls_fq = _resolve_typed_dict(idx, m, _lookup_type(node.value.id, envs, global_rebound), envs)
            if cls_fq is not None and (keys := get_keys(cls_fq)) is not None and node.slice.value not in keys:
                cls_name = cls_fq.rsplit(".", 1)[-1]
                yield _typed_dict_finding(m, node.lineno, cls_fq, cls_name, node.slice.value, keys)
        for child in ast.iter_child_nodes(node):
            yield from walk(child, m, envs, guards, in_keyerror_guard, global_rebound, ignored_lines)

    for m in ctx.changed_modules():
        if m.language != "python" or m.path in ctx.notebooks:
            continue
        source = _read_text(ctx, m.path, encoding="utf-8-sig")
        if not source or not any(name in source for name in class_names):
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        ast_cache.setdefault(m.path, (tree, _module_typed_dict_bindings(tree)))
        mod_envs: list[tuple[str, dict[str, str], set[str]]] = [("module", local_types(None, tree.body), set())]
        mod_guards = _membership_guards(tree.body)
        global_rebound = {n for sub in ast.walk(tree) if isinstance(sub, ast.Global) for n in sub.names}
        ignored_lines = _typed_dict_type_ignored_lines(source) if "type:" in source else set()
        for stmt in tree.body:
            yield from walk(stmt, m, mod_envs, mod_guards, False, global_rebound, ignored_lines)


RULES = {
    "WC201": lambda ctx: chain(
        bad_calls(ctx),
        bad_replace_calls(ctx),
        bad_click_options(ctx),
        bad_flask_routes(ctx),
        bad_non_exception_raise_or_except(ctx),
        bad_typed_dict_keys(ctx),
        bad_argparse_reads(ctx),
    ),
    "WC202": broken_callers,
    "WC203": dangling_references,
}
