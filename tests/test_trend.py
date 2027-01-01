"""The behaviour trend: counts from invented Claude Code log lines."""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from datetime import date, timedelta
from itertools import count

from wirecheck import cli, trend, trust

_IDS = count()


def session(*steps, day="2026-03-02", model="claude-opus-5-6", effort="high") -> list[bytes]:
    """A prompt, the agent's steps (tool name, input, output) and its closing message, as log lines."""

    def line(kind, content, **message):
        entry = {"type": kind, "uuid": f"u{next(_IDS)}", "timestamp": f"{day}T10:00:00Z", "effort": effort}
        entry["message"] = {"role": kind, "content": content, **message}
        return json.dumps(entry).encode()

    lines = [line("user", "please do it")]
    for name, given, output in steps:
        call = f"t{next(_IDS)}"
        lines.append(line("assistant", [{"type": "tool_use", "id": call, "name": name, "input": given}], model=model))
        lines.append(line("user", [{"type": "tool_result", "tool_use_id": call, "content": output}]))
    lines.append(line("assistant", [{"type": "text", "text": "Done."}], model=model))
    return lines


def read(path="app.py"):
    return "Read", {"file_path": path}, "1 def f(): pass"


def edit(path="app.py"):
    return "Edit", {"file_path": path}, "ok"


def bash(command, output="3 passed in 0.10s"):
    return "Bash", {"command": command}, output


def tallied(*sessions) -> Counter:
    days, seen, done = {}, set(), set()
    for number, lines in enumerate(sessions):
        trend.tally(lines, days, seen, done, number)
    return trend._total(days.values())


def test_counts_reads_edits_tests_and_the_stop():
    c = tallied(
        session(
            read(),
            bash("sed -n 1,20p app.py", "def f(): pass"),
            edit(),
            edit("notes.md"),  # not code
            bash("pytest -k one 2>&1 | tail -5"),
            bash("git diff", "diff --git a/app.py"),
        )
    )
    assert (c["reads"], c["edits"], c["tests"], c["partial"]) == (2, 1, 1, 1)
    assert (c["shell_tests"], c["piped"]) == (1, 1)
    assert (c["stops"], c["passed"], c["looked"], c["nothing"]) == (1, 1, 1, 0)


def test_a_run_that_may_be_a_test_is_unclear_not_missing():
    c = tallied(session(edit(), bash("./scripts/check.sh", "")))
    assert (c["stops"], c["unclear"], c["passed"], c["nothing"]) == (1, 1, 0, 0)


def test_what_counts_as_reading_through_the_shell():
    for command in ("cat app.py", "cd src && grep -rn save .", "ls", "sed -n 1,9p a.py", "Get-Content a.py"):
        assert trend._reads(command), command
    for command in (
        "cat > a.py <<'EOF'\nfind = 1\nEOF",
        "python - <<'PY'\nhead = 1\nls\nPY",
        'git commit -m "fix\nfind the bug"',
        "$s = @'\ngrep me\n'@",
        "pytest -q | tail -5",
    ):
        assert not trend._reads(command), command


def test_which_pipes_hide_the_exit_status():
    assert trend._piped("pytest | tail -20")
    assert trend._piped("cd app && npm test 2>&1 | grep -i fail")
    assert not trend._piped("set -o pipefail; pytest | tail")
    assert not trend._piped("pytest -q && git log | head")  # the pipe belongs to another step
    assert not trend._piped("ls tests | head")
    assert not trend._piped("pytest || echo failed")


def test_a_resumed_session_is_counted_once():
    lines = session(edit(), bash("pytest"))
    c = tallied(lines, lines)
    assert (c["stops"], c["edits"], c["tests"]) == (1, 1, 1)


def stops(n, *, diff: bool, day: str) -> list[list[bytes]]:
    steps = [edit(), bash("git diff", "")] if diff else [edit()]
    return [session(*steps, day=day) for _ in range(n)]


def report(*sessions) -> str:
    days, seen, done = {}, set(), set()
    for number, lines in enumerate(sessions):
        trend.tally(lines, days, seen, done, number)
    return trend.render(days, len(sessions))


