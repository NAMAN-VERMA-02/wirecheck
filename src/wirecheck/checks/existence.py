"""Existence contracts (WC1xx): everything new code uses must exist."""

from __future__ import annotations

import ast
import builtins
import os
import re
import sys
import tomllib
from collections.abc import Iterator
from fnmatch import fnmatch
from functools import cache
from pathlib import PurePosixPath

from ..deps import _NEWER_STDLIB
from ..gitdiff import PYTHON_SUFFIXES, ChangeSet, decode_source, decode_text
from ..index import list_files
from ..model import Finding, HiddenUse, ImportRef, Module, NameUse, Severity
from ..pyparse import _SUPPRESS_RE, _ignored_rules
from . import CheckContext, bound_spec, close_matches, did_you_mean, finding, signature_hint
from .wiring import _read_text

_BUILTIN_NAMES = set(dir(builtins)) | {
    "__file__",
    "__name__",
    "__doc__",
    "__builtins__",
    "__spec__",
    "__cached__",
    "__loader__",
    "__package__",
    "__path__",
    "__annotations__",
    "__dict__",
    "__class__",
    "__qualname__",
    "__module__",
    "__debug__",
    "__all__",
    "WindowsError",  # only defined on Windows; an alias of OSError there
    "reveal_type",
    "reveal_locals",
}

_DATABRICKS_NAMES = frozenset(
    {
        "spark",
        "sc",
        "dbutils",
        "display",
        "displayHTML",
        "sqlContext",
        "table",
    }
)

# Names added to existing standard-library modules, independent of the
# Python version running wirecheck. See the Python library reference:
# https://docs.python.org/3.12/library/itertools.html
# https://docs.python.org/3.12/library/typing.html
# https://docs.python.org/3.11/library/enum.html
_NEWER_STDLIB_NAMES = {
    ("itertools", "batched"): ((3, 12), ""),
    ("itertools", "pairwise"): ((3, 10), ""),
    ("typing", "Self"): ((3, 11), "typing_extensions"),
    ("typing", "override"): ((3, 12), "typing_extensions"),
    ("typing", "TypeGuard"): ((3, 10), "typing_extensions"),
    ("typing", "ParamSpec"): ((3, 10), "typing_extensions"),
    ("enum", "StrEnum"): ((3, 11), ""),
}

# Only the aliases exported before 3.10, not later additions to collections.abc.
_REMOVED_STDLIB_NAMES = {
    ("collections", name): ("3.10", f"collections.abc.{name}")
    for name in [
        "Awaitable",
        "Coroutine",
        "AsyncIterable",
        "AsyncIterator",
        "AsyncGenerator",
        "Hashable",
        "Iterable",
        "Iterator",
        "Generator",
        "Reversible",
        "Sized",
        "Container",
        "Callable",
        "Collection",
        "Set",
        "MutableSet",
        "Mapping",
        "MutableMapping",
        "MappingView",
        "KeysView",
        "ItemsView",
        "ValuesView",
        "Sequence",
        "MutableSequence",
        "ByteString",
    ]
}
_REMOVED_STDLIB_NAMES.update(
    {
        ("inspect", "getargspec"): ("3.11", "inspect.getfullargspec"),
        ("asyncio", "coroutine"): ("3.11", "async def"),
    }
)


# Modules that Python itself removed: (first version without it, what to use instead).
_REMOVED_STDLIB = {
    "aifc": ("3.13", ""),
    "asynchat": ("3.12", "`asyncio`"),
    "asyncore": ("3.12", "`asyncio`"),
    "audioop": ("3.13", ""),
    "binhex": ("3.11", ""),
    "cgi": ("3.13", "`urllib.parse` or `email.message`"),
    "cgitb": ("3.13", ""),
    "chunk": ("3.13", ""),
    "crypt": ("3.13", "`hashlib`"),
    "distutils": ("3.12", "`setuptools`, `shutil` or `packaging`"),
    "formatter": ("3.10", ""),
    "imghdr": ("3.13", ""),
    "imp": ("3.12", "`importlib`"),
    "lib2to3": ("3.13", ""),
    "mailcap": ("3.13", ""),
    "msilib": ("3.13", ""),
    "nis": ("3.13", ""),
    "nntplib": ("3.13", ""),
    "ossaudiodev": ("3.13", ""),
    "parser": ("3.10", "`ast`"),
    "pipes": ("3.13", "`subprocess` or `shlex.quote`"),
    "smtpd": ("3.12", "`aiosmtpd` from PyPI"),
    "sndhdr": ("3.13", ""),
    "spwd": ("3.13", ""),
    "sunau": ("3.13", ""),
    "symbol": ("3.10", "`ast`"),
    "telnetlib": ("3.13", ""),
    "uu": ("3.13", "`base64`"),
    "xdrlib": ("3.13", ""),
}

# These names are intentional in practice: CPython's test package and the
# standard-library module that prints the Zen of Python.
_STDLIB_SHADOW_SKIP = frozenset({"test", "this"})

# Modules that only exist inside another program (embedded Python / host runtime)
# and are not distributed on PyPI in that form.
_HOST_SUPPLIED_MODULES = frozenset(
    {
        "bpy",  # Blender
        "bmesh",  # Blender
        "mathutils",  # Blender
        "gdb",  # GDB
        "lldb",  # LLDB
        "idaapi",  # IDA Pro
        "idc",  # IDA Pro
        "maya",  # Autodesk Maya
        "nuke",  # Nuke
        "FreeCAD",  # FreeCAD
        "qgis",  # QGIS
        "arcpy",  # ArcGIS
        "sublime",  # Sublime Text
        "vim",  # Vim
        "xbmcgui",  # Kodi
        "hou",  # SideFX Houdini
        "unreal",  # Unreal Engine
        "machine",  # MicroPython
        "micropython",  # MicroPython
    }
)


def _public_names(m: Module) -> set[str]:
    return {n for n in (set(m.symbols) | m.top_bound) if "." not in n}


def _children(ctx: CheckContext, parent: str) -> set[str]:
    return {n.rsplit(".", 1)[-1] for n in ctx.index.modules if n.rpartition(".")[0] == parent}


def _missing_module_hint(ctx: CheckContext, module: str, name: str | None) -> str:
    """Ground truth for an import of a module that does not exist."""
    parent = module.rpartition(".")[0]
    siblings = _children(ctx, parent)
    hint = did_you_mean(module.rsplit(".", 1)[-1], siblings)
    if name and name != "*":
        homes = sorted(
            s.module for s in ctx.index.all_symbols() if s.name == name and "." not in s.qualname and s.module
        )
        if homes:
            hint = (hint + " " if hint else "") + f"`{name}` is defined in `{homes[0]}`."
        else:
            hint = (
                hint + " " if hint else ""
            ) + f"Nothing in the project defines `{name}`; write it or drop the import."
    if not hint:
        where = f"`{parent}`" if parent else "the project"
        listed = ", ".join(f"`{c}`" for c in sorted(siblings)[:8])
        hint = f"Modules in {where}: {listed}." if listed else "Run `wirecheck map` to see the modules."
    return hint


def merge_conflicts(changes: ChangeSet) -> Iterator[Finding]:
    """Detect complete merge conflict sequences in added text lines."""
    for path in changes.changed_files:
        if path.endswith(PYTHON_SUFFIXES):
            continue

        if changes.staged:
            source = changes.current_sources.get(path)
            if source is None:
                continue
        else:
            file = changes.root / path
            try:
                if file.is_symlink():
                    continue
                raw = file.read_bytes()
            except OSError:
                continue

            if b"\0" in raw[:8000]:
                continue

            source = decode_text(raw)

        start = None
        separator = False
        added = changes.added_lines.get(path, set())

        for number, line in enumerate(source.splitlines(), 1):
            if number not in added:
                continue

            if re.fullmatch(r"<{7}(?:\s+.*)?", line):
                start = number
                separator = False

            elif start is not None and line.rstrip() == "=======":
                separator = True

            elif re.fullmatch(r">{7}(?:\s+.*)?", line):
                if start is not None and separator:
                    yield finding(
                        "WC100",
                        Severity.ERROR,
                        path,
                        start,
                        "Unresolved merge conflict markers",
                        "Resolve the merge conflict and remove the markers.",
                    )

                start = None
                separator = False


def syntax_errors(ctx: CheckContext) -> Iterator[Finding]:
    """WC100: changed files that Python cannot parse (nothing else can be checked in them)."""
    python = f"Python {sys.version_info.major}.{sys.version_info.minor}"
    for path in ctx.changes.changed_files:
        m = ctx.index.module_at(path)
        if m is None or not m.parse_error or ctx.is_test_data(path):
            continue
        base = ctx.base_modules.get(path)
        line = m.parse_error_line or 1
        if base is not None and base.parse_error:
            yield finding(
                "WC100",
                Severity.INFO,
                m,
                line,
                f"{python} cannot parse this file ({m.parse_error}, line {line}); it also failed before the change",
                "wirecheck cannot check this file until it parses.",
            )
            continue
        yield finding(
            "WC100",
            Severity.ERROR,
            m,
            line,
            f"{python} cannot parse this file: {m.parse_error} (line {line})",
            "If the project requires a newer Python, run wirecheck with that version. Otherwise, fix the syntax error.",
        )


