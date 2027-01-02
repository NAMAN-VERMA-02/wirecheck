"""Has your agent changed? The trust report's logs, counted by week and by model.

How often a test had passed when the agent stopped, how often it looked at its own diff, how much it read
before editing, how often a pipe hid a test's exit status. Only counts come out. None of them says why it
moved: the model, the effort level and your tasks all change from week to week.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import date, timedelta
from pathlib import Path

from . import trust
from .claims import _EDIT_TOOLS, _SHELL_TOOLS, _test_command

RECENT = 7  # days, compared with everything before them
SURE = 2.58  # z for 99%: many rows are compared at once, so a looser bar would report noise as change
MIN_SESSIONS = 5  # on each side of a move: with fewer, one long task looks like a new habit
Days = dict[tuple[str, str, str, int], Counter]  # (day, model, effort, session) -> counts

# Some models read through the shell (`sed -n`, `rg`) instead of Read. Counting only the tool could show a fall in
# reading that never happened.
_READERS = {"Read", "Grep", "Glob"}
_SHELL_READ = re.compile(
    r"(?:^|&&|;|\n)\s*(?:cat(?!\s*(?:>|$))|sed\s+-n|head|tail|e?grep|rg|ls|find|git\s+(?:grep|log)|get-content|"
    r"get-childitem|select-string)(?=\s|$)(?!\s*=)",
    re.I,
)
_TRIMMERS = re.compile(r"(?<!\|)\|(?!\|)\s*(?:tail|head|e?grep|rg|sed|awk|tee|cat|wc|sort)\b", re.I)
_STEPS = re.compile(r"&&|\|\||;|\n")


def _reads(command: str) -> bool:
    """Whether a command reads or searches files. A script body or a message that says `grep` does not."""
    return bool(_SHELL_READ.search(trust._bare(command)))


def _piped(command: str) -> bool:
    """Whether a test's exit status is lost: a pipeline reports its last program, so a failure reads as 0."""
    if "pipefail" in command or "PIPESTATUS" in command:
        return False
    for step in _STEPS.split(trust._no_heredoc(command)):
        if (cut := _TRIMMERS.search(step)) and trust._did(step[: cut.start()], [])[0]:
            return True
    return False


def _count(entry: dict, days: Days, done: set[str], session: int) -> None:
    """The tool calls of one assistant line."""
    msg = entry.get("message")
    if entry.get("type") != "assistant" or entry.get("isSidechain") or not isinstance(msg, dict):
        return
    content, model = msg.get("content"), str(msg.get("model") or "")
    if not isinstance(content, list) or not model or model.startswith("<"):
        return
    key = (str(entry.get("timestamp") or "")[:10], trust.short_model(model), str(entry.get("effort") or "-"), session)
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        name, given, call = str(block.get("name") or ""), block.get("input"), str(block.get("id"))
        if not isinstance(given, dict) or call in done:  # a resumed session repeats earlier calls
            continue
        done.add(call)
        c = days.setdefault(key, Counter())
        if name in _READERS:
            c["reads"] += 1
        elif name in _EDIT_TOOLS:
            path = str(given.get("file_path") or given.get("path") or "")
            c["edits"] += bool(trust._CODE.search(path) and not trust._THROWAWAY.search(path))
        elif name in _SHELL_TOOLS:
            command = str(given.get("command") or "")
            c["reads"] += _reads(command)
            c["edits"] += len(trust._written(command))
            if trust._did(command, [])[0]:  # a known runner, not just a word like "check"
                found = _test_command(trust._no_heredoc(command))
                c["tests"] += 1
                c["partial"] += bool(found and found[2])
                if name == "Bash":  # only a POSIX pipe is known to drop the status
                    c["shell_tests"] += 1
                    c["piped"] += _piped(command)


def tally(lines: Iterable[bytes], days: Days, seen: set[str], done: set[str], session: int) -> None:
    """Add one session's tool calls and stops to `days`, reading its lines once."""

    def watch() -> Iterator[bytes]:
        for raw in lines:
            if len(raw) <= trust.MAX_LINE and b'"tool_use"' in raw:
                try:
                    entry = json.loads(raw.decode("utf-8-sig", "replace"))
                except ValueError:
                    entry = None
                if isinstance(entry, dict):
                    _count(entry, days, done, session)
            yield raw

    for stop in trust.follow(watch(), trust.State(), seen):
        c = days.setdefault((stop.day, trust.short_model(stop.model), stop.effort or "-", session), Counter())
        c["stops"] += 1
        c["passed"] += stop.result == trust.PASSED
        c["nothing"] += stop.result == trust.NOTHING
        c["unclear"] += stop.result == trust.UNCLEAR
        c["looked"] += stop.looked


def read_logs(root: Path, days: int = 0) -> tuple[Days, int, int]:
    """Counts from main sessions under `root` (of the last `days` days, if given), how many were read and how many
    could not be."""
    start = time.time() - days * 86400 if days else 0.0
    since = time.strftime("%Y-%m-%d", time.gmtime(start)) if days else ""
    out: Days = {}
    seen: set[str] = set()
    done: set[str] = set()
    read = skipped = 0
    logs = sorted((p.stat().st_mtime, p) for p in root.rglob("*.jsonl") if "subagents" not in p.parts)
    for number, (_, path) in enumerate(x for x in logs if x[0] >= start):
        mine: Days = {}  # added only when the whole log was read, so "not counted" is true
        try:
            with path.open("rb", buffering=trust.BUFFER) as fh:
                if since and trust._ends_before(fh, since):
                    continue
                tally(fh, mine, seen, done, number)
        except (OSError, MemoryError):
            skipped += 1  # one unreadable log must not cost the whole report
            continue
        if since:
            mine = {k: v for k, v in mine.items() if k[0] >= since}
        out.update(mine)  # keys carry the log's number, so nothing is overwritten
        read += 1
    return out, read, skipped


