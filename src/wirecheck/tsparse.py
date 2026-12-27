"""TypeScript and JavaScript source extraction, behind an optional extra.

Step 2 of the rollout in ``docs/TYPESCRIPT.md``: fill the same
:class:`~wirecheck.model.Module` shapes ``pyparse.py`` fills, with no rule
reading them yet. The grammars come from tree sitter packages shipped as the
``typescript`` extra, so the core install keeps zero runtime dependencies.
When the extra is absent every entry point here stays silent: parsing returns
``None`` and callers skip the file rather than guess.

Nothing here executes project code. Anything that cannot be known statically
(dynamic imports, ``require``, star reexports, ambient blocks, CommonJS
assignment from a variable) is recorded as unknown on the module, never as a
fact a later rule could report on.
"""

from __future__ import annotations

import posixpath
from collections.abc import Iterable

from .model import ClassInfo, ImportRef, Module, ParamSpec, Symbol
from .tsresolve import ALL_SUFFIXES, resolve_relative

_TYPESCRIPT_SUFFIXES = (".d.ts", ".d.mts", ".d.cts", ".ts", ".tsx", ".mts", ".cts")
_JAVASCRIPT_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs")
_TSX_SUFFIXES = (".tsx", ".jsx")

# Declaration kinds that become a top level Symbol, mapped to Symbol.kind.
_DECLARATION_KINDS = {
    "function_declaration": "function",
    "generator_function_declaration": "function",
    "function_signature": "function",
    "class_declaration": "class",
    "abstract_class_declaration": "class",
    "interface_declaration": "interface",
    "type_alias_declaration": "type",
    "enum_declaration": "enum",
}
_FUNCTION_VALUES = {"arrow_function", "function_expression", "generator_function"}
_METHOD_KINDS = {"method_definition", "method_signature", "abstract_method_signature"}


def _load_grammars():
    """The three tree sitter grammars, or ``None`` when the extra is missing."""
    try:
        import tree_sitter_javascript
        import tree_sitter_typescript
        from tree_sitter import Language, Parser
    except ImportError:
        return None
    return {
        "typescript": (Parser, Language(tree_sitter_typescript.language_typescript())),
        "tsx": (Parser, Language(tree_sitter_typescript.language_tsx())),
        "javascript": (Parser, Language(tree_sitter_javascript.language())),
    }


_GRAMMARS = ...


def _grammars():
    global _GRAMMARS
    if _GRAMMARS is ...:
        _GRAMMARS = _load_grammars()
    return _GRAMMARS


def parser_available() -> bool:
    """True when the optional ``typescript`` extra is installed."""
    return _grammars() is not None


def language_for(path: str) -> str | None:
    """``typescript``, ``javascript`` or ``None`` for a repo relative path."""
    if path.endswith(_TYPESCRIPT_SUFFIXES):
        return "typescript"
    if path.endswith(_JAVASCRIPT_SUFFIXES):
        return "javascript"
    return None


def _is_test_path(path: str) -> bool:
    parts = path.split("/")
    stem = parts[-1]
    for suffix in ALL_SUFFIXES:
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    if stem.endswith((".test", ".spec")) or stem.startswith(("test_", "test-")):
        return True
    return any(part in {"__tests__", "test", "tests"} for part in parts[:-1])