# `ast.TypeAlias` does not exist before Python 3.12. An older Python cannot parse the statement either,
# so there `syntax_errors` reports the file.
_TYPE_ALIAS = getattr(ast, "TypeAlias", ())


def _newer_syntax_in(tree: ast.Module) -> Iterator[tuple[str, tuple[int, int], list[int]]]:
    """(construct, first Python that has it, the lines where its new syntax is written)."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Match):
            yield "`match`", (3, 10), [node.lineno]
        elif isinstance(node, ast.TryStar):
            yield "`except*`", (3, 11), [handler.lineno for handler in node.handlers]
        elif isinstance(node, _TYPE_ALIAS):
            yield "a `type` alias statement", (3, 12), [node.lineno]
        elif params := getattr(node, "type_params", None):
            yield "a type parameter list such as `[T]`", (3, 12), [param.lineno for param in params]


def _parsed(source: str | None) -> ast.Module | None:
    if not source:
        return None
    try:
        return ast.parse(source.removeprefix("\ufeff"))
    except (SyntaxError, ValueError):
        return None


def _meant_for_newer_python(ctx: CheckContext, m: Module, needed: tuple[int, int]) -> bool:
    """The project says that this one file is only for a newer Python."""
    folders = PurePosixPath(m.path).parents
    if m.is_test and any(
        "collect_ignore" in (_read_text(ctx, (folder / "conftest.py").as_posix()) or "") for folder in folders
    ):
        return True  # pytest leaves some test files out, commonly those the running Python cannot parse
    for folder in folders:
        text = _read_text(ctx, (folder / "pyproject.toml").as_posix())
        if text is None:
            continue
        try:
            targets = tomllib.loads(text)
        except ValueError:
            return False
        for key in ("tool", "ruff", "per-file-target-version"):
            targets = targets.get(key)
            if not isinstance(targets, dict):
                return False
        rel = PurePosixPath(m.path).relative_to(folder).as_posix()
        for pattern, target in targets.items():
            if fnmatch(rel, pattern) or fnmatch(PurePosixPath(rel).name, pattern):
                found = re.fullmatch(r"py(\d)(\d+)", str(target))
                return bool(found) and (int(found[1]), int(found[2])) >= needed
        return False
    return False


def newer_syntax(ctx: CheckContext) -> Iterator[Finding]:
    """WC100: new syntax that the oldest Python in `requires-python` cannot parse."""
    for m in ctx.changed_modules():
        if m.language != "python" or m.path in ctx.notebooks or m.path.endswith(".pyi"):
            continue  # a stub is read by type checkers and never run
        lowest = ctx.deps.min_python(m.path)
        if lowest is None or lowest >= (3, 12):
            continue
        source = _read_text(ctx, m.path)
        tree = _parsed(source)
        if tree is None or re.search(r"^# /// script\s*$", source, re.MULTILINE):
            continue  # inline script metadata (PEP 723) gives the script its own `requires-python`
        base = _parsed(ctx.changes.base_sources.get(m.path))
        # A file that already had the construct could not be imported on the old versions before.
        had = {what for what, _, _ in _newer_syntax_in(base)} if base is not None else set()
        for what, needed, lines in sorted(_newer_syntax_in(tree), key=lambda found: found[2][0]):
            line = next((n for n in lines if ctx.is_new_line(m, n)), None)
            if line is None or lowest >= needed or what in had:
                continue
            if _imported_under_a_guard(ctx, m) or _meant_for_newer_python(ctx, m, needed):
                continue
            had.add(what)  # one warning for each construct in a file
            version = "{}.{}".format(*needed)
            oldest = "{}.{}".format(*lowest)
            yield finding(
                "WC100",
                Severity.WARNING,
                m,
                line,
                f"{what} needs Python {version}, but `requires-python` allows Python {oldest}",
                f"Python {oldest} cannot import this file. Write it without {what}, "
                f"or raise `requires-python` to `>={version}`.",
            )


def wc100(ctx: CheckContext) -> Iterator[Finding]:
    yield from syntax_errors(ctx)
    yield from newer_syntax(ctx)


def _candidate_paths(ctx: CheckContext, dotted: str) -> list[str]:
    rel = dotted.replace(".", "/")
    out = []
    for sr in ctx.index.source_roots:
        base = rel if sr == "." else f"{sr}/{rel}"
        out += [f"{base}.py", f"{base}/__init__.py", f"{base}.pyi", f"{base}.pyx"]
    return out


def _same_case(ctx: CheckContext, rel: str) -> bool:
    """Windows and macOS find `app/users.py` for `app/Users.py`; Python does not import it."""
    path = ctx.index.root / rel
    return ctx.index.staged_tree is not None or path.name in os.listdir(path.parent)


def _on_disk(ctx: CheckContext, dotted: str) -> bool:
    """The module has a file, though perhaps one we do not read: Cython, a lone stub, or an excluded file."""
    return any(ctx.index.has_file(p) and _same_case(ctx, p) for p in _candidate_paths(ctx, dotted))


def files_for_module(ctx: CheckContext, dotted: str) -> list[str]:
    """Every indexed file whose path ends like `dotted` (`a/b/c.py` or `a/b/c/__init__.py`).

    Monorepos hold several packages with the same import name (namespace packages split
    across `packages/*`, one `unit_tests` package per connector), so a module name can have
    more than one file. Only used before reporting, so a linear scan is fine.
    """
    rel = dotted.replace(".", "/")
    tails = (f"{rel}.py", f"{rel}/__init__.py", f"{rel}.pyi")
    paths = (*ctx.index.by_path, *ctx.index.scripts)  # `my-notebooks/helper.py` is no module name, but importable there
    return [p for p in paths if p in tails or p.endswith(tuple("/" + t for t in tails))]


def defined_in_any_copy(ctx: CheckContext, dotted: str, name: str) -> bool:
    """True when some file that may be `dotted` defines `name`, or has `name` as a submodule."""
    idx = ctx.index
    submodule = f"{dotted}.{name}"
    if (
        submodule in ctx.deps.maturin_modules
        or submodule in ctx.deps.generated_version_modules
        or files_for_module(ctx, submodule)
        or _on_disk(ctx, submodule)
    ):
        return True
    for path in files_for_module(ctx, dotted):
        mod = idx.module_at(path)
        if mod is not None and idx.module_defines(mod, name) is not False:
            return True
    return False


def unknowable_module(ctx: CheckContext, dotted: str) -> bool:
    """A module we cannot judge: it may be a third-party library of the same name, or generated."""
    if dotted in ctx.deps.maturin_modules:
        return True  # compiled by Maturin, with unknown exports
    if dotted in ctx.deps.generated_version_modules:
        return True  # generated at build time (Hatch VCS, setuptools-scm, PDM)
    top = dotted.split(".")[0]
    if ctx.deps.is_external(top):
        return True  # e.g. a Home Assistant integration named after the library it wraps
    if ctx.deps.declares_namespace_part(dotted):
        return True  # e.g. `poetry.core` from the declared `poetry-core`, inside the `poetry` project
    if files_for_module(ctx, dotted):
        return True  # the file exists under a source root we did not detect (monorepos)
    if _on_disk(ctx, dotted):
        return True  # on disk but not indexed (excluded, too large, untracked by choice)
    return ctx.index.is_ignored(_candidate_paths(ctx, dotted))  # generated code such as protobuf or schema classes


def _generated_submodule(ctx: CheckContext, target: Module, name: str) -> bool:
    """`name` is a file in the package `target` that git ignores, such as `thing_pb2`, so it is made by a tool."""
    return target.is_package and ctx.index.is_ignored(_candidate_paths(ctx, f"{target.name}.{name}"))


def _top_level_import_graph(
    ctx: CheckContext,
) -> dict[str, list[tuple[str, str | None, int]]]:
    """Build unconditional top-level from-import dependencies."""
    graph: dict[str, list[tuple[str, str | None, int]]] = {}

    for module in (*ctx.index.by_path.values(), *ctx.index.scripts.values()):
        for imp in module.imports:
            if (
                imp.in_function
                or imp.in_main
                or imp.type_checking
                or imp.in_try
                or imp.is_star
                or imp.name is None
                or not imp.module
            ):
                continue

            submodule = ctx.index.resolve(f"{imp.module}.{imp.name}")
            target = submodule or ctx.index.resolve(imp.module)
            if target is not None:
                # A submodule import is not a binding request from its parent.
                imported_name = None if submodule is not None else imp.name
                graph.setdefault(module.name, []).append((target.name, imported_name, imp.line))

    return graph


def _top_level_import_path(
    graph: dict[str, list[tuple[str, str | None, int]]],
    start: str,
    goal: str,
) -> tuple[list[str], list[tuple[str, str | None, int]]] | None:
    """Find a dependency path and retain each edge's imported name and line."""
    from collections import deque

    if start == goal:
        return [start], []

    queue = deque([start])
    visited = {start}
    parent: dict[str, tuple[str, str | None, int]] = {}

    while queue:
        current = queue.popleft()
        for dependency, imported_name, line in graph.get(current, []):
            if dependency in visited:
                continue

            visited.add(dependency)
            parent[dependency] = (current, imported_name, line)

            if dependency == goal:
                path = [goal]
                edges = []
                node = goal
                while node != start:
                    previous, name, edge_line = parent[node]
                    edges.append((node, name, edge_line))
                    path.append(previous)
                    node = previous
                path.reverse()
                edges.reverse()
                return path, edges

            queue.append(dependency)

    return None


