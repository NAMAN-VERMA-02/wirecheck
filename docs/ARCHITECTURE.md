# wirecheck architecture

> Every codebase runs on unwritten contracts: which functions exist and how they are
> called, where new modules must be registered, which files always change together,
> what "finished" code looks like here. Humans learn them over months. Coding agents
> never learn them, so they break them. **wirecheck mines those contracts from the
> repository and its history, hands them to the agent before it writes, and holds the
> agent's change to them before it can call the work done.**

The research behind every decision is in [RESEARCH.md](RESEARCH.md); the build order is
in [PLAN.md](PLAN.md).

## 1. The failure model

Studies of LLM code in real repositories, and of agent pull requests on GitHub, point at
five ways an agent's change fails a project even when it "looks right":

| Contract family | What the agent gets wrong | Example |
| --- | --- | --- |
| **Existence** | uses a module, function, method, attribute or package that does not exist | `self.repo.find_by_email(...)` when the repository class has `get_by_email` |
| **Interface** | calls real code with the wrong arguments, or changes a signature and leaves callers behind | `create_user(email, role="admin")` when `create_user` has no `role` |
| **Wiring** | writes code that nothing connects to: an unregistered handler, an unimported module, a helper that duplicates an existing one, a model changed without its serializer | new `routers/billing.py` not included in `routers/__init__.py` |
| **Honesty** | stops early and hides it: `pass`, `TODO`, "in a real implementation…", a skipped or weakened test, a special case for the test | `if os.environ.get("PYTEST_CURRENT_TEST"): return expected` |
| **Style** | ignores local conventions, so the code reads as foreign ("slop") | `print()` in a codebase that logs everywhere |

The first four are correctness and integration problems that linters, type checkers and
test suites routinely miss in agent workflows: linters do not know the project's
registration points or history, type checkers are often not run (or the code is
untyped), and tests only cover what the agent chose to test. Style is the smallest
problem and the one existing linters already partly cover, so it is optional here.

## 2. Design principles

| Principle | Consequence |
| --- | --- |
| **Deterministic verdicts** | No LLM decides pass or fail. LLM judges are weak verifiers of agent claims (best AUROC 0.65 in arXiv 2606.09863). Same input, same answer. |
| **Mine, don't impose** | Every contract is learned from this repository, with its support and confidence shown. Nothing is enforced that the project does not itself follow. |
| **Judge the change, see the whole** | Findings are anchored to what the change did, but evaluated against the whole project, so a rename that breaks an untouched file is still caught. |
| **Unknown is not wrong** | Star imports, `__getattr__`, dynamic imports, metaclasses, `**kwargs` and untyped receivers make a fact unknowable. Unknown produces silence, never a guess. |
| **Every finding carries the fix** | A finding states the ground truth the agent lacked: the real name, the real signature, the file and line, the hub to register in. An agent can fix it in one step. |
| **Fast enough for every edit** | Content-hash cache and per-file checks keep the post-edit check well under a second on large repositories. |
| **Zero dependencies, zero execution** | Python standard library only. Project code is parsed, never imported or run. Caches are JSON, never pickle. |

## 3. System overview

```
                     ┌────────────────────────── repository ───────────────────────────┐
                     │  source files        git history          dependency manifests  │
                     └──────┬───────────────────┬──────────────────────────┬────────────┘
                            ▼                   ▼                          ▼
                    ┌───────────────┐   ┌────────────────┐        ┌────────────────┐
                    │ A. parser     │   │ D2. history    │        │ E. dependency  │
                    │ (ast, 1 pass) │   │ miner (git log)│        │ oracle         │
                    └───────┬───────┘   └───────┬────────┘        └───────┬────────┘
                            ▼                   │                         │
                    ┌───────────────┐           │                         │
                    │ B. project    │◄──────────┘                         │
                    │ index + types │                                     │
                    └───────┬───────┘                                     │
                            ▼                                             │
                    ┌───────────────┐                                     │
                    │ F. contract   │  conventions, registration hubs,    │
                    │ miner         │  co-change rules, test pairing      │
                    └───────┬───────┘                                     │
       ┌────────────────────┼─────────────────────────┐                   │
       ▼                    ▼                         ▼                   │
 ┌───────────┐     ┌──────────────────┐     ┌───────────────────┐         │
 │ I. context│     │ D. change set    │────►│ G. contract checks│◄────────┘
 │ builder   │     │ (diff vs base)   │     │ existence·interface│
 │ (before)  │     └──────────────────┘     │ wiring·honesty·style│
 └─────┬─────┘                              └─────────┬─────────┘
       │                                              ▼
       │                                   ┌─────────────────────┐
       │                                   │ H. reporters        │
       │                                   │ text·json·sarif·gh  │
       │                                   └─────────┬───────────┘
       ▼                                             ▼
 ┌──────────────────────────────────────────────────────────────────────────────┐
 │ J/K. front ends: CLI · Claude Code hooks (PostToolUse + Stop) · git hook ·    │
 │      GitHub Action · MCP server (Codex, Gemini CLI, Cursor, Claude Code)      │
 └──────────────────────────────────────────────────────────────────────────────┘
```

