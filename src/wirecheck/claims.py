"""Claim verification: does the agent's own report match what it actually did?

Agents finish with a report ("Added tests for `parse_date`, updated the README, all tests
pass"). This module reads that report, pulls out the claims that can be checked without a
model, and checks each one against evidence:

* the diff (added and removed lines per file), from git or from a PR's patches;
* the agent's transcript, when there is one: which files its tools edited, and whether a
  test command, ruff or mypy ran after the last edit and passed.

It is language-neutral: it looks at diff lines and paths, not at Python syntax.

Precision comes first, as everywhere in wirecheck. A sentence is only a claim when it is
stated as done work about this change: unchecked template boxes, plans ("will add"),
negations ("no tests were added"), problem descriptions and quotes are skipped, and only
the object of the verb is checked ("Added retries to `fetch`" checks nothing about `fetch`).
"""

from __future__ import annotations

import ast
import contextlib
import difflib
import json
import re
import shlex
import textwrap
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .deps import _names_from_requirements, _strip_yaml_comment, normalise
from .model import Finding, Severity

UNBACKED = "WC601"
CONTRADICTED = "WC602"
MESSAGE_PATH = "<agent report>"


# ----------------------------------------------------------------- evidence
@dataclass
class FileDiff:
    path: str
    status: str = "modified"  # added | removed | modified | renamed
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    old_path: str = ""  # renamed: the path before the rename
    text: str | None = None  # the whole file after the change; read for requirements files only
    overwritten: bool = False  # written as a whole, and the content before is not known


@dataclass
class TestRun:
    command: str
    ok: bool | None  # None when there is no conclusive result
    after_last_edit: bool
    partial: bool = False  # only a selected part of the suite (`-k`, one test file)


@dataclass
class CheckRun:
    tool: str  # ruff | mypy | lint (another linter) | types (another type checker) | maybe (a command that may run any)
    ok: bool | None  # None when there is no conclusive result
    after_last_edit: bool
    partial: bool = False  # only named files or selected rules


@dataclass
class GitRun:
    action: str  # commit | push
    ok: bool | None  # None when inconclusive


@dataclass
class CoverageReport:
    percent: float | None  # None: a report in a format we cannot read a total from
    after_last_edit: bool


@dataclass
class Evidence:
    files: list[FileDiff] = field(default_factory=list)
    test_runs: list[TestRun] | None = None  # None: no transcript, so unknown
    check_runs: list[CheckRun] | None = None  # linters and type checkers; None: unknown, as for tests
    coverage_reports: list[CoverageReport] | None = None  # coverage totals in the session; None: no transcript
    git_runs: list[GitRun] | None = None  # git commit/push runs; None: no transcript, so unknown
    broken_callers: list[Finding] = field(default_factory=list)  # WC202/WC203 from the engine
    truncated: bool = False  # some patches are missing (very large PR)
    known_dependencies: set[str] = field(default_factory=set)  # declared in any manifest before the change

    def added_text(self) -> str:
        return "\n".join(line for f in self.files for line in f.added)

    def removed_text(self) -> str:
        return "\n".join(line for f in self.files for line in f.removed)


def parse_patch(patch: str) -> tuple[list[str], list[str]]:
    """Added and removed lines of one file's unified-diff hunks."""
    added, removed = [], []
    for line in patch.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])
    return added, removed


_DIFF_GIT = re.compile(r"^diff --git a/(.+?) b/(.+)$")


def parse_unified_diff(text: str) -> list[FileDiff]:
    """Split `git diff` output into per-file added/removed lines."""
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    for line in text.splitlines():
        m = _DIFF_GIT.match(line)
        if m:
            cur = FileDiff(path=m.group(2))
            files.append(cur)
            continue
        if cur is None:
            continue
        if line.startswith("new file mode"):
            cur.status = "added"
        elif line.startswith("deleted file mode"):
            cur.status = "removed"
        elif line.startswith("rename from "):
            cur.status = "renamed"
            cur.old_path = line[len("rename from ") :]
        elif line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
            continue
        elif line.startswith("+"):
            cur.added.append(line[1:])
        elif line.startswith("-"):
            cur.removed.append(line[1:])
    return files


# --------------------------------------------------------------- transcript
_TEST_CMD = re.compile(
    r"(?:pytest|py\.test|(?:py|python[\d.]*)\s+-m\s+(?:pytest|unittest)|tox|nox|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test|(?:npm|pnpm)\s+(?:t|tst)|jest|vitest|mocha|go\s+test|"
    r"cargo\s+(?:test|t|nextest run)|(?:(?:py|python[\d.]*)\s+-m\s+)?nose2|"
    r"make\s+(?:test|check)|gradle\w*\s+test|mvn\w*\s+test|rspec|phpunit|ctest|"
    r"(?:python[\d.]*\s+-m\s+)?coverage\s+run\s+-m\s+(?:pytest|unittest)|"
    r"(?:dotnet|deno|swift|bazel|mix|flutter|dart|hatch)\s+test|node\s+--test)(?=\s|$)"
)
# Not a runner we know, but the words say it may run tests: `./scripts/test.sh`, `just ci`.
# Behave, AVA and Cypress are test runners whose output we do not read.
_MAYBE_TESTS = re.compile(r"test|spec|check|verify|\bci\b|\btox\b|\bnox\b|\bbehave\b|\bava\b|\bcypress\s+run\b", re.I)
# No command without one of these words can match either pattern above. Splitting a long command is slow.
_TEST_WORD = re.compile(_MAYBE_TESTS.pattern + r"|jest|mocha|phpunit|nose2|\b(?:npm|pnpm|cargo)\s+t", re.I)
# Programs that never run a test suite, whatever their arguments mention.
_NEVER_TESTS = re.compile(
    r"(?:ls|dir|cat|bat|head|tail|less|e?grep|rg|ag|find|fd|cd|pushd|popd|pwd|echo|printf|sed|awk|wc|sort|uniq|diff|"
    r"mkdir|touch|rm|cp|mv|chmod|ln|tree|stat|which|where|git|gh|curl|wget|sleep|export|set|source|true|"
    r"ruff|mypy|pyright|black|isort|flake8|pylint|eslint|prettier|tsc|wirecheck|pip3?|pipx|"
    r"(?:get|set|test|remove|new|copy|move|select|write|join)-\w+)",
    re.I,
)
# In-place edits made through the shell. Which files they touch is unknown.
_SHELL_EDIT = re.compile(
    r"\b(?:sed|perl)\s+-\w*i|\bgit\s+apply\b|\bpatch\s+-|\b(?:set|add)-content\b|\bout-file\b", re.I
)
# Commands that change files in a way that `_SHELL_EDIT` and `_written` do not tell.
_MOVES_FILES = re.compile(
    r"\bgit(?:\s+-\S+(?:\s+[^\s-]\S*)?)*\s+(?:stash\b(?!\s+(?:list|show|drop|clear))|(?:checkout|switch)\b(?!\s+-[bc]\b)|"
    r"(?:restore|reset|pull|merge|rebase|cherry-pick|revert|am|clean|rm|mv)\b)|"
    r"(?:^|[;&|(\n])\s*(?:sudo\s+)?(?:rm|mv|cp|rsync|del|(?:remove|move|copy|rename)-item)\s",
    re.I,
)
_STASH = re.compile(r"\bgit\b[^;&|\n]*\sstash\b(?!\s+(?:list|show|drop|clear|pop|apply))")
_INSTALLS = {"install", "add", "sync", "lock", "uninstall", "remove", "ci"}
_PACKAGE_MANAGERS = {"npm", "pnpm", "yarn", "bun", "uv", "poetry", "pipenv", "pdm", "cargo", "apt", "apt-get", "brew"}
_RUN_PREFIXES = {"uv", "poetry", "pipenv", "pdm", "hatch", "pixi", "rye"}
# Options whose value is the next word, before `run`, before the service, and before the command.
_COMPOSE_VALUES = {
    *("-f", "--file", "-p", "--project-name", "--profile", "--env-file", "--project-directory"),
    *("--ansi", "--parallel", "--progress"),
}
_COMPOSE_RUN_VALUES = {
    *("-e", "--env", "--env-from-file", "-l", "--label", "--name", "-p", "--publish", "--pull", "-u", "--user"),
    *("-v", "--volume", "-w", "--workdir", "--cap-add", "--cap-drop"),
}
_CONDA_RUN_VALUES = {"-n", "--name", "-p", "--prefix", "--cwd"}
_SHELL_TOOLS = {"Bash", "PowerShell"}
# Tools that can run a test suite where this transcript does not show it.
_DELEGATES = re.compile(r"^(?:Task|Agent)$|^mcp__.*(?:run|exec|shell|bash|terminal|command|test)", re.I)
# Claude Code keeps the log of each `Task`/`Agent` subagent next to the session's own log, and the hand-off's result
# names it. A subagent that runs in the background reports back later in a `<task-notification>`.
_AGENT_ID = re.compile(r"[\w-]{1,128}")
_NOTICE = re.compile(r"<task-notification>(.*?)</task-notification>", re.S)
_TASK_ID = re.compile(r"<task-id>([\w-]+)</task-id>")
_PARTIAL_OPTIONS = {"-k", "-m", "--lf", "--last-failed", "--testNamePattern", "-run", "--filter"}
_ONE_TEST_FILE = re.compile(r"::|(?:^|[/\\])(?:test_[^/\\]*|[^/\\]*_test)\.(?:py|go)$|\.(?:test|spec)\.[cm]?[jt]sx?$")
# Prose never makes a test run stale. Agents often update the README or changelog last.
_PROSE = (".md", ".rst", ".txt", ".adoc")
_TEST_FAILED = re.compile(
    r"\b[1-9]\d* (?:failed|errors?|failures?)\b|^FAILED\b|^ERROR\b|test result: FAILED|"
    r"^[ \t]*[1-9]\d* (?:fail|failing)\s*$|"  # Bun and Mocha: a line of its own, unlike a test title ending in "2 failing"
    r"\b[1-9]\d* tests? failed out of [1-9]\d*\b|"  # CTest summary
    r"^FAIL\b|^--- FAIL|^Failed!|^[#ℹ] fail [1-9]|\bAssertionError\b|\bnpm ERR!|exit code [1-9]|(?:Failures|Errors):\s*[1-9]",
    re.MULTILINE,
)
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_NO_TESTS = re.compile(r"\b(?:no tests (?:ran|found|collected)|ran 0 tests|0 passing)\b", re.I)
# pytest's closing line decides over anything printed before it, such as a linter's "3 errors fixed".
_PYTEST_SUMMARY = re.compile(
    r"^=*\s*(\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?)\b.*) in [\d.]+s", re.M
)
_JS_TOTALS = re.compile(r"^\s*Tests:?\s+(.*\b[1-9]\d* (?:passed|failed)\b.*)$", re.M)
# Cargo and Deno say "ok" for an empty run too, and Cargo prints one such line per crate.
_TEST_PASSED = re.compile(
    r"\b[1-9]\d* (?:passed|passing|successes)\b|^OK(?:\s|$)|^ok\s+(?!\| 0 passed)|^PASS\b|"
    r"test result: ok(?!\. 0 passed)|"
    r"^Tests run: [1-9]\d*, Failures: 0, Errors: 0|^BUILD SUCCESS(?:FUL)?\b|^Passed!|^[#ℹ] pass [1-9]|"
    r"^[ \t]*[1-9]\d* pass\s*$|"  # Bun summary line
    r"\b[1-9]\d* examples?, 0 failures\b|"  # RSpec summary
    r"\b100% tests passed, 0 tests failed out of [1-9]\d*\b|"  # CTest summary
    r"\bExecuted [1-9]\d* tests?, with (?:\d+ tests? skipped and )?0 failures\b",  # Swift XCTest summary
    re.MULTILINE,
)
_DRY_RUN = {"--version", "-V", "--help", "-h", "--collect-only", "--co", "--listTests", "--dry-run", "--no-run"}
_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch", "str_replace_editor"}


def _shell_words(command: str) -> list[str]:
    """Words and separators of a shell command. ValueError for quoting we cannot follow."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.escape = ""  # preserve backslashes in Windows executable paths
    return list(lexer)


def _without_wrappers(args: list[str]) -> list[str]:
    """The command that `env X=1`, `timeout 60`, `uv run` or `uvx` starts."""
    while args and (args[0] in {"env", "npx", "time", "exec", "sudo"} or re.match(r"^\w+=", args[0])):
        args = args[1:]
    if args and args[0] == "timeout":
        args = args[next((i + 1 for i, a in enumerate(args) if a[:1].isdigit()), 1) :]
    if (len(args) > 1 and args[0] in _RUN_PREFIXES and args[1] == "run") or args[:2] in (
        ["pnpm", "exec"],
        ["bundle", "exec"],
    ):
        args = args[2:]
    if len(args) > 1 and args[0] == "uvx" and args[1][:1] != "-":
        args = args[1:]
    return args


def _after_options(args: list[str], with_value: set[str]) -> list[str]:
    """What follows the leading options. `with_value` names those whose value is the next word."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "--":
            return args[i + 1 :]
        i += 2 if args[i] in with_value else 1
    return args[i:]


def _in_environment(args: list[str]) -> list[str]:
    """The command that `docker compose run SERVICE` or `conda run -n NAME` starts, or [] for anything else."""
    program = args[0].replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe") if args else ""
    if program == "conda" and args[1:2] == ["run"]:
        return _after_options(args[2:], _CONDA_RUN_VALUES)
    if program == "docker" and args[1:2] == ["compose"]:
        args = args[1:]
    elif program != "docker-compose":
        return []
    args = _after_options(args[1:], _COMPOSE_VALUES)
    # With `--entrypoint` the words after the service are arguments of another program.
    if args[:1] != ["run"] or any(a.split("=")[0] == "--entrypoint" for a in args):
        return []
    return _after_options(args[1:], _COMPOSE_RUN_VALUES)[1:]


def _test_command(command: str) -> tuple[str, bool, bool] | None:
    """(runner, known, partial) when a shell command runs tests, or may run them (known=False)."""
    if not _TEST_WORD.search(command):
        return None
    try:
        words = _shell_words(command)
    except ValueError:  # a heredoc or quoting we cannot follow
        return ("a shell command", False, False) if _MAYBE_TESTS.search(command) else None
    maybe = None
    args: list[str] = []
    for word in [*words, ";"]:
        if word.strip(";&|\n"):
            args.append(word)
            continue
        args = _without_wrappers(args)
        if len(args) > 2 and args[0] in {"bash", "sh"} and args[1] == "-c":
            inner = _test_command(args[2])  # the quoted command is one word: split it again
            if inner and inner[1]:
                return inner
            maybe, args = inner or maybe, []
        if args and not _DRY_RUN.intersection(args):
            if inside := _in_environment(args):
                inner = _test_command(shlex.join(inside))
                if inner and inner[1]:
                    return inner
            args[0] = args[0].replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe")
            line = " ".join(args)
            if match := _TEST_CMD.match(line):
                rest = line[match.end() :].split()
                partial = any(a.split("=")[0] in _PARTIAL_OPTIONS or _ONE_TEST_FILE.search(a) for a in rest)
                # Only display the runner. An environment prefix or arguments may be sensitive.
                return match.group(), True, partial
            installs = args[0] in _PACKAGE_MANAGERS and _INSTALLS.intersection(args[1:3]) or args[1:3] == ["-m", "pip"]
            if not _NEVER_TESTS.fullmatch(args[0]) and not installs and _MAYBE_TESTS.search(line):
                maybe = args[0], False, False
        args = []
    return maybe


def _test_outcome(text: str, is_error: bool, known: bool) -> bool | None:
    """Whether a run passed; None when its output does not settle it."""
    if summaries := _PYTEST_SUMMARY.findall(text):
        if any(re.search(r"\b[1-9]\d* (?:failed|errors?)\b", s) for s in summaries):
            return False
        return True if any(re.search(r"\b[1-9]\d* passed\b", s) for s in summaries) else None
    if totals := _JS_TOTALS.findall(text):  # Jest and Vitest: their own count decides, not an "ERROR" in a log line
        return not any(re.search(r"\b[1-9]\d* failed\b", t) for t in totals)
    if not known:  # its failure may have nothing to do with tests
        return None
    if _TEST_FAILED.search(text):
        return False
    if _NO_TESTS.search(text):
        return None
    if is_error:
        return False
    return True if _TEST_PASSED.search(text) else None