def unresolved_imports(ctx: CheckContext) -> Iterator[Finding]:
    """WC101: imports of project modules or names that do not exist."""
    idx = ctx.index
    import_graph = _top_level_import_graph(ctx)
    for m in (*ctx.changed_modules(), *ctx.changed_notebooks()):
        for imp in m.imports:
            if imp.in_try or imp.in_main or not ctx.is_new_line(m, imp.line) or not idx.is_project_module(imp.module):
                continue

            if imp.name is not None and not imp.is_star and not imp.in_function and not imp.type_checking:
                # Importing a project submodule through its package is not
                # a dependency on the package itself.
                submodule = idx.resolve(f"{imp.module}.{imp.name}")
                target = idx.resolve(imp.module)

                if submodule is None and target is not None:
                    cycle = _top_level_import_path(import_graph, target.name, m.name)
                    if cycle is not None:
                        path, edges = cycle

                        # The circle loads when it can start at some module that has bound the
                        # requested name before its own import in the circle. Which module comes
                        # first is not known, so report only when no start works.
                        ring = [(target.name, imp.name, imp.line), *edges]
                        safe = False
                        for i, (destination, imported_name, _line) in enumerate(ring):
                            loaded = idx.resolve(destination)
                            bound_line = loaded.top_bound_lines.get(imported_name, 0) if loaded else 0
                            if imported_name is None or 0 < bound_line < ring[(i + 1) % len(ring)][2]:
                                safe = True
                                break

                        if safe:
                            continue

                        route = " -> ".join(path)
                        yield finding(
                            "WC101",
                            Severity.WARNING,
                            m,
                            imp.line,
                            f"This `from` import may create a circular import: `{m.name}` -> {route}",
                            "The dependency cycle is statically visible, but whether it causes an ImportError depends on import order and whether the requested names are bound before the cycle returns.",
                            f"{m.name}->{route}",
                        )

            target = idx.resolve(imp.module)
            if imp.name is None or imp.is_star:
                if target is not None:
                    continue
                parent_name, _, last = imp.module.rpartition(".")
                parent = idx.resolve(parent_name) if parent_name else None
                if parent is not None and idx.module_defines(parent, last) is not False:
                    continue
                if any(n.startswith(imp.module + ".") for n in idx.modules):
                    continue  # namespace package
                if unknowable_module(ctx, imp.module):
                    continue
                yield finding(
                    "WC101",
                    Severity.ERROR,
                    m,
                    imp.line,
                    f"`{imp.module}` is not a module in this project",
                    did_you_mean(last, _children(ctx, parent_name)) or "Run `wirecheck map` to see the modules.",
                    imp.module,
                )
                continue
            if target is None:
                submodule = f"{imp.module}.{imp.name}"
                if submodule in idx.modules:
                    continue
                if unknowable_module(
                    ctx, submodule if any(n.startswith(imp.module + ".") for n in idx.modules) else imp.module
                ):
                    continue
                if any(n.startswith(imp.module + ".") for n in idx.modules):
                    yield finding(
                        "WC101",
                        Severity.ERROR,
                        m,
                        imp.line,
                        f"`{imp.name}` does not exist in `{imp.module}`",
                        did_you_mean(imp.name, _children(ctx, imp.module)),
                        submodule,
                    )
                else:
                    yield finding(
                        "WC101",
                        Severity.ERROR,
                        m,
                        imp.line,
                        f"`{imp.module}` is not a module in this project",
                        _missing_module_hint(ctx, imp.module, imp.name),
                        imp.module,
                    )
                continue
            if idx.module_defines(target, imp.name) is False:
                if defined_in_any_copy(ctx, imp.module, imp.name):
                    continue  # another package of the same name defines it (monorepos)
                if target.is_package and ctx.deps.is_external(imp.module.split(".")[0]):
                    continue  # a namespace shared with an installed library, e.g. `opentelemetry`
                if _generated_submodule(ctx, target, imp.name):
                    continue
                hint = did_you_mean(imp.name, _public_names(target))
                yield finding(
                    "WC101",
                    Severity.ERROR,
                    m,
                    imp.line,
                    f"`{imp.name}` is not defined in `{imp.module}` ({target.path})",
                    hint or f"Check `{target.path}` for the real name.",
                    f"{imp.module}.{imp.name}",
                )

        for dynamic in m.dynamic_import_calls:
            if dynamic.in_try or not ctx.is_new_line(m, dynamic.line):
                continue
            module = dynamic.module
            if not idx.is_project_module(module) or idx.resolve(module) is not None:
                continue
            parent_name, _, last = module.rpartition(".")
            parent = idx.resolve(parent_name) if parent_name else None
            if parent is not None and idx.module_defines(parent, last) is not False:
                continue
            if any(n.startswith(module + ".") for n in idx.modules):
                continue
            if unknowable_module(ctx, module):
                continue
            yield finding(
                "WC101",
                Severity.ERROR,
                m,
                dynamic.line,
                f"`{module}` is not a module in this project",
                did_you_mean(last, _children(ctx, parent_name)) or "Run `wirecheck map` to see the modules.",
                module,
            )

        for patch in m.patch_targets:
            if patch.receiver or patch.in_try or not ctx.is_new_line(m, patch.line):
                continue
            problem = _missing_patch_target(ctx, patch.target)
            if problem is not None:
                message, hint, missing = problem
                yield finding("WC101", Severity.ERROR, m, patch.line, message, hint, missing)


def _script_entries(text: str) -> dict[tuple[str, str], str]:
    """Read only the three supported script tables, including their dotted-key forms."""
    data = tomllib.loads(text)
    entries = {}
    for table in ("project.scripts", "project.gui-scripts", "tool.poetry.scripts"):
        values = data
        for part in table.split("."):
            values = values.get(part) if isinstance(values, dict) else None
        if isinstance(values, dict):
            entries.update({(table, key): value for key, value in values.items() if isinstance(value, str)})
    return entries


def _script_entry_line(lines: list[str], entry: tuple[str, str], value: str, read=_script_entries) -> int:
    """Locate a simple entry in its table, not another entry with the same value."""
    header = ""
    for number, raw in enumerate(lines, 1):
        stripped = raw.strip()
        if stripped.startswith("["):
            header = raw
        if "=" not in raw or stripped.startswith("#") or (value not in raw and "\\" not in raw):
            continue
        try:
            if read(f"{header}\n{raw}").get(entry) == value:
                return number
        except tomllib.TOMLDecodeError:
            continue
    return next((n for n, raw in enumerate(lines, 1) if value in raw and not raw.lstrip().startswith("#")), 1)


def unresolved_script_entries(ctx: CheckContext) -> Iterator[Finding]:
    """WC101: newly declared simple script entry points must resolve in this project."""
    idx = ctx.index
    for path in ctx.changes.changed_files:
        if PurePosixPath(path).name != "pyproject.toml" or ctx.config.is_excluded(path) or ctx.is_test_data(path):
            continue
        if ctx.changes.staged:
            text = ctx.changes.current_sources.get(path, "")
        else:
            try:
                file = idx.root / path
                if file.stat().st_size > ctx.config.max_file_bytes:
                    continue
                text = file.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
        try:
            old = _script_entries(ctx.changes.base_sources.get(path) or "")
            new = _script_entries(text)
        except tomllib.TOMLDecodeError:
            continue
        lines = text.splitlines()
        for entry, value in new.items():
            if old.get(entry) == value:
                continue
            module, _, name = (part.strip() for part in value.partition(":"))
            if not name.isidentifier() or not all(part.isidentifier() for part in module.split(".")):
                continue  # extras, dotted attributes and non-object script entries
            if not idx.is_project_module(module):
                continue
            line = _script_entry_line(lines, entry, value)
            ignore = _SUPPRESS_RE.search(lines[line - 1]) if lines else None
            if ignore and _ignored_rules(ignore[1]) & {"*", "WC101"}:
                continue
            target = idx.resolve(module)
            if target is None:
                parent_name, _, last = module.rpartition(".")
                parent = idx.resolve(parent_name) if parent_name else None
                if parent is not None and idx.module_defines(parent, last) is not False:
                    continue
                if any(n.startswith(module + ".") for n in idx.modules) or unknowable_module(ctx, module):
                    continue
                yield finding(
                    "WC101",
                    Severity.ERROR,
                    path,
                    line,
                    f"`{module}` is not a module in this project (script entry point `{entry[1]}`)",
                    _missing_module_hint(ctx, module, name),
                    module,
                )
            elif idx.module_defines(target, name) is False:
                if (
                    defined_in_any_copy(ctx, module, name)
                    or name in idx.foreign_attr_stores
                    or (target.is_package and ctx.deps.is_external(module.split(".")[0]))
                    or module in ctx.deps.maturin_modules
                ):
                    continue
                yield finding(
                    "WC101",
                    Severity.ERROR,
                    path,
                    line,
                    f"`{name}` is not defined in `{module}` ({target.path})",
                    did_you_mean(name, _public_names(target)) or f"Check `{target.path}` for the real name.",
                    f"{module}.{name}",
                )


