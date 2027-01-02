"""Wiring contracts (WC3xx): new code must be connected to the project, not beside it."""

from __future__ import annotations

import ast
import builtins
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import PurePosixPath

from ..gitdiff import PYTHON_SUFFIXES
from ..index import ProjectIndex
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
    if (
        (m.dunder_all and sym.name in m.dunder_all)
        or idx.config_mentions(m.name, sym.name)
        or sym.name in idx.template_refs
    ):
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
    if _application_imports(idx, idx.importers_of(m.name)):
        return None  # used directly by other code: a helper, not a plugin
    return hub


_KNOWN_ROUTER_CONSTRUCTORS = frozenset(
    {"Flask", "FastAPI", "APIRouter", "Blueprint", "Sanic", "Quart", "Bottle", "Router", "Starlette"}
)
# These try their routes in order and take the first one that fits. Flask and others sort theirs.
_FIRST_MATCH_PACKAGES = frozenset({"fastapi", "starlette"})
_FIRST_MATCH_CONSTRUCTORS = frozenset({"FastAPI", "APIRouter", "Starlette", "Router"})
_KNOWN_ROUTER_NAMES = frozenset({"app", "router", "bp", "blueprint", "api"})
_HTTP_DECORATOR_METHODS = frozenset({"get", "post", "put", "delete", "patch", "options", "head", "route"})
# FastAPI keywords that describe the operation or its response. They do not
# change which request matches the route, so duplicates still count.
_IGNORED_ROUTE_KEYWORDS = frozenset(
    {
        "tags",
        "response_model",
        "status_code",
        "summary",
        "description",
        "name",
        "dependencies",
        "deprecated",
        "include_in_schema",
    }
)


def _extract_route_methods(method: str, keywords: list[object]) -> frozenset[str] | None:
    """Return normalized HTTP methods for a route decorator, or None if uncomparable."""
    import ast

    methods: frozenset[str] | None = None
    for kw in keywords:
        if kw.arg in _IGNORED_ROUTE_KEYWORDS:
            continue
        if kw.arg != "methods":
            # Anything else (Flask host/subdomain/defaults/websocket, an
            # unknown keyword, **kwargs) may change matching: stay silent.
            return None
        if not isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
            return None
        items: list[str] = []
        for elt in kw.value.elts:
            if not isinstance(elt, ast.Constant) or not isinstance(elt.value, str):
                return None
            items.append(elt.value.upper())
        if not items:
            return None
        methods = frozenset(items)
    if methods is not None:
        return methods
    if method == "route":
        return frozenset({"GET"})
    return frozenset({method.upper()})


def _assigned_router_kind(node: object) -> str | None:
    """Return constructor name if `node` is a Call to a known router, else None."""
    import ast

    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _route_decorator(stmt: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[ast.Call, str, str] | None:
    """(decorator, object, path) when the function's only decorator looks like a route."""
    if len(stmt.decorator_list) != 1:
        return None
    dec = stmt.decorator_list[0]
    if (
        isinstance(dec, ast.Call)
        and isinstance(dec.func, ast.Attribute)
        and dec.func.attr in _HTTP_DECORATOR_METHODS
        and dec.args
        and isinstance(dec.args[0], ast.Constant)
        and isinstance(dec.args[0].value, str)
    ):
        return dec, ast.unparse(dec.func.value), dec.args[0].value
    return None


def _takes_first_match(m: Module, node: object) -> bool:
    """Whether `node` creates a FastAPI or Starlette router, going by the imports of `m`."""
    if not isinstance(node, ast.Call) or any(kw.arg in (None, "route_class") for kw in node.keywords):
        return False  # a custom route class can match in its own way
    base, _, name = ast.unparse(node.func).rpartition(".")
    for imp in m.imports:
        if imp.module.split(".")[0] not in _FIRST_MATCH_PACKAGES:
            continue
        if base:
            if name in _FIRST_MATCH_CONSTRUCTORS and base in (imp.alias, imp.module):
                return True
        elif name == imp.alias and imp.name in _FIRST_MATCH_CONSTRUCTORS:
            return True
    return False


_PATH_PARAM_RE = re.compile(r"\{[a-zA-Z_][a-zA-Z0-9_]*(?::([a-zA-Z_][a-zA-Z0-9_]*))?\}")
_PART_PARAM_RE = re.compile(r"\{:(\w+)\}")
# What each parameter type of Starlette matches (starlette.convertors).
_PARAM_TYPES = {
    "str": r"[^/]+",
    "int": r"[0-9]+",
    "float": r"[0-9]+(\.[0-9]+)?",
    "uuid": r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}",
    "path": r".*",
}