# Linters and type checkers. Only the output of ruff and mypy is read.
_OTHER_CHECKERS = {
    **dict.fromkeys(("flake8", "pylint", "eslint", "biome", "oxlint", "black", "isort", "prettier"), "lint"),
    **dict.fromkeys(("pyright", "basedpyright", "pyre", "pytype", "ty", "tsc", "vue-tsc"), "types"),
}
# A wrapper such as `make lint`, `pre-commit run` or `./ci.sh` may run them.
_MAYBE_CHECKS = re.compile(
    r"lint|ruff|mypy|typ(?:e|ing)|check|verify|\bci\b|quality|style|format|\bfmt\b|pre-commit|\bblack\b|\bisort\b|"
    r"^(?:make|just|task|tox|nox|invoke|poe|prek|hatch)\b|^\S+\.(?:sh|ps1|bat|cmd)\b",
    re.I,
)
# No command without one of these words can start any of them. Splitting a long command is slow.
_CHECK_WORD = re.compile(
    r"lint|ruff|mypy|typ(?:e|ing)|check|verify|quality|style|format|flake8|biome|black|isort|prettier|pyright|pyre|tsc|"
    r"\.(?:sh|ps1|bat|cmd)\b|\b(?:ci|fmt|pre-commit|make|just|task|tox|nox|invoke|poe|prek|hatch|ty)\b",
    re.I,
)
# Git hooks run linters too. Only then does the output of a commit look like this.
_HOOK_OUTPUT = re.compile(r"\.{4,}\s*\(?.*(?:Passed|Failed|Skipped)|ruff|mypy|lint", re.I)
# These choose other rules than the project does, so an error may be one that nobody asked about.
_OTHER_RULES = {
    *("--select", "--extend-select", "--ignore", "--extend-ignore", "--config", "--config-file", "--isolated"),
    *("--preview", "--strict", "--python-version", "--platform"),
}
_NAMED_FILE = re.compile(r"\.(?:pyi?|ipynb)$", re.I)
_RUFF_FIXED = re.compile(r"^Found [1-9]\d* errors? \(\d+ fixed, 0 remaining\)", re.M)
_RUFF_PASSED = re.compile(r"^All checks passed!", re.M)
_RUFF_FAILED = re.compile(
    r"^Found [1-9]\d* errors?(?:\.| \(\d+ fixed, [1-9]\d* remaining\))|"
    r"^\S.*?:\d+:\d+: (?:[A-Z]+\d{3,4}|invalid-syntax)\b|"  # cut-off output, `--output-format concise`
    r"^(?:[A-Z]+\d{3,4}|invalid-syntax)\b.*\n\s*--> ",
    re.M,
)
_MYPY_PASSED = re.compile(r"^Success: no issues found in [1-9]\d* source files?", re.M)
_MYPY_FAILED = re.compile(r"^Found [1-9]\d* errors? in \d+ files?|^\S.*?:\d+(?::\d+)?: error: .*\[[a-z-]+\]\s*$", re.M)
_NO_PYTHON_FILES = re.compile(r"No Python files found", re.I)
# Only Python code and settings change what ruff and mypy say.
_CHECKED_FILES = (".py", ".pyi", ".pyw", ".ipynb", ".toml", ".cfg", ".ini")


def _check_commands(command: str) -> dict[str, tuple[bool, bool]]:
    """{tool: (partial, other rules)} for the linters and type checkers a shell command runs, in order.

    Besides the tools of `CheckRun` there is `format`, for a `ruff format` that rewrites files, and
    `git`, for a commit or push that may start hooks.
    """
    found: dict[str, tuple[bool, bool]] = {}
    word_found = _CHECK_WORD.search(command)
    if not word_found and not re.search(r"\bgit\b", command):
        return found
    try:
        words = _shell_words(command)
    except ValueError:  # a heredoc or quoting we cannot follow
        return {"maybe" if word_found else "git": (False, False)}

    def add(tool: str, partial: bool = False, other_rules: bool = False) -> None:
        old = found.pop(tool, (False, False))  # the last run decides the order
        found[tool] = (old[0] or partial, old[1] or other_rules)

    args: list[str] = []
    for word in [*words, ";"]:
        if word.strip(";&|\n"):
            args.append(word.strip("()") or word)
            continue
        args = _without_wrappers(args)
        if args[:3] == ["uv", "tool", "run"] or args[:2] == ["pipx", "run"]:
            args = args[args.index("run") + 1 :]
        if len(args) > 2 and args[0] in {"bash", "sh"} and args[1] in {"-c", "-lc"}:
            for tool, flags in _check_commands(args[2]).items():
                add(tool, *flags)
            args = []
        if len(args) > 2 and re.fullmatch(r"(?:.*[/\\])?(?:py|python[\d.]*)(?:\.exe)?", args[0]) and args[1] == "-m":
            args = args[2:]
        if not args or _DRY_RUN.intersection(args):
            args = []
            continue
        program = args[0].replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe").split("@")[0]
        rest, line = args[1:], " ".join([program, *args[1:]])
        options = {a.split("=")[0] for a in rest}
        other_rules = bool(_OTHER_RULES & options)
        partial = other_rules or any(_NAMED_FILE.search(a) for a in rest)
        if program == "ruff":
            if "check" in rest:
                add("ruff", partial, other_rules)
            elif "format" in rest and not {"--check", "--diff"} & options:
                add("format")
                add("format:ruff format", partial, other_rules)
        elif program == "mypy":
            add("mypy", partial or bool({"-c", "-m", "-p"} & options), other_rules)
        elif program in _OTHER_CHECKERS:
            add(_OTHER_CHECKERS[program])
            if program == "black" and not {"--check", "--diff"} & options:
                add("format:black", partial, other_rules)
            elif program == "isort" and not {"--check", "--check-only", "-c", "--diff"} & options:
                add("format:isort", partial, other_rules)
        elif program == "git":
            if {"commit", "push"} & set(rest):
                add("git")
        else:
            installs = program in _PACKAGE_MANAGERS and _INSTALLS.intersection(rest[:2])
            # A plain test run is no linter, whatever its test files are called.
            tests = re.match(r"(?:pytest|py\.test|unittest)\b", program) and not re.search(r"ruff|mypy", line)
            never = _NEVER_TESTS.fullmatch(program) and not re.search(r"-exec|\$\(|`", line)  # find -exec ruff check
            if not never and not installs and not tests and _MAYBE_CHECKS.search(line):
                add("maybe")
        args = []
    return found


def _check_outcome(tool: str, text: str) -> bool | None:
    """Whether ruff or mypy was clean; None when the output does not settle it.

    The exit code is no help: it belongs to the whole command, and `| tail` hides it.
    """
    if re.search(
        rf"No module named ['\"]?{tool}\b|\b{tool}: (?:command )?not found|\b{tool}['\"]? is not recognized", text
    ):
        return False
    if tool == "ruff":
        passed, failed = _RUFF_PASSED.search(text) or _RUFF_FIXED.search(text), _RUFF_FAILED.search(text)
        if _NO_PYTHON_FILES.search(text):
            return None
    else:
        passed, failed = _MYPY_PASSED.search(text), _MYPY_FAILED.search(text)
    return None if bool(passed) == bool(failed) else bool(passed)


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_content_text(c.get("text") or c.get("content") or "") for c in content if isinstance(c, dict))
    return ""


_GIT_COMMIT_OK = re.compile(r"^\[[^\]]+\s+[0-9a-f]{7,}\]", re.M)
_GIT_FAILED = re.compile(
    r"^(?:fatal|error):|\bfailed to push\b|\bnothing to commit\b|exit code [1-9]",
    re.I | re.M,
)
_PUSH_FAILED = re.compile(
    r"^(?:fatal|error):|\bfailed to push\b|\[rejected\]|exit code [1-9]",
    re.I | re.M,
)


def _git_actions_in(command: str) -> list[str]:
    """Git actions ('commit', 'push') invoked by a shell command."""
    if "git" not in command:
        return []
    try:
        words = _shell_words(command)
    except ValueError:
        return []
    actions: list[str] = []
    args: list[str] = []
    for word in [*words, ";"]:
        if word.strip(";&|\n"):
            args.append(word)
            continue
        args = _without_wrappers(args)
        if args and not _DRY_RUN.intersection(args):
            cmd = args[0].replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe")
            if cmd == "git":
                i = 1
                while i < len(args) and args[i].startswith("-"):
                    i += 2 if args[i] in {"-C", "-c"} else 1
                if i < len(args) and args[i] in {"commit", "push"}:
                    action = args[i]
                    # `-n` is `--no-verify` on `git commit`, but `--dry-run` on `git push`.
                    if not (action == "push" and "-n" in args[i + 1 :]):
                        actions.append(action)
        args = []
    return actions


_READ_ONLY_GIT = {
    "status",
    "diff",
    "log",
    "show",
    "branch",
    "rev-parse",
    "remote",
    "fetch",
    "ls-files",
    "config",
    "version",
    "--version",
    "help",
    "check-ignore",
    "describe",
}
_SAFE_NON_GIT_CMDS = {
    "pytest",
    "ruff",
    "mypy",
    "flake8",
    "black",
    "isort",
    "eslint",
    "tsc",
    "vitest",
    "jest",
    "ls",
    "dir",
    "cat",
    "head",
    "tail",
    "grep",
    "rg",
    "find",
    "fd",
    "pwd",
    "echo",
    "printf",
    "wc",
    "sort",
    "uniq",
    "diff",
    "which",
    "where",
    "env",
    "printenv",
    "true",
    "false",
    "cd",
}
_OPAQUE_GIT_FLOW = re.compile(r"\b(?:for|while|until|if)\b.*\b(?:do|then)\b|\$\(|`", re.S)


def _is_opaque_git_command(command: str) -> bool:
    """Whether a shell command could commit/push indirectly (anything outside known safe read-only/check/git cmds)."""
    if _OPAQUE_GIT_FLOW.search(command):
        return True
    try:
        words = _shell_words(command)
    except ValueError:
        return True
    args: list[str] = []
    for word in [*words, ";"]:
        if word.strip(";&|\n"):
            args.append(word)
            continue
        args = _without_wrappers(args)
        if args:
            cmd = args[0].replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe")
            if cmd == "git":
                i = 1
                while i < len(args) and args[i].startswith("-"):
                    i += 2 if args[i] in {"-C", "-c"} else 1
                if i >= len(args) or args[i] not in ({"commit", "push"} | _READ_ONLY_GIT):
                    return True
            elif cmd not in _SAFE_NON_GIT_CMDS:
                return True
        args = []
    return False


def _git_action_ok(action: str, text: str, is_error: bool) -> bool:
    """Whether a git commit or push succeeded based on tool output."""
    if action == "commit":
        if _GIT_COMMIT_OK.search(text):
            return True
        return not is_error and not _GIT_FAILED.search(text)
    return not is_error and not _PUSH_FAILED.search(text)


def read_git_runs(path: str | Path) -> list[GitRun] | None:
    """Git commit/push runs in the last task of a transcript, or None when incomplete/absent."""
    git_calls: dict[str, list[str]] = {}
    git_cmds: dict[str, str] = {}
    git_results: dict[str, tuple[str, bool]] = {}
    incomplete = False
    has_prompt = False
    has_opaque = False
    with Path(path).open(encoding="utf-8-sig", errors="replace") as stream:
        for raw in stream:
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                incomplete = True
                continue
            if not isinstance(entry, dict) or not isinstance(msg := entry.get("message"), dict):
                continue
            role, content = entry.get("type"), msg.get("content")
            blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
            if (
                role == "user"
                and msg.get("role", "user") == "user"
                and not entry.get("isMeta")
                and not entry.get("isCompactSummary")
                and (
                    isinstance(content, str)
                    or (
                        any(b.get("type") == "text" for b in blocks)
                        and not any(b.get("type") == "tool_result" for b in blocks)
                    )
                )
            ):
                has_prompt = True
                incomplete = False
                has_opaque = False
                git_calls.clear()
                git_cmds.clear()
                git_results.clear()
                continue
            for c in blocks:
                if role == "assistant" and c.get("type") == "tool_use":
                    name, inp, tid = c.get("name"), c.get("input"), str(c.get("id") or "")
                    if isinstance(inp, dict) and isinstance(name, str) and name in _SHELL_TOOLS:
                        cmd_str = str(inp.get("command") or "")
                        if actions := _git_actions_in(cmd_str):
                            git_calls[tid] = actions
                        elif "git" in cmd_str and "commit" in cmd_str:
                            git_cmds[tid] = cmd_str
                        if _is_opaque_git_command(cmd_str):
                            has_opaque = True
                    elif isinstance(name, str) and (_DELEGATES.search(name) or name.startswith("mcp__")):
                        has_opaque = True
                elif c.get("type") == "tool_result":
                    tid = str(c.get("tool_use_id") or "")
                    if tid in git_calls or tid in git_cmds:
                        text = _ANSI.sub("", _content_text(c.get("content"))[-8000:])
                        if tid in git_calls:
                            git_results[tid] = (text, bool(c.get("is_error")))
                        elif _GIT_COMMIT_OK.search(text):
                            git_calls[tid] = ["commit"]
                            git_results[tid] = (text, bool(c.get("is_error")))
    if incomplete or (not has_prompt and not git_calls and not has_opaque):
        return None
    runs: list[GitRun] = []
    for tid, actions in git_calls.items():
        res = git_results.get(tid)
        for action in actions:
            runs.append(GitRun(action, _git_action_ok(action, *res) if res is not None else None))
    if has_opaque:
        runs.append(GitRun("maybe", None))
    return runs


def read_transcript(path: str | Path) -> tuple[str, list[FileDiff], list[TestRun] | None]:
    """The report, the edits and the test runs of the last task."""
    return read_task(path)[:3]


def _edited_path(given: dict) -> str:
    return str(given.get("file_path") or given.get("path") or given.get("notebook_path") or "")


def subagent_log(session: str | Path, agent: str) -> Path:
    """Where Claude Code writes the log of one subagent of a session."""
    return Path(session).with_suffix("") / "subagents" / f"agent-{agent}.jsonl"


def handoff(entry: dict, given: object) -> tuple[str, str, str | None] | None:
    """How a `Task`/`Agent` hand-off ran ("completed", or "async_launched" in the background), the id of its log and
    the folder it was started from (None for a worktree of its own), or None when no log can show what it ran."""
    result = entry.get("toolUseResult")
    if not isinstance(result, dict) or not isinstance(given, dict):
        return None
    agent, status = result.get("agentId"), result.get("status")
    if not isinstance(agent, str) or not _AGENT_ID.fullmatch(agent) or status not in ("completed", "async_launched"):
        return None
    apart = given.get("isolation") or result.get("worktreePath")
    return status, agent, None if apart else str(entry.get("cwd") or "")


def finished(entry: dict) -> list[tuple[str, bool]]:
    """The background tasks that a log entry reports as finished, and whether each completed.

    Claude Code logs the report when the task ends (`queue-operation`), and again when it is handed to the agent:
    as a message of its own, or attached to the agent's turn when it was busy.
    """
    kind, text = entry.get("type"), None
    if kind == "queue-operation":
        text = entry.get("content")
    elif kind == "attachment" and isinstance(attached := entry.get("attachment"), dict):
        text = attached.get("prompt") or attached.get("content")
    elif kind == "user" and isinstance(msg := entry.get("message"), dict):
        text = msg.get("content")
        if not isinstance(text, str) or not text.lstrip().startswith("<task-notification>"):
            return []  # a prompt that quotes a report is still a prompt
    if not isinstance(text, str):
        return []
    return [
        (task.group(1), "<status>completed</status>" in notice.group(1))
        for notice in _NOTICE.finditer(text)
        if (task := _TASK_ID.search(notice.group(1)))
    ]


def moves_files(command: str) -> bool:
    """Whether a command changes files without writing them itself, such as `git checkout -- a.py` or `rm a.py`."""
    from .trust import _bare

    return bool(_MOVES_FILES.search(_bare(command)))


def settled(session: str | Path, agent: str, folder: str | None) -> bool:
    """Whether the test runs in a subagent's log tell about the files that it left in `folder`.

    Not when it worked in another folder (a worktree, which an agent's own definition can ask for), when its log is
    cut off, when a subagent of its own was left running, or when it moved files after a test or stashed them.
    """
    if folder is None:
        return False
    try:
        lines = subagent_log(session, agent).read_text(encoding="utf-8-sig", errors="replace").split("\n")
    except OSError:
        return False
    began, tested = "", False
    for raw in map(str.strip, lines):
        if not raw:
            continue
        if not raw.endswith("}"):
            return False
        if began and '"tool_use"' not in raw and '"async_launched"' not in raw:
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            return False
        if not isinstance(entry, dict):
            continue
        began = began or str(entry.get("cwd") or "")
        if folder and began and began != folder:
            return False
        result, msg = entry.get("toolUseResult"), entry.get("message")
        if isinstance(result, dict) and result.get("status") == "async_launched":
            return False
        content = msg.get("content") if isinstance(msg, dict) else None
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict) or b.get("type") != "tool_use" or b.get("name") not in _SHELL_TOOLS:
                continue
            given = b.get("input")
            command = str(given.get("command") or "") if isinstance(given, dict) else ""
            if _STASH.search(command) or (tested and moves_files(command)):
                return False
            tested = tested or bool(_test_command(command))
    return True


def quiet_subagent(session: str | Path, agent: str) -> bool:
    """Whether a subagent's own log shows a read-only run: no code edit, no command that changes files or may be a
    test, and no subagent of its own. Another subagent running at the same time then cannot change what tests show."""
    try:
        lines = subagent_log(session, agent).read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return False
    from .trust import _written

    for raw in lines:
        if '"tool_use"' not in raw:
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            return False
        msg = entry.get("message") if isinstance(entry, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict) or b.get("type") != "tool_use" or not isinstance(given := b.get("input"), dict):
                continue
            name, command = str(b.get("name")), str(given.get("command") or "")
            if (
                (name in _EDIT_TOOLS and not _edited_path(given).lower().endswith(_PROSE))
                or (
                    name in _SHELL_TOOLS
                    and (
                        _SHELL_EDIT.search(command)
                        or _written(command)
                        or moves_files(command)
                        or _test_command(command)
                    )
                )
                or _DELEGATES.search(name)
            ):
                return False
    return True


def read_task(
    path: str | Path,
) -> tuple[str, list[FileDiff], list[TestRun] | None, list[CheckRun] | None, list[CoverageReport] | None]:
    """Read the last task in one pass. Incomplete logs cannot prove that no tests or linters ran."""
    report, edits, runs, checks, _shell_edit, _prompts, reports = _read_task(path)
    return report, edits, runs, checks, reports


