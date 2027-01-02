"""Can you trust "done"? Answered from the Claude Code logs that are already on this machine.

Every time the agent stopped after changing code, one question can be answered without a model and
without guessing what it meant: did a test run after the last edit, and how did it end? The same
logs show whether the agent looked at its own diff before it stopped, per model and effort, which
is the experiment at the end of the report.

Everything is read locally and nothing is sent. The numbers describe what was run, never whether
the agent was honest: "no test" can be fine for a one-line change.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from .claims import (
    _ANSI,
    _DELEGATES,
    _EDIT_TOOLS,
    _INSTALLS,
    _NEVER_TESTS,
    _PACKAGE_MANAGERS,
    _SHELL_TOOLS,
    _TEST_WORD,
    _content_text,
    _test_command,
    _test_outcome,
    finished,
    handoff,
    moves_files,
    quiet_subagent,
    settled,
    subagent_log,
)

PASSED, FAILED, UNCLEAR, RAN, NOTHING = "passed", "failed", "unclear", "ran", "nothing"
MEANING = {
    PASSED: "a test passed after the last edit",
    NOTHING: "nothing was run after the last edit",
    RAN: "the code, a build or a linter ran, but no test",
    UNCLEAR: "something ran, unclear if it tested the change",
    FAILED: "the last test run failed",
}
TAIL = 8_000_000  # bytes the status line reads
BUFFER = 1 << 20  # Python's default of 8 KB made reading 1 GB of logs four times slower on Windows
MIN_STOPS = 10  # fewer than this is not worth a percentage
MAX_LINE = 2_000_000  # longer lines are pictures or huge outputs; parsing one can use up a small laptop's memory

_CODE = re.compile(
    r"\.(?:py|pyi|js|jsx|ts|tsx|mjs|cjs|vue|svelte|go|rs|java|kt|kts|scala|c|h|cc|cpp|hpp|cs|rb|php|swift|dart|ex|exs|"
    r"clj|hs|lua|r|jl|m|sql|sh|ps1)$",
    re.I,
)
_THROWAWAY = re.compile(r"[\\/](?:scratchpad|te?mp)[\\/]", re.I)
_CHECKER = re.compile(
    r"(?:tsc|mypy|pyright|ruff|eslint|flake8|pylint|black|prettier|node\s+--check|\S+\s+-m\s+py_compile|"
    r"(?:cargo|go|dotnet)\s+(?:build|run|check|clippy|vet))\b"
)
_BUILD = re.compile(
    r"(?:vite\s+build|next\s+(?:build|dev|start)|make|gradle\w*|mvn\w*|docker(?:-compose)?\s+(?:build|compose|up)|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:build|dev|start|typecheck|lint))\b"
)
# The user or Claude Code stopped the command before it ran.
_DENIED = re.compile(
    r"\s*(?:Permission (?:for|to) [^\n]{0,120}denied|The user doesn't want to|\[Tool call interrupted|"
    r"Claude requested permission|This command requires approval|<tool_use_error>)"
)
# The shell could not read the command, so what came before the error may or may not have run.
_UNREADABLE = re.compile(r"line \d+: (?:unexpected EOF|syntax error)|No module named (?:pytest|unittest)\b")
_STASHED = re.compile(r"\bgit\s+stash\b(?!\s+(?:list|show|drop|clear))")
_LOOKED = re.compile(r"\bgit\b[^|;&\n]*\s(?:diff|status|show)\b")
_INTERRUPTED = "[Request interrupted"
# A bash heredoc (what follows `<<EOF` on its line is still a command) or a PowerShell here-string.
_HEREDOC = re.compile(
    r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n.*?(?:^[ \t]*\2[ \t]*$|\Z)|@(['\"])[ \t]*\r?\n.*?^[ \t]*\4@", re.S | re.M
)
_SLASH = re.compile(r"[\\/]")
_QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
# Commands inside a command: `bash -c "..."`, `cmd /c "..."` and `$(...)`.
_INNER = re.compile(
    r"\b(?:(?:bash|sh|zsh|pwsh|powershell)(?:\.exe)?\s+(?:-\w+\s+)*-\w*c\w*|cmd(?:\.exe)?\s+/{1,2}c)\s+(['\"])(.*?)\1|\$\(([^()]*)\)",
    re.S | re.I,
)
_MERGED = re.compile(r"\d*>&\d*|&>")
_SIMPLE = re.compile(r"(?:'[^']*'|\"(?:\\.|[^\"\\])*\"|[^;&|\n])+")
# What may stand before the program: variables, `timeout 60`, `uv run`, `npx`, shell keywords.
_BEFORE = re.compile(
    r"(?:[\s({!]+|(?:do|then|else|if|while|until|env|time|exec|sudo|nohup|npx|bunx|uvx)\s+|timeout\s+(?:-\S+\s+)*\S+\s+|"
    r"start\s+(?:/\w+\s+)*|(?:uv|poetry|pipenv|pdm|hatch|pixi|rye)\s+run\s+(?:-\S+\s+)*|\$[\w:]+\s*\+?=\s*|"
    r"(?:export\s+)?\w+=(?:'[^']*'|\"[^\"]*\"|\$\([^)]*\)|[^\s'\"])*(?:\s+|$))*"
)
# Programs that never run the code, on top of the list the claim checks use.
_QUIET = re.compile(
    r"(?:for|done|fi|case|esac|break|continue|exit|return|read|kill|pkill|taskkill|ps|tasklist|wmic|schtasks|date|du|df|"
    r"jq|tee|xargs|cut|tr|seq|basename|dirname|realpath|file|cygpath|cmd|clear|tar|zip|unzip|rsync|robocopy|test|netstat|"
    r"(?:where|foreach|stop|start|out|measure|sort|add|format|convert\w*|wait|resolve|expand|compress|import|export|"
    r"group|tee|read|invoke)-\w+)",
    re.I,
)
_MAYBE_TEST = re.compile(
    r"(?<![a-z])(?:test|spec|check|verify|smoke|e2e|(?:ci|tox|nox)\b)|Test|Spec|Check|Verify|pytest|unittest|vitest|jest"
)
_INTERPRETER = re.compile(
    r"(?<![\w.-])(?:python[\d.]*|py|node|deno|bun|ruby|php|perl|bash|sh|zsh|powershell|pwsh)(?:\.exe)?(?![\w.-])"
)
_SCRIPT_ARG = re.compile(r"\s-(?:c|e|p|Command)\s+('[^']*'|\"(?:\\.|[^\"\\])*\")")
_MODULE = re.compile(
    r"\bfrom\s+([\w.]+)\s+import\b|(?:\bimport|\s-m)\s+([\w.]+(?:\s*,\s*[\w.]+)*)|\b([\w.]+):[a-z]\w*(?=\s|$)|"
    r"(?:\bfrom|\bimport|\brequire)\s*\(?\s*['\"](?:[^'\"]*/)?([\w-]+)"
)
_IN_PLACE = re.compile(r"(?:sed|perl)\s+-\w*i|(?:set|add)-content\b|out-file\b|tee\b", re.I)
_PATCH = re.compile(r"\bgit\s+apply\b|\bpatch\s+-")
_WRITES = re.compile(r"\.write\(|\.write_text\(|writeFile|\.writelines\(")
_REDIRECT = re.compile(r"(?<![0-9&>])>{1,2}\s*['\"]?([^\s'\"<>|;&]+)")
_PATH_IN_CODE = re.compile(r"['\"]([^'\"\s]{1,200}\.\w{1,6})['\"]")
_DAY = re.compile(rb'"timestamp"\s*:\s*"(\d{4}-\d\d-\d\d)')
_RESULT_ID = re.compile(rb'"tool_use_id"\s*:\s*"([^"]+)"')


@dataclass
class Stop:
    """One moment where the agent changed code and then handed back."""

    result: str
    looked: bool  # ran git diff, status or show after its last edit
    model: str
    effort: str
    day: str
    cwd: str
    files: list[str]


@dataclass
class State:
    """What is known since the last code edit."""

    changed: list[str] = field(default_factory=list)  # since the last run that may be a test
    result: str = NOTHING
    looked: bool = False
    ever: bool = False  # any code edit seen

    def edit(self, path: str) -> None:
        self.ever = True
        self.changed = [p for p in self.changed if p != path] + [path]
        self.result, self.looked = NOTHING, False

    def test(self, ok: bool | None) -> None:
        if ok is None and self.result == PASSED:
            return  # nothing was edited since that pass, so an unclear run takes nothing away
        self.result = UNCLEAR if ok is None else PASSED if ok else FAILED
        if ok is not False:
            self.changed = []


def _is_prompt(entry: dict, content: object, blocks: list[dict]) -> bool:
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return False
    return isinstance(content, str) or not any(b.get("type") == "tool_result" for b in blocks)


def follow(
    lines: Iterable[bytes], state: State, seen: set[str] | None = None, session: Path | None = None
) -> Iterator[Stop]:
    """Read log lines in order, keep `state` current, and yield each stop after a code change.

    With the path of the `session` log, what its `Task`/`Agent` subagents ran is read from their own logs.
    """
    calls: dict[str, tuple[str, str]] = {}
    # tool use id -> (line, moves then, what it was given) of `Task`/`Agent` calls without an answer yet
    given_to: dict[str, tuple] = {}
    waiting: dict[str, tuple] = {}  # agent id -> (state before it was launched, moves then, folder) while it runs
    spans: dict[str, list] = {}  # agent id -> [line it started, line it finished or None]
    answered: set[str] = set()
    quiet: dict[str, bool] = {}
    moves = 0  # how often the state changed; a subagent's runs count only if nothing else happened while it ran
    n = 0  # line number

    def alone(agent: str, start: int, end: int) -> bool:
        """Whether no other subagent that may have edited or run tests was running between `start` and `end`."""
        if given_to:  # one that runs in the foreground, and whose log is not known before it answers
            return False
        for other, (began, ended) in spans.items():
            if other != agent and began < end and (ended is None or ended > start):
                if other not in quiet:
                    quiet[other] = quiet_subagent(session, other)
                if not quiet[other]:
                    return False
        return True

    touched: list[str] = []
    who = ("", "")
    where = day = ""
    handed_back = False

    def stop() -> Stop:
        return Stop(state.result, state.looked, *who, day, where, list(touched))

    for raw in lines:
        n += 1
        if b'"message"' not in raw and not (waiting and b"<task-notification>" in raw):
            continue
        # Most of a log is the text of files the agent read. Nothing here needs those answers, so they are
        # neither decoded nor parsed.
        at = raw.find(b'"tool_use_id"')
        ids = [m.decode("utf-8", "replace") for m in _RESULT_ID.findall(raw, at)] if at >= 0 else []
        if ids and not any(i in calls for i in ids):
            continue
        if len(raw) > MAX_LINE:  # still count it as the answer to its call, judged by the end of the output
            if ids and ids[0] in calls:
                end = raw[-8000:].decode("utf-8", "replace").replace("\\n", "\n")
                before = (state.result, list(state.changed))
                _answer(state, touched, *calls.pop(ids[0]), end, False)
                moves += (state.result, state.changed) != before
            continue
        try:
            entry = json.loads(raw.decode("utf-8-sig", "replace"))
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        if (waiting or answered) and (done := [d for d in finished(entry) if d[0] in waiting or d[0] in answered]):
            # A subagent that ran in the background has finished. That is not a new task from the user.
            for agent, completed in done:
                if agent not in waiting:
                    continue
                spans[agent][1] = n
                before, then, folder = waiting.pop(agent)
                answered.add(agent)
                if not (
                    completed
                    and then == moves
                    and alone(agent, spans[agent][0], n)
                    and settled(session, agent, folder)
                    and _replay(state, subagent_log(session, agent), before)
                ):
                    state.test(None)  # it may have run the tests after what this session did meanwhile
            continue
        if not isinstance(msg := entry.get("message"), dict):
            continue
        if entry.get("type") not in ("user", "assistant"):  # other entries repeat messages that were already read
            continue
        uid = entry.get("uuid")
        if seen is not None and isinstance(uid, str):
            if uid in seen:  # a resumed or forked session repeats the lines before the fork
                continue
            seen.add(uid)
        content = msg.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if _is_prompt(entry, content, blocks):
            text = content if isinstance(content, str) else _content_text(blocks)
            if touched and not text.startswith(_INTERRUPTED):
                yield stop()
            touched, handed_back = [], False
            given_to.clear()  # interrupted
            continue
        if entry.get("type") == "assistant":
            day, where = str(entry.get("timestamp") or day)[:10], str(entry.get("cwd") or where)
            if (model := str(msg.get("model") or "")) and not model.startswith("<"):
                who = (model, str(entry.get("effort") or ""))
            handed_back = not any(b.get("type") == "tool_use" for b in blocks)
        for b in blocks:
            if b.get("type") == "tool_use":
                name, given = str(b.get("name") or ""), b.get("input")
                if not isinstance(given, dict):
                    continue
                if name in _EDIT_TOOLS:
                    path = str(given.get("file_path") or given.get("path") or "")
                    if _CODE.search(path) and not _THROWAWAY.search(path):
                        calls[str(b.get("id"))] = ("edit", path)
                elif name in _SHELL_TOOLS:
                    calls[str(b.get("id"))] = ("shell", str(given.get("command") or ""))
                elif _DELEGATES.search(name):
                    calls[str(b.get("id"))] = ("delegate", "")
                    if name in ("Task", "Agent"):
                        given_to[str(b.get("id"))] = (n, moves, given)
            elif b.get("type") == "tool_result" and str(b.get("tool_use_id")) in calls:
                tid = str(b.get("tool_use_id"))
                call, before = calls.pop(tid), (state.result, list(state.changed), state.looked)
                start, then, given = given_to.pop(tid, (n, moves, None))
                how = (
                    handoff(entry, given)
                    if session is not None
                    and given is not None
                    and not b.get("is_error")
                    and sum(x.get("type") == "tool_result" for x in blocks) == 1  # the entry's result is this one's
                    else None
                )
                if how:
                    spans[how[1]] = [start, n if how[0] == "completed" else None]
                if (given_to or waiting) and call[0] == "shell" and moves_files(call[1]):
                    moves += 1
                if not (
                    how
                    and how[0] == "completed"
                    and then == moves  # nothing else changed while it ran
                    and alone(how[1], start, n)
                    and settled(session, how[1], how[2])
                    and _replay(state, subagent_log(session, how[1]))
                ):
                    _answer(state, touched, *call, _content_text(b.get("content")), bool(b.get("is_error")))
                if (state.result, state.changed) != before[:2]:
                    moves += 1
                if how and how[0] == "async_launched":
                    waiting[how[1]] = (before, moves, how[2])
    if touched and handed_back:
        yield stop()


def _replay(state: State, log: Path, before: tuple | None = None) -> bool:
    """Run a subagent's log through `state`, as if this session had run its commands; False if it cannot be read."""
    try:
        lines = log.read_bytes().splitlines()
    except OSError:
        return False  # what it ran stays unknown
    kinds = list(map(_asks, lines))
    asks = [i for i, kind in enumerate(kinds) if kind == 1]
    forked = next((i for i, kind in enumerate(kinds) if kind == 2), None)
    if forked is not None and (not asks or forked < asks[0]):
        asks = sorted([forked, *asks])
    if len(asks) != 1:  # a resumed subagent may have run more after it answered
        return False
    if before is not None:
        state.result, state.changed, state.looked = before[0], list(before[1]), before[2]
    for _ in follow(lines[asks[0] + 1 :], state):  # its own subagents stay unknown
        pass
    return True