def stdlib_module_shadowing(ctx: CheckContext) -> Iterator[Finding]:
    """WC101: a new source-root module must not shadow a standard-library module."""
    for m in ctx.changed_modules(importable_only=True):
        # Only a genuinely new file can introduce a new import-name collision.
        if m.path not in ctx.base_modules or ctx.base_modules[m.path] is not None:
            continue

        path = PurePosixPath(m.path)
        if path.name == "__init__.py":
            # A top-level package such as json/__init__.py is also a module.
            name = path.parent.name
            source_root = path.parent.parent.as_posix()
        else:
            name = path.stem
            source_root = path.parent.as_posix()

        if source_root not in ctx.index.source_roots or m.name != name:
            continue
        if name not in sys.stdlib_module_names or name in _STDLIB_SHADOW_SKIP:
            continue

        yield finding(
            "WC101",
            Severity.WARNING,
            m,
            1,
            f"new project module `{name}` shadows a Python standard-library module of the same name",
            f"Rename this module (for example, `{name}_helpers.py`). A package-local module such as "
            f"`app/{name}.py` is imported as `app.{name}` and does not cause this top-level collision.",
            name,
        )


_FLASK_ROUTE_ATTRS = frozenset({"route", "get", "post", "put", "delete", "patch"})


def _const_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _flask_url_for_names(tree: ast.AST) -> set[str]:
    """Return local names bound to `flask.url_for` in a module AST."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "flask":
            for alias in node.names:
                if alias.name == "url_for":
                    names.add(alias.asname or alias.name)
    return names


def _has_dynamic_flask_routing(tree: ast.AST) -> bool:
    """Return True if the module uses Flask routing patterns we cannot statically enumerate."""
    on_functions = {
        id(dec)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for dec in node.decorator_list
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "view_functions":
            return True
        if isinstance(node, ast.Call):
            # `app.route(p)(view)`, a helper around it, or a class as in Flask-RESTX
            if isinstance(node.func, ast.Attribute) and node.func.attr == "route" and id(node) not in on_functions:
                return True
            if (
                isinstance(node.func, ast.Call)
                and isinstance(node.func.func, ast.Attribute)
                and node.func.func.attr in _FLASK_ROUTE_ATTRS
            ):
                return True
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"add_resource", "endpoint"}:
                return True
            if isinstance(node.func, ast.Name) and node.func.id == "Rule":
                return True
            if isinstance(node.func, ast.Attribute) and node.func.attr == "Rule":
                return True
    return False


def _collect_flask_views(ctx: CheckContext) -> set[str] | None:
    """Return known Flask endpoint names, or None if unreadable routing is present."""
    views: set[str] = {"static"}
    for mod in ctx.index.modules.values():
        if mod.is_test:
            continue
        try:
            source = (ctx.index.root / mod.path).read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(source)
        except (OSError, SyntaxError):
            return None
        if _has_dynamic_flask_routing(tree):
            return None
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and dec.func.attr in _FLASK_ROUTE_ATTRS
                    ):
                        ep = next((kw.value for kw in dec.keywords if kw.arg == "endpoint"), None)
                        ep_name = _const_str(ep) if ep is not None else node.name
                        if ep_name is None:
                            return None
                        views.add(ep_name)
            elif (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_url_rule"
            ):
                ep = next((kw.value for kw in node.keywords if kw.arg == "endpoint"), None)
                if ep is not None:
                    ep_name = _const_str(ep)
                    if ep_name is None:
                        return None
                    views.add(ep_name)
                elif len(node.args) >= 2:
                    ep_name = _const_str(node.args[1])
                    if ep_name is None:
                        return None
                    views.add(ep_name)
                else:
                    return None
    # Without a single view the app lives somewhere else, e.g. in an installed package.
    return views if len(views) > 1 else None


def missing_url_for_views(ctx: CheckContext) -> Iterator[Finding]:
    """WC101: `flask.url_for("name")` referencing a Flask view that does not exist."""
    calls: list[tuple[Module, int, str]] = []
    changed = set(ctx.changes.changed_files) | set(ctx.changes.new_files)
    for path in sorted(changed):
        mod = ctx.index.by_path.get(path)
        if mod is None or mod.is_test:
            continue
        try:
            source = (ctx.index.root / mod.path).read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(source)
        except (OSError, SyntaxError):
            continue
        url_for_names = _flask_url_for_names(tree)
        if not url_for_names:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if not (isinstance(node.func, ast.Name) and node.func.id in url_for_names):
                continue
            if not node.args or not (mod.path in ctx.changes.new_files or ctx.is_new_line(mod, node.lineno)):
                continue
            target = _const_str(node.args[0])
            if target is not None and "." not in target:
                calls.append((mod, node.lineno, target))
    # Reading every module is slow, so only when there is a new call to look up.
    views = _collect_flask_views(ctx) if calls else None
    if views is None:
        return
    for mod, line, target in calls:
        if target in views:
            continue
        best = close_matches(target, sorted(views))
        hint = "Did you mean " + ", ".join(f"`{b}`" for b in best) + "?" if best else ""
        yield finding(
            "WC101",
            Severity.ERROR,
            mod,
            line,
            f"`url_for({target!r})` references view `{target}`, which does not exist",
            hint,
            target,
        )


def _uvicorn_run_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Return (direct `run` names, `uvicorn` module aliases) imported in `tree`."""
    run_names: set[str] = set()
    uvicorn_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "uvicorn":
            for alias in node.names:
                if alias.name == "run":
                    run_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "uvicorn":
                    uvicorn_aliases.add(alias.asname or alias.name)
    return run_names, uvicorn_aliases


def _is_uvicorn_run_call(node: ast.Call, run_names: set[str], uvicorn_aliases: set[str]) -> bool:
    if isinstance(node.func, ast.Name) and node.func.id in run_names:
        return True
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in uvicorn_aliases
    )


def unresolved_uvicorn_targets(ctx: CheckContext) -> Iterator[Finding]:
    """WC101: `uvicorn.run("module:name")` referencing a project target that does not exist."""
    changed = set(ctx.changes.changed_files) | set(ctx.changes.new_files)
    for path in sorted(changed):
        mod = ctx.index.by_path.get(path)
        if mod is None or mod.is_test:
            continue
        try:
            source = (ctx.index.root / mod.path).read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(source)
        except (OSError, SyntaxError):
            continue
        run_names, uvicorn_aliases = _uvicorn_run_names(tree)
        if not run_names and not uvicorn_aliases:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if not _is_uvicorn_run_call(node, run_names, uvicorn_aliases):
                continue
            if not (mod.path in ctx.changes.new_files or ctx.is_new_line(mod, node.lineno)):
                continue
            arg = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "app"), None)
            raw = _const_str(arg)
            if not raw or ":" not in raw:
                continue
            module, _, attr = (part.strip() for part in raw.partition(":"))
            if not module or not attr:
                continue
            # Support factory calls like `app.main:create_app()`
            attr = attr[:-2] if attr.endswith("()") else attr
            if not all(part.isidentifier() for part in (*module.split("."), *attr.split("."))):
                continue
            target = f"{module}.{attr}"
            problem = _missing_patch_target(ctx, target, allow_builtin=False)
            if problem is not None:
                message, hint, missing = problem
                yield finding("WC101", Severity.ERROR, mod, node.lineno, message, hint, missing)


# Code that can bind names without spelling them out.
_BINDS_BY_STRING = {"globals", "locals", "vars", "exec", "eval", "modules"}


def unresolved_dunder_all(ctx: CheckContext) -> Iterator[Finding]:
    """Names newly listed in a literal __all__ that the module never binds."""
    for m in ctx.changed_modules():
        if m.dunder_all_partial or _BINDS_BY_STRING & m.referenced_names:
            continue
        base = ctx.base_modules.get(m.path)
        if base is not None and (base.parse_error or base.dunder_all_partial):
            continue
        for name, line in m.dunder_all_lines.items():
            if not ctx.is_new_line(m, line):
                continue
            if base is not None and (name in base.dunder_all_lines or name in base.symbols or name in base.top_bound):
                continue  # Existing bad exports are not new; removed bindings belong to WC203.
            if ctx.index.module_binds(m, name) is not False:
                continue
            if m.is_package:
                child = f"{m.name}.{name}"
                if (
                    _on_disk(ctx, child)
                    or _generated_submodule(ctx, m, name)
                    or any(other.startswith(child + ".") for other in ctx.index.modules)
                ):
                    continue
            similar = did_you_mean(name, _public_names(m) | _children(ctx, m.name))
            yield finding(
                "WC101",
                Severity.ERROR,
                m,
                line,
                f"`__all__` lists `{name}`, which is not defined or imported in `{m.name}`",
                f"Define or import `{name}`, or remove it from `__all__`. {similar}".strip(),
                f"{m.name}.{name}",
            )


def wc101(ctx: CheckContext) -> Iterator[Finding]:
    # WC101 fits: this is an import-resolution collision, not a third-party dependency issue (WC102).
    yield from unresolved_imports(ctx)
    yield from unresolved_django_settings_paths(ctx)
    yield from unresolved_script_entries(ctx)
    yield from stdlib_module_shadowing(ctx)
    yield from missing_url_for_views(ctx)
    yield from unresolved_uvicorn_targets(ctx)
    yield from unresolved_dunder_all(ctx)