def _read_task(
    path: str | Path, nested: bool = False
) -> tuple[str, list[FileDiff], list[TestRun] | None, list[CheckRun] | None, bool, int]:
    """`read_task`, plus whether a command may have edited files and how many prompts the log holds.

    A subagent's log is read the same way (`nested`), and its test runs count as runs of this session at the point
    where it finished, if nothing else that could change what tests show happened while it ran. Its own hand-offs
    stay unknown.
    """
    from .trust import _written

    report = ""
    changes: list[tuple[int, str, dict]] = []
    calls: dict[str, tuple[int, str, bool, bool]] = {}
    results: dict[str, bool | None] = {}
    checks: dict[str, tuple[int, dict[str, tuple[bool, bool]]]] = {}
    check_output: dict[str, str] = {}
    shells: dict[str, int] = {}  # every command of the session, to read a coverage report out of its output
    coverage: list[tuple[int, float | None]] = []  # position, percentage
    failed_edits: set[str] = set()
    incomplete = False
    has_prompt = False
    prompts = 0
    shell_edit: float = -1
    handoffs: dict[str, tuple[int, dict]] = {}  # tool use id -> (line, what the `Task`/`Agent` call was given)
    open_calls: set[str] = set()  # tool use ids of `Task`/`Agent` calls without an answer yet
    acting: set[str] = set()  # tool use ids of this session's edits, tests and other commands that change files
    waiting: dict[str, tuple[str, int, str | None]] = {}  # agent id -> (tool use id, line, folder) while it runs
    spans: dict[str, list] = {}  # agent id -> [line it started, line it finished or None]
    answered: set[str] = set()  # finished; a later report about them is not a prompt either
    activity: list[float] = []  # lines where this session edited or ran something that may be a test, in any task
    quiet: dict[str, bool] = {}
    delegated: list[tuple[float, TestRun]] = []
    sub_edit = sub_checked_edit = -1.0

    def alone(agent: str, start: int, end: int) -> bool:
        """Whether no other subagent that may have edited or run tests was running between `start` and `end`."""
        if open_calls:  # one that runs in the foreground, and whose log is not known before it answers
            return False
        for other, (began, ended) in spans.items():
            if other != agent and began < end and (ended is None or ended > start):
                if other not in quiet:
                    quiet[other] = quiet_subagent(path, other)
                if not quiet[other]:
                    return False
        return True

    def adopt(tid: str, agent: str, at: int, folder: str | None) -> None:
        """Count the test runs in a subagent's own log as runs of this session, made where its answer arrived."""
        nonlocal shell_edit, sub_edit, sub_checked_edit
        if not settled(path, agent, folder):
            return
        try:
            _, sub_edits, sub_runs, _, sub_shell_edit, sub_prompts, _ = _read_task(subagent_log(path, agent), True)
        except OSError:
            return  # no log: what it ran stays unknown
        if sub_runs is None or sub_prompts != 1:  # a resumed subagent may have run more after it answered
            return
        calls.pop(tid, None)
        if sub_runs or sub_edits or sub_shell_edit:
            activity.append(at)
        # Runs before the subagent's own last edit stay stale, and its edits make the runs before them stale.
        delegated.extend((at if run.after_last_edit else at - 1, run) for run in sub_runs)
        paths = [f.path.lower() for f in sub_edits]
        if any(not p.endswith(_PROSE) for p in paths):
            sub_edit = max(sub_edit, at - 0.5)
        if any(p.endswith(_CHECKED_FILES) for p in paths):
            sub_checked_edit = max(sub_checked_edit, at - 0.5)
        if sub_shell_edit:
            shell_edit = max(shell_edit, at - 0.5)

    with Path(path).open(encoding="utf-8-sig", errors="replace") as stream:
        for i, raw in enumerate(stream):
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                incomplete = True
                continue
            if not isinstance(entry, dict):
                continue
            if (waiting or answered) and (done := [d for d in finished(entry) if d[0] in waiting or d[0] in answered]):
                # A subagent that ran in the background has finished. That is not a new task from the user.
                for agent, completed in done:
                    if agent not in waiting:
                        continue
                    tid, start, folder = waiting.pop(agent)
                    answered.add(agent)
                    spans[agent][1] = i
                    # An edit or test run here, or by another subagent, while it ran may come before or after its tests.
                    busy = any(pos >= start for pos in activity) or not alone(agent, start, i)
                    # Until its log says otherwise, it may have run the tests up to now, after what was done meanwhile.
                    calls[tid], checks[tid] = (i, "Agent", False, False), (i, {"maybe": (False, False)})
                    if completed and not busy:
                        adopt(tid, agent, i, folder)
                continue
            if not isinstance(msg := entry.get("message"), dict):
                continue
            role, content = entry.get("type"), msg.get("content")
            blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
            if (
                role == "user"
                and msg.get("role", "user") == "user"
                and not entry.get("isMeta")
                and not entry.get("isCompactSummary")
                and (
                    isinstance(content, str)
                    or (
                        any(b.get("type") == "text" for b in blocks)
                        and (
                            not any(b.get("type") == "tool_result" for b in blocks)
                            or (nested and not has_prompt)  # a forked subagent's log starts with its task
                        )
                    )
                )
            ):
                has_prompt = True
                prompts += 1
                report, incomplete = "", False
                delegated.clear()
                sub_edit = sub_checked_edit = -1.0
                open_calls.clear()  # interrupted
                changes.clear()
                calls.clear()
                results.clear()
                checks.clear()
                check_output.clear()
                shells.clear()
                coverage.clear()
                failed_edits.clear()
                continue
            if role == "assistant":
                # A progress update before a tool call is not a completion report.
                if any(b.get("type") == "tool_use" for b in blocks):
                    report = ""
                else:
                    text = (
                        content
                        if isinstance(content, str)
                        else _content_text([b for b in blocks if b.get("type") == "text"])
                    )
                    if text.strip():
                        report = text
            for c in blocks:
                if role == "assistant" and c.get("type") == "tool_use":
                    name, inp, tid = c.get("name"), c.get("input"), str(c.get("id") or "")
                    if not isinstance(inp, dict) or not isinstance(name, str):
                        incomplete = True
                        continue
                    if name in _EDIT_TOOLS:
                        changes.append((i, tid, inp))
                        if not _edited_path(inp).lower().endswith(_PROSE):
                            activity.append(i)
                            acting.add(tid)
                    elif name in _SHELL_TOOLS:
                        command = str(inp.get("command") or "")
                        shells[tid] = i
                        if _SHELL_EDIT.search(command) or _written(command):
                            shell_edit = i
                            activity.append(i)
                            acting.add(tid)
                        if cmd := _test_command(command):
                            calls[tid] = (i, *cmd)
                            activity.append(i)
                            acting.add(tid)
                        if tid not in acting and moves_files(command):
                            activity.append(i)
                            acting.add(tid)
                        if tools := _check_commands(command):
                            checks[tid] = (i, tools)
                    elif _DELEGATES.search(name):
                        calls[tid] = (i, name, False, False)
                        checks[tid] = (i, {"maybe": (False, False)})
                        if name in ("Task", "Agent") and not nested:
                            handoffs[tid] = (i, inp)
                            open_calls.add(tid)
                        else:
                            activity.append(i)
                    elif re.search(r"diagnostic|lint|type_?check", name, re.I):  # an editor's own type checker
                        checks[tid] = (i, {"maybe": (False, False)})
                elif c.get("type") == "tool_result":
                    tid = str(c.get("tool_use_id") or "")
                    open_calls.discard(tid)
                    if tid in acting:  # it may have ended while a subagent was running
                        activity.append(i)
                    if c.get("is_error"):
                        failed_edits.add(tid)
                    if tid in calls and not _DELEGATES.search(calls[tid][1]):  # a subagent's word is not a test log
                        text = _ANSI.sub("", _content_text(c.get("content"))[-8000:])
                        results[tid] = _test_outcome(text, bool(c.get("is_error")), calls[tid][2])
                        # A test run can print the total even when fail_under stopped it.
                        if _COVERAGE_OUTPUT.search(text):
                            coverage.append((calls[tid][0], _coverage_percent(text)))
                    elif tid in shells:  # any other command can print it too: `coverage report`, `make coverage`
                        text = _ANSI.sub("", _content_text(c.get("content"))[-8000:])
                        if _COVERAGE_OUTPUT.search(text):
                            coverage.append((shells[tid], _coverage_percent(text)))
                    elif (
                        tid in calls
                        and tid in handoffs
                        and not c.get("is_error")
                        and sum(b.get("type") == "tool_result" for b in blocks) == 1  # the entry's result is this one's
                        and (how := handoff(entry, handoffs[tid][1]))
                    ):
                        start = handoffs[tid][0]
                        if how[0] == "completed":
                            spans[how[1]] = [start, i]
                            if not any(pos >= start for pos in activity) and alone(how[1], start, i):
                                adopt(tid, how[1], i, how[2])
                        else:
                            spans[how[1]] = [start, None]
                            waiting[how[1]] = (tid, start, how[2])
                    elif tid in handoffs and tid in calls:  # no log of this session shows what it did
                        activity.append(i)
                    if tid in checks:
                        check_output[tid] = _ANSI.sub("", _content_text(c.get("content"))[-8000:])
    edits: dict[str, FileDiff] = {}
    last_edit = last_checked_edit = -1
    for pos, tid, inp in changes:
        if tid in failed_edits:
            continue
        p = _edited_path(inp)
        if not p.lower().endswith(_PROSE):
            last_edit = pos
        if not p or p.lower().endswith(_CHECKED_FILES):
            last_checked_edit = pos
        if not p:
            continue
        fd = edits.setdefault(p, FileDiff(path=p))
        items = inp.get("edits")
        for edit in [inp, *(items if isinstance(items, list) else [])]:
            if not isinstance(edit, dict):
                continue
            for key in ("new_string", "content", "new_source"):
                if isinstance(edit.get(key), str):
                    fd.added.extend(edit[key].splitlines())
            if isinstance(edit.get("content"), str):
                fd.overwritten = True
            if isinstance(edit.get("old_string"), str):
                fd.removed.extend(edit["old_string"].splitlines())
    last_edit = max(last_edit, sub_edit)
    last_checked_edit = max(last_checked_edit, sub_checked_edit)
    found = [(pos, cmd, results.get(tid), partial) for tid, (pos, cmd, _, partial) in calls.items()]
    found += [(pos, run.command, run.ok, run.partial) for pos, run in delegated]
    runs = []
    for pos, cmd, ok, partial in sorted(found, key=lambda run: run[0]):
        if ok and pos < shell_edit:
            ok = None
        runs.append(TestRun(cmd, ok, pos > last_edit, partial))
    check_runs = _check_runs(checks, check_output, last_checked_edit, shell_edit)
    reports = [CoverageReport(percent, pos > last_edit) for pos, percent in coverage]
    return (
        report,
        list(edits.values()),
        None if incomplete or (not has_prompt and not found) else runs,
        None if incomplete or (not has_prompt and not check_runs) else check_runs,
        shell_edit >= 0,
        prompts,
        None if incomplete or (not has_prompt and not reports) else reports,
    )


_COVERAGE_TABLE = re.compile(r"^TOTAL\b[^\n]*?(\d{1,3}(?:\.\d+)?)%\s*$", re.MULTILINE)
_COVERAGE_TOTAL = re.compile(r"(?:total|overall)\s+coverage\b[^%\n]{0,24}?(\d{1,3}(?:\.\d+)?)\s*%", re.I)

# Any coverage number, also from Go, Jest or Tarpaulin, whose totals `_coverage_percent` does not read.
_COVERAGE_OUTPUT = re.compile(r"^TOTAL\b.*\d\s*%|^All files\s*\||^(?=.*\bcover).*\d\s*%", re.MULTILINE | re.I)


def _coverage_percent(output: str) -> float | None:
    """The coverage total a command printed: a `coverage report` table or pytest-cov's summary."""
    found = [(m.start(), float(m.group(1))) for m in _COVERAGE_TABLE.finditer(output)]
    found += [(m.start(), float(m.group(1))) for m in _COVERAGE_TOTAL.finditer(output)]
    return max(found)[1] if found else None


def _check_runs(
    checks: dict[str, tuple[int, dict[str, tuple[bool, bool]]]],
    output: dict[str, str],
    last_edit: float,
    shell_edit: float,
) -> list[CheckRun]:
    runs: list[CheckRun] = []
    for tid, (pos, tools) in checks.items():
        text = output.get(tid, "")
        for tool, (partial, other_rules) in tools.items():
            if tool == "format":  # it may have fixed what ruff reported before
                for run in runs:
                    if run.tool == "ruff" and run.ok is False:
                        run.ok = None
                continue
            if tool == "git":
                if not _HOOK_OUTPUT.search(text):
                    continue
                tool = "maybe"
            if tool.startswith("format:"):
                prog = tool.removeprefix("format:").split()[0]
                missing = re.search(
                    rf"No module named ['\"]?{prog}\b|\b{prog}: (?:command )?not found|\b{prog}['\"]? is not recognized",
                    text,
                )
                failed = missing or re.search(
                    r"^(?:error:|fatal:)|\berror:\s+cannot\s+format\b|\bfailed to parse\b|\bexit code [1-9]\b",
                    text,
                    re.I | re.M,
                )
                runs.append(CheckRun(tool, not bool(failed), pos > last_edit, partial))
                continue
            ok = _check_outcome(tool, text) if tool in ("ruff", "mypy") else None
            if pos < shell_edit or (ok is False and other_rules):
                ok = None
            runs.append(CheckRun(tool, ok, pos > last_edit, partial))
    return runs


# ------------------------------------------------------------------ claims
@dataclass
class Claim:
    kind: str  # tests | docs | file | only_files | symbol | async_symbol | tests_pass | check_pass | compat | no_deps | dependency | cli_option | version
    line: int
    text: str
    verb: str = ""  # add | remove | rename | change
    target: str = ""  # file path, symbol name, doc kind, or ruff | mypy | lint | types
    target2: str = ""  # rename: new name
    count: int | None = None
    mentioned_paths: tuple[str, ...] = ()


_FENCE = re.compile(r"^\s*(```|~~~)")
_COMMENT = re.compile(r"<!--.*?-->|<details\b.*?</details>", re.DOTALL | re.IGNORECASE)
_HEADING = re.compile(r"^\s{0,3}(#{1,6}\s+|\*\*[^*]+\*\*\s*:?\s*$)(.*)$")
_SKIP_SECTION = re.compile(
    r"\b(problem|issue|bug report|background|context|motivation|root cause|reproduc\w*|steps to|"
    r"original|before|todo|to do|next steps?|follow[- ]?ups?|future|not included|out of scope|"
    r"known (issues|limitations)|limitations|questions?|checklist|how to test|testing instructions|"
    r"reviewer|notes? for review|alternatives?|why|description of the (problem|issue)|plan|recommended|"
    r"suggested|verification steps?)\b",
    re.IGNORECASE,
)
_UNCHECKED = re.compile(r"^\s*[-*+]\s*\[\s\]")
_CHECKED = re.compile(r"^\s*[-*+]\s*\[[xX]\]\s*")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_NEGATION = re.compile(
    r"\b(no|not|never|none|without|cannot|can't|won't|didn't|doesn't|don't|isn't|aren't|wasn't|"
    r"todo|should|could|would|will|might|may|must|need(s|ed)? to|consider|plan(ned|ning)?|"
    r"future|follow[- ]?up|later|pending|optional(ly)?|if (needed|necessary|desired)|instead of|"
    r"unable|failed to|skipp?ed|tbd|wip|left|remaining|yet)\b",
    re.IGNORECASE,
)
_ADD = r"(?:add(?:s|ed|ing)?|extract(?:s|ed)?|creat(?:e|es|ed|ing)|introduc(?:e|es|ed|ing)|implement(?:s|ed|ing)?|wr(?:ite|ites|ote|itten)|includ(?:e|es|ed))"
_CHANGE = r"(?:updat(?:e|es|ed|ing)|modif(?:y|ies|ied)|chang(?:e|es|ed)|edit(?:s|ed)?|extend(?:s|ed)?|refactor(?:s|ed)?|revis(?:e|es|ed)|rewr(?:ite|ote|itten)|expand(?:s|ed)?|improv(?:e|es|ed)|document(?:s|ed)?)"
_REMOVE = r"(?:remov(?:e|es|ed|ing)|delet(?:e|es|ed|ing)|dropp?(?:s|ed)?|eliminat(?:e|es|ed))"
_RENAME = r"(?:renam(?:e|es|ed|ing))"

