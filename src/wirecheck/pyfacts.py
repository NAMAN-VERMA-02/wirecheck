"""Pure helpers that turn AST nodes into the facts the contract checks need.

Kept separate from the visitor in ``pyparse`` so each fact can be tested on its own:
parameter specs, annotation types, class membership, local receiver types, stub
bodies, test assertions and give-up markers.
"""

from __future__ import annotations

import ast
import math
import ntpath
import posixpath
import re
from collections import Counter
from collections.abc import Container, Mapping

from .model import CallSite, ClassInfo, ImportRef, ParamSpec, PatchTarget

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

DATACLASS_DECORATORS = {
    "dataclass",
    "dataclasses.dataclass",
    "attr.s",
    "attr.attrs",
    "attrs.define",
    "attrs.frozen",
    "attrs.mutable",
    "attr.define",
    "attr.frozen",
    "define",
    "frozen",
    "mutable",
    "pydantic.dataclasses.dataclass",
}
ATTRS_DECORATORS = DATACLASS_DECORATORS - {"dataclass", "dataclasses.dataclass", "pydantic.dataclasses.dataclass"}
ATTRS_FIELD_CALLS = {"attr.ib", "attr.attrib", "attr.field", "attrs.field", "field"}
DATACLASS_FIELD_CALLS = {"field", "dataclasses.field"}
KW_ONLY_MARKERS = {"KW_ONLY", "dataclasses.KW_ONLY"}
TUPLE_LIKE_BASES = {"NamedTuple", "typing.NamedTuple", "TypedDict", "typing.TypedDict", "typing_extensions.TypedDict"}
# Class decorators that do not add attributes we cannot see.
HARMLESS_CLASS_DECORATORS = DATACLASS_DECORATORS | {
    "total_ordering",
    "functools.total_ordering",
    "unique",
    "enum.unique",
    "final",
    "typing.final",
    "runtime_checkable",
    "typing.runtime_checkable",
    "deprecated",
    "typing_extensions.deprecated",
    "warnings.deprecated",
}

_LINE_END = r"[^\w\n]*(?:\n|\Z)"


def _stand_in(kind: str, noun: str) -> str:
    """Pattern for words such as "dummy values" where they say that the code fakes something.

    The same words are normal in statistics, SQL and forms ("split the sample data"), so they only count when they
    are the whole comment, when the code returns or uses them, or when they are there "for now" or "for testing".
    """
    return (
        rf"(?:^\W*(?:just |some |for now,? )?{kind} {noun}(?={_LINE_END})"
        rf"|\b(?:return(?:s|ing)?|us(?:e|es|ing)|hard-?coded) (?:a |some )?{kind} {noun}\b"
        rf"|\b{kind} {noun} (?:for (?:now|testing|demo\w*)|until)\b)"
    )


_GIVE_UP_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "TODO",
        re.compile(
            # Distinguish todo-domain nouns from unfinished-work markers.
            r"(?<![A-Za-z])(?!TODO\.md\b)(?:"
            r"(?<!\ba )(?<!\bthe )TODO"
            r"|TODO(?![ \t]+(?:items?|lists?|apps?|tasks?)\b)"
            r"|FIXME)(?![A-Za-z])"
            r"|(?m:^[^\w\n]*WIP\b(?:\s*[:;,(\u2013\u2014-]|\s*$))",
            re.IGNORECASE,
        ),
    ),
    (
        "XXX/HACK",
        re.compile(
            # Skip both three-letter groups in the phone placeholder XXX-XXX-XXXX.
            r"(?<![A-Za-z])(?:(?<!XXX-)XXX(?!-XXX-XXXX\b)|HACK)(?![A-Za-z])"
            r"|(?i:\bquick hack until (?:the )?api is ready\b)"
        ),
    ),
    (
        "in a real implementation",
        re.compile(
            r"\bin a (?:real|production|full|complete|proper) "
            r"(?:implementation|app|application|system|scenario|world|project|environment|setting|codebase)\b",
            re.IGNORECASE,
        ),
    ),
    ("for simplicity", re.compile(r"\bfor (?:simplicity|brevity|the sake of simplicity)\b", re.IGNORECASE)),
    ("simplified", re.compile(r"\bsimplified (?:version|implementation|logic|example|approach)\b", re.IGNORECASE)),
    (
        "placeholder",
        re.compile(
            r"\b(?:this is (?:just |only )?a|as a|temporary|stub|dummy) place-?holder\b"
            r"|\bplace-?holder (?:implementation|logic|code|function|method|data|response|for now|until)\b"
            # "Placeholder shown in the search box" describes a feature, "Placeholder: ..." or "Placeholder for ..." a gap
            rf"|^\W*place-?holder(?:{_LINE_END}|\s*[:;,.(\u2013\u2014-]|\s+for\b(?! the| user)|\s+to be\b"
            r"|\s+(?:that|which) (?:always |just |only )?returns?\b)"
            r"|" + _stand_in("place-?holder", "values?"),
            re.IGNORECASE,
        ),
    ),
    (
        "mock data",
        re.compile(
            r"\b(?:mock|fake) (?:data|implementation|response|values?|results?)\b"
            r"|\b(?:dummy|sample) (?:implementation|response)\b"
            r"|" + _stand_in("(?:dummy|sample)", "(?:data|values?|results?)"),
            re.IGNORECASE,
        ),
    ),
    (
        "not implemented",
        # "501 Not Implemented" is the name of an HTTP status
        re.compile(
            r"\bnot yet implemented\b|\bnot implemented yet\b"
            r"|(?<!501 )(?<!501: )(?<!501 \()\bnot implemented\b(?!\W{1,3}501\b)",
            re.IGNORECASE,
        ),
    ),
    ("implement later", re.compile(r"\bimplement (?:this|me|later|here)\b", re.IGNORECASE)),
    (
        "you would implement",
        re.compile(
            r"\byou (?:would|will|should|may|might|can) (?:need to |want to )?(?:implement|replace|add|plug in)\b"
            r"|\bleft as an exercise\b",
            re.IGNORECASE,
        ),
    ),
    (
        "replace with real",
        re.compile(r"\breplace (?:this |it )?with (?:the |a |an |your )?(?:real|actual|proper)\b", re.IGNORECASE),
    ),
    (
        "simulate the API call",
        re.compile(r"\bsimulat(?:e|ing) (?:the |an? )?(?:API call|request)\b", re.IGNORECASE),
    ),
    ("temporary workaround", re.compile(r"\btemporary (?:workaround|fix)\b", re.IGNORECASE)),
    ("hardcoded for now", re.compile(r"\bhard-?coded (?:for now|temporarily)\b", re.IGNORECASE)),
    (
        "existing code elided",
        re.compile(r"(?:\.\.\.|…)\s*\(?\s*(?:existing|rest of(?: the)?|remaining|other|previous) code", re.IGNORECASE),
    ),
    (
        "rest unchanged",
        re.compile(
            r"\brest of (?:the )?(?:code|file|function|implementation) (?:remains|stays|is) (?:the same|unchanged)\b"
            rf"|^[^\w\n]*(?:\.\.\.|…)[^\n]*\(\s*unchanged\s*\)(?={_LINE_END})",
            re.IGNORECASE,
        ),
    ),
    (
        "TBD",
        # A word such as TBDMS is a chemical group, and `tbd_count` is code
        re.compile(r"\bTBD\b", re.IGNORECASE),
    ),
    (
        "stubbed out",
        # A line that opens by saying the work is stubbed out, not a test double
        # that is stubbed, as in "the network layer is stubbed in tests"
        re.compile(r"(?m:^[^\w\n]*stubbed out\b)", re.IGNORECASE),
    ),
    (
        "not production ready",
        re.compile(r"\bnot (?:yet )?production[- ]ready\b", re.IGNORECASE),
    ),
    (
        "your code goes here",
        re.compile(r"\b(?:your code goes here|add your code here)\b", re.IGNORECASE),
    ),
    (
        "real call would go here",
        re.compile(r"\b(?:the )?real call would go here\b", re.IGNORECASE),
    ),
    (
        "skipping validation for now",
        re.compile(r"\bskip(?:ping)? validation for now\b(?!-)", re.IGNORECASE),
    ),
]

SKIP_NAMES = ("skip", "skipif", "skipIf", "skipUnless", "xfail", "expectedFailure")
PYTEST_MODULE_SKIP = "module: pytest.skip"
SKIP_IN_IF = "if: "  # prefix of a skip in a test body that depends on a condition


def is_super_call(node: ast.AST | None) -> bool:
    """A bare `super()`; the form with arguments may start at any class."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "super"
        and not node.args
        and not node.keywords
    )


def dotted(node: ast.AST | None) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = dotted(node.value)
        return f"{inner}.{node.attr}" if inner else ""
    return ""


def param_spec(args: ast.arguments) -> ParamSpec:
    positional = [a.arg for a in args.posonlyargs + args.args]
    n_defaults = len(args.defaults)
    kwonly = [a.arg for a in args.kwonlyargs]
    kwonly_required = [a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is None]
    return ParamSpec(
        positional=positional,
        n_required=len(positional) - n_defaults,
        posonly=len(args.posonlyargs),
        kwonly=kwonly,
        kwonly_required=kwonly_required,
        vararg=args.vararg is not None,
        varkw=args.kwarg is not None,
    )


def unread_parameters(node: FunctionNode, parameters: dict[str, int]) -> list[str]:
    reads: set[str] = set()
    for stmt in node.body:
        for part in ast.walk(stmt):
            if isinstance(part, ast.Call) and dotted(part.func) in {
                "locals",
                "builtins.locals",
                "vars",
                "builtins.vars",
            }:
                return []
            if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Load | ast.Del):  # `del x`: unused on purpose
                reads.add(part.id)
            if isinstance(part, ast.AugAssign) and isinstance(part.target, ast.Name):
                reads.add(part.target.id)
    return [name for name in parameters if not name.startswith("_") and name not in reads]


def annotation_type(node: ast.expr | None) -> str:
    """The single class an annotation names, as written, or "" when it is not one class."""
    if node is None:
        return ""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            return annotation_type(ast.parse(node.value, mode="eval").body)
        except SyntaxError:
            return ""
    if isinstance(node, (ast.Name, ast.Attribute)):
        name = dotted(node)
        return "" if name in ("None", "Any", "typing.Any", "object") else name
    if isinstance(node, ast.Subscript):
        head = dotted(node.value)
        if head in ("Optional", "typing.Optional"):
            return annotation_type(node.slice)
        if head in ("Annotated", "typing.Annotated", "typing_extensions.Annotated") and isinstance(
            node.slice, ast.Tuple
        ):
            return annotation_type(node.slice.elts[0]) if node.slice.elts else ""
        return ""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left, right = node.left, node.right
        if isinstance(right, ast.Constant) and right.value is None:
            return annotation_type(left)
        if isinstance(left, ast.Constant) and left.value is None:
            return annotation_type(right)
    return ""


# `x: list[Cart]` says that a `for` loop over `x` gives carts. A `dict` gives its keys, so it is not here.
_BUILTIN_CONTAINERS = ("list", "set", "tuple")
_TYPING_CONTAINERS = {
    "typing": ("List", "Set", "Tuple", "Iterable", "Sequence"),
    "collections.abc": ("Iterable", "Sequence"),
}


def item_containers(tree: ast.Module, shadowed: set[str]) -> set[str]:
    """How this module writes the containers of `item_type`. A project's own `Sequence` is not one."""
    found = set(_BUILTIN_CONTAINERS) - shadowed
    other: set[str] = set()  # names that something else binds
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            members = _TYPING_CONTAINERS.get(node.module or "", ()) if not node.level else ()
            for alias in node.names:
                (found if alias.name in members else other).add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _TYPING_CONTAINERS:
                    prefix = alias.asname or alias.name
                    found |= {f"{prefix}.{member}" for member in _TYPING_CONTAINERS[alias.name]}
        elif isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            other.add(node.name)
    return found - other


def _pattern_and_handler_names(node: ast.AST) -> str | None:
    """A name that is bound without an `ast.Name` node: by a `match` pattern or by `except ... as`."""
    if isinstance(node, ast.MatchAs | ast.MatchStar | ast.ExceptHandler):
        return node.name
    return node.rest if isinstance(node, ast.MatchMapping) else None