## 4. Components

### A. Parser (`pyparse.py`)
One `ast` pass per file. Records:
* **Definitions** with spans, decorators, bases, docstring and annotation facts, and a
  **parameter spec** (positional names, required count, keyword-only names, `*args`,
  `**kwargs`) for call checking.
* **Class members**: methods, class attributes, annotated fields (dataclass, NamedTuple,
  enum members), instance attributes assigned through `self.x = ...` in any method,
  and flags that make membership unknowable (`__getattr__`, `__getattribute__`,
  `__slots__` with dynamic values, metaclass, external bases).
* **Imports** (absolute and resolved relative) with `try:` and `TYPE_CHECKING` flags.
* **Call sites**: callee as written, positional count, keyword names, star-argument flags.
* **Typed member accesses**: `receiver.attr` where the receiver's class is known locally
  from `self`, a parameter annotation, an assignment from a constructor call (also
  `dep or Mailer()` and `Mailer() if x else dep` when the branches agree), or a
  `self.attr` whose type was set in `__init__` or declared on the class. Accesses probed
  with `hasattr`/`getattr(x, "a", default)` in the same scope, or made inside
  `try: ... except AttributeError` / `contextlib.suppress(AttributeError)`, are unknown. This light,
  local inference is what lets wirecheck catch method-level hallucinations without a
  type checker.
* **Honesty facts**: stub bodies (`pass`, `...`, `raise NotImplementedError` outside
  abstract or protocol code), give-up markers in comments and strings, test skip
  markers, assertion counts per test, and test-environment special cases in source.
* **Style facts**, string references, dynamic-dispatch hints, inline suppressions, and a
  structural fingerprint per function body (identifiers and constants normalised).

### B. Project index (`index.py`)
* File discovery through git (`.gitignore` honoured, untracked files included).
* Path → module mapping with automatic source-root detection (`src/`, `lib/`, every
  directory with its own pyproject/setup that holds a package, as in monorepos, and the
  parent of a package imported by its bare name). Files whose path is not a module name
  (`scripts/build-docs.py`) are indexed as unimportable scripts: existence, interface and
  honesty rules check them, wiring rules ignore them.
* Symbol table, class table with resolved inheritance inside the project, reverse
  references, importers.
* A three-valued answer to "does `X` exist on `Y`": yes, no, or unknown.
* JSON cache keyed by content hash, path, module name and test classification.
* Staged checks read regular files listed by `git ls-files --stage` through batched
  `git cat-file` requests. The index supplies Python source, config references, dependency
  manifests and rule settings even for files outside a path filter. Python packages installed
  in the running environment and Git's ignore rules still inform uncertain imports.
* CLI and hook checks can skip building this index when the Git diff contains no Python
  changes or deletions. Report verification still runs on the cross-language diff.

### B2. Notebooks (`notebook.py`)
* A changed `.ipynb` file becomes one module: its code cells joined, with a map from each line to the cell, the line in
  the cell and the line in the JSON file. Findings and ignore comments work on that map.
* Magics and shell lines are taken out. A cell in another language (`%%bash`) or one that does not parse is skipped alone.
* Added lines come from comparing the code of the base version with the code now. Git's added lines count JSON, where
  a line gets a comma when another one follows, and `nbstripout` makes git count a different file than the one on disk.
* A notebook that writes a `.py` file (`%%writefile`) or runs `git clone` is not judged: its imports may find that code.
* Cells run in any order, so names belong to the whole notebook. `is_sure(name)` tells whether an imported name can only
  mean that import. WC103 skips the others.
* Only rules that ask for `changed_notebooks()` see notebooks, for now WC101 and WC103. They are not part of the index.

### C. Configuration (`config.py`)
`[tool.wirecheck]` or `.wirecheck.toml`: source roots, extra entry points, rule selection
and severities, thresholds, `fail_on`.

### D. Change set (`gitdiff.py`) and D2. history miner (`history.py`)
* `git diff -U0 -M <base>` → added lines, new, deleted and renamed files; untracked files
  are new; `--staged` mode for pre-commit; merge base for pull requests.