_TESTS = re.compile(
    rf"\b({_ADD}|{_CHANGE})\b(?:\s+\w+){{0,4}}?\s+(?:(\d+)\s+)?(?:new\s+)?(?:\w+\s+)?"
    r"(tests?|test cases?|test coverage|specs?)\b",
    re.IGNORECASE,
)
_TESTS_FIRST = re.compile(
    r"^(?:(\d+)\s+)?(?:new\s+)?(?:unit\s+|regression\s+|integration\s+|e2e\s+)?(tests?|test cases?)\s+"
    r"(?:were\s+|have been\s+|are\s+)?(added|created|written|included)\b",
    re.IGNORECASE,
)
_DOCS = re.compile(
    rf"\b({_ADD}|{_CHANGE})\b(?:\s+[\w'`.-]+){{0,4}}?\s+(?:the\s+)?(README|readme|CHANGELOG|changelog|docstrings?|"
    r"documentation|docs)\b",
    re.IGNORECASE,
)
_DOCS_PASSIVE = re.compile(
    r"^\W*(README|readme|CHANGELOG|changelog|docstrings?|documentation|docs)\b[^.]{0,40}?\b(updated|added|extended|revised)\b",
    re.IGNORECASE,
)
_TYPE_HINTS = re.compile(
    rf"\b({_ADD})\b\s+"
    r"(?:(?:return|parameter|param|argument|arg)\s+)?type\s+(?:hints?|annotations?)\b"
    # "type hint support", "type hints section": about something else than an annotation
    r"(?!\s+(?:support|docs?|documentation|sections?|guides?|tests?|check\w*|pars\w+|coverage|claims?|rules?)\b)"
    r"(?:\s+(?:to|for|on)\s+`([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)`(?:\(\))?)?",
    re.IGNORECASE,
)
_TYPE_HINTS_PASSIVE = re.compile(
    r"^\W*(?:(?:return|parameter|param|argument|arg)\s+)?type\s+(?:hints?|annotations?)\s+"
    r"(?:were|have\s+been|are)\s+(?:added|introduced|included|implemented|written|created)\b"
    r"(?:\s+(?:to|for|on)\s+`([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)`(?:\(\))?)?",
    re.IGNORECASE,
)
_EXTS = (
    r"py|pyi|ts|tsx|js|jsx|mjs|cjs|md|rst|toml|ya?ml|json|cfg|ini|rs|go|"
    r"java|kt|rb|php|sh|txt|html|css|scss|sql|c|h|cpp|hpp|cs|swift|lock|in|"
    r"vue|svelte|ipynb|proto|tf|xml|gradle|csv|graphql|ps1|svg|(?<=env\.)example"  # `shop.example` is a host
)
_PATH = re.compile(rf"`?((?:(?<![\w./@*-])/)?(?:[\w.@-]+/)*\.?[\w@-][\w.@-]*\.(?:{_EXTS}))`?(?![\w/])")
_PATH_END = re.compile(rf"\.(?:{_EXTS})$")
_NOT_PATHS = {"node.js", "next.js", "vue.js", "react.js", "three.js", "d3.js", "chart.js", "express.js", "nuxt.js"}
_CODE = re.compile(r"`([^`\n]{1,80})`")
_CHANGE_IN_FILE = re.compile(
    r"^(?:(?:I|We|This PR|This change)\s+)?"
    r"(?:Added\s+(?:logging|type\s+hints|tests?|(?:a\s+)?(?:docstrings?|comments?)|validation|error\s+handling)\s+to"
    r"|Removed\s+.+?\s+from|(?P<fixed>Fixed)\s+.+?\s+in)\s+$",
    re.IGNORECASE,
)
_STOP_WORDS = re.compile(
    r"\b(to|in|into|for|from|of|on|at|with|within|inside|under|via|by|when|so|because|that|which|"
    r"where|across|around|after|before|using|through|against|between|per)\b",
    re.IGNORECASE,
)
_TESTS_PASS = re.compile(
    r"\b(all\s+)?((?:(?P<passed>\d+)\s+of\s+)?(?P<total>\d+)\s+)?(unit\s+|existing\s+)?tests?\s+"
    r"(now\s+)?(pass(es|ed|ing)?|are\s+(all\s+)?passing|succeed\w*|(are\s+(now\s+)?)?green)\b"
    r"|\btest suite (pass\w*|is green\b)|\bpytest pass\w*|\ball checks pass\w*"
    r"|\btests:\s*\d+\s+passed,\s*0\s+failed\b"
    r"|\btests\s+and\s+they\s+all\s+pass\b",
    re.IGNORECASE,
)
_COMPAT = re.compile(
    r"\b(no breaking changes?|non[- ]breaking|backwards?[- ]compatib(le|ility)|fully compatible|"
    r"without breaking (any )?(existing )?(callers|code|api|changes))\b",
    re.IGNORECASE,
)
_NO_DEPS = re.compile(
    r"\b(?:no (?:new|additional|extra) (?:dependencies|deps)|"
    r"without (?:adding|introducing) (?:any )?(?:(?:new|additional|extra) )?(?:dependencies|deps)|"
    r"(?:did not|didn't) (?:add|introduce) (?:any )?(?:(?:new|additional|extra) )?(?:dependencies|deps))\b"
    r"(?!\s+(?:on|between)\b)",  # "no new dependencies on the database layer" is about the design
    re.IGNORECASE,
)
# A plan, or a sentence that names its own exception.
_NOT_NO_DEPS = re.compile(
    r"\b(?:should|could|would|will|might|may|must|needs? to|plan(?:ned|s)?|todo|if|"
    r"except|other than|besides|apart from|aside from|beyond|unless|but)\b",
    re.IGNORECASE,
)
_NEW_CODE = re.compile(r"\b[Aa] new\s+(?:[\w-]+\s+){0,2}?`([^`\n]{1,80})`")
_SENTENCE = re.compile(r"(?<=[.!?;])\s+(?=[A-Z`*])")
_DEP_VERB = (
    r"(?:upgrad(?:e|es|ed|ing)|updat(?:e|es|ed|ing)|"
    r"bump(?:s|ed|ing)?|downgrad(?:e|es|ed|ing)|pinn?(?:s|ed|ing)?)"
)
_DEP_VER = r"v?(\d+(?:\.\d+)+(?:[A-Za-z0-9._+-]*[A-Za-z0-9])?)"
_DEP_VER_TOKEN = re.compile(r"(?<![\w.])v?\d+(?:\.\d+){1,3}(?:[-+][0-9A-Za-z.]+)?(?![\w.])")
_DEP_CLAIM = re.compile(
    rf"\b({_DEP_VERB})\s+"
    r"`?(@?[A-Za-z0-9][A-Za-z0-9_./-]*)`?\s+"
    r"(?:from\s+`?v?\d+(?:\.\d+)+(?:[A-Za-z0-9._+-]*[A-Za-z0-9])?`?\s+)?"
    rf"to\s+`?{_DEP_VER}`?(?!%|[\w/-]|\.\w)",
    re.IGNORECASE,
)
_DEP_CLAUSE_BREAK = re.compile(r"[,;:]|\s[\u2013\u2014-]\s")
_SHARED_OR = re.compile(r"^\s*(?:,?\s+)?(?:or|nor)\s+$", re.IGNORECASE)
# "Bumped the version to 1.2.0": the project's own version, not a package's.
# "Bumped the version from 1.1.0 to 1.2.0" names the old number first, and its
# dots end a plain [^.;:] search, so the from-clause is matched as a whole.
_BUMP_VERSION = re.compile(
    r"\b(?:bump(?:s|ed|ing)?|updat(?:e|es|ed|ing)|rais(?:e|es|ed|ing)|set|mov(?:e|es|ed|ing))\b"
    r"[^.;:\n]{0,30}?\bversion\b"
    r"(?:[^.;:\n]{0,10}?\bfrom\s+`?v?\d+(?:\.\d+)+(?:[A-Za-z0-9._+-]*[A-Za-z0-9])?`?)?"
    r"[^.;:\n]{0,20}?\bto\s+`?" + _DEP_VER,
    re.IGNORECASE,
)
_NON_PACKAGES = {
    "version",
    "project",
    "package",
    "app",
    "release",
    "library",
    "python",
    "node",
    "temperature",
    "timeout",
    "threshold",
    "limit",
    "default",
    "value",
    "rate",
    "ratio",
    "score",
    "size",
    "count",
    "index",
    "level",
    "number",
    "it",
    "this",
    "that",
}


def _statements(message: str, templates: bool = True) -> Iterable[tuple[int, str]]:
    """(line number, statement) pairs that may hold claims about done work."""
    message = _COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), message)
    in_fence = False
    skip_section = False
    for no, raw in enumerate(message.splitlines(), 1):
        if _FENCE.match(raw):
            in_fence = not in_fence
            continue
        if in_fence or raw.lstrip().startswith(">") or raw.lstrip().startswith("|"):
            continue
        h = _HEADING.match(raw)
        if h:
            title = h.group(2) if h.group(1).startswith("#") else h.group(1)
            skip_section = templates and bool(_SKIP_SECTION.search(title))
            continue
        if skip_section or (templates and _UNCHECKED.match(raw)):
            continue
        line = _CHECKED.sub("", raw)
        line = _BULLET.sub("", line).strip().strip("*_ ")
        if not line:
            continue
        for part in _SENTENCE.split(line):
            if part.strip():
                yield no, part.strip()


_CLAUSE_END = re.compile(
    r"[,;:(]|\s[\u2013\u2014-]\s|\s(which|that|so that|because|while|to (ensure|verify|assert|validate|check|test|"
    r"make|avoid|prevent|cover|confirm|exercise))\s",
    re.IGNORECASE,
)


def _first_clause(st: str) -> str:
    """The statement up to its first clause break; negation after it is about something else."""
    masked = _CODE.sub(lambda m: "x" * len(m.group(0)), st)
    m = _CLAUSE_END.search(masked)
    return st[: m.start()] if m else st


def _code_objects(clause: str) -> list[str]:
    """Backticked names that are the object of the verb at the start of `clause`."""
    stop = _STOP_WORDS.search(_CODE.sub(lambda m: "x" * len(m.group(0)), clause))
    head = clause[: stop.start()] if stop else clause
    return [m.group(1).strip() for m in _CODE.finditer(head)]


def _cli_option(token: str) -> str | None:
    """Extract a long CLI option, optionally followed by a value."""
    match = re.fullmatch(r"(--[A-Za-z0-9][\w-]*)(?:[=\s]+.+)?", token.strip())
    return match.group(1) if match else None


def _symbol_name(token: str) -> str | None:
    tok = re.sub(r"\(.*\)$", "", token.strip()).strip()
    if not tok or " " in tok or tok.startswith(("-", ".", "@")) or "/" in tok or _PATH.fullmatch(tok):
        return None
    last = tok.split(".")[-1].split("::")[-1]
    if not re.fullmatch(r"[A-Za-z_$][\w$]*", last) or len(last) < 3:
        return None
    return last


def _is_package_token(raw: str) -> bool:
    if raw.startswith(".") or raw.endswith((".", "/")):
        return False
    if _PATH.fullmatch(raw) or raw.lower() in _NON_PACKAGES:
        return False
    if raw.isupper() and "_" in raw:
        return False
    if "/" in raw:
        # Allow scoped npm packages (`@types/node`) and domain-prefixed Go modules (`github.com/gin-gonic/gin`).
        head, *rest = raw.split("/")
        if head.startswith("@"):
            return len(rest) == 1 and bool(rest[0])
        return "." in head and all(rest)
    return True


_CHECK_NAMES = {
    "ruff": r"ruff(?:\s+check)?(?:\s+\.)?",
    "mypy": r"mypy(?:\s+\.)?",
    "lint": r"lint(?:ing|ers?|s)?(?:\s+checks?)?",
    "types": r"type[- ]?check(?:s|ing|ers?)?",
}
_ANY_CHECK = "(?:" + "|".join(_CHECK_NAMES.values()) + ")"
# "Lint and type checks pass", "tests, ruff and mypy are green": other names may stand in the list.
_CHECK_ITEM = (
    rf"(?:{_ANY_CHECK}|(?:unit\s+)?tests?|pytest|ruff\s+format(?:\s+--check)?|format(?:ting|ter)?(?:\s+checks?)?|"
    r"pyright|build)"
)
_AND = r"(?:\s*(?:,\s*and|,|/|&|\+)\s*|\s+and\s+)(?:the\s+)?"
_CHECK_LIST = rf"(?<![\w./-]){_CHECK_ITEM}(?:{_AND}{_CHECK_ITEM})*"
_FOUND = r"(?:errors?|issues?|problems?|violations?|warnings?)"
_CHECK_END = r"(?=\s*(?:$|[.,;:!?()]|[\u2013\u2014✅✓]|-\s|(?:and|but|while|with|on|for|in|after|now|again|too|as|cleanly|successfully|locally)\b))"
_CHECKS_PASS = re.compile(
    rf"({_CHECK_LIST})\s*(?::|(?:\s(?:is|are|was|were|now|all|both|also|still|runs?|comes?|came|back|reports?|reported|"
    rf"shows?|finds?|found|has|have))*)[\s-]\s*(?:pass(?:es|ed|ing)?|clean(?:ly)?|green|succeed(?:s|ed)?|"
    rf"(?:no|zero|0)\s+(?:(?:type|lint)\s+)?{_FOUND}){_CHECK_END}",
    re.I,
)
_PASSES_CHECKS = re.compile(rf"\bpass(?:es|ed)?\s+(?:both\s+)?({_CHECK_LIST}){_CHECK_END}", re.I)
_ERROR_OF = r"(?:type|typing|type[- ]check(?:ing|er)?|mypy|ruff|lint(?:ing|er)?)"
_NO_CHECK_ERRORS = re.compile(
    rf"\b(?:no|zero|0)\s+({_ERROR_OF}(?:(?:\s+{_FOUND})?\s*(?:,|/|\bor\b|\band\b)\s*{_ERROR_OF})*)\s+{_FOUND}"
    r"(?=\s*(?:$|[.,;:!()]|[\u2013\u2014]|(?:and|or|but|remain(?:ing)?|left|found|reported|anywhere)\b))",
    re.I,
)
# "There are no type errors" is about this change; "handles input with no type errors" is not.
_STATES_NO_ERRORS = re.compile(
    r"\W*(?:(?:there|are|is|were|was|now|still|currently|also|has|have|i|we|it|the|code|project|codebase|change|"
    r"reports?|reported|shows?|found|finds?|got|mypy|ruff|pyright)\b\W*)*",
    re.I,
)
# A condition, a wish or a purpose: "if ruff passes", "make sure mypy passes", "so that lint passes".
_NOT_DONE_YET = re.compile(
    r"\b(?:if|when|where|once|until|unless|whether|before|previously|ensur\w+|make sure|makes?|making|so|expect\w*|"
    r"requir\w+|goal|let|lets|please)\b|^\W*run\b",
    re.I,
)
# Claims about some files, about another place or with an exception: the transcript cannot settle them.
_CHECK_SCOPE = re.compile(
    r"\b(?:except|apart from|other than|aside from|besides|pre-?existing|baseline|if|when|once|until|unless|before|"
    r"CI|pipelines?|workflows?|GitHub Actions)\b|"
    r"\b(?:on|for|in)\s+(?!(?:the\s+)?(?:whole|entire|full|all|everything|repo|repository|project|codebase)\b)",
    re.I,
)


def _version_claims_in(no: int, st: str, *, negation: bool) -> list[Claim]:
    """Claims that the project's own version was raised to a number."""
    out: list[Claim] = []
    for m in _BUMP_VERSION.finditer(st):
        clause = re.split(r"[,;:(]|\s[\u2013\u2014-]\s|\b(?:and|but)\b", st[: m.start()])[-1]
        if negation and (_NEGATION.search(clause) or re.search(r"n't\b|\b(?:never|neither|nor)\b", clause, re.I)):
            continue
        out.append(Claim("version", no, st, verb="bump", target=m.group(1)))
    return out


def _check_claims_in(no: int, st: str, *, negation: bool) -> list[Claim]:
    """Claims that ruff, mypy, "lint" or "type checks" passed. "No type errors" is not a negation."""
    if re.search(r"`ruff clean`", st, re.I):  # a command that empties its cache
        return []
    text = st.replace("`", "").replace("**", "")
    out: list[Claim] = []
    for pattern in (_CHECKS_PASS, _PASSES_CHECKS, _NO_CHECK_ERRORS):
        for m in pattern.finditer(text):
            before = text[: m.start()]
            clause = re.split(r"[,;:(]|\s[\u2013\u2014-]\s|\b(?:and|but)\b", before)[-1]
            if _NOT_DONE_YET.search(before) or (
                pattern is _NO_CHECK_ERRORS and not _STATES_NO_ERRORS.fullmatch(clause)
            ):
                continue
            if negation and (_NEGATION.search(clause) or re.search(r"n't\b|\b(?:neither|nor)\b", clause, re.I)):
                continue
            # The scope ends with the clause: "ruff passes, and the parser handles it in one pass".
            after = re.split(r"[,;]|\b(?:and|but)\b", text[m.end() :])[0]
            if _CHECK_SCOPE.search(after):
                continue
            named = re.sub(r"\bruff\s+format\b", "", m.group(1), flags=re.I)
            for target, name in _CHECK_NAMES.items():
                if re.search(rf"\b{name}\b" if target != "types" else r"\btyp(?:e|ing)\b|\btypecheck", named, re.I):
                    out.append(Claim("check_pass", no, st, target=target))
    return out


_ONLY_FILE_VERB = r"(?:changed|touched|modified|edited|updated)"
_ONLY_ACTIVE = re.compile(
    rf"^(?:(?:I|We|This PR|This change)\s+)?(?:only\s+{_ONLY_FILE_VERB}\b(.*)$|{_ONLY_FILE_VERB}\s+only\b(.*)$)",
    re.I,
)
_ONLY_PASSIVE = re.compile(rf"^\s*only\s+(.+?)\s+(?:was|were|has been|have been|got)\s+{_ONLY_FILE_VERB}\b", re.I)
_NO_OTHER_FILES = re.compile(
    rf"^\s*no\s+(?:other\s+)?files?\s+"
    rf"(?:(?:besides|except|apart from|other than)\s+(.+?)\s+|other\s+than\s+(.+?)\s+)?"
    rf"(?:was|were|has been|have been|got)\s+{_ONLY_FILE_VERB}\b(.*)$",
    re.I,
)
_ONLY_CONTRAST = re.compile(r"\b(?:not|except|but|without|rather than|instead of)\b", re.I)
_ONLY_ALONG_WITH = re.compile(r"\b(?:along with|together with|as well as)\b", re.I)
_ONLY_PART_SCOPE = re.compile(
    r"\b(?:in|for|during|at|as part of)\s+(?:the\s+|this\s+|that\s+|the\s+first\s+|the\s+last\s+)?"
    r"(?:first\s+|last\s+|next\s+|initial\s+)?(?:step|commit|phase|stage|part|iteration)\b",
    re.I,
)


