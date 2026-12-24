# wirecheck

[![CI](https://github.com/NAMAN-VERMA-02/wirecheck/actions/workflows/ci.yml/badge.svg)](https://github.com/NAMAN-VERMA-02/wirecheck/actions/workflows/ci.yml) [![PyPI](https://img.shields.io/pypi/v/wirecheck)](https://pypi.org/project/wirecheck/) ![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue) ![zero deps](https://img.shields.io/badge/runtime%20deps-0-brightgreen) ![License](https://img.shields.io/github/license/NAMAN-VERMA-02/wirecheck)

<p align="center"><img src="https://raw.githubusercontent.com/NAMAN-VERMA-02/wirecheck/main/docs/img/hero.svg" alt="An agent says done; wirecheck finds a missing method, a bad keyword and an unregistered module" width="880"></p>

**Your coding agent says "Done. All tests pass." wirecheck checks whether that is true, and whether the new code is connected to the rest of the repo.**

It compares the change with your whole project: calls to methods that do not exist, callers broken in
files the agent never opened, new modules nobody registered, stubs left as `pass`, tests that never ran.
In Claude Code it runs as a hook, so the agent has to fix the errors before it can stop.

No model calls, no API key, no runtime dependencies. Your code is parsed, never executed.

## 🚀 Can you trust "done"?

```bash
uvx wirecheck
```

No setup: it reads the Claude Code logs already on your machine, and nothing leaves it.

```text
Can you trust "done"?  100 sessions, 2026-11-25 to 2026-12-23

  Your agent changed code and stopped 235 times.

  █████████                  87   37%  a test passed after the last edit
  ██                         19    8%  nothing was run after the last edit
  ████████                   77   33%  the code, a build or a linter ran, but no test
  █████                      49   21%  something ran, unclear if it tested the change
                              3    1%  the last test run failed
```

It says what was run, not whether the agent was honest. A one-line change may need no test. When the log
does not settle it, it says `unclear`.

### In your status bar

```bash
pip install wirecheck
wirecheck install statusline
```

```text
✓ tests passed after the last edit
~ 3 code files changed, no test run since
✗ 3 code files changed, nothing run since
✗ the last test run failed
```

### 🧪 Does it look at its own work?

[A study of 143,209 agent runs and 117 models](https://arxiv.org/abs/2611.17440) counted how often an agent runs
`git diff`, `git status` or `git show` after its last edit. For Opus 4.8 in Claude Code: **12.7%** of runs at low
effort, **66.8%** at xhigh. The report ends with your own numbers:

```text
  model              effort  stops  saw its own diff  test passed
  opus-5-5           medium    178               42%          39%
  opus-5-6           xhigh      24               62%          21%
  opus-5-5           xhigh      13               69%          23%
```

Change `/effort` for a day and run it again.

### 📈 Has your agent changed?

```bash
wirecheck trend
```

The same logs, week by week and model by model: how often a test had passed when the agent stopped, how often it
looked at its own diff, how many times it read or searched per code edit, how often it ran only part of the
suite, and how often it piped a test into `tail` or `grep`, which loses the exit status. A change is listed only
when five sessions stand on each side of it. It never says why: your tasks change too.

## 🔍 Check the change itself

```bash
pip install wirecheck
wirecheck check             # in your repo: checks uncommitted changes
wirecheck install claude    # optional: run it on every Claude Code edit and stop
```

Python 3.11+ and Git.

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

Exit code `0` means clean, `1` means findings at or above your threshold, `2` means a usage error.

### Do I need this if I run ruff and pyright?

Keep them. They overlap on undefined names and bad calls in typed code. These need the diff, the
repo's habits or the agent's own report, which a linter does not look at:

| wirecheck asks | Rule |
| --- | --- |
| Three handlers are registered in `__init__.py`. Why not the fourth? | WC303 |
| Does anything import this new module? | WC302 |
| Did the agent skip or gut an existing test to get to green? | WC403 |
| Is there code that behaves differently under pytest? | WC404 |
| Did the tests run **after** the last edit, and did all of them run? | WC601, WC602 |

## ✅ "All tests pass"

The Claude Code hook reads the session log and compares the claim with what ran.

| What happened | Verdict | Effect |
| --- | --- | --- |
| Tests passed after the last code edit | `backed` | none |
| Tests passed, then the code changed again | `unbacked` | warning |
| Only `pytest -k one` or a single test file ran | `unbacked` | warning |
| The output says `1 failed`, even if `\| tail` hid the exit code | `contradicted` | blocks |
| No test command ran at all | `contradicted` | blocks |
| A subagent, an unknown script or cut-off output | `unknown` | none |

It sees one session log. An edit made in your editor or a custom wrapper can escape it.
Other claims ("added tests", "created `retry.py`", "no breaking changes") are checked against the diff:

```bash
wirecheck check --report summary.md
```

## 🔌 Use it with

| Where | How |
| --- | --- |
| **Claude Code** | `wirecheck install claude` adds two hooks to `.claude/settings.json`: a fast check after every `Edit`/`Write` (feedback while it works) and a full gate on `Stop` (the agent cannot finish while errors remain; a loop guard lets it stop if it truly cannot fix them). |
| **Gemini CLI** | `wirecheck install gemini` adds two hooks to `.gemini/settings.json`: a fast check after every `write_file`/`replace` (feedback while it works) and a full gate on `AfterAgent` (the agent cannot finish while errors remain; a loop guard lets it stop if it truly cannot fix them). |
| **Cursor** | `wirecheck install cursor` adds two hooks to `.cursor/hooks.json`: a fast check on `afterFileEdit` and a full gate on `stop` (one automatic followup message is sent while errors remain, so the agent gets one chance to fix them before it stops). |
| **Any MCP client** (Codex, Gemini CLI, Cursor, Claude Code) | `wirecheck mcp` serves `wirecheck_check`, `wirecheck_context`, `wirecheck_contracts`, `wirecheck_lookup`. |
| **Git** | `wirecheck install git` adds a pre-commit hook that checks staged changes. |
| **pre-commit** | Add the `wirecheck` hook from this repository to `.pre-commit-config.yaml` (below); it runs `wirecheck check --staged` once on the whole staged change. |
| **Pull requests** | the GitHub Action annotates the diff and uploads SARIF to code scanning (below). |
| **By hand** | `wirecheck check` (working tree vs `HEAD`), `--base origin/main`, `--staged`, `--select WC101,WC102` / `--ignore WC304` for one run (ids or names; `--select` also runs rules that are off by default), `--format json|sarif|github|markdown`, or `--format gitlab` for GitLab Code Quality JSON. |

<details>
<summary><b>pre-commit</b></summary>

Add this to `.pre-commit-config.yaml` in your repository:

```yaml
repos:
  - repo: https://github.com/NAMAN-VERMA-02/wirecheck
    rev: v0.3.0
    hooks:
      - id: wirecheck
```

Then install the hook:

```bash
pre-commit install
```

- pre-commit runs wirecheck in its own environment. A package that your project does not declare is a WC102 error there: declare it, or add it to `known_packages`.
- The hook checks staged changes only. `pre-commit run --all-files` in CI checks nothing, so use the GitHub Action (below) for pull requests.

</details>

<details>
<summary><b>GitHub Action</b></summary>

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

</details>

<details>
<summary><b>Give the agent the contracts before it writes</b></summary>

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

</details>

## 📋 All rules

<details>
<summary><b>29 rules in 6 families</b></summary>

| Family | Rule | Catches |
| --- | --- | --- |
| **Existence** | [WC100 syntax-error](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC100.md) | a changed file that does not parse |
| | [WC101 unresolved-import](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC101.md) | `from app.users import find_user` when `find_user` does not exist |
| | [WC102 unknown-package](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC102.md) | a package that is neither installed nor declared (a hallucinated dependency) |
| | [WC103 unresolved-module-attribute](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC103.md) | `utils.slugify_title()` when `utils` has no such function |
| | [WC104 undefined-name](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC104.md) | a name used but never defined or imported |
| | [WC105 unknown-member](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC105.md) | `self.repo.find_by_email()` when the repository class has `get_by_email` |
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

</details>

`wirecheck explain` and `wirecheck explain --list` show each rule's ID, name, default
severity and whether it is enabled by default. A finding can have a lower severity
when the evidence is weaker, and project settings can override the defaults.
Use `wirecheck explain WC105` or
`wirecheck explain unknown-member` for the full explanation of one rule.
`wirecheck contracts` shows everything mined from your repo, with the evidence
(support and confidence).

## 📊 Numbers

| Question | Result |
| --- | --- |
| False alarms on 240 held-out human commits (Django, FastAPI, pydantic and others) | 2 commits, 0.8% [0.2, 3.0] |
| Agent pull requests with at least one error | 14 of 448 |
| Were those errors real? | 21 of 21, but only after fixing 31 false alarms found on the same PRs |
| Precision target for claims in PR descriptions | **not met**: 3 real of 9 flags on 341 PRs |
| Speed, 1,000 modules, one changed file | 0.96 s cold, 0.54 s warm |

Labels were made by the author, not by an independent reviewer. Method, intervals and failures:
[docs/EVALUATION.md](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/EVALUATION.md).

When wirecheck cannot be sure (star imports, `__getattr__`, metaclasses, `**kwargs`, unknown
decorators), it stays silent.

## ⚙️ How it works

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

Details: [docs/ARCHITECTURE.md](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/ARCHITECTURE.md). Related work: [docs/RESEARCH.md](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/RESEARCH.md).

<details>
<summary><b>Configuration</b></summary>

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

</details>

## 🚧 Limits

* The trust report and `trend` read Claude Code logs only. They know that a test ran, not whether it covers the
  change, and they cannot see tests you ran yourself.
* Python only for now; the checks run on a language-neutral index, and TypeScript is next.
* Local type inference is intentionally shallow (`self`, annotations, constructor
  assignments, `self.attr` set in `__init__`). wirecheck complements type checkers.
* Very large monorepos are slow on the first run and memory-hungry (the Azure SDK: about
  3 minutes cold and 5 GB). Later runs use the cache.
* It checks that a change is grounded, wired, honest and consistent with the project. It
  does not decide whether the logic is right; tests do that.

## 🤝 Contributing

See [CONTRIBUTING.md](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/CONTRIBUTING.md). False-positive reports are the most valuable
contribution of all.

Thanks to the people whose pull requests are in wirecheck:
[@HarshitSaini111](https://github.com/HarshitSaini111), [@Chandan-yad](https://github.com/Chandan-yad),
[@A3GlS](https://github.com/A3GlS), [@Pybsama](https://github.com/Pybsama) and
[@YanCrespilho](https://github.com/YanCrespilho).

## License

MIT