def _path_parts(path: str) -> list[str]:
    """The parts of a route path, with `{:type}` for each parameter: its name does not matter."""
    return _PATH_PARAM_RE.sub(lambda p: f"{{:{p[1] or 'str'}}}", path).split("/")


def _part_fits(earlier: str, later: str) -> bool:
    """Whether the part `earlier` matches everything that the part `later` matches, as far as we can know."""
    if earlier == later:
        return True
    later_types = set(_PART_PARAM_RE.findall(later))
    if not later_types:
        # re.split gives text, type, text, type, ..., text
        pieces = _PART_PARAM_RE.split(earlier)
        if any(t not in _PARAM_TYPES for t in pieces[1::2]):
            return False  # a type that the project registered itself
        regex = "".join(_PARAM_TYPES[p] if i % 2 else re.escape(p) for i, p in enumerate(pieces))
        return re.fullmatch(regex, later) is not None
    if earlier == "{:str}":
        return later_types <= {"str", "int", "float", "uuid"}  # these never match a slash
    return earlier == "{:float}" and later == "{:int}"


def _path_fits(earlier: str, later: str) -> bool:
    """Whether the route path `earlier` matches every URL that `later` matches."""
    first, second = _path_parts(earlier), _path_parts(later)
    if first[-1] == "{:path}":  # takes the rest of the URL, whatever it is
        first.pop()
        if len(second) <= len(first):
            return False
        second = second[: len(first)]
    return len(first) == len(second) and all(map(_part_fits, first, second))


_DJANGO_URL_MODULES = frozenset({"django.urls", "django.urls.conf"})


def _django_url_bindings(m: Module) -> tuple[set[str], set[str], set[str]]:
    """Return (path names, url module aliases, include names) imported from Django."""
    path_names: set[str] = set()
    path_modules: set[str] = set()
    include_names: set[str] = {"include"}
    for imp in m.imports:
        if imp.module in _DJANGO_URL_MODULES:
            if imp.name == "path":
                path_names.add(imp.alias)
            elif imp.name == "include":
                include_names.add(imp.alias)
            elif imp.name is None:
                path_modules.add(imp.alias)
        elif imp.module == "django" and imp.name == "urls":
            path_modules.add(imp.alias)
    return path_names, path_modules, include_names


def _django_path_call(
    call: ast.Call,
    path_names: set[str],
    path_modules: set[str],
    include_names: set[str],
) -> tuple[str, str] | None:
    """Return `(route, view_label)` for a literal Django `path(...)` call, else None."""
    func = call.func
    if isinstance(func, ast.Name):
        if func.id not in path_names:
            return None
    elif isinstance(func, ast.Attribute):
        if func.attr != "path" or ast.unparse(func.value) not in path_modules:
            return None
    else:
        return None
    if any(kw.arg is None for kw in call.keywords):
        return None
    kws = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
    route_node = call.args[0] if call.args else kws.get("route")
    view_node = call.args[1] if len(call.args) >= 2 else kws.get("view")
    if not isinstance(route_node, ast.Constant) or not isinstance(route_node.value, str) or view_node is None:
        return None
    if isinstance(view_node, ast.Call) and (
        (isinstance(view_node.func, ast.Name) and view_node.func.id in include_names)
        or (isinstance(view_node.func, ast.Attribute) and view_node.func.attr == "include")
    ):
        return None
    if isinstance(view_node, ast.Attribute) and view_node.attr == "urls":
        return None  # `admin.site.urls` and `api.urls` hold many routes, like an `include`
    return route_node.value, ast.unparse(view_node)