def item_type(node: ast.expr | None, containers: set[str]) -> str:
    """The class of every item of an annotated container, or "" when it is not one known class."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            return item_type(ast.parse(node.value, mode="eval").body, containers)
        except SyntaxError:
            return ""
    if not isinstance(node, ast.Subscript) or dotted(node.value) not in containers:
        return ""
    inner = node.slice
    if dotted(node.value).rsplit(".", 1)[-1].lower() == "tuple":
        # Only `tuple[X, ...]` has one item type. `tuple[X]` and `tuple[X, Y]` stay unknown.
        if not (isinstance(inner, ast.Tuple) and len(inner.elts) == 2):
            return ""
        inner, rest = inner.elts
        if not (isinstance(rest, ast.Constant) and rest.value is Ellipsis):
            return ""
    return annotation_type(inner)


def constructor_type(value: ast.expr | None) -> str:
    """`Foo(...)` or `pkg.Foo(...)` → "Foo"/"pkg.Foo" when it looks like a class call.

    `DB(...)` may be a class or a constant; `ProjectIndex.resolve_type` keeps project classes only.
    """
    if isinstance(value, ast.Await):
        return ""
    if isinstance(value, ast.Call):
        name = dotted(value.func)
        last = name.rsplit(".", 1)[-1]
        if last[:1].isupper():
            return name
    return ""


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _agreed(types: list[str]) -> str:
    """The one type every entry names, or "" when they are empty, unknown or disagree."""
    return types[0] if types and types[0] and all(t == types[0] for t in types) else ""


def value_type(value: ast.expr | None, names: dict[str, str]) -> str:
    """The class of an assigned value: a class call, a typed name, or `a or B()` / `B() if c else a`.

    `names` gives the known types of plain names (e.g. annotated parameters). Branches
    that are the constant `None` are ignored; all other branches must name the same class.
    """
    if isinstance(value, ast.Name):
        return names.get(value.id, "")
    if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
        return _agreed([value_type(v, names) for v in value.values if not _is_none(v)])
    if isinstance(value, ast.IfExp):
        return _agreed([value_type(v, names) for v in (value.body, value.orelse) if not _is_none(v)])
    return constructor_type(value)


def call_site(node: ast.Call) -> CallSite:
    # `*[a, b]` and `**{"k": v}` can be read, so they count like arguments written out.
    args: list[ast.expr] = []
    for arg in node.args:
        literal = isinstance(arg, ast.Starred) and isinstance(arg.value, (ast.List, ast.Tuple))
        args += arg.value.elts if literal else [arg]
    kwnames: list[str] = []
    kwstar = False
    for keyword in node.keywords:
        if keyword.arg:
            kwnames.append(keyword.arg)
            continue
        keys = keyword.value.keys if isinstance(keyword.value, ast.Dict) else [None]
        names = [k.value for k in keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
        kwnames += names
        kwstar = kwstar or len(names) < len(keys)
    return CallSite(
        line=node.lineno,
        nargs=sum(1 for a in args if not isinstance(a, ast.Starred)),
        kwnames=kwnames,
        star=any(isinstance(a, ast.Starred) for a in args),
        kwstar=kwstar,
        end_line=node.end_lineno or node.lineno,
    )


# Builtins that fail with a TypeError when their first argument is a coroutine.
_FAIL_ON_COROUTINE = {"all", "any", "dict", "enumerate", "float", "frozenset", "int", "iter", "len", "list", "next"}
_FAIL_ON_COROUTINE |= {"reversed", "round", "set", "sorted", "sum", "tuple"}
# What a coroutine object does have, so `load().close()` does not fail.
_COROUTINE_MEMBERS = {"close", "send", "throw"}


def _used_as_value(node: ast.AST) -> list[ast.expr]:
    """The direct parts of `node` that it uses in a way that is wrong for a coroutine."""
    match node:
        case ast.Expr(value=value) | ast.Starred(value=value) | ast.Subscript(value=value):
            return [value]
        case ast.FormattedValue(value=value) | ast.AugAssign(value=value):
            return [value]
        case ast.Attribute(value=value, attr=attr):
            return [] if attr in _COROUTINE_MEMBERS or attr.startswith(("cr_", "__")) else [value]
        case ast.BinOp(left=left, right=right):
            return [left, right]
        case ast.Compare(left=left, comparators=others):
            return [left, *others]
        case (
            ast.UnaryOp(operand=value) | ast.For(iter=value) | ast.AsyncFor(iter=value) | ast.comprehension(iter=value)
        ):
            return _truth_parts(value)
        case ast.If(test=value) | ast.While(test=value) | ast.IfExp(test=value) | ast.Assert(test=value):
            return _truth_parts(value)
        case ast.With(items=items) | ast.AsyncWith(items=items):
            return [i.context_expr for i in items]
        case ast.Match(subject=value):
            return [value]
        case ast.Raise(exc=value) if value is not None:
            return [value]
        case ast.Assign(targets=targets, value=value) if any(isinstance(t, (ast.Tuple, ast.List)) for t in targets):
            return [value]
        case ast.Call(func=func, keywords=keywords):
            return [func, *(k.value for k in keywords if k.arg is None)]
    return []


# Only for speed: most nodes of a file are none of these.
_USES_VALUES = (ast.Expr, ast.Starred, ast.Subscript, ast.FormattedValue, ast.AugAssign, ast.Attribute, ast.BinOp)
_USES_VALUES += (ast.Compare, ast.UnaryOp, ast.For, ast.AsyncFor, ast.comprehension, ast.If, ast.While, ast.IfExp)
_USES_VALUES += (ast.Assert, ast.With, ast.AsyncWith, ast.Match, ast.Raise, ast.Assign, ast.Call)
_TELLS_USE = (ast.Name, ast.Call, ast.Await, ast.Assign, ast.AnnAssign, ast.Global, ast.Nonlocal, ast.arg, ast.alias)
_TELLS_USE += (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
_LEAVES = (ast.expr_context, ast.Constant, ast.operator, ast.cmpop, ast.unaryop, ast.boolop, ast.Pass)


def _truth_parts(node: ast.expr) -> list[ast.expr]:
    """`a and b` as a condition tests `a` and `b`."""
    return [p for v in node.values for p in _truth_parts(v)] if isinstance(node, ast.BoolOp) else [node]


def result_uses(tree: ast.Module) -> tuple[dict[int, str], dict[int, str]]:
    """`id(call)` -> `CallSite.result_use` for every call whose result is awaited or used as a plain value,
    and `id(call)` -> `CallSite.sequence_use`."""
    uses: dict[int, str] = {}
    sequences: dict[int, str] = {}
    builtin_args: list[tuple[str, int]] = []
    names: dict[tuple[int, str], list[ast.Name]] = {}  # (function, name) -> where the function reads or binds it
    shared: set[tuple[int, str]] = set()  # names that a nested or an outer function may use as well
    stored: list[tuple[int, str, int]] = []  # `x = load()` in a function: (function, "x", id of the call)
    rebound: set[str] = set()  # builtins to which the file gives another meaning
    tried: set[int] = set()  # inside `try: ... except TypeError`, where an `await` may fail on purpose
    todo: list[tuple[ast.AST, tuple[int, ...]]] = [(tree, ())]
    while todo:
        node, functions = todo.pop()
        if isinstance(node, _USES_VALUES):
            for part in _used_as_value(node):
                uses[id(part)] = "value"
            if isinstance(node, ast.Subscript):
                sequences[id(node.value)] = "[...]"
        if isinstance(node, (ast.Try, ast.TryStar)) and any(
            _names_exception(h.type, {"TypeError"}) for h in node.handlers
        ):
            tried.update(id(sub) for sub in _walk_own(node.body))
        match node if isinstance(node, _TELLS_USE) else None:
            case ast.Await(value=value) if id(node) not in tried:
                uses[id(value)] = "await"
            case ast.Name(id=name, ctx=ctx):
                if functions:
                    names.setdefault((functions[-1], name), []).append(node)
                    shared.update((outer, name) for outer in functions[:-1])
                if name in _FAIL_ON_COROUTINE and not isinstance(ctx, ast.Load):
                    rebound.add(name)
            case ast.Call(func=ast.Name(id=name), args=[first, *_]) if name in _FAIL_ON_COROUTINE:
                builtin_args.append((name, id(first)))
            case ast.Assign(targets=[ast.Name(id=name)], value=ast.Call() as call) if functions:
                stored.append((functions[-1], name, id(call)))
            case ast.AnnAssign(target=ast.Name(id=name), value=ast.Call() as call) if functions:
                stored.append((functions[-1], name, id(call)))
            case ast.Global(names=declared) | ast.Nonlocal(names=declared) if functions:
                shared.update((functions[-1], name) for name in declared)
            case ast.arg(arg=name):
                rebound.add(name)
            case ast.alias(name=name, asname=asname):
                rebound.add(asname or name)
            case ast.ClassDef(name=name):
                rebound.add(name)
            case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name):
                rebound.add(name)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            functions = (*functions, id(node))
        todo += [(c, functions) for c in ast.iter_child_nodes(node) if not isinstance(c, _LEAVES)]
    uses.update((arg, "value") for name, arg in builtin_args if name not in rebound)
    if not {"len", "*"} & rebound:  # a star import may bring its own `len`
        sequences.update((arg, "len()") for name, arg in builtin_args if name == "len")
    for function, name, call in stored:
        found = names[(function, name)]
        reads = [n for n in found if isinstance(n.ctx, ast.Load)]
        # Bound once, and every read is wrong for a coroutine. `await x` or `gather(x)` may come later.
        once = (function, name) not in shared and len(found) == len(reads) + 1
        if once and all(uses.get(id(n)) == "value" for n in reads):
            uses[call] = "value"
    return uses, sequences


_PLAIN_TYPES = {"int", "float", "bool", "str", "bytes", "complex", "list", "tuple", "dict", "set", "frozenset", "None"}


def _never_awaitable(node: ast.expr | None, plain_names: Container[str] = ()) -> bool:
    match node:
        case ast.Name(id=name):
            return name in plain_names
        case None | ast.Constant() | ast.JoinedStr() | ast.List() | ast.Tuple() | ast.Dict() | ast.Set():
            return True
        case ast.ListComp() | ast.DictComp() | ast.SetComp() | ast.GeneratorExp() | ast.UnaryOp(op=ast.Not()):
            return True
        case ast.BoolOp(values=values):
            return all(_never_awaitable(v, plain_names) for v in values)
        case ast.IfExp(body=body, orelse=orelse):
            return _never_awaitable(body, plain_names) and _never_awaitable(orelse, plain_names)
    return False


def _normal_exit_paths(body: list[ast.stmt]) -> tuple[bool, bool] | None:
    """(Can fall through, can return normally); None for uncertain flow."""
    falls_through = True
    returns = False
    for stmt in body:
        if not falls_through:
            break
        if isinstance(stmt, ast.Return):
            returns = True
            falls_through = False
        elif isinstance(stmt, ast.Raise):
            falls_through = False
        elif isinstance(stmt, ast.If):
            left = _normal_exit_paths(stmt.body)
            right = _normal_exit_paths(stmt.orelse)
            if left is None or right is None:
                return None
            if isinstance(stmt.test, ast.Constant):
                left = right = left if bool(stmt.test.value) else right
            falls_through = left[0] or right[0]
            returns = returns or left[1] or right[1]
        elif isinstance(
            stmt, (ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.With, ast.AsyncWith, ast.Match)
        ):
            return None
    return falls_through, returns


def returns_only_none(node: FunctionNode) -> bool:
    """Whether a plain function's explicit returns and fall-through produce only None.
    Nested scopes are ignored; decorated, async, stub and generator functions are excluded.
    """
    if isinstance(node, ast.AsyncFunctionDef) or node.decorator_list or stub_kind(node) or is_generator(node):
        return False
    paths = _normal_exit_paths(node.body)
    if paths is None or not any(paths):
        return False
    return all(
        sub.value is None or isinstance(sub.value, ast.Constant) and sub.value.value is None
        for sub in _walk_own(node.body)
        if isinstance(sub, ast.Return)
    )


_EXIT_NAMES = ("exit", "_exit", "abort", "fail", "die")


def _always_leaves(body: list[ast.stmt]) -> bool:
    """No way through `body` reaches its end: each one returns, raises or loops for ever."""
    match body[-1] if body else None:
        case ast.Return() | ast.Raise():
            return True
        case ast.If(body=then, orelse=other):
            return _always_leaves(then) and _always_leaves(other)
        case ast.Try(body=tried, handlers=handlers, orelse=other, finalbody=final):
            if final and _always_leaves(final):
                return True
            return _always_leaves(other or tried) and all(_always_leaves(h.body) for h in handlers)
        case ast.Match(cases=cases):
            last = cases[-1]
            complete = isinstance(last.pattern, ast.MatchAs) and last.pattern.pattern is None and last.guard is None
            return complete and all(_always_leaves(c.body) for c in cases)
        case ast.While(test=ast.Constant(value=test), body=loop) if test:
            return not any(isinstance(n, ast.Break) for n in _walk_own(loop))
    return False


def _may_end_the_program(body: list[ast.stmt]) -> bool:
    """The last step calls something like `sys.exit`, so the function may never give a result."""
    match body[-1] if body else None:
        case ast.Expr(value=ast.Call(func=func)):
            name = dotted(func).rsplit(".", 1)[-1]
            return name in _EXIT_NAMES or name.lstrip("_").startswith("raise")
        case ast.If(body=then, orelse=other):
            return _may_end_the_program(then) or _may_end_the_program(other)
    return False


def return_kind(node: FunctionNode) -> str:
    """`Symbol.return_kind` of a plain function; async functions, generators and placeholders are ""."""
    if isinstance(node, ast.AsyncFunctionDef) or stub_kind(node) or is_generator(node):
        return ""
    returns = [sub for sub in _walk_own(node.body) if isinstance(sub, ast.Return)]
    given = [sub.value is not None and not _is_none(sub.value) for sub in returns]
    if given and all(given):
        return "value" if _always_leaves(node.body) else ""
    if any(given) or (not returns and _always_leaves(node.body)) or _may_end_the_program(node.body):
        return ""
    if node.returns is not None and dotted(node.returns).rsplit(".", 1)[-1] in ("NoReturn", "Never"):
        return ""
    return "none"


def none_result_uses(tree: ast.Module) -> dict[int, list[tuple[str, int]]]:
    """`id(call)` -> all (use kind, line) pairs for direct and simply stored calls."""
    bindings: dict[tuple[int, str], list[ast.Call]] = {}
    stores: Counter[tuple[int, str]] = Counter()
    loads: Counter[tuple[int, str]] = Counter()  # every read of a name, and the reads that need a value
    bases: Counter[tuple[int, str]] = Counter()
    protected: set[int] = set()
    declared_elsewhere: set[str] = set()
    scopes: dict[int, int] = {}
    todo: list[tuple[ast.AST, int]] = [(tree, 0)]
    while todo:
        node, scope = todo.pop()
        scopes[id(node)] = scope
        if isinstance(node, (ast.Try, ast.TryStar)) and any(
            h.type is None or _names_exception(h.type, {"AttributeError", "TypeError", "Exception", "BaseException"})
            for h in node.handlers
        ):
            protected.update(id(sub) for sub in _walk_own(node.body))
        if isinstance(node, (ast.With, ast.AsyncWith)) and (
            suppresses_attribute_error(node) or expects_attribute_error(node) or expects_call_error(node)
        ):
            protected.update(id(sub) for sub in _walk_own(node.body))
        match node:
            case ast.Attribute(value=ast.Name(id=name)) | ast.Subscript(value=ast.Name(id=name)):
                bases[(scope, name)] += 1
            case (
                ast.For(iter=ast.Name(id=name))
                | ast.AsyncFor(iter=ast.Name(id=name))
                | ast.comprehension(iter=ast.Name(id=name))
            ):
                bases[(scope, name)] += 1
        match node:
            case ast.Name(id=name, ctx=ast.Load()):
                loads[(scope, name)] += 1
            case ast.Name(id=name, ctx=ast.Store() | ast.Del()):
                stores[(scope, name)] += 1
            case ast.arg(arg=name):
                stores[(scope, name)] += 1
            case ast.ExceptHandler(name=name) if name is not None:
                stores[(scope, name)] += 1
            case ast.MatchAs(name=name) | ast.MatchStar(name=name) if name is not None:
                stores[(scope, name)] += 1
            case ast.MatchMapping(rest=name) if name is not None:
                stores[(scope, name)] += 1
            case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
                stores[(scope, name)] += 1
            case ast.alias(name=name, asname=asname):
                stores[(scope, asname or name.split(".", 1)[0])] += 1
            case ast.Global(names=names) | ast.Nonlocal(names=names):
                declared_elsewhere.update(names)
            case ast.Assign(targets=[ast.Name(id=name)], value=ast.Call() as call):
                bindings.setdefault((scope, name), []).append(call)
            case ast.AnnAssign(target=ast.Name(id=name), value=ast.Call() as call):
                bindings.setdefault((scope, name), []).append(call)
        child_scope = id(node) if isinstance(node, _SCOPE_NODES) else scope
        todo.extend((child, child_scope) for child in ast.iter_child_nodes(node))

    uses: dict[int, list[tuple[str, int]]] = {}

    def record(expr: ast.expr, kind: str, line: int, scope: int) -> None:
        call: ast.Call | None = expr if isinstance(expr, ast.Call) else None
        if isinstance(expr, ast.Name):
            key = (scope, expr.id)
            # Any other read may be a check: `if s:`, `isinstance(s, dict)`, `match s:`.
            if expr.id not in declared_elsewhere and stores[key] == 1 and loads[key] == bases[key]:
                assigned = bindings.get(key, [])
                if len(assigned) == 1:
                    call = assigned[0]
        if call is not None and (call.lineno, call.col_offset) <= (expr.lineno, expr.col_offset):
            uses.setdefault(id(call), []).append((kind, line))

    todo_nodes: list[ast.AST] = [tree]
    while todo_nodes:
        node = todo_nodes.pop()
        scope = scopes[id(node)]
        if id(node) in protected:
            todo_nodes.extend(ast.iter_child_nodes(node))
            continue
        match node:
            case ast.Attribute(value=value, attr=attr, lineno=line) if not hasattr(None, attr):
                record(value, "attribute", line, scope)
            case ast.Subscript(value=value, lineno=line):
                record(value, "subscript", line, scope)
            case ast.For(iter=iterable, lineno=line) | ast.AsyncFor(iter=iterable, lineno=line):
                record(iterable, "iteration", line, scope)
            case ast.comprehension(iter=iterable):
                record(iterable, "iteration", iterable.lineno, scope)
        todo_nodes.extend(ast.iter_child_nodes(node))
    return uses


def call_result(node: FunctionNode, trust_annotation: bool = True) -> str:
    """`Symbol.call_result` for an undecorated function, or one whose decorators keep its result."""
    returns: list[ast.Return] = []
    values: dict[str, list[ast.expr]] = {}  # `x = [1]` -> what the name is given
    bound: Counter[str] = Counter()  # how often a name is bound in any way
    generator = False
    todo: list[ast.AST] = [*node.body]
    while todo:
        sub = todo.pop()
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            bound.update(name for inner in ast.walk(sub) if isinstance(inner, ast.Nonlocal) for name in inner.names)
            continue
        generator = generator or isinstance(sub, (ast.Yield, ast.YieldFrom))
        if isinstance(sub, ast.Return):
            returns.append(sub)
        elif isinstance(sub, ast.Assign) and len(sub.targets) == 1 and isinstance(sub.targets[0], ast.Name):
            values.setdefault(sub.targets[0].id, []).append(sub.value)
        elif isinstance(sub, ast.Name) and not isinstance(sub.ctx, ast.Load):
            bound[sub.id] += 1
        elif isinstance(sub, ast.MatchAs) and sub.name:
            bound[sub.name] += 1
        elif isinstance(sub, (ast.Global, ast.Nonlocal)):
            bound.update(sub.names)
        todo += ast.iter_child_nodes(sub)
    if isinstance(node, ast.AsyncFunctionDef):
        return "async generator" if generator else "coroutine"
    if generator:
        return "value"
    if trust_annotation and node.returns is not None:
        declared = node.returns.value if isinstance(node.returns, ast.Subscript) else node.returns
        name = str(declared.value) if isinstance(declared, ast.Constant) else dotted(declared)
        return "value" if name in _PLAIN_TYPES else ""
    if stub_kind(node) or isinstance(node.body[-1], ast.Raise):
        return ""  # a placeholder, or a method that subclasses write
    bound.update(a.arg for a in ast.walk(node.args) if isinstance(a, ast.arg))
    plain_names = {n for n, given in values.items() if bound[n] == len(given) and all(map(_never_awaitable, given))}
    return "value" if all(_never_awaitable(r.value, plain_names) for r in returns) else ""


def returns_plain_value(node: FunctionNode) -> bool:
    """Whether every `return` of a plain function gives a literal or nothing, whatever its annotation says."""
    if isinstance(node, ast.AsyncFunctionDef) or node.decorator_list or is_generator(node):
        return False
    return call_result(node, trust_annotation=False) == "value"


def _strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


_STUB_TEXT_RE = re.compile(
    r"\bnot (?:yet )?implemented\b|\bto be implemented\b|\bimplement (?:this|me|later|here)\b", re.IGNORECASE
)
# "todo.txt", "My TODO list" and a status "TODO" are normal values, "TODO: call the gateway" is not.
_STUB_TAG_RE = re.compile(r"^\W*(?:TODO|FIXME)\s*[:(-]\s*\w")
_BARE_TAG_RE = re.compile(r"^\W*(?:TODO|FIXME)\W*$")
_HTTP_501_RE = re.compile(r"\b501\b")


def _str_literal(node: ast.expr | None) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _is_stub_text(text: str, bare_tag: bool = True) -> bool:
    if _STUB_TAG_RE.search(text) or bare_tag and _BARE_TAG_RE.search(text):
        return True
    # "501 Not Implemented" in any phrasing is an intentional HTTP status, not a stub.
    return bool(_STUB_TEXT_RE.search(text)) and not _HTTP_501_RE.search(text)


def _print_stub_text(call: ast.Call) -> str:
    if dotted(call.func) not in ("print", "builtins.print") or not call.args:
        return ""
    if any(isinstance(n, ast.Call) for kw in call.keywords for n in ast.walk(kw.value)):
        return ""
    parts: list[str] = []
    for arg in call.args:
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            return ""
        parts.append(arg.value)
    return " ".join(parts)


def stub_kind(node: FunctionNode) -> str:
    """Non-empty when the function body is a placeholder."""
    body = _strip_docstring(node.body)
    if not body:
        return "docstring"
    if len(body) != 1:
        return ""
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return "pass"
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
        return "ellipsis"
    if isinstance(stmt, ast.Raise) and stmt.exc is not None:
        exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
        name = dotted(exc)
        if name in ("NotImplementedError", "builtins.NotImplementedError"):
            return "not-implemented"
        # `raise NotImplemented` is the same placeholder with a mistake in it (it raises a TypeError)
        if name in ("NotImplemented", "builtins.NotImplemented"):
            return "not-implemented-constant"
    if isinstance(stmt, ast.Return) and _is_stub_text(_str_literal(stmt.value), bare_tag=False):
        return "return-stub"
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) and _is_stub_text(_print_stub_text(stmt.value)):
        return "print-stub"
    if (
        isinstance(stmt, ast.Assert)
        and isinstance(stmt.test, ast.Constant)
        and not stmt.test.value
        and _is_stub_text(_str_literal(stmt.msg))
    ):
        return "assert-stub"
    return ""


def constant_return(node: FunctionNode) -> str:
    """The source of the first statement when it returns a constant, e.g. "return True", else "".

    A filled list or dict does not count: it is often real data.
    """
    body = _strip_docstring(node.body)
    if not body or not isinstance(body[0], ast.Return):
        return ""
    value = body[0].value
    number = value.operand if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub) else value
    empty = (
        isinstance(value, (ast.List, ast.Tuple)) and not value.elts or isinstance(value, ast.Dict) and not value.keys
    )
    if value is None or isinstance(number, ast.Constant) or empty:
        return excerpt(ast.unparse(body[0]))
    return ""


_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _walk_own(nodes: list[ast.stmt]):
    """Walk statements without descending into nested functions, classes or lambdas.

    A scope that appears in the list itself is yielded and not walked: its body belongs to the
    nested scope, which is walked on its own.
    """
    stack: list[ast.AST] = list(reversed(nodes))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, _SCOPE_NODES):
            continue
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _SCOPE_NODES):
                continue
            stack.append(child)


def is_generator(node: FunctionNode) -> bool:
    nested = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)  # a `yield` in there is not from this function
    own = [stmt for stmt in node.body if not isinstance(stmt, nested)]
    return any(isinstance(sub, (ast.Yield, ast.YieldFrom)) for sub in _walk_own(own))


def _unreachable_assertions(body: list[ast.stmt]) -> set[int]:
    """Nodes whose assertions never count: after a top-level return or inside a swallowed try/with."""
    ignored: set[int] = set()
    for i, stmt in enumerate(body):
        if isinstance(stmt, ast.Return):
            for later in body[i + 1 :]:
                ignored.update(id(n) for n in ast.walk(later))
            break
    for sub in _walk_own(body):
        swallowed = (isinstance(sub, ast.Try) and _catches_assertion_error(sub)) or (
            isinstance(sub, (ast.With, ast.AsyncWith)) and _suppresses_assertion_error(sub)
        )
        if not swallowed:
            continue
        for stmt in sub.body:
            ignored.update(id(n) for n in ast.walk(stmt))
    return ignored


# A truth check around a call that compares by itself is not weaker than `==`.
_NEUTRAL_CALLS = {"isclose", "allclose", "isinstance", "all", "any", "array_equal", "array_equiv", "equals", "cmp"}


def _is_trivial_compare_side(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return node.value is None or isinstance(node.value, bool) or node.value == 0 or node.value == ""
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return not node.elts
    if isinstance(node, ast.Dict):
        return not node.keys
    if isinstance(node, ast.Call):
        last = dotted(node.func).rsplit(".", 1)[-1]
        if last in ("type", "set", "frozenset", "list", "dict", "tuple"):
            return not node.args or last == "type"
    return False


def _is_neutral_call(node: ast.expr) -> bool:
    if not isinstance(node, ast.Call):
        return False
    name = node.func.attr if isinstance(node.func, ast.Attribute) else dotted(node.func)
    return name in _NEUTRAL_CALLS


def _assertion_strength(test: ast.expr) -> str:
    """ "exact" for `==` pinning a value, "weak" for `is not None` / a truth
    check / `in`, else "". Cleanups (== True, == [], type(x) == ...) are
    neither exact nor weak, and neither are isclose/isinstance/all/any."""
    if isinstance(test, ast.BoolOp):
        kinds = {_assertion_strength(v) for v in test.values}
        return "exact" if "exact" in kinds else "weak" if kinds == {"weak"} else ""
    if isinstance(test, ast.Compare):
        sides = [test.left, *test.comparators]
        if any(isinstance(op, ast.Eq) for op in test.ops):
            return "" if any(_is_trivial_compare_side(s) for s in sides) else "exact"
        weak_ops = (ast.IsNot, ast.In)
        if any(isinstance(op, weak_ops) for op in test.ops):
            return "weak"
        return ""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _assertion_strength(test.operand) if isinstance(test.operand, ast.Compare) else "weak"
    if _is_neutral_call(test):
        return ""
    return "weak"


def test_facts(
    node: FunctionNode, helper_assertions: Mapping[int, tuple[int, int, int]] | None = None
) -> tuple[int, list[str], int, int]:
    """(meaningful assertions, skip / xfail markers, exact assertions, weak assertions).

    A skip in the body that only runs inside an `if` is marked as `if: pytest.skip`.
    Optional helper facts replace the name-based assertion heuristic at a known call
    site. Only WC403's one-hop comparison supplies these facts; parsing is unchanged.
    """
    skips = []
    for deco in node.decorator_list:
        name = dotted(deco.func if isinstance(deco, ast.Call) else deco)
        if name.rsplit(".", 1)[-1] in SKIP_NAMES:
            skips.append(name)
    in_if = {
        id(sub)
        for branch in _walk_own(node.body)
        if isinstance(branch, ast.If) and not isinstance(branch.test, ast.Constant)  # `if True:` is no condition
        for sub in _walk_own(branch.body + branch.orelse)
    }
    ignored = _unreachable_assertions(node.body)
    asserts = exact = weak = 0
    for sub in _walk_own(node.body):
        if id(sub) in ignored:
            continue
        prefix = SKIP_IN_IF if id(sub) in in_if else ""
        if isinstance(sub, ast.Assert):
            test = sub.test
            if isinstance(test, ast.Constant) and bool(test.value):
                continue  # `assert True` proves nothing
            asserts += 1
            kind = _assertion_strength(test)
            exact += kind == "exact"
            weak += kind == "weak"
        elif isinstance(sub, ast.Raise):
            exc = sub.exc.func if isinstance(sub.exc, ast.Call) else sub.exc
            name = dotted(exc)
            if name in ("unittest.SkipTest", "SkipTest"):
                skips.append(prefix + name)
        elif isinstance(sub, ast.Call):
            if helper_assertions is not None and id(sub) in helper_assertions:
                count, strong, weak_count = helper_assertions[id(sub)]
                asserts += count
                exact += strong
                weak += weak_count
                continue
            name = dotted(sub.func)
            last = name.rsplit(".", 1)[-1]
            if last in ("skip", "skipTest", "xfail"):
                skips.append(prefix + (name or last))
            elif last.startswith("assert") or last in ("raises", "warns", "fail", "expect"):
                asserts += 1
                if last in ("assertEqual", "assertDictEqual", "assertListEqual", "assertTupleEqual"):
                    exact += not any(_is_trivial_compare_side(a) for a in sub.args[:2])
                elif last in ("assertTrue", "assertIn", "assertIsNotNone"):
                    weak += not (sub.args and _is_neutral_call(sub.args[0]))
        elif isinstance(sub, ast.withitem):
            pass
    return asserts, skips, exact, weak


def parametrize_missing_names(node: FunctionNode, decorators: list[ast.expr]) -> list[str]:
    """Literal parametrized names missing from a test's declared arguments."""
    names = set()
    for deco in decorators:
        if not isinstance(deco, ast.Call) or dotted(deco.func) != "pytest.mark.parametrize":
            return []  # unknown decorators may change the signature
        if any(isinstance(arg, ast.Starred) for arg in deco.args):
            return []
        if any(kw.arg is None for kw in deco.keywords):
            return []
        keywords = {kw.arg: kw.value for kw in deco.keywords}
        indirect = keywords.get("indirect", deco.args[2] if len(deco.args) > 2 else None)
        if indirect is not None and not (isinstance(indirect, ast.Constant) and indirect.value is False):
            return []  # indirect fixture resolution is not known here
        argnames = deco.args[0] if deco.args else keywords.get("argnames")
        values = deco.args[1] if len(deco.args) > 1 else keywords.get("argvalues")
        if not isinstance(values, (ast.List, ast.Tuple)) or any(isinstance(v, ast.Starred) for v in values.elts):
            return []
        if isinstance(argnames, ast.Constant) and isinstance(argnames.value, str):
            current = [name.strip() for name in argnames.value.split(",") if name.strip()]
        elif isinstance(argnames, (ast.List, ast.Tuple)) and all(
            isinstance(item, ast.Constant) and isinstance(item.value, str) for item in argnames.elts
        ):
            current = [item.value for item in argnames.elts]
        else:
            return []
        if not current or any(not name.isidentifier() for name in current):
            return []
        names.update(current)
    args = node.args
    declared = {arg.arg for arg in args.posonlyargs + args.args + args.kwonlyargs}
    return sorted(names - declared)


