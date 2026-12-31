# Internal interfaces (contract between work streams)

All modules live in `src/wirecheck/`. Python 3.11+, standard library only at runtime.
Tests use pytest; style is ruff (`python3 -m ruff check src tests`, `python3 -m ruff format`).

## Owners
| Stream | Owns (create/edit only these) |
| --- | --- |
| Core engine | `index.py`, `checks.py` (may split into `checks/`), `conventions.py`, `deps.py`, `config.py`, `engine.py`, `tests/test_index.py`, `tests/test_checks*.py`, `tests/test_conventions.py`, `tests/test_deps.py`, `tests/test_config.py`, `tests/test_engine.py`, `tests/fixtures/` |
| Integrations | `report.py`, `cli.py`, `hooks.py`, `mcp_server.py`, `repomap.py`, `__main__.py`, `action.yml` (repo root), `tests/test_report.py`, `tests/test_cli.py`, `tests/test_hooks.py`, `tests/test_mcp.py`, `tests/test_repomap.py` |
| History | `gitdiff.py`, `history.py`, `tests/test_gitdiff.py`, `tests/test_history.py` |
| Evaluation | `bench/` only |
| Already done | `model.py`, `pyparse.py`, `pyfacts.py` (read-only for everyone; report needed changes instead of editing) |

## engine.py (Core engine)
```python
@dataclass
class CheckResult:
    root: Path
    base: str | None            # resolved base revision, None = everything new
    findings: list[Finding]     # sorted by (path, line, rule)
    files_checked: list[str]    # repo-relative paths of changed .py and .ipynb files
    duration_s: float
    stats: dict                 # free-form counters (modules indexed, cache hits, ...)
    contracts: Conventions      # mined contracts used for this run

    def failed(self, fail_on: Severity) -> bool: ...   # any finding with rank >= fail_on.rank
    def counts(self) -> dict[str, int]: ...            # {"error": n, "warning": n, "info": n}

def run_check(
    root: Path,
    base: str | None = None,        # None: HEAD if the repo has commits, else everything is new
    *,
    staged: bool = False,           # compare the index (staged changes) with HEAD
    paths: list[str] | None = None, # restrict the change set to these repo-relative paths
    files: list[str] | None = None, # no git: treat these files as entirely new
    rules: set[str] | None = None,  # run only these rule ids (e.g. the fast per-file subset)
    config: Config | None = None,
    use_cache: bool = True,
) -> CheckResult: ...

FAST_RULES: set[str]   # rule ids cheap and local enough for a per-edit hook
def mine_contracts(root: Path, config: Config | None = None) -> tuple[ProjectIndex, Conventions]: ...
```
Rule ids and names live in `config.ALL_RULES` (dict id -> name) and `config.RULE_DOCS` (id -> one-paragraph explanation with an example) so `wirecheck explain WC105` can print them.

## gitdiff.py / history.py (History)
```python
# gitdiff.py (exists; extend)
def collect_changes(root: Path, base: str | None, only_python: bool = True, *, staged: bool = False,
                    paths: list[str] | None = None) -> ChangeSet: ...
# ChangeSet also gains: removed_paths(), and keeps added_lines/new_files/deleted_files/renamed_from/base_sources

# history.py (new)
@dataclass
class CoChangeRule:
    antecedent: str      # repo-relative path
    consequent: str      # repo-relative path
    support: int         # commits containing both
    confidence: float    # support / commits containing antecedent

@dataclass
class History:
    commits_used: int
    rules: dict[str, list[CoChangeRule]]   # antecedent -> rules sorted by confidence desc
    def partners(self, path: str, min_support: int = 3, min_confidence: float = 0.8) -> list[CoChangeRule]: ...

def mine_history(root: Path, max_commits: int = 2000, max_files_per_commit: int = 30,
                 include: Callable[[str], bool] | None = None, use_cache: bool = True) -> History: ...
```

## report.py (Integrations)
```python
FORMATS = ("text", "json", "sarif", "github", "markdown")
def render(result: CheckResult, fmt: str = "text", *, color: bool = False) -> str: ...
def claude_stop_payload(result: CheckResult, fail_on: Severity) -> dict | None: ...
    # None = allow stop; else {"decision": "block", "reason": "..."} per Claude Code Stop hook protocol
def claude_post_tool_payload(result: CheckResult) -> dict | None: ...
    # feedback after an Edit/Write per Claude Code PostToolUse hook protocol
```

## Finding (model.py, exists)
`Finding(rule, severity, path, line, message, hint, symbol)`, in a notebook also `cell` and `cell_line`; `Severity.ERROR|WARNING|INFO` with `.rank`.