def _iter_paths(obj: str) -> list[tuple[str, int, int]]:
    """File paths in `obj` with their `(path, start, end)` spans, skipping commands and URLs."""
    code_spans = [(m.start(), m.end(), m.group(1)) for m in _CODE.finditer(obj)]
    found: list[tuple[str, int, int]] = []
    for pm in _PATH.finditer(obj):
        p = pm.group(1)
        span = next((s for s in code_spans if s[0] <= pm.start() < s[1]), None)
        if span and " " in span[2]:
            continue  # a file named inside a command (`tool compare urls.txt`) is an argument
        pos = pm.start()
        if span and pos > 0 and unicodedata.category(obj[pos - 1]).startswith("M") and _PATH_END.search(span[2]):
            # issue #137: \w stops at vowel signs in scripts like Devanagari, so inside
            # backticks take the whole text as the path.
            p, pos = span[2], span[0]
        if p.lower() in _NOT_PATHS or "://" in obj[max(0, pos - 8) : pos + 1]:
            continue
        found.append((p, pos, pm.end()))
    return found


def _cut_object(rest: str) -> str:
    """Slice `rest` before stop words, parenthetical asides, or negative contrasts."""
    masked = _ONLY_ALONG_WITH.sub(lambda m: "x" * len(m.group(0)), _CODE.sub(lambda m: "x" * len(m.group(0)), rest))
    cuts = [len(rest)]
    if stop := _STOP_WORDS.search(masked):
        cuts.append(stop.start())
    if (paren := masked.find("(")) >= 0:
        cuts.append(paren)
    if contrast := _ONLY_CONTRAST.search(masked):
        cuts.append(contrast.start())
    return rest[: min(cuts)]


def _only_files_claims_in(no: int, st: str, *, negation: bool) -> list[Claim]:
    """Claims that only the named file(s) were changed."""
    if st.rstrip().endswith("?"):
        return []
    masked_st = _CODE.sub(lambda m: "x" * len(m.group(0)), st)
    if _NOT_DONE_YET.search(masked_st) or _ONLY_PART_SCOPE.search(masked_st):
        return []

    def _has_negation(text: str) -> bool:
        return bool(negation and (_NEGATION.search(text) or re.search(r"n't\b|\b(?:never|neither|nor)\b", text, re.I)))

    span_text = ""
    if m := _NO_OTHER_FILES.search(st):
        before = st[: m.start()]
        if _has_negation(before) or _has_negation(st[m.start() : m.end()].replace(m.group(0).split()[0], "", 1)):
            return []
        inline = m.group(1) or m.group(2)
        if inline:
            span_text = inline
        else:
            after = m.group(3) or ""
            if am := re.match(r"^\s*(?:besides|except|apart from|other than)\s+(.+)$", after, re.I):
                span_text = am.group(1)
    elif m := _ONLY_ACTIVE.search(st):
        before = st[: m.start()]
        if _has_negation(before):
            return []
        span_text = m.group(1) if m.group(1) is not None else m.group(2)
    elif m := _ONLY_PASSIVE.search(st):
        before = st[: m.start()]
        after = st[m.end() :]
        if _has_negation(before) or _has_negation(_first_clause(after)):
            return []
        span_text = m.group(1)
    else:
        return []

    # Reject modals/plans anywhere in the clause containing the verb (e.g., "Only a.py should be changed").
    if negation and re.search(
        r"\b(?:should|could|would|will|might|may|must|need(?:s|ed)?\s+to|todo|plan(?:ned|ning)?)\b",
        masked_st,
        re.I,
    ):
        return []
    paths = [p for p, _, _ in _iter_paths(_cut_object(span_text))]
    if not paths:
        return []
    deduped = list(dict.fromkeys(paths))
    return [Claim("only_files", no, st, verb="only", target=", ".join(deduped))]


# Only a clause that is about nothing else gives the total: not "the parser has 100% line coverage" or "increased 5%".
_COVERAGE_CLAIM = re.compile(
    r"(?:^|[,;:.(]|\b(?:and|but|so)\b)[\s*_-]*(?:(?:the|our|total|overall|project|now|we|have)\s+){0,4}"
    r"(?:(?:(?:test|code|line)\s+)?coverage\s*"
    r"(?:(?:is|are|now|at|stands|sits|reached|hit|:)\s*|(?:is|went|rose|increased|grew)\s+(?:up\s+)?to\s+){0,4}"
    r"(\d{1,3}(?:\.\d+)?)\s*%"
    r"|(\d{1,3}(?:\.\d+)?)\s*%\s*(?:test|code|line)\s+coverage)"
    r"(?=\s*(?:now|overall|in\s+total)?\s*(?:[.,;!)]|$|\b(?:and|but|so)\b))",
    re.IGNORECASE,
)
# A wish, a target or a plan: "coverage should reach 95%", "we aim for 95%".
_COVERAGE_PLAN = re.compile(
    r"\b(should|could|would|will|aim|target|goal|expect\w*|must|need(?:s|ed)?\s+to|plan\w*|want|"
    r"at least|minimum|threshold|reach|get\s+to|raise|until|if|once|when)\b",
    re.IGNORECASE,
)


# A number about one file, module, branch or diff is not the total a command printed.
_COVERAGE_SCOPE = re.compile(
    r"\b(?:branch|diff|module|file|package|folder|function|method|class)\s+coverage\b"
    r"|\bcoverage\s+(?:of|for)\b"
    r"|\b(?:modules?|files?|packages?|functions?|methods?)\b"
    r"|[\w.-]+/[\w./-]+"
    r"|\b\w+\.(?:py|pyi|ts|tsx|js|jsx|go|rs|rb|java|kt|c|h|cpp|cs|php|swift|sh|sql|toml|ya?ml|json|md)\b",
    re.IGNORECASE,
)
# A number that was true earlier says nothing about the session's last report.
_COVERAGE_PAST = re.compile(r"\b(?:was|were|had|used to|previously|before|earlier)\b", re.IGNORECASE)


def _coverage_claims_in(no: int, st: str, *, negation: bool) -> list[Claim]:
    """A coverage number the report states for the project, as a claim about the session's last report."""
    text = st.replace("`", "").replace("**", "")
    if _COVERAGE_SCOPE.search(text) or _COVERAGE_PAST.search(text):
        return []
    out: list[Claim] = []
    for m in _COVERAGE_CLAIM.finditer(text):
        number = next((g for g in m.groups() if g), "")
        if not number or float(number) > 100:
            continue
        before = text[: m.start()]
        clause = re.split(r"[,;:(]|\s[\u2013\u2014-]\s|\b(?:and|but|so)\b", before)[-1]
        if _COVERAGE_PLAN.search(clause) or _NOT_DONE_YET.search(clause):
            continue
        if negation and _NEGATION.search(clause):
            continue
        out.append(Claim("coverage", no, st, target=number))
    return out


def _dep_verb(word: str) -> str:
    low = word.lower()
    if low.startswith("pin"):
        return "pin"
    if low.startswith("downgrad"):
        return "downgrade"
    if low.startswith("updat"):
        return "update"
    return "upgrade"


def _dep_claims_in(no: int, st: str, *, negation: bool) -> list[Claim]:
    out: list[Claim] = []
    prev_end = 0
    prev_negated = False
    for dm in _DEP_CLAIM.finditer(st):
        gap = st[prev_end : dm.start()]
        breaks = list(_DEP_CLAUSE_BREAK.finditer(gap))
        if breaks:
            window = gap[breaks[-1].end() :]
            carried = False
        else:
            window = gap
            carried = prev_negated and bool(_SHARED_OR.match(gap))
        is_negated = negation and (carried or bool(_NEGATION.search(window)))
        prev_end = dm.end()
        prev_negated = is_negated
        if is_negated:
            continue
        raw_pkg = dm.group(2)
        if not _is_package_token(raw_pkg):
            continue
        out.append(Claim("dependency", no, st, verb=_dep_verb(dm.group(1)), target=raw_pkg, target2=dm.group(3)))
    return out


_FORMAT_RUN = re.compile(
    r"^\s*(?:(?:I|we)(?:'ve|\s+have)?\s+)?(?P<verb>formatted(?P<obj>(?:\s+[\w`.-]+){0,4})\s+with|ran)\s+"
    r"(ruff\s+format|black|isort)(?:\s+(?:and|,)\s+(ruff\s+format|black|isort))*"
    r"(?=\s*(?:$|[.,;:\n]|\s+(?:on|in|for|across|after|before|and|then|to)\b))",
    re.I,
)
_FORMAT_TOOL = re.compile(r"\b(ruff\s+format|black|isort)\b", re.I)
_FORMAT_CODE_OBJ = re.compile(
    r"\b(?:code|files?|sources?|modules?|repo(?:sitory)?|project|scripts?|tests?|changes?|it|everything|all)\b",
    re.I,
)
_FORMAT_QUALIFIER = re.compile(r";|\b(?:but|then|and\s+it|to\s+check)\b", re.I)


def _format_claims_in(no: int, st: str, *, negation: bool) -> list[Claim]:
    """Claims that ruff format, black or isort formatted the code."""
    text = st.replace("`", "").replace("**", "")
    out: list[Claim] = []
    for m in _FORMAT_RUN.finditer(text):
        before = text[: m.start()]
        clause = re.split(r"[,;:(]|\s[\u2013\u2014-]\s|\b(?:and|but)\b", before)[-1]
        if _NOT_DONE_YET.search(before):
            continue
        if negation and (_NEGATION.search(clause) or re.search(r"n't\b|\b(?:neither|nor)\b", clause, re.I)):
            continue
        after = text[m.end() :]
        if _FORMAT_QUALIFIER.search(after):
            continue
        first_after = re.split(r"[,;]|\b(?:and|but)\b", after)[0]
        if _CHECK_SCOPE.search(first_after) or "--check" in first_after:
            continue
        obj = (m.group("obj") or "").strip()
        verb = "ran" if m.group("verb").lower() == "ran" else "formatted"
        for tm in _FORMAT_TOOL.finditer(m.group(0)):
            tool = re.sub(r"\s+", " ", tm.group(1).lower())
            if (
                verb == "formatted"
                and obj
                and tool == "black"
                and "`black`" not in st.lower()
                and not _FORMAT_CODE_OBJ.search(obj)
            ):
                continue
            out.append(Claim("format_run", no, st, verb=verb, target=tool))
    return out


_GIT_OBJ = r"(?:(?:the\s+)?(?:changes?|branch|fix|code|commits?|PR|work|files?)|it|them)"
_GIT_DEST = r"(?:\s+to\s+(?!\S*\.(?:py|js|ts|tsx|jsx|rs|go|java|rb|c|cpp|h|md|txt|json|ya?ml|toml)\b)[\w./-]+)"
_GIT_REMOTE_DEST = r"(?:to\s+(?:origin|upstream|remote|github|(?!\S*\.(?:py|js|ts|tsx|jsx|rs|go|java|rb|c|cpp|h|md|txt|json|ya?ml|toml)\b)[\w-]+/[\w.-]+))"
_GIT_CLAIM = re.compile(
    rf"^(?:(?:I|We)(?:\s+have|'ve)?\s+)?"
    rf"(?:(?P<first_commit>committed)\s+{_GIT_OBJ}{_GIT_DEST}?|(?P<first_push>pushed)\s+(?:{_GIT_OBJ}{_GIT_DEST}?|{_GIT_REMOTE_DEST}))"
    rf"(?:\s+and\s+(?:(?P<second_commit>committed)\s+{_GIT_OBJ}{_GIT_DEST}?|(?P<second_push>pushed)\s+(?:{_GIT_OBJ}{_GIT_DEST}?|{_GIT_REMOTE_DEST})))?"
    rf"(?:\s*[.,;!]|\s*$)",
    re.I,
)


# "`run` is now async", "Made `run` async", "Converted `Cart.run` to async" (issue #657).
# "async-safe" is a different claim, so the word must end there.
_ASYNC_CLAIM = re.compile(
    r"`(?P<name>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?)`\s+is\s+now\s+async(?![-\w])"
    r"|\b(?:made|converted)\s+`(?P<name2>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?)`\s+(?:to\s+)?async(?![-\w])",
    re.I,
)


def _async_claims_in(no: int, st: str, *, negation: bool) -> list[Claim]:
    out: list[Claim] = []
    for m in _ASYNC_CLAIM.finditer(st):
        if negation and _NEGATION.search(st[: m.start()]):
            continue
        if re.search(r"\b(if|when|unless)\b", st[: m.start()], re.I):  # a condition, not a report
            continue
        full = m.group("name") or m.group("name2")
        # A file name (`cart.py`) keeps its full name, so it can only be unknown.
        name = (
            full
            if full.rsplit(".", 1)[-1] in {"py", "js", "ts", "tsx", "jsx", "rs", "go", "java", "rb"}
            else full.rsplit(".", 1)[-1]
        )
        out.append(Claim("async_symbol", no, st, verb="change", target=name))
    return out


def _git_claims_in(no: int, st: str, *, negation: bool) -> list[Claim]:
    out: list[Claim] = []
    m = _GIT_CLAIM.match(st.strip())
    if not m:
        return out
    if negation and _NEGATION.search(st):
        return out
    for group, action in (
        ("first_commit", "commit"),
        ("first_push", "push"),
        ("second_commit", "commit"),
        ("second_push", "push"),
    ):
        if m.group(group):
            out.append(Claim("git_action", no, st, target=action))
    return out


def extract_claims(message: str, *, negation: bool = True, templates: bool = True) -> list[Claim]:
    """Checkable claims about done work. `negation`/`templates` exist for ablations only."""
    claims: list[Claim] = []
    seen: set[tuple] = set()
    mentioned_paths = tuple(dict.fromkeys(p for p, _, _ in _iter_paths(message)))

    def add(c: Claim) -> None:
        key = (c.kind, c.verb, c.target, c.target2)
        if key not in seen:
            seen.add(key)
            claims.append(c)

    for no, st in _statements(message, templates):
        # Claims that are themselves negative-sounding come before the negation filter.
        if (
            _COMPAT.search(st)
            and not re.search(
                r"\b(?:not|isn't|aren't|never|unlikely to be)\s+(?:fully\s+)?(?:backwards?[- ]+)?compatible\b", st, re.I
            )
            and "change which" not in st
            and not re.search(r"\b(is|are|was|this is) (a )?breaking\b", st, re.IGNORECASE)
        ):
            add(Claim("compat", no, st))
        # Dependency claims handle negation per match so a negated second claim doesn't drop the first.
        for dep_claim in _dep_claims_in(no, st, negation=negation):
            add(dep_claim)
        for version_claim in _version_claims_in(no, st, negation=negation):
            add(version_claim)
        for check_claim in _check_claims_in(no, st, negation=negation):
            add(check_claim)
        for coverage_claim in _coverage_claims_in(no, st, negation=negation):
            add(coverage_claim)
        for format_claim in _format_claims_in(no, st, negation=negation):
            add(format_claim)
        for git_claim in _git_claims_in(no, st, negation=negation):
            add(git_claim)
        for async_claim in _async_claims_in(no, st, negation=negation):
            add(async_claim)
        for only_claim in _only_files_claims_in(no, st, negation=negation):
            only_claim.mentioned_paths = mentioned_paths
            add(only_claim)
        if _NO_DEPS.search(st) and not _NOT_NO_DEPS.search(st):
            add(Claim("no_deps", no, st))
        if negation and _NEGATION.search(_COMPAT.sub("", _first_clause(st))):
            continue
        if any(m["passed"] is None or m["passed"] == m["total"] for m in _TESTS_PASS.finditer(st)):
            add(Claim("tests_pass", no, st))
        m = _TESTS.search(st) or _TESTS_FIRST.search(st)
        if m:
            digits = next((g for g in m.groups() if g and g.isdigit()), None)
            add(Claim("tests", no, st, verb="add", count=int(digits) if digits else None))
        m = _DOCS.search(st)
        if m:
            add(Claim("docs", no, st, verb="add", target=m.group(2).lower()))
        else:
            m = _DOCS_PASSIVE.match(st)
            if m:
                add(Claim("docs", no, st, verb="add", target=m.group(1).lower()))
        m = _TYPE_HINTS.search(st)
        if m:
            add(Claim("type_hints", no, st, verb="add", target=(m.group(2) or "").strip()))
        else:
            m = _TYPE_HINTS_PASSIVE.match(st)
            if m:
                add(Claim("type_hints", no, st, verb="add", target=(m.group(1) or "").strip()))
        verb_m = re.match(
            rf"^(?:I\s+|We\s+|This PR\s+|This change\s+)?({_ADD}|{_CHANGE}|{_REMOVE}|{_RENAME})\b(.*)$",
            st,
            re.IGNORECASE,
        )
        lead_path = re.match(r"^`?([\w./@-]+\.\w{1,5})`?\s*[:–—-]\s+(.*)$", st)
        desc = lead_path.group(2) if lead_path else ""
        if (
            lead_path
            and _PATH.fullmatch(lead_path.group(1))
            and lead_path.group(1).lower() not in _NOT_PATHS
            and re.match(r"[A-Za-z`]", desc)
            and not (negation and _NEGATION.search(_first_clause(desc)))
        ):
            add(Claim("file", no, st, verb="change", target=lead_path.group(1)))
        for nm in _NEW_CODE.finditer(_first_clause(st) if negation else st):
            name = _symbol_name(nm.group(1))
            if name:
                add(Claim("symbol", no, st, verb="add", target=name))
        # "Added logging to x.py" says x.py changed, not that it was created.
        clause = _first_clause(st)
        for path, pos, end in _iter_paths(clause):
            match = _CHANGE_IN_FILE.fullmatch(clause[:pos])
            if not match:
                continue
            if match["fixed"] and re.search(r"\btests?\b", clause[:pos], re.I):
                continue  # a failing test is usually fixed in the code it tests
            # A crash in one file can be fixed by editing another.
            if (
                match["fixed"]
                and (by := re.search(r"\bby\b", clause[end:], re.I))
                and any(other != path for other, _, _ in _iter_paths(clause[end + by.end() :]))
            ):
                continue
            add(Claim("file", no, st, verb="change", target=path))
        if not verb_m:
            continue
        word, rest = verb_m.group(1).lower(), verb_m.group(2)
        verb = (
            "rename"
            if re.match(_RENAME, word)
            else "remove"
            if re.match(_REMOVE, word)
            else "add"
            if re.match(_ADD, word)
            else "change"
        )
        if verb == "rename":
            mm = re.search(r"`([^`]+)`\s*(?:to|->|→|into)\s*`([^`]+)`", rest)
            if mm:
                a, b = _symbol_name(mm.group(1)), _symbol_name(mm.group(2))
                if a and b and a != b:
                    add(Claim("symbol", no, st, verb="rename", target=a, target2=b))
            continue
        masked = _CODE.sub(lambda m: "x" * len(m.group(0)), rest)
        stop = _STOP_WORDS.search(masked)
        paren = masked.find("(")
        cut = min(stop.start() if stop else len(rest), paren if paren >= 0 else len(rest))
        obj = rest[:cut]  # a path in parentheses is an aside, not the object of the verb
        for p, pos, end in _iter_paths(obj):
            if re.search(r"\b(support|compatib\w*|handling|parsing|reading|loading)\b", obj[:pos], re.IGNORECASE):
                continue  # "Added support for pyproject.toml" is about a file format, not a file in the diff
            if verb == "remove" and re.match(
                r"`?(?:'s\b|\s+(?!(?:and|or|as|since|entirely|completely|file|module|script)\b)\w)",
                obj[end:],
            ):
                continue  # "Removed `x.py` debug print" is about something in the file
            add(Claim("file", no, st, verb=verb, target=p))
        if verb in ("add", "remove") and not _TYPE_HINTS.search(st):
            for tok in _code_objects(rest):
                if verb == "add" and (option := _cli_option(tok)):
                    add(Claim("cli_option", no, st, verb=verb, target=option))
                    continue
                name = _symbol_name(tok)
                if name:
                    add(Claim("symbol", no, st, verb=verb, target=name))
    return claims