def _text(node, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _child(node, kind: str):
    return next((c for c in node.children if c.type == kind), None)


def _children(node, kind: str):
    return [c for c in node.children if c.type == kind]


def _field(node, name: str):
    return node.child_by_field_name(name)


def _name_text(node, source: bytes) -> str:
    name = _field(node, "name")
    return _text(name, source) if name is not None else ""


def _string_value(node, source: bytes) -> str:
    fragment = _child(node, "string_fragment")
    if fragment is not None:
        return _text(fragment, source)
    raw = _text(node, source)
    return raw[1:-1] if len(raw) >= 2 else raw


def _dotted(node, source: bytes) -> str:
    if node is None:
        return ""
    if node.type in {"identifier", "type_identifier", "property_identifier", "this"}:
        return _text(node, source)
    if node.type == "member_expression":
        inner = _dotted(_field(node, "object"), source)
        prop = _field(node, "property")
        return f"{inner}.{_text(prop, source)}" if inner and prop is not None else inner
    if node.type == "generic_type":
        return _dotted(_field(node, "name"), source)
    return ""


def _param_spec(parameters, source: bytes) -> ParamSpec | None:
    """Arity facts for one parameter list, or ``None`` when they are unknown.

    Destructured parameters and ``this`` parameters make the whole spec
    unknown rather than wrong, per the design. Optional parameters join
    ``positional`` without counting toward ``n_required`` and a rest
    parameter sets ``vararg``.
    """
    if parameters is None:
        return ParamSpec()
    # A bare identifier is the single parameter of an arrow function: x => x.
    if parameters.type == "identifier":
        return ParamSpec(positional=[_text(parameters, source)], n_required=1)
    positional: list[str] = []
    n_required = 0
    vararg = False
    for param in parameters.children:
        if param.type not in {"required_parameter", "optional_parameter"}:
            continue
        pattern = _field(param, "pattern")
        if pattern is None:
            return None
        if pattern.type == "rest_pattern":
            inner = next((c for c in pattern.children if c.type == "identifier"), None)
            if inner is None:
                return None
            vararg = True
            continue
        if pattern.type != "identifier":
            return None
        name = _text(pattern, source)
        if name == "this":
            return None
        positional.append(name)
        if param.type == "required_parameter" and _field(param, "value") is None:
            n_required += 1
    return ParamSpec(positional=positional, n_required=n_required, vararg=vararg)


def _parameter_properties(parameters, source: bytes) -> list[str]:
    """Constructor parameter properties, which are also instance fields."""
    out = []
    if parameters is None:
        return out
    for param in parameters.children:
        if param.type not in {"required_parameter", "optional_parameter"}:
            continue
        modifiers = {c.type for c in param.children}
        if modifiers & {"accessibility_modifier", "readonly", "override"}:
            pattern = _field(param, "pattern")
            if pattern is not None and pattern.type == "identifier":
                out.append(_text(pattern, source))
    return out


class _Collector:
    def __init__(self, mod: Module, source: bytes, known_files: set[str]):
        self.mod = mod
        self.source = source
        self.known_files = known_files

    def resolve(self, specifier: str) -> str:
        """Resolved repo relative path, or the raw specifier when unknown."""
        return resolve_relative(specifier, self.mod.path, self.known_files) or specifier

    def add_symbol(
        self,
        name: str,
        kind: str,
        node,
        *,
        qualname: str | None = None,
        params: ParamSpec | None = None,
        bases: list[str] | None = None,
        decorators: list[str] | None = None,
        signature: str = "",
    ) -> Symbol:
        qual = qualname or name
        existing = self.mod.symbols.get(qual)
        if existing is not None:
            # Overloads and declaration merging: arity is unknown, not the
            # first signature seen.
            existing.params = None
            return existing
        sym = Symbol(
            name=name,
            qualname=qual,
            kind=kind,
            module=self.mod.path,
            path=self.mod.path,
            line=node.start_point.row + 1,
            end_line=node.end_point.row + 1,
            decorators=decorators or [],
            bases=bases or [],
            signature=signature,
            arg_count=len(params.positional) if params else 0,
            params=params,
        )
        self.mod.symbols[qual] = sym
        if "." not in qual:
            self.mod.top_bound.add(name)
            self.mod.bound_names.add(name)
        return sym

    def export_local(self, exported: str, local: str) -> None:
        self.mod.exports[exported] = (self.mod.path, local)

    # -------------------------------------------------------------- imports
    def import_statement(self, node) -> None:
        source_node = _field(node, "source")
        if source_node is None:
            return
        specifier = _string_value(source_node, self.source)
        module = self.resolve(specifier)
        line = node.start_point.row + 1
        type_only = any(c.type == "type" for c in node.children)
        clause = _child(node, "import_clause")
        if clause is None:
            # Side effect import: the target matters, no name is bound.
            self.mod.imports.append(ImportRef(module=module, name=None, alias="", line=line, type_checking=type_only))
            return
        for child in clause.children:
            if child.type == "identifier":
                self._import(module, "default", _text(child, self.source), line, type_only)
            elif child.type == "namespace_import":
                alias = _child(child, "identifier")
                if alias is not None:
                    self._import(module, None, _text(alias, self.source), line, type_only)
            elif child.type == "named_imports":
                for spec in _children(child, "import_specifier"):
                    name = _name_text(spec, self.source)
                    alias_node = _field(spec, "alias")
                    alias = _text(alias_node, self.source) if alias_node is not None else name
                    inline_type = any(c.type == "type" for c in spec.children)
                    self._import(module, name, alias, line, type_only or inline_type)

    def _import(self, module: str, name: str | None, alias: str, line: int, type_only: bool) -> None:
        self.mod.imports.append(ImportRef(module=module, name=name, alias=alias, line=line, type_checking=type_only))
        if alias:
            self.mod.top_bound.add(alias)
            self.mod.bound_names.add(alias)

    # -------------------------------------------------------------- exports
    def export_statement(self, node) -> None:
        declaration = _field(node, "declaration")
        source_node = _field(node, "source")
        is_default = any(c.type == "default" for c in node.children)
        if declaration is not None:
            names = self.declaration(declaration, exported=True)
            for name in names:
                self.export_local("default" if is_default else name, name)
            if is_default and not names:
                self.export_local("default", "default")
            return
        if any(c.type == "=" for c in node.children):
            # CommonJS `export = x`: the export set is unknown.
            self.mod.export_unknown = True
            return
        namespace = _child(node, "namespace_export")
        if namespace is not None and source_node is not None:
            alias = _child(namespace, "identifier")
            if alias is not None:
                specifier = _string_value(source_node, self.source)
                self.mod.exports[_text(alias, self.source)] = (self.resolve(specifier), "*")
            return
        if any(c.type == "*" for c in node.children):
            # Star reexport: lookups through this barrel are unknown.
            self.mod.has_star_reexport = True
            return
        clause = _child(node, "export_clause")
        if clause is not None:
            for spec in _children(clause, "export_specifier"):
                name = _name_text(spec, self.source)
                alias_node = _field(spec, "alias")
                exported = _text(alias_node, self.source) if alias_node is not None else name
                if source_node is not None:
                    specifier = _string_value(source_node, self.source)
                    self.mod.exports[exported] = (self.resolve(specifier), name)
                else:
                    self.export_local(exported, name)
            return
        if is_default:
            value = next(
                (c for c in node.children if c.type not in {"export", "default", ";"}),
                None,
            )
            local = _text(value, self.source) if value is not None and value.type == "identifier" else "default"
            self.export_local("default", local)

    # ---------------------------------------------------------- declarations
    def declaration(self, node, *, exported: bool = False) -> list[str]:
        """Record one top level declaration. Returns the names it binds."""
        if node.type == "ambient_declaration":
            inner = next((c for c in node.children if c.type not in {"declare", ";"}), None)
            if inner is not None and inner.type in {"module", "internal_module"}:
                # `declare module "x"`: describes an external package.
                self.mod.export_unknown = True
                return []
            if inner is not None:
                return self.declaration(inner, exported=exported)
            return []
        if node.type in {"lexical_declaration", "variable_declaration"}:
            return self.variables(node, exported=exported)
        kind = _DECLARATION_KINDS.get(node.type)
        if kind is None:
            return []
        name = _name_text(node, self.source)
        if not name:
            return []
        decorators = [_dotted(_child(d, "identifier") or d, self.source) for d in _children(node, "decorator")]
        decorators = [d for d in decorators if d]
        if kind == "function":
            params = _param_spec(_field(node, "parameters"), self.source)
            if node.type == "function_signature":
                # An overload signature with no body yet: arity unknown once
                # the implementation lands, handled by duplicate handling.
                params = None
            self.add_symbol(name, kind, node, params=params, decorators=decorators)
        elif kind in {"class", "interface"}:
            self.class_like(node, name, kind, decorators)
        elif kind == "enum":
            self.add_symbol(name, kind, node, decorators=decorators)
            body = _field(node, "body")
            if body is not None:
                members = {
                    _name_text(m, self.source) or _text(m, self.source)
                    for m in body.children
                    if m.type in {"enum_assignment", "property_identifier"}
                }
                self.mod.classes[name] = ClassInfo(name=name, line=node.start_point.row + 1, class_attrs=members)
        else:
            self.add_symbol(name, kind, node, decorators=decorators)
        return [name]

    def variables(self, node, *, exported: bool = False) -> list[str]:
        kind_node = _field(node, "kind")
        is_const = kind_node is not None and _text(kind_node, self.source) == "const"
        names: list[str] = []
        for declarator in _children(node, "variable_declarator"):
            pattern = _field(declarator, "name")
            value = _field(declarator, "value")
            bound = self._pattern_names(pattern)
            for name in bound:
                if value is not None and value.type in _FUNCTION_VALUES and len(bound) == 1:
                    params = _param_spec(_field(value, "parameters"), self.source)
                    self.add_symbol(name, "function", declarator, params=params)
                elif value is not None and value.type == "class" and len(bound) == 1:
                    self.class_like(value, name, "class", [])
                else:
                    self.add_symbol(name, "constant" if is_const else "variable", declarator)
                names.append(name)
            if value is not None:
                self.scan_dynamic(value)
        return names

    def _pattern_names(self, pattern) -> list[str]:
        if pattern is None:
            return []
        if pattern.type == "identifier":
            return [_text(pattern, self.source)]
        out: list[str] = []
        stack = [pattern]
        while stack:
            current = stack.pop()
            if current.type in {"identifier", "shorthand_property_identifier_pattern"}:
                out.append(_text(current, self.source))
            elif current.type == "pair_pattern":
                value = _field(current, "value")
                if value is not None:
                    stack.append(value)
            else:
                stack.extend(c for c in current.children if c.type not in {"property_identifier"})
        return out

    def class_like(self, node, name: str, kind: str, decorators: list[str]) -> None:
        bases: list[str] = []
        heritage = _child(node, "class_heritage")
        if heritage is not None:
            extends = _child(heritage, "extends_clause")
            if extends is not None:
                base = _dotted(_field(extends, "value"), self.source)
                if base:
                    bases.append(base)
        extends_clause = _child(node, "extends_type_clause")
        if extends_clause is not None:
            for child in extends_clause.children:
                base = _dotted(child, self.source)
                if base:
                    bases.append(base)
        info = self.mod.classes.get(name)
        if info is None:
            info = ClassInfo(name=name, line=node.start_point.row + 1, bases=bases, decorators=decorators)
            self.mod.classes[name] = info
        else:
            # Declaration merging: members may come from elsewhere.
            info.dynamic = True
            info.bases.extend(b for b in bases if b not in info.bases)
        if decorators:
            info.dynamic = True
        self.add_symbol(name, kind, node, bases=bases, decorators=decorators)
        body = _field(node, "body")
        if body is None:
            return
        for member in body.children:
            self.class_member(info, name, member)

    def class_member(self, info: ClassInfo, owner: str, member) -> None:
        if member.type == "index_signature":
            info.dynamic = True
            return
        if member.type == "public_field_definition":
            field_name = _name_text(member, self.source)
            if field_name:
                info.class_attrs.add(field_name)
                value = _field(member, "value")
                if value is not None and value.type in _FUNCTION_VALUES:
                    params = _param_spec(_field(value, "parameters"), self.source)
                    info.methods[field_name] = params
                    info.method_kinds[field_name] = "instance"
                    self.add_symbol(field_name, "method", member, qualname=f"{owner}.{field_name}", params=params)
            return
        if member.type == "property_signature":
            field_name = _name_text(member, self.source)
            if field_name:
                info.class_attrs.add(field_name)
            return
        if member.type not in _METHOD_KINDS:
            return
        method = _name_text(member, self.source)
        if not method:
            return
        params = _param_spec(_field(member, "parameters"), self.source)
        if member.type in {"method_signature", "abstract_method_signature"} and method in info.methods:
            params = None
        modifiers = {c.type for c in member.children}
        if "static" in modifiers:
            method_kind = "static"
        elif modifiers & {"get", "set"}:
            method_kind = "property"
        else:
            method_kind = "instance"
        if method in info.methods and info.methods[method] is not None and params is not None:
            # Overload implementation after signatures, or the reverse.
            info.methods[method] = None
        else:
            info.methods[method] = params
        info.method_kinds[method] = method_kind
        self.add_symbol(method, "method", member, qualname=f"{owner}.{method}", params=info.methods[method])
        if method == "constructor":
            for field_name in _parameter_properties(_field(member, "parameters"), self.source):
                info.instance_attrs.add(field_name)
                if field_name not in info.fields:
                    info.fields.append(field_name)
                    info.init_names[field_name] = field_name

    # --------------------------------------------------------------- dynamic
    def scan_dynamic(self, node) -> None:
        """Mark forms that must stay unknown instead of becoming facts."""
        stack = [node]
        while stack:
            current = stack.pop()
            if current.type == "call_expression":
                function = _field(current, "function")
                if function is not None and (
                    function.type == "import"
                    or (function.type == "identifier" and _text(function, self.source) == "require")
                ):
                    self.mod.dynamic_imports = True
            stack.extend(current.children)

    def expression_statement(self, node) -> None:
        self.scan_dynamic(node)
        assignment = _child(node, "assignment_expression")
        if assignment is None:
            return
        left = _field(assignment, "left")
        right = _field(assignment, "right")
        if left is None or right is None:
            return
        target = _dotted(left, self.source)
        if target == "module.exports":
            if right.type == "object":
                for prop in right.children:
                    if prop.type == "shorthand_property_identifier":
                        name = _text(prop, self.source)
                        self.export_local(name, name)
                    elif prop.type == "pair":
                        key = _field(prop, "key")
                        if key is not None:
                            name = _text(key, self.source).strip("\"'")
                            self.export_local(name, name)
            else:
                self.mod.export_unknown = True
        elif target.startswith("exports.") and target.count(".") == 1:
            name = target.split(".", 1)[1]
            self.export_local(name, name)


def parse_ts_module(
    source: str,
    path: str,
    known_files: Iterable[str] = (),
    is_test: bool | None = None,
) -> Module | None:
    """Parse one TypeScript or JavaScript file into a :class:`Module`.

    Returns ``None`` when the optional extra is missing or the path is not a
    supported suffix, so callers stay silent instead of guessing. Module
    identity is the repo relative path, per the design. Import specifiers
    resolve against ``known_files`` when the caller supplies the file list;
    unresolved specifiers keep their raw form.
    """
    language = language_for(path)
    grammars = _grammars()
    if language is None or grammars is None:
        return None
    stem = posixpath.basename(path)
    for suffix in ALL_SUFFIXES:
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    mod = Module(
        path=path,
        name=path,
        is_package=stem == "index",
        is_test=_is_test_path(path) if is_test is None else is_test,
        language=language,
        lines=source.count("\n") + 1,
    )
    grammar = "tsx" if path.endswith(_TSX_SUFFIXES) else language
    parser_type, lang = grammars[grammar]
    raw = source.encode("utf-8", "replace")
    tree = parser_type(lang).parse(raw)
    root = tree.root_node
    if root.has_error:
        mod.parse_error = "syntax error"
    collector = _Collector(mod, raw, set(known_files))
    for stmt in root.children:
        if stmt.type == "import_statement":
            collector.import_statement(stmt)
        elif stmt.type == "export_statement":
            collector.export_statement(stmt)
        elif stmt.type == "expression_statement":
            collector.expression_statement(stmt)
        else:
            collector.declaration(stmt)
            collector.scan_dynamic(stmt)
    # Every identifier read anywhere, for later wiring rules.
    stack = [root]
    while stack:
        current = stack.pop()
        if current.type in {"identifier", "type_identifier", "property_identifier"}:
            mod.referenced_names.add(_text(current, raw))
        stack.extend(current.children)
    mod.bound_names |= mod.top_bound
    return mod