# -------------------------------------------------------------------- report
MOVES = {
    "passed": "a test had passed when it stopped",
    "nothing": "nothing was run after its last edit",
    "looked": "it looked at its own diff",
}


def _total(counts: Iterable[Counter]) -> Counter:
    total: Counter = Counter()
    for c in counts:
        total.update(c)
    return total


def _pct(k: int, n: int) -> str:
    return trust._share(k, n).strip() if n else "-"


def _row(label: str, c: Counter) -> str:
    stops = c["stops"]
    reads = f"{c['reads'] / c['edits']:.1f}" if c["edits"] >= trust.MIN_STOPS else "-"
    return (
        f"  {label:<17.17} {stops:>5} {_pct(c['passed'], stops):>6} {_pct(c['nothing'], stops):>6}"
        f" {_pct(c['unclear'], stops):>7} {_pct(c['looked'], stops):>8} {reads:>10}"
        f" {_pct(c['partial'], c['tests']):>7} {_pct(c['piped'], c['shell_tests']):>5}"
    )


def _differs(old: float, new: float, both: float, first: int, last: int) -> bool:
    """Two-proportion z-test on `first` and `last` sessions. Stops inside one session are not independent, so a
    whole session counts as one observation."""
    spread = math.sqrt(both * (1 - both) * (1 / first + 1 / last))
    return spread > 0 and abs(old - new) / spread >= SURE


def _moved(days: Days, newest: str) -> list[str]:
    """What changed for one model at one effort level. Mixing them would show a model switch as a change."""
    cut = (date.fromisoformat(newest) - timedelta(days=RECENT - 1)).isoformat()
    out: list[str] = []
    compared: list[str] = []
    for who in sorted({(model, effort) for _, model, effort, _ in days}):
        sides: tuple[list, list] = ([], [])  # (session, counts): before these days, and within them
        for (day, model, effort, session), c in days.items():
            if (model, effort) == who and c["stops"]:
                sides[day >= cut].append((session, c))
        old, new = (_total(c for _, c in side) for side in sides)
        first, last = (len({session for session, _ in side}) for side in sides)
        n, m = old["stops"], new["stops"]
        if min(n, m) < trust.MIN_STOPS or min(first, last) < MIN_SESSIONS:
            continue
        compared.append(" ".join(who))
        for key, words in MOVES.items():
            a, b = old[key] / n, new[key] / m
            if _differs(a, b, (old[key] + new[key]) / (n + m), first, last):
                size = f"{n} stops in {first} sessions, then {m} in {last}"
                out.append(f"  {' '.join(who)}: {words}: {a:.0%} -> {b:.0%} ({size})")
    if out:
        return out
    if compared:
        return [f"  Nothing moved by more than chance would explain (compared: {', '.join(compared)})."]
    need = f"{trust.MIN_STOPS} stops from {MIN_SESSIONS} sessions"
    return [f"  No model has {need} both in these days and before them. Nothing to compare yet."]


def render(days: Days, read: int, skipped: int = 0, *, color: bool = False) -> str:
    def bold(text: str) -> str:
        return f"\033[1m{text}\033[0m" if color else text

    known = sorted(day for day, *_ in days if day)
    if not known:
        return f"Read {read} Claude Code sessions. There are no tool calls in them yet.\n"
    weeks: dict[date, list[Counter]] = {}
    models: dict[str, list[Counter]] = {}
    for (day, model, effort, _), c in days.items():
        models.setdefault(f"{model} {effort}", []).append(c)
        if day:
            d = date.fromisoformat(day)
            weeks.setdefault(d - timedelta(days=d.weekday()), []).append(c)
    head = (
        f"{'stops':>5} {'passed':>6} {'no run':>6} {'unclear':>7} {'own diff':>8} {'reads/edit':>10} {'partial':>7}"
        f" {'piped':>5}"
    )
    rows = sorted(((name, _total(cs)) for name, cs in models.items()), key=lambda r: -r[1]["stops"])
    out = [
        bold("Has your agent changed?") + f"  {read} sessions, {known[0]} to {known[-1]}",
        "",
        f"  {'week of':<17} {head}",
        *(_row(f"{week:%d %b %Y}", _total(weeks[week])) for week in sorted(weeks)[-12:]),
        "",
        f"  {'model and effort':<17} {head}",
        *(_row(name, c) for name, c in rows[:8]),
        "",
        bold(f"What moved: the last {RECENT} days against the days before, same model and effort"),
        "",
        *_moved(days, known[-1]),
        "",
        "  passed, no run, unclear, own diff: share of the stops that came after a code change",
        "  unclear: something ran, and it is not clear that it tested the change",
        "  The other stops ran the code, a build or a linter but no test, or their test failed.",
        "  reads/edit: files read or searched for each code edit",
        "  partial: share of test runs that ran only part of the suite",
        "  piped: share of Bash test runs piped into tail, grep and the like, so the exit status is not the test's",
        f"  A move needs {MIN_SESSIONS} sessions on each side and a 99% test that counts a session as one observation.",
        "  It does not say why it moved: your tasks change too.",
    ]
    if (date.fromisoformat(known[-1]) - date.fromisoformat(known[0])).days < 28:
        out.append("  To keep more history, raise cleanupPeriodDays in Claude Code's settings (default 30 days).")
    if skipped:
        out.append(f"  {skipped} log{'s' if skipped != 1 else ''} could not be read and are not counted.")
    out.append("  Read from your own logs. Nothing left this machine.")
    return "\n".join(out) + "\n"
