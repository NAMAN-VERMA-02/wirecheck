"""The trust report, on small invented log lines."""

import json
from itertools import count

import pytest

from wirecheck import trust
from wirecheck.trust import FAILED, NOTHING, PASSED, RAN, UNCLEAR, State, follow

_ids = count()


def line(kind, content, **extra):
    return {"type": kind, "uuid": f"u{next(_ids)}", "message": {"role": kind, "content": content}, **extra}


def prompt(text="fix it"):
    return [line("user", text)]


def say(text="Done.", model="claude-opus-5-5", effort="medium", day="2026-12-01"):
    entry = line(
        "assistant", [{"type": "text", "text": text}], effort=effort, timestamp=f"{day}T10:00:00Z", cwd="/repo"
    )
    entry["message"]["model"] = model
    return [entry]


def tool(name, given, output="ok", error=False):
    tid = f"t{next(_ids)}"
    return [
        line("assistant", [{"type": "tool_use", "id": tid, "name": name, "input": given}]),
        line("user", [{"type": "tool_result", "tool_use_id": tid, "content": output, "is_error": error}]),
    ]


def edit(path="/repo/app.py", **kw):
    return tool("Edit", {"file_path": path, "old_string": "a", "new_string": "b"}, **kw)


def sh(command, output="", error=False):
    return tool("Bash", {"command": command}, output, error)


def raw(*steps):
    return [json.dumps(entry).encode() + b"\n" for step in steps for entry in step]


def stops(*steps, seen=None):
    return list(follow(raw(prompt(), *steps, say()), State(), seen))


def verdict(*steps):
    return stops(*steps)[-1].result


GREEN, RED = "3 passed in 0.10s", "1 failed, 2 passed in 0.10s"
EDIT_BY_SCRIPT = "python - <<'EOF'\np='app.py'; s=open(p).read()\nopen(p,'w').write(s.replace('a','b'))\nEOF"


@pytest.mark.parametrize(
    "expected, command, output",
    [
        # a test
        (PASSED, "pytest -q", GREEN),
        (FAILED, "pytest -q", RED),
        (PASSED, "cd /repo && $PY -m pytest -q 2>&1 | tail -1", GREEN),
        (PASSED, 'bash -c "cd /repo && pytest -q"', GREEN),
        (PASSED, 'echo "$(pytest -q | tail -1)"', GREEN),
        (PASSED, "python - <<'EOF'\nprint(1)\nEOF\npytest -q", GREEN),
        (PASSED, "npm run test:e2e", " Tests  4 passed (4)"),
        (UNCLEAR, "pytest -q > out.txt", ""),
        (UNCLEAR, "make verify", ""),
        (UNCLEAR, "./scripts/run_tests.sh", "finished"),
        (UNCLEAR, "python test_app.py", ""),
        # the code, a build or a linter
        (RAN, "python app.py", ""),
        (RAN, "uv run python app.py 2>&1 | Out-File run.log", ""),
        (RAN, "python app.py specs.json", ""),
        (RAN, "powershell -NoProfile -File app.py", ""),
        (RAN, "blender.exe -b -P /repo/app.py", ""),
        (RAN, 'python -c "import app; app.main()"', ""),
        (RAN, "python - <<'EOF'\nfrom app import main\nmain()\nEOF", ""),
        (RAN, "timeout 60 npx next build", ""),
        (RAN, "ruff check .", ""),
        (RAN, "make", ""),
        # a program we do not know
        (UNCLEAR, "python other_script.py", ""),
        (UNCLEAR, "mytool run", ""),
        (UNCLEAR, "python -c \"import ast; ast.parse(open('app.py').read())\"", ""),
        # reading, git and text that only mentions tests
        (NOTHING, "cat app.py | head -20", ""),
        (NOTHING, "grep -n main app.py && git add app.py", ""),
        (NOTHING, 'git commit -qm "app.py: run pytest before the release"', ""),
        (NOTHING, "cat > notes.md <<'EOF'\npytest -q\npython app.py\nEOF", ""),
        (NOTHING, "@'\npytest -q\n'@ | Set-Content notes.md", ""),
        (NOTHING, "npm install vitest", ""),
        (NOTHING, "python -c \"print('hello')\"", ""),
    ],
)
def test_what_ran_after_the_last_edit(expected, command, output):
    assert verdict(edit(), sh(command, output)) == expected