* The base revision of every changed file is parsed in memory, so wirecheck knows exactly
  which symbols and signatures were **added, removed or changed**.
* The history miner reads `git log --name-only` (last 2,000 commits by default), drops
  commits that touch more than 30 files (merges and mass reformatting, as ROSE does), and
  mines file-level **co-change rules** `A ⇒ B` with support and confidence.

### E. Dependency oracle (`deps.py`)
Standard library, project packages, declared dependencies (PEP 621, Poetry, PDM, uv,
dependency groups, requirements files, setup.cfg, setup.py, Pipfile, conda, Pixi), installed
distributions, and an import-name ↔ distribution alias table.

### F. Contract miner (`conventions.py`)
Each mined contract has `(value, support, confidence)` and is enforced only above
`min_support` and `min_confidence`:
* registration hubs (a module that imports at least 80% of its sibling modules),
* co-change rules from history,
* test pairing (`x.py` ↔ `test_x.py`),
* logging vs `print`, bare `except`, ignored errors, import style, naming per kind, docstrings, type hints.

`wirecheck contracts` prints all of them with their evidence.

### G. Contract checks (`checks/`)

**Existence (WC1xx)**

| Rule | Default | Fires when |
| --- | --- | --- |
| WC100 syntax-error | error | a changed file does not parse (info when it did not parse before the change either) |
| WC101 unresolved-import | error | `from project.mod import X` where `X` does not exist; `import project.missing`; `mock.patch("project.mod.X")` |
| WC102 unknown-package | error | a third-party import that is not stdlib, not declared, not installed (warning if installed but undeclared) |
| WC103 unresolved-module-attribute | error | `mod.X` where `mod` is a project module without `X` |
| WC104 undefined-name | error | a name used in new code that no visible scope binds and that is not a builtin |
| WC105 unknown-member | error | `self.x`, `obj.x` or `self.dep.x` where the receiver's project class (with its project bases) has no such method or attribute, `super().x` where the only base class has none, or `obj.x = ...` on a property with no setter |

**Interface (WC2xx)**

| Rule | Default | Fires when |
| --- | --- | --- |
| WC201 bad-call | error | a new call to a project function, method or class passes an unknown keyword, too many positional arguments, or misses a required one |
| WC202 broken-caller | error | a changed signature, or a change to or from `async def`, makes an existing, unchanged call site invalid |
| WC203 dangling-reference | error | a symbol removed or renamed by the change is still imported or called somewhere else, or listed in the `__all__` of its module |

**Wiring (WC3xx)**

| Rule | Default | Fires when |
| --- | --- | --- |
| WC301 orphan-symbol | warning | a new top-level function or class nothing uses (info if only tests use it) |
| WC302 unwired-module | error | a new module nothing imports and no entry point, config file or dynamic loader reaches |
| WC303 missed-registration | error | a new module beside siblings that a hub registers, missing from the hub |
| WC304 co-change-missed | warning | the change touches `A`, history says `A ⇒ B` with high confidence, and `B` is untouched |
| WC305 orphan-method | info | a new method whose name is used nowhere |
| WC306 duplicate-helper | warning | a new function structurally identical to an existing one |
| WC307 reinvented-helper | info | a new function with the name and arity of an existing project function elsewhere |

**Honesty (WC4xx)**

| Rule | Default | Fires when |
| --- | --- | --- |
| WC401 placeholder-implementation | error | a new non-abstract function whose body is only `pass`, `...`, a docstring, or `raise NotImplementedError`, or an existing one the change gutted to such a body; a real body (5 or more statements) that became a single `return` of a constant is a warning |
| WC402 give-up-marker | warning | new comments or strings such as `TODO`, `FIXME`, "in a real implementation", "for simplicity", "placeholder", "mock data" |
| WC403 test-weakened | error | the change adds a skip or xfail (also via `pytestmark`), removes assertions from a test, or deletes a test function; a new test without an assertion is info, one that hides a test with the same name is a warning |
| WC404 test-special-casing | error | new library code that branches on being under test (`PYTEST_CURRENT_TEST`, `"pytest" in sys.modules`, …) |

**Style (WC5xx, optional)**

| Rule | Default | Fires when |
| --- | --- | --- |
| WC501 naming-drift | warning | a new name breaks the mined naming style for its kind |
| WC502 print-in-logging-codebase | warning | new `print()` in library code of a project that logs |
| WC503 bare-except-drift | warning | new bare `except:`, or broad `except` that does nothing, where the project avoids them |
| WC504 import-style-drift | info | relative vs absolute import against the project's habit |
| WC505 missing-test | warning | a new module without its paired test where the project pairs them |
| WC506 docstring-drift | off | new public function without a docstring where the project documents |
| WC507 type-hint-drift | off | new public function without annotations where the project annotates |