def _scan_urlpatterns(
    ctx: CheckContext,
    m: Module,
    val: ast.expr,
    path_names: set[str],
    path_modules: set[str],
    include_names: set[str],
) -> list[Finding]:
    """Report duplicate literal `path(...)` entries inside one Django `urlpatterns` list or tuple."""
    if not isinstance(val, ast.List | ast.Tuple):
        return []
    seen: dict[str, tuple[int, str]] = {}
    out: list[Finding] = []
    for elt in val.elts:
        if not isinstance(elt, ast.Call):
            continue
        parsed = _django_path_call(elt, path_names, path_modules, include_names)
        if parsed is None:
            continue
        route_path, view_name = parsed
        if route_path in seen:
            first_line, first_name = seen[route_path]
            if view_name == first_name:
                continue  # one view under two names, so that `reverse()` finds both
            if ctx.is_new_line(m, elt.lineno) or ctx.is_new_line(m, first_line):
                out.append(
                    finding(
                        "WC303",
                        Severity.ERROR,
                        m,
                        elt.lineno,
                        f"route `path({route_path!r})` for `{view_name}` duplicates `{first_name}` "
                        f"(line {first_line}): Django uses the first matching entry in `urlpatterns`",
                        f"Use a distinct path, or remove `{view_name}` ({m.path}:{elt.lineno}) "
                        f"or `{first_name}` ({m.path}:{first_line}).",
                        f"{m.name}.{view_name}",
                    )
                )
        else:
            seen[route_path] = (elt.lineno, view_name)
    return out