def param_cases(decorators: list[ast.expr]) -> int:
    """Different cases that `parametrize` decorators write out; 0 without any, or when one list is not literal."""
    counts = []
    for deco in decorators:
        if not isinstance(deco, ast.Call) or not dotted(deco.func).endswith("mark.parametrize"):
            continue
        values = deco.args[1] if len(deco.args) > 1 else None
        for kw in deco.keywords:
            if kw.arg == "argvalues":
                values = kw.value
        if not isinstance(values, (ast.List, ast.Tuple)) or any(isinstance(v, ast.Starred) for v in values.elts):
            return 0
        cases = set()
        for case in values.elts:
            if isinstance(case, ast.Call) and dotted(case.func) in ("pytest.param", "param"):
                marks = [n for kw in case.keywords if kw.arg == "marks" for n in ast.walk(kw.value)]
                if any(dotted(n).rsplit(".", 1)[-1] in SKIP_NAMES for n in marks):
                    continue
                case = case.args[0] if len(case.args) == 1 else ast.Tuple(case.args, ast.Load())
            cases.add(ast.dump(case))
        counts.append(len(cases))
    return math.prod(counts) if counts else 0


_CHECK_NAME = re.compile(r"assert|check|snapshot", re.IGNORECASE)


def unchecked_test(node: FunctionNode) -> str:
    """How a test without counted assertions checks nothing: "bare-compare", "no-assert", or "" when it may check.

    Wider than `test_facts`, which compares two versions of a test: a helper named `check_total`, a snapshot
    fixture, a raised exception and an assertion in a nested function are all enough to stay silent.
    """
    args = node.args
    if any(_CHECK_NAME.search(a.arg) for a in args.posonlyargs + args.args + args.kwonlyargs):
        return ""
    ignored = _unreachable_assertions(node.body)
    for sub in (n for stmt in node.body for n in ast.walk(stmt)):
        if id(sub) in ignored:
            continue
        if isinstance(sub, ast.Raise):
            return ""
        if isinstance(sub, ast.Assert) and not (isinstance(sub.test, ast.Constant) and sub.test.value):
            return ""
        if isinstance(sub, ast.Call):
            # Not `dotted`, which has no name for `mocks[0].assert_called()`.
            func = sub.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if _CHECK_NAME.search(name) or name in ("raises", "warns", "fail", "expect"):
                return ""
    if any(isinstance(sub, ast.Expr) and isinstance(sub.value, ast.Compare) for sub in _walk_own(node.body)):
        return "bare-compare"
    return "no-assert"


