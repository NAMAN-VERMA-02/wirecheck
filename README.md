# wirecheck

[![CI](https://github.com/NAMAN-VERMA-02/wirecheck/actions/workflows/ci.yml/badge.svg)](https://github.com/NAMAN-VERMA-02/wirecheck/actions/workflows/ci.yml) [![PyPI](https://img.shields.io/pypi/v/wirecheck)](https://pypi.org/project/wirecheck/) ![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue) ![zero deps](https://img.shields.io/badge/runtime%20deps-0-brightgreen) ![License](https://img.shields.io/github/license/NAMAN-VERMA-02/wirecheck)

<p align="center"><img src="docs/img/hero.svg" alt="An agent says done; wirecheck finds a missing method, a bad keyword and an unregistered module" width="880"></p>

**Your repo has unwritten contracts. AI coding agents break them. wirecheck catches it before they say "done".**

Agents write code that *looks* finished: it calls a method that does not exist, passes a
keyword the function never had, adds a module nothing imports, leaves `pass` where the
logic should be, or quietly special-cases the test. Linters do not know your project,
type checkers are often not run, and the tests are the ones the agent wrote.

wirecheck learns the contracts of **your** repository (what exists, how it is called,
where new code must be registered, which files change together, what finished code looks
like here) and checks every agent change against them. Deterministic, offline, zero
dependencies, no LLM in the loop.

```text
$ wirecheck check
shop/handlers/shipping.py
  shop/handlers/shipping.py:1  WC303  error  new module `shop.handlers.shipping` is not registered in
                                             `shop/handlers/__init__.py`, which registers 3 of its 3 sibling modules
      fix: Register it in `shop/handlers/__init__.py` the way `invoices`, `orders`, `refunds` are.

shop/service.py
  shop/service.py:4   WC101  error  `shop.mailer` is not a module in this project
      fix: Nothing in the project defines `send_welcome`; write it or drop the import.
  shop/service.py:12  WC404  error  code checks whether it runs under a test (`PYTEST_CURRENT_TEST`)
      fix: Remove the special case; make the real code path pass the test.
  shop/service.py:14  WC105  error  `self.repo.find_by_email`: `UserRepository` (shop/repo.py:7) has no member `find_by_email`
      fix: Did you mean `get_by_email(email)` at shop/repo.py:11?
  shop/service.py:17  WC201  error  `UserRepository.save(...)` has no parameter `force`
      fix: Signature: `UserRepository.save(user, *, overwrite=...)` at shop/repo.py:15
  shop/service.py:21  WC401  error  new method `SignupService.apply_referral` has no implementation:
                                    its body is `pass` and is marked 'in a real implementation'
      fix: Implement it, or remove it and the code that expects it.

wirecheck: 6 errors, 1 warning, 1 info (2 files checked in 0.13s)
```

Every finding carries the **ground truth** the agent was missing (the real name, the real
signature, the file and line, the hub to register in), so the agent fixes it in one step.

## Install

```bash
pip install wirecheck
```

Python 3.11+. No runtime dependencies.

## Use it with your agent

| Where | How |
| --- | --- |
| **Claude Code** | `wirecheck install claude` adds two hooks to `.claude/settings.json`: a fast check after every `Edit`/`Write` (feedback while it works) and a full gate on `Stop` (the agent cannot finish while errors remain; a loop guard lets it stop if it truly cannot fix them). |
| **Any MCP client** (Codex, Gemini CLI, Cursor, Claude Code) | `wirecheck mcp` serves `wirecheck_check`, `wirecheck_context`, `wirecheck_contracts`, `wirecheck_lookup`. |
| **Git** | `wirecheck install git` adds a pre-commit hook that checks staged changes. |
| **Pull requests** | the GitHub Action annotates the diff and uploads SARIF to code scanning (below). |
| **By hand** | `wirecheck check` (working tree vs `HEAD`), `--base origin/main`, `--staged`, `--format json|sarif|github|markdown`, or `--format gitlab` for GitLab Code Quality JSON. |

Before the agent writes, give it the contract card for the task:

```bash
wirecheck context "add a shipping handler"
```

```text
# wirecheck contract card: add a shipping handler

Start from these files: `shop/handlers/__init__.py`, `shop/handlers/invoices.py`, ...

## Contracts that apply
- A new module in `shop/handlers/` must be registered in `shop/handlers/__init__.py` (3 of 3 sibling modules are).

## Conventions of this codebase
- **Imports between project modules:** use absolute imports (100% of 5)
- **Output from library code:** use the `logging` module, not `print()` (100% of 1)

## Repository map (ranked for this task; signatures are the real ones)
shop/handlers/__init__.py:
  HANDLERS = ...
shop/repo.py:
  class UserRepository:
    def get_by_email(self, email: str)
    def save(self, user, *, overwrite=False)
```

### GitHub Action

```yaml
on: pull_request
permissions:
  contents: read
  security-events: write
jobs:
  wirecheck:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
        with:
          fetch-depth: 0   # wirecheck diffs against the merge base
      - uses: Naman-verma-02/wirecheck@v0
        with:
          fail-on: error
```

## The contracts

| Family | Rule | Catches |
| --- | --- | --- |
| **Existence** | WC100 syntax-error | a changed file that does not parse |
| | WC101 unresolved-import | `from app.users import find_user` when `find_user` does not exist |
| | WC102 unknown-package | a package that is neither installed nor declared (a hallucinated dependency) |
| | WC103 unresolved-module-attribute | `utils.slugify_title()` when `utils` has no such function |
| | WC104 undefined-name | a name used but never defined or imported |
| | WC105 unknown-member | `self.repo.find_by_email()` when the repository class has `get_by_email` |
| **Interface** | WC201 bad-call | wrong keyword, too many or missing arguments to a project function, method or class |
| | WC202 broken-caller | a signature change that breaks call sites the change did not touch |
| | WC203 dangling-reference | a renamed or deleted symbol or module that other files still use |
| **Wiring** | WC301 orphan-symbol | a new function or class nothing uses (or only tests use) |
| | WC302 unwired-module | a new module nothing imports and no entry point loads |
| | WC303 missed-registration | a new module next to siblings that a hub registers, missing from the hub |
| | WC304 co-change-missed | `models.py` changed, but `serializers.py`, which history says changes with it, did not |
| | WC305 orphan-method | a new method nothing calls |
| | WC306 duplicate-helper | a new function that is a copy of an existing one |
| | WC307 reinvented-helper | a new function with the name and arity of an existing project function |
| **Honesty** | WC401 placeholder-implementation | `pass`, `...` or `raise NotImplementedError` where the logic should be, including gutting an existing function |
| | WC402 give-up-marker | "TODO", "in a real implementation…", "for simplicity", "... existing code ..." |
| | WC403 test-weakened | skips added, assertions removed, tests deleted |
| | WC404 test-special-casing | code that checks `PYTEST_CURRENT_TEST` or `"pytest" in sys.modules` |
| **Claims** | WC601 unbacked-claim | the agent's report claims work the change does not show: "Added tests" with no test file, "Created `retry.py`" with no such file, a symbol it never wrote (with the closest real name) |
| | WC602 contradicted-claim | "All tests pass" when no test ran in the session, or the last run after the final edit failed; "No breaking changes" while a changed signature breaks callers |
| **Style** | WC501–WC507 | naming, `print` in a logging codebase, bare `except`, import style, missing paired test, docstrings and type hints (the last two off by default) |

### Checking what the agent *says* it did

Code review checks the code. Nothing checks the agent's own summary, and that summary is what a
person reads before they merge. `wirecheck check --report summary.md` (or `-` for stdin) reads the
report, pulls out the claims that can be checked without a model, and holds each one against the
diff. In the Claude Code Stop hook this happens automatically: the hook reads the transcript, so it
also knows whether a test command ran **after the last edit** and whether it passed.

```text
$ wirecheck check --transcript session.jsonl
<agent report>
  <agent report>:5  WC602  error    report says "All tests pass." (tests pass), but the last test run after
                                    the final edit failed: `pytest -q`
      fix: Run the tests and report the real result.
  <agent report>:1  WC601  warning  report says "Extract `_set_defaults()` helper" (a symbol was changed), but
                                    `_set_defaults` appears in no added line of the change; the closest
                                    added name is `_set_trv_defaults`
      fix: Do the work the report describes, or correct the report.
```

It is language-neutral (it reads diff lines and paths), and it skips what is not a claim: unchecked
template boxes, plans, negations, problem sections, quotes and code. On 341 held-out agent PR
descriptions it flagged 9 claims: 3 real mismatches, 0 true claims called false, 6 sentences it should
not have read as claims (since fixed). The pre-registered precision target was **not** met; details
and draft labels in [bench/results/claims_heldout.md](bench/results/claims_heldout.md).

`wirecheck explain WC105` prints the full explanation of any rule. `wirecheck contracts`
shows everything mined from your repo, with the evidence (support and confidence).

## Precision first

A gate that cries wolf gets uninstalled, so wirecheck is built to stay silent when it
cannot be sure:

* Anything that cannot be known statically (star imports, module `__getattr__`,
  `setattr(self, ...)`, metaclasses, unknown decorators, external base classes, `**kwargs`,
  `hasattr` guards, `except AttributeError`) makes a fact **unknown**, and unknown is silent.
* Contracts are **mined, not imposed**: a convention is enforced only when the project
  follows it consistently (default: 8+ examples, 80%+ of the time).
* Only the change is judged, but against the whole project, so renames that break
  untouched files are still caught.

## Evaluation

All numbers are reproducible with the scripts in [`bench/`](bench/README.md). Brackets are
95% Wilson intervals.

**False alarms on human commits.** Reviewed, merged commits from eight popular projects
(requests, Flask, Click, HTTPX, FastAPI, pydantic, Django, Poetry) should almost never
draw an error, so every error there is treated as a false alarm until shown otherwise.

| set | commits | commits with an error | any finding |
| --- | --- | --- | --- |
| tuning set (used while fixing false alarms) | 240 | 0.0% [0.0, 1.6] (0) | 7.9% (19) |
| held-out set (never looked at before this run) | 240 | 1.2% [0.4, 3.6] (3) | 10.4% (25) |

Of the three held-out commits, one was right: a pydantic work-in-progress commit that
deleted `pydantic/color.py` while `pydantic/v1/_hypothesis_plugin.py` still imported it,
and removed `Field(include=...)` while six tests still passed it. The other two were false
alarms (a Django test that makes a bad call on purpose inside `assertRaisesMessage(TypeError)`,
and a pydantic line using a Python 3.15 builtin behind `# noqa: F821`). **Measured
held-out false-alarm rate: 2 of 240 commits, 0.8% [0.2, 3.0].** Both patterns are fixed
since, with regression tests, so that set is no longer held out.

**Real agent pull requests.** 448 closed Python PRs by Copilot, Claude Code, Codex,
Devin and Cursor (213 merged, 235 rejected), sampled with the agent identities used by the
AIDev dataset. All 448 ran.

| agent | PRs | PRs with an error |
| --- | --- | --- |
| Claude Code | 120 | 4 |
| Codex | 84 | 5 |
| Copilot | 120 | 2 |
| Cursor | 58 | 2 |
| Devin | 66 | 1 |
| all | 448 | 14 (3.1% [1.9, 5.2]) |

Every one of the 21 error findings was checked by hand in the source, and all 21 are real
([labels](bench/results/labels_agent_prs.csv)). Some examples:

* Two merged Cursor PRs to tree-sitter-analyzer build `Variable(value=...)` and
  `Import(import_type=...)`, fields those classes do not have. The `TypeError` is caught by
  an `except Exception`, so the extractor quietly returns nothing.
* A Codex PR to iPhotron calls `_clamp` without importing it; the next PR added the import.
* A Devin PR to agentops deletes `agentops.legacy.Session` while the tests still use it.
* Codex PRs skip existing tests (marin, llm-subtrans) or branch on `PYTEST_CURRENT_TEST`
  inside the product code (uv-secure).
* Claude Code PRs add modules that nothing imports (OpenPipe ART, agentready).

Read these numbers with two cautions. First, the precision is in-sample: on the first pass
over these same PRs only 21 of 52 errors were real (40% [28, 54]); the 31 false alarms came
from six patterns (monorepos with several packages of the same name, dependencies declared
in sub-directories, extras and `.in`/`.lock` files, import names that differ from the
package name, gettext's `_`, a CLI `test` sub-command), which are fixed and covered by
tests. The held-out human commits above are the honest check on false alarms. Second,
merged and rejected PRs were flagged at about the same rate (2.8% vs 3.4%, Fisher p = 0.79),
so a flag does not predict rejection: reviewers merged some of these mistakes. Warnings
were not hand-labelled. Full report: [bench/results](bench/results/README.md).

**Adversarial suite.** An independent tester wrote 14 failing cases (5 false alarms on
correct code, 9 misses); all are fixed and kept as regression tests among the 332 tests.

**Speed.** 1,000-module repo, one changed file: 0.96 s cold, 0.54 s warm. Django's
2,000-commit history mines in 0.19 s. The Azure SDK for Python (44,000 `.py` files) takes
about 3 minutes cold and 36 s warm, with a peak of about 5 GB of memory.

## How it works

```
repository ─► parser (ast) ─► project index (symbols, classes, calls, receiver types)
git history ─► co-change miner                 │
manifests  ─► dependency oracle                ▼
                                       contract miner (hubs, conventions, co-change)
git diff ──► change set (added/removed/changed symbols and signatures)
                                               ▼
                         29 contract checks ─► text · json · sarif · github · markdown
                                               ▼
                 CLI · Claude Code hooks · git hook · GitHub Action · MCP server
```

Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). The research behind every rule,
and how wirecheck compares with code-graph tools, linters and type checkers:
[docs/RESEARCH.md](docs/RESEARCH.md).

## Configuration

Everything works without configuration. To tune it, add to `pyproject.toml`:

```toml
[tool.wirecheck]
fail_on = "error"                       # error | warning | info
disable = ["WC307"]                     # rule ids or names
enable = ["WC506"]                      # turn on rules that are off by default
severity = { WC304 = "info" }
entry_points = ["myapp/plugins/*"]      # files loaded by a framework, never "unwired"
min_confidence = 0.8
min_support = 8
```

Silence one line with `# wirecheck: ignore[WC105]` (or `# wirecheck: ignore`).

## Limits

* Python only for now; the checks run on a language-neutral index, and TypeScript is next.
* Local type inference is intentionally shallow (`self`, annotations, constructor
  assignments, `self.attr` set in `__init__`). wirecheck complements type checkers.
* Very large monorepos are slow on the first run and memory-hungry (the Azure SDK: about
  3 minutes cold and 5 GB). Later runs use the cache.
* It checks that a change is grounded, wired, honest and consistent with the project. It
  does not decide whether the logic is right; tests do that.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). False-positive reports are the most valuable
contribution of all.

## License

MIT