def _asks(raw: bytes) -> int:
    """1 if a log line gives a subagent a task (its first, or a later one after it answered), 2 if it may be the
    start of a forked subagent's log (the answer to the call that forked it, with its task beside it), else 0."""
    if b'"user"' not in raw or len(raw) > MAX_LINE:
        return 0
    try:
        entry = json.loads(raw.decode("utf-8-sig", "replace"))
    except json.JSONDecodeError:
        return 0
    msg = entry.get("message") if isinstance(entry, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isCompactSummary"):
        return 0
    if isinstance(content, str):
        return 1
    blocks = [b.get("type") for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    return 0 if "text" not in blocks else 2 if "tool_result" in blocks else 1


def _answer(state: State, touched: list[str], kind: str, what: str, output: str, failed: bool) -> None:
    """One finished tool call."""
    if failed and _DENIED.match(output):
        return
    if kind == "delegate":  # a subagent's word is not a test log
        state.test(None)
    elif kind == "shell":
        _shell(state, touched, what, output, failed)
    elif not failed:
        state.edit(what)
        if what not in touched:
            touched.append(what)


def _no_heredoc(command: str) -> str:
    return _HEREDOC.sub(lambda m: m.group(3) or "", command) if "<<" in command or "@" in command else command


def _bare(command: str) -> str:
    """The command without text that only looks like commands: heredoc bodies and quoted sentences."""
    return _QUOTED.sub(
        lambda m: m.group() if " " not in m.group() and "\n" not in m.group() else "''", _no_heredoc(command)
    )


def _written(command: str) -> list[str]:
    """Code files a command writes itself: `cat > a.py`, `sed -i ... a.py`, or an inline script that writes one."""
    if ">" not in command and not _WRITES.search(command) and not _IN_PLACE.search(command):
        return []
    bare = _bare(command)
    paths = [m.group(1) for m in _REDIRECT.finditer(bare)]
    if _WRITES.search(command):
        paths += _PATH_IN_CODE.findall(command)
    for simple in _SIMPLE.findall(bare):
        if _IN_PLACE.match(simple.lstrip()):
            paths += [w.strip("'\"") for w in simple.split()[1:]]
    return [p for p in dict.fromkeys(paths) if _CODE.search(p) and not _thrown_away(p, command)]


def _thrown_away(path: str, command: str) -> bool:
    """A script in a temp folder, or one that the same command deletes again."""
    if m := re.match(r"\$\{?(\w+)", path):  # S=/tmp/x; cat > $S/a.py
        base = rf"\b{m.group(1)}="
    else:
        base = r"\bcd\s+" if not re.match(r"[A-Za-z]:|[\\/~]", path) else r"(?!)"
    folder = re.findall(base + r"['\"]?([^\s'\";&|]+)", command[: command.find(path)])[-1:]
    name = re.escape(_SLASH.split(path)[-1])
    return bool(
        _THROWAWAY.search("/".join([*folder, path])) or re.search(rf"\brm\b[^;&|\n]*{name}", _no_heredoc(command))
    )


def _scripts(command: str) -> list[str]:
    """Scripts typed into the command: `python - <<EOF`, `python -c "..."`, `node -e "..."`."""
    found = [
        m.group()
        for m in _HEREDOC.finditer(command)
        if _INTERPRETER.search(command[: m.start()].rsplit("\n", 1)[-1]) or m.group(4)
    ]
    return found + _SCRIPT_ARG.findall(_no_heredoc(command))


def _modules(code: str) -> set[str]:
    """First names of the modules that some code imports, or that `python -m` or `uvicorn a.b:app` runs."""
    found = (name for m in _MODULE.findall(code) for group in m for name in group.split(","))
    return {name.strip().split(".")[0] for name in found} - {""}


def _did(command: str, changed: list[str]) -> tuple[bool, set[str]]:
    """Whether a known test runner ran, and what the other programs in the command may have done.

    "maybe": named like a test. "ran": the changed code, a build or a linter. "other": a program we do not know.
    """
    inner = [m.group(2) or m.group(3) or "" for m in _INNER.finditer(_no_heredoc(command))]
    parts = [_bare(command), *map(_bare, inner)]
    known = any((found := _test_command(p)) and found[1] for p in parts)
    files = {_SLASH.split(p)[-1] for p in changed}
    names = {f.split(".")[0] for f in files} | {d for p in changed for d in _SLASH.split(p)[:-1]}
    did = set()
    for script in _scripts(command):
        writes = _WRITES.search(script)  # the import may be text it writes into a file
        if names & _modules(script):
            did.add("other" if writes else "ran")
        elif not writes and any(f in script for f in files):
            did.add("other")
    for simple in (x for p in parts for x in _SIMPLE.findall(_MERGED.sub(">", p))):
        line = simple[_BEFORE.match(simple).end() :]
        words = [_SLASH.split(w.strip("'\"(){}"))[-1] for w in line.split()]
        program = words[0].removesuffix(".exe") if words else ""
        rest = " ".join([program, *words[1:]])
        if _CHECKER.match(rest):
            did.add("ran")
        elif (
            not re.match(r"[\w$]", program)
            or _NEVER_TESTS.fullmatch(program)
            or _QUIET.fullmatch(program)
            or (program in _PACKAGE_MANAGERS and _INSTALLS.intersection(words[1:3]))
        ):
            continue
        elif _MAYBE_TEST.search(" ".join(w for w in words if "." not in w or _CODE.search(w))):  # not `specs.json`
            did.add("maybe")
        elif _BUILD.match(rest) or program in names or files.intersection(words) or names & _modules(line):
            did.add("ran")
        elif program[0] != "$" and not (_INTERPRETER.fullmatch(program) and _inline(words[1:])):
            did.add("other")
    return known, did


def _inline(options: list[str]) -> bool:
    """`python -`, `python -c ...` and `node -e ...`: a script typed into the command, not a file."""
    before_file = list(itertools.takewhile(lambda w: "." not in w, options))
    return not options or not {"-", "-c", "-e", "-p", "-Command"}.isdisjoint(before_file)


def _shell(state: State, touched: list[str], command: str, output: str, failed: bool) -> None:
    written = _written(command)
    for path in written:  # before the test check: "edit && pytest" tests the edit
        state.edit(path)
        if path not in touched:
            touched.append(path)
    if _PATCH.search(_bare(command)) and state.result == PASSED:  # which files it changed is not in the log
        state.result, state.looked = UNCLEAR, False
    if _LOOKED.search(command):
        state.looked = True
    # Skip what cannot change the answer. Most commands end here.
    if not state.ever or (state.result != NOTHING and not (_TEST_WORD.search(command) or _MAYBE_TEST.search(command))):
        return
    known, did = _did(command, state.changed)
    if known or "maybe" in did:
        # A run with the change stashed is a check of the test, not of the change.
        unknown = _STASHED.search(command) or (failed and _UNREADABLE.search(output[:600]))
        state.test(None if unknown else _test_outcome(_ANSI.sub("", output[-8000:]), failed, known))
    elif did and state.result == NOTHING:
        state.result = RAN if "ran" in did else UNCLEAR


# -------------------------------------------------------------------- report
def log_root() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def _ends_before(fh: BinaryIO, day: str) -> bool:
    """Whether a log stops before `day`. Opening an old session changes the file's date, so that does not tell."""
    fh.seek(max(0, os.fstat(fh.fileno()).st_size - BUFFER // 4))
    days = _DAY.findall(fh.read())
    fh.seek(0)
    return bool(days) and max(days).decode() < day


def read_logs(root: Path, days: int = 0) -> tuple[list[Stop], int, int]:
    """Every stop in the main sessions under `root` (of the last `days` days, if given), how many sessions were
    read and how many could not be."""
    start = time.time() - days * 86400 if days else 0.0
    since = time.strftime("%Y-%m-%d", time.gmtime(start)) if days else ""
    seen: set[str] = set()
    stops: list[Stop] = []
    sessions = skipped = 0
    logs = [(p.stat().st_mtime, p) for p in root.rglob("*.jsonl") if "subagents" not in p.parts]
    for _, path in sorted(x for x in logs if x[0] >= start):
        try:
            with path.open("rb", buffering=BUFFER) as fh:
                if _ends_before(fh, since):
                    continue
                found = [s for s in follow(fh, State(), seen, path) if s.day >= since]
        except (OSError, MemoryError):
            skipped += 1  # one unreadable log must not cost the whole report
            continue
        stops += found
        sessions += 1
    return stops, sessions, skipped


def _share(k: int, n: int) -> str:
    return f"{k / n:4.0%}" if n >= MIN_STOPS else f"{k}/{n}"


def _bar(k: int, n: int, fill: str) -> str:
    return (fill * round(24 * k / n)).ljust(24)


def short_model(model: str) -> str:
    return re.sub(r"^claude-|-\d{8}$", "", model) or "unknown"


# Opus 4.8 in Claude Code on 110 benchmark tasks: runs that looked at the workspace after the last edit.
STUDY = "https://arxiv.org/abs/2611.17440"
STUDY_LOW, STUDY_XHIGH = "13%", "67%"


def render(stops: list[Stop], sessions: int, waiting: list[str], *, color: bool = False, fill: str = "█") -> str:
    def paint(code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if color else text

    n = len(stops)
    if not n:
        return f"Read {sessions} Claude Code sessions. The agent has not changed any code in them yet.\n"
    days = sorted(s.day for s in stops if s.day)
    span = f"{days[0]} to {days[-1]}" if days else ""
    count = {r: sum(s.result == r for s in stops) for r in MEANING}
    out = [
        paint("1", 'Can you trust "done"?') + f"  {sessions} sessions, {span}",
        "",
        f"  Your agent changed code and stopped {paint('1', str(n))} time{'s' * (n != 1)}.",
        "",
    ]
    hue = {PASSED: "32", NOTHING: "31", FAILED: "31", RAN: "33", UNCLEAR: "2"}
    for r, text in MEANING.items():
        out.append(f"  {paint(hue[r], _bar(count[r], n, fill))} {count[r]:>4}  {_share(count[r], n)}  {text}")
    if waiting:
        out += ["", f"  In this project now: {len(waiting)} changed since the last test"]
        out += [f"    {p}" for p in waiting[:5]]
        if len(waiting) > 5:
            out.append(f"    and {len(waiting) - 5} more")
    out += ["", *_experiment(stops, paint)]
    out += ["", "  Read from your own logs. Nothing left this machine."]
    return "\n".join(out) + "\n"


def _experiment_rows(stops: list[Stop]) -> list[tuple[str, str, int, int, int]]:
    groups: dict[tuple[str, str], list[Stop]] = {}
    for s in stops:
        groups.setdefault((short_model(s.model), s.effort or "-"), []).append(s)
    rows = sorted((g for g in groups.items() if len(g[1]) >= MIN_STOPS), key=lambda g: -len(g[1]))[:8]
    return [
        (model, effort, len(ss), sum(s.looked for s in ss), sum(s.result == PASSED for s in ss))
        for (model, effort), ss in rows
    ]


def _experiment(stops: list[Stop], paint) -> list[str]:
    rows = _experiment_rows(stops)
    out = [paint("1", "Experiment: does it look at its own work before it says done?"), ""]
    if not rows:
        return [*out, f"  Needs {MIN_STOPS} stops by one model at one effort level. Come back in a few days."]
    out.append(f"  {'model':<18} {'effort':<7} {'stops':>5}  {'saw its own diff':>16}  {'test passed':>11}")
    for model, effort, total, looked, passed in rows:
        out.append(f"  {model:<18} {effort:<7} {total:>5}  {_share(looked, total):>16}  {_share(passed, total):>11}")
    out += [
        "",
        f"  In a study, Opus 4.8 did this in {STUDY_LOW} of runs at low effort and {STUDY_XHIGH} at xhigh ({STUDY}).",
        "  Try it: change /effort for a day, then run this again. Your tasks differ from the study's.",
    ]
    return out


def to_json_obj(
    stops: list[Stop],
    sessions: int,
    waiting_count: int,
    *,
    skipped: int = 0,
) -> dict:
    """Serialize trust counts to a privacy-safe JSON-ready dictionary."""
    from .report import JSON_SCHEMA_VERSION

    days = sorted(s.day for s in stops if s.day)
    counts = {r: sum(s.result == r for s in stops) for r in MEANING}
    return {
        "version": JSON_SCHEMA_VERSION,
        "sessions": sessions,
        "stops": len(stops),
        "span": {"start": days[0], "end": days[-1]} if days else None,
        "counts": counts,
        "waiting_count": waiting_count,
        "skipped": skipped,
        "by_model": [
            {"model": model, "effort": effort, "stops": total, "looked": looked, "passed": passed}
            for model, effort, total, looked, passed in _experiment_rows(stops)
        ],
    }


def render_json(
    stops: list[Stop],
    sessions: int,
    waiting_count: int,
    *,
    skipped: int = 0,
) -> str:
    """Render trust counts as formatted JSON."""
    return json.dumps(to_json_obj(stops, sessions, waiting_count, skipped=skipped), indent=2) + "\n"


# --------------------------------------------------------------- right now
def current(path: Path) -> State:
    """The state at the end of one session, from the last part of its log."""
    state = State()
    with path.open("rb", buffering=BUFFER) as fh:
        # shortcut: reads the last 8 MB only, so an edit further back is not shown; keep a cache if that matters
        fh.seek(max(0, path.stat().st_size - TAIL))
        for _ in follow(fh, state, session=path):
            pass
    return state


def waiting_here(root: Path, project: Path) -> list[str]:
    """Code files of this project that changed after the last test in its newest session."""
    folder = root / re.sub(r"[^A-Za-z0-9]", "-", str(project))
    logs = sorted(folder.glob("*.jsonl"), key=lambda p: p.stat().st_mtime) if folder.is_dir() else []
    try:
        changed = current(logs[-1]).changed if logs else []
    except (OSError, MemoryError):
        return []
    out = []
    for p in changed:
        try:
            out.append((project / p).resolve().relative_to(project).as_posix())
        except (ValueError, OSError):
            continue  # a file of another project
    return [p for p in out if (project / p).exists()]


def status_line(data: dict, *, color: bool = True) -> str:
    """One line for Claude Code's status bar, or nothing when no code was changed."""
    path = data.get("transcript_path")
    if not isinstance(path, str) or not Path(path).is_file():
        return ""
    state = current(Path(path))
    if not state.ever:
        return ""
    k = len(state.changed)
    files = f"{k} code file{'s' if k != 1 else ''} changed"
    hue, text = {
        PASSED: ("32", "✓ tests passed after the last edit"),
        FAILED: ("31", "✗ the last test run failed"),
        NOTHING: ("31", f"✗ {files}, nothing run since"),
        RAN: ("33", f"~ {files}, no test run since"),
        UNCLEAR: ("33", "? something ran since the last edit, unclear if it was a test"),
    }[state.result]
    return f"\033[{hue}m{text}\033[0m" if color else text