_CONTEXT_ASSERT_METHODS = {
    "assertRaises",
    "assertRaisesRegex",
    "assertWarns",
    "assertWarnsRegex",
    "assertLogs",
    "assertNoLogs",
}


def _monkeypatch_target(call: ast.Call) -> str:
    """Dotted string target of `monkeypatch.setattr("pkg.mod.func", value)`, or "" if dynamic/ambiguous."""
    if dotted(call.func) != "monkeypatch.setattr":
        return ""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return ""
    kw = {k.arg: k.value for k in call.keywords if k.arg is not None}
    if "name" in kw:
        return ""
    if "target" not in kw and ((len(call.args) == 2 and "value" not in kw) or (len(call.args) == 1 and "value" in kw)):
        target_node = call.args[0]
    elif not call.args and "target" in kw and "value" in kw:
        target_node = kw["target"]
    else:
        return ""
    if not (isinstance(target_node, ast.Constant) and isinstance(target_node.value, str)):
        return ""
    target = target_node.value
    parts = target.split(".")
    if len(parts) < 2 or not all(p.isidentifier() for p in parts):
        return ""
    return target


def _module_import_aliases(imports: list[ImportRef]) -> dict[str, str]:
    """Unique top-level non-star import bindings -> dotted target names."""
    seen: dict[str, set[str]] = {}
    for imp in imports:
        if imp.is_star or imp.in_function:
            continue
        if imp.name is None:
            seen.setdefault(imp.alias, set()).add(imp.module)
        elif imp.module:
            seen.setdefault(imp.alias, set()).add(f"{imp.module}.{imp.name}")
    return {alias: next(iter(targets)) for alias, targets in seen.items() if len(targets) == 1}


def _resolve_call_target(func: ast.expr, aliases: dict[str, str], shadowed: set[str]) -> str:
    """Resolve an attribute call callee using module aliases, or "" if bare/dynamic/shadowed.

    Bare calls (`save(1)` after `from app.store import save`) return "" because
    `monkeypatch.setattr("app.store.save", ...)` does not rebind a local name imported by value.
    """
    if not isinstance(func, ast.Attribute):
        return ""
    name = dotted(func)
    if not name:
        return ""
    parts = name.split(".")
    if parts[0] in shadowed:
        return ""
    for i in range(len(parts) - 1, 0, -1):
        prefix = ".".join(parts[:i])
        if prefix in aliases:
            return f"{aliases[prefix]}.{'.'.join(parts[i:])}"
    return name


def _unwrap_assert_subjects(node: ast.expr) -> list[ast.expr]:
    """Direct subject expressions of an assertion, without descending into call arguments."""
    if isinstance(node, ast.Await):
        return _unwrap_assert_subjects(node.value)
    if isinstance(node, ast.NamedExpr):
        return _unwrap_assert_subjects(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _unwrap_assert_subjects(node.operand)
    if isinstance(node, ast.BoolOp):
        out: list[ast.expr] = []
        for value in node.values:
            out.extend(_unwrap_assert_subjects(value))
        return out
    if isinstance(node, ast.Compare):
        out = _unwrap_assert_subjects(node.left)
        for comp in node.comparators:
            out.extend(_unwrap_assert_subjects(comp))
        return out
    return [node]


def _assigned_targets(stmts: list[ast.stmt]) -> set[str]:
    """Simple names written, deleted, bound or imported directly in `stmts`."""
    names: set[str] = set()
    for n in _walk_own(stmts):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            names.add(n.id)
        elif (
            isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            or isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar))
            and n.name
        ):
            names.add(n.name)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            names.add(n.rest)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for alias in n.names:
                if alias.name != "*":
                    names.add((alias.asname or alias.name).split(".")[0])
    return names


def _is_raises_context(node: ast.With | ast.AsyncWith) -> bool:
    for item in node.items:
        ctx = item.context_expr
        if isinstance(ctx, ast.Call):
            last = dotted(ctx.func).rsplit(".", 1)[-1]
            if last == "raises" or last.startswith("assertRaises"):
                return True
    return False


def _is_monkeypatch_context(node: ast.With | ast.AsyncWith) -> bool:
    return any(
        isinstance(item.context_expr, ast.Call) and dotted(item.context_expr.func) == "monkeypatch.context"
        for item in node.items
    )


def _check_subjects(
    subjects: list[ast.expr],
    patched: set[str],
    tainted: dict[str, set[str]],
    aliases: dict[str, str],
    shadowed: set[str],
    hits: set[str],
) -> None:
    if not patched:
        return
    for subj in subjects:
        if isinstance(subj, ast.Call):
            target = _resolve_call_target(subj.func, aliases, shadowed)
            if target in patched:
                hits.add(target)
        elif isinstance(subj, ast.Name) and subj.id in tainted:
            hits.update(tainted[subj.id] & patched)


def _invalidate_names(
    names: set[str], tainted: dict[str, set[str]], aliases: dict[str, str], shadowed: set[str]
) -> None:
    for name in names:
        tainted.pop(name, None)
        aliases.pop(name, None)
        shadowed.add(name)


