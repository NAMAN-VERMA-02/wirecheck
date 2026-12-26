# wirecheck

[![CI](https://github.com/NAMAN-VERMA-02/wirecheck/actions/workflows/ci.yml/badge.svg)](https://github.com/NAMAN-VERMA-02/wirecheck/actions/workflows/ci.yml) [![PyPI](https://img.shields.io/pypi/v/wirecheck)](https://pypi.org/project/wirecheck/) ![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue) ![zero deps](https://img.shields.io/badge/runtime%20deps-0-brightgreen) ![License](https://img.shields.io/github/license/NAMAN-VERMA-02/wirecheck)

**Your AI coding agent says "Done. All tests pass." wirecheck checks if that is true.**

<p align="center"><img src="https://raw.githubusercontent.com/NAMAN-VERMA-02/wirecheck/main/docs/img/demo.gif" alt="Terminal demo. The agent said it was done. wirecheck check reports two errors: a call to find_by_email, which does not exist, with the hint get_by_email, and a test that is now skipped. After the fix the same command reports no findings." width="880"></p>

<p align="center"><sub>Real output of wirecheck 0.5.0 on a small example repo with two planted mistakes.</sub></p>

It finds calls to code that does not exist, callers that a change broke, new files that nothing uses, and tests that
were skipped or never run. It works on Python repos: as a hook in your coding agent, in Git, or on pull requests.

No model calls, no API key, no dependencies. Your code is parsed, never executed.

## 🚀 Start here

| You want to | Run |
| --- | --- |
| watch it catch a mistake | `uvx wirecheck demo` |
| know how often your agent really tested its work | `uvx wirecheck` |
| check your uncommitted changes | `uvx wirecheck check` |
| stop Claude Code from finishing with errors | `pip install wirecheck`, then `wirecheck install claude` |

Python 3.11+ and Git.

## 🔍 What it catches

<p align="center"><img src="https://raw.githubusercontent.com/NAMAN-VERMA-02/wirecheck/main/docs/img/hero.svg" alt="Four wires run from the code an agent wrote to the repository. All four are broken: a method that does not exist, a wrong keyword, a module nobody registered, a failed test run. After the fixes every wire is connected." width="880"></p>

The new code is compared with the whole project, including files that the agent never opened.

| The agent | wirecheck says |
| --- | --- |
| calls `repo.find_by_email()`, which does not exist | did you mean `get_by_email(email)` at `shop/repo.py:11`? |
| changes a function and forgets its callers | which calls in other files are broken now |
| adds a fourth handler and does not register it | `handlers/__init__.py` registers the other three |
| leaves `pass` where the logic should be | the method has no implementation |
| skips a test, or checks for pytest in real code | the test was weakened, or the code special-cases it |
| reports "All tests pass" | whether a test ran after the last edit, and how it ended |

<details>
<summary><b>See an excerpt of check output</b></summary>

The excerpt below omits two findings for brevity; a real check reports all findings.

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

</details>

<details>
<summary><b>I already run ruff and pyright. Do I need this?</b></summary>

Keep them. They overlap on undefined names and bad calls in typed code. These need the diff, the
repo's habits or the agent's own report, which a linter does not look at:

| wirecheck asks | Rule |
| --- | --- |
| Three handlers are registered in `__init__.py`. Why not the fourth? | WC303 |
| Does anything import this new module? | WC302 |
| Did the agent skip or gut an existing test to get to green? | WC403 |
| Is there code that behaves differently under pytest? | WC404 |
| Did the tests run **after** the last edit, and did all of them run? | WC601, WC602 |

</details>

## 🧪 Can you trust "done"?

`uvx wirecheck` reads the Claude Code logs already on your machine. Nothing leaves it.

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

<details>
<summary><b>The same answer in your status bar</b></summary>

```bash
wirecheck install statusline
```

```text
✓ tests passed after the last edit
~ 3 code files changed, no test run since
✗ 3 code files changed, nothing run since
✗ the last test run failed
```

</details>

<details>
<summary><b>Does the agent look at its own work?</b></summary>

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

</details>

<details>
<summary><b>Has your agent changed? <code>wirecheck trend</code></b></summary>

The same logs, week by week and model by model: how often a test had passed when the agent stopped, how often it
looked at its own diff, how many times it read or searched per code edit, how often it ran only part of the
suite, and how often it piped a test into `tail` or `grep`, which loses the exit status. A change is listed only
when five sessions stand on each side of it. It never says why: your tasks change too.

</details>

### When the agent says "All tests pass"

The Claude Code hook compares the claim with what ran in the session.

| What happened | Verdict | Effect |
| --- | --- | --- |
| Tests passed after the last code edit | `backed` | none |
| Tests passed, then the code changed again | `unbacked` | warning |
| Only `pytest -k one` or a single test file ran | `unbacked` | warning |
| The output says `1 failed`, even if `\| tail` hid the exit code | `contradicted` | blocks |
| No test command ran at all | `contradicted` | blocks |
| A subagent, an unknown script or cut-off output | `unknown` | none |

It sees one session log. An edit made in your editor or a custom wrapper can escape it.
Other claims ("added tests", "created `retry.py`", "no breaking changes") are checked against the diff with
`wirecheck check --report summary.md`.

## 🔌 Use it with

| Where | How |
| --- | --- |
| **Claude Code, Gemini CLI, Cursor** | `wirecheck install claude`, `gemini` or `cursor`: a fast check after every edit, and a full one before the agent stops, also of what it has committed. Cursor is asked to fix the errors only once. |
| **Codex and other MCP clients** | `wirecheck mcp`: four tools (check, context, contracts, lookup) |
| **Git** | `wirecheck install git`, or the pre-commit framework (below): checks what you commit |
| **Pull requests** | the GitHub Action (below): marks the lines and uploads SARIF |
| **By hand** | `wirecheck check` with common selection and output options such as `--staged`, `--base origin/main`, `--select WC101,WC102`, `--ignore WC304`, or `--format json\|sarif\|github\|gitlab\|junit\|markdown` |

A loop guard lets the agent stop when it truly cannot fix an error.

`wirecheck uninstall` with `claude`, `gemini`, `cursor`, `statusline` or `git` removes what `install` wrote and leaves the rest as it was. For git it also puts back the hook that was replaced.

<details>
<summary><b>pre-commit</b></summary>

Add this to `.pre-commit-config.yaml` in your repository:

```yaml
repos:
  - repo: https://github.com/NAMAN-VERMA-02/wirecheck
    rev: v0.5.0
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
      - uses: NAMAN-VERMA-02/wirecheck@v0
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
| **Interface** | [WC201 bad-call](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC201.md) | wrong keyword, too many or missing arguments to a project function, method or class |
| | [WC202 broken-caller](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC202.md) | a signature change that breaks call sites the change did not touch |
| | [WC203 dangling-reference](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC203.md) | a renamed or deleted symbol or module that other files still use |
| **Wiring** | [WC301 orphan-symbol](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC301.md) | a new function or class nothing uses (or only tests use) |
| | [WC302 unwired-module](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC302.md) | a new module nothing imports and no entry point loads |
| | [WC303 missed-registration](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC303.md) | a new module next to siblings that a hub registers, missing from the hub |
| | [WC304 co-change-missed](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC304.md) | `models.py` changed, but `serializers.py`, which history says changes with it, did not |
| | [WC305 orphan-method](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC305.md) | a new method nothing calls |
| | [WC306 duplicate-helper](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC306.md) | a new function that is a copy of an existing one |
| | [WC307 reinvented-helper](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC307.md) | a new function with the name and arity of an existing project function |
| **Honesty** | [WC401 placeholder-implementation](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC401.md) | `pass`, `...` or `raise NotImplementedError` where the logic should be, including gutting an existing function |
| | [WC402 give-up-marker](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC402.md) | "TODO", "in a real implementation…", "for simplicity", "... existing code ..." |
| | [WC403 test-weakened](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC403.md) | skips added, assertions removed, tests deleted |
| | [WC404 test-special-casing](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC404.md) | code that checks `PYTEST_CURRENT_TEST` or `"pytest" in sys.modules` |
| **Claims** | WC601 unbacked-claim | the agent's report claims work the change does not show: "Added tests" with no test file, "Created `retry.py`" with no such file, a symbol it never wrote (with the closest real name) |
| | WC602 contradicted-claim | "All tests pass" when no test ran in the session, or the last run after the final edit failed; "No breaking changes" while a changed signature breaks callers |
| **Style** | [WC501 naming-drift](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC501.md) | a new name that breaks the naming style the project uses |
| | [WC502 print-in-logging-codebase](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC502.md) | `print()` in library code where the project logs |
| | [WC503 bare-except-drift](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC503.md) | a bare `except:` where the project catches named exceptions |
| | [WC504 import-style-drift](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC504.md) | a relative import where the project uses absolute imports, or the reverse |
| | [WC505 missing-test](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC505.md) | a new module with no paired test file where the project pairs them |
| | [WC506 docstring-drift](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC506.md) | a new public function with no docstring where the project documents them (off by default) |
| | [WC507 type-hint-drift](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules/WC507.md) | a new public function with no type hints where the project annotates them (off by default) |

</details>

`wirecheck explain WC105` explains one rule. `wirecheck contracts` shows what was learned from your repo, with
the evidence.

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

<p align="center"><img src="https://raw.githubusercontent.com/NAMAN-VERMA-02/wirecheck/main/docs/img/how.svg" alt="The project code, the Git history and the dependency files give the rules of the repository. The change and the agent's report are checked against them by 29 checks. Results go to agent hooks, the command line, a GitHub Action and an MCP server." width="880"></p>

More: [architecture](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/ARCHITECTURE.md), [related work](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/RESEARCH.md).

<details>
<summary><b>Configuration</b></summary>

Everything works without configuration. To tune it, add to `pyproject.toml`:

```toml
[tool.wirecheck]
fail_on = "error"                       # error | warning | info | never
disable = ["WC307"]                     # rule ids or names
enable = ["WC506"]                      # turn on rules that are off by default
severity = { WC304 = "info" }
entry_points = ["myapp/plugins/*"]      # files loaded by a framework, never "unwired"
min_confidence = 0.8
min_support = 8
source_roots = ["src"]                  # folders holding top level packages; leave out to detect them
exclude = ["generated/*"]               # paths to skip entirely
tests = ["spec/*"]                      # extra paths to treat as tests
decorated_is_wired = true               # a decorated function counts as registered; set false to report it
known_packages = ["mycompany_lib"]      # import names to always accept, for WC102
```

`exclude`, `entry_points` and `tests` add to the built in defaults. They do
not replace them, so the usual folders such as `.venv` and `tests` stay
covered when you add your own.

The agent hooks and the GitHub Action use the settings from **before** the change, so a change cannot switch its own
check off. They say so when the settings differ. New settings count there once they are committed or merged. A plain
`wirecheck check` uses them at once; `--settings-from-base` gives it the strict behaviour too.

Silence one line with `# wirecheck: ignore[WC105]` (or `# wirecheck: ignore`). Put `# wirecheck: ignore-file`
before the first statement to silence the whole file, or name the rules with `# wirecheck: ignore-file[WC105]`.
The brackets take rule ids and names, such as `ignore[unknown-member]`.

</details>

## 🚧 Limits

* Python only for now. TypeScript is next: [the design](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/TYPESCRIPT.md).
* It does not decide whether the logic is right. Tests do that.
* It is no wall against an agent that wants to cheat. An agent with a shell can also edit its own hook settings. The
  hooks are there for honest mistakes, the check on the pull request is harder to get around.
* It does not replace a type checker. Types are followed only in simple cases.
* The hooks notice an agent's commits only when it edited a file with its edit tool first. After a pull, merge or
  rebase they check only what is not committed yet, so that other people's work never blocks the agent.
* The trust report and `trend` read Claude Code logs only. They know that a test ran, not whether it covers the
  change, and they cannot see tests you ran yourself.
* Very large monorepos are slow on the first run. The Azure SDK took about 3 minutes and 5 GB; memory use was
  lowered since then, but that repo has not been measured again.

## 💬 Feedback

Using wirecheck on your own project?

- **It flagged correct code?** [Report the false alarm](https://github.com/NAMAN-VERMA-02/wirecheck/issues/new?template=false_positive.md). This helps the most.
- **Anything else?** Tell us [in the feedback thread](https://github.com/NAMAN-VERMA-02/wirecheck/discussions/60) what worked, what was confusing, and what would make you keep using it.

If wirecheck caught a real mistake in your repo, a star helps other people find it.

## 🤝 Contributing

Small, clear issues are waiting: [good first issues](https://github.com/NAMAN-VERMA-02/wirecheck/issues?q=is%3Aissue+state%3Aopen+label%3A%22good+first+issue%22+no%3Aassignee).
Comment on one and it is yours. [CONTRIBUTING.md](https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/CONTRIBUTING.md) has the setup.

These people have code in wirecheck. Thank you.

<a href="https://github.com/HarshitSaini111"><img src="https://github.com/HarshitSaini111.png?size=96" width="44" height="44" alt="HarshitSaini111" title="HarshitSaini111"></a>
<a href="https://github.com/Chandan-yad"><img src="https://github.com/Chandan-yad.png?size=96" width="44" height="44" alt="Chandan-yad" title="Chandan-yad"></a>
<a href="https://github.com/A3GlS"><img src="https://github.com/A3GlS.png?size=96" width="44" height="44" alt="A3GlS" title="A3GlS"></a>
<a href="https://github.com/Pybsama"><img src="https://github.com/Pybsama.png?size=96" width="44" height="44" alt="Pybsama" title="Pybsama"></a>
<a href="https://github.com/YanCrespilho"><img src="https://github.com/YanCrespilho.png?size=96" width="44" height="44" alt="YanCrespilho" title="YanCrespilho"></a>
<a href="https://github.com/maxlongartist"><img src="https://github.com/maxlongartist.png?size=96" width="44" height="44" alt="maxlongartist" title="maxlongartist"></a>
<a href="https://github.com/bhumika-231206"><img src="https://github.com/bhumika-231206.png?size=96" width="44" height="44" alt="bhumika-231206" title="bhumika-231206"></a>
<a href="https://github.com/ShashankS1011"><img src="https://github.com/ShashankS1011.png?size=96" width="44" height="44" alt="ShashankS1011" title="ShashankS1011"></a>
<a href="https://github.com/agebreakco-prog"><img src="https://github.com/agebreakco-prog.png?size=96" width="44" height="44" alt="agebreakco-prog" title="agebreakco-prog"></a>
<a href="https://github.com/shoubhitroy-create"><img src="https://github.com/shoubhitroy-create.png?size=96" width="44" height="44" alt="shoubhitroy-create" title="shoubhitroy-create"></a>
<a href="https://github.com/M-Nabeegh"><img src="https://github.com/M-Nabeegh.png?size=96" width="44" height="44" alt="M-Nabeegh" title="M-Nabeegh"></a>
<a href="https://github.com/s0um1kx"><img src="https://github.com/s0um1kx.png?size=96" width="44" height="44" alt="s0um1kx" title="s0um1kx"></a>
<a href="https://github.com/Vuap12"><img src="https://github.com/Vuap12.png?size=96" width="44" height="44" alt="Vuap12" title="Vuap12"></a>
<a href="https://github.com/2000gautammehta-cell"><img src="https://github.com/2000gautammehta-cell.png?size=96" width="44" height="44" alt="2000gautammehta-cell" title="2000gautammehta-cell"></a>
<a href="https://github.com/ds0008"><img src="https://github.com/ds0008.png?size=96" width="44" height="44" alt="ds0008" title="ds0008"></a>
<a href="https://github.com/blazze-dev"><img src="https://github.com/blazze-dev.png?size=96" width="44" height="44" alt="blazze-dev" title="blazze-dev"></a>
<a href="https://github.com/Falconspy6015"><img src="https://github.com/Falconspy6015.png?size=96" width="44" height="44" alt="Falconspy6015" title="Falconspy6015"></a>
<a href="https://github.com/zakehowell"><img src="https://github.com/zakehowell.png?size=96" width="44" height="44" alt="zakehowell" title="zakehowell"></a>
<a href="https://github.com/osamaPY"><img src="https://github.com/osamaPY.png?size=96" width="44" height="44" alt="osamaPY" title="osamaPY"></a>
<a href="https://github.com/MhDTam"><img src="https://github.com/MhDTam.png?size=96" width="44" height="44" alt="MhDTam" title="MhDTam"></a>
<a href="https://github.com/llnzfr"><img src="https://github.com/llnzfr.png?size=96" width="44" height="44" alt="llnzfr" title="llnzfr"></a>
<a href="https://github.com/KaranDev316"><img src="https://github.com/KaranDev316.png?size=96" width="44" height="44" alt="KaranDev316" title="KaranDev316"></a>
<a href="https://github.com/IamWasee"><img src="https://github.com/IamWasee.png?size=96" width="44" height="44" alt="IamWasee" title="IamWasee"></a>
<a href="https://github.com/Ashwani219"><img src="https://github.com/Ashwani219.png?size=96" width="44" height="44" alt="Ashwani219" title="Ashwani219"></a>
<a href="https://github.com/Anshieee"><img src="https://github.com/Anshieee.png?size=96" width="44" height="44" alt="Anshieee" title="Anshieee"></a>
<a href="https://github.com/moaedsamer"><img src="https://github.com/moaedsamer.png?size=96" width="44" height="44" alt="moaedsamer" title="moaedsamer"></a>
<a href="https://github.com/lw-liuwang"><img src="https://github.com/lw-liuwang.png?size=96" width="44" height="44" alt="lw-liuwang" title="lw-liuwang"></a>

## License

MIT