def _missing_patch_target(ctx: CheckContext, target: str, *, allow_builtin: bool = True) -> tuple[str, str, str] | None:
    """(message, hint, missing name) for a `mock.patch` target that does not exist; None if it does or may.

    Follows the name one part at a time, through packages, modules, re-exports and classes, and
    gives up at the first part whose attributes we cannot know, such as a variable or a library.
    """
    idx = ctx.index
    if not idx.is_project_module(target):
        return None
    where, *parts = target.split(".")  # `where` is the module reached so far
    for i, part in enumerate(parts):
        full = f"{where}.{part}"
        last = i == len(parts) - 1
        mod = idx.resolve(where)
        is_module = idx.resolve(full) is not None or any(n.startswith(full + ".") for n in idx.modules)
        if mod is None:
            if is_module:
                where = full
                continue
            if not any(n.startswith(where + ".") for n in idx.modules) or unknowable_module(ctx, full):
                return None
            hint = did_you_mean(part, _children(ctx, where)) or "Run `wirecheck map` to see the modules."
            message = f"`{part}` does not exist in `{where}`" if last else f"`{full}` is not a module in this project"
            return message, hint, full
        if last and allow_builtin and hasattr(builtins, part):
            return None  # `patch("app.store.open")` works: mock creates the names of builtins
        ref = idx.resolve_local(mod, part)
        if is_module:
            bound = part in mod.symbols or part in mod.top_bound
            if bound and (ref is None or ref.kind != "module" or idx.resolve(ref.fq) is not idx.resolve(full)):
                return None  # `from .Net import Net`: the class or the module, depending on the Python version
            where = full
            continue
        if idx.module_defines(mod, part) is False:
            if part in idx.foreign_attr_stores or defined_in_any_copy(ctx, where, part):
                return None
            if mod.is_package and unknowable_module(ctx, full):
                return None  # a file we do not read, or a namespace shared with an installed library
            names = _public_names(mod) | _children(ctx, mod.name)
            hint = did_you_mean(part, names)
            if mod.is_package and not last:
                hint = hint or "Run `wirecheck map` to see the modules."
                return f"`{full}` is not a module in this project", hint, full
            hint = hint or f"Check `{mod.path}` for the real name."
            return f"`{part}` is not defined in `{where}` ({mod.path})", hint, full
        if last or ref is None:
            return None
        if ref.kind == "module":
            where = ref.fq
            continue
        return _missing_class_member(ctx, ref.fq, parts[i + 1]) if ref.kind == "class" else None
    return None


_DJANGO_LIST_SETTINGS = frozenset({"INSTALLED_APPS", "MIDDLEWARE"})
_DJANGO_STR_SETTINGS = frozenset({"ROOT_URLCONF", "WSGI_APPLICATION"})


def _django_setting_strings(node: ast.AST) -> list[tuple[int, str]]:
    """Return (lineno, dotted_path) strings from a Django setting assignment."""
    if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) or node.value is None:
        return []
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    names = {t.id for t in targets if isinstance(t, ast.Name)}
    if names & _DJANGO_STR_SETTINGS:
        raw = _const_str(node.value)
        return [(node.value.lineno, raw)] if raw else []
    if names & _DJANGO_LIST_SETTINGS and isinstance(node.value, (ast.List, ast.Tuple)):
        return [(elt.lineno, val) for elt in node.value.elts if (val := _const_str(elt)) is not None]
    return []