**Claims (WC6xx)**

`claims.py` extracts statements about changed files, names, tests, documentation and
compatibility. The engine checks them against the diff, WC202/WC203 results and the last
task of an optional Claude Code transcript. Tool results are matched by ID. A missing
result or incomplete log leaves the test outcome unknown. A failed edit is discarded.
With Git available, only the final diff supplies evidence for changed code.

| Rule | Default | Fires when |
| --- | --- | --- |
| WC601 unbacked-claim | warning | the expected change is absent or the most recent test, ruff or mypy run predates an edit |
| WC602 contradicted-claim | error | the report conflicts with a test, ruff or mypy result, a task with no recognized run of them, a broken caller or a new package in a requirements file |

`CheckResult.claim_verdicts` carries the evidence for each claim. Text, Markdown and
JSON expose those verdicts independently of the findings that set the exit code.

**Trust report (`trust.py`)**

Reads the local Claude Code logs line by line and keeps one small state: what ran since the last code edit. Each
command is split into simple commands, and each program is a known test runner, named like a test, the changed code
or a build, harmless (`cat`, `git`), or unknown. "Nothing was run" needs every program to be harmless; an unknown
one gives `unclear`. Commands that were denied never ran. Answers to calls that do not matter, mostly file reads,
are skipped before decoding, which is most of a log.

### H. Reporters (`report.py`)
`text` (grouped, each finding with its ground-truth fix), `json`, `sarif` 2.1.0 (GitHub
code scanning), `github` (workflow annotations), `markdown` (PR comment), and the
Claude Code hook protocol. Exit code 1 when any finding reaches `fail_on`.

### I. Context builder (`repomap.py`)
Before the agent writes: a **contract card** for the task. It contains the contracts
that apply to the files the task will touch (registration hubs, co-change partners,
conventions), and a task-ranked repository map: personalised PageRank over the module
graph, seeded by words of the task and by changed files, rendered as signatures under a
token budget. Short and specific on purpose: accuracy falls as context grows (Chroma,
"Context Rot", 2025), and structure-aware retrieval beats chunk retrieval for
repository code (HYDRA, arXiv 2602.11671).

### J. CLI (`cli.py`)
`demo`, `check`, `context`, `map`, `contracts`, `explain [rule] [--list]`, `install`, `hook`, `mcp`.

### K. Integrations
* **Claude Code**: `PostToolUse` hook after `Edit`/`Write` runs the fast per-file checks
  (existence, interface, honesty) and feeds findings back immediately; `Stop` hook runs
  the full gate and blocks "done" with the findings as the reason, honouring
  `stop_hook_active` so it can never loop forever.
* **Git**: pre-commit hook on staged changes.
* **GitHub Action**: checks a pull request against its base, uploads SARIF, annotates
  lines; aimed at maintainers receiving agent pull requests.
* **MCP server**: `wirecheck_check`, `wirecheck_context`, `wirecheck_contracts`,
  `wirecheck_lookup` for any MCP client (Codex, Gemini CLI, Cursor, Claude Code).

### L. Evaluation (`bench/`)
1. **Real agent pull requests**: Python PRs authored by Codex, Devin, Copilot, Cursor and
   Claude Code (sampled via the AIDev dataset, CC-BY-4.0, and GitHub search). Each PR is
   checked out at its base, wirecheck runs on the PR diff, and flag rates are compared
   between merged and rejected PRs; a random sample of findings is hand-labelled for
   precision.
2. **False-alarm rate** on recent human commits of popular Python projects.
3. **Speed** on a large repository, cold and warm cache.

## 5. Extending to other languages
Checks consume the index, never the AST. A new language needs a parser that fills the
same model (`Module`, `Symbol`, `ClassInfo`, `Call`, `MemberAccess`, honesty facts).
TypeScript via tree-sitter is the next planned backend.

## 6. Known limits
* Dynamic Python (runtime attribute injection, string-built imports) is reported as
  unknown and stays silent; projects can declare extra entry points in config.
* Local type inference is deliberately shallow: annotations, constructor assignments,
  `self` and `self.attr`. Deeper inference belongs to type checkers, which wirecheck
  complements rather than replaces.
* wirecheck checks whether the change is grounded, wired, honest and in keeping with the
  project. It does not judge whether the logic is right; tests do that.