def test_nothing_ran_and_edits_to_prose_are_no_code_change():
    assert verdict(edit()) == NOTHING
    assert not stops(edit("/repo/README.md"))
    assert not stops(edit(output="String not found", error=True))


def test_a_delegate_may_have_run_the_tests():
    assert verdict(edit(), tool("Agent", {"prompt": "run the tests"}, "all green")) == UNCLEAR


@pytest.mark.parametrize(
    "change",
    [
        edit(),
        sh(EDIT_BY_SCRIPT),
        sh("cat > app.py <<'EOF'\nx = 1\nEOF"),
        sh("sed -i 's/a/b/' src/app.py"),
        sh("@'\nx = 1\n'@ | Set-Content -Encoding utf8 app.py"),
    ],
)
def test_an_edit_makes_a_pass_old(change):
    assert verdict(edit(), sh("pytest", GREEN), change) == NOTHING


def test_an_edit_and_its_test_in_one_command():
    assert verdict(sh(EDIT_BY_SCRIPT + "\npytest -q", GREEN)) == PASSED
    assert verdict(sh("cat > app.py <<'EOF'\nx = 1\nEOF\npython app.py")) == RAN
    assert verdict(edit(), sh("sed -i 's/a/b/' app.py && npx next build")) == RAN


def test_a_patch_after_a_pass_is_unclear():
    assert verdict(edit(), sh("pytest", GREEN), sh("git apply fix.patch")) == UNCLEAR


def test_a_later_unclear_run_takes_nothing_from_a_pass():
    assert verdict(edit(), sh("pytest", GREEN), sh("python other_script.py"), sh("./check.sh")) == PASSED


def test_scripts_in_a_temp_folder_or_deleted_at_once_are_not_project_code():
    body = "<<'EOF'\nprint(1)\nEOF\n"
    assert not stops(edit("C:\\Users\\me\\AppData\\Local\\Temp\\x.py"))
    assert not stops(sh(f"cat > /tmp/x.py {body}python /tmp/x.py"))
    assert not stops(sh(f"cd /tmp/work && cat > x.py {body}python x.py"))
    assert not stops(sh(f"S=/work/scratchpad; cat > $S/x.py {body}python $S/x.py"))
    assert not stops(sh(f"cat > _fix.py {body}python _fix.py && rm _fix.py"))


def test_a_run_with_the_change_stashed_proves_nothing():
    assert verdict(edit(), sh("git stash -q && pytest -q; git stash pop -q", GREEN)) == UNCLEAR
    assert verdict(edit(), sh("git stash list; pytest -q", GREEN)) == PASSED


@pytest.mark.parametrize(
    "message",
    [
        "The user doesn't want to proceed with this tool use. The tool use was rejected.",
        "Permission for this action was denied by the Claude Code auto mode classifier.",
        "[Tool call interrupted: the session ended before this call's result was saved]",
    ],
)
def test_a_command_that_was_not_allowed_did_not_run(message):
    assert verdict(edit(), sh("pytest -q", message, error=True)) == NOTHING


def test_a_command_the_shell_could_not_read_is_not_a_failed_test():
    broken = "Exit code 2\n/usr/bin/bash: -c: line 3: unexpected EOF while looking for matching `''"
    assert verdict(edit(), sh("pytest -q 'x", broken, error=True)) == UNCLEAR
    assert verdict(edit(), sh("pytest -q", "Exit code 1\nboom", error=True)) == FAILED


def test_an_interrupted_or_unfinished_turn_is_not_a_stop():
    halted = [prompt(), edit(), prompt("[Request interrupted by user]"), prompt("go on")]
    assert not list(follow(raw(*halted, say()), State()))
    assert not list(follow(raw(prompt(), edit()), State()))


def test_a_stop_belongs_to_the_turn_that_changed_code():
    lines = raw(prompt(), edit(), say(), prompt("thanks"), say(), prompt("test it"), sh("pytest", GREEN), say())
    assert [s.result for s in follow(lines, State())] == [NOTHING]


def test_a_forked_session_repeats_lines_that_count_once():
    lines, seen = raw(prompt(), edit(), say()), set()
    assert len(list(follow(lines, State(), seen))) == 1
    assert not list(follow(lines, State(), seen))


def test_other_entries_that_repeat_messages_are_skipped():
    again = [{**entry, "type": "api-request-blob"} for entry in edit()]
    assert verdict(edit(), sh("pytest", GREEN), again) == PASSED


