"""Configuration: `[tool.wirecheck]` in pyproject.toml, or a `.wirecheck.toml` file."""

from __future__ import annotations

import fnmatch
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .model import Severity

DEFAULT_EXCLUDE = [
    ".git/*",
    "*/.git/*",
    ".venv/*",
    "venv/*",
    "*/.venv/*",
    "*/venv/*",
    "env/*",
    ".tox/*",
    ".nox/*",
    "build/*",
    "dist/*",
    "*/node_modules/*",
    "node_modules/*",
    "*.egg-info/*",
    "*/__pycache__/*",
    ".wirecheck/*",
    "site-packages/*",
    "*/site-packages/*",
]

# Files that frameworks or tools load by convention: never "unwired".
DEFAULT_ENTRY_GLOBS = [
    "setup.py",
    "noxfile.py",
    "tasks.py",
    "fabfile.py",
    "manage.py",
    "conftest.py",
    "*/conftest.py",
    "docs/*",
    "doc/*",
    "*/migrations/*",
    "*/__main__.py",
    "__main__.py",
    "scripts/*",
    "script/*",
    "bin/*",
    "tools/*",
    "examples/*",
    "example/*",
    "benchmarks/*",
    "bench/*",
    "*/management/commands/*",
    "*/alembic/versions/*",
    "alembic/versions/*",
    "*/settings.py",
    "*/settings/*",
    "*/wsgi.py",
    "*/asgi.py",
    "*/urls.py",
    "*/admin.py",
    "*/apps.py",
    "*/models.py",
    "*/signals.py",
    "*/templatetags/*",
    "*/plugins/*",
    "*/hooks/*",
]

DEFAULT_TEST_GLOBS = [
    "tests/*",
    "test/*",
    "*/tests/*",
    "*/test/*",
    "test_*.py",
    "*/test_*.py",
    "*_test.py",
    "*/*_test.py",
    "conftest.py",
    "*/conftest.py",
    "testing/*",
]

ALL_RULES = {
    # existence
    "WC100": "syntax-error",
    "WC101": "unresolved-import",
    "WC102": "unknown-package",
    "WC103": "unresolved-module-attribute",
    "WC104": "undefined-name",
    "WC105": "unknown-member",
    # interface
    "WC201": "bad-call",
    "WC202": "broken-caller",
    "WC203": "dangling-reference",
    # wiring
    "WC301": "orphan-symbol",
    "WC302": "unwired-module",
    "WC303": "missed-registration",
    "WC304": "co-change-missed",
    "WC305": "orphan-method",
    "WC306": "duplicate-helper",
    "WC307": "reinvented-helper",
    # honesty
    "WC401": "placeholder-implementation",
    "WC402": "give-up-marker",
    "WC403": "test-weakened",
    "WC404": "test-special-casing",
    # style
    "WC501": "naming-drift",
    "WC502": "print-in-logging-codebase",
    "WC503": "bare-except-drift",
    "WC504": "import-style-drift",
    "WC505": "missing-test",
    "WC506": "docstring-drift",
    "WC507": "type-hint-drift",
    # claims
    "WC601": "unbacked-claim",
    "WC602": "contradicted-claim",
}

# Baseline levels for the rule list. A check may lower the level for a particular
# finding, and project settings can override it.
DEFAULT_SEVERITY = {
    **dict.fromkeys(("WC100", "WC101", "WC102", "WC103", "WC104", "WC105"), Severity.ERROR),
    **dict.fromkeys(("WC201", "WC202", "WC203", "WC302", "WC303", "WC401", "WC403", "WC404", "WC602"), Severity.ERROR),
    **dict.fromkeys(
        ("WC301", "WC304", "WC306", "WC402", "WC501", "WC502", "WC503", "WC505", "WC601"), Severity.WARNING
    ),
    **dict.fromkeys(("WC305", "WC307", "WC504", "WC506", "WC507"), Severity.INFO),
}

DEFAULT_OFF = {"WC506", "WC507"}

