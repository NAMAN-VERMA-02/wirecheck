"""Python source extraction built on the standard library `ast` module.

One pass over a file produces a :class:`~wirecheck.model.Module`: its definitions,
imports, the names it reads, the names it binds, and the style facts the convention
miner needs. Nothing here executes project code.
"""

from __future__ import annotations

import ast
import hashlib
import io
import re
import tokenize
import warnings

from . import pyfacts
from .config import ALL_RULES
from .model import (
    AttrRef,
    DynamicImport,
    EarlyUse,
    HiddenUse,
    ImportRef,
    Marker,
    MemberAccess,
    Module,
    NameCall,
    NameUse,
    PatchTarget,
    Symbol,
    TypedAttr,
)

# Must be the whole comment: a typo in the brackets or a mention in a sentence must not silence every rule.
_IGNORE_FILE_RE = re.compile(r"#\s*wirecheck:\s*ignore-file(?:\s*\[([^\]]*)\])?\s*")
# Only a comment without a bracket means every rule, so the bracket part also matches when it is malformed.
_SUPPRESS_RE = re.compile(r"#\s*wirecheck:\s*ignore(?!-file)(?:\s*\[([^\]]*)\]?)?")
_RULE_IDS = {key.lower(): rule for rule, name in ALL_RULES.items() for key in (rule, name)}
# Linter codes that say "this name is undefined on purpose" (pyflakes F821/F822): honoured for WC104.
_NOQA_RE = re.compile(r"#\s*noqa\s*:\s*([A-Z0-9,\s]+)", re.IGNORECASE)
_NO_COVER_RE = re.compile(r"#\s*pragma\s*:\s*no\s+cover\b", re.IGNORECASE)


_FIND_SPEC_CALLS = frozenset({"find_spec", "util.find_spec", "importlib.util.find_spec"})


def _find_spec_name(node: ast.expr) -> str | None:
    """Top-level package name from a positive `find_spec("pkg")` call, if known statically."""
    if not isinstance(node, ast.Call):
        return None
    if pyfacts.dotted(node.func) == "bool" and len(node.args) == 1 and not node.keywords:
        return _find_spec_name(node.args[0])
    if pyfacts.dotted(node.func) not in _FIND_SPEC_CALLS:
        return None
    arg = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "name"), None)
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        top = arg.value.split(".", 1)[0]
        if top.isidentifier():
            return top
    return None


def _is_none_const(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _find_spec_packages(test: ast.expr) -> set[str]:
    """Top-level package names positively checked by `find_spec(...)` in an `if` condition."""
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        pkgs: set[str] = set()
        for value in test.values:
            pkgs |= _find_spec_packages(value)
        return pkgs
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], (ast.IsNot, ast.NotEq)):
        left, right = test.left, test.comparators[0]
        if _is_none_const(right) and (name := _find_spec_name(left)):
            return {name}
        if _is_none_const(left) and (name := _find_spec_name(right)):
            return {name}
        return set()
    if name := _find_spec_name(test):
        return {name}
    return set()


def _names_name_error(node: ast.expr | None) -> bool:
    """Check if an exception type or tuple contains NameError.

    Matches the bare built-in ``NameError`` and the fully-qualified
    ``builtins.NameError``. A custom exception named ``NameError`` from
    another module (e.g. ``mymodule.NameError``) is NOT treated as the
    built-in exception.
    """
    elts = node.elts if isinstance(node, ast.Tuple) else [node]
    return any(pyfacts.dotted(e) in ("NameError", "builtins.NameError") for e in elts if e is not None)


def _names_every_error(node: ast.expr | None) -> bool:
    """`Exception` or `BaseException`, alone or in a tuple: the other names in the tuple add nothing."""
    elts = node.elts if isinstance(node, ast.Tuple) else [node]
    return any(pyfacts.dotted(e).removeprefix("builtins.") in ("Exception", "BaseException") for e in elts)


def _does_nothing(stmt: ast.stmt) -> bool:
    """`pass`, `continue` or `...`."""
    return isinstance(stmt, (ast.Pass, ast.Continue)) or (
        isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis
    )


_NOQA_MAP = {"F821": "WC104", "F822": "WC104"}
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_DYNAMIC_IMPORT_CALLS = {
    "import_module",
    "__import__",
    "iter_modules",
    "walk_packages",
    "entry_points",
    "load_entry_point",
    "spec_from_file_location",
}
_LOGGING_MODULES = {"logging", "structlog", "loguru"}

# What an `if` reads when it asks about the Python version, or whether a module is there at all.
_VERSION_READS = {"version_info", "hexversion", "python_version", "python_version_tuple", "find_spec"}
_PLATFORM_READS = frozenset({"sys.platform", "os.name"})
_VERSION_FLAG = re.compile(r"(?i)(^|_)py(thon)?_?((ge|gte|lt)_?)?3")  # `PY311`, `IS_PY3_11`, from a compat module


def resolve_relative(module: str, is_package: bool, level: int, target: str | None) -> str:
    """Turn `from ..x import y` inside `module` into an absolute dotted name."""
    if level == 0:
        return target or ""
    parts = module.split(".")
    # For a package (__init__), the package itself is the anchor for level 1.
    anchor = parts if is_package else parts[:-1]
    if level > 1:
        anchor = anchor[: len(anchor) - (level - 1)] if level - 1 <= len(anchor) else []
    base = ".".join(anchor)
    if target:
        return f"{base}.{target}" if base else target
    return base