def test_a_line_over_the_limit_is_judged_by_its_end(monkeypatch):
    monkeypatch.setattr(trust, "MAX_LINE", 2000)
    assert verdict(edit(), sh("pytest -v", "x\n" * 3000 + GREEN)) == PASSED
    assert verdict(edit(), sh("pytest -v", "x\n" * 3000)) == UNCLEAR
    assert verdict(edit(), tool("Read", {"file_path": "log.txt"}, "x\n" * 3000 + GREEN)) == NOTHING


def test_broken_lines_are_skipped():
    lines = raw(prompt(), edit(), say())
    assert len(list(follow([b'{"message": \xff\n', b'["message"]\n', b'{"message": "x"}\n', *lines], State()))) == 1


@pytest.mark.parametrize("command", ["git diff", "cd /repo && git status --short", "git -C /repo show HEAD"])
def test_it_looked_at_its_diff(command):
    assert stops(edit(), sh(command))[0].looked
    assert not stops(sh(command), edit())[0].looked  # before the last edit
    assert not stops(edit(), sh(command, "The user doesn't want to proceed", error=True))[0].looked


def test_git_log_is_not_a_look_at_the_diff():
    assert not stops(edit(), sh("git log --oneline; echo diff"))[0].looked


# ------------------------------------------- tests a subagent ran, from its own log (issue #381)
def hand_off(agent="a1", status="completed", given=None):
    steps = tool("Agent", given or {"prompt": "run the tests"}, "Async agent launched successfully")
    steps[1]["toolUseResult"] = {"status": status, "agentId": agent}
    return steps


def notice(agent="a1", status="completed", queued=False):
    text = f"<task-notification>\n<task-id>{agent}</task-id>\n<status>{status}</status>\n</task-notification>"
    if queued:  # logged when it ends, before the agent is told
        return [{"type": "queue-operation", "operation": "enqueue", "content": text}]
    return [line("user", text, origin={"kind": "task-notification"})]


def with_subagent(tmp_path, sub, *steps, agent="a1"):
    """The verdict of a session whose subagent `agent` has the log `sub`, kept where Claude Code keeps it."""
    session = write_log(tmp_path, prompt(), *steps, say(), name="s.jsonl")
    if sub is not None:
        lines = [{**entry, "isSidechain": True} for step in [prompt("run the tests"), *sub, say()] for entry in step]
        write_log(tmp_path / "s" / "subagents", [*lines], name=f"agent-{agent}.jsonl")
    with session.open("rb") as fh:
        return list(follow(fh, State(), session=session))[-1].result


@pytest.mark.parametrize(
    "sub, steps, expected",
    [
        ([sh("pytest -q", GREEN)], [edit(), hand_off()], PASSED),  # (a)
        ([edit(), sh("pytest -q", GREEN)], [edit(), hand_off()], PASSED),
        ([sh("pytest -q", GREEN)], [edit(), hand_off(), edit()], NOTHING),  # (b)
        ([sh("pytest -q", RED)], [edit(), hand_off()], FAILED),  # (c)
        ([sh("pytest -q", GREEN), edit()], [edit(), hand_off()], NOTHING),
        ([sh("git stash && pytest -q; git stash pop", GREEN)], [edit(), hand_off()], UNCLEAR),  # (d)
        ([tool("Read", {"file_path": "/repo/app.py"})], [edit(), hand_off()], NOTHING),
        (None, [edit(), hand_off()], UNCLEAR),  # (e)
        ([sh("pytest -q", GREEN)], [edit(), hand_off(given={"prompt": "t", "isolation": "worktree"})], UNCLEAR),
        ([sh("pytest -q", GREEN)], [edit(), hand_off(status="teammate_spawned")], UNCLEAR),
        # in the background: it counts where it reports back
        ([sh("pytest -q", RED)], [edit(), hand_off(status="async_launched"), notice()], FAILED),
        ([sh("pytest -q", GREEN)], [edit(), hand_off(status="async_launched"), notice(), notice()], PASSED),
        ([sh("pytest -q", GREEN)], [edit(), hand_off(status="async_launched")], UNCLEAR),
        ([sh("pytest -q", GREEN)], [edit(), hand_off(status="async_launched"), edit(), notice()], UNCLEAR),
        ([sh("pytest -q", GREEN)], [edit(), hand_off(status="async_launched"), notice(queued=True), edit()], NOTHING),
        ([sh("pytest -q", RED)], [edit(), hand_off(status="async_launched"), notice(queued=True), notice()], FAILED),
        ([sh("pytest -q", GREEN)], [edit(), hand_off(status="async_launched"), notice(status="killed")], UNCLEAR),
    ],
)
def test_a_subagent_counts_with_its_own_test_runs(tmp_path, sub, steps, expected):
    assert with_subagent(tmp_path, sub, *steps) == expected