def _scan_module_duplicate_routes(ctx: CheckContext, m: Module, tree: object) -> list[Finding]:
    """Scan one module AST for duplicate route decorators, and for routes that an earlier one hides."""
    import ast

    assert isinstance(tree, ast.Module)
    seen: dict[tuple[tuple[str, ...], str, int, str], list[tuple[frozenset[str], int, str]]] = {}
    obj_gen: dict[tuple[tuple[str, ...], str], int] = {}
    known_routers: dict[tuple[tuple[str, ...], str], bool] = {}
    first_match: dict[tuple[tuple[str, ...], str], bool] = {}
    # Every route of an object so far, in order: (methods, path, line, handler).
    ordered: dict[tuple[tuple[str, ...], str, int], list[tuple[frozenset[str], str, int, str]]] = {}
    django_urls = _django_url_bindings(m)
    yield_findings: list[Finding] = []

    def visit_stmts(stmts: list[ast.stmt], scope: tuple[str, ...], in_branch: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                val = stmt.value
                for tgt in targets:
                    if isinstance(tgt, ast.Name):
                        key = (scope, tgt.id)
                        obj_gen[key] = obj_gen.get(key, 0) + 1
                        ctor = _assigned_router_kind(val) if val is not None else None
                        known_routers[key] = ctor in _KNOWN_ROUTER_CONSTRUCTORS
                        first_match[key] = _takes_first_match(m, val)
                        if (
                            not in_branch
                            and scope == ()
                            and tgt.id == "urlpatterns"
                            and val is not None
                            and (django_urls[0] or django_urls[1])
                        ):
                            yield_findings.extend(_scan_urlpatterns(ctx, m, val, *django_urls))
            elif isinstance(stmt, (ast.If, ast.Try)):
                if isinstance(stmt, ast.If):
                    visit_stmts(stmt.body, scope, True)
                    visit_stmts(stmt.orelse, scope, True)
                else:
                    visit_stmts(stmt.body, scope, True)
                    for h in stmt.handlers:
                        visit_stmts(h.body, scope, True)
                    visit_stmts(stmt.orelse, scope, True)
                    visit_stmts(stmt.finalbody, scope, True)
            elif isinstance(stmt, ast.ClassDef):
                visit_stmts(stmt.body, (*scope, f"class:{stmt.name}:{stmt.lineno}"), False)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                route = None if in_branch else _route_decorator(stmt)
                if route is not None:
                    dec, obj, route_path = route
                    obj_key = (scope, obj)
                    is_router = known_routers.get(obj_key, obj in _KNOWN_ROUTER_NAMES)
                    methods = _extract_route_methods(dec.func.attr, dec.keywords)
                    if is_router and methods is not None:
                        gen = obj_gen.get(obj_key, 0)
                        route_key = (scope, obj, gen, route_path)
                        entries = seen.setdefault(route_key, [])
                        for prev_methods, first_line, first_name in entries:
                            if methods & prev_methods:
                                if ctx.is_new_line(m, dec.lineno) or ctx.is_new_line(m, first_line):
                                    yield_findings.append(
                                        finding(
                                            "WC303",
                                            Severity.ERROR,
                                            m,
                                            dec.lineno,
                                            f"route `@{obj}.{dec.func.attr}({route_path!r})` on `{stmt.name}` duplicates `{first_name}` (line {first_line})",
                                            f"Use a distinct path or method, or remove the duplicate handler `{stmt.name}`.",
                                            f"{m.name}.{stmt.name}",
                                        )
                                    )
                                break
                        else:
                            if first_match.get(obj_key):
                                earlier = ordered.get((scope, obj, gen), [])
                                hidden = _hidden_route(ctx, m, earlier, methods, dec, stmt.name)
                                if hidden is not None:
                                    yield_findings.append(hidden)
                        entries.append((methods, dec.lineno, stmt.name))
                        ordered.setdefault((scope, obj, gen), []).append((methods, route_path, dec.lineno, stmt.name))
                visit_stmts(stmt.body, (*scope, f"fn:{stmt.name}:{stmt.lineno}"), False)

    visit_stmts(tree.body, (), False)
    return yield_findings


@dataclass(frozen=True)
class _SharedRoute:
    """A module-level route on a router that the module imports from another project module."""

    router: tuple[str, str]  # (defining module, name there)
    methods: frozenset[str]
    path: str
    module: Module
    line: int
    handler: str
    written: str  # the decorator, as it is in the file


def _top_level_bindings(tree: ast.Module, name: str) -> int:
    """How often module-level code, including its blocks, binds `name`."""
    count = 0
    stack: list[ast.AST] = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            count += node.name == name
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            count += sum((a.asname or a.name.split(".")[0]) == name for a in node.names)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            count += node.id == name
        stack.extend(ast.iter_child_nodes(node))
    return count


def _parse_module(ctx: CheckContext, path: str) -> ast.Module | None:
    try:
        return ast.parse((ctx.index.root / path).read_text(encoding="utf-8"), filename=path)
    except (OSError, SyntaxError, ValueError):
        return None


def _is_router_in(tree: ast.Module, name: str) -> bool:
    """Whether the module binds `name` once, to a new router object."""
    if _top_level_bindings(tree, name) != 1:
        return False
    for stmt in tree.body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                return _assigned_router_kind(stmt.value) in _KNOWN_ROUTER_CONSTRUCTORS
    return False


def _shared_routes(ctx: CheckContext, m: Module, routers: set[tuple[str, str]]) -> Iterator[_SharedRoute]:
    """The routes `m` declares on any of `routers`, imported with `from module import name`."""
    local = {
        imp.alias: (imp.module, imp.name)
        for imp in m.imports
        if (imp.module, imp.name) in routers and not (imp.in_try or imp.in_function or imp.type_checking or imp.in_main)
    }
    if not local or (tree := _parse_module(ctx, m.path)) is None:
        return
    local = {alias: router for alias, router in local.items() if _top_level_bindings(tree, alias) == 1}
    for stmt in tree.body:
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        route = _route_decorator(stmt)
        if route is None or route[1] not in local:
            continue
        dec, obj, path = route
        methods = _extract_route_methods(dec.func.attr, dec.keywords)
        if methods is not None:
            written = f"@{obj}.{dec.func.attr}({path!r})"
            yield _SharedRoute(local[obj], methods, path, m, dec.lineno, stmt.name, written)


def _duplicate_routes_across_files(ctx: CheckContext) -> Iterator[Finding]:
    """WC303: the same method and path declared in two files on one imported router object."""
    changed = [
        m for path in ctx.changes.changed_files if (m := ctx.index.by_path.get(path)) is not None and not m.is_test
    ]
    routers: set[tuple[str, str]] = set()
    for source, name in sorted({(i.module, i.name) for m in changed for i in m.imports if i.name}):
        defining = ctx.index.modules.get(source)
        if defining is None or name not in defining.top_bound_lines:
            continue
        tree = _parse_module(ctx, defining.path)
        if tree is not None and _is_router_in(tree, name):
            routers.add((source, name))
    if not routers:
        return
    new = [r for m in changed for r in _shared_routes(ctx, m, routers) if ctx.is_new_line(m, r.line)]
    if not new:
        return
    every = [
        r
        for m in sorted(ctx.index.modules.values(), key=lambda m: m.path)
        if not m.is_test
        for r in _shared_routes(ctx, m, {n.router for n in new})
    ]
    for route in new:
        for other in every:
            if (
                other.module.path == route.module.path
                or (other.router, other.path) != (route.router, route.path)
                or not (other.methods & route.methods)
            ):
                continue
            # When both are new, report the pair once: on the later file.
            if ctx.is_new_line(other.module, other.line) and other.module.path > route.module.path:
                continue
            source, name = route.router
            yield finding(
                "WC303",
                Severity.ERROR,
                route.module,
                route.line,
                f"route `{route.written}` on `{route.handler}` duplicates `{other.handler}` "
                f"({other.module.path}:{other.line}): both register on `{name}` from `{source}`, "
                "so the order of the imports decides which one answers",
                f"Use a distinct path or method, or remove `{route.handler}` ({route.module.path}:{route.line}) "
                f"or `{other.handler}` ({other.module.path}:{other.line}).",
                f"{route.module.name}.{route.handler}",
            )
            break


def _hidden_route(
    ctx: CheckContext,
    m: Module,
    earlier: list[tuple[frozenset[str], str, int, str]],
    methods: frozenset[str],
    dec: ast.Call,
    handler: str,
) -> Finding | None:
    """The finding for a route that no request reaches, because one of the `earlier` routes takes them all."""
    path = dec.args[0].value
    for first_methods, first_path, first_line, first_handler in earlier:
        if not (methods <= first_methods and _path_fits(first_path, path)):
            continue
        if not (ctx.is_new_line(m, dec.lineno) or ctx.is_new_line(m, first_line)):
            return None
        if first_methods <= methods and _path_fits(path, first_path):
            hint = f"Both match the same requests: use a distinct path or method, or remove `{handler}` or `{first_handler}`."
        else:
            hint = (
                f"Move `{handler}` above `{first_handler}` ({m.path}:{first_line}): the first route that fits is used."
            )
        return finding(
            "WC303",
            Severity.WARNING,
            m,
            dec.lineno,
            f"route `@{ast.unparse(dec.func)}({path!r})` on `{handler}` is never reached: "
            f"`{first_path}` on `{first_handler}` (line {first_line}) comes first and takes its requests",
            hint,
            f"{m.name}.{handler}",
        )
    return None


def _duplicate_routes(ctx: CheckContext) -> Iterator[Finding]:
    """WC303: a new route that an earlier one on the same object duplicates or hides."""
    import ast

    for path in ctx.changes.changed_files:
        m = ctx.index.by_path.get(path)
        if m is None or m.is_test:
            continue
        try:
            tree = ast.parse((ctx.index.root / path).read_text(encoding="utf-8"), filename=path)
        except (OSError, SyntaxError):
            continue
        yield from _scan_module_duplicate_routes(ctx, m, tree)


def missed_registrations(ctx: CheckContext) -> Iterator[Finding]:
    """WC303: a new module missing from the hub that registers all its siblings, or duplicate routes."""
    yield from _duplicate_routes(ctx)
    yield from _duplicate_routes_across_files(ctx)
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


def _application_imports(idx: ProjectIndex, importers: set[str]) -> bool:
    """Whether code other than tests is among the importers: a module, or a script such as `gui.pyw`."""
    return any((mod := idx.resolve(name)) is not None and not mod.is_test for name in importers)


def _is_alembic_env(idx: ProjectIndex, m: Module) -> bool:
    path = PurePosixPath(m.path)
    if path.name != "env.py":
        return False
    if any(imp.level == 0 and imp.module.partition(".")[0] == "alembic" for imp in m.imports):
        return True
    if idx.has_file(str(path.with_name("script.py.mako"))):
        return True
    versions = path.with_name("versions")
    if idx.staged_tree is not None:
        return str(versions) in idx.staged_tree.directories
    return (idx.root / versions).is_dir()


def _unwired_kind(ctx: CheckContext, m: Module) -> str:
    """'none' (nothing imports it), 'tests' (only tests do) or '' (wired or unknowable)."""
    idx = ctx.index
    if _is_alembic_env(idx, m) or idx.config_mentions(m.name) or _dynamic_discovery_near(ctx, m):
        return ""
    importers = idx.importers_of(m.name)
    if _application_imports(idx, importers):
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
        if idx.config_mentions(other.name) or _application_imports(idx, importers):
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


def _unused_added_parameters(ctx: CheckContext, m: Module) -> Iterator[Finding]:
    base = ctx.base_modules.get(m.path)
    if base is None:
        return
    for sym in m.symbols.values():
        old = base.symbols.get(sym.qualname)
        if old is None or old.kind != sym.kind:
            continue
        added = [name for name in sym.unread_parameters if name not in old.parameter_lines]
        if not added:
            continue
        if sym.kind == "method":
            owner = sym.qualname.rsplit(".", 1)[0]
            idx, cls = ctx.index, f"{m.name}.{owner}"
            if any((info := idx.class_info(d)) and sym.name in info[1].methods for d in idx.descendants(cls)):
                continue  # a subclass may read it
            bases = idx.class_bases(cls)
            if any(
                parent is None
                or (
                    hasattr(getattr(builtins, parent.fq, None), sym.name)
                    if parent.kind == "builtin"
                    else ctx.index.class_has_member(parent.fq, sym.name) is not False
                )
                for parent in bases
            ):
                continue
        for name in added:
            yield finding(
                "WC301",
                Severity.INFO,
                m,
                sym.parameter_lines[name],
                f"new parameter `{name}` is never read in `{sym.qualname}`",
                f"Use `{name}` in `{sym.qualname}` or remove it from the signature at {location(sym)}.",
                sym.qualname,
            )


def orphan_symbols(ctx: CheckContext) -> Iterator[Finding]:
    """WC301: unused new functions, classes and parameters."""
    cfg = ctx.config
    skip = _reported_modules(ctx)
    for m in ctx.changed_modules():
        if not ctx.is_library(m) or m.name in skip:
            continue
        yield from _unused_added_parameters(ctx, m)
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


_ENV_TEMPLATE_NAMES = (
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.dist",
    "env.example",
    ".env.local.example",
)
_ENV_DECL_RE = re.compile(r"^\s*(?:#\s*)?(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
_SYSTEM_ENV_VARS = frozenset(
    {
        "ALL_PROXY",
        "APPDATA",
        "BUILD_ID",
        "BUILD_NUMBER",
        "CI",
        "COLORTERM",
        "COLUMNS",
        "COMSPEC",
        "CONDA_PREFIX",
        "CONTINUOUS_INTEGRATION",
        "CURL_CA_BUNDLE",
        "DEBIAN_FRONTEND",
        "DISPLAY",
        "EDITOR",
        "FORCE_COLOR",
        "HOME",
        "HOSTNAME",
        "HOSTTYPE",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LINES",
        "LOCALAPPDATA",
        "LOGNAME",
        "NO_COLOR",
        "NO_PROXY",
        "OLDPWD",
        "OS",
        "PAGER",
        "PATH",
        "PATHEXT",
        "PROGRAMFILES",
        "PWD",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONHOME",
        "PYTHONIOENCODING",
        "PYTHONPATH",
        "PYTHONUNBUFFERED",
        "PYTHONUTF8",
        "REQUESTS_CA_BUNDLE",
        "RUNNER_ARCH",
        "RUNNER_OS",
        "RUNNER_TEMP",
        "RUNNER_TOOL_CACHE",
        "RUNNER_WORKSPACE",
        "SHELL",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "SYSTEMROOT",
        "TEMP",
        "TERM",
        "TF_BUILD",
        "TMP",
        "TMPDIR",
        "TZ",
        "USER",
        "USERNAME",
        "USERPROFILE",
        "VIRTUAL_ENV",
        "VISUAL",
        "WINDIR",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        "XDG_STATE_HOME",
        "all_proxy",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)
_SYSTEM_ENV_PREFIXES = (
    "AZURE_",
    "BITBUCKET_",
    "BUILDKITE_",
    "CI_",
    "CIRCLE_",
    "CODEBUILD_",
    "GITHUB_",
    "GITLAB_",
    "JENKINS_",
    "NOX_",
    "PIP_",
    "POETRY_",
    "PYTEST_",
    "TOX_",
    "TRAVIS_",
    "UV_",
)


def _is_system_env_var(name: str) -> bool:
    return name in _SYSTEM_ENV_VARS or name.startswith(_SYSTEM_ENV_PREFIXES)


def _read_text(ctx: CheckContext, rel: str, *, encoding: str = "utf-8") -> str | None:
    idx = ctx.index
    try:
        if idx.staged_tree is not None:
            text = idx.staged_tree.read([rel], idx.config.max_file_bytes).get(rel)
            if text is not None and encoding == "utf-8-sig":
                return text.lstrip("\ufeff")
            return text
        path = idx.root / rel
        if path.stat().st_size > idx.config.max_file_bytes:
            return None
        return path.read_text(encoding=encoding, errors="replace")
    except OSError:
        return None


def _env_templates_for(ctx: CheckContext, rel: str) -> list[str]:
    """Env template files visible from `rel`'s directory up to the repository root."""
    dirs: list[str] = []
    cur = PurePosixPath(rel).parent
    while True:
        d = cur.as_posix()
        dirs.append("" if d == "." else d)
        if d in (".", ""):
            break
        cur = cur.parent

    found: list[str] = []
    seen: set[str] = set()
    for d in dirs:
        for name in _ENV_TEMPLATE_NAMES:
            candidate = f"{d}/{name}" if d else name
            if candidate not in seen and ctx.index.has_file(candidate):
                seen.add(candidate)
                found.append(candidate)
    return found


def _parse_env_template(text: str) -> set[str]:
    names: set[str] = set()
    for line in text.lstrip("\ufeff").splitlines():
        match = _ENV_DECL_RE.match(line)
        if match:
            names.add(match.group(1))
    return names


def _environ_bindings(tree: ast.AST) -> tuple[set[str], set[str], set[str]]:
    """Return (os module aliases, `os.environ` aliases, `os.getenv` aliases) imported in `tree`."""
    os_aliases: set[str] = set()
    environ_aliases: set[str] = set()
    getenv_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    os_aliases.add(alias.asname or "os")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "os":
            for alias in node.names:
                if alias.name == "environ":
                    environ_aliases.add(alias.asname or "environ")
                elif alias.name == "getenv":
                    getenv_aliases.add(alias.asname or "getenv")
    return os_aliases, environ_aliases, getenv_aliases


def _is_environ_expr(node: ast.AST, os_aliases: set[str], environ_aliases: set[str]) -> bool:
    if isinstance(node, ast.Name) and node.id in environ_aliases:
        return True
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id in os_aliases
    )


def _is_keyerror_name(node: ast.AST) -> bool:
    name = node.id if isinstance(node, ast.Name) else (node.attr if isinstance(node, ast.Attribute) else "")
    return name in ("KeyError", "LookupError", "Exception", "BaseException")


def _catches_key_error(handlers: list[ast.ExceptHandler]) -> bool:
    for h in handlers:
        if h.type is None:
            return True
        targets = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
        if any(_is_keyerror_name(t) for t in targets):
            return True
    return False


def _suppresses_key_error(items: list[ast.withitem]) -> bool:
    for item in items:
        expr = item.context_expr
        if not isinstance(expr, ast.Call):
            continue
        func = expr.func
        func_name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
        if func_name == "suppress" and any(_is_keyerror_name(arg) for arg in expr.args):
            return True
    return False


def _const_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value:
        return node.value
    return None


def _dict_const_keys(node: ast.AST) -> set[str]:
    keys: set[str] = set()
    if isinstance(node, ast.Dict):
        for k in node.keys:
            if k is not None:
                name = _const_str(k)
                if name:
                    keys.add(name)
    elif isinstance(node, (ast.List, ast.Tuple)):
        for elt in node.elts:
            if isinstance(elt, (ast.Tuple, ast.List)) and len(elt.elts) == 2:
                name = _const_str(elt.elts[0])
                if name:
                    keys.add(name)
    return keys


def _module_guarded_or_set_env_vars(
    tree: ast.AST,
    os_aliases: set[str],
    environ_aliases: set[str],
    getenv_aliases: set[str],
) -> set[str]:
    """Env var names that the module itself sets, tests with `in`/`not in`, or reads via `.get`/`getenv`."""
    safe: set[str] = set()
    for node in ast.walk(tree):
        # os.environ["X"] = ...
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Store)
            and _is_environ_expr(node.value, os_aliases, environ_aliases)
        ):
            key = _const_str(node.slice)
            if key:
                safe.add(key)
        # os.environ |= {"X": ...}
        elif (
            isinstance(node, ast.AugAssign)
            and isinstance(node.op, ast.BitOr)
            and _is_environ_expr(node.target, os_aliases, environ_aliases)
        ):
            safe.update(_dict_const_keys(node.value))
        # "X" in os.environ / "X" not in os.environ
        elif isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            key = _const_str(node.left)
            if key and _is_environ_expr(node.comparators[0], os_aliases, environ_aliases):
                safe.add(key)
        # os.environ.get("X"), os.environ.setdefault("X", ...), os.environ.update(...), os.getenv("X"), os.putenv("X", ...)
        elif isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "update"
                and _is_environ_expr(func.value, os_aliases, environ_aliases)
            ):
                if node.args:
                    safe.update(_dict_const_keys(node.args[0]))
                for kw in node.keywords:
                    if kw.arg:
                        safe.add(kw.arg)
            elif (
                (
                    isinstance(func, ast.Attribute)
                    and func.attr in ("get", "setdefault")
                    and _is_environ_expr(func.value, os_aliases, environ_aliases)
                    and node.args
                )
                or (
                    isinstance(func, ast.Attribute)
                    and func.attr in ("getenv", "putenv")
                    and isinstance(func.value, ast.Name)
                    and func.value.id in os_aliases
                    and node.args
                )
                or isinstance(func, ast.Name)
                and func.id in getenv_aliases
                and node.args
            ):
                key = _const_str(node.args[0])
                if key:
                    safe.add(key)
    return safe


