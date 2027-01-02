# Internal interfaces (contract between work streams)

All modules live in `src/wirecheck/`. Python 3.11+, standard library only at runtime.
Tests use pytest; style is ruff (`python3 -m ruff check src tests`, `python3 -m ruff format`).

## Modules

| Module | What it does |
| --- | --- |
| `index.py` | Project index: every module, class and callable, and who references what. |
| `checks/` | The contract checks; each rule judges a change against the project's mined contracts. |
| `conventions.py` | Mines the project's own conventions, with evidence. |
| `deps.py` | Which third-party import names the project legitimately has. |
| `config.py` | `[tool.wirecheck]` in `pyproject.toml` or a `.wirecheck.toml`; `ALL_RULES` and `RULE_DOCS` live here. |
| `engine.py` | The public engine: mine the repository's contracts and judge a change against them. |
| `model.py` | Core data model: what wirecheck knows about a project. |
| `pyparse.py` | Python source extraction built on the standard library `ast` module. |
| `pyfacts.py` | Turns AST nodes into the facts the contract checks need. |
| `notebook.py` | Jupyter notebooks as one Python module, with the way back to cell and line. |
| `tsparse.py` | TypeScript and JavaScript source extraction, behind an optional extra. |
| `tsresolve.py` | Module resolution facts for the TypeScript and JavaScript front end. |
| `gitdiff.py` | What changed: added lines per file, new, deleted and renamed files, and the base version. |
| `history.py` | Co-change contracts mined from version history. |
| `report.py` | Reporters: text, JSON, SARIF, GitHub annotations, GitLab Code Quality, JUnit and Markdown. |
| `cli.py` | The `wirecheck` command line. |
| `hooks.py` | Agent and git integrations: Claude Code, Gemini CLI and Cursor hooks and their installers. |
| `mcp_server.py` | A dependency-free MCP server over stdio (JSON-RPC 2.0, one JSON message per line). |
| `repomap.py` | Context builder: a short, task-specific "contract card" for an agent, before it writes. |
| `claims.py` | Claim verification: does the agent's own report match what it actually did? |
| `trust.py` | Can you trust "done"? Answered from the Claude Code logs already on this machine. |
| `trend.py` | Has your agent changed? The trust report's logs, counted by week and by model. |
| `demo.py` | A two-pass, offline demonstration using the real checker and a throwaway repository. |
| `__main__.py` | `python -m wirecheck`. |

`bench/` at the repository root holds the evaluation harness and its study scripts.

## engine.py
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
    claim_verdicts: list[claims.Verdict] | None = None   # WC6xx results, None when no report was checked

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
    report: str | None = None,          # the agent's own summary, checked for claims (WC6xx)
    transcript: str | Path | None = None,  # a Claude Code JSONL transcript; its final message is the report
    include_contracts: bool = True,     # False skips mining on a clean or non-Python diff
    report_path: str | Path | None = None,
) -> CheckResult: ...

FAST_RULES: set[str]   # rule ids cheap and local enough for a per-edit hook
def mine_contracts(root: Path, config: Config | None = None,
                   use_cache: bool = True) -> tuple[ProjectIndex, Conventions]: ...
```
Rule ids and names live in `config.ALL_RULES` (dict id -> name) and `config.RULE_DOCS` (id -> one-paragraph explanation with an example) so `wirecheck explain WC105` can print them.
`failed()` takes a `Severity`; the CLI's `never` is handled in `cli.failed()`, which returns `False` before any threshold is compared.

## gitdiff.py / history.py (History)
```python
# gitdiff.py (exists; extend)
def collect_changes(root: Path, base: str | None, only_python: bool = True, *, staged: bool = False,
                    paths: list[str] | None = None) -> ChangeSet: ...

@dataclass
class ChangeSet:
    base: str | None
    added_lines: dict[str, set[int]]        # path -> added line numbers; a new file maps to every line
    new_files: set[str]
    deleted_files: set[str]
    deleted_other: dict[str, str]           # deleted or renamed-away non-Python file: old path -> new path
    renamed_from: dict[str, str]            # new path -> old path
    base_sources: dict[str, str | None]     # path at base (None = absent)
    current_sources: dict[str, str]         # staged mode: path -> index content
    root: Path | None                       # repository top level the paths are relative to
    staged: bool
    touched: set[str]                       # all file types, including both sides of renames

    @property
    def changed_files(self) -> list[str]: ...      # sorted paths that are not notebooks
    @property
    def changed_notebooks(self) -> list[str]: ...  # sorted notebook paths
    def removed_paths(self) -> set[str]: ...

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
    file_commits: dict[str, int]           # path -> commits that changed it
    head: str | None
    commits_skipped: int                   # commits dropped for touching too many files
    from_cache: bool

    def partners(self, path: str, min_support: int = 3, min_confidence: float = 0.8) -> list[CoChangeRule]: ...

def mine_history(root: Path, max_commits: int = 2000, max_files_per_commit: int = 30,
                 include: Callable[[str], bool] | None = None, use_cache: bool = True) -> History: ...
```

## report.py (Integrations)
```python
FORMATS = ("text", "json", "sarif", "github", "markdown", "gitlab", "junit")
def render(result: CheckResult, fmt: str = "text", *, color: bool = False) -> str: ...
def claude_stop_payload(result: CheckResult, fail_on: Severity | str = Severity.ERROR) -> dict | None: ...
    # None = allow stop; else {"decision": "block", "reason": "..."} per Claude Code Stop hook protocol
def claude_post_tool_payload(result: CheckResult) -> dict | None: ...
    # feedback after an Edit/Write per Claude Code PostToolUse hook protocol
```

## Finding (model.py, exists)
`Finding(rule, severity, path, line, message, hint="", symbol="")`, in a notebook also `cell` and `cell_line`; `Severity.ERROR|WARNING|INFO` with `.rank` 3/2/1. `cell_label` gives the "cell N, line M" form used in reports.