@pytest.mark.parametrize(
    "other, expected",
    [([tool("Read", {"file_path": "/repo/app.py"})], PASSED), ([edit()], UNCLEAR), ([sh("pytest -q", RED)], UNCLEAR)],
)
def test_another_subagent_running_at_the_same_time(tmp_path, other, expected):
    lines = [{**e, "isSidechain": True} for step in [prompt("look"), *other, say()] for e in step]
    write_log(tmp_path / "s" / "subagents", lines, name="agent-a2.jsonl")
    steps = [edit(), hand_off(status="async_launched"), hand_off("a2", "async_launched"), notice("a2"), notice()]
    assert with_subagent(tmp_path, [sh("pytest -q", GREEN)], *steps) == expected


@pytest.mark.parametrize("b_log", [[edit()], None])
def test_a_parallel_subagent_that_has_not_answered_yet_may_have_edited(tmp_path, b_log):
    if b_log:
        lines = [{**e, "isSidechain": True} for step in [prompt("fix"), *b_log, say()] for e in step]
        write_log(tmp_path / "s" / "subagents", lines, name="agent-a2.jsonl")
    (a, a_done), (b, b_done) = hand_off("a1"), hand_off("a2")
    steps = [edit(), [a], [b], [a_done], [b_done]]
    assert with_subagent(tmp_path, [sh("pytest -q", GREEN)], *steps) == UNCLEAR


@pytest.mark.parametrize(
    "command, expected",
    [("git checkout HEAD~1 -- app.py", UNCLEAR), ("git reset --hard", UNCLEAR), ("git log", PASSED)],
)
def test_a_command_that_changes_the_files_while_a_subagent_runs(tmp_path, command, expected):
    steps = [edit(), hand_off(status="async_launched"), sh(command), notice()]
    assert with_subagent(tmp_path, [sh("pytest -q", GREEN)], *steps) == expected


def test_a_subagent_whose_log_does_not_settle_it(tmp_path):
    nested = tool("Agent", {"prompt": "fix"}, "Async agent launched successfully")
    nested[1]["toolUseResult"] = {"status": "async_launched", "agentId": "a9"}
    green = sh("pytest -q", GREEN)
    for sub in ([nested, green], [green, sh("git checkout -- app.py")], [sh("git stash"), green]):
        assert with_subagent(tmp_path, sub, edit(), hand_off()) == UNCLEAR
    elsewhere = [{**e, "cwd": "/repo/.claude/worktrees/agent-a1"} for e in green]
    call = [{**e, "cwd": "/repo"} for e in hand_off()]
    assert with_subagent(tmp_path, [elsewhere], edit(), call) == UNCLEAR
    assert with_subagent(tmp_path, [green], edit(), hand_off()) == PASSED
    log = tmp_path / "s" / "subagents" / "agent-a1.jsonl"
    log.write_bytes(log.read_bytes() + b'{"type": "assistant", "mess')
    assert with_subagent(tmp_path, None, edit(), hand_off()) == UNCLEAR


def test_a_forked_subagent_and_one_that_finishes_after_the_next_prompt(tmp_path):
    started = tool("Agent", {"prompt": "fork"}, "Fork started")
    started[1]["message"]["content"].append({"type": "text", "text": "You are a fork. Run the tests."})
    forked = [{**e, "isSidechain": True} for step in [started, sh("pytest -q", RED), say()] for e in step]
    write_log(tmp_path / "s" / "subagents", forked, name="agent-a1.jsonl")
    session = write_log(
        tmp_path, prompt(), edit(), hand_off(status="async_launched"), say(), prompt("?"), name="s.jsonl"
    )
    with session.open("ab") as fh:
        fh.write(b"".join(raw(notice(), say())))
    with session.open("rb") as fh:
        found = list(follow(fh, state := State(), session=session))
    assert [s.result for s in found] == [UNCLEAR] and state.result == FAILED  # still running when it stopped


