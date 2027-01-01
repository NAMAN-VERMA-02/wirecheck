"""Mine the project's own conventions, with evidence.

Every convention carries its support (how many examples it is based on) and its
confidence (how consistently the project follows it). The gate only enforces a
convention when both are high, so an inconsistent codebase is never "corrected"
into a style it does not actually have.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .index import ProjectIndex
from .model import Module

SNAKE = "snake_case"
CAMEL = "camelCase"
PASCAL = "PascalCase"
UPPER = "UPPER_CASE"
OTHER = "other"

_WORD_RE = re.compile(r"^_*[A-Za-z][A-Za-z0-9_]*$")


def naming_style(name: str) -> str:
    """Classify an identifier's case style."""
    if not _WORD_RE.match(name):
        return OTHER
    bare = name.strip("_")
    has_lower = any(ch.islower() for ch in bare)
    has_upper = any(ch.isupper() for ch in bare)
    if has_upper and not has_lower:
        return UPPER if len(bare) > 1 else OTHER
    if not has_upper:
        return SNAKE
    if "_" in bare:
        return OTHER  # mixed styles such as Foo_bar or getHTTP_url
    return PASCAL if bare[0].isupper() else CAMEL


@dataclass
class Convention:
    key: str
    value: str
    support: int
    confidence: float
    detail: str = ""

    def trusted(self, min_support: int, min_confidence: float) -> bool:
        return self.support >= min_support and self.confidence >= min_confidence

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "value": self.value,
            "support": self.support,
            "confidence": round(self.confidence, 3),
            "detail": self.detail,
        }


@dataclass
class Hub:
    """A module that registers (imports) most of its sibling modules."""

    package_dir: str
    hub_module: str
    hub_path: str
    registered: set[str]
    siblings: set[str]

    @property
    def coverage(self) -> float:
        return len(self.registered) / max(1, len(self.siblings))


@dataclass
class Conventions:
    items: dict[str, Convention] = field(default_factory=dict)
    hubs: dict[str, Hub] = field(default_factory=dict)  # package dir -> hub

    def get(self, key: str) -> Convention | None:
        return self.items.get(key)

    def trusted(self, key: str, min_support: int, min_confidence: float) -> Convention | None:
        c = self.items.get(key)
        return c if c and c.trusted(min_support, min_confidence) else None

    def to_dict(self) -> dict:
        return {
            "conventions": [c.to_dict() for c in self.items.values()],
            "registration_hubs": [
                {
                    "package": h.package_dir,
                    "hub": h.hub_path,
                    "registers": len(h.registered),
                    "of_siblings": len(h.siblings),
                }
                for h in self.hubs.values()
            ],
        }


def _majority(counter: Counter, key: str, detail_fmt: str = "") -> Convention | None:
    total = sum(counter.values())
    if not total:
        return None
    value, n = counter.most_common(1)[0]
    detail = detail_fmt or ", ".join(f"{k}: {v}" for k, v in counter.most_common())
    return Convention(key=key, value=str(value), support=total, confidence=n / total, detail=detail)


def _library_modules(index: ProjectIndex, exclude_paths: set[str]) -> list[Module]:
    cfg = index.config
    out = []
    for m in index.by_path.values():
        if m.parse_error or m.is_test or m.path in exclude_paths:
            continue
        if cfg.is_entry(m.path) or m.is_entry:
            continue
        out.append(m)
    return out


def test_name_candidates(module_path: str) -> set[str]:
    """Names a test file of the module may have, for learning the habit and for judging a new module."""
    stem = PurePosixPath(module_path).stem
    return {f"test_{stem}.py", f"{stem}_test.py", f"tests_{stem}.py"}


def mine(index: ProjectIndex, exclude_paths: set[str] | None = None) -> Conventions:
    """Learn conventions from the project, ignoring `exclude_paths` (the files under review)."""
    exclude_paths = exclude_paths or set()
    conv = Conventions()
    lib = _library_modules(index, exclude_paths)

    # --- naming per kind ---------------------------------------------------
    by_kind: dict[str, Counter] = {k: Counter() for k in ("function", "method", "class", "constant")}
    for m in lib:
        for s in m.symbols.values():
            if s.is_dunder or s.kind not in by_kind:
                continue
            if s.kind == "method" and s.name.startswith("test"):
                continue
            style = naming_style(s.name)
            if style != OTHER:
                by_kind[s.kind][style] += 1
    for kind, counter in by_kind.items():
        c = _majority(counter, f"naming.{kind}")
        if c:
            conv.items[c.key] = c

    # --- import style inside the project ------------------------------------
    styles: Counter = Counter()
    for m in lib:
        for imp in m.imports:
            if imp.level > 0:
                styles["relative"] += 1
            elif index.is_project_module(imp.module) and "." in m.name:
                styles["absolute"] += 1
    c = _majority(styles, "imports.intra_project")
    if c:
        conv.items[c.key] = c

    # --- logging vs print ---------------------------------------------------
    log_style: Counter = Counter()
    for m in lib:
        if m.uses_logging:
            log_style["logging"] += 1
        elif m.print_calls:
            log_style["print"] += 1
    c = _majority(log_style, "output.library")
    if c:
        conv.items[c.key] = c

    # --- bare except --------------------------------------------------------
    handler_modules = Counter()
    for m in lib:
        handler_modules["bare_except" if m.bare_excepts else "no_bare_except"] += 1
    c = _majority(handler_modules, "errors.bare_except")
    if c:
        conv.items[c.key] = c

    # --- broad exception suppression that does nothing -----------------------
    # Modules using except handlers or contextlib.suppress show their error-handling habit.
    swallowing = Counter(
        "swallowed"
        if m.swallowed_excepts or m.bare_excepts or m.swallowed_suppressions
        else "not_swallowed"
        for m in lib
        if m.has_except or m.has_suppress
    )
    c = _majority(swallowing, "errors.swallowed")
    if c:
        conv.items[c.key] = c

    # --- docstrings and type hints on public functions -----------------------
    docs: Counter = Counter()
    hints: Counter = Counter()
    for m in lib:
        for s in m.symbols.values():
            if s.kind not in ("function", "method") or s.is_private or s.is_dunder:
                continue
            docs["documented" if s.has_docstring else "undocumented"] += 1
            hints["annotated" if s.annotated else "unannotated"] += 1
    for counter, key in ((docs, "docs.public_functions"), (hints, "types.public_functions")):
        c = _majority(counter, key)
        if c:
            conv.items[c.key] = c

    # --- test pairing -------------------------------------------------------
    test_names = {PurePosixPath(m.path).name for m in index.by_path.values() if m.is_test}
    pairing: Counter = Counter()
    for m in lib:
        if m.is_package or PurePosixPath(m.path).name.startswith("_"):
            continue
        if len(m.top_level()) == 0:
            continue
        pairing["paired" if test_name_candidates(m.path) & test_names else "unpaired"] += 1
    c = _majority(pairing, "tests.per_module")
    if c:
        conv.items[c.key] = c

    # --- registration hubs ----------------------------------------------------
    conv.hubs = find_hubs(index, exclude_paths)
    return conv