def patched_self_calls(
    node: FunctionNode, module_imports: list[ImportRef] | None = None, module_shadowed: set[str] | None = None
) -> list[str]:
    """Dotted targets that a test monkeypatches with `monkeypatch.setattr` and asserts directly on.

    Tracks statements sequentially without descending into nested functions, classes or lambdas.
    Patches inside branches or `with monkeypatch.context()` stay scoped to that block, and
    `monkeypatch.undo()` clears active patches. Ordinary dependency mocks stay silent because
    only exact direct assertion subjects are checked.
    """
    base_aliases = _module_import_aliases(module_imports or [])
    base_shadowed = set(module_shadowed or ()) | {
        arg.arg
        for arg in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
            node.args.vararg,
            node.args.kwarg,
        )
        if arg is not None
    }
    for name in base_shadowed:
        base_aliases.pop(name, None)
    ignored = _unreachable_assertions(node.body)
    hits: set[str] = set()

    def bind_import(
        stmt: ast.Import | ast.ImportFrom, aliases: dict[str, str], shadowed: set[str], tainted: dict[str, set[str]]
    ) -> None:
        if isinstance(stmt, ast.ImportFrom):
            if stmt.level > 0 or not stmt.module:
                for alias in stmt.names:
                    if alias.name == "*":
                        aliases.clear()
                    else:
                        _invalidate_names({(alias.asname or alias.name).split(".")[0]}, tainted, aliases, shadowed)
                return
            for alias in stmt.names:
                if alias.name == "*":
                    aliases.clear()
                    continue
                local = alias.asname or alias.name
                aliases[local] = f"{stmt.module}.{alias.name}"
                shadowed.discard(local)
                tainted.pop(local, None)
        else:
            for alias in stmt.names:
                local = alias.asname or alias.name
                aliases[local] = alias.name
                shadowed.discard(local.split(".")[0])
                tainted.pop(local.split(".")[0], None)

    def walk_block(
        stmts: list[ast.stmt],
        patched: set[str],
        tainted: dict[str, set[str]],
        aliases: dict[str, str],
        shadowed: set[str],
        in_raises: bool = False,
    ) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Assert):
                if id(stmt) not in ignored:
                    _check_subjects(_unwrap_assert_subjects(stmt.test), patched, tainted, aliases, shadowed, hits)
            elif isinstance(stmt, ast.Expr):
                val = stmt.value
                if isinstance(val, ast.Call):
                    func_name = dotted(val.func)
                    if func_name == "monkeypatch.undo":
                        patched.clear()
                        tainted.clear()
                    elif not in_raises and (target := _monkeypatch_target(val)):
                        patched.add(target)
                    elif id(val) not in ignored:
                        last = func_name.rsplit(".", 1)[-1]
                        if last.startswith("assert") and last not in _CONTEXT_ASSERT_METHODS:
                            args = list(val.args) + [kw.value for kw in val.keywords if kw.arg != "msg"]
                            subjects: list[ast.expr] = []
                            for arg in args:
                                subjects.extend(_unwrap_assert_subjects(arg))
                            _check_subjects(subjects, patched, tainted, aliases, shadowed, hits)
                        elif in_raises:
                            _check_subjects(_unwrap_assert_subjects(val), patched, tainted, aliases, shadowed, hits)
                elif in_raises and isinstance(val, ast.Await) and id(val) not in ignored:
                    _check_subjects(_unwrap_assert_subjects(val), patched, tainted, aliases, shadowed, hits)
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                if isinstance(stmt, ast.Assign):
                    targets, value = stmt.targets, stmt.value
                else:
                    targets, value = [stmt.target], stmt.value
                if value is not None:
                    rhs = value.value if isinstance(value, ast.Await) else value
                    if in_raises and isinstance(rhs, ast.Call) and id(value) not in ignored:
                        _check_subjects(_unwrap_assert_subjects(rhs), patched, tainted, aliases, shadowed, hits)
                    if len(targets) == 1 and isinstance(targets[0], ast.Name):
                        lhs = targets[0].id
                        new_taint: set[str] | None = None
                        if isinstance(rhs, ast.Call):
                            target = _resolve_call_target(rhs.func, aliases, shadowed)
                            if target in patched:
                                new_taint = {target}
                        _invalidate_names({lhs}, tainted, aliases, shadowed)
                        if new_taint:
                            tainted[lhs] = new_taint
                    else:
                        written = {
                            n.id
                            for t in targets
                            for n in ast.walk(t)
                            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                        }
                        _invalidate_names(written, tainted, aliases, shadowed)
            elif isinstance(stmt, ast.AugAssign):
                if isinstance(stmt.target, ast.Name):
                    _invalidate_names({stmt.target.id}, tainted, aliases, shadowed)
            elif isinstance(stmt, ast.Delete):
                written = {
                    n.id
                    for t in stmt.targets
                    for n in ast.walk(t)
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Del)
                }
                _invalidate_names(written, tainted, aliases, shadowed)
            elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                bind_import(stmt, aliases, shadowed, tainted)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                _invalidate_names({stmt.name}, tainted, aliases, shadowed)
            elif isinstance(stmt, ast.If):
                walk_block(stmt.body, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                walk_block(stmt.orelse, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                _invalidate_names(_assigned_targets(stmt.body + stmt.orelse), tainted, aliases, shadowed)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                bound = {
                    n.id for n in ast.walk(stmt.target) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                }
                body_tainted = dict(tainted)
                body_aliases = dict(aliases)
                body_shadowed = set(shadowed)
                _invalidate_names(bound, body_tainted, body_aliases, body_shadowed)
                walk_block(stmt.body, set(patched), body_tainted, body_aliases, body_shadowed, in_raises)
                walk_block(stmt.orelse, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                _invalidate_names(bound | _assigned_targets(stmt.body + stmt.orelse), tainted, aliases, shadowed)
            elif isinstance(stmt, ast.While):
                walk_block(stmt.body, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                walk_block(stmt.orelse, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                _invalidate_names(_assigned_targets(stmt.body + stmt.orelse), tainted, aliases, shadowed)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                bound = {
                    n.id
                    for item in stmt.items
                    if item.optional_vars is not None
                    for n in ast.walk(item.optional_vars)
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                }
                child_raises = in_raises or _is_raises_context(stmt)
                if _is_monkeypatch_context(stmt) or child_raises != in_raises:
                    child_tainted = dict(tainted)
                    child_aliases = dict(aliases)
                    child_shadowed = set(shadowed)
                    _invalidate_names(bound, child_tainted, child_aliases, child_shadowed)
                    walk_block(stmt.body, set(patched), child_tainted, child_aliases, child_shadowed, child_raises)
                    _invalidate_names(bound | _assigned_targets(stmt.body), tainted, aliases, shadowed)
                else:
                    _invalidate_names(bound, tainted, aliases, shadowed)
                    walk_block(stmt.body, patched, tainted, aliases, shadowed, in_raises)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                all_stmts = list(stmt.body) + list(stmt.orelse) + list(stmt.finalbody)
                walk_block(stmt.body, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                for handler in stmt.handlers:
                    all_stmts.extend(handler.body)
                    h_tainted = dict(tainted)
                    h_aliases = dict(aliases)
                    h_shadowed = set(shadowed)
                    if handler.name:
                        _invalidate_names({handler.name}, h_tainted, h_aliases, h_shadowed)
                    walk_block(handler.body, set(patched), h_tainted, h_aliases, h_shadowed, in_raises)
                walk_block(stmt.orelse, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                walk_block(stmt.finalbody, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                _invalidate_names(_assigned_targets(all_stmts), tainted, aliases, shadowed)
            elif isinstance(stmt, ast.Match):
                all_case_stmts: list[ast.stmt] = []
                for case in stmt.cases:
                    all_case_stmts.extend(case.body)
                    pbound = {
                        n.name for n in ast.walk(case.pattern) if isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name
                    } | {n.rest for n in ast.walk(case.pattern) if isinstance(n, ast.MatchMapping) and n.rest}
                    c_tainted = dict(tainted)
                    c_aliases = dict(aliases)
                    c_shadowed = set(shadowed)
                    _invalidate_names(pbound, c_tainted, c_aliases, c_shadowed)
                    walk_block(case.body, set(patched), c_tainted, c_aliases, c_shadowed, in_raises)
                    _invalidate_names(pbound, tainted, aliases, shadowed)
                _invalidate_names(_assigned_targets(all_case_stmts), tainted, aliases, shadowed)

    walk_block(node.body, set(), {}, base_aliases, base_shadowed)
    return sorted(hits)


def property_value(node: FunctionNode) -> str:
    """A plain property getter that returns a known non-callable value, or an unknown empty string."""
    if not isinstance(node, ast.FunctionDef) or len(node.decorator_list) != 1:
        return ""
    if not isinstance(node.decorator_list[0], ast.Name) or node.decorator_list[0].id != "property":
        return ""
    if node.returns is not None:
        ann = annotation_type(node.returns)
        # Unknown annotations (including Callable, aliases, Any and object) are not proof.
        return ann if ann in {"int", "float", "bool", "str", "bytes", "complex", "list", "tuple", "dict", "set"} else ""
    body = node.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    # Only a single unconditional literal return; do not guess about arbitrary expressions.
    if len(body) == 1 and isinstance(body[0], ast.Return):
        value = body[0].value
        if value is None or isinstance(value, (ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.Set)):
            return "literal"
    return ""


def _returns_self(node: FunctionNode) -> bool:
    """Whether an undecorated sync method always returns its first parameter directly."""
    if isinstance(node, ast.AsyncFunctionDef) or node.decorator_list:
        return False
    pos = node.args.posonlyargs + node.args.args
    if not pos or not _always_leaves(node.body):
        return False
    me = pos[0].arg
    returns = []
    for sub in _walk_own(node.body):
        if isinstance(sub, ast.Return):
            returns.append(sub)
        elif (
            (isinstance(sub, ast.Name) and sub.id == me and not isinstance(sub.ctx, ast.Load))
            or (isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and sub.name == me)
            or (
                isinstance(sub, (ast.Import, ast.ImportFrom))
                and any((a.asname or a.name).split(".")[0] == me for a in sub.names)
            )
            or (isinstance(sub, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and sub.name == me)
            or (isinstance(sub, ast.MatchMapping) and sub.rest == me)
        ):
            return False
    return bool(returns) and all(isinstance(r.value, ast.Name) and r.value.id == me for r in returns)


def class_info(node: ast.ClassDef) -> ClassInfo:
    """Collect every member a class visibly defines, and whether that list can be trusted."""
    info = ClassInfo(
        name=node.name,
        line=node.lineno,
        bases=[dotted(b) or "?" for b in node.bases],
        decorators=[dotted(d.func if isinstance(d, ast.Call) else d) for d in node.decorator_list],
    )
    if any(k.arg == "metaclass" for k in node.keywords):
        info.dynamic = True
    if any(d not in HARMLESS_CLASS_DECORATORS for d in info.decorators):
        info.dynamic = True
    info.dataclass_like = any(d in DATACLASS_DECORATORS for d in info.decorators) or any(
        b in TUPLE_LIKE_BASES for b in info.bases
    )
    is_attrs = any(d in ATTRS_DECORATORS for d in info.decorators)
    class_kw_only = _decorator_kw_only(node)
    if is_attrs and class_kw_only is not False:
        info.kw_only_unknown = True  # whether attrs applies it to inherited fields too depends on the version
    after_kw_only_marker = False
    candidates: dict[str, set[str]] = {}  # attribute -> types of the values assigned to it
    declared: dict[str, set[str]] = {}  # attribute -> annotated types (class body or `self.x: T`)
    prop_returns: dict[str, set[str]] = {}  # property getter -> annotated return types

    for stmt in node.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            decos = {dotted(d.func if isinstance(d, ast.Call) else d) for d in stmt.decorator_list}
            if "staticmethod" in decos:
                kind = "static"
            elif "classmethod" in decos:
                kind = "class"
            elif (
                "property" in decos
                or "cached_property" in decos
                or "functools.cached_property" in decos
                or any(d.endswith((".setter", ".getter", ".deleter")) for d in decos)
            ):
                kind = "property"
            else:
                kind = "instance"
            if stmt.name in info.methods and info.method_kinds.get(stmt.name) == "property":
                kind = "property"
            info.methods[stmt.name] = param_spec(stmt.args)
            info.method_kinds[stmt.name] = kind
            if decos == {"property"}:
                info.read_only.add(stmt.name)
            elif not decos & {f"{stmt.name}.getter", f"{stmt.name}.deleter"}:
                info.read_only.discard(stmt.name)  # a setter, or a new definition of the name
            is_prop_getter = (
                not isinstance(stmt, ast.AsyncFunctionDef)
                and len(stmt.decorator_list) == 1
                and (
                    decos <= {"property", "cached_property", "functools.cached_property"}
                    or decos == {f"{stmt.name}.getter"}
                )
            )
            is_prop_accessor = len(stmt.decorator_list) == 1 and decos <= {
                f"{stmt.name}.setter",
                f"{stmt.name}.deleter",
            }
            if is_prop_getter:
                prop_returns.setdefault(stmt.name, set()).add(annotation_type(stmt.returns))
            elif not is_prop_accessor:
                # Any non-setter/deleter definition (async property, wrapped property, plain method) drops the type.
                prop_returns.pop(stmt.name, None)
            if stmt.name == "__enter__":
                info.enter_returns_self = _returns_self(stmt)
            _collect_self_stores(stmt, info, candidates, declared)
        elif isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                for n in ast.walk(t):
                    if isinstance(n, ast.Name):
                        info.class_attrs.add(n.id)
                        prop_returns.pop(n.id, None)
                        if n.id == "__enter__":
                            info.enter_returns_self = False
                        if n.id == "__slots__":
                            info.instance_attrs.update(_string_elts(stmt.value))
            # `x = attr.ib()` is a field even without an annotation
            if (
                is_attrs
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and isinstance(stmt.value, ast.Call)
                and dotted(stmt.value.func) in ATTRS_FIELD_CALLS
            ):
                _add_attrs_field(info, stmt.targets[0].id, stmt.value)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            name = stmt.target.id
            info.class_attrs.add(name)
            prop_returns.pop(name, None)
            if name == "__enter__":
                info.enter_returns_self = False
            ann = dotted(stmt.annotation.value) if isinstance(stmt.annotation, ast.Subscript) else ""
            if ann in ("ClassVar", "typing.ClassVar"):
                pass
            elif is_attrs:
                _add_attrs_field(info, name, stmt.value)
            elif dotted(stmt.annotation) in KW_ONLY_MARKERS:  # dataclass `_: KW_ONLY` is a marker, not a field
                after_kw_only_marker = True
            else:
                _add_field(info, name, stmt.value, True if after_kw_only_marker else class_kw_only)
            declared.setdefault(name, set()).add(annotation_type(stmt.annotation))
        elif isinstance(stmt, ast.ClassDef):
            info.class_attrs.add(stmt.name)
            prop_returns.pop(stmt.name, None)
            if stmt.name == "__enter__":
                info.enter_returns_self = False
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                bound_name = (alias.asname or alias.name).split(".")[0]
                info.class_attrs.add(bound_name)
                prop_returns.pop(bound_name, None)
                if bound_name == "__enter__":
                    info.enter_returns_self = False
        else:
            for n in ast.walk(stmt):
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                    info.class_attrs.add(n.id)
                    prop_returns.pop(n.id, None)
                    if n.id == "__enter__":
                        info.enter_returns_self = False
                elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    info.read_only.discard(n.name)  # under `if` or `try`, this may be the setter
                    prop_returns.pop(n.name, None)
                    if n.name == "__enter__":
                        info.enter_returns_self = False
                elif isinstance(n, ast.ClassDef):
                    prop_returns.pop(n.name, None)
                    if n.name == "__enter__":
                        info.enter_returns_self = False
    if "__getattr__" in info.methods or "__getattribute__" in info.methods:
        info.dynamic = True
    info.attr_types = attribute_types(declared, candidates)
    info.property_types = {
        name: next(iter(types)) for name, types in prop_returns.items() if len(types) == 1 and next(iter(types))
    }
    return info


def _flag(value: ast.expr | None, calls: set[str], flag: str, default: bool | None) -> bool | None:
    """The literal bool `flag=` of a `calls(...)` value, `default` when it is not given, None when it cannot be told."""
    if not (isinstance(value, ast.Call) and dotted(value.func) in calls):
        return default
    for k in value.keywords:
        if k.arg is None:  # `**opts` may carry the flag
            return None
        if k.arg == flag:
            ok = isinstance(k.value, ast.Constant) and isinstance(k.value.value, bool)
            return k.value.value if ok else None
    return default


def _in_init(value: ast.expr | None, calls: set[str]) -> bool | None:
    """Whether a field is an `__init__` parameter: False for `init=False`, None when it cannot be told."""
    return _flag(value, calls, "init", True)


def _decorator_kw_only(node: ast.ClassDef) -> bool | None:
    """`kw_only=` of a dataclass or attrs decorator."""
    for d in node.decorator_list:
        if isinstance(d, ast.Call) and dotted(d.func) in DATACLASS_DECORATORS:
            return _flag(d, DATACLASS_DECORATORS, "kw_only", False)
    return False


def _note_kw_only(info: ClassInfo, name: str, kw_only: bool | None) -> None:
    if kw_only is None:
        info.kw_only_unknown = True
    elif kw_only:
        info.kw_only.append(name)


def _add_field(info: ClassInfo, name: str, value: ast.expr | None, kw_only: bool | None) -> None:
    in_init = _in_init(value, DATACLASS_FIELD_CALLS)
    if in_init is False:
        return
    info.fields.append(name)
    if in_init is None:
        info.init_names[name] = ""
    _note_kw_only(info, name, _flag(value, DATACLASS_FIELD_CALLS, "kw_only", kw_only))  # the field's own wins


def _add_attrs_field(info: ClassInfo, name: str, value: ast.expr | None) -> None:
    """attrs names the `__init__` parameter after the field minus its leading underscores, unless `alias=` is given."""
    in_init = _in_init(value, ATTRS_FIELD_CALLS)
    if in_init is False:
        return
    info.fields.append(name)
    init_name = name.lstrip("_")
    if isinstance(value, ast.Call) and dotted(value.func) in ATTRS_FIELD_CALLS:
        for k in value.keywords:
            if k.arg is None:  # `**opts` may carry an alias
                init_name = ""
            elif k.arg == "alias":
                ok = isinstance(k.value, ast.Constant) and isinstance(k.value.value, str)
                init_name = k.value.value if ok else ""
    if in_init is None:
        init_name = ""
    if init_name != name:
        info.init_names[name] = init_name  # "" = unknown
    _note_kw_only(info, name, _flag(value, ATTRS_FIELD_CALLS, "kw_only", False))


def attribute_types(declared: dict[str, set[str]], assigned: dict[str, set[str]]) -> dict[str, str]:
    """Attribute -> class, when the declarations and assignments name one class.

    A declaration (`dep: Mailer`) types the attribute even when the value assigned to it
    is untyped (`self.dep = dep`); an assignment of another known class makes it unknown.
    """
    out: dict[str, str] = {}
    for attr in set(declared) | set(assigned):
        types = declared.get(attr) or assigned.get(attr, set())
        if len(types) != 1 or not (only := next(iter(types))):
            continue
        if attr in declared and assigned.get(attr, set()) - {"", only}:
            continue
        out[attr] = only
    return out


def _string_elts(value: ast.expr) -> set[str]:
    if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
        return {e.value for e in value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return {value.value}
    return set()


def _collect_self_stores(
    func: FunctionNode, info: ClassInfo, candidates: dict[str, set[str]], declared: dict[str, set[str]]
) -> None:
    params = func.args.posonlyargs + func.args.args
    if not params:
        return
    decos = {dotted(d) for d in func.decorator_list}
    if "staticmethod" in decos:
        return
    me = params[0].arg
    param_types = {a.arg: annotation_type(a.annotation) for a in params + func.args.kwonlyargs}
    for sub in ast.walk(func):
        if isinstance(sub, ast.Call):
            name = dotted(sub.func)
            if name in ("setattr", "vars", "object.__setattr__") and sub.args and dotted(sub.args[0]) == me:
                info.dynamic = True
        elif isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and sub.value.id == me:
            if sub.attr == "__dict__":
                info.dynamic = True
            if isinstance(sub.ctx, (ast.Store, ast.Del)):
                info.instance_attrs.add(sub.attr)
        if isinstance(sub, ast.Assign):
            for t in sub.targets:
                if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == me:
                    candidates.setdefault(t.attr, set()).add(value_type(sub.value, param_types))
        elif isinstance(sub, ast.AnnAssign):
            t = sub.target
            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == me:
                declared.setdefault(t.attr, set()).add(annotation_type(sub.annotation))


def local_types(
    func: FunctionNode | None,
    body: list[ast.stmt],
    self_type: str = "",
    containers: set[str] = frozenset(),
    rebound: set[str] = frozenset(),
) -> dict[str, str]:
    """Receiver types for names bound in one scope. "" marks a name whose type is unknown.

    A name gets a type only when every binding in the scope agrees: an annotation, an
    assignment from a class call, or a `for` loop over an annotated container. Anything
    else (other loops, tuple unpacking, other calls) makes it unknown, so the checks stay silent about it.
    """
    seen: dict[str, set[str]] = {}

    def bind(name: str, typ: str) -> None:
        seen.setdefault(name, set()).add(typ)

    param_types: dict[str, str] = {}
    item_types: dict[str, str] = {}  # name of an annotated container -> class of its items
    if func is not None:
        params = func.args.posonlyargs + func.args.args
        decos = {dotted(d) for d in func.decorator_list}
        for i, a in enumerate(params + func.args.kwonlyargs):
            if i == 0 and self_type and "staticmethod" not in decos and a in params:
                bind(a.arg, self_type)
            else:
                param_types[a.arg] = annotation_type(a.annotation)
                bind(a.arg, param_types[a.arg])
                item_types[a.arg] = item_type(a.annotation, containers)
        for extra in (func.args.vararg, func.args.kwarg):
            if extra is not None:
                bind(extra.arg, "")
    # A container keeps its item type only when nothing in the scope binds its name again.
    stores = Counter(n.id for n in _walk_own(body) if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load))
    stores.update(filter(None, map(_pattern_and_handler_names, _walk_own(body))))
    item_types = {name: typ for name, typ in item_types.items() if not stores[name]}
    for node in _walk_own(body):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and stores[node.target.id] == 1:
            item_types[node.target.id] = item_type(node.annotation, containers)
    # `global` / `nonlocal` lets another function put a different container under the name.
    item_types = {name: typ for name, typ in item_types.items() if typ and name not in rebound}
    loop_types = {
        id(node.target): item_types.get(node.iter.id, "")
        for node in _walk_own(body)
        if isinstance(node, ast.For) and isinstance(node.target, ast.Name) and isinstance(node.iter, ast.Name)
    }
    for node in _walk_own(body):
        if isinstance(node, ast.Assign):
            # A bare alias (`x = dep`) stays unknown: `dep` may be rebound before it.
            typ = "" if isinstance(node.value, ast.Name) else value_type(node.value, param_types)
            for t in node.targets:
                if isinstance(t, ast.Name):
                    bind(t.id, typ)
                else:
                    for n in ast.walk(t):
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                            bind(n.id, "")
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            bind(node.target.id, annotation_type(node.annotation))
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            for n in ast.walk(node.target):
                if isinstance(n, ast.Name):
                    bind(n.id, loop_types.get(id(n), ""))
        elif isinstance(node, ast.With):
            for item in node.items:
                if item.optional_vars is None:
                    continue
                if isinstance(item.optional_vars, ast.Name):
                    typ = value_type(item.context_expr, param_types)
                    bind(item.optional_vars.id, f"@enter:{typ}" if typ and not typ.startswith("@enter:") else "")
                else:
                    for n in ast.walk(item.optional_vars):
                        if isinstance(n, ast.Name):
                            bind(n.id, "")
        elif isinstance(node, ast.AsyncWith):
            for item in node.items:
                if item.optional_vars is not None:
                    for n in ast.walk(item.optional_vars):
                        if isinstance(n, ast.Name):
                            bind(n.id, "")
        elif isinstance(node, ast.NamedExpr):
            bind(node.target.id, constructor_type(node.value))
        elif isinstance(node, (ast.AugAssign,)) and isinstance(node.target, ast.Name):
            bind(node.target.id, "")
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bind(node.name, "")
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
            if node.name:
                bind(node.name, "")
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bind(node.rest, "")
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bind((alias.asname or alias.name).split(".")[0], "")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for n in node.names:
                bind(n, "")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bind(node.name, "")
    return {name: (next(iter(types)) if len(types) == 1 else "") for name, types in seen.items()}


_BUILTIN_TYPES = ("list", "dict", "str", "tuple", "set", "frozenset", "int", "float", "bool", "bytes")


def literal_type(value: ast.expr) -> str:
    """The builtin type of a literal, or "" when the value is not one."""
    if isinstance(value, ast.List | ast.ListComp):
        return "list"
    if isinstance(value, ast.Dict | ast.DictComp):
        return "dict"
    if isinstance(value, (ast.Set, ast.SetComp)):
        return "set"
    if isinstance(value, ast.Tuple):
        return "tuple"
    if isinstance(value, ast.JoinedStr):
        return "str"
    if isinstance(value, ast.Constant):
        v = value.value
        if isinstance(v, bool):
            return "bool"
        if isinstance(v, str):
            return "str"
        if isinstance(v, int):
            return "int"
        if isinstance(v, float):
            return "float"
        if isinstance(v, bytes):
            return "bytes"
    return ""


def builtin_receiver_types(
    func: FunctionNode | None,
    body: list[ast.stmt],
    self_type: str = "",
    shadowed: Container[str] = (),
    rebound: Container[str] = (),
) -> dict[str, str]:
    """Names of one scope whose value is a builtin of a known type.

    A name counts only when it is bound exactly once in the scope, by a literal or by a
    plain builtin annotation. Anything else (`x = other`, a second assignment, a loop
    target, a `match` capture, a `with` or an unpacking) makes the type unknown, so the
    checks stay silent.

    ``shadowed`` holds the names this module binds that hide a builtin, so an annotation of
    such a name is the project's own class. ``rebound`` holds the names a nested scope
    declares `global` or `nonlocal`: another scope can replace the value.
    """
    bindings: dict[str, list[str]] = {}

    def bind(name: str, typ: str) -> None:
        bindings.setdefault(name, []).append(typ)

    def annotate(node: ast.expr | None) -> str:
        typ = annotation_type(node)
        return "" if typ in shadowed else typ

    for name in rebound:
        bind(name, "")

    if func is not None:
        params = func.args.posonlyargs + func.args.args + func.args.kwonlyargs
        decos = {dotted(d) for d in func.decorator_list}
        for i, a in enumerate(func.args.posonlyargs + func.args.args + func.args.kwonlyargs):
            if (
                i == 0
                and self_type
                and "staticmethod" not in decos
                and a in params[: len(func.args.posonlyargs) + len(func.args.args)]
            ):
                continue  # `self` / `cls`
            bind(a.arg, annotate(a.annotation))
        for extra in (func.args.vararg, func.args.kwarg):
            if extra is not None:
                bind(extra.arg, "")
    for node in _walk_own(body):
        if isinstance(node, ast.Assign):
            typ = _value_type(node.value)
            for t in node.targets:
                if isinstance(t, ast.Name):
                    bind(t.id, typ)
                else:
                    for n in ast.walk(t):
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                            bind(n.id, "")
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            # The value wins over the annotation: `c: dict = Counter()` does not hold a plain dict.
            bind(node.target.id, _value_type(node.value) if node.value is not None else annotate(node.annotation))
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            for n in ast.walk(node.target):
                if isinstance(n, ast.Name):
                    bind(n.id, "")
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            for n in ast.walk(node.optional_vars):
                if isinstance(n, ast.Name):
                    bind(n.id, "")
        elif isinstance(node, ast.NamedExpr) or isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            bind(node.target.id, "")
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
            if node.name:  # a `match` capture: `case [x]`, `case {"k": x}`, `case [*rest]`
                bind(node.name, "")
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bind(node.rest, "")
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bind(node.name, "")
        elif isinstance(node, ast.Delete):
            for n in ast.walk(node):
                if isinstance(n, ast.Name):
                    bind(n.id, "")
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bind((alias.asname or alias.name).split(".")[0], "")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for n in node.names:
                bind(n, "")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bind(node.name, "")
    # An annotation can be narrower than the values the code accepts: `proxy_url: str` that the
    # body also tests with `isinstance(proxy_url, Pool)` is not a `str` for every call.
    checked: set[str] = set()
    for node in _walk_own(body):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("isinstance", "type")
            and node.args
            and isinstance(node.args[0], ast.Name)
        ):
            checked.add(node.args[0].id)
    return {
        name: types[0]
        for name, types in bindings.items()
        if len(types) == 1 and types[0] in _BUILTIN_TYPES and name not in checked
    }


def typed_attr_refs(
    func: FunctionNode | None,
    body: list[ast.stmt],
    self_type: str = "",
    shadowed: Container[str] = (),
    rebound: Container[str] = (),
) -> list[tuple[str, str, int, str]]:
    """(name, attr, line, builtin type) for `name.attr` where `name` holds a builtin of a known type.

    Every such access is kept, whether or not the type has that attribute. `dir()` answers for
    the interpreter that runs the check, so the comparison belongs there rather than in a parse
    a cache may have written under another Python.
    """
    types = builtin_receiver_types(func, body, self_type, shadowed, rebound)
    guarded = {receiver for receiver, _ in guarded_members(body)}
    risky = _probed_lines(body)  # the access may be probed on purpose
    out: list[tuple[str, str, int, str]] = []
    for node in _walk_own(body):
        if not isinstance(node, ast.Attribute) or not isinstance(node.ctx, ast.Load):
            continue
        if node.lineno in risky or node.attr.startswith("__"):
            continue
        if isinstance(node.value, ast.Name):
            name = node.value.id
            typ = types.get(name)
            if typ is None or name in guarded:
                continue
        else:
            typ = literal_type(node.value)  # `" a ".trim()`, `{}.has_key("a")`
            if not typ:
                continue
            name = ast.unparse(node.value)[:40]
        out.append((name, node.attr, node.lineno, typ))
    return out


def _probed_lines(body: list[ast.stmt]) -> set[int]:
    """Lines where a missing attribute is expected: inside a `try`, `raises` or `suppress`."""
    lines: set[int] = set()
    for node in _walk_own(body):
        expects = isinstance(node, ast.Try | ast.TryStar) or (
            isinstance(node, ast.With | ast.AsyncWith)
            and any(_expects_attribute_error(item.context_expr) for item in node.items)
        )
        if expects:
            lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    return lines


def _expects_attribute_error(expr: ast.expr) -> bool:
    """`pytest.raises(AttributeError)` or `suppress(AttributeError)`: the block expects the miss."""
    if not isinstance(expr, ast.Call):
        return False
    if dotted(expr.func).rsplit(".", 1)[-1] not in ("raises", "suppress"):
        return False
    return any(_names_attribute_error(arg) for arg in expr.args)


def _value_type(value: ast.expr) -> str:
    """The builtin type of an assigned value: a literal, or a call to a builtin constructor."""
    typ = literal_type(value)
    if typ:
        return typ
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in _BUILTIN_TYPES:
        return value.func.id
    return ""


def shadowed_builtin_names(tree: ast.AST) -> set[str]:
    """Names this module binds that hide a builtin, so an annotation of that name is the project's own."""
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            out.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                out.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            out.add(node.id)
    return out & set(_BUILTIN_TYPES)


def rebound_names(tree: ast.AST) -> set[str]:
    """Names a nested scope declares `global` or `nonlocal`: another scope can replace the value."""
    return {name for node in ast.walk(tree) if isinstance(node, ast.Global | ast.Nonlocal) for name in node.names}


def give_up_markers(text: str) -> list[str]:
    return [label for label, rx in _GIVE_UP_PATTERNS if rx.search(text)]


def give_up_matches(text: str) -> list[tuple[str, int]]:
    """(label, offset of the first match) for every give-up pattern found in `text`."""
    out = []
    for label, rx in _GIVE_UP_PATTERNS:
        m = rx.search(text)
        if m:
            out.append((label, m.start()))
    return out


def excerpt(text: str, limit: int = 80) -> str:
    """One line of source, whitespace-collapsed and trimmed to `limit` characters."""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 3].rstrip() + "..."


def guarded_members(nodes: list[ast.stmt]) -> set[tuple[str, str]]:
    """(receiver, attribute) pairs probed with `hasattr(x, "a")` or `getattr(x, "a", default)`.

    Code that probes for an attribute expects it may be missing, so accesses to it on
    the same receiver are unknown rather than wrong.
    """
    out: set[tuple[str, str]] = set()
    for nodes_root in nodes:
        for node in ast.walk(nodes_root):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id == "isinstance" and node.args and (recv := dotted(node.args[0])):
                out.add((recv, "__getitem__"))  # `isinstance(x, dict)` narrows what `x[k]` sees
                out.add((recv, "__iter__"))  # and what `for x in y` sees
                out.add((recv, "__len__"))  # and what `len(x)` sees
            if len(node.args) < 2:
                continue
            if node.func.id == "hasattr" or (node.func.id == "getattr" and len(node.args) >= 3):
                attr = node.args[1]
                if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
                    receiver = "super()" if is_super_call(node.args[0]) else dotted(node.args[0])
                    if receiver:
                        out.add((receiver, attr.value))
    return out


def _names_exception(node: ast.expr | None, names: set[str]) -> bool:
    elts = node.elts if isinstance(node, ast.Tuple) else [node]
    return any(dotted(e).rsplit(".", 1)[-1] in names for e in elts if e is not None)


def _names_attribute_error(node: ast.expr | None) -> bool:
    """Check if an exception type or tuple contains AttributeError.

    Matches the bare built-in ``AttributeError`` and the fully-qualified
    ``builtins.AttributeError``. A custom exception named ``AttributeError`` from
    another module is NOT treated as the built-in exception.
    """
    elts = node.elts if isinstance(node, ast.Tuple) else [node]
    return any(dotted(e) in ("AttributeError", "builtins.AttributeError") for e in elts if e is not None)


_ASSERTION_ERRORS = {"AssertionError", "Exception", "BaseException"}


def _catches_assertion_error(node: ast.Try) -> bool:
    """A `try` whose handlers swallow a failed assertion (bare `except`, AssertionError, Exception...)."""
    for h in node.handlers:
        if h.type is None or _names_exception(h.type, _ASSERTION_ERRORS):
            return not any(
                isinstance(n, ast.Raise) or (isinstance(n, ast.Call) and dotted(n.func).rsplit(".", 1)[-1] == "fail")
                for n in _walk_own(h.body)
            )
    return False


def _suppresses_assertion_error(node: ast.With | ast.AsyncWith) -> bool:
    """`with contextlib.suppress(AssertionError):` hides a failed assertion."""
    for item in node.items:
        call = item.context_expr
        if (
            isinstance(call, ast.Call)
            and dotted(call.func).rsplit(".", 1)[-1] == "suppress"
            and any(_names_exception(arg, _ASSERTION_ERRORS) for arg in call.args)
        ):
            return True
    return False


def catches_attribute_error(node: ast.Try) -> bool:
    """A `try` whose handlers catch AttributeError explicitly or with a bare `except:`."""
    return any(h.type is None or _names_attribute_error(h.type) for h in node.handlers)


_EXPECTS_RE = re.compile(r"suppress$|raises$|assertRaises")
_CALL_ERRORS = {"TypeError", "Exception", "BaseException"}
_FILE_ERRORS = {"FileNotFoundError", "OSError", "IOError"}
_FILE_ERROR_QUALIFIED = _FILE_ERRORS | {f"builtins.{name}" for name in _FILE_ERRORS}
_BROAD_FILE_ERRORS = _FILE_ERRORS | {"Exception", "BaseException"}
_BROAD_FILE_ERROR_QUALIFIED = _BROAD_FILE_ERRORS | {f"builtins.{name}" for name in _BROAD_FILE_ERRORS}
_PATH_QUALIFIED_CTORS = {
    "pathlib.Path",
    "pathlib.PosixPath",
    "pathlib.WindowsPath",
}
_UNITTEST_ASSERT_RAISES = {"assertRaises", "assertRaisesRegex", "assertRaisesRegexp"}
_OPEN_QUALIFIED_FUNCS = {"builtins.open", "io.open", "codecs.open"}
_OPEN_FUNCS = {"open"} | _OPEN_QUALIFIED_FUNCS
_EXISTS_FUNCS = {
    "os.path.exists",
    "os.path.isfile",
    "os.access",
}
_EXISTS_METHODS = {"exists", "is_file"}
_TERMINATING_CALLS = {
    "sys.exit",
    "os._exit",
    "exit",
    "quit",
    "builtins.exit",
    "builtins.quit",
    "pytest.skip",
    "pytest.fail",
    "pytest.exit",
}


def is_absolute_data_path(path: str) -> bool:
    return posixpath.isabs(path) or ntpath.isabs(path)


def normalise_data_path(raw: str) -> str:
    """Normalize a literal repo-relative file path without turning absolute paths into relative ones."""
    path = raw.replace("\\", "/")
    norm = posixpath.normpath(path)
    if path.startswith("/"):
        return "/" + norm.lstrip("/")
    return "" if norm == "." else norm


def _names_file_error(node: ast.expr | None, names: Container[str] = _FILE_ERROR_QUALIFIED) -> bool:
    """True only for known built-in exception names in `names` (not `my_mod.OSError`)."""
    elts = node.elts if isinstance(node, ast.Tuple) else [node]
    return any(dotted(e) in names for e in elts if e is not None)


def terminates_scope(stmt: ast.stmt) -> bool:
    """Explicit control-flow termination that cannot fall through to following statements."""
    if isinstance(stmt, (ast.Raise, ast.Return)):
        return True
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and dotted(stmt.value.func) in _TERMINATING_CALLS
    )


def _is_read_mode(mode_node: ast.expr | None) -> bool:
    if mode_node is None:
        return True
    if not (isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str)):
        return False
    mode = mode_node.value
    return bool(mode) and not any(c in mode for c in "wax") and ("r" in mode or "U" in mode)


def _is_write_mode(mode_node: ast.expr | None) -> bool:
    if not (isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str)):
        return False
    mode = mode_node.value
    return bool(mode) and any(c in mode for c in "wax") and "r" not in mode


def _is_repo_path_literal(node: ast.expr | None) -> ast.Constant | None:
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and len(node.value) <= 300
        and ("/" in node.value or "\\" in node.value)
        and "://" not in node.value
    ):
        return node
    return None


def _imported_dotted(callee: str, imports: list[ImportRef] | tuple[ImportRef, ...]) -> str:
    """Resolve `callee` using unique top-level non-star imports, or return `""` if unresolved."""
    if not callee or not imports:
        return ""
    aliases = _module_import_aliases(list(imports))
    parts = callee.split(".")
    for i in range(len(parts), 0, -1):
        prefix = ".".join(parts[:i])
        if prefix in aliases:
            target = aliases[prefix]
            rest = ".".join(parts[i:])
            return f"{target}.{rest}" if rest else target
    return ""


def _resolve_open_callee(
    callee: str,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None,
    shadowed: Container[str],
) -> str:
    """Return canonical open callee (`open`, `builtins.open`, `io.open`, `codecs.open`) or `""`."""
    if not callee:
        return ""
    head = callee.partition(".")[0]
    if head in shadowed:
        return ""
    if imports is None:
        return callee if callee in _OPEN_FUNCS else ""
    resolved = _imported_dotted(callee, imports)
    if resolved:
        return resolved if resolved in _OPEN_QUALIFIED_FUNCS else ""
    if callee == "open" and not any(not imp.in_function and not imp.is_star and imp.alias == "open" for imp in imports):
        return "open"
    return ""


def _resolve_exists_callee(
    callee: str,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None,
    shadowed: Container[str],
) -> str:
    """Return canonical existence check callee (`os.path.exists`, `os.path.isfile`, `os.access`) or `""`."""
    if not callee:
        return ""
    head = callee.partition(".")[0]
    if head in shadowed:
        return ""
    if imports is None:
        return callee if callee in _EXISTS_FUNCS else ""
    resolved = _imported_dotted(callee, imports)
    return resolved if resolved in _EXISTS_FUNCS else ""


def _path_ctor_literal(
    node: ast.expr,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None = None,
    shadowed: Container[str] = (),
) -> ast.Constant | None:
    """The string literal of `pathlib.Path("a/b")` (or an unshadowed import alias) with one literal arg."""
    if not isinstance(node, ast.Call) or len(node.args) != 1 or node.keywords:
        return None
    callee = dotted(node.func)
    if not callee:
        return None
    head = callee.partition(".")[0]
    if head in shadowed:
        return None
    if imports is None:
        if callee not in _PATH_QUALIFIED_CTORS:
            return None
    elif _imported_dotted(callee, imports) not in _PATH_QUALIFIED_CTORS:
        return None
    return _is_repo_path_literal(node.args[0])


def _open_or_path_literal(
    node: ast.Call,
    path_methods: tuple[str, str],
    mode_ok,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None = None,
    shadowed: Container[str] = (),
) -> ast.Constant | None:
    if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords):
        return None
    func = node.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Call):
        target = _path_ctor_literal(func.value, imports=imports, shadowed=shadowed)
        if target is not None:
            if func.attr in path_methods:
                return target
            if func.attr == "open":
                kw = {k.arg: k.value for k in node.keywords}
                mode_node = node.args[0] if node.args else kw.get("mode")
                return target if mode_ok(mode_node) else None
    callee = _resolve_open_callee(dotted(func), imports, shadowed)
    if callee:
        kw = {k.arg: k.value for k in node.keywords}
        file_node = node.args[0] if node.args else kw.get("filename" if callee == "codecs.open" else "file")
        target = _is_repo_path_literal(file_node)
        if target is None:
            return None
        mode_node = node.args[1] if len(node.args) >= 2 else kw.get("mode")
        return target if mode_ok(mode_node) else None
    return None


def read_path_literal(
    node: ast.Call,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None = None,
    shadowed: Container[str] = (),
) -> ast.Constant | None:
    """The literal path with a slash going straight into a read (`open`, `read_text`, `read_bytes`)."""
    return _open_or_path_literal(node, ("read_text", "read_bytes"), _is_read_mode, imports, shadowed)


def write_path_literal(
    node: ast.Call,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None = None,
    shadowed: Container[str] = (),
) -> ast.Constant | None:
    """The literal path with a slash created or written (`open(..., 'w'|'a'|'x')`, `write_text`, `write_bytes`)."""
    return _open_or_path_literal(node, ("write_text", "write_bytes"), _is_write_mode, imports, shadowed)


def is_chdir_call(
    node: ast.Call,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None = None,
    shadowed: Container[str] = (),
) -> bool:
    """True for `monkeypatch.chdir(...)` or `os.chdir(...)` (or an unshadowed import alias)."""
    callee = dotted(node.func)
    if not callee:
        return False
    if callee == "monkeypatch.chdir":
        return True
    head = callee.partition(".")[0]
    if head in shadowed:
        return False
    if imports is None:
        return callee == "os.chdir"
    return _imported_dotted(callee, imports) == "os.chdir"


def _existence_call_path(
    node: ast.expr,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None = None,
    shadowed: Container[str] = (),
) -> str:
    if not isinstance(node, ast.Call):
        return ""
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in _EXISTS_METHODS and isinstance(func.value, ast.Call):
        target = _path_ctor_literal(func.value, imports=imports, shadowed=shadowed)
        if target is not None:
            return normalise_data_path(target.value)
    if node.args and _resolve_exists_callee(dotted(func), imports, shadowed):
        target = _is_repo_path_literal(node.args[0])
        if target is not None:
            return normalise_data_path(target.value)
    return ""


def file_existence_guards(
    test: ast.expr,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None = None,
    shadowed: Container[str] = (),
) -> tuple[set[str], set[str]]:
    """(paths proven present when `test` is true, paths proven present when `test` is false)."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        pos, neg = file_existence_guards(test.operand, imports=imports, shadowed=shadowed)
        return neg, pos
    if isinstance(test, ast.BoolOp):
        pos: set[str] = set()
        neg: set[str] = set()
        for value in test.values:
            vp, vn = file_existence_guards(value, imports=imports, shadowed=shadowed)
            if isinstance(test.op, ast.And):
                pos |= vp
            else:
                neg |= vn
        return pos, neg
    path = _existence_call_path(test, imports=imports, shadowed=shadowed)
    return ({path}, set()) if path else (set(), set())


def catches_file_error(node: ast.Try) -> bool:
    """A `try` whose handlers catch FileNotFoundError, OSError, IOError, Exception, BaseException, or bare `except:`."""
    return any(h.type is None or _names_file_error(h.type, _BROAD_FILE_ERROR_QUALIFIED) for h in node.handlers)


def _is_contextlib_suppress(
    callee: str,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None,
    shadowed: Container[str],
) -> bool:
    if not callee or callee.partition(".")[0] in shadowed:
        return False
    if imports is None:
        return callee == "contextlib.suppress"
    return _imported_dotted(callee, imports) == "contextlib.suppress"


def item_suppresses_file_error(
    item: ast.withitem,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None = None,
    shadowed: Container[str] = (),
) -> bool:
    """True for `contextlib.suppress(FileNotFoundError | OSError | IOError)` (or unshadowed import alias)."""
    call = item.context_expr
    return (
        isinstance(call, ast.Call)
        and _is_contextlib_suppress(dotted(call.func), imports, shadowed)
        and any(_names_file_error(arg) for arg in call.args)
    )


def suppresses_file_error(
    node: ast.With | ast.AsyncWith,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None = None,
    shadowed: Container[str] = (),
) -> bool:
    """`with contextlib.suppress(FileNotFoundError):` and friends."""
    return any(item_suppresses_file_error(item, imports=imports, shadowed=shadowed) for item in node.items)


def expects_call_error(node: ast.With | ast.AsyncWith) -> bool:
    """`with pytest.raises(TypeError):` / `with self.assertRaises*(TypeError, ...):`.

    A test that asserts a call fails with TypeError makes a bad call on purpose.
    """
    return _expects_raise(node, _CALL_ERRORS)


def expects_attribute_error(node: ast.With | ast.AsyncWith) -> bool:
    """`with pytest.raises(AttributeError):` and friends: a test makes a bad assignment on purpose."""
    return _expects_raise(node, {"AttributeError", "Exception", "BaseException"})


def _is_file_error_raises_call(
    call: ast.Call,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None = None,
    shadowed: Container[str] = (),
) -> bool:
    callee = dotted(call.func)
    head = callee.partition(".")[0] if callee else ""
    if head and head not in shadowed:
        if imports is None:
            if callee == "pytest.raises":
                return True
        elif _imported_dotted(callee, imports) == "pytest.raises":
            return True
    if isinstance(call.func, ast.Attribute) and call.func.attr in _UNITTEST_ASSERT_RAISES:
        return isinstance(call.func.value, ast.Name) and call.func.value.id in ("self", "cls")
    return False


def expects_file_error(
    node: ast.With | ast.AsyncWith,
    imports: list[ImportRef] | tuple[ImportRef, ...] | None = None,
    shadowed: Container[str] = (),
) -> bool:
    """`with pytest.raises(FileNotFoundError):` / `with self.assertRaises*(OSError):`: the file may be missing."""
    for item in node.items:
        call = item.context_expr
        if (
            isinstance(call, ast.Call)
            and call.args
            and _is_file_error_raises_call(call, imports=imports, shadowed=shadowed)
            and _names_file_error(call.args[0])
        ):
            return True
    return False


def _expects_raise(node: ast.With | ast.AsyncWith, errors: set[str]) -> bool:
    for item in node.items:
        call = item.context_expr
        if not isinstance(call, ast.Call) or not call.args:
            continue
        name = dotted(call.func).rsplit(".", 1)[-1]
        if name != "raises" and not name.startswith("assertRaises"):
            continue
        first = call.args[0]
        elts = first.elts if isinstance(first, ast.Tuple) else [first]
        if any(dotted(e).rsplit(".", 1)[-1] in errors for e in elts):
            return True
    return False


def is_file_error_assert_raises(node: ast.Call) -> bool:
    """`self.assertRaises*(FileNotFoundError | OSError, fn, ...)` call form."""
    if (
        len(node.args) < 2
        or not isinstance(node.func, ast.Attribute)
        or node.func.attr not in _UNITTEST_ASSERT_RAISES
        or not (isinstance(node.func.value, ast.Name) and node.func.value.id in ("self", "cls"))
    ):
        return False
    return _names_file_error(node.args[0])


def patch_target(node: ast.Call, callee: str) -> PatchTarget | None:
    """The literal name a patch requires to exist. The caller checks imports and shadowing."""
    if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords):
        return None
    setattr_call = callee == "monkeypatch.setattr"
    object_call = callee.endswith(".object")
    if setattr_call:
        params = ("target", "name", "value", "raising")
    elif object_call:
        params = ("target", "attribute", "new", "spec", "create")
    else:
        params = ("target", "new", "spec", "create")
    given = dict(zip(params, node.args, strict=False))
    given.update((k.arg, k.value) for k in node.keywords if k.arg)
    if setattr_call:
        raising = given.get("raising")
        if raising is not None and not (isinstance(raising, ast.Constant) and raising.value):
            return None  # raising=False or unknown
    else:
        create = given.get("create")
        if create is not None and not (isinstance(create, ast.Constant) and not create.value):
            return None  # create=True or unknown
    target = given.get("target")
    if setattr_call and isinstance(target, ast.Constant) and isinstance(target.value, str):
        # `monkeypatch.setattr("app.store.svae", fake)`: the whole dotted name is one string,
        # like `mock.patch("app.store.svae")`. `raising=False` was handled above.
        dotted_target = _monkeypatch_target(node)
        return PatchTarget(dotted_target, target.lineno, is_setattr=True) if dotted_target else None
    if setattr_call or object_call:
        receiver = dotted(target)
        attr = given.get("name" if setattr_call else "attribute")
        if not receiver or not isinstance(attr, ast.Constant) or not isinstance(attr.value, str):
            return None
        return PatchTarget(attr.value, attr.lineno, receiver=receiver, is_setattr=setattr_call)
    if not isinstance(target, ast.Constant) or not isinstance(target.value, str):
        return None
    parts = target.value.split(".")
    if len(parts) > 1 and all(p.isidentifier() for p in parts):
        return PatchTarget(target.value, target.lineno)
    return None


def is_mocker_patch(callee: str) -> bool:
    """`mocker.patch`, from the fixtures of pytest-mock."""
    return re.fullmatch(r"(?:\w+\.)*(?:(?:class|module|package|session)_)?mocker\.patch", callee) is not None


def is_mock_patch(callee: str, imports: list[ImportRef]) -> bool:
    """`patch` of unittest.mock (or its backport `mock`), under the name that the imports give it."""
    for imp in imports:
        full = f"{imp.module}.{imp.name}" if imp.name else imp.module
        if callee == imp.alias or callee.startswith(f"{imp.alias}."):
            real = full + callee[len(imp.alias) :]
            if real in ("unittest.mock.patch", "mock.patch", "mock.mock.patch"):
                return True
    return False


_IMPORT_ERRORS = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}


def expects_import_error(node: ast.With | ast.AsyncWith) -> bool:
    """`with pytest.raises(ImportError):`, `assertRaises(...)` or `suppress(...)`: the import may fail on purpose."""
    for item in node.items:
        call = item.context_expr
        if not isinstance(call, ast.Call):
            continue
        if not dotted(call.func).rsplit(".", 1)[-1].startswith(("raises", "assertRaises", "suppress")):
            continue
        for arg in call.args:
            elts = arg.elts if isinstance(arg, ast.Tuple) else [arg]
            if any(dotted(e).rsplit(".", 1)[-1] in _IMPORT_ERRORS for e in elts):
                return True
    return False


def suppresses_attribute_error(node: ast.With | ast.AsyncWith) -> bool:
    """`with contextlib.suppress(AttributeError):` and friends."""
    for item in node.items:
        call = item.context_expr
        if (
            isinstance(call, ast.Call)
            and dotted(call.func).rsplit(".", 1)[-1] == "suppress"
            and any(_names_attribute_error(a) for a in call.args)
        ):
            return True
    return False


def expects_name_error(node: ast.Try | ast.With | ast.AsyncWith) -> bool:
    """Code that asks whether a name exists: `except NameError`, `suppress(NameError)`, `raises(NameError)`."""
    if not isinstance(node, (ast.With, ast.AsyncWith)):
        caught = [h.type for h in node.handlers]
    else:
        calls = [i.context_expr for i in node.items if isinstance(i.context_expr, ast.Call)]
        caught = [a for c in calls if _EXPECTS_RE.match(dotted(c.func).rsplit(".", 1)[-1]) for a in c.args]
    return any(
        t is None or any(dotted(e) == "NameError" for e in (t.elts if isinstance(t, ast.Tuple) else [t]))
        for t in caught
    )


def pytestmark_skips(body: list[ast.stmt]) -> list[str]:
    """Skip / xfail marks applied to every test in a module or class body via `pytestmark = ...`."""
    out: list[str] = []
    for stmt in body:
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
            continue
        marks = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
        for mark in marks:
            name = dotted(mark.func if isinstance(mark, ast.Call) else mark)
            if name.rsplit(".", 1)[-1] in SKIP_NAMES:
                out.append(f"pytestmark: {name}")
    return out


SWITCHED_OFF = "__test__ = False"
SKIPPING_SETUPS = ("setup_method", "setup_class", "setUp", "setUpClass")


def class_switch_offs(node: ast.ClassDef) -> list[str]:
    """Ways to skip every test of a class from its own body: `__test__ = False`, or a setup that always skips."""
    marks = []
    collected = True
    setups = SKIPPING_SETUPS if node.bases else SKIPPING_SETUPS[:2]  # `setUp` only runs in a `TestCase`
    for stmt in node.body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            if stmt.value is not None and any(isinstance(t, ast.Name) and t.id == "__test__" for t in targets):
                collected = not (isinstance(stmt.value, ast.Constant) and stmt.value.value is False)
        elif (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and stmt.name in setups
            and (skip := _always_skips(stmt.body))
        ):
            marks.append(f"{stmt.name}: {skip}")
    return marks if collected else [SWITCHED_OFF, *marks]


def _always_skips(body: list[ast.stmt]) -> str:
    """The skip that a function reaches on every run, or "". Only its own top level, where no condition decides."""
    for stmt in body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            name = dotted(stmt.value.func)
            if name in ("pytest.skip", "self.skipTest", "cls.skipTest"):
                return name
        elif isinstance(stmt, ast.Raise):
            name = dotted(stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc)
            return name if name in ("unittest.SkipTest", "SkipTest", "pytest.skip.Exception") else ""
        elif not isinstance(stmt, (ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Import, ast.ImportFrom)):
            return ""  # an `if`, a loop, `with`, `try` or `return` may leave before the skip
    return ""


def _module_skip_callee(stmt: ast.stmt) -> str:
    """A direct module-level call with an explicit, unambiguous allow_module_level=True."""
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
        return ""
    call = stmt.value
    names = [kw.arg for kw in call.keywords]
    if (
        set(names) - {"reason", "allow_module_level"}
        or len(names) != len(set(names))
        or len(call.args) + ("reason" in names) > 1
        or any(isinstance(arg, ast.Starred) for arg in call.args)
    ):
        return ""
    reason = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == "reason"), None)
    if isinstance(reason, ast.Constant) and reason.value is not None and not isinstance(reason.value, str):
        return ""  # pytest rejects these literals rather than skipping the module
    if isinstance(reason, ast.UnaryOp) and (isinstance(reason.op, ast.Not) or isinstance(reason.operand, ast.Constant)):
        return ""
    if isinstance(
        reason, (ast.List, ast.Tuple, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp)
    ):
        return ""
    for kw in call.keywords:
        if kw.arg == "allow_module_level" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            return dotted(call.func)
    return ""


def _pytest_namespace(node: ast.AST, aliases: dict[str, str]) -> bool:
    """An explicit reference to an imported pytest module's attribute dictionary."""
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        return aliases.get(dotted(node.value)) == "pytest"
    return (
        isinstance(node, ast.Call)
        and dotted(node.func) == "vars"
        and len(node.args) == 1
        and not node.keywords
        and aliases.get(dotted(node.args[0])) == "pytest"
    )


def pytest_module_skip(body: list[ast.stmt]) -> bool:
    """Recognize module-scope pytest.skip, not conditional calls or uncertain aliases."""
    candidates = {stmt: name for stmt in body if (name := _module_skip_callee(stmt))}
    if not candidates:
        return False
    aliases: dict[str, str] = {}
    for stmt in body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                local = alias.asname or alias.name.split(".")[0]
                aliases.pop(local, None)
                if alias.name == "*":
                    aliases.clear()
                elif isinstance(stmt, ast.Import) and alias.name == "pytest":
                    aliases[local] = "pytest"
                elif (
                    isinstance(stmt, ast.ImportFrom)
                    and stmt.level == 0
                    and stmt.module == "pytest"
                    and alias.name == "skip"
                ):
                    aliases[local] = "pytest.skip"
            continue
        if stmt in candidates:
            root, _, rest = candidates[stmt].partition(".")
            if root in aliases and aliases[root] + ("." + rest if rest else "") == "pytest.skip":
                return True
        # Rebindings anywhere in a preceding statement make the import uncertain.
        # Nested local stores may conservatively hide a real skip; do not infer
        # whether a helper runs or try to follow arbitrary assignments/escapes.
        for node in ast.walk(stmt):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and (
                aliases.get(dotted(node.value)) == "pytest" or _pytest_namespace(node.value, aliases)
            ):
                return False  # an untracked alias can change pytest.skip later
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                aliases.pop(node.id, None)
            elif isinstance(
                node,
                (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar),
            ):
                aliases.pop(node.name or "", None)
            elif isinstance(node, ast.MatchMapping):
                aliases.pop(node.rest or "", None)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if alias.name == "*":
                        aliases.clear()
                    else:
                        aliases.pop(alias.asname or alias.name.split(".")[0], None)
            elif (
                isinstance(node, ast.Call)
                and dotted(node.func) in ("exec", "eval")
                or (
                    isinstance(node, ast.Subscript)
                    and isinstance(node.ctx, (ast.Store, ast.Del))
                    and isinstance(node.value, ast.Call)
                    and dotted(node.value.func) in ("globals", "locals", "vars")
                    and not node.value.args
                    and not node.value.keywords
                )
            ):
                aliases.clear()
            elif (
                (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.ctx, (ast.Store, ast.Del))
                    and node.attr in ("skip", "__dict__")
                    and aliases.get(dotted(node.value)) == "pytest"
                )
                or (
                    isinstance(node, ast.Subscript)
                    and isinstance(node.ctx, (ast.Store, ast.Del))
                    and _pytest_namespace(node.value, aliases)
                )
                or (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr
                    in ("update", "pop", "popitem", "clear", "setdefault", "__setitem__", "__delitem__")
                    and _pytest_namespace(node.func.value, aliases)
                )
            ):
                return False  # the module's skip function itself may have changed
            elif (
                isinstance(node, ast.Call)
                and dotted(node.func).rsplit(".", 1)[-1] in ("setattr", "delattr")
                and len(node.args) >= 2
                and aliases.get(dotted(node.args[0])) == "pytest"
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in ("skip", "__dict__")
            ):
                return False
    return False