def _dotted(node: ast.AST) -> str:
    """Best-effort dotted name of a decorator / base expression."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f"{inner}.{node.attr}" if inner else node.attr
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    if isinstance(node, ast.Subscript):
        return _dotted(node.value)
    return ""


def _receiver_text(node: ast.AST) -> str:
    return "super()" if pyfacts.is_super_call(node) else _dotted(node)


_COMPARE_OPS: dict[type[ast.cmpop], str] = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "=="}


def _is_number_or_text(node: ast.expr) -> bool:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        node = node.operand
    return isinstance(node, ast.Constant) and isinstance(node.value, (int, float, complex, str))


def _is_log_print(node: ast.Call) -> bool:
    """Whether a print() call targets stdout (file=None or file=sys.stdout)."""
    for keyword in node.keywords:
        if keyword.arg != "file":
            continue
        value = keyword.value
        if isinstance(value, ast.Constant) and value.value is None:
            return True
        return (
            isinstance(value, ast.Attribute)
            and isinstance(value.value, ast.Name)
            and value.value.id == "sys"
            and value.attr == "stdout"
        )
    return True


_SKIP_FIELDS = {"ctx", "type_comment", "annotation", "returns", "lineno", "col_offset", "end_lineno", "end_col_offset"}


def _is_docstring(node: ast.AST) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def _fingerprint_tokens(node: ast.AST, out: list[str]) -> None:
    """Emit a structure-only token stream: node types and attribute names, no identifiers.

    Local names, argument names, constant values and docstrings are dropped, so a
    renamed copy of a function produces the same stream. Attribute names (``x.price``)
    and keyword names are kept, because they carry meaning about the data used.
    """
    if _is_docstring(node):
        return
    out.append(type(node).__name__)
    if isinstance(node, ast.Constant):
        out.append(type(node.value).__name__)
        return
    if isinstance(node, ast.Attribute):
        out.append("." + node.attr)
    elif isinstance(node, ast.keyword):
        out.append("=" + (node.arg or "**"))
    for name, value in ast.iter_fields(node):
        if name in _SKIP_FIELDS:
            continue
        if isinstance(value, ast.AST):
            _fingerprint_tokens(value, out)
        elif isinstance(value, list):
            out.append("[")
            for item in value:
                if isinstance(item, ast.AST):
                    _fingerprint_tokens(item, out)
            out.append("]")


def _body_fingerprint(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, int]:
    tokens: list[str] = []
    size = 0
    for stmt in node.body:
        if _is_docstring(stmt):
            continue
        _fingerprint_tokens(stmt, tokens)
        size += sum(1 for n in ast.walk(stmt) if isinstance(n, ast.stmt))
    digest = hashlib.sha1("\x1f".join(tokens).encode()).hexdigest()[:16]
    return digest, size


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    try:
        args = ast.unparse(node.args)
    except Exception:  # pragma: no cover - defensive
        args = "..."
    ret = ""
    if node.returns is not None:
        try:
            ret = " -> " + ast.unparse(node.returns)
        except Exception:  # pragma: no cover - defensive
            ret = ""
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    return f"{prefix} {node.name}({args}){ret}"


def _arg_count(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    a = node.args
    return len(a.posonlyargs) + len(a.args) + len(a.kwonlyargs)


def _is_annotated(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    a = node.args
    params = [p for p in a.posonlyargs + a.args + a.kwonlyargs if p.arg not in ("self", "cls")]
    if node.returns is None:
        return False
    return all(p.annotation is not None for p in params)


def _has_docstring(node: ast.AST) -> bool:
    return ast.get_docstring(node, clean=False) is not None  # type: ignore[arg-type]


_ON_PURPOSE_RE = re.compile(
    r"(?<!not )(?<!not a )\b(intentionally (left )?(empty|blank)|nothing to do|no-op|does nothing)\b", re.IGNORECASE
)


def _says_empty(node: ast.FunctionDef | ast.AsyncFunctionDef, lines: list[str]) -> bool:
    """A `pass`, `...` or docstring-only body with a docstring or comment that says it is meant to be empty."""
    if pyfacts.stub_kind(node) not in ("pass", "ellipsis", "docstring"):
        return False
    if _ON_PURPOSE_RE.search(ast.get_docstring(node) or ""):
        return True
    # From the `def` line, so that a comment above `pass` counts too.
    comments = (line.partition("#")[2] for line in lines[node.lineno - 1 : node.end_lineno])
    return any(_ON_PURPOSE_RE.search(comment) for comment in comments)


def _ignored_rules(bracket: str | None) -> set[str]:
    """Rule ids for the ids and names in the bracket of an ignore comment. Unknown ones silence nothing."""
    if bracket is None:
        return {"*"}
    keys = (part.strip().lower() for part in bracket.split(","))
    return {_RULE_IDS[key] for key in keys if key in _RULE_IDS}


def _simple_statement_edges(tree: ast.Module) -> dict[int, list[tuple[int, int]]]:
    compound = (
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.ClassDef,
        ast.If,
        ast.For,
        ast.AsyncFor,
        ast.While,
        ast.With,
        ast.AsyncWith,
        ast.Try,
        ast.TryStar,
        ast.Match,
    )
    edges: dict[int, list[tuple[int, int]]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.stmt) or isinstance(node, compound):
            continue
        start, end = node.lineno, node.end_lineno
        if end is None:
            continue
        for line in {start, end}:
            edges.setdefault(line, []).append((start, end))
    return edges


def _scan_comments(
    source: str,
    first_statement_line: int | None = None,
    tree: ast.Module | None = None,
) -> tuple[dict[int, set[str]], list[Marker], set[str]]:
    """Inline suppressions, whole-file ignores and markers, from comments only."""
    suppressions: dict[int, set[str]] = {}
    file_suppressions: set[str] = set()
    markers: list[Marker] = []
    edges = None
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type != tokenize.COMMENT:
                continue
            line = tok.start[0]
            f = _IGNORE_FILE_RE.fullmatch(tok.string)
            if f and (first_statement_line is None or line < first_statement_line):
                file_suppressions.update(_ignored_rules(f.group(1)))
            m = _SUPPRESS_RE.search(tok.string)
            if m:
                rules = _ignored_rules(m.group(1))
                suppressions.setdefault(line, set()).update(rules)
                if rules and tree is not None:
                    if edges is None:
                        edges = _simple_statement_edges(tree)
                    spans = edges.get(line, [])
                    if len(spans) == 1:
                        start, end = spans[0]
                        for covered in range(start, end + 1):
                            suppressions.setdefault(covered, set()).update(rules)
            n = _NOQA_RE.search(tok.string)
            if n:
                mapped = {_NOQA_MAP[c.strip().upper()] for c in n.group(1).split(",") if c.strip().upper() in _NOQA_MAP}
                if mapped:
                    suppressions.setdefault(line, set()).update(mapped)
            if _NO_COVER_RE.match(tok.string):
                markers.append(Marker(line, "no-cover", tok.line[: tok.start[1]].strip()))
            text = pyfacts.excerpt(tok.string.lstrip("#"))
            for label in pyfacts.give_up_markers(tok.string):
                markers.append(Marker(line, "give-up", label, text))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return suppressions, markers, file_suppressions


def _coverage_guard(test: ast.expr, name: str) -> bool:
    if name in {"TYPE_CHECKING", "typing.TYPE_CHECKING", "typing_extensions.TYPE_CHECKING"}:
        return True
    match test:
        case (
            ast.Compare(left=ast.Name(id="__name__"), ops=[ast.Eq()], comparators=[ast.Constant(value="__main__")])
            | ast.Compare(left=ast.Constant(value="__main__"), ops=[ast.Eq()], comparators=[ast.Name(id="__name__")])
        ):
            return True
    return False


def _classify_coverage_markers(tree: ast.Module, markers: list[Marker], imports: list[ImportRef]) -> None:
    pragmas = [marker for marker in markers if marker.kind == "no-cover"]
    if not pragmas:
        return
    aliases = pyfacts._module_import_aliases(imports)

    def imported_name(node: ast.expr) -> str:
        root, dot, tail = pyfacts.dotted(node).partition(".")
        return aliases.get(root, root) + dot + tail

    exempt_decorators = {
        "abstractmethod",
        "abc.abstractmethod",
        "abstractproperty",
        "abc.abstractproperty",
        "overload",
        "typing.overload",
        "typing_extensions.overload",
    }
    protocol_methods = set()
    allowed = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and any(
            imported_name(base.value if isinstance(base, ast.Subscript) else base)
            in {"Protocol", "typing.Protocol", "typing_extensions.Protocol"}
            for base in node.bases
        ):
            protocol_methods.update(
                method
                for method in node.body
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                and pyfacts.stub_kind(method) == "ellipsis"
            )
        elif isinstance(node, ast.If) and _coverage_guard(node.test, imported_name(node.test)):
            # The pragma may be on the closing line of a multiline guard.
            allowed.append((node.lineno, max(node.lineno, node.body[0].lineno - 1)))
        elif isinstance(node, ast.Raise):
            exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            if pyfacts.dotted(exc) in {"NotImplementedError", "builtins.NotImplementedError"}:
                allowed.append((node.lineno, node.end_lineno or node.lineno))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            node in protocol_methods or any(imported_name(d) in exempt_decorators for d in node.decorator_list)
        ):
            start = node.decorator_list[0].lineno if node.decorator_list else node.lineno
            allowed.append((start, node.end_lineno or node.lineno))
    for marker in pragmas:
        if any(start <= marker.line <= end for start, end in allowed):
            marker.kind = "no-cover-allowed"


class _Scope:
    """One Python namespace: which names a load in it can see."""

    __slots__ = (
        "kind",
        "parent",
        "bound",
        "imported",
        "assigned",
        "binds",
        "unsafe",
        "declared_global",
        "declared_nonlocal",
        "deleted",
    )

    def __init__(self, kind: str, parent: _Scope | None = None) -> None:
        # "module", "class", "function" (also lambda), "comprehension", or "block": the extra
        # namespace of `except ... as e` and of type parameters.
        self.kind = kind
        self.parent = parent
        self.bound: set[str] = set()
        self.imported: set[str] = set()  # names that an import binds here
        self.assigned: set[str] = set()  # names that anything else binds here
        self.binds: dict[str, int] = {}  # name -> the first line here that binds it
        self.unsafe: set[str] = set()  # bound inside a loop or a `try`, so a later read may not be the first pass
        self.declared_global: set[str] = set()
        self.declared_nonlocal: set[str] = set()
        self.deleted: set[str] = set()  # `del name` targets

    def binder(self, name: str) -> _Scope | None:
        """The namespace that a load of `name` from here reads."""
        scope: _Scope | None = self
        class_visible = True  # a class body sees its own names, the scopes nested in it do not
        while scope is not None:
            if scope.kind != "class" or class_visible:
                if name in scope.bound:
                    return scope
                if name in scope.declared_global:
                    while scope.parent is not None:
                        scope = scope.parent
                    return scope if name in scope.bound else None
            class_visible = class_visible and scope.kind == "block"
            scope = scope.parent
        return None

    def hides(self, name: str) -> bool:
        """`name` may not be the import or the definition of the module: something else is bound to it."""
        scope = self.binder(name)
        if scope is None or name not in scope.imported:
            return scope is not None and scope.kind != "module"
        return name in scope.assigned  # `config = config.load()` after `from app import config`


class _Collector(ast.NodeVisitor):
    def __init__(self, mod: Module, shadowed: set[str] | None = None, rebound: set[str] | None = None) -> None:
        self.mod = mod
        self.source_lines: list[str] = []
        # A module that defines its own `list` / `str` / ... and a name some scope declares
        # `global` or `nonlocal`: neither leaves the builtin type of a name certain.
        self.shadowed = shadowed or set()
        self.rebound = rebound or set()
        self.containers: set[str] = set()  # names that mean a container with one item type
        self.module_rebound: set[str] = set()
        self.class_stack: list[str] = []
        self.constructor_receiver = ""
        self.instance_constructor_receiver = ""
        self.func_depth = 0
        self.try_depth = 0
        self.type_checking_depth = 0
        self.debug_depth = 0
        self.version_depth = 0
        self.env_depth = 0  # version / sys.platform / os.name guards (excludes find_spec)
        self.main_depth = 0
        self.version_flags: set[str] = set()  # names assigned from a look at the version
        self.envs: list[dict[str, str]] = []
        self._handled: set[int] = set()
        self._value_reads: dict[
            int, tuple[str, int, int]
        ] = {}  # only direct attribute operands, not nested callable arguments
        self._with_calls: dict[int, str] = {}  # call a `with` enters -> the statement
        # Accesses that may fail on purpose: probed with hasattr()/getattr(x, "a", d) in the
        # same scope, or inside `try: ... except AttributeError`. Their receiver is unknown.
        self.guards: list[set[tuple[str, str]]] = []
        self.attr_error_depth = 0
        self.call_error_depth = 0  # inside `with pytest.raises(TypeError)` and friends
        self.file_error_depth = 0  # inside `try ... except FileNotFoundError`, `pytest.raises(...)` and friends
        self.guarded_paths: set[str] = set()  # normalized paths guarded by `os.path.exists(...)` and friends
        self.cwd_changed = False  # after `monkeypatch.chdir(...)` / `os.chdir(...)` in the current scope
        self._file_error_lambdas: set[int] = set()  # lambdas passed directly to `assertRaises*(FileNotFoundError, ...)`
        self.store_error_depth = 0  # inside `with pytest.raises(AttributeError)` and friends
        self.own_name = ""  # the module-level function whose body is being read
        self.module_scope = self.scope = _Scope("module")
        self.scoped_loads: list[tuple[NameUse, _Scope]] = []
        # Reads in a function body, in source order, with the scope they stand in: a local
        # binding below the line is invisible to them and they raise UnboundLocalError.
        self.order_loads: list[tuple[NameUse, _Scope]] = []
        self.order_loop_depth = 0  # loops and `try` blocks inside the current function only
        self.order_try_depth = 0
        self.attr_scopes: list[_Scope] = []  # where each of `mod.attr_refs` stands
        self.call_scopes: list[_Scope] = []  # where each of `mod.name_calls` stands
        self.result_uses: dict[int, str] = {}  # id(call) -> `CallSite.result_use`
        self.sequence_uses: dict[int, str] = {}  # id(call) -> `CallSite.sequence_use`
        self.none_uses: dict[int, list[tuple[str, int]]] = {}
        self.patch_error_depth = 0  # a missing `mock.patch` target is caught or expected here
        self.patches: list[tuple[str, PatchTarget, _Scope]] = []  # calls that may be `mock.patch`, with the callee
        self.bound_lines: dict[str, int] = {}  # name -> line of its first binding
        self.annotation_depth = 0
        self.name_error_depth = 0  # inside `try: ... except NameError` and friends
        self.find_spec_guards: list[set[str]] = []  # packages probed by enclosing `find_spec(...)` checks

    def _is_optional_import(self, module: str, level: int) -> bool:
        if self.try_depth > 0:
            return True
        if level != 0 or not module:
            return False
        top = module.split(".", 1)[0]
        return any(top in pkgs for pkgs in self.find_spec_guards)

    # -- receiver typing ---------------------------------------------------
    def _lookup(self, name: str) -> str:
        for env in reversed(self.envs):
            if name in env:
                return env[name]
        return ""

    def _receiver_type_and_source(self, node: ast.expr) -> tuple[str, str]:
        if isinstance(node, ast.Name):
            return self._lookup(node.id), ""
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            owner = self._lookup(node.value.id)
            if owner.startswith("@class:"):
                owner_name = owner[7:]
                info = self.mod.classes.get(owner_name)
                if info is not None:
                    if node.attr in info.attr_types:
                        return info.attr_types[node.attr], ""
                    prop_type = info.property_types.get(node.attr, "")
                    if prop_type:
                        return prop_type, f"{owner_name}.{node.attr}"
        # Directly in a method of a top-level class: the classes further in are not indexed.
        if self.func_depth == 1 and len(self.class_stack) == 1 and pyfacts.is_super_call(node):
            return f"@super:{self.class_stack[0]}", ""
        return "", ""

    def _receiver_type(self, node: ast.expr) -> str:
        return self._receiver_type_and_source(node)[0]

    def _imported_receiver(self, node: ast.expr) -> str:
        if (
            isinstance(node, ast.Name)
            and not self._lookup(node.id)
            and node.id not in self._shadowed_imports()
            and any(imp.name and imp.alias == node.id and not imp.is_star for imp in self.mod.imports)
        ):
            return f"@import:{node.id}"
        return ""

    def _shadowed_imports(self) -> set[str]:
        """Names bound locally or reassigned at module level, hiding top-level imports."""
        shadowed: set[str] = set()
        scope: _Scope | None = self.scope
        while scope is not None:
            shadowed |= scope.assigned if scope.kind == "module" else scope.bound
            scope = scope.parent
        return shadowed

    def _guarded(self, receiver: ast.expr, attr: str) -> bool:
        if self.attr_error_depth:
            return True
        key = (_receiver_text(receiver), attr)
        return any(key in g for g in self.guards)

    def _docstring_markers(self, node: ast.AST) -> None:
        doc = ast.get_docstring(node, clean=False)  # type: ignore[arg-type]
        if doc:
            first = node.body[0]  # type: ignore[attr-defined]
            lines = doc.split("\n")
            for label, offset in pyfacts.give_up_matches(doc):
                row = doc.count("\n", 0, offset)
                text = pyfacts.excerpt(lines[row])
                self.mod.markers.append(Marker(first.lineno + row, "give-up", label, text))

    # -- definitions -------------------------------------------------------
    @property
    def _at_top(self) -> bool:
        return self.func_depth == 0 and not self.class_stack

    def _record_bound(self, name: str, line: int) -> None:
        self.mod.bound_names.add(name)
        self.bound_lines.setdefault(name, line)

    def _binding_scope(self) -> _Scope:
        """The namespace a binding at the current position lands in."""
        scope = self.scope
        while scope.kind == "block" and scope.parent is not None:
            scope = scope.parent
        return scope

    def _scope_bind(self, name: str, line: int, imported: bool = False) -> None:
        self._record_bound(name, line)
        scope = self._binding_scope()
        if scope is self.module_scope and name in scope.bound:
            self.module_rebound.add(name)
        scope.bound.add(name)
        (scope.imported if imported else scope.assigned).add(name)
        first = scope.binds.get(name)
        if first is None or line < first:
            scope.binds[name] = line
        if self.order_loop_depth or self.order_try_depth:
            scope.unsafe.add(name)

    def _bind(self, name: str, line: int, imported: bool = False) -> None:
        self._scope_bind(name, line, imported)
        if self._at_top:
            self.mod.top_bound.add(name)

    def _bind_params(self, args: ast.arguments, line: int) -> None:
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
            if arg is not None:
                self.scope.bound.add(arg.arg)
                # A parameter is set before the body runs, whatever the body assigns to it later.
                first = self.scope.binds.get(arg.arg)
                if first is None or line < first:
                    self.scope.binds[arg.arg] = line

    def _visit_annotation(self, node: ast.expr | None) -> None:
        # Annotations are often not evaluated at run time, so their scope is not judged.
        if node is not None:
            self.annotation_depth += 1
            self.visit(node)
            self.annotation_depth -= 1

    def _add_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._bind(node.name, node.lineno)
        if self.func_depth == 0 and len(self.class_stack) <= 1:
            qual = ".".join(self.class_stack + [node.name])
            digest, size = _body_fingerprint(node)
            # Of two definitions (`try: ... except ImportError:`) only the last is kept, and it may be the fallback.
            constant = "" if qual in self.mod.symbols else pyfacts.constant_return(node)

            result = pyfacts.call_result(node)
            previous = self.mod.symbols.get(qual)
            if previous is not None and previous.kind in ("function", "method") and previous.call_result != result:
                result = ""  # `if ...: async def load() / else: def load()`: either one may be the one that runs
            kind = pyfacts.return_kind(node)
            if previous is not None and previous.kind in ("function", "method") and previous.return_kind != kind:
                kind = ""

            self.mod.symbols[qual] = Symbol(
                name=node.name,
                qualname=qual,
                kind="method" if self.class_stack else "function",
                module=self.mod.name,
                path=self.mod.path,
                line=node.lineno,
                end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                decorators=[_dotted(d) for d in node.decorator_list],
                signature=_signature(node),
                arg_count=_arg_count(node),
                has_docstring=_has_docstring(node),
                annotated=_is_annotated(node),
                says_empty=_says_empty(node, self.source_lines),
                body_hash=digest,
                body_size=size,
                params=pyfacts.param_spec(node.args),
                stub=pyfacts.stub_kind(node),
                type_checking=self.type_checking_depth > 0,
                constant_return=constant,
                property_value=pyfacts.property_value(node) if self.class_stack else "",
                call_result=result,
                return_kind=kind,
                returns_only_none=(qual not in self.mod.symbols and pyfacts.returns_only_none(node)),
                returns_plain_value=(
                    qual not in self.mod.symbols and not self.type_checking_depth and pyfacts.returns_plain_value(node)
                ),
                is_generator=pyfacts.is_generator(node),
            )
            sym = self.mod.symbols[qual]
            args = node.args
            sym.parameter_lines = {
                arg.arg: arg.lineno
                for arg in [*args.posonlyargs, *args.args, args.vararg, *args.kwonlyargs, args.kwarg]
                if arg is not None
            }
            if not (sym.stub or node.decorator_list or node.name.startswith("_")):
                sym.unread_parameters = pyfacts.unread_parameters(node, sym.parameter_lines)
            if self.mod.is_test and node.name.startswith("test"):
                sym.test_asserts, sym.test_skips, sym.test_exact_asserts, sym.test_weak_asserts = pyfacts.test_facts(
                    node
                )
                if sym.test_asserts == 0:
                    sym.test_unchecked = pyfacts.unchecked_test(node)
        self._docstring_markers(node)
        for deco in node.decorator_list:
            self.visit(deco)
        outer_scope = self.scope
        if getattr(node, "type_params", None):
            self.scope = _Scope("block", outer_scope)
        self.visit(node.args)
        self._visit_annotation(node.returns)
        for tp in getattr(node, "type_params", []) or []:
            self.visit(tp)
        self.scope = _Scope("function", self.scope)
        self._bind_params(node.args, node.lineno)
        self_type = ""
        if self.func_depth == 0 and len(self.class_stack) == 1:
            self_type = f"@class:{self.class_stack[0]}"
        self.envs.append(pyfacts.local_types(node, node.body, self_type, self.containers, self.rebound))
        outer_constructor_receiver = self.constructor_receiver
        outer_instance_constructor_receiver = self.instance_constructor_receiver
        self.constructor_receiver = ""
        self.instance_constructor_receiver = ""
        params = node.args.posonlyargs + node.args.args
        if self_type and params and self.envs[-1].get(params[0].arg) == self_type and params[0].arg not in self.rebound:
            decorators = [pyfacts.dotted(d) for d in node.decorator_list]
            if (
                decorators == ["classmethod"]
                and "classmethod" not in self.mod.bound_names
                and "classmethod" not in self._shadowed_imports()
            ):
                self.constructor_receiver = params[0].arg
            elif not decorators:
                self.instance_constructor_receiver = params[0].arg
        self.guards.append(pyfacts.guarded_members(node.body))
        outer_attr_error_depth, self.attr_error_depth = self.attr_error_depth, 0  # the body runs later
        outer_call_error_depth, self.call_error_depth = self.call_error_depth, 0
        outer_file_error_depth, self.file_error_depth = self.file_error_depth, 0
        outer_guarded_paths, self.guarded_paths = self.guarded_paths, set()
        outer_cwd_changed, self.cwd_changed = self.cwd_changed, False
        outer_store_error_depth, self.store_error_depth = self.store_error_depth, 0
        outer_name_error_depth, self.name_error_depth = self.name_error_depth, 0
        outer_order_loop, self.order_loop_depth = self.order_loop_depth, 0  # a loop around the `def` runs later
        outer_order_try, self.order_try_depth = self.order_try_depth, 0
        if self._at_top:
            self.own_name = node.name
        self.func_depth += 1
        outer_version_depth = self.version_depth  # an early `return` covers only the rest of this function
        outer_env_depth = self.env_depth
        for stmt in node.body:
            self.visit(stmt)
        self.version_depth = outer_version_depth
        self.env_depth = outer_env_depth
        self.func_depth -= 1
        if self._at_top:
            self.own_name = ""
        self.attr_error_depth = outer_attr_error_depth
        self.call_error_depth = outer_call_error_depth
        self.file_error_depth = outer_file_error_depth
        self.guarded_paths = outer_guarded_paths
        self.cwd_changed = outer_cwd_changed
        self.store_error_depth = outer_store_error_depth
        self.name_error_depth = outer_name_error_depth
        self.order_loop_depth = outer_order_loop
        self.order_try_depth = outer_order_try
        self.guards.pop()
        self.envs.pop()
        self.constructor_receiver = outer_constructor_receiver
        self.instance_constructor_receiver = outer_instance_constructor_receiver
        self.scope = outer_scope
        self.mod.typed_attrs.extend(
            TypedAttr(name, attr, line, typ)
            for name, attr, line, typ in pyfacts.typed_attr_refs(
                node, node.body, self_type, self.shadowed, self.rebound
            )
        )

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._add_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._add_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._bind(node.name, node.lineno)
        if self.func_depth == 0 and not self.class_stack:
            self.mod.symbols[node.name] = Symbol(
                name=node.name,
                qualname=node.name,
                kind="class",
                module=self.mod.name,
                path=self.mod.path,
                line=node.lineno,
                end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                decorators=[_dotted(d) for d in node.decorator_list],
                bases=[_dotted(b) for b in node.bases] + [_dotted(k.value) for k in node.keywords],
                has_docstring=_has_docstring(node),
            )
            self.mod.classes[node.name] = pyfacts.class_info(node)
        self._docstring_markers(node)
        for deco in node.decorator_list:
            self.visit(deco)
        outer_scope = self.scope
        if getattr(node, "type_params", None):
            self.scope = _Scope("block", outer_scope)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)
        for tp in getattr(node, "type_params", []) or []:
            self.visit(tp)
        self.class_stack.append(node.name)
        self.scope = _Scope("class", self.scope)
        for stmt in node.body:
            self.visit(stmt)
        self.scope = outer_scope
        self.class_stack.pop()

    _NESTED_SCOPE_TYPES = (
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.ClassDef,
        ast.Lambda,
        ast.ListComp,
        ast.SetComp,
        ast.GeneratorExp,
        ast.DictComp,
    )

    def _mark_nameerror_guarded(self, node: ast.AST) -> None:
        """Mark names at the current scope level that are protected by except NameError.

        Skips names inside nested scopes (functions, classes, lambdas, comprehensions)
        because those execute later when the nested scope runs, and an outer
        except NameError does NOT catch NameErrors from within nested scopes.

        Also skips nested try blocks - each try block has its own scope for NameError
        catching, so an outer except NameError does not protect names inside nested
        try blocks.
        """
        # Don't process nested scopes - their names are checked separately
        if isinstance(node, self._NESTED_SCOPE_TYPES):
            return
        # Don't traverse into nested try blocks - each has its own NameError guard scope
        if isinstance(node, ast.Try):
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
                # Mark this name as guarded by its name and line number
                self.mod.nameerror_guarded.add((child.id, child.lineno))
            else:
                # Recursively process other nodes
                self._mark_nameerror_guarded(child)

    # -- other scopes ----------------------------------------------------------
    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.visit(node.args)  # defaults belong to the enclosing scope
        outer_scope, self.scope = self.scope, _Scope("function", self.scope)
        self._bind_params(node.args, node.lineno)
        outer_order_loop, self.order_loop_depth = self.order_loop_depth, 0
        outer_order_try, self.order_try_depth = self.order_try_depth, 0
        outer_guarded_paths, self.guarded_paths = self.guarded_paths, set()
        outer_cwd_changed, self.cwd_changed = self.cwd_changed, False
        outer_file_error_depth = self.file_error_depth
        self.file_error_depth = 1 if id(node) in self._file_error_lambdas else 0
        self.visit(node.body)
        self.file_error_depth = outer_file_error_depth
        self.cwd_changed = outer_cwd_changed
        self.guarded_paths = outer_guarded_paths
        self.order_loop_depth = outer_order_loop
        self.order_try_depth = outer_order_try
        self.scope = outer_scope

    def _visit_comprehension(self, node: ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp) -> None:
        outer_scope = self.scope
        inner = self.scope = _Scope("comprehension", outer_scope)
        for part in [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]:
            self.visit(part)
        for i, gen in enumerate(node.generators):
            self.visit(gen.target)
            self.scope = inner if i else outer_scope  # the first iterable is evaluated outside
            self.visit(gen.iter)
            self.scope = inner
            for condition in gen.ifs:
                self.visit(condition)
        self.scope = outer_scope

    visit_ListComp = visit_SetComp = visit_GeneratorExp = visit_DictComp = _visit_comprehension

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        # `m.group() if (m := f()) else None` over several lines runs the binding first.
        self._binding_scope().unsafe.add(node.target.id)
        # `:=` inside a comprehension binds in the scope around it.
        current = self.scope
        while self.scope.kind == "comprehension" and self.scope.parent is not None:
            self.scope = self.scope.parent
        self.visit(node.target)
        self.scope = current
        self.visit(node.value)

    def visit_TypeAlias(self, node: ast.AST) -> None:  # Python 3.12 `type X[T] = ...`
        self.visit(node.name)  # type: ignore[attr-defined]
        outer_scope, self.scope = self.scope, _Scope("block", self.scope)
        for tp in node.type_params:  # type: ignore[attr-defined]
            self.visit(tp)
        self.visit(node.value)  # type: ignore[attr-defined]
        self.scope = outer_scope

    def _record_assign_targets(self, targets: list[ast.expr], line: int, end: int) -> None:
        if self.func_depth or self.class_stack:
            return
        for t in targets:
            if isinstance(t, ast.Name):
                kind = "constant" if t.id.isupper() else "variable"
                if t.id == "__all__":
                    continue
                if t.id in self.mod.symbols:
                    self.mod.symbols[t.id].is_generator = False  # `f = wrap(f)`
                    self.mod.symbols[t.id].call_result = ""
                    self.mod.symbols[t.id].return_kind = ""
                self.mod.symbols.setdefault(
                    t.id,
                    Symbol(
                        name=t.id,
                        qualname=t.id,
                        kind=kind,
                        module=self.mod.name,
                        path=self.mod.path,
                        line=line,
                        end_line=end,
                    ),
                )

    def _mark_read(self, operand: ast.expr | None, kind: str, context: ast.expr | ast.stmt) -> None:
        if isinstance(operand, ast.Attribute) and not self.call_error_depth and not self.annotation_depth:
            self._value_reads[id(operand)] = (kind, context.lineno, context.end_lineno or context.lineno)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        # A built-in number has no reflected operator that can consume a method object.
        # Do not guess about arbitrary operands (or e.g. string % formatting).
        for operand, other in ((node.left, node.right), (node.right, node.left)):
            if isinstance(other, ast.Constant) and isinstance(other.value, (int, float, complex)):
                self._mark_read(operand, "operation", node)
        self.generic_visit(node)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> None:
        if not isinstance(node.op, ast.Not):  # a method has a valid truth value
            self._mark_read(node.operand, "operation", node)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        self._record_custom_test_env(node)
        self._mark_read(node.value, "operation", node)
        if (
            isinstance(node.ctx, ast.Load)
            and (typ := self._receiver_type(node.value))
            and not typ.startswith("@class:")  # `Box[int]` asks for `__class_getitem__`, not `__getitem__`
            and not self.attr_error_depth
            and not self.call_error_depth
            and not self.try_depth
            and not self._guarded(node.value, "__getitem__")
        ):
            self.mod.subscript_uses.append(
                MemberAccess(_receiver_text(node.value) or "?", typ, "__getitem__", node.lineno)
            )
        self.generic_visit(node)

    def visit_Return(self, node: ast.Return) -> None:
        self._mark_read(node.value, "result", node)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if not self.func_depth and self._reads_version(node.value):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            self.version_flags |= names
            self.version_depth += "pytestmark" in names  # the whole module is skipped on other versions
        self._mark_read(node.value, "result", node)
        self._record_assign_targets(node.targets, node.lineno, getattr(node, "end_lineno", node.lineno))
        if (
            not self.func_depth
            and not self.class_stack
            and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
        ):
            self._read_dunder_all(node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._mark_read(node.value, "result", node)
        self._record_assign_targets([node.target], node.lineno, getattr(node, "end_lineno", node.lineno))
        if node.value is None:
            self._handled.add(id(node.target))  # `obj.x: int` assigns nothing
        self.visit(node.target)
        self._visit_annotation(node.annotation)
        if node.value is not None:
            self.visit(node.value)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if (
            isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
            and not self.func_depth
            and not self.class_stack
        ):
            self._read_dunder_all(node.value, extend=True)
        self.generic_visit(node)

    def _read_dunder_all(self, value: ast.expr, extend: bool = False) -> None:
        lines: dict[str, int] = {}
        partial = not isinstance(value, (ast.List, ast.Tuple, ast.Set))
        if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    lines[elt.value] = elt.lineno
                else:
                    partial = True
        if extend and self.mod.dunder_all is not None:
            self.mod.dunder_all.extend(lines)
            self.mod.dunder_all_lines.update(lines)
            self.mod.dunder_all_partial |= partial
        else:
            self.mod.dunder_all = list(lines)
            self.mod.dunder_all_lines = lines
            self.mod.dunder_all_partial = partial

    # -- imports -------------------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            local = alias.asname or alias.name.split(".")[0]
            self._bind(local, node.lineno, imported=True)
            self.mod.imports.append(
                ImportRef(
                    module=alias.name,
                    name=None,
                    alias=alias.asname or alias.name,
                    line=node.lineno,
                    in_try=self._is_optional_import(alias.name, 0),
                    in_function=self.func_depth > 0,
                    type_checking=self.type_checking_depth > 0,
                    version_checked=self.version_depth > 0,
                    env_checked=self.env_depth > 0,
                    in_main=self.main_depth > 0,
                )
            )
            if alias.name.split(".")[0] in _LOGGING_MODULES:
                self.mod.uses_logging = True

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        target = resolve_relative(self.mod.name, self.mod.is_package, node.level, node.module)
        if (node.module or "").split(".")[0] in _LOGGING_MODULES and node.level == 0:
            self.mod.uses_logging = True
        for alias in node.names:
            if alias.name == "*":
                self.mod.has_star_import = True
                self.mod.imports.append(
                    ImportRef(
                        module=target,
                        name="*",
                        alias="*",
                        line=node.lineno,
                        level=node.level,
                        is_star=True,
                        in_try=self._is_optional_import(target, node.level),
                        in_function=self.func_depth > 0,
                        type_checking=self.type_checking_depth > 0,
                        version_checked=self.version_depth > 0,
                        env_checked=self.env_depth > 0,
                        in_main=self.main_depth > 0,
                    )
                )
                continue
            local = alias.asname or alias.name
            self._bind(local, node.lineno, imported=True)
            self.mod.imports.append(
                ImportRef(
                    module=target,
                    name=alias.name,
                    alias=local,
                    line=node.lineno,
                    level=node.level,
                    in_try=self._is_optional_import(target, node.level),
                    in_function=self.func_depth > 0,
                    type_checking=self.type_checking_depth > 0,
                    version_checked=self.version_depth > 0,
                    env_checked=self.env_depth > 0,
                    in_main=self.main_depth > 0,
                )
            )

    # -- control flow that changes how imports should be judged ---------------
    def visit_Try(self, node: ast.Try) -> None:
        # A `try` body may not reach its end, so a read inside one proves nothing about the order.
        self.order_try_depth += 1
        self._visit_try(node)
        self.order_try_depth -= 1

    def _visit_try(self, node: ast.Try) -> None:
        # In an import guard (`except ImportError`), the fallback and `else:` imports are optional too.
        guard = any(
            h.type is None
            or {pyfacts.dotted(t) for t in (h.type.elts if isinstance(h.type, ast.Tuple) else [h.type])}
            & {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
            for h in node.handlers
        )
        # Check if any handler explicitly catches NameError (directly or in a tuple).
        # Broad `except Exception` / `except BaseException` do NOT count, even though
        # NameError is a subclass of them at runtime.
        nameerror_guard = any(h.type is not None and _names_name_error(h.type) for h in node.handlers)
        probes = pyfacts.catches_attribute_error(node)
        probes_file = pyfacts.catches_file_error(node)
        probes_name = pyfacts.expects_name_error(node)
        self.try_depth += 1
        self.attr_error_depth += probes
        self.file_error_depth += probes_file
        self.name_error_depth += probes_name
        # Mark top-level (name, line) references in the try body as NameError-guarded.
        # References inside nested functions, classes, lambdas, comprehensions, or
        # generator expressions are NOT protected by an outer except NameError -
        # those execute later when the nested scope runs.
        if nameerror_guard:
            for stmt in node.body:
                self._mark_nameerror_guarded(stmt)
        before_body_guards = set(self.guarded_paths)
        for stmt in node.body:
            self.visit(stmt)
        body_cwd = self.cwd_changed
        self.guarded_paths = before_body_guards
        self.attr_error_depth -= probes
        self.file_error_depth -= probes_file
        self.name_error_depth -= probes_name
        if not guard:
            self.try_depth -= 1
        handlers_cwd = False
        for handler in node.handlers:
            before_handler_guards = set(self.guarded_paths)
            self.cwd_changed = body_cwd
            self.visit(handler)
            handlers_cwd = handlers_cwd or self.cwd_changed
            self.guarded_paths = before_handler_guards
        before_else_guards = set(self.guarded_paths)
        self.cwd_changed = body_cwd
        for stmt in node.orelse:
            self.visit(stmt)
        else_cwd = self.cwd_changed
        self.guarded_paths = before_else_guards
        if guard:
            self.try_depth -= 1
        before_final_guards = set(self.guarded_paths)
        self.cwd_changed = body_cwd or handlers_cwd or else_cwd
        for stmt in node.finalbody:
            self.visit(stmt)
        self.guarded_paths = before_final_guards

    visit_TryStar = visit_Try  # Python 3.11+

    def _visit_in_loop(self, node: ast.For | ast.AsyncFor | ast.While) -> None:
        # The body runs again, so a read at the top of it may follow the binding of a previous pass.
        self.order_loop_depth += 1
        if isinstance(node, ast.While):
            self._mark_read(node.test, "while", node.test)
            self.visit(node.test)
        else:
            self.visit(node.target)
            self.visit(node.iter)
        if (
            isinstance(node, ast.For)  # `async for` needs `__aiter__`, which is a separate question
            and (typ := self._receiver_type(node.iter))
            and not self.attr_error_depth
            and not self.call_error_depth
            and not self.try_depth
            and not self._guarded(node.iter, "__iter__")
            and not self._guarded(node.iter, "__getitem__")
        ):
            self.mod.iter_uses.append(MemberAccess(_receiver_text(node.iter) or "?", typ, "__iter__", node.lineno))
        before_body_guards = set(self.guarded_paths)
        for stmt in node.body:
            self.visit(stmt)
        body_cwd = self.cwd_changed
        self.guarded_paths = before_body_guards
        before_else_guards = set(self.guarded_paths)
        self.cwd_changed = body_cwd
        for stmt in node.orelse:
            self.visit(stmt)
        self.guarded_paths = before_else_guards
        self.cwd_changed = body_cwd or self.cwd_changed
        self.order_loop_depth -= 1

    visit_For = _visit_in_loop
    visit_AsyncFor = _visit_in_loop
    visit_While = _visit_in_loop

    def visit_With(self, node: ast.With | ast.AsyncWith) -> None:
        probes = pyfacts.suppresses_attribute_error(node)
        expects = pyfacts.expects_call_error(node)
        shadowed = self._shadowed_imports()
        expects_file = pyfacts.expects_file_error(node, imports=self.mod.imports, shadowed=shadowed)
        expects_store = pyfacts.expects_attribute_error(node)
        may_fail = pyfacts.expects_import_error(node)
        probes_name = pyfacts.expects_name_error(node)
        statement = "async with" if isinstance(node, ast.AsyncWith) else "with"
        self.patch_error_depth += probes or expects_store or may_fail  # also `with raises(...), patch(...):`
        before_with_guards = set(self.guarded_paths)
        suppresses_file = pyfacts.suppresses_file_error(node, imports=self.mod.imports, shadowed=shadowed)
        added_file_depth = 0

        for item in node.items:
            if isinstance(item.context_expr, ast.Call):
                self._with_calls[id(item.context_expr)] = statement

            self.visit(item)

            if suppresses_file and pyfacts.item_suppresses_file_error(
                item, imports=self.mod.imports, shadowed=shadowed
            ):
                self.file_error_depth += 1
                added_file_depth += 1

        self.attr_error_depth += probes
        self.call_error_depth += expects
        self.file_error_depth += expects_file
        self.store_error_depth += expects_store
        self.name_error_depth += probes_name
        self.try_depth += may_fail
        for stmt in node.body:
            self.visit(stmt)
        self.attr_error_depth -= probes
        self.call_error_depth -= expects
        self.file_error_depth -= expects_file + added_file_depth
        self.store_error_depth -= expects_store
        self.name_error_depth -= probes_name
        self.try_depth -= may_fail
        self.patch_error_depth -= probes or expects_store or may_fail
        if expects_file or added_file_depth:
            self.guarded_paths = before_with_guards

    visit_AsyncWith = visit_With

    def _reads_version(self, node: ast.AST) -> bool:
        for sub in ast.walk(node):
            name = sub.id if isinstance(sub, ast.Name) else sub.attr if isinstance(sub, ast.Attribute) else ""
            if name in _VERSION_READS or name in self.version_flags or _VERSION_FLAG.search(name):
                return True
        return False

    def _reads_platform(self, node: ast.AST) -> bool:
        return any(isinstance(sub, ast.Attribute) and pyfacts.dotted(sub) in _PLATFORM_READS for sub in ast.walk(node))

    def _reads_env_version(self, node: ast.AST) -> bool:
        for sub in ast.walk(node):
            name = sub.id if isinstance(sub, ast.Name) else sub.attr if isinstance(sub, ast.Attribute) else ""
            if (
                (name in _VERSION_READS and name != "find_spec")
                or name in self.version_flags
                or _VERSION_FLAG.search(name)
            ):
                return True
        return False

    def visit_If(self, node: ast.If) -> None:
        test = node.test
        is_tc = (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
            isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
        )
        is_main = (
            isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Name)
            and test.left.id == "__name__"
            and any(isinstance(c, ast.Constant) and c.value == "__main__" for c in test.comparators)
        )
        if is_main and not self.func_depth:
            self.mod.is_entry = True
        is_debug = pyfacts.is_debug_guard(test)
        versioned = self._reads_version(test)
        leaves = isinstance(node.body[-1], (ast.Raise, ast.Return)) or (
            isinstance(node.body[-1], ast.Expr)
            and isinstance(node.body[-1].value, ast.Call)
            and pyfacts.dotted(node.body[-1].value.func).rsplit(".", 1)[-1] in ("exit", "skip")
        )
        env_guarded = self._reads_platform(test) or (self._reads_env_version(test) and (bool(node.orelse) or leaves))
        spec_pkgs = _find_spec_packages(test)
        pos_guards, neg_guards = pyfacts.file_existence_guards(
            test, imports=self.mod.imports, shadowed=self._shadowed_imports()
        )
        self._mark_read(test, "if", test)
        self.visit(test)
        self.version_depth += versioned
        self.env_depth += env_guarded
        if is_tc:
            self.type_checking_depth += 1
        if is_debug:
            self.debug_depth += 1
        if spec_pkgs:
            self.find_spec_guards.append(spec_pkgs)
        main_guard = is_main and not self.func_depth
        if main_guard:
            self.main_depth += 1

        before_body_guards = set(self.guarded_paths)
        incoming_cwd = self.cwd_changed
        self.guarded_paths |= pos_guards
        for stmt in node.body:
            self.visit(stmt)
        body_cwd = self.cwd_changed
        self.guarded_paths = before_body_guards

        if main_guard:
            self.main_depth -= 1
        if spec_pkgs:
            self.find_spec_guards.pop()
        if is_debug:
            self.debug_depth -= 1
        if is_tc:
            self.type_checking_depth -= 1
        before_else_guards = set(self.guarded_paths)
        self.cwd_changed = incoming_cwd
        self.guarded_paths |= neg_guards
        for stmt in node.orelse:
            self.visit(stmt)
        else_cwd = self.cwd_changed
        self.guarded_paths = before_else_guards
        self.cwd_changed = body_cwd or else_cwd
        # `if sys.version_info < (3, 11): raise ...` leaves every later line behind the check too.
        self.version_depth -= versioned and not leaves
        self.env_depth -= env_guarded and not leaves
        if neg_guards and pyfacts.terminates_scope(node.body[-1]):
            self.guarded_paths |= neg_guards

    def visit_IfExp(self, node: ast.IfExp) -> None:
        pos_guards, neg_guards = pyfacts.file_existence_guards(
            node.test, imports=self.mod.imports, shadowed=self._shadowed_imports()
        )
        self.visit(node.test)
        incoming_cwd = self.cwd_changed
        before_body = set(self.guarded_paths)
        self.guarded_paths |= pos_guards
        self.visit(node.body)
        body_cwd = self.cwd_changed
        self.guarded_paths = before_body
        self.cwd_changed = incoming_cwd
        before_else = set(self.guarded_paths)
        self.guarded_paths |= neg_guards
        self.visit(node.orelse)
        else_cwd = self.cwd_changed
        self.guarded_paths = before_else
        self.cwd_changed = body_cwd or else_cwd

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        before_guards = set(self.guarded_paths)
        imports = self.mod.imports
        shadowed = self._shadowed_imports()
        is_and = isinstance(node.op, ast.And)
        for value in node.values:
            self.visit(value)
            pos_guards, neg_guards = pyfacts.file_existence_guards(value, imports=imports, shadowed=shadowed)
            self.guarded_paths |= pos_guards if is_and else neg_guards
        self.guarded_paths = before_guards

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        last = node.body[-1]
        reraises = isinstance(last, ast.Raise) and last.exc is None
        if node.type is None and not reraises:
            self.mod.bare_excepts.append(node.lineno)
        self.mod.has_except = True
        if _names_every_error(node.type) and all(_does_nothing(stmt) for stmt in node.body):
            self.mod.swallowed_excepts.append(node.lineno)
        if node.type is not None:
            self.visit(node.type)
        outer_scope = self.scope
        if node.name:
            # Python deletes the name when the handler ends, so only the handler sees it.
            self._record_bound(node.name, node.lineno)
            if self._at_top:
                self.mod.top_bound.add(node.name)
            self.scope = _Scope("block", outer_scope)
            self.scope.bound.add(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self.scope = outer_scope

    # -- names ----------------------------------------------------------------
    def _is_recursion(self, name: str) -> bool:
        """The function being read names itself, and not a parameter, local or import of the same name."""
        return name == self.own_name and not any(name in env for env in self.envs[1:])

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            use = NameUse(node.id, node.lineno)
            self.mod.name_loads.append(use)
            if not self.annotation_depth and not self.name_error_depth:
                self.scoped_loads.append((use, self.scope))
                if self.scope.kind == "function" and not self.order_loop_depth and not self.order_try_depth:
                    self.order_loads.append((use, self.scope))
            if not self._is_recursion(node.id):
                self.mod.referenced_names.add(node.id)
            if node.id in ("logger", "log", "_logger", "LOGGER", "_log"):
                self.mod.uses_logging = True
        else:
            if isinstance(node.ctx, ast.Del):
                self._binding_scope().deleted.add(node.id)
            self._bind(node.id, node.lineno)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        use = self._value_reads.pop(id(node), None)
        if isinstance(node.ctx, ast.Load) and id(node) not in self._handled:
            typ, via_prop = self._receiver_type_and_source(node.value)
            if not typ:
                typ = self._imported_receiver(node.value)
            if typ and not self._guarded(node.value, node.attr):
                self.mod.member_accesses.append(
                    MemberAccess(
                        _receiver_text(node.value) or "?",
                        typ,
                        node.attr,
                        node.lineno,
                        value_use=use,
                        via_property=via_prop,
                    )
                )
        elif isinstance(node.ctx, ast.Store) and id(node) not in self._handled and not self.store_error_depth:
            typ, via_prop = self._receiver_type_and_source(node.value)
            if not typ:
                typ = self._imported_receiver(node.value)
            if typ and not self._guarded(node.value, node.attr):
                self.mod.member_stores.append(
                    MemberAccess(
                        _dotted(node.value) or "?",
                        typ,
                        node.attr,
                        node.lineno,
                        via_property=via_prop,
                    )
                )
        self.mod.referenced_names.add(node.attr)
        if isinstance(node.ctx, (ast.Store, ast.Del)) and not (
            isinstance(node.value, ast.Name) and self._lookup(node.value.id).startswith("@class:")
        ):
            self.mod.foreign_attr_stores.add(node.attr)
        if (
            (base := pyfacts.dotted(node.value))
            and isinstance(node.ctx, ast.Load)
            and not self.store_error_depth
            and not self._guarded(node.value, node.attr)
        ):
            guarded = bool(self.try_depth or self.version_depth or self.type_checking_depth or self.env_depth)
            self.mod.attr_refs.append(AttrRef(base, node.attr, node.lineno, guarded))
            self.attr_scopes.append(self.scope)
        self.generic_visit(node)

    def visit_arg(self, node: ast.arg) -> None:
        self._record_bound(node.arg, node.lineno)
        self._visit_annotation(node.annotation)

    def visit_Global(self, node: ast.Global) -> None:
        for name in node.names:
            self._record_bound(name, node.lineno)
            self.module_scope.bound.add(name)
            self._binding_scope().declared_global.add(name)
        self.mod.top_bound.update(node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        for name in node.names:
            self._scope_bind(name, node.lineno)
            self._binding_scope().declared_nonlocal.add(name)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name:
            self._scope_bind(node.name, node.lineno)
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name:
            self._scope_bind(node.name, node.lineno)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest:
            self._scope_bind(node.rest, node.lineno)
        self.generic_visit(node)

    def visit_TypeVar(self, node: ast.AST) -> None:  # Python 3.12 type params
        name = getattr(node, "name", None)
        if name:
            self._record_bound(name, getattr(node, "lineno", 0))
            self.scope.bound.add(name)
        self.generic_visit(node)

    visit_ParamSpec = visit_TypeVar
    visit_TypeVarTuple = visit_TypeVar

    def _record_custom_test_env(self, node: ast.AST) -> None:
        if (key := pyfacts.custom_test_env_key(node)) is not None:
            self.mod.markers.append(Marker(key.lineno, "custom-test-env", key.value))

    def visit_Compare(self, node: ast.Compare) -> None:
        self._record_custom_test_env(node)
        if pyfacts.is_test_special_case(node):
            self.mod.markers.append(Marker(node.lineno, "test-special-case", ast.unparse(node)[:80]))
        operands = [node.left, *node.comparators]
        for op, left, right in zip(node.ops, operands, operands[1:], strict=False):
            if symbol := _COMPARE_OPS.get(type(op)):
                for operand, other in ((left, right), (right, left)):
                    if _is_number_or_text(other):
                        self._mark_read(operand, symbol, node)
        self.generic_visit(node)

    def _debugger_call_label(self, node: ast.Call) -> str | None:
        func = node.func
        if isinstance(func, ast.Name):
            if func.id == "breakpoint" and not any(func.id in env for env in self.envs):
                return "breakpoint()"
            for imp in self.mod.imports:
                if imp.alias == func.id and imp.module in pyfacts.DEBUGGER_MODULES and imp.name == "set_trace":
                    return f"{imp.module}.set_trace()"
            return None
        if isinstance(func, ast.Attribute) and func.attr == "set_trace" and isinstance(func.value, ast.Name):
            name = func.value.id
            if name in pyfacts.DEBUGGER_MODULES and not any(
                imp.alias == name and imp.module not in pyfacts.DEBUGGER_MODULES for imp in self.mod.imports
            ):
                return f"{name}.set_trace()"
            for imp in self.mod.imports:
                if imp.alias == name and imp.name is None and imp.module in pyfacts.DEBUGGER_MODULES:
                    return f"{imp.module}.set_trace()"
        return None

    def visit_Call(self, node: ast.Call) -> None:
        self._record_custom_test_env(node)
        if pyfacts.is_test_special_case(node):
            self.mod.markers.append(Marker(node.lineno, "test-special-case", ast.unparse(node)[:80]))
        if not self.debug_depth and (dbg := self._debugger_call_label(node)):
            self.mod.markers.append(Marker(node.lineno, "debugger", dbg, pyfacts.excerpt(ast.unparse(node))))
        func = node.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "__all__":
            self.mod.dunder_all_partial = True
        if (
            isinstance(func, ast.Name)
            and func.id == "len"
            and len(node.args) == 1
            and not node.keywords
            and "len" not in self.mod.bound_names
            and not any("len" in env for env in self.envs)
            and (typ := self._receiver_type(node.args[0]))
            and not self.attr_error_depth
            and not self.call_error_depth
            and not self.try_depth
            and not self._guarded(node.args[0], "__len__")
        ):
            self.mod.len_uses.append(MemberAccess(_receiver_text(node.args[0]) or "?", typ, "__len__", node.lineno))
        site = pyfacts.call_site(node)
        site.result_use = self.result_uses.get(id(node), "")
        site.sequence_use = self.sequence_uses.get(id(node), "")
        site.none_result_uses = self.none_uses.get(id(node), [])
        site.with_statement = self._with_calls.pop(id(node), "")
        if self.call_error_depth:
            site.expects_error = True
        if (
            isinstance(func, ast.Name)
            and func.id == self.constructor_receiver
            and self.func_depth == 1
            and len(self.class_stack) == 1
            and self.scope.kind == "function"
        ):
            self.mod.member_accesses.append(
                MemberAccess(
                    func.id,
                    f"@constructor:{self.class_stack[0]}",
                    "__init__",
                    node.lineno,
                    site,
                )
            )
        elif (
            isinstance(func, ast.Call)
            and isinstance(func.func, ast.Name)
            and func.func.id == "type"
            and len(func.args) == 1
            and not func.keywords
            and isinstance(func.args[0], ast.Name)
            and func.args[0].id == self.instance_constructor_receiver
            and self.func_depth == 1
            and len(self.class_stack) == 1
            and self.scope.kind == "function"
            and "type" not in self.mod.bound_names
            and not any("type" in env for env in self.envs)
            and "type" not in self._shadowed_imports()
        ):
            self.mod.member_accesses.append(
                MemberAccess(
                    ast.unparse(func),
                    f"@constructor:{self.class_stack[0]}",
                    "__init__",
                    node.lineno,
                    site,
                )
            )
        elif isinstance(func, ast.Attribute) and (typ := (pair := self._receiver_type_and_source(func.value))[0]):
            self._handled.add(id(func))
            if not self._guarded(func.value, func.attr):
                self.mod.member_accesses.append(
                    MemberAccess(
                        _receiver_text(func.value) or "?",
                        typ,
                        func.attr,
                        node.lineno,
                        site,
                        via_property=pair[1],
                    )
                )
        elif isinstance(func, (ast.Name, ast.Attribute)) and (callee := pyfacts.dotted(func)):
            first = node.args[0] if node.args else None
            arg_type = ""
            if isinstance(first, ast.Name) and callee.endswith("replace"):
                head = callee.split(".")[0]
                if not any(head in env for env in self.envs[1:]):  # a local name hides the import
                    arg_type = self._receiver_type(first)
            self.mod.name_calls.append(NameCall(callee, site, arg_type))
            self.call_scopes.append(self.scope)
            if isinstance(func, ast.Attribute) and (imp_typ := self._imported_receiver(func.value)):
                self._handled.add(id(func))
                if not self._guarded(func.value, func.attr):
                    self.mod.member_accesses.append(
                        MemberAccess(
                            _receiver_text(func.value) or "?",
                            imp_typ,
                            func.attr,
                            node.lineno,
                            site,
                        )
                    )
        fname = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if fname == "print" and isinstance(func, ast.Name) and _is_log_print(node):
            self.mod.print_calls.append(node.lineno)
        if fname in _DYNAMIC_IMPORT_CALLS:
            self.mod.dynamic_imports = True
        literal_import = self._import_module_literal(node)
        if literal_import is not None:
            self.mod.dynamic_import_calls.append(DynamicImport(literal_import, node.lineno, in_try=self.try_depth > 0))
        if (callee := pyfacts.dotted(func)) and (patched := pyfacts.patch_target(node, callee)):
            patched.in_try = self.try_depth > 0 or self.patch_error_depth > 0
            self.patches.append((callee, patched, self.scope))
        if fname in ("getattr", "hasattr") and len(node.args) >= 2:
            arg = node.args[1]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                self.mod.string_refs.add(arg.value)
        shadowed = self._shadowed_imports()
        if (
            not self.file_error_depth
            and (path_lit := pyfacts.read_path_literal(node, imports=self.mod.imports, shadowed=shadowed)) is not None
            and not (self.cwd_changed and not pyfacts.is_absolute_data_path(path_lit.value))
            and pyfacts.normalise_data_path(path_lit.value) not in self.guarded_paths
        ):
            self.mod.path_refs.append(NameUse(path_lit.value, path_lit.lineno))
        if (written := pyfacts.write_path_literal(node, imports=self.mod.imports, shadowed=shadowed)) is not None:
            self.guarded_paths.add(pyfacts.normalise_data_path(written.value))
        if pyfacts.is_chdir_call(node, imports=self.mod.imports, shadowed=shadowed):
            self.cwd_changed = True
        expects_file = pyfacts.is_file_error_assert_raises(node)
        guarded_lambda = node.args[1] if expects_file and isinstance(node.args[1], ast.Lambda) else None
        if guarded_lambda is not None:
            self._file_error_lambdas.add(id(guarded_lambda))
        self.file_error_depth += expects_file
        self.generic_visit(node)
        self.file_error_depth -= expects_file
        if guarded_lambda is not None:
            self._file_error_lambdas.discard(id(guarded_lambda))

    def _import_module_literal(self, node: ast.Call) -> str | None:
        """The string argument of importlib.import_module() when it is a literal."""
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "import_module":
            if not isinstance(func.value, ast.Name):
                return None
            importlib_names = {"importlib"} | {
                imp.alias for imp in self.mod.imports if imp.module == "importlib" and imp.name is None
            }
            if func.value.id not in importlib_names:
                return None
        elif isinstance(func, ast.Name):
            direct = {
                imp.alias for imp in self.mod.imports if imp.module == "importlib" and imp.name == "import_module"
            }
            if func.id not in direct:
                return None
        else:
            return None

        arg = node.args[0] if node.args else None
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            return None
        if not arg.value or arg.value.startswith("."):
            return None
        return arg.value

    def visit_Constant(self, node: ast.Constant) -> None:
        if node.value in pyfacts.PYTEST_ENV_VARS:
            self.mod.markers.append(Marker(node.lineno, "test-special-case", node.value))
        if isinstance(node.value, str) and len(node.value) <= 300:
            self.mod.string_refs.update(_IDENT_RE.findall(node.value))


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _apply_shared_skips(mod: Module, tree: ast.Module) -> None:
    """Give tests shared skip / xfail marks, including an unconditional module skip."""
    module_marks = pyfacts.pytestmark_skips(tree.body)
    if pyfacts.pytest_module_skip(tree.body):
        module_marks.append(pyfacts.PYTEST_MODULE_SKIP)
    class_marks: dict[str, list[str]] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef):
            decorated = [
                name
                for d in stmt.decorator_list
                if (name := pyfacts.dotted(d.func if isinstance(d, ast.Call) else d)).rsplit(".", 1)[-1]
                in pyfacts.SKIP_NAMES
            ]
            shared = decorated + pyfacts.pytestmark_skips(stmt.body)
            class_marks[stmt.name] = shared + pyfacts.class_switch_offs(stmt)
    for sym in mod.symbols.values():
        if sym.test_asserts < 0:
            continue
        owner = sym.qualname.split(".")[0] if "." in sym.qualname else ""
        for mark in module_marks + class_marks.get(owner, []):
            if mark not in sym.test_skips:
                sym.test_skips.append(mark)


def _apply_test_patches(mod: Module, tree: ast.Module) -> None:
    """Record monkeypatched targets that each test function asserts directly on."""
    shadowed = {q for q in mod.symbols if "." not in q}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith("test"):
            sym = mod.symbols.get(stmt.name)
            if sym is not None and sym.test_asserts >= 0:
                sym.test_patched_calls = pyfacts.patched_self_calls(stmt, mod.imports, shadowed)
        elif isinstance(stmt, ast.ClassDef):
            for item in stmt.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test"):
                    sym = mod.symbols.get(f"{stmt.name}.{item.name}")
                    if sym is not None and sym.test_asserts >= 0:
                        sym.test_patched_calls = pyfacts.patched_self_calls(item, mod.imports, shadowed)


def _keeps_test(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Only pytest marks, unittest skips and mock patches: another decorator may register the function."""
    parts = [_dotted(d).split(".") for d in node.decorator_list]
    return all("mark" in p or "patch" in p or p[-1] in pyfacts.SKIP_NAMES for p in parts)