def find_hubs(index: ProjectIndex, exclude_paths: set[str]) -> dict[str, Hub]:
    """Find, per package directory, a module that imports at least 80% of its siblings.

    Typical hubs: a package ``__init__`` that imports every plugin, a ``routes.py`` that
    includes every router, an ``apps.py`` that lists every handler module.
    """
    by_dir: dict[str, list[Module]] = {}
    for m in index.by_path.values():
        if m.is_test or m.parse_error:
            continue
        by_dir.setdefault(str(PurePosixPath(m.path).parent), []).append(m)

    # module -> set of project modules it imports (normalised to real module names)
    imports_of: dict[str, set[str]] = {}
    importers: dict[str, set[str]] = {}
    for m in index.modules.values():
        if m.is_test or m.path in exclude_paths:
            continue
        mods: set[str] = set()
        for imp in m.imports:
            for target in (f"{imp.module}.{imp.name}" if imp.name and imp.name != "*" else "", imp.module):
                if target and target in index.modules:
                    mods.add(target)
                    break
        mods.discard(m.name)
        imports_of[m.name] = mods
        for t in mods:
            importers.setdefault(t, set()).add(m.name)

    hubs: dict[str, Hub] = {}
    for d, members in by_dir.items():
        siblings = {
            m.name
            for m in members
            if not m.is_package and m.path not in exclude_paths and not PurePosixPath(m.path).name.startswith("_")
        }
        if len(siblings) < 3:
            continue
        candidates: set[str] = set()
        for sib in siblings:
            candidates |= importers.get(sib, set())
        best: Hub | None = None
        for cand_name in sorted(candidates):
            others = siblings - {cand_name}
            registered = imports_of.get(cand_name, set()) & others
            if len(others) < 3 or len(registered) < 3:
                continue
            cand = index.modules[cand_name]
            hub = Hub(d, cand_name, cand.path, registered, others)
            if hub.coverage >= 0.8 and (best is None or hub.coverage > best.coverage):
                best = hub
        if best:
            hubs[d] = best
    return hubs


def render_markdown(conv: Conventions, min_support: int, min_confidence: float) -> str:
    lines = ["# Project conventions (mined by wirecheck)", ""]
    lines.append("Follow these when writing code in this repository. Each rule is learned from the code itself.")
    lines.append("")
    labels = {
        "naming.function": "Function names",
        "naming.method": "Method names",
        "naming.class": "Class names",
        "naming.constant": "Module constants",
        "imports.intra_project": "Imports between project modules",
        "output.library": "Output from library code",
        "errors.bare_except": "Exception handling",
        "errors.swallowed": "Ignored errors",
        "docs.public_functions": "Public function docstrings",
        "types.public_functions": "Public function type hints",
        "tests.per_module": "Tests",
    }
    for key, label in labels.items():
        c = conv.items.get(key)
        if not c:
            continue
        mark = "enforced" if c.trusted(min_support, min_confidence) else "observed"
        value = {
            "no_bare_except": "never use a bare `except:`",
            "bare_except": "bare `except:` appears in this codebase",
            "not_swallowed": "never ignore every error with `except Exception: pass`",
            "swallowed": "`except Exception: pass` or a bare `except:` appears in this codebase",
            "logging": "use the `logging` module, not `print()`",
            "print": "`print()` is used for output",
            "paired": "each module `x.py` has a `test_x.py`",
            "unpaired": "tests are not paired one-to-one with modules",
            "relative": "use relative imports inside the package",
            "absolute": "use absolute imports",
            "documented": "give public functions a docstring",
            "undocumented": "public functions usually have no docstring",
            "annotated": "fully type-annotate public functions",
            "unannotated": "public functions are usually not type-annotated",
        }.get(c.value, f"`{c.value}`")
        lines.append(f"- **{label}:** {value} ({c.confidence:.0%} of {c.support}, {mark})")
    if conv.hubs:
        lines.append("")
        lines.append("## Registration points")
        lines.append("New modules in these packages must be registered in the hub module:")
        for h in conv.hubs.values():
            lines.append(
                f"- `{h.package_dir}/`: register in `{h.hub_path}` ({len(h.registered)} of {len(h.siblings)} modules are)"
            )
    return "\n".join(lines) + "\n"