def test_a_clear_move_is_listed():
    out = report(*stops(12, diff=False, day="2026-03-02"), *stops(12, diff=True, day="2026-03-16"))
    assert "opus-5-6 high: it looked at its own diff: 0% -> 100% (12 stops in 12 sessions, then 12 in 12)" in out
    assert "nothing was run after its last edit:" not in out  # it did not move


def test_noise_is_not_a_move():
    before = stops(9, diff=False, day="2026-03-02") + stops(3, diff=True, day="2026-03-02")
    after = stops(8, diff=False, day="2026-03-16") + stops(4, diff=True, day="2026-03-16")
    assert "Nothing moved by more than chance would explain (compared: opus-5-6 high)." in report(*before, *after)


def test_too_few_stops_are_counts_and_never_a_move():
    out = report(*stops(3, diff=False, day="2026-03-02"), *stops(3, diff=True, day="2026-03-16"))
    assert "3/6" in out  # own diff, both weeks together
    assert "Nothing to compare yet." in out


def test_many_stops_from_a_few_sessions_are_not_a_move():
    before = stops(12, diff=False, day="2026-03-02")
    after = [sum(stops(6, diff=True, day="2026-03-16"), []) for _ in range(3)]  # 18 stops, but only 3 sessions
    out = report(*before, *after)
    assert "100%" not in out.split("What moved")[1]
    assert "Nothing to compare yet." in out


def test_reads_the_logs_under_a_folder(tmp_path):
    (tmp_path / "project").mkdir()
    (tmp_path / "project" / "a.jsonl").write_bytes(b"\n".join(session(edit(), bash("pytest"))))
    (tmp_path / "project" / "subagents").mkdir()
    (tmp_path / "project" / "subagents" / "b.jsonl").write_bytes(b"\n".join(session(edit())))
    days, sessions, skipped = trend.read_logs(tmp_path)
    assert (sessions, skipped) == (1, 0)
    assert trend._total(days.values())["stops"] == 1


def test_a_log_that_fails_part_way_is_not_counted(tmp_path, monkeypatch):
    for name in ("a", "b"):
        (tmp_path / f"{name}.jsonl").write_bytes(b"\n".join(session(edit(), bash("pytest"))))
    real = trend.tally

    def fails_on_the_second(lines, days, seen, done, number):
        real(lines, days, seen, done, number)
        if number == 1:
            raise MemoryError

    monkeypatch.setattr(trend, "tally", fails_on_the_second)
    days, sessions, skipped = trend.read_logs(tmp_path)
    assert (sessions, skipped, trend._total(days.values())["stops"]) == (1, 1, 1)


def test_no_logs():
    assert "no tool calls" in trend.render({}, 0)


def test_read_logs_filters_by_days(tmp_path):
    today = date.today().isoformat()
    old_day = (date.today() - timedelta(days=40)).isoformat()

    (tmp_path / "old_mtime.jsonl").write_bytes(b"\n".join(session(edit(), day=old_day)))
    old_ts = time.time() - 40 * 86400
    os.utime(tmp_path / "old_mtime.jsonl", (old_ts, old_ts))

    (tmp_path / "old_content.jsonl").write_bytes(b"\n".join(session(edit(), day=old_day)))
    (tmp_path / "mixed.jsonl").write_bytes(
        b"\n".join(session(edit(), day=old_day) + session(edit(), day=today))
    )

    all_days, all_sessions, _ = trend.read_logs(tmp_path)
    assert (all_sessions, trend._total(all_days.values())["stops"]) == (3, 4)

    recent_days, recent_sessions, skipped = trend.read_logs(tmp_path, days=10)
    assert (recent_sessions, skipped) == (1, 0)
    assert trend._total(recent_days.values())["stops"] == 1
    assert all(day >= (date.today() - timedelta(days=10)).isoformat() for day, *_ in recent_days)


def test_cli_trend_days(tmp_path, monkeypatch):
    seen_days = []
    monkeypatch.setattr(trust, "log_root", lambda: tmp_path)

    def fake_read_logs(root, days=0):
        seen_days.append(days)
        return {}, 0, 0

    monkeypatch.setattr(trend, "read_logs", fake_read_logs)

    assert cli.main(["trend"]) == 0
    assert cli.main(["trend", "--days", "30"]) == 0
    assert seen_days == [0, 30]
    assert cli.main(["trend", "--days", "0"]) != 0