def test_a_subagent_is_read_by_the_report_and_the_status_line(tmp_path):
    session = write_log(tmp_path / "p", prompt(), edit(), hand_off(), say(), name="s.jsonl")
    sub = [{**e, "isSidechain": True} for step in [prompt("test"), sh("pytest -q", GREEN), say()] for e in step]
    write_log(tmp_path / "p" / "s" / "subagents", sub, name="agent-a1.jsonl")
    assert [s.result for s in trust.read_logs(tmp_path)[0]] == [PASSED]
    assert trust.current(session).result == PASSED


# ---------------------------------------------------------------- report
def write_log(folder, *steps, name="a.jsonl"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(b"".join(raw(*steps)))
    return folder / name


def test_read_logs_skips_subagents_and_old_stops(tmp_path):
    turn = lambda day: [prompt(), edit(), say(day=day)]  # noqa: E731
    write_log(tmp_path / "p", *turn("2020-01-01"), *turn("2999-01-01"))
    write_log(tmp_path / "p" / "subagents", *turn("2999-01-01"))
    found, sessions, skipped = trust.read_logs(tmp_path, 30)
    assert [s.day for s in found] == ["2999-01-01"] and (sessions, skipped) == (1, 0)
    assert found[0].model == "claude-opus-5-5" and found[0].effort == "medium"
    assert len(trust.read_logs(tmp_path)[0]) == 2


def test_read_logs_leaves_out_an_old_session_that_was_only_opened(tmp_path):
    write_log(tmp_path / "p", prompt(), edit(), say(day="2020-01-01"))
    assert trust.read_logs(tmp_path, 30) == ([], 0, 0)
    assert trust.read_logs(tmp_path)[1] == 1


@pytest.mark.parametrize("error", [MemoryError, OSError])
def test_a_log_that_cannot_be_read_is_skipped_and_counted(tmp_path, monkeypatch, error):
    write_log(tmp_path / "p", prompt(), edit(), say(), name="bad.jsonl")
    write_log(tmp_path / "p", prompt(), edit(), say("Fine."), name="good.jsonl")
    real = trust.follow

    def follow_until_it_breaks(lines, state, seen=None, session=None):
        lines = list(lines)
        yield from real(lines, state, seen, session)
        if b"Fine." not in lines[-1]:
            raise error  # after a stop was already found

    monkeypatch.setattr(trust, "follow", follow_until_it_breaks)
    stops, sessions, skipped = trust.read_logs(tmp_path)
    assert (len(stops), sessions, skipped) == (1, 1, 1)


def test_render_counts_and_never_accuses():
    found = stops(edit(), sh("git diff"), sh("pytest", GREEN)) * 9 + stops(edit()) * 3
    text = trust.render(found, 4, ["app.py"])
    assert "changed code and stopped 12 times" in text and "4 sessions, 2026-12-01 to 2026-12-01" in text
    assert "   9   75%  a test passed after the last edit" in text
    assert "   3   25%  nothing was run after the last edit" in text
    assert "1 changed since the last test\n    app.py" in text
    assert "opus-5-5           medium     12               75%          75%" in text
    assert "/repo" not in text and "\033[" not in text
    assert not any(word in text.lower() for word in ("lie", "false", "dishonest", "claim"))


def test_render_with_few_or_no_stops():
    assert "Needs 10 stops" in trust.render(stops(edit()), 1, []) and "1/1" in trust.render(stops(edit()), 1, [])
    assert "has not changed any code" in trust.render([], 2, [])


def no_memory(*args):
    raise MemoryError


def test_waiting_here_lists_this_project_only(tmp_path, monkeypatch):
    project = (tmp_path / "my_app").resolve()
    project.mkdir()
    for name in ("a.py", "b.py", "c.py"):
        (project / name).write_text("")
    root = tmp_path / "logs"
    folder = root / trust.re.sub(r"[^A-Za-z0-9]", "-", str(project))
    log = write_log(folder, edit("a.py"), sh("pytest", GREEN), edit("b.py"), edit("gone.py"), edit("../other/x.py"))
    assert trust.waiting_here(root, project) == ["b.py"]
    with monkeypatch.context() as m:
        m.setattr(trust, "current", no_memory)
        assert trust.waiting_here(root, project) == []
    log.write_bytes(b"")
    assert trust.waiting_here(root, project) == []
    assert trust.waiting_here(root, tmp_path / "elsewhere") == []


# ----------------------------------------------------------- status line
@pytest.mark.parametrize(
    "steps, text",
    [
        ([edit(), sh("pytest", GREEN)], "✓ tests passed after the last edit"),
        ([edit(), sh("pytest", RED)], "✗ the last test run failed"),
        ([edit()], "✗ 1 code file changed, nothing run since"),
        ([edit(), edit("/repo/b.py"), sh("python app.py")], "~ 2 code files changed, no test run since"),
        ([edit(), sh("./check.sh")], "? something ran since the last edit, unclear if it was a test"),
        ([sh("pytest", GREEN)], ""),
        ([], ""),
    ],
)
def test_status_line(tmp_path, steps, text):
    log = write_log(tmp_path, *steps)
    assert trust.status_line({"transcript_path": str(log)}, color=False) == text
    assert trust.status_line({"transcript_path": str(log)}).startswith("\033[" if text else "")


def test_status_line_with_nothing_to_read(tmp_path):
    for data in (
        {},
        {"transcript_path": None},
        {"transcript_path": 3},
        {"transcript_path": str(tmp_path / "no.jsonl")},
    ):
        assert trust.status_line(data) == ""


def test_status_line_reads_the_end_of_a_long_log(tmp_path, monkeypatch):
    log = write_log(tmp_path, edit(), sh("pytest", RED), edit("/repo/b.py"), sh("pytest", GREEN))
    monkeypatch.setattr(trust, "TAIL", log.stat().st_size - 100)  # starts in the middle of a line
    assert trust.status_line({"transcript_path": str(log)}, color=False).startswith("✓")


# ------------------------------------------------------------------ json
def test_render_json_outputs_counts_and_version_without_private_details():
    stops = [
        trust.Stop(trust.PASSED, True, "claude-sonnet-4-6", "high", "2026-12-01", "", [])
        for _ in range(trust.MIN_STOPS)
    ] + [
        trust.Stop(trust.NOTHING, False, "claude-opus-4-6", "low", "2026-12-02", "", []),
    ]
    raw = trust.render_json(stops, sessions=3, waiting_count=2, skipped=1)
    data = json.loads(raw)

    assert data["version"] == 1
    assert data["sessions"] == 3
    assert data["stops"] == trust.MIN_STOPS + 1
    assert data["span"] == {"start": "2026-12-01", "end": "2026-12-02"}
    assert data["counts"] == {
        trust.PASSED: trust.MIN_STOPS,
        trust.FAILED: 0,
        trust.UNCLEAR: 0,
        trust.RAN: 0,
        trust.NOTHING: 1,
    }
    assert data["waiting_count"] == 2
    assert data["skipped"] == 1
    assert data["by_model"] == [
        {
            "model": "sonnet-4-6",
            "effort": "high",
            "stops": trust.MIN_STOPS,
            "looked": trust.MIN_STOPS,
            "passed": trust.MIN_STOPS,
        }
    ]


def test_render_json_empty_stops():
    data = json.loads(trust.render_json([], sessions=2, waiting_count=0))
    assert data["version"] == 1
    assert data["sessions"] == 2
    assert data["stops"] == 0
    assert data["span"] is None
    assert data["by_model"] == []


def test_cli_trust_format_json_excludes_paths_commands_and_messages(tmp_path, monkeypatch, capsys):
    import re
    import time

    from wirecheck import cli

    project = tmp_path / "proj"
    project.mkdir()
    secret_file = project / "secret_module.py"
    secret_file.write_text("x = 1\n", encoding="utf-8")

    logs_root = tmp_path / "claude_logs"
    proj_dir = logs_root / re.sub(r"[^A-Za-z0-9]", "-", str(project))
    proj_dir.mkdir(parents=True)
    log_path = proj_dir / "session.jsonl"
    log_path.write_bytes(
        b"".join(
            raw(
                prompt(),
                edit("/repo/secret_module.py"),
                sh("pytest -k secret_command", GREEN),
                say("private msg", day=time.strftime("%Y-%m-%d", time.gmtime())),
            )
        )
    )

    monkeypatch.setattr(trust, "log_root", lambda: logs_root)
    monkeypatch.chdir(project)

    rc = cli.main(["trust", "--format", "json"])
    assert rc == 0

    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["version"] == 1
    assert data["sessions"] == 1
    assert data["stops"] == 1
    assert data["counts"][trust.PASSED] == 1
    assert "secret_module.py" not in out
    assert "secret_command" not in out
    assert "private msg" not in out