def _apply_hidden_tests(mod: Module, tree: ast.Module) -> None:
    """Record the earlier tests that a test with the same name, directly in the same body, replaces."""
    for owner in [tree, *(s for s in tree.body if isinstance(s, ast.ClassDef))]:
        prefix = f"{owner.name}." if isinstance(owner, ast.ClassDef) else ""
        last: dict[str, int] = {}  # test name -> index of its latest definition
        hidden: dict[str, list[int]] = {}
        for i, stmt in enumerate(owner.body):
            if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) or not stmt.name.startswith("test"):
                continue
            name = stmt.name
            if name in last:
                old = owner.body[last[name]]
                # `first = test_a` or `@test_a.register` still reaches the earlier one.
                used = any(
                    isinstance(n, ast.Name) and n.id == name
                    for between in owner.body[last[name] + 1 : i + 1]
                    for n in ast.walk(between)
                )
                if _keeps_test(old) and not used:
                    hidden.setdefault(name, []).append(old.lineno)
            last[name] = i
            sym = mod.symbols.get(prefix + name)
            if sym is not None and sym.line == stmt.lineno:
                sym.hidden_tests = hidden.get(name, [])


def _apply_param_cases(mod: Module, tree: ast.Module) -> None:
    """Count the `parametrize` cases of each test; those of its class multiply them."""
    for owner in [tree, *(s for s in tree.body if isinstance(s, ast.ClassDef))]:
        prefix, shared = (f"{owner.name}.", owner.decorator_list) if isinstance(owner, ast.ClassDef) else ("", [])
        for stmt in owner.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sym = mod.symbols.get(prefix + stmt.name)
                if sym is not None and sym.test_asserts >= 0 and sym.line == stmt.lineno:
                    sym.param_cases = pyfacts.param_cases(stmt.decorator_list + shared)
                    sym.parametrize_missing = pyfacts.parametrize_missing_names(stmt, stmt.decorator_list + shared)