PYTEST_ENV_VARS = {"PYTEST_CURRENT_TEST", "PYTEST_VERSION", "PYTEST_XDIST_WORKER"}  # wirecheck: ignore[WC404]


CUSTOM_TEST_ENV_VARS = {"TESTING", "UNIT_TEST", "RUNNING_TESTS"}


def custom_test_env_key(node: ast.AST) -> ast.Constant | None:
    """Recognize literal keys in direct environment reads, not arbitrary strings."""
    key = None
    if isinstance(node, ast.Call) and dotted(node.func) in {"os.environ.get", "os.getenv"}:
        if node.args:
            key = node.args[0]
        else:
            key = next((kw.value for kw in node.keywords if kw.arg == "key"), None)
    elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and dotted(node.value) == "os.environ":
        key = node.slice
    elif (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], (ast.In, ast.NotIn))
        and dotted(node.comparators[0]) == "os.environ"
    ):
        key = node.left
    if isinstance(key, ast.Constant) and key.value in CUSTOM_TEST_ENV_VARS:
        return key
    return None


_TEST_MODULE_NAMES = frozenset({"pytest", "_pytest", "unittest", "nose"})


def is_test_special_case(node: ast.AST) -> bool:
    """`os.environ.get("PYTEST_CURRENT_TEST")`, `"pytest" in sys.modules`, `sys.modules.get("pytest")` and friends."""
    if isinstance(node, ast.Constant) and node.value in PYTEST_ENV_VARS:
        return True
    if isinstance(node, ast.Call):
        func_name = dotted(node.func)
        if func_name.endswith("sys.modules.get") or func_name == "modules.get":
            key = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "key"), None)
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value in _TEST_MODULE_NAMES:
                return True
    if isinstance(node, ast.Compare):
        consts = {
            n.value for n in [node.left, *node.comparators] if isinstance(n, ast.Constant) and isinstance(n.value, str)
        }
        attrs = {dotted(n) for n in [node.left, *node.comparators]}
        if consts & _TEST_MODULE_NAMES and any(
            a.endswith(("sys.modules", "sys.argv")) or a in ("modules", "argv") for a in attrs if a
        ):
            return True
        if any(
            isinstance(n, ast.Subscript) and dotted(n.value).endswith("sys.argv")
            for n in [node.left, *node.comparators]
        ) and consts & {"pytest"}:
            return True  # `sys.argv[1] == "test"` is usually a CLI subcommand, so only pytest counts
    return False


DEBUGGER_MODULES = frozenset({"pdb", "ipdb", "pudb"})


def is_debug_guard(test: ast.expr) -> bool:
    """True for `if DEBUG:`, `if settings.DEBUG:`, or `if DEBUG and ...:`."""
    if isinstance(test, ast.Name):
        return test.id.lower() in ("debug", "is_debug")
    if isinstance(test, ast.Attribute):
        return test.attr.lower() in ("debug", "is_debug")
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return any(is_debug_guard(v) for v in test.values)
    return False