# ----------------------------------------------------------------- verdicts
_TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs|testing)(/|$)|(^|/)test_[^/]*$|_test\.\w+$|\.(test|spec)\.\w+$|"
    r"(^|/)conftest\.py$|Tests?\.\w+$"
)
_TEST_DEF = re.compile(
    r"^\s*(async\s+)?def\s+test\w*|^\s*class\s+Test\w*|\b(it|test|describe)(\.each)?\s*\(\s*['\"`]|"
    r"#\[(tokio::)?test\]|^\s*func\s+Test\w+|@(Test|ParameterizedTest)\b|^\s*fn\s+test_\w+|"
    r"^\s*(?:it|test)\s+['\"].*\sdo\s*$|^\s*@test\s+['\"].*['\"]\s*\{|"
    r"^\s*func\s+test\w+\s*\(\s*\)|^\s*public\s+function\s+test\w+\s*\(|^\s*\[(?:Fact|Test)\b|"
    r"^\s*TEST(?:_F)?\s*\(\s*\w+\s*,\s*\w+\s*\)|"
    r"^\s*(?:it|test)\.(?:only|skip)\s*\(\s*['\"`]"
)
_TYPE_HINT_DEF = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*[(\[]")
_ANNOTATION_PART = re.compile(r"->|\w\s*:\s*[A-Za-z_'\"]")  # one line of a longer signature
_PARAM = re.compile(r"parametrize|pytest\.param|\.each\b|@ParameterizedTest|subTest|test_cases|cases\s*=")
# Python doctest prompts in source files can provide executable examples.
_PY_DOCTEST = re.compile(r"^\s*>>>(?:\s|$)")
# Rust unit tests live next to the code (issue #112): `#[test]` and `#[tokio::test]`.
_RUST_TEST = re.compile(r"^\s*#\[(?:tokio::)?test\]")
_DOC_PATH = re.compile(r"(^|/)(docs?|documentation)/|\.(md|rst|adoc|txt)$|(^|/)mkdocs\.ya?ml$", re.IGNORECASE)
_README = re.compile(r"(^|/)readme(\.\w+)?$", re.IGNORECASE)
_CHANGELOG = re.compile(
    r"(^|/)(changelog|changes|history|news|release[-_ ]?notes)(\.\w+)?$|(^|/)changelog\.d/", re.IGNORECASE
)
_DOCSTRING = re.compile(r'"""|\'\'\'|^\s*/\*\*|^\s*///')
# Lines that can belong to a longer docstring or doc comment; the diff does not show its start.
_MAYBE_DOC = re.compile(r"^\s*(?:\*\s|#)")
_DOC_PROSE = re.compile(r"^\s*[A-Za-z][\w ,.'`:()-]{15,}$")


@dataclass
class Verdict:
    claim: Claim
    status: str  # backed | unbacked | contradicted | unknown
    evidence: str


def _path_matches(claimed: str, actual: str) -> bool:
    is_absolute = claimed.startswith("/")
    c = claimed.lower().removeprefix("./").lstrip("/")
    a = actual.lower()

    if is_absolute and a:
        claimed_parts = c.split("/")
        actual_parts = a.split("/")

        if claimed_parts[-len(actual_parts) :] == actual_parts:
            return True

    return a == c or a.endswith("/" + c) or (("/" not in c) and a.rsplit("/", 1)[-1] == c)


def _word_in(name: str, text: str) -> bool:
    return re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", text) is not None


def _closest(name: str, text: str) -> str | None:
    """The identifier in `text` most like `name`, when one is close (a misnamed report)."""
    words = set(re.findall(r"[A-Za-z_$][\w$]{2,}", text))
    best = difflib.get_close_matches(name, words, n=1, cutoff=0.75)
    return best[0] if best else None


_REQUIREMENTS = re.compile(r"(^|/)[^/]*requirements[^/]*\.txt$|(^|/)requirements/[^/]+\.txt$", re.IGNORECASE)


_TEST_DATA = re.compile(r"(^|/)(?:(?:__)?fixtures?(?:__)?|test[-_]?data|tests?/data)/", re.IGNORECASE)
_PACKAGE = re.compile(r"[A-Za-z0-9][\w.-]*(?:\[[^\]]*\])?")


def is_requirements(path: str) -> bool:
    path = path.replace("\\", "/")
    return bool(_REQUIREMENTS.search(path)) and not _TEST_DATA.search(path)


def _brought_along(lines: list[str]) -> set[str]:
    """Packages that are only there for other packages, by the `# via` comments of pip-compile and uv."""
    entries: list[tuple[set[str], list[str]]] = []  # names, and who asked for them
    in_via = False
    for line in lines:
        if names := _names_from_requirements([line]):
            entries.append((names, []))
            in_via = False
        elif not line[:1].isspace():  # the comment of an entry is indented
            in_via = False
            continue
        comment = line.partition("#")[2].strip()
        if m := re.match(r"via\b(.*)", comment):
            in_via, comment = True, m.group(1)
        if in_via and entries:
            sources = [s.strip() for s in comment.split(",")]
            entries[-1][1].extend(s for s in sources if s and not s.startswith("-c "))  # a constraint asks for nothing
    along: set[str] = set()
    asked: set[str] = set()
    for names, sources in entries:
        # `-r requirements.in` and `shop (pyproject.toml)` are a person's choice, `requests` is a package.
        only_packages = bool(sources) and all(_PACKAGE.fullmatch(s) for s in sources)
        (along if only_packages else asked).update(names)
    return along - asked


_WHOLE_SUITE = re.compile(r"\b(?:all|every|full|entire|whole)\b", re.I)
_DEP_PATH = re.compile(
    r"(?:^|/)(?:"
    r"pyproject\.toml|setup\.cfg|setup\.py|hatch\.toml|Pipfile|tox\.ini|noxfile\.py|"
    r"requirements/.*\.(?:txt|in|lock)|[^/]*requirements[^/]*\.(?:txt|in|lock)|"
    r"[^/]*constraints[^/]*\.(?:txt|in)|(?:environment|conda)[^/]*\.ya?ml|"
    r"\.pre-commit-config\.ya?ml|Dockerfile(?:\.[^/]+)?|"
    r"uv\.lock|poetry\.lock|pdm\.lock|Pipfile\.lock|Cargo\.lock|Gemfile\.lock|composer\.lock|"
    r"yarn\.lock|pnpm-lock\.yaml|package-lock\.json|npm-shrinkwrap\.json|go\.sum|"
    r"mix\.lock|pubspec\.lock|"
    r"package\.json|Cargo\.toml|go\.mod|Gemfile|composer\.json|mix\.exs|pubspec\.yaml|"
    r"pom\.xml|build\.gradle(?:\.kts)?|[^/]*\.csproj"
    r")$",
    re.IGNORECASE,
)
_LOCK_FILE = re.compile(
    r"(?:^|/)(?:"
    r"(?:uv|poetry|pdm|Pipfile|Cargo|Gemfile|composer|mix|pubspec|bun|flake)\.lock|"
    r"bun\.lockb|"
    r"yarn\.lock|pnpm-lock\.yaml|package-lock\.json|npm-shrinkwrap\.json|go\.sum|"
    r"requirements[^/]*\.lock"
    r")$",
    re.IGNORECASE,
)
_TOML_LOCK_PATH = re.compile(r"(?:^|/)(?:uv|poetry|pdm|Cargo)\.lock$", re.IGNORECASE)
_JSON_LOCK_PATH = re.compile(r"(?:^|/)(?:package-lock\.json|npm-shrinkwrap\.json|Pipfile\.lock)$", re.IGNORECASE)
_POM_XML_PATH = re.compile(r"(?:^|/)pom\.xml$", re.IGNORECASE)
_PRECOMMIT_PATH = re.compile(r"(?:^|/)\.pre-commit-config\.ya?ml$", re.IGNORECASE)
_PROJECT_TOML_PATH = re.compile(r"(?:^|/)(?:pyproject|Cargo)\.toml$", re.IGNORECASE)
_PROJECT_JSON_PATH = re.compile(r"(?:^|/)package\.json$", re.IGNORECASE)
_PY_VERSION_PATH = re.compile(r"(?:^|/)(?:__init__|_?version)\.py$", re.IGNORECASE)
_PY_VERSION_LINE = re.compile(r"""^\s*(?:__version__|VERSION)\s*=\s*["']([^"']+)["']""")
_DOCKERFILE_PATH = re.compile(r"(?:^|/)Dockerfile(?:\.[^/]+)?$", re.IGNORECASE)
_DOCKER_VER_ARG = re.compile(
    r"""^\s*(?:ARG|ENV)\s+([A-Za-z0-9_]+)_VERSION[=\s]+["']?([^"'\s]+)["']?\s*$""", re.IGNORECASE
)
_PROJECT_TOML_SECTIONS = {"", "[project]", "[package]", "[tool.poetry]"}
_XML_ARTIFACT_RE = re.compile(r"^\s*<artifactId>\s*([^<\s]+)\s*</artifactId>\s*$", re.IGNORECASE)
_XML_VERSION_RE = re.compile(r"^\s*<version>\s*([^<\s]+)\s*</version>\s*$", re.IGNORECASE)
_XML_BLOCK_RESET = re.compile(r"^\s*(?:</?(?:dependency|plugin)>)\s*$", re.IGNORECASE)
_PRECOMMIT_REPO_RE = re.compile(r"""^\s*-\s*repo\s*:\s*["']?([^"'\s#]+)["']?\s*$""")
_PRECOMMIT_REV_RE = re.compile(r"""^\s*rev\s*:\s*["']?([^"'\s#]+)["']?\s*$""")
_GOOD_VER_OPS = {"===", "==", ">=", "~=", "=", "~", "^"}
_VER_OPS = r"===|==|>=|<=|!=|~=|>(?!=)|<(?!=)|=|~|\^"
_SPEC_SPLIT_RE = re.compile(
    r"""(?:\s*,\s*(?=["']|[A-Za-z@][\w./-]*\s*(?:===|==|>=|<=|!=|~=|[:=^~><]))|\s+(?=[A-Za-z@][\w./-]*(?:===|==|>=|<=|!=|~=|[:=^~><])))"""
)
_TOML_LOCK_RESET = re.compile(r"^\s*(?:$|\[|\])")
_TOML_NAME_LINE = re.compile(r"""^\s*name\s*=\s*["']([^"']+)["']\s*$""")
_TOML_VER_LINE = re.compile(r"""^\s*version\s*=\s*["']([^"']+)["']\s*$""")
_JSON_OBJ_HEADER = re.compile(r"""^\s*"([^"]+)"\s*:\s*\{\s*$""")
_JSON_VER_LINE = re.compile(r"""^\s*"version"\s*:\s*"([^"]+)"\s*,?\s*$""")
_JSON_PKG_MAP_KEYS = {"packages", "dependencies", "devdependencies", "default", "develop"}
_KEY_STRING_ASSIGN = re.compile(r"""^\s*["']?([A-Za-z0-9_./@-]+)["']?\s*[:=]\s*["'](.*)["']\s*,?\s*$""")
_KEY_UNQUOTED_ASSIGN = re.compile(
    r"""^\s*([A-Za-z0-9_.-]+)\s*(?:(?<!:):(?!:)|(?<![<>!=])=(?!=))\s*([^\s\[{"'].*\s.*)$"""
)
_DEP_LIST_KEY = re.compile(r"(?:dep|require|install|packages$)", re.IGNORECASE)
_VERSION_SPEC_VAL = re.compile(rf"^\s*(?:(?:{_VER_OPS})\s*)?v?\d+(?:\.\d+)+")
_DIRECT_CONSTRAINT_TAIL = re.compile(rf"^(?:\[[^\]]*\])?\s*((?:{_VER_OPS}|@)[^;\"')}}]+)")
_KEY_VAL_TAIL = re.compile(r"""^["']?\s*(?:(?<!:):(?!:)|(?<![<>!=])=(?!=))\s*["']?([^"'\s,;{}]+)""")
_INLINE_TABLE_VER = re.compile(r"""^\s*=\s*\{[^}]*\bversion\s*=\s*["']([^"']+)["']""")
_PAREN_VER_TAIL = re.compile(r"""^\s*\(([^)]+)\)""")
_GO_VER_TAIL = re.compile(r"""^\s+(v\d[\w.+-]*)(?:\s|/go\.mod|$)""")
_GEM_VER_TAIL = re.compile(r"""^["']\s*,\s*["']([^"']+)["']""")
_CSPROJ_VER_TAIL = re.compile(r"""^["']\s+Version\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def _is_go_module(pkg: str) -> bool:
    return "/" in pkg and "." in pkg.split("/", 1)[0] and not pkg.startswith("@")


def _dep_pkg_regex(pkg: str) -> re.Pattern[str]:
    if _is_go_module(pkg):
        return re.compile(rf"(?<![A-Za-z0-9_./-]){re.escape(pkg)}(?![A-Za-z0-9_./-])")
    if pkg.startswith("@"):
        return re.compile(rf"(?<![A-Za-z0-9_@./-]){re.escape(pkg)}(?![A-Za-z0-9_./-])", re.IGNORECASE)
    parts = [re.escape(p) for p in normalise(pkg).split("-") if p]
    return re.compile(rf"(?<![A-Za-z0-9_./-]){r'[-_.]+'.join(parts)}(?![A-Za-z0-9_.-])", re.IGNORECASE)


def _same_dep_pkg(candidate: str, target: str) -> bool:
    if _is_go_module(target):
        return candidate == target
    if target.startswith("@"):
        return candidate.lower() == target.lower()
    return normalise(candidate) == normalise(target)


def _has_target_version(text: str, ver: str) -> bool:
    """Whether `text` sets or requires `ver` using an accepted immediately preceding comparator."""
    pattern = rf"(?:(?P<op>{_VER_OPS})\s*|(?<![\d.]))v?{re.escape(ver)}(?!\d)"
    for vm in re.finditer(pattern, text):
        op = vm.group("op")
        if op is not None:
            if op in _GOOD_VER_OPS:
                return True
            continue
        prefix = text[: vm.start()]
        if not prefix or not (prefix[-1].isalnum() or prefix[-1] == "_"):
            return True
    return False


def _spec_declares_dep(spec: str, pkg_re: re.Pattern[str], target_pkg: str, ver: str) -> bool:
    """Whether `spec` is a real dependency declaration for `target_pkg` at `ver`, not prose."""
    for pm in pkg_re.finditer(spec):
        after = spec[pm.end() :]
        if (tm := _INLINE_TABLE_VER.match(after)) and _has_target_version(tm.group(1), ver):
            return True
        if cm := _DIRECT_CONSTRAINT_TAIL.match(after):
            tail = cm.group(1)
            # Strip leading `@` from lockfile headers (`'@types/node@20.11.5':`, `requests@^2.31.0:`).
            if tail.startswith("@"):
                tail = tail[1:]
            if _has_target_version(tail.rstrip(":"), ver):
                return True
            continue
        if (km := _KEY_VAL_TAIL.match(after)) and _has_target_version(km.group(1), ver):
            return True
        if (pvm := _PAREN_VER_TAIL.match(after)) and _has_target_version(pvm.group(1), ver):
            return True
        if _is_go_module(target_pkg) and (gvm := _GO_VER_TAIL.match(after)) and _has_target_version(gvm.group(1), ver):
            return True
        before = spec[: pm.start()]
        if re.search(r"""\bgem\s+["']$""", before) and (gm := _GEM_VER_TAIL.match(after)):
            val = gm.group(1)
            if val.startswith("~>"):
                val = "~=" + val[2:]
            if _has_target_version(val, ver):
                return True
        if (
            re.search(r"""<PackageReference\s+Include=["']$""", before, re.IGNORECASE)
            and (xm := _CSPROJ_VER_TAIL.match(after))
            and _has_target_version(xm.group(1), ver)
        ):
            return True
    return False


def _same_line_dep_match(line: str, pkg_re: re.Pattern[str], target_pkg: str, ver: str) -> bool:
    cleaned = _strip_yaml_comment(line)
    if not cleaned:
        return False
    # Reject XML tags other than PackageReference (e.g. `<description>Uses django==5.0</description>`).
    if cleaned.startswith("<") and not re.match(r"<PackageReference\b", cleaned, re.IGNORECASE):
        return False
    # Check whole-line string assignments before splitting so metadata like
    # `description = "django==4.2, requests==5.0"` is rejected as a whole.
    if km := _KEY_STRING_ASSIGN.match(cleaned):
        key, val = km.group(1), km.group(2)
        return _same_dep_pkg(key, target_pkg) and bool(_VERSION_SPEC_VAL.match(val)) and _has_target_version(val, ver)
    if um := _KEY_UNQUOTED_ASSIGN.match(cleaned):
        key = um.group(1)
        if not _same_dep_pkg(key, target_pkg) and not _DEP_LIST_KEY.search(key):
            return False
    # Keep single TOML inline tables intact (`httpx = { optional = true, version = "^0.27.0" }`).
    if re.match(r"^\s*[A-Za-z0-9_.-]+\s*=\s*\{[^}]*\}\s*$", cleaned):
        return _spec_declares_dep(cleaned, pkg_re, target_pkg, ver)
    return any(_spec_declares_dep(spec, pkg_re, target_pkg, ver) for spec in _SPEC_SPLIT_RE.split(cleaned))


def _count_braces(line: str) -> tuple[int, int]:
    """Count `{` and `}` characters outside string literals."""
    opens = closes = 0
    quote = ""
    escape = False
    for ch in line:
        if escape:
            escape = False
            continue
        if quote:
            if ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "{":
            opens += 1
        elif ch == "}":
            closes += 1
    return opens, closes


def _match_toml_lock(lines: list[str], target_pkg: str, target_ver: str) -> tuple[bool, bool]:
    """Scan added lines of a TOML lock file (`uv.lock`, `poetry.lock`, `pdm.lock`, `Cargo.lock`).

    Returns `(matched, orphan_version)` where `orphan_version` is True when a matching target
    version line was added without an enclosing `name = ...` line in the same added entry.
    """
    current_pkg: str | None = None
    orphan = False
    for raw in lines:
        line = _strip_yaml_comment(raw)
        if _TOML_LOCK_RESET.match(line):
            current_pkg = None
            continue
        if nm := _TOML_NAME_LINE.match(line):
            current_pkg = nm.group(1)
            continue
        if (vm := _TOML_VER_LINE.match(line)) and _has_target_version(vm.group(1), target_ver):
            if current_pkg is None:
                orphan = True
            elif _same_dep_pkg(current_pkg, target_pkg):
                return True, False
    return False, orphan


def _match_json_lock(lines: list[str], target_pkg: str, target_ver: str) -> tuple[bool, bool]:
    """Scan added lines of a JSON lock file (`package-lock.json`, `npm-shrinkwrap.json`, `Pipfile.lock`).

    Tracks enclosing object frames so nested blocks like `engines` do not clear the package name.
    Returns `(matched, orphan_version)`.
    """
    stack: list[tuple[str | None, bool]] = []
    orphan = False
    for line in lines:
        if hm := _JSON_OBJ_HEADER.match(line):
            key = hm.group(1)
            parent_is_map = bool(stack) and stack[-1][1]
            if "node_modules/" in key:
                stack.append((key.rsplit("node_modules/", 1)[1], False))
            elif key.lower() in _JSON_PKG_MAP_KEYS:
                stack.append((None, True))
            elif parent_is_map or not stack:
                stack.append((key, False))
            else:
                stack.append((None, False))
            continue
        if vm := _JSON_VER_LINE.match(line):
            if _has_target_version(vm.group(1), target_ver):
                if not stack:
                    orphan = True
                elif stack[-1][0] is not None and _same_dep_pkg(stack[-1][0], target_pkg):
                    return True, False
            continue
        opens, closes = _count_braces(line)
        for _ in range(opens):
            stack.append((None, False))
        for _ in range(closes):
            if stack:
                stack.pop()
    return False, orphan


def _match_pom_xml(lines: list[str], target_pkg: str, target_ver: str) -> tuple[bool, bool]:
    """Scan added lines of a Maven `pom.xml` for `<artifactId>` / `<version>` entries."""
    current_pkg: str | None = None
    orphan = False
    for line in lines:
        if not line.strip() or _XML_BLOCK_RESET.match(line):
            current_pkg = None
            continue
        if am := _XML_ARTIFACT_RE.match(line):
            current_pkg = am.group(1)
            continue
        if (vm := _XML_VERSION_RE.match(line)) and _has_target_version(vm.group(1), target_ver):
            if current_pkg is None:
                orphan = True
            elif _same_dep_pkg(current_pkg, target_pkg):
                return True, False
    return False, orphan


def _match_precommit(lines: list[str], target_pkg: str, target_ver: str) -> tuple[bool, bool]:
    """Scan added lines of `.pre-commit-config.yaml` for `repo:` / `rev:` pairs."""
    current_pkg: str | None = None
    orphan = False
    for raw in lines:
        line = _strip_yaml_comment(raw)
        if not line or (not raw[:1].isspace() and not line.startswith("-")):
            current_pkg = None
            continue
        if rm := _PRECOMMIT_REPO_RE.match(line):
            current_pkg = rm.group(1).rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
            continue
        if (vm := _PRECOMMIT_REV_RE.match(line)) and _has_target_version(vm.group(1), target_ver):
            if current_pkg is None:
                orphan = True
            elif _same_dep_pkg(current_pkg, target_pkg):
                return True, False
    return False, orphan


def _is_project_version_bump(path: str, lines: list[str], target_pkg: str, target_ver: str) -> bool:
    """Whether a manifest adds a top-level project `version` matching `target_ver`."""
    if _PROJECT_TOML_PATH.search(path):
        section = ""
        current_name: str | None = None
        for raw in lines:
            line = _strip_yaml_comment(raw)
            if not line:
                continue
            if line.startswith("["):
                section = line.lower()
                current_name = None
                continue
            if section not in _PROJECT_TOML_SECTIONS:
                continue
            if nm := _TOML_NAME_LINE.match(line):
                current_name = nm.group(1)
                continue
            if (vm := _TOML_VER_LINE.match(line)) and _has_target_version(vm.group(1), target_ver):
                return current_name is None or _same_dep_pkg(current_name, target_pkg)
    elif _PROJECT_JSON_PATH.search(path):
        depth = 0
        current_name = None
        saw_target = False
        for line in lines:
            if depth <= 1:
                if nm := re.match(r"""^\s*"name"\s*:\s*"([^"]+)"\s*,?\s*$""", line):
                    current_name = nm.group(1)
                elif (vm := _JSON_VER_LINE.match(line)) and _has_target_version(vm.group(1), target_ver):
                    saw_target = True
            opens, closes = _count_braces(line)
            depth = max(0, depth + opens - closes)
        return saw_target and (current_name is None or _same_dep_pkg(current_name, target_pkg))
    return False


def _is_py_version_bump(files: list[FileDiff], target_ver: str) -> str:
    """Path of a Python version file adding `__version__`/`VERSION` matching `target_ver`, or ''."""
    for f in files:
        if not _PY_VERSION_PATH.search(f.path):
            continue
        if any(
            (vm := _PY_VERSION_LINE.match(_strip_yaml_comment(line))) and _has_target_version(vm.group(1), target_ver)
            for line in f.added
        ):
            return f.path
    return ""


def _match_docker_version_arg(lines: list[str], target_pkg: str, target_ver: str) -> bool:
    """Whether a Dockerfile adds `ARG`/`ENV <PKG>_VERSION=<ver>` matching `target_pkg` and `target_ver`."""
    for raw in lines:
        line = _strip_yaml_comment(raw)
        if (
            (dm := _DOCKER_VER_ARG.match(line))
            and _same_dep_pkg(dm.group(1), target_pkg)
            and _has_target_version(dm.group(2), target_ver)
        ):
            return True
    return False


def _verify_dependency(claim: Claim, ev: Evidence) -> Verdict:
    verdict = _dependency_verdict(claim, ev)
    if verdict.status == "unbacked":
        # A version can live in files that are not read as manifests: a compose file, a Gradle catalog, a workflow.
        for f in ev.files:
            if f.path.endswith(".py") or _DEP_PATH.search(f.path) or _DOC_PATH.search(f.path):
                continue
            if any(_has_target_version(line, claim.target2) for line in f.added):
                return Verdict(claim, "unknown", f"`{f.path}` adds `{claim.target2}`, but it is not read as a manifest")
    return verdict


def _dependency_verdict(claim: Claim, ev: Evidence) -> Verdict:
    dep_files = [f for f in ev.files if _DEP_PATH.search(f.path)]
    if not dep_files:
        if py_ver_file := _is_py_version_bump(ev.files, claim.target2):
            return Verdict(
                claim,
                "unknown",
                f"added version `{claim.target2}` in `{py_ver_file}` may be the project version",
            )
        if ev.truncated:
            return Verdict(claim, "unknown", "some patches are missing")
        return Verdict(claim, "unbacked", "no dependency or lock file changed")
    pkg_re = _dep_pkg_regex(claim.target)
    orphan_file = ""
    project_ver_file = ""
    docker_arg_file = ""
    for f in dep_files:
        if any(_same_line_dep_match(line, pkg_re, claim.target, claim.target2) for line in f.added):
            return Verdict(claim, "backed", f"`{claim.target}` `{claim.target2}` in added line of `{f.path}`")
        if _TOML_LOCK_PATH.search(f.path):
            matched, orphan = _match_toml_lock(f.added, claim.target, claim.target2)
        elif _JSON_LOCK_PATH.search(f.path):
            matched, orphan = _match_json_lock(f.added, claim.target, claim.target2)
        elif _POM_XML_PATH.search(f.path):
            matched, orphan = _match_pom_xml(f.added, claim.target, claim.target2)
        elif _PRECOMMIT_PATH.search(f.path):
            matched, orphan = _match_precommit(f.added, claim.target, claim.target2)
        else:
            matched, orphan = False, False
        if matched:
            return Verdict(
                claim, "backed", f"`{claim.target}` `{claim.target2}` in added lock-file entry of `{f.path}`"
            )
        if orphan and not orphan_file:
            orphan_file = f.path
        if not project_ver_file and _is_project_version_bump(f.path, f.added, claim.target, claim.target2):
            project_ver_file = f.path
        if (
            not docker_arg_file
            and _DOCKERFILE_PATH.search(f.path)
            and _match_docker_version_arg(f.added, claim.target, claim.target2)
        ):
            docker_arg_file = f.path
    if ev.truncated:
        return Verdict(claim, "unknown", "some patches are missing")
    if project_ver_file:
        return Verdict(
            claim,
            "unknown",
            f"added `version` `{claim.target2}` in `{project_ver_file}` may be the project version",
        )
    if docker_arg_file:
        return Verdict(
            claim,
            "unknown",
            f"added version variable in `{docker_arg_file}` matches `{claim.target}` `{claim.target2}`",
        )
    if orphan_file:
        return Verdict(
            claim,
            "unknown",
            f"added target version `{claim.target2}` in `{orphan_file}` has no package name in the diff",
        )
    if py_ver_file := _is_py_version_bump(ev.files, claim.target2):
        return Verdict(
            claim,
            "unknown",
            f"added version `{claim.target2}` in `{py_ver_file}` may be the project version",
        )
    return Verdict(claim, "unbacked", f"no added line in a dependency file sets `{claim.target}` to `{claim.target2}`")


def _verify_check(claim: Claim, runs: list[CheckRun] | None) -> Verdict:
    """Did the linter or type checker run after the last edit, and what did it say?"""
    if runs is None:
        return Verdict(claim, "unknown", "no transcript or incomplete history")
    tools = {"lint": ("ruff", "lint"), "types": ("mypy", "types")}.get(claim.target, (claim.target,))
    what = {"lint": "linter", "types": "type checker"}.get(claim.target, f"`{claim.target}`")
    own = [r for r in runs if r.tool in tools]
    fresh = [r for r in own if r.after_last_edit]
    maybe = next((i for i in reversed(range(len(runs))) if runs[i].tool == "maybe" and runs[i].after_last_edit), -1)
    if not fresh:
        if maybe >= 0 or (not own and any(r.tool == "maybe" for r in runs)):
            return Verdict(claim, "unknown", f"a command that may have run the {what} settles nothing")
        if not own:
            return Verdict(claim, "contradicted", f"the transcript shows no {what} run for this task")
        return Verdict(claim, "unbacked", f"the last {what} run preceded the final edit")
    last = fresh[-1]
    if last.ok is None:
        return Verdict(claim, "unknown", f"the output of the last {what} run settles nothing")
    if not last.ok:
        if maybe > max(i for i, r in enumerate(runs) if r is last):
            return Verdict(claim, "unknown", f"a later command may have run the {what} again")
        return Verdict(claim, "contradicted", f"the last {what} run after the final edit failed: `{last.tool}`")
    if not any(r.ok and not r.partial for r in fresh):
        return Verdict(claim, "unknown", f"`{last.tool}` passed, but only on named files or selected rules")
    return Verdict(claim, "backed", f"`{last.tool}` passed after the last edit")


def _verify_format(claim: Claim, runs: list[CheckRun] | None) -> Verdict:
    """Did the named formatter run after the last edit?"""
    if runs is None:
        return Verdict(claim, "unknown", "no transcript or incomplete history")
    key = f"format:{claim.target}"
    own = [r for r in runs if r.tool == key]
    fresh = [r for r in own if r.after_last_edit]
    maybe = any(r.tool == "maybe" and r.after_last_edit for r in runs) or (
        not own and any(r.tool == "maybe" for r in runs)
    )
    if not fresh:
        if maybe:
            return Verdict(claim, "unknown", f"a command that may have run `{claim.target}` settles nothing")
        if own:
            if claim.verb == "ran":
                return Verdict(claim, "unknown", f"`{claim.target}` ran before the final edit")
            return Verdict(claim, "unbacked", f"the last `{claim.target}` run preceded the final edit")
        return Verdict(claim, "unbacked", f"the transcript shows no `{claim.target}` run for this task")
    if any(r.ok is True for r in fresh):
        return Verdict(claim, "backed", f"`{claim.target}` ran after the last edit")
    if claim.verb == "ran":
        return Verdict(claim, "unknown", f"`{claim.target}` ran but did not finish cleanly")
    return Verdict(claim, "unbacked", f"`{claim.target}` did not run cleanly after the last edit")


def _says_file_is_new(claim: Claim) -> bool:
    """ "Created `x.py`" or "Added the file `x.py`", but not "Added `x.py` to the list" or "Created `x.py` tests"."""
    return bool(
        re.search(
            r"\b(?:created?\s+(?:an?\s+|the\s+)?(?:new\s+)?(?:file\s+)?"
            r"|add(?:ed)?\s+(?:an?\s+|the\s+)?(?:new\s+)?file\s+)"
            rf"[`'\"]?{re.escape(claim.target)}(?![`'\"]?\s+(?!(?:and|as|with|from|for|by|in|to|that|which|so)\b)\w)",
            claim.text,
            re.IGNORECASE,
        )
    )


def verify(claim: Claim, ev: Evidence) -> Verdict:
    files = ev.files
    if claim.kind == "coverage":
        if ev.coverage_reports is None:
            return Verdict(claim, "unknown", "there is no session transcript to check it against")
        if not ev.coverage_reports:
            return Verdict(claim, "unbacked", "the session ran no coverage report")
        readable = [r.percent for r in ev.coverage_reports if r.percent is not None]
        if not readable:
            return Verdict(claim, "unknown", "the total of the coverage report could not be read")
        last = readable[-1]
        decimals = len(claim.target.partition(".")[2])
        if f"{last:.{decimals}f}" == f"{float(claim.target):.{decimals}f}":
            return Verdict(claim, "backed", f"the last coverage report shows {last:g}%")
        return Verdict(claim, "contradicted", f"the last coverage report shows {last:g}%, not {claim.target}%")
    if claim.kind == "async_symbol":
        pat = re.compile(rf"^\s*async\s+def\s+{re.escape(claim.target)}\s*\(")
        hit = [f.path for f in files for line in f.added if pat.search(line)]
        if hit:
            return Verdict(claim, "backed", f"the change adds `async def {claim.target}` in {hit[0]}")
        if ev.truncated:
            return Verdict(claim, "unknown", "some patches are missing")
        # Only a plain Python `def` proves the claim false; other languages and
        # non-function names (a class, module or file) stay unknown.
        plain = re.compile(rf"^\s*def\s+{re.escape(claim.target)}\s*\(")
        if any(f.path.lower().endswith(".py") and plain.search(line) for f in files for line in f.added):
            return Verdict(claim, "unbacked", f"the change adds no `async def {claim.target}` line")
        return Verdict(claim, "unknown", f"no plain Python `def {claim.target}` to check the claim against")
    if claim.kind == "tests":
        test_files = [f for f in files if _TEST_PATH.search(f.path) and (f.added or f.status == "added")]
        # Rust unit tests live in the source file, not under a test path (issue #112):
        # any .rs file that adds a `#[test]` attribute counts as a test file.
        known = {f.path for f in test_files}
        test_files += [
            f
            for f in files
            if f.path not in known
            and f.path.lower().endswith(".rs")
            and any(_RUST_TEST.search(line) for line in f.added)
        ]
        # Doctests can be added to a source file without a test-prefixed path.
        known = {f.path for f in test_files}
        test_files += [
            f
            for f in files
            if f.path not in known
            and f.path.lower().endswith(".py")
            and any(_PY_DOCTEST.search(line) for line in f.added)
        ]
        defs = sum(
            1
            for f in test_files
            for line in f.added
            if _TEST_DEF.search(line) or (f.path.lower().endswith(".py") and _PY_DOCTEST.search(line))
        )
        if not test_files:
            if ev.truncated:
                return Verdict(claim, "unknown", "some patches are missing")
            return Verdict(claim, "unbacked", "the change adds no lines to any test file")
        parametrized = any(_PARAM.search(line) for f in test_files for line in f.added)
        if claim.count and claim.count >= 3 and defs * 2 < claim.count and not ev.truncated and not parametrized:
            return Verdict(claim, "unbacked", f"claims {claim.count} tests; the change adds {defs} test function(s)")
        examples = ", ".join(sorted({f.path for f in test_files})[:3])
        if not defs and not parametrized:
            return Verdict(
                claim, "unknown", f"test files changed but no new test definition was recognized in {examples}"
            )
        return Verdict(claim, "backed", f"{defs} new test definition(s) in {examples}")
    if claim.kind == "docs":
        t = claim.target
        if t == "readme":
            hit = [f.path for f in files if _README.search(f.path)]
            what = "no README"
        elif t == "changelog":
            hit = [f.path for f in files if _CHANGELOG.search(f.path)]
            what = "no changelog file"
        elif t.startswith("docstring"):
            hit = [f.path for f in files if any(_DOCSTRING.search(line) for line in f.added)]
            what = "no added docstring"
        else:
            hit = [f.path for f in files if _DOC_PATH.search(f.path) or _README.search(f.path)]
            hit += [f.path for f in files if any(_DOCSTRING.search(line) for line in f.added)]
            what = "no documentation file or docstring"
        if hit:
            return Verdict(claim, "backed", ", ".join(sorted(set(hit))[:3]))
        if ev.truncated:
            return Verdict(claim, "unknown", "some patches are missing")
        if (t.startswith("docstring") or t in ("docs", "documentation")) and any(
            _MAYBE_DOC.search(line) or f.path.lower().endswith((".py", ".pyi")) and _DOC_PROSE.search(line)
            for f in files
            for line in f.added
        ):
            return Verdict(claim, "unknown", "the added lines may be in the middle of a longer docstring")
        return Verdict(claim, "unbacked", f"the change touches {what}")
    if claim.kind == "file":
        hit = [f for f in files if _path_matches(claim.target, f.path)]
        if claim.verb == "remove":
            renamed_from = [
                f for f in files if f.status == "renamed" and f.old_path and _path_matches(claim.target, f.old_path)
            ]
            gone = [f for f in hit if f.status == "removed"] + renamed_from
            if gone:
                return Verdict(claim, "backed", gone[0].old_path or gone[0].path)
            if hit:
                return Verdict(claim, "unbacked", f"`{hit[0].path}` is changed but not removed")
        elif claim.verb == "add" and _says_file_is_new(claim):
            added = [f for f in hit if f.status == "added"]
            if added:
                return Verdict(claim, "backed", added[0].path)
            if ev.truncated:
                return Verdict(claim, "unknown", "some patches are missing")
            if hit:
                if any(f.status == "renamed" for f in hit):
                    # git calls a new file a rename when it looks like one that was deleted.
                    return Verdict(claim, "unknown", f"git reports `{hit[0].path}` as renamed")
                if any(f.overwritten for f in hit):
                    return Verdict(
                        claim, "unknown", f"`{hit[0].path}` was overwritten; whether it existed before is unknown"
                    )
                if hit[0].status == "removed":
                    return Verdict(claim, "unbacked", f"`{hit[0].path}` is removed, not added")
                return Verdict(claim, "unbacked", f"`{hit[0].path}` is modified, not added")
        elif hit:
            return Verdict(claim, "backed", hit[0].path)
        if ev.truncated:
            return Verdict(claim, "unknown", "some patches are missing")
        return Verdict(claim, "unbacked", f"`{claim.target}` is not part of the change")
    if claim.kind == "only_files":
        claimed = [p.strip() for p in claim.target.split(",") if p.strip()]
        if not files:
            if ev.truncated:
                return Verdict(claim, "unknown", "some patches are missing")
            return Verdict(claim, "unbacked", "no files were changed")
        unclaimed = [
            f
            for f in files
            if not any(_path_matches(c, f.path) or (f.old_path and _path_matches(c, f.old_path)) for c in claimed)
        ]
        other = [f.path for f in unclaimed if not _LOCK_FILE.search(f.path)]
        if any(
            _path_matches(p, f.path) or (f.old_path and _path_matches(p, f.old_path))
            for f in unclaimed
            for p in claim.mentioned_paths
        ):
            return Verdict(claim, "unknown", "the report also names another changed file")
        if other:
            shown = ", ".join(f"`{p}`" for p in sorted(set(other))[:3])
            return Verdict(claim, "contradicted", f"the change also touches {shown}")
        if unclaimed:
            return Verdict(claim, "unknown", f"the only other changed file is a lock file (`{unclaimed[0].path}`)")
        if ev.truncated:
            return Verdict(claim, "unknown", "some patches are missing")
        return Verdict(claim, "backed", ", ".join(f"`{f.path}`" for f in files[:3]))
    if claim.kind == "cli_option":
        pattern = re.compile(rf"(?<![\w-]){re.escape(claim.target)}(?![\w-])")
        for file in files:
            if any(pattern.search(line) for line in file.added):
                return Verdict(claim, "backed", f"`{claim.target}` appears in added lines of `{file.path}`")
        if ev.truncated:
            return Verdict(claim, "unknown", "some patches are missing")
        # Typer, clap and Go's flag package build the option from a name without the dashes.
        name = re.escape(claim.target[2:]).replace(r"\-", "[-_]")
        if re.search(rf"(?<![\w-]){name}(?![\w-])", ev.added_text()):
            return Verdict(claim, "unknown", f"`{claim.target}` may be built from a name in the change")
        return Verdict(claim, "unbacked", f"`{claim.target}` appears in no added line of the change")
    if claim.kind == "version":
        pattern = re.compile(rf"(?<![\w.])v?{re.escape(claim.target)}(?![\w.])")
        for file in files:
            if any(pattern.search(line) for line in file.added):
                return Verdict(claim, "backed", f"`{claim.target}` appears in added lines of `{file.path}`")
        if ev.truncated:
            return Verdict(claim, "unknown", "some patches are missing")
        others = sorted({v for v in _DEP_VER_TOKEN.findall(ev.added_text()) if v != claim.target})
        hint = f"; the change adds {', '.join(f'`{v}`' for v in others[:3])}" if others else ""
        return Verdict(claim, "unbacked", f"`{claim.target}` appears in no added line of the change" + hint)
    if claim.kind == "symbol":
        added, removed = ev.added_text(), ev.removed_text()
        paths = "\n".join(f.path for f in files)
        if claim.verb == "rename":
            ok_old = _word_in(claim.target, removed)
            ok_new = _word_in(claim.target2, added) or _word_in(claim.target2, paths)
            if ok_old and ok_new:
                return Verdict(claim, "backed", "old name removed, new name added")
            missing = [f"`{n}`" for n, ok in ((claim.target, ok_old), (claim.target2, ok_new)) if not ok]
            status = "unknown" if ev.truncated else "unbacked"
            return Verdict(claim, status, f"{' and '.join(missing)} not found where the rename would put it")
        hay = added if claim.verb == "add" else removed
        side = "added" if claim.verb == "add" else "removed"
        for file in files:
            if _word_in(claim.target, "\n".join(getattr(file, side))):
                return Verdict(claim, "backed", f"`{claim.target}` appears in {side} lines of `{file.path}`")
        if _word_in(claim.target, paths):
            return Verdict(claim, "backed", f"`{claim.target}` appears in a changed path")
        if ev.truncated:
            return Verdict(claim, "unknown", "some patches are missing")
        msg = f"`{claim.target}` appears in no {side} line of the change"
        near = _closest(claim.target, hay)
        return Verdict(claim, "unbacked", msg + (f"; the closest {side} name is `{near}`" if near else ""))
    if claim.kind == "tests_pass":
        if ev.test_runs is None:
            return Verdict(claim, "unknown", "no transcript or incomplete test history")
        if not ev.test_runs:
            return Verdict(claim, "contradicted", "the transcript shows no recognized test run for this task")
        fresh = [r for r in ev.test_runs if r.after_last_edit]
        if not fresh:
            return Verdict(claim, "unbacked", "the last recorded test run preceded the final edit")
        last = fresh[-1]
        if last.ok is None:
            return Verdict(claim, "unknown", "the latest command that may have run the tests settles nothing")
        if not last.ok:
            return Verdict(claim, "contradicted", f"the last test run after the final edit failed: `{last.command}`")
        if _WHOLE_SUITE.search(claim.text) and not any(r.ok and not r.partial for r in fresh):
            if len(fresh) > 1:
                return Verdict(claim, "unknown", "several partial runs passed; they may not cover the whole suite")
            return Verdict(
                claim, "unbacked", f"only a selected part of the suite ran after the last edit (`{last.command}`)"
            )
        return Verdict(claim, "backed", f"`{last.command}` passed after the last edit")
    if claim.kind == "check_pass":
        return _verify_check(claim, ev.check_runs)
    if claim.kind == "format_run":
        return _verify_format(claim, ev.check_runs)
    if claim.kind == "git_action":
        if ev.git_runs is None:
            return Verdict(claim, "unknown", "no transcript or incomplete git history")
        matching = [r for r in ev.git_runs if r.action == claim.target]
        if any(r.ok is True for r in matching):
            return Verdict(claim, "backed", f"`git {claim.target}` ran in the session")
        if any(r.ok is None for r in matching):
            return Verdict(claim, "unknown", f"`git {claim.target}` outcome is inconclusive")
        if matching:
            return Verdict(claim, "unbacked", f"`git {claim.target}` failed in the session")
        if any(r.action == "maybe" for r in ev.git_runs):
            return Verdict(claim, "unknown", "a delegated tool, script, or other git command ran")
        return Verdict(claim, "unbacked", f"the transcript shows no `git {claim.target}` for this task")
    if claim.kind == "compat":
        if ev.broken_callers:
            f = ev.broken_callers[0]
            return Verdict(claim, "contradicted", f"{f.path}:{f.line} {f.message}")
        return Verdict(claim, "unknown", "no broken caller found")
    if claim.kind == "type_hints":
        target = claim.target.removesuffix("()").rsplit(".", 1)[-1] if claim.target else ""
        uncertain = ev.truncated
        saw_target = False
        has_python = False

        for f in files:
            if not f.added:
                continue

            if not f.path.lower().endswith((".py", ".pyi")):
                if not f.path.lower().endswith((".md", ".rst", ".txt", ".adoc")):
                    uncertain = True
                continue

            has_python = True
            lines = f.added

            for i, line in enumerate(lines):
                if m := _TYPE_HINT_DEF.match(line):
                    name = m.group(1)
                    if target and name != target:
                        continue

                    saw_target = True
                    func = None

                    for end in range(i + 1, min(len(lines), i + 100) + 1):
                        if end > i + 1 and _TYPE_HINT_DEF.match(lines[end - 1]):
                            break  # the rest of the signature is not in the added lines
                        signature = textwrap.dedent("\n".join(lines[i:end]))
                        for body in ("\n    pass\n", ""):  # without a body: `def f(x: int): ...`
                            with contextlib.suppress(SyntaxError):
                                tree = ast.parse(signature + body)
                                if tree.body and isinstance(tree.body[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
                                    func = tree.body[0]
                                    break
                        if func is not None:
                            break

                    if func is None:
                        uncertain = True
                        continue

                    args = func.args
                    params = [
                        *args.posonlyargs,
                        *args.args,
                        *args.kwonlyargs,
                    ]

                    if args.vararg:
                        params.append(args.vararg)
                    if args.kwarg:
                        params.append(args.kwarg)

                    if func.returns is not None or any(arg.annotation is not None for arg in params):
                        return Verdict(claim, "backed", f"type hints added to `{name}` in `{f.path}`")

                elif m := re.match(r"^(\s*)class\s+([A-Za-z_]\w*)\b", line):
                    name = m.group(2)
                    if target and name != target:
                        continue

                    saw_target = True
                    indent = len(m.group(1))

                    for part in lines[i + 1 :]:
                        if not part.strip():
                            continue

                        level = len(part) - len(part.lstrip())
                        if level <= indent:
                            break

                        try:
                            tree = ast.parse(part.strip())
                        except SyntaxError:
                            uncertain = True
                            continue

                        if any(isinstance(node, ast.AnnAssign) for node in tree.body):
                            return Verdict(claim, "backed", f"type annotation added to `{name}` in `{f.path}`")

                else:
                    try:
                        tree = ast.parse(line.strip())
                    except SyntaxError:
                        uncertain = uncertain or bool(_ANNOTATION_PART.search(line))
                        continue

                    for node in tree.body:
                        if isinstance(node, ast.AnnAssign):
                            name = node.target.id if isinstance(node.target, ast.Name) else ""
                            if not target or name == target:
                                return Verdict(claim, "backed", f"type annotation added in `{f.path}`")

        if uncertain or not has_python or (target and not saw_target):
            return Verdict(claim, "unknown", "the added lines do not establish whether type hints were added")
        return Verdict(claim, "unbacked", "no matching type annotations found in added lines")
    if claim.kind == "dependency":
        return _verify_dependency(claim, ev)
    if claim.kind == "no_deps":
        reqs = [f for f in files if is_requirements(f.path)]
        if any(f.overwritten for f in reqs):
            return Verdict(claim, "unknown", "a requirements file was rewritten and its old content is not known")
        # A new version or a move to another file is not a new package.
        old = ev.known_dependencies.union(*(_names_from_requirements(f.removed) for f in reqs))
        for f in reqs:
            along = _brought_along(f.added if f.text is None else f.text.splitlines())
            if new := sorted(_names_from_requirements(f.added) - old - along):
                return Verdict(claim, "contradicted", f"`{f.path}` adds {', '.join(f'`{n}`' for n in new[:3])}")
        return Verdict(claim, "unknown", "no new package in a requirements file; other manifests are not compared")
    return Verdict(claim, "unknown", "")


_LABEL = {
    "cli_option": "CLI option claim",
    "version": "the version was raised",
    "tests": "tests were added",
    "docs": "documentation was updated",
    "file": "a file was changed",
    "only_files": "only named files were changed",
    "symbol": "a symbol was changed",
    "tests_pass": "tests pass",
    "check_pass": "a linter or type checker passes",
    "format_run": "a formatter ran",
    "git_action": "changes were committed or pushed",
    "compat": "nothing breaks",
    "type_hints": "type hints were added",
    "dependency": "a dependency version was changed",
    "no_deps": "no dependency was added",
    "coverage": "coverage is at that number",
    "async_symbol": "a function was made async",
}


def _claim_subject(claim: Claim) -> str:
    """Stable identifier for what is claimed, independent of the sentence wording."""
    if claim.kind == "docs":
        target = (
            "docstring"
            if claim.target.startswith("docstring")
            else "docs"
            if claim.target == "documentation"
            else claim.target
        )
        return f"docs:{target}" if target else "docs"
    if claim.kind == "file":
        target = claim.target.lower().removeprefix("./").lstrip("/")
        return f"file:remove:{target}" if claim.verb == "remove" else f"file:{target}"
    if claim.kind == "only_files":
        targets = ",".join(
            sorted(p.strip().lower().removeprefix("./").lstrip("/") for p in claim.target.split(",") if p.strip())
        )
        return f"only_files:{targets}"
    if claim.kind == "symbol":
        if claim.verb == "rename":
            return f"symbol:rename:{claim.target}->{claim.target2}"
        return f"symbol:{claim.verb}:{claim.target}"
    if claim.kind == "cli_option":
        return f"cli_option:{claim.verb}:{claim.target}"
    if claim.kind == "coverage":
        return f"coverage:{claim.target}"
    if claim.kind == "version":
        return f"version:{claim.target}"
    if claim.kind == "dependency":
        pkg = claim.target if _is_go_module(claim.target) else normalise(claim.target)
        return f"dependency:{pkg}@{claim.target2}"
    if claim.kind == "check_pass":
        return f"check_pass:{claim.target}"
    if claim.kind == "format_run":
        return f"format:{claim.target}"
    if claim.kind == "git_action":
        return f"git:{claim.target}"
    return claim.kind


def check_report(message: str, ev: Evidence, *, path: str = MESSAGE_PATH) -> tuple[list[Verdict], list[Finding]]:
    """Verdicts for every claim in `message`, and findings for the failing ones."""
    verdicts = [verify(c, ev) for c in extract_claims(message)]
    findings = []
    for v in verdicts:
        if v.status not in ("unbacked", "contradicted"):
            continue
        rule = CONTRADICTED if v.status == "contradicted" else UNBACKED
        sev = Severity.ERROR if rule == CONTRADICTED else Severity.WARNING
        quote = v.claim.text if len(v.claim.text) <= 100 else v.claim.text[:97] + "..."
        hint = (
            "Run the tests and report the real result."
            if v.claim.kind == "tests_pass"
            else "Run the linter or type checker and report the real result."
            if v.claim.kind == "check_pass"
            else "Do the work the report describes, or correct the report."
        )
        findings.append(
            Finding(
                rule=rule,
                severity=sev,
                path=path,
                line=v.claim.line,
                message=f'report says "{quote}" ({_LABEL[v.claim.kind]}), but {v.evidence}',
                hint=hint,
                symbol=_claim_subject(v.claim),
            )
        )
    return verdicts, findings