RULE_DOCS = {
    "WC100": "A changed file does not parse, so no other rule can check it. "
    "Example: `def f(:` left behind by an interrupted edit. Reported as information only when the file "
    "did not parse before the change either.",
    "WC101": "An import names a project module or symbol that does not exist. "
    "Example: `from app.users import fetch_user` when app/users.py defines `get_user`.",
    "WC102": "A third-party package is imported that is neither installed nor declared as a dependency "
    "(error), or installed but undeclared (warning). Hallucinated package names are a supply-chain risk. "
    "Example: `import fastjsonx`.",
    "WC103": "An attribute is read from a project module that does not define it. "
    "Example: `utils.parse_dates(...)` when utils.py has `parse_date`.",
    "WC104": "A name is used that is never defined, imported or a builtin in that module. "
    "Example: calling `slugify(title)` without importing it.",
    "WC105": "A method or attribute is used on an object whose project class does not have it. "
    "Example: `self.repo.find_by_email(e)` when UserRepository only has `get_by_email`.",
    "WC201": "A project function, method or class is called with arguments it does not accept: an unknown "
    "keyword, too many positional arguments, or a missing required argument. "
    "Example: `create_user(email, role='admin')` when the signature is `create_user(email, name=None)`.",
    "WC202": "The change edits a signature and an existing call site elsewhere no longer fits it. "
    "Example: adding a required `tenant` parameter to `charge()` while billing.py still calls `charge(amount)`.",
    "WC203": "The change removes or renames a symbol or module that other code still imports or calls. "
    "Example: renaming `get_user` to `fetch_user` while api.py still imports `get_user`.",
    "WC301": "A new top-level function or class is never used anywhere in the project (or only by tests). "
    "Example: a new `send_invoice()` that no code path calls.",
    "WC302": "A new module is not imported anywhere and is not an entry point, script, test or "
    "framework-loaded file. Example: services/billing.py that nothing imports.",
    "WC303": "A new module sits beside siblings that one hub module registers, and the hub does not register it. "
    "Example: routers/billing.py missing from routers/__init__.py which imports every other router.",
    "WC304": "History shows file A almost always changes together with file B, the change touches A but not B. "
    "Example: models.py changed without serializers.py (changed together in 18 of 20 past commits).",
    "WC305": "A new method's name is used nowhere in the project. Example: a new `Cart.recalculate()` never called.",
    "WC306": "A new function is structurally identical to an existing one. "
    "Example: a new `_slug(s)` that copies `text.slugify(s)` line for line.",
    "WC307": "A new function has the same name and arity as an existing project function elsewhere. "
    "Example: a second `format_money(amount)` in views.py while utils.format_money exists.",
    "WC401": "A new function's body is only `pass`, `...`, a docstring or `raise NotImplementedError` and it is not "
    "abstract. Example: `def refund(order): pass`.",
    "WC402": "New comments or docstrings show the work was left unfinished or faked: TODO, 'in a real "
    "implementation', 'for simplicity', 'placeholder', 'mock data', '... existing code ...'.",
    "WC403": "The change weakens tests: deletes a test, adds skip/xfail, or removes assertions. "
    "Example: adding `@pytest.mark.skip` to the failing test.",
    "WC404": "Library code checks whether it runs under a test, a classic way to fake a passing test. "
    "Example: `if os.environ.get('PYTEST_CURRENT_TEST'): return 42`.",
    "WC501": "A new name breaks the naming style the project consistently uses for that kind of symbol. "
    "Example: `def getUser()` in a snake_case codebase.",
    "WC502": "New `print()` in library code of a project that logs. Example: `print('saved')` instead of `logger.info`.",
    "WC503": "New bare `except:` in a project that never uses them.",
    "WC504": "A relative import where the project uses absolute imports, or the reverse.",
    "WC505": "A new module has no paired test file where the project pairs every module with `test_<module>.py`.",
    "WC506": "A new public function has no docstring where the project documents nearly all of them (off by default).",
    "WC507": "A new public function is not type-annotated where the project annotates nearly all of them "
    "(off by default).",
    "WC601": "The agent's report claims work the change does not show. Example: 'Added tests for `parse_date`' "
    "when no test file changed, or 'Created `utils/retry.py`' when no such file is in the diff. Checked only when a "
    "report is given (`--report`, or the transcript in the Claude Code Stop hook).",
    "WC602": "The agent's report is contradicted by the evidence. Example: 'All tests pass' when no test command ran "
    "in the session, or the last run after the final edit failed; 'No breaking changes' while a changed signature "
    "breaks untouched callers (WC202/WC203).",
}


def match_any(path: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, g) for g in globs)


