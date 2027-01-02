"""Contract checks: each rule judges a change against the project's mined contracts.

Families: existence (WC1xx), interface (WC2xx), wiring (WC3xx), honesty (WC4xx),
style (WC5xx). A rule only reports on what the change did (added lines, new, removed
or changed symbols), and stays silent whenever the answer cannot be known statically.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..config import Config
from ..conventions import Conventions, Hub
from ..deps import DependencyOracle
from ..gitdiff import PYTHON_SUFFIXES, ChangeSet
from ..index import ProjectIndex
from ..model import Finding, Module, ParamSpec, Severity, Symbol
from ..notebook import Notebook

if TYPE_CHECKING:  # pragma: no cover
    from ..history import History


@dataclass
class CheckContext:
    """Everything a rule may consult while judging one change."""

    index: ProjectIndex
    changes: ChangeSet
    contracts: Conventions
    deps: DependencyOracle
    base_modules: dict[str, Module | None] = field(default_factory=dict)
    notebooks: dict[str, Notebook] = field(default_factory=dict)  # the changed ones, by path
    other_notebooks: dict[str, Notebook] = field(default_factory=dict)  # those a rule had to read as well
    hubs: dict[str, Hub] = field(default_factory=dict)
    history_loader: Callable[[], History | None] | None = None
    touched: set[str] | None = None  # every path the change touches, any file type
    _history: History | None = None
    _history_loaded: bool = False
    _new_symbols: dict[str, list[Symbol]] = field(default_factory=dict)

    @property
    def config(self) -> Config:
        return self.index.config

    @property
    def history(self) -> History | None:
        if not self._history_loaded:
            self._history_loaded = True
            self._history = self.history_loader() if self.history_loader else None
        return self._history

    def touched_paths(self) -> set[str]:
        if self.touched is not None:
            return self.touched
        return set(self.changes.changed_files) | set(self.changes.deleted_files)

    def changed_modules(self, importable_only: bool = False) -> Iterator[Module]:
        """Changed files that parsed; scripts that cannot be imported are left out on request."""
        for path in self.changes.changed_files:
            m = self.index.module_at(path)
            if m is None or m.parse_error or self.is_test_data(path):
                continue
            if m.importable or not importable_only:
                yield m

    def changed_notebooks(self) -> Iterator[Module]:
        """Changed notebooks as modules, for the rules that make sense there."""
        for path, nb in self.notebooks.items():
            if not nb.module.parse_error and not self.is_test_data(path):
                yield nb.module

    def notebook_at(self, path: str) -> Notebook | None:
        return self.notebooks.get(path) or self.other_notebooks.get(path)

    def is_test_data(self, path: str) -> bool:
        """Input for a test, such as the cases of a formatter: Python in form, but not code of the project."""
        folder, _, _ = path.rpartition("/")
        parts = folder.split("/")
        tests = next((i for i, part in enumerate(parts) if part in ("test", "tests")), len(parts))
        if not {"data", "testdata", "test_data"} & set(parts[tests + 1 :]):
            return False
        return self.index.module_at(f"{folder}/__init__.py") is None

    def is_new_line(self, m: Module, line: int) -> bool:
        nb = self.notebooks.get(m.path)
        return line in nb.new_lines if nb is not None else self.changes.is_new_line(m.path, line)

    def new_symbols(self, m: Module) -> list[Symbol]:
        """Symbols whose qualified name did not exist in the base version of their file."""
        if m.path not in self._new_symbols:
            base = self.base_modules.get(m.path)
            self._new_symbols[m.path] = [
                s for s in m.symbols.values() if base is None or s.qualname not in base.symbols
            ]
        return self._new_symbols[m.path]

    def removed_symbols(self, path: str) -> list[Symbol]:
        """Symbols present in the base version of `path` and gone now."""
        base = self.base_modules.get(path)
        if base is None:
            return []
        current = self.index.module_at(path)
        now = current.symbols if current is not None and not current.parse_error else {}
        if current is not None and current.parse_error:
            return []
        return [s for q, s in base.symbols.items() if q not in now]

    def renamed_to(self, path: str, old: Symbol) -> str:
        """The new qualname of a removed symbol when an identical body appeared in the same file."""
        current = self.index.module_at(path)
        if current is None or not old.body_hash:
            return ""
        for s in self.new_symbols(current):
            if s.body_hash == old.body_hash and s.kind == old.kind and s.body_size == old.body_size:
                return s.qualname
        return ""

    def is_library(self, m: Module) -> bool:
        return m.importable and not (m.is_test or m.is_entry or self.config.is_entry(m.path))

    def trusted(self, key: str):
        return self.contracts.trusted(key, self.config.min_support, self.config.min_confidence)


def finding(
    rule: str, sev: Severity, m: Module | str, line: int, msg: str, hint: str = "", symbol: str = ""
) -> Finding:
    path = m if isinstance(m, str) else m.path
    return Finding(rule=rule, severity=sev, path=path, line=line, message=msg, hint=hint, symbol=symbol)


def close_matches(name: str, options: Iterable[str], n: int = 3) -> list[str]:
    return difflib.get_close_matches(name, sorted(set(options)), n=n, cutoff=0.6)


def did_you_mean(name: str, options: Iterable[str]) -> str:
    matches = close_matches(name, options)
    return f"Did you mean {', '.join(f'`{x}`' for x in matches)}?" if matches else ""


def location(sym: Symbol) -> str:
    return f"{sym.path}:{sym.line}"


def bound_spec(spec: ParamSpec, drop_first: bool) -> ParamSpec:
    """The parameters a caller sees: without `self`/`cls` for bound methods."""
    if not drop_first or not spec.positional:
        return spec
    return ParamSpec(
        positional=spec.positional[1:],
        n_required=max(0, spec.n_required - 1),
        posonly=max(0, spec.posonly - 1),
        kwonly=spec.kwonly,
        kwonly_required=spec.kwonly_required,
        vararg=spec.vararg,
        varkw=spec.varkw,
    )


def render_params(spec: ParamSpec) -> str:
    """Like ParamSpec.render(), but marks optional parameters with `=...`."""
    parts = [p if i < spec.n_required else f"{p}=..." for i, p in enumerate(spec.positional)]
    if spec.posonly:
        parts.insert(spec.posonly, "/")
    if spec.vararg:
        parts.append("*args")
    elif spec.kwonly:
        parts.append("*")
    parts.extend(k if k in spec.kwonly_required else f"{k}=..." for k in spec.kwonly)
    if spec.varkw:
        parts.append("**kwargs")
    return "(" + ", ".join(parts) + ")"


def signature_hint(name: str, spec: ParamSpec | None, sym: Symbol | None) -> str:
    sig = f"`{name}{render_params(spec)}`" if spec is not None else f"`{name}`"
    return f"{sig} at {location(sym)}" if sym is not None else sig


def build_base_modules(index: ProjectIndex, changes: ChangeSet) -> dict[str, Module | None]:
    """Parse the base revision of every changed or deleted file in memory."""
    out: dict[str, Module | None] = {}
    from ..index import module_name_or_script

    for path in set(changes.changed_files) | set(changes.deleted_files):
        if not path.endswith(PYTHON_SUFFIXES):
            continue
        src = changes.base_sources.get(path)
        if src is None:
            out[path] = None
            continue
        old_path = changes.renamed_from.get(path, path)
        name, importable = module_name_or_script(old_path, index.source_roots)
        base = index.parse_cached(src, old_path, name, index.config.is_test(old_path))
        base.importable = importable
        out[path] = base
    return out


Rule = Callable[[CheckContext], Iterable[Finding]]


def registry() -> dict[str, Rule]:
    """Rule id -> implementation, imported lazily to keep start-up fast."""
    from . import existence, honesty, interface, style, wiring

    rules: dict[str, Rule] = {}
    for mod in (existence, interface, wiring, honesty, style):
        rules.update(mod.RULES)
    return rules


def run_checks(ctx: CheckContext, selected: set[str] | None = None) -> list[Finding]:
    """Run every enabled (and selected) rule, apply suppressions and severity overrides."""
    cfg = ctx.config
    findings: list[Finding] = []
    for rule_id, impl in registry().items():
        if selected is not None and rule_id not in selected:
            continue
        if not cfg.rule_enabled(rule_id):
            continue
        findings.extend(f for f in impl(ctx) if f.rule == rule_id or cfg.rule_enabled(f.rule))

    out: list[Finding] = []
    seen: set[tuple[str, str, int, str]] = set()
    for f in findings:
        key = (f.rule, f.path, f.line, f.message)
        if key in seen:
            continue
        seen.add(key)
        nb = ctx.notebook_at(f.path)
        mod = nb.module if nb is not None else ctx.index.module_at(f.path)
        if mod is not None:
            sup = mod.suppressions.get(f.line, set())
            if "*" in sup or f.rule in sup or "*" in mod.file_suppressions or f.rule in mod.file_suppressions:
                continue
        if f.rule in cfg.severity:
            f.severity = cfg.severity[f.rule]
        out.append(f)
    out.sort(key=lambda f: (f.path, f.line, f.rule, f.message))
    for f in out:
        if (nb := ctx.notebook_at(f.path)) is not None:  # so far a line of the joined code
            at = nb.lines[f.line - 1]
            f.line, f.cell, f.cell_line = at.file_line, at.cell, at.line
    return out