def _outside_functions(tree: ast.AST) -> Iterator[ast.AST]:
    """Module and class level statements: a local variable is not a Django setting."""
    for node in ast.iter_child_nodes(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            yield node
            yield from _outside_functions(node)


def unresolved_django_settings_paths(ctx: CheckContext) -> Iterator[Finding]:
    """WC101: wrong dotted paths in Django's INSTALLED_APPS, MIDDLEWARE, ROOT_URLCONF, WSGI_APPLICATION."""
    changed = set(ctx.changes.changed_files) | set(ctx.changes.new_files)
    for path in sorted(changed):
        mod = ctx.index.by_path.get(path)
        if mod is None or mod.is_test:
            continue
        try:
            source = (ctx.index.root / mod.path).read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(source)
        except (OSError, SyntaxError):
            continue
        for node in _outside_functions(tree):
            for line, raw in _django_setting_strings(node):
                if not (mod.path in ctx.changes.new_files or ctx.is_new_line(mod, line)):
                    continue
                dotted = raw.strip()
                if not dotted or not all(part.isidentifier() for part in dotted.split(".")):
                    continue
                problem = _missing_patch_target(ctx, dotted, allow_builtin=False)
                if problem is None:
                    continue
                message, hint, missing = problem
                package, _, name = missing.rpartition(".")
                parent = ctx.index.resolve(package)
                if parent is not None and (ctx.index.root / parent.path).with_name(name).is_dir():
                    continue  # an app without Python files, only with templates or static files
                yield finding("WC101", Severity.ERROR, mod, line, message, hint, missing)


def _missing_class_member(ctx: CheckContext, cls: str, attr: str) -> tuple[str, str, str] | None:
    """Like `_missing_patch_target`, for `attr` of a project class."""
    idx = ctx.index
    if attr in idx.foreign_attr_stores or idx.class_has_member(cls, attr) is not False:
        return None
    mod, info = idx.class_info(cls)  # type: ignore[misc]
    if len(files_for_module(ctx, mod.name)) > 1:
        return None  # another package of the same name may have it (monorepos)
    hint = did_you_mean(attr, idx.class_members(cls)) or f"Check `{mod.path}` for the real name."
    return f"`{info.name}` ({mod.path}:{info.line}) has no member `{attr}`", hint, f"{cls}.{attr}"


# Tools supply their own packages when loading these conventional files.
_TOOL_FILE_PACKAGES = {
    "setup.py": frozenset({"setuptools", "pkg_resources", "wheel"}),
    "noxfile.py": frozenset({"nox"}),
    "tasks.py": frozenset({"invoke"}),
    "fabfile.py": frozenset({"fabric"}),
    "SConstruct": frozenset({"SCons"}),
    "conanfile.py": frozenset({"conans", "conan"}),
}


def _is_tool_supplied_package(path: str, top: str) -> bool:
    """Whether the tool running this file supplies the imported package."""
    return top in _TOOL_FILE_PACKAGES.get(PurePosixPath(path).name, ())


def _tops_imported_before(ctx: CheckContext) -> set[str]:
    """Top-level names that code outside this change already imports (absolute imports only)."""
    tops: set[str] = set()
    for m in ctx.index.by_path.values():
        changed = m.path in ctx.changes.changed_files
        for imp in m.imports:
            if imp.level or not imp.module or (changed and ctx.is_new_line(m, imp.line)):
                continue
            top = imp.module.split(".")[0]
            if top in _HOST_SUPPLIED_MODULES or _is_tool_supplied_package(m.path, top):
                continue
            tops.add(top)
    for m in ctx.index.scripts.values():
        for imp in m.imports:
            if not imp.level and imp.module and m.path not in ctx.changes.changed_files:
                top = imp.module.split(".")[0]
                if _is_tool_supplied_package(m.path, top):
                    continue
                tops.add(top)
    return tops


def _older_than(ctx: CheckContext, path: str, needed: tuple[int, int]) -> bool:
    lowest = ctx.deps.min_python(path)
    return lowest is not None and lowest < needed


def _needed_before(ctx: CheckContext, top: str, needed: tuple[int, int], name: str | None = None) -> bool:
    """Code outside this change already fails without `top` on the old versions."""
    for m in (*ctx.index.by_path.values(), *ctx.index.scripts.values()):
        changed = m.path in ctx.changes.changed_files
        for imp in m.imports:
            if imp.level or imp.module.split(".")[0] != top or (changed and ctx.is_new_line(m, imp.line)):
                continue
            if name is not None and (imp.module != top or imp.name != name):
                continue
            guarded = imp.in_try or imp.type_checking or imp.version_checked or imp.in_function
            if not (guarded or m.is_test) and _older_than(ctx, m.path, needed):
                return True
    return False


def _imported_under_a_guard(ctx: CheckContext, m: Module) -> bool:
    """`m` is itself only imported after a version check or inside `try`, such as a `_py311` module."""
    return any(
        (imp.version_checked or imp.in_try) and m.name in (imp.module, f"{imp.module}.{imp.name}")
        for other in ctx.index.by_path.values()
        for imp in other.imports
    )


def _too_new_for_project(
    ctx: CheckContext, m: Module, imp: ImportRef, top: str, name: str | None = None
) -> Finding | None:
    """A standard-library module or name missing from the project's oldest Python."""
    needed, backport = _NEWER_STDLIB[top] if name is None else _NEWER_STDLIB_NAMES[(top, name)]
    symbol = top if name is None else f"{top}.{name}"
    if imp.version_checked or imp.type_checking or (m.is_test and imp.in_function):
        return None
    if not _older_than(ctx, m.path, needed) or ctx.deps.is_declared(top):
        return None
    if _imported_under_a_guard(ctx, m) or _needed_before(ctx, top, needed, name):
        return None
    version = "{}.{}".format(*needed)
    lowest = "{}.{}".format(*ctx.deps.min_python(m.path))
    fallback = f", with `{backport}` from PyPI as the fallback" if backport else ""
    return finding(
        "WC102",
        Severity.WARNING if imp.in_function or not ctx.is_library(m) else Severity.ERROR,
        m,
        imp.line,
        f"`{symbol}` is new in Python {version}, but `requires-python` allows Python {lowest}",
        f"Raise `requires-python` to `>={version}`, or import it under `if sys.version_info >= "
        f"({needed[0]}, {needed[1]})` or `try` / `except ImportError`{fallback}.",
        symbol,
    )


def _removed_stdlib_names(ctx: CheckContext, m: Module) -> Iterator[Finding]:
    aliases: dict[str, str] = {}
    uses: list[tuple[str, str, int]] = []
    for imp in m.imports:
        if imp.module not in {"collections", "inspect", "asyncio"} or imp.level:
            continue
        if imp.in_try or imp.env_checked or imp.version_checked or imp.type_checking:
            continue
        if ctx.index.is_project_module(imp.module) or ctx.index.exists_near(m.path, imp.module):
            continue
        if imp.name is None:
            aliases[imp.alias] = imp.module
        else:
            uses.append((imp.module, imp.name, imp.line))
    if aliases:
        # A different import can bind the same alias in another scope.
        for imp in m.imports:
            if imp.alias in aliases and (imp.module != aliases[imp.alias] or imp.name or imp.level):
                del aliases[imp.alias]
        for ref in m.attr_refs:
            if ref.base in aliases and not ref.guarded and ref.attr not in m.foreign_attr_stores:
                uses.append((aliases[ref.base], ref.attr, ref.line))
    seen = set()
    for module, name, line in uses:
        key = (module, name)
        if key in seen or key not in _REMOVED_STDLIB_NAMES or not ctx.is_new_line(m, line):
            continue
        seen.add(key)
        version, replacement = _REMOVED_STDLIB_NAMES[key]
        symbol = f"{module}.{name}"
        yield finding(
            "WC102",
            Severity.ERROR if ctx.is_library(m) else Severity.WARNING,
            m,
            line,
            f"`{symbol}` was removed in Python {version}",
            f"Use `{replacement}` instead.",
            symbol,
        )


def unknown_packages(ctx: CheckContext) -> Iterator[Finding]:
    """WC102: unavailable dependencies and incompatible standard-library imports."""
    deps = ctx.deps
    declared_any = bool(deps.declared)
    existing_tops = _tops_imported_before(ctx)
    for m in ctx.changed_modules():
        seen: set[str] = set()
        yield from _removed_stdlib_names(ctx, m)
        too_new: set[str] = set()
        seen_names: set[tuple[str, str]] = set()
        optional_names = {(imp.module, imp.name) for imp in m.imports if imp.in_try and not imp.level}
        optional = {imp.module.split(".")[0] for imp in m.imports if imp.in_try and not imp.level}
        for imp in m.imports:
            if imp.level or not imp.module or imp.in_try or imp.env_checked or not ctx.is_new_line(m, imp.line):
                continue
            top = imp.module.split(".")[0]
            if top in _HOST_SUPPLIED_MODULES or _is_tool_supplied_package(m.path, top):
                continue
            if ctx.index.is_project_module(imp.module) or ctx.index.exists_near(m.path, top):
                continue  # a local module may supply the name
            if imp.name is not None:
                key = (imp.module, imp.name)
                if (
                    key in _NEWER_STDLIB_NAMES
                    and key not in seen_names
                    and key not in optional_names
                    and (problem := _too_new_for_project(ctx, m, imp, top, imp.name))
                ):
                    seen_names.add(key)
                    yield problem
            if top in seen or top in optional:
                continue  # optional elsewhere in the module
            if top in _NEWER_STDLIB:
                if top not in too_new and (problem := _too_new_for_project(ctx, m, imp, top)):
                    too_new.add(top)
                    yield problem
                continue
            seen.add(top)
            if top in existing_tops:
                continue  # the project already imports it elsewhere: not new to this change
            kind = deps.classify(top)
            if kind == "unknown" and imp.type_checking:
                continue  # stub-only modules such as `_typeshed` exist only for type checkers
            if kind == "unknown":
                # A lazy import inside a function, or one in a script, is often an optional extra.
                relaxed = imp.in_function or not ctx.is_library(m)
                message = f"package `{top}` is not installed and not declared as a dependency"
                hint = (
                    "It may not exist (a hallucinated package, a supply-chain risk). Verify it on PyPI, "
                    "then declare it in pyproject.toml or requirements."
                )
                if top in _REMOVED_STDLIB:  # only on a Python that no longer has it: `kind` is "stdlib" before
                    version, instead = _REMOVED_STDLIB[top]
                    message = f"`{top}` was removed from the standard library in Python {version}"
                    hint = f"Use {instead} instead." if instead else "The standard library has no replacement for it."
                yield finding("WC102", Severity.WARNING if relaxed else Severity.ERROR, m, imp.line, message, hint, top)
            elif kind == "dev-only" and ctx.is_library(m) and not imp.type_checking:
                yield finding(
                    "WC102",
                    Severity.WARNING,
                    m,
                    imp.line,
                    f"package `{top}` is declared only as a development dependency",
                    "Move it to the project's runtime dependencies if application code requires it.",
                    top,
                )
            elif kind == "installed-undeclared" and declared_any and not imp.type_checking:
                yield finding(
                    "WC102",
                    Severity.INFO if m.is_test else Severity.WARNING,
                    m,
                    imp.line,
                    f"package `{top}` is installed here but not declared in the project's dependencies",
                    "Add it to pyproject.toml / requirements so other environments get it.",
                    top,
                )


def _package_rebinds(ctx: CheckContext, package: str, name: str) -> bool:
    """Whether `from package import name` may give something else than the submodule of that name.

    A package with `from .Net import Net` in its `__init__.py` hands out the class, not the file `Net.py`.
    """
    idx = ctx.index
    pkg = idx.resolve(package)
    if pkg is None:
        return False
    imported = False
    for imp in pkg.imports:
        if imp.in_function:
            continue
        if imp.is_star:
            source = idx.resolve(imp.module)
            if source is not None and source is not pkg and idx.module_binds(source, name) is not False:
                return True
        elif imp.alias == name:
            imported = True
            if (f"{imp.module}.{imp.name}" if imp.name else imp.module) != f"{package}.{name}":
                return True
    return name in pkg.symbols or (name in pkg.top_bound and not imported)


def _module_aliases(ctx: CheckContext, m: Module) -> dict[str, Module]:
    idx = ctx.index
    out: dict[str, Module] = {}
    for imp in m.imports:
        if imp.is_star:
            continue
        if imp.name is None:
            if "." in imp.alias and imp.alias == imp.module:
                target = idx.resolve(imp.module.split(".")[0])
                if target is not None:
                    out[imp.module.split(".")[0]] = target
            else:
                target = idx.resolve(imp.module)
                if target is not None:
                    out[imp.alias] = target
        else:
            target = idx.resolve(f"{imp.module}.{imp.name}")
            if target is not None and not _package_rebinds(ctx, imp.module, imp.name):
                out[imp.alias] = target
    return out


def _dotted_module(ctx: CheckContext, m: Module, aliases: dict[str, Module], base: str) -> Module | None:
    """The project module that `app.store` stands for in `m`; None when it is, or may be, something else."""
    idx = ctx.index
    head, *parts = base.split(".")
    if head in aliases:
        name = aliases[head].name
    elif all(imp.name is None and imp.alias == imp.module for imp in m.imports if imp.alias.split(".")[0] == head):
        name = head  # `import app.store`, where the folder `app` has no `__init__.py`
    else:
        return None
    for part in parts:
        package = idx.resolve(name)
        if package is not None and (package.has_module_getattr or _package_rebinds(ctx, name, part)):
            return None  # a name that the package defines wins over the file `store.py`
        name = f"{name}.{part}"
    return idx.resolve(name)


def unresolved_module_attributes(ctx: CheckContext) -> Iterator[Finding]:
    """WC103: `mod.X` or `pkg.mod.X` where `mod` is a project module without `X`."""
    idx = ctx.index
    for m in (*ctx.changed_modules(), *ctx.changed_notebooks()):
        aliases = _module_aliases(ctx, m)
        stored = idx.foreign_attr_stores
        if (nb := ctx.notebooks.get(m.path)) is not None:
            aliases = {name: target for name, target in aliases.items() if nb.is_sure(name)}
            # A notebook is not part of the index. Strings count for `setattr(users, "extra", 1)` in any cell.
            stored = stored | m.foreign_attr_stores | m.string_refs
        reported: set[tuple[str, str]] = set()
        for ref in m.attr_refs:
            if (ref.base, ref.attr) in reported or not ctx.is_new_line(m, ref.line):
                continue
            head, *parts = ref.base.split(".")
            if parts and (stored.intersection(parts) or (nb is not None and not nb.is_sure(head))):
                continue  # `app.store = fake`, or a notebook where `app` may be something else
            target = _dotted_module(ctx, m, aliases, ref.base) if parts else aliases.get(head)
            if target is None:
                continue
            if idx.module_defines(target, ref.attr) is not False or ref.attr in stored:
                continue  # defined, unknowable, or assigned onto some object at runtime
            if defined_in_any_copy(ctx, target.name, ref.attr):
                continue  # in a file next to this one, in another package, or in one we cannot read (`app/fast.pyx`)
            if ctx.deps.is_external(target.name.split(".")[0]):
                continue  # the name may refer to a third-party library rather than this module
            if _generated_submodule(ctx, target, ref.attr):
                continue
            reported.add((ref.base, ref.attr))
            yield finding(
                "WC103",
                Severity.ERROR,
                m,
                ref.line,
                f"`{ref.base}.{ref.attr}`: module `{target.name}` has no `{ref.attr}`",
                did_you_mean(ref.attr, _public_names(target)) or f"Check `{target.path}` for the real name.",
                f"{target.name}.{ref.attr}",
            )


# Code that can add names to a module, or to builtins, which no binding shows.
_NAME_INJECTORS = {"builtins", "modules", "f_globals", "global_enum", "_convert_"}


def _is_databricks_notebook(ctx: CheckContext, m: Module) -> bool:
    """Whether the module starts with `# Databricks notebook source`."""
    source = ctx.changes.current_sources.get(m.path) if ctx.changes.staged else None
    if source is None:
        if ctx.changes.root is None:
            return False
        try:
            source = decode_source((ctx.changes.root / m.path).read_bytes())
        except OSError:
            return False
    first_line = source.partition("\n")[0].rstrip("\r ")
    return first_line == "# Databricks notebook source"


def _has_snakemake_file(ctx: CheckContext) -> bool:
    """Whether the project has a Snakefile or a ``*.smk`` file."""
    index = ctx.index
    if index.staged_tree is not None:
        paths = index.staged_tree.blobs
    else:
        paths = list_files(index.root, ctx.config)
    return any(PurePosixPath(p).name == "Snakefile" or p.endswith(".smk") for p in paths)


def _is_jupyter_or_ipython_config(m: Module) -> bool:
    """Whether the file is a Jupyter or IPython config file."""
    name = PurePosixPath(m.path).name
    return name == "ipython_config.py" or fnmatch(name, "jupyter_*_config.py")


def undefined_names(ctx: CheckContext) -> Iterator[Finding]:
    """WC104: names read in new code that no scope visible from the line binds."""
    all_names: set[str] | None = None
    has_snakemake_file: bool | None = None
    for m in ctx.changed_modules():
        if m.has_star_import or {"globals", "locals", "exec", "vars", "eval"} & m.referenced_names:
            continue
        builtins_ = _BUILTIN_NAMES | {"_"}  # `_` is installed as a builtin by gettext.install()
        if _is_databricks_notebook(ctx, m):
            builtins_ = builtins_ | _DATABRICKS_NAMES
        known = m.bound_names | builtins_
        loads: list[NameUse | HiddenUse] = [u for u in m.name_loads if u.name not in known]
        if not _NAME_INJECTORS & m.referenced_names:
            loads += [u for u in m.hidden_loads if u.name not in builtins_]
        reported: set[str] = set()
        for use in loads:
            if use.name in reported or not ctx.is_new_line(m, use.line):
                continue
            if (use.name, use.line) in m.nameerror_guarded:
                continue
            if use.name == "snakemake":
                if has_snakemake_file is None:
                    has_snakemake_file = _has_snakemake_file(ctx)
                if has_snakemake_file:
                    continue
            if use.name == "get_config" and _is_jupyter_or_ipython_config(m):
                continue
            reported.add(use.name)
            if isinstance(use, HiddenUse):
                yield finding(
                    "WC104",
                    Severity.ERROR,
                    m,
                    use.line,
                    f"`{use.name}` is used here, but only another scope defines it",
                    f"This line cannot see the `{use.name}` bound at line {use.bound_line}. Pass it in or define it "
                    "here. A class attribute needs `self.` or the class name.",
                    use.name,
                )
                continue
            if all_names is None:
                all_names = {s.name for s in ctx.index.all_symbols()}
            yield finding(
                "WC104",
                Severity.ERROR,
                m,
                use.line,
                f"`{use.name}` is used but never defined or imported in this module",
                did_you_mean(use.name, all_names | m.bound_names) or "Import it, define it, or fix the name.",
                use.name,
            )
        for early in m.early_loads:
            if early.name in reported or not ctx.is_new_line(m, early.line):
                continue
            if (early.name, early.line) in m.nameerror_guarded:
                continue
            reported.add(early.name)
            yield finding(
                "WC104",
                Severity.ERROR,
                m,
                early.line,
                f"`{early.name}` is read here, before the line that gives it a value",
                f"`{early.name}` is a local of this function and the first line that sets it is "
                f"line {early.bound_line}, so this line always raises `UnboundLocalError`. Move that assignment "
                f"above this line, or give `{early.name}` a value before reading it.",
                early.name,
            )


# A method from another language, or from an old Python, and the real one for the same job.
_BUILTIN_ALIASES: dict[str, dict[str, str]] = {
    "list": {
        "push": "`append`",
        "push_back": "`append`",
        "add": "`append`",
        "size": "`len()`",
        "length": "`len()`",
        "count_of": "`count`",
        "removeAt": "`pop`",
        "remove_at": "`pop`",
        "contains": "`in`",
        "includes": "`in`",
        "isEmpty": "`not items`",
        "forEach": "a `for` loop",
    },
    "dict": {
        "has_key": "`key in d`",
        "hasKey": "`key in d`",
        "containsKey": "`key in d`",
        "size": "`len()`",
        "length": "`len()`",
        "remove": "`pop`",
        "push": "`d[key] = value`",
    },
    "str": {
        "trim": "`strip`",
        "trimStart": "`lstrip`",
        "trimEnd": "`rstrip`",
        "toUpperCase": "`upper`",
        "toLowerCase": "`lower`",
        "startsWith": "`startswith`",
        "endsWith": "`endswith`",
        "includes": "`sub in s`",
        "contains": "`sub in s`",
        "length": "`len()`",
        "size": "`len()`",
        "substr": "a slice",
        "substring": "a slice",
    },
    "tuple": {"size": "`len()`", "length": "`len()`", "push": "`+`", "append": "`+`"},
    "set": {"size": "`len()`", "length": "`len()`", "push": "`add`", "contains": "`in`"},
    "int": {"toString": "`str()`", "to_s": "`str()`", "abs": "`abs()`"},
    "float": {"toString": "`str()`", "to_s": "`str()`"},
}


def builtin_members(ctx: CheckContext) -> Iterator[Finding]:
    """WC105: a method or attribute that the builtin a name holds does not have.

    The parse keeps every attribute access on a name of a known builtin type; whether the type
    has that attribute is decided here, so the answer comes from the interpreter that runs the
    check and not from the one that wrote the parse cache.
    """
    for m in ctx.changed_modules():
        reported: set[tuple[str, str]] = set()
        for ref in m.typed_attrs:
            if (ref.base, ref.attr) in reported or not ctx.is_new_line(m, ref.line):
                continue
            known = _builtin_attrs(ref.type_name)
            if ref.attr in known:
                continue
            reported.add((ref.base, ref.attr))
            alias = _BUILTIN_ALIASES.get(ref.type_name, {}).get(ref.attr, "")
            hint = f"`{ref.type_name}` has no `{ref.attr}`. Use {alias} instead."
            if not alias:
                near = did_you_mean(ref.attr, known)
                hint = (
                    near
                    or f"`{ref.type_name}` objects have no `{ref.attr}`. Check the real name in `dir({ref.type_name})`."
                )
            yield finding(
                "WC105",
                Severity.ERROR,
                m,
                ref.line,
                f"`{ref.base}.{ref.attr}`: `{ref.type_name}` has no `{ref.attr}`",
                hint,
                f"{ref.type_name}.{ref.attr}",
            )


@cache
def _builtin_attrs(type_name: str) -> frozenset[str]:
    cls = getattr(builtins, type_name, None)
    return frozenset(name for name in dir(cls) if not name.startswith("__")) if cls is not None else frozenset()


def _missing_context_methods(ctx: CheckContext, cls: str, statement: str) -> list[str]:
    """The methods `statement` needs that a `cls` instance certainly does not have."""
    idx = ctx.index
    # `class_has_member` answers True for every dunder. "" is nobody's member, so it answers
    # False only when the class and its whole ancestry are known.
    if idx.class_has_member(cls, "") is not False:
        return []
    prefix = "a" if statement == "async with" else ""
    return [
        name
        for name in (f"__{prefix}enter__", f"__{prefix}exit__")
        if name not in idx.foreign_attr_stores and not _defines_dunder(ctx, cls, name)
    ]


def _defines_dunder(ctx: CheckContext, cls: str, name: str) -> bool:
    idx = ctx.index
    if idx.lookup_member_owner(cls, name):
        return True
    todo, seen = [cls], set()
    while todo:
        fq = todo.pop()
        if fq in seen:
            continue
        seen.add(fq)
        for base in idx.class_bases(fq):
            if base is None:
                return True  # unknown base: assume it has the method
            if base.kind != "builtin":
                todo.append(base.fq)
            elif idx._builtin_has(base.fq, name):
                return True
    return False


def _not_context_managers(ctx: CheckContext, m: Module) -> Iterator[Finding]:
    """WC105: `with Cart():` where `Cart` is a project class without the context manager methods."""
    idx = ctx.index
    for nc in m.name_calls:
        statement = nc.call.with_statement
        if not statement or nc.call.expects_error or not ctx.is_new_line(m, nc.call.line):
            continue
        ref = idx.resolve_dotted(m, nc.callee)
        if ref is None or ref.kind != "class":
            continue
        missing = _missing_context_methods(ctx, ref.fq, statement)
        if not missing:
            continue
        o_mod, info = idx.class_info(ref.fq)  # type: ignore[misc]
        names = " and ".join(f"`{name}`" for name in missing)
        yield finding(
            "WC105",
            Severity.ERROR,
            m,
            nc.call.line,
            f"`{statement} {nc.callee}(...)` raises TypeError: `{info.name}` ({o_mod.path}:{info.line}) has no {names}",
            f"Add {names} to `{info.name}`, or do not use it in `{statement}`.",
            f"{ref.fq}.{missing[0]}",
        )


def unknown_members(ctx: CheckContext) -> Iterator[Finding]:
    """WC105: `self.x` / `obj.x` / `self.dep.x` / `super().x` where the project class has no such member.

    Also setterless properties, missing names in `patch.object` or `monkeypatch.setattr`, and a
    method that the builtin a name holds does not have.
    """
    yield from builtin_members(ctx)
    idx = ctx.index
    foreign = idx.foreign_attr_stores
    for m in ctx.changed_modules():
        for patch in m.patch_targets:
            if not patch.receiver or patch.in_try or not ctx.is_new_line(m, patch.line):
                continue
            ref = idx.resolve_dotted(m, patch.receiver)
            if ref is None or not patch.target.isidentifier() or ctx.deps.is_external(ref.fq.split(".")[0]):
                continue
            if ref.kind == "class":
                problem = _missing_class_member(ctx, ref.fq, patch.target)
            elif ref.kind == "module":
                package, _, name = ref.fq.rpartition(".")
                if package and _package_rebinds(ctx, package, name):
                    continue
                problem = _missing_patch_target(ctx, f"{ref.fq}.{patch.target}", allow_builtin=not patch.is_setattr)
            else:
                continue
            if problem is not None:
                message, hint, missing = problem
                yield finding("WC105", Severity.ERROR, m, patch.line, message, hint, missing)

        yield from _not_context_managers(ctx, m)

        reported: set[tuple[str, str]] = set()
        for acc in m.member_accesses:
            if not ctx.is_new_line(m, acc.line) or acc.attr.startswith("__"):
                continue
            after_super = acc.type_expr.startswith("@super:")
            cls = idx.super_class(m, acc.type_expr[7:]) if after_super else idx.resolve_type(m, acc.type_expr)
            if cls is None or (cls, acc.attr) in reported or acc.attr in foreign:
                continue
            if acc.via_property:
                owner_name, prop_name = acc.via_property.split(".", 1)
                owner_fq = f"{m.name}.{owner_name}"
                if any(
                    prop_name in d_info.methods
                    or prop_name in d_info.class_attrs
                    or prop_name in d_info.instance_attrs
                    or prop_name in d_info.attr_types
                    or prop_name in d_info.property_types
                    or prop_name in d_info.fields
                    for d in idx.descendants(owner_fq)
                    if (found := idx.class_info(d)) is not None and (d_info := found[1]) is not None
                ):
                    continue  # a subclass may override the property with another type
            if idx.class_has_member(cls, acc.attr) is not False:
                continue
            # `super()` never looks in a subclass, so there the name of an override proves nothing.
            if not after_super and (
                idx.is_mixin(cls) or any(idx.class_has_member(d, acc.attr) for d in idx.descendants(cls))
            ):
                continue  # supplied by a subclass or a sibling mixin
            reported.add((cls, acc.attr))
            yield _unknown_member_finding(ctx, m, acc.receiver, acc.attr, acc.line, cls)
        for acc in [*m.subscript_uses, *m.len_uses, *m.iter_uses]:
            cls = idx.resolve_type(m, acc.type_expr) if ctx.is_new_line(m, acc.line) else None
            if cls is None or (cls, acc.attr) in reported:
                continue
            if acc.attr in idx.foreign_attr_stores or idx.is_mixin(cls):
                continue
            # A class with `__getitem__` can be looped over even without `__iter__`.
            needed = ("__iter__", "__getitem__") if acc.attr == "__iter__" else (acc.attr,)
            if any(idx.class_has_member(cls, name) is not False for name in needed):
                continue  # defined, inherited, or unknowable: a decorator, `__new__`, an external base
            if any(idx.class_has_member(d, name) is not False for d in idx.descendants(cls) for name in needed):
                continue  # a subclass may supply it
            owner, info = idx.class_info(cls)  # type: ignore[misc]
            if any(base.split("[")[0].endswith("Protocol") for base in info.bases):
                continue  # a protocol stands for the real class, which may have the method
            if any(name in owner.string_refs | m.string_refs for name in needed):
                continue  # `setattr(Box, "__iter__", ...)`
            reported.add((cls, acc.attr))
            name = cls.rsplit(".", 1)[-1]
            if acc.attr == "__iter__":
                call, advice = f"for item in {acc.receiver}", "do not loop over it."
            elif acc.attr == "__len__":
                call, advice = f"len({acc.receiver})", "do not call `len()` on it."
            else:
                call, advice = f"{acc.receiver}[...]", "do not index it."
            yield finding(
                "WC105",
                Severity.ERROR,
                m,
                acc.line,
                f"`{call}` fails: `{name}` defines no `{acc.attr}`",
                f"Add `{acc.attr}` to `{name}`, or {advice}",
                f"{cls}.{acc.attr}",
            )
        for acc in m.member_stores:
            if not ctx.is_new_line(m, acc.line):
                continue
            cls = idx.resolve_type(m, acc.type_expr)
            if cls is None or (cls, acc.attr) in reported:
                continue
            owner = _setterless_property_owner(ctx, cls, acc.attr)
            if owner is None:
                continue
            reported.add((cls, acc.attr))
            o_mod, info = idx.class_info(owner)  # type: ignore[misc]
            sym = o_mod.symbols.get(f"{info.name}.{acc.attr}")
            yield finding(
                "WC105",
                Severity.ERROR,
                m,
                acc.line,
                f"`{acc.receiver}.{acc.attr}` cannot be assigned: `{info.name}.{acc.attr}` "
                f"({o_mod.path}:{sym.line if sym else info.line}) is a property with no setter",
                f"Add `@{acc.attr}.setter` to `{info.name}`, or remove this assignment.",
                f"{cls}.{acc.attr}",
            )


def _setterless_property_owner(ctx: CheckContext, cls: str, attr: str) -> str | None:
    """The class whose property makes `obj.attr = ...` fail for a `cls` instance, or None if it may work."""
    idx = ctx.index
    # "" is nobody's member, so only a fully known class and ancestry answers False.
    if idx.class_has_member(cls, "") is not False:
        return None
    if idx.lookup_member_owner(cls, "__setattr__") or idx.is_mixin(cls):
        return None
    owner = None
    todo, seen = [cls], set()
    while todo:
        fq = todo.pop(0)
        if fq in seen:
            continue
        seen.add(fq)
        info = idx.class_info(fq)[1]  # type: ignore[index]
        if any(base.split("[")[0].endswith("Protocol") for base in info.bases):
            return None  # an implementation may use a plain attribute
        if attr in info.methods or attr in info.class_attrs:
            if attr not in info.read_only or attr in info.class_attrs:
                return None
            owner = owner or fq
        todo += [base.fq for base in idx.class_bases(fq) if base is not None and base.kind == "class"]
    for child in idx.descendants(cls):
        info = idx.class_info(child)[1]  # type: ignore[index]
        if attr in info.methods or attr in info.class_attrs or "__setattr__" in info.methods:
            return None  # a subclass may add a setter
    return owner


def _unknown_member_finding(ctx: CheckContext, m: Module, receiver: str, attr: str, line: int, cls: str) -> Finding:
    idx = ctx.index
    cls_mod, info = idx.class_info(cls)  # type: ignore[misc]
    members = idx.class_members(cls)
    candidates = sorted(members, key=lambda x: (x.startswith("_"), x))
    best = close_matches(attr, candidates)
    hints = []
    for name in best:
        owner = idx.lookup_member_owner(cls, name)
        spec = None
        sym = None
        if owner is not None:
            o_mod, o_info = idx.class_info(owner)  # type: ignore[misc]
            spec = o_info.methods.get(name)
            if spec is not None:
                spec = bound_spec(spec, o_info.method_kinds.get(name) in ("instance", "class"))
            sym = o_mod.symbols.get(f"{o_info.name}.{name}")
        hints.append(signature_hint(name, spec, sym) if spec is not None else f"`{name}`")
    if hints:
        hint = "Did you mean " + ", ".join(hints) + "?"
    else:
        public = [c for c in candidates if not c.startswith("_")][:8]
        hint = f"`{info.name}` has: " + ", ".join(f"`{c}`" for c in public) if public else ""
    return finding(
        "WC105",
        Severity.ERROR,
        m,
        line,
        f"`{receiver}.{attr}`: `{info.name}` ({cls_mod.path}:{info.line}) has no member `{attr}`",
        hint,
        f"{cls}.{attr}",
    )


RULES = {
    "WC100": wc100,
    "WC101": wc101,
    "WC102": unknown_packages,
    "WC103": unresolved_module_attributes,
    "WC104": undefined_names,
    "WC105": unknown_members,
}