@dataclass
class Config:
    root: Path
    source_roots: list[str] = field(default_factory=list)  # empty = auto-detect
    exclude: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE))
    entry_globs: list[str] = field(default_factory=lambda: list(DEFAULT_ENTRY_GLOBS))
    test_globs: list[str] = field(default_factory=lambda: list(DEFAULT_TEST_GLOBS))
    disable: set[str] = field(default_factory=set)
    enable: set[str] = field(default_factory=set)
    severity: dict[str, Severity] = field(default_factory=dict)
    fail_on: Severity = Severity.ERROR
    min_confidence: float = 0.8  # how consistent a convention must be before drift is reported
    min_support: int = 8  # how many examples a convention needs before it is trusted
    decorated_is_wired: bool = True  # a decorator usually registers a function somewhere
    known_packages: set[str] = field(default_factory=set)  # import names to always accept
    max_file_bytes: int = 1_500_000

    def is_excluded(self, rel: str) -> bool:
        return match_any(rel, self.exclude)

    def is_test(self, rel: str) -> bool:
        return match_any(rel, self.test_globs)

    def is_entry(self, rel: str) -> bool:
        return match_any(rel, self.entry_globs)

    def rule_enabled(self, rule: str) -> bool:
        name = ALL_RULES.get(rule, "")
        if rule in self.disable or name in self.disable:
            return False
        if rule in DEFAULT_OFF:
            return rule in self.enable or name in self.enable
        return True


def _rule_key(value: object) -> str:
    text = str(value).strip()
    return text.upper() if text.upper().startswith("WC") else text
def _apply(self, data: dict[str, Any]) -> None:
    if "disable" in data:
        val = data["disable"]
        if isinstance(val, str):
            raise ValueError("disable must be a list of strings")
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError("disable must be a list of strings")
        self.disable = set(val)

    if "exclude" in data:
        val = data["exclude"]
        if isinstance(val, int) or isinstance(val, float):
            raise ValueError("exclude must be a list of strings")
        if isinstance(val, str):
            raise ValueError("exclude must be a list of strings")
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError("exclude must be a list of strings")
        self.exclude.extend(val)

    if "source_roots" in data:
        val = data["source_roots"]
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError("source_roots must be a list of strings")
        self.source_roots = [Path(p) for p in val]

    if "entry_points" in data:
        val = data["entry_points"]
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError("entry_points must be a list of strings")
        self.entry_points = val

    if "tests" in data:
        val = data["tests"]
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError("tests must be a list of strings")
        self.tests = val

    if "known_packages" in data:
        val = data["known_packages"]
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError("known_packages must be a list of strings")
        self.known_packages = set(val)

    if "decorated_is_wired" in data:
        val = data["decorated_is_wired"]
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError("decorated_is_wired must be a list of strings")
        self.decorated_is_wired = val

    if "severity" in data:
        val = data["severity"]
        if not isinstance(val, dict):
            raise ValueError("severity must be a dictionary")
        for k, v in val.items():
            if not isinstance(k, str):
                raise ValueError("severity keys must be rule codes as strings")
            if isinstance(v, str):
                try:
                    self.severity[k] = Severity(v.lower())
                except ValueError:
                    raise ValueError(f"unknown severity level: {v}")
            elif isinstance(v, Severity):
                self.severity[k] = v
            else:
                raise ValueError(f"severity value must be a Severity or string, got {type(v).__name__}")


def load_config(root: Path, *, staged: bool = False) -> Config:
    cfg = Config(root=root)
    dedicated = root / ".wirecheck.toml"
    pyproject = root / "pyproject.toml"
    texts: dict[str, str] = {}
    if staged:
        from .gitdiff import StagedTree

        tree = StagedTree.load(root, dedicated.name, pyproject.name)
        texts = tree.read([dedicated.name, pyproject.name])

    def exists(path: Path) -> bool:
        return path.name in texts if staged else path.is_file()

    def read(path: Path) -> str:
        return texts[path.name] if staged else path.read_text(encoding="utf-8-sig")

    if exists(dedicated):
        try:
            _apply(cfg, tomllib.loads(read(dedicated)))
        except (tomllib.TOMLDecodeError, ValueError, OSError) as exc:
            raise SystemExit(f"wirecheck: could not read configuration file {dedicated.name}: {exc}") from exc
    elif exists(pyproject):
        try:
            data = tomllib.loads(read(pyproject))
        except (tomllib.TOMLDecodeError, ValueError, OSError) as exc:
            # The project's own pyproject.toml is not ours to reject: warn and use the defaults.
            print(f"wirecheck: ignoring pyproject.toml, which is not valid TOML ({exc})", file=sys.stderr)
            return cfg
        try:
            _apply(cfg, data.get("tool", {}).get("wirecheck", {}))
        except ValueError as exc:
            raise SystemExit(f"wirecheck: invalid [tool.wirecheck] settings: {exc}") from exc
    return cfg