def _required_environ_reads(source: str) -> list[tuple[int, str]]:
    """Return `(line, name)` for unguarded `os.environ["NAME"]` loads in `source`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    os_aliases, environ_aliases, getenv_aliases = _environ_bindings(tree)
    if not os_aliases and not environ_aliases:
        return []

    safe_in_module = _module_guarded_or_set_env_vars(tree, os_aliases, environ_aliases, getenv_aliases)
    found: list[tuple[int, str]] = []

    def visit(node: ast.AST, in_keyerror_guard: bool) -> None:
        if isinstance(node, ast.Try):
            catches = in_keyerror_guard or _catches_key_error(node.handlers)
            for stmt in node.body:
                visit(stmt, catches)
            for handler in node.handlers:
                visit(handler, in_keyerror_guard)
            for stmt in node.orelse:
                visit(stmt, in_keyerror_guard)
            for stmt in node.finalbody:
                visit(stmt, in_keyerror_guard)
            return

        if isinstance(node, (ast.With, ast.AsyncWith)):
            suppressed = in_keyerror_guard or _suppresses_key_error(node.items)
            for item in node.items:
                visit(item, in_keyerror_guard)
            for stmt in node.body:
                visit(stmt, suppressed)
            return

        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and _is_environ_expr(node.value, os_aliases, environ_aliases)
        ):
            name = _const_str(node.slice)
            if name and not in_keyerror_guard and name not in safe_in_module:
                found.append((node.lineno, name))
            return

        for child in ast.iter_child_nodes(node):
            visit(child, in_keyerror_guard)

    visit(tree, False)
    return found


def _missing_env_example_vars(ctx: CheckContext) -> Iterator[Finding]:
    """WC304: a new `os.environ["X"]` lookup missing from `.env.example` / `.env.sample` / `.env.template`."""
    template_vars_cache: dict[str, set[str]] = {}
    base_vars: set[str] = set()
    for rel, base_src in ctx.changes.base_sources.items():
        if rel.endswith(PYTHON_SUFFIXES) and base_src:
            base_vars.update(name for _, name in _required_environ_reads(base_src))

    for m in ctx.changed_modules():
        if m.is_test:
            continue
        templates = _env_templates_for(ctx, m.path)
        if not templates:
            continue
        source = _read_text(ctx, m.path)
        if not source:
            continue

        documented: set[str] = set()
        for rel in templates:
            if rel not in template_vars_cache:
                text = _read_text(ctx, rel, encoding="utf-8-sig") or ""
                template_vars_cache[rel] = _parse_env_template(text)
            documented.update(template_vars_cache[rel])

        primary_template = templates[0]
        reported: set[str] = set()
        for line, name in _required_environ_reads(source):
            if (
                not ctx.is_new_line(m, line)
                or name in base_vars
                or name in documented
                or name in reported
                or _is_system_env_var(name)
            ):
                continue
            reported.add(name)
            yield finding(
                "WC304",
                Severity.WARNING,
                m,
                line,
                f"new environment variable `{name}` is read via `os.environ[{name!r}]`, "
                f"but is missing from `{primary_template}`",
                f"Add `{name}=` to `{primary_template}`, or use `os.environ.get({name!r})` if it is optional.",
                name,
            )


def co_change_missed(ctx: CheckContext) -> Iterator[Finding]:
    """WC304: files that history says change together, changed apart, or new env vars missing from `.env.example`."""
    if not ctx.changes.changed_files:
        return
    yield from _missing_env_example_vars(ctx)
    history = ctx.history
    if history is None:
        return
    touched = ctx.touched_paths()
    for rule in history.missed_partners(touched, min_support=5, min_confidence=0.9):
        partner = rule.consequent
        if partner in touched or not ctx.index.has_file(partner) or rule.antecedent in ctx.changes.new_files:
            continue
        code = partner.endswith(PYTHON_SUFFIXES)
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
            if idx.referencing_modules(sym.name) or sym.name in idx.template_refs:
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