def parse_module(source: str, path: str, name: str, is_test: bool = False) -> Module:
    """Parse one Python file into a :class:`Module`."""
    mod = Module(
        path=path,
        name=name,
        is_package=path.endswith("__init__.py"),
        is_test=is_test,
        lines=source.count("\n") + 1,
    )
    try:
        with warnings.catch_warnings():
            # Invalid escape sequences and the like in the analysed code are not wirecheck's output.
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError) as exc:
        mod.parse_error = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, SyntaxError):
            mod.parse_error = f"{type(exc).__name__}: {exc.msg}"
            mod.parse_error_line = exc.lineno or 0
        return mod
    collector = _Collector(mod, pyfacts.shadowed_builtin_names(tree), pyfacts.rebound_names(tree))
    collector.containers = pyfacts.item_containers(tree, collector.shadowed)
    collector.source_lines = re.split(r"\r\n|\r|\n", source)
    collector.result_uses, collector.sequence_uses = pyfacts.result_uses(tree)
    collector.none_uses = pyfacts.none_result_uses(tree)
    collector.envs.append(pyfacts.local_types(None, tree.body, "", collector.containers, collector.rebound))
    collector.guards.append(pyfacts.guarded_members([n for n in tree.body if not isinstance(n, _SCOPES)]))
    collector._docstring_markers(tree)
    for stmt in tree.body:
        match stmt:
            case ast.Assign(targets=targets):
                mod.sets_down_revision |= any(
                    isinstance(target, ast.Name) and target.id == "down_revision" for target in targets
                )
            case ast.AnnAssign(target=ast.Name(id="down_revision"), value=value) if value is not None:
                mod.sets_down_revision = True
        match stmt:
            case (
                ast.Assign(targets=[ast.Name(id=bound_name)], value=ast.Lambda(args=args))
                | ast.AnnAssign(target=ast.Name(id=bound_name), value=ast.Lambda(args=args))
            ):
                mod.module_lambdas[bound_name] = pyfacts.param_spec(args)
        collector.visit(stmt)
    for bound_name in mod.module_lambdas.keys() & (collector.module_rebound | collector.rebound):
        mod.module_lambdas[bound_name] = None
    rebound = collector.module_rebound | collector.rebound
    mod.module_types = {k: v for k, v in collector.envs[0].items() if v and k not in rebound}
    for sym in mod.top_level():
        if sym.kind == "function" and sym.name in (collector.module_rebound | collector.rebound):
            sym.returns_only_none = sym.returns_plain_value = False
    mod.top_bound_lines = dict(collector.module_scope.binds)
    mod.hidden_loads = [
        HiddenUse(use.name, use.line, collector.bound_lines[use.name])
        for use, scope in collector.scoped_loads
        if use.name in mod.bound_names and scope.binder(use.name) is None
    ]
    module_level = [s for s in tree.body if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    mod.typed_attrs.extend(
        TypedAttr(name, attr, line, typ)
        for name, attr, line, typ in pyfacts.typed_attr_refs(
            None, module_level, "", collector.shadowed, collector.rebound
        )
    )
    # A read whose every local binding in the same function comes below it: the name is a local of
    # that function, so the read cannot fall back to the module, and it raises UnboundLocalError.
    # A binding inside a loop or a `try` may already have run, so those names are left alone.
    mod.early_loads = [
        EarlyUse(use.name, use.line, scope.binds[use.name])
        for use, scope in collector.order_loads
        if use.name in scope.binds
        and use.line < scope.binds[use.name]
        and use.name not in scope.unsafe
        and use.name not in scope.declared_global
        and use.name not in scope.declared_nonlocal
        and use.name not in scope.deleted
    ]
    # Only now is every scope complete: a name may be bound below the line that uses it.
    # `app.store.save` matters only when `app` is imported, not for every `self.x.y`.
    imported = {imp.alias.split(".")[0] for imp in mod.imports}
    mod.attr_refs = [
        r
        for r, scope in zip(mod.attr_refs, collector.attr_scopes, strict=True)
        if not scope.hides(head := r.base.split(".")[0]) and (r.base == head or head in imported)
    ]
    mod.name_calls = [
        c
        for c, scope in zip(mod.name_calls, collector.call_scopes, strict=True)
        if not scope.hides(c.callee.split(".")[0])
        and (c.callee not in mod.module_lambdas or scope.binder(c.callee) is collector.module_scope)
    ]
    for callee, target, scope in collector.patches:
        if target.receiver and scope.hides(target.receiver.split(".")[0]):
            continue
        patch = callee.removesuffix(".object")
        if (
            target.is_setattr
            or pyfacts.is_mocker_patch(patch)
            or (pyfacts.is_mock_patch(patch, mod.imports) and not scope.hides(patch.split(".")[0]))
        ):
            mod.patch_targets.append(target)
    # `__getattr__, __dir__, _ = lazy.attach(...)` binds it without a definition.
    mod.has_module_getattr = "__getattr__" in mod.symbols or "__getattr__" in mod.top_bound
    if is_test:
        _apply_shared_skips(mod, tree)
        _apply_test_patches(mod, tree)
        _apply_hidden_tests(mod, tree)
        _apply_param_cases(mod, tree)
    first_line = None
    if tree.body:
        first = tree.body[0]
        first_line = min([first.lineno, *(d.lineno for d in getattr(first, "decorator_list", []))])
    mod.suppressions, comment_markers, mod.file_suppressions = _scan_comments(source, first_line, tree)
    _classify_coverage_markers(tree, comment_markers, mod.imports)
    mod.markers.extend(comment_markers)
    mod.markers.sort(key=lambda mk: mk.line)
    return mod
