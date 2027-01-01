import io
import json
import os
import subprocess
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path

import pytest

import wirecheck
from helpers_repo import Repo
from wirecheck import hooks
from wirecheck.model import Finding, Severity


@dataclass
class FakeResult:
    root: Path
    base: str | None = "HEAD"
    findings: list = field(default_factory=list)
    files_checked: list = field(default_factory=list)
    duration_s: float = 0.01
    stats: dict = field(default_factory=dict)

    def counts(self):
        out = {"error": 0, "warning": 0, "info": 0}
        for f in self.findings:
            out[f.severity.value] += 1
        return out


@pytest.fixture
def fake_engine(monkeypatch):
    """Patch `wirecheck.engine.run_check`, whether or not the real engine exists yet."""
    try:
        from wirecheck import engine
    except ImportError:
        engine = types.ModuleType("wirecheck.engine")
        engine.FAST_RULES = {"WC101", "WC105", "WC201", "WC401"}
        monkeypatch.setitem(sys.modules, "wirecheck.engine", engine)
    monkeypatch.setattr(wirecheck, "engine", engine, raising=False)
    calls = []
    state = {"findings": []}

    def run_check(root, base=None, **kw):
        calls.append({"root": Path(root), "base": base, **kw})
        return FakeResult(root=Path(root), findings=list(state["findings"]), files_checked=kw.get("paths") or [])

    monkeypatch.setattr(engine, "run_check", run_check, raising=False)
    return types.SimpleNamespace(calls=calls, state=state, module=engine)


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1\n")
    return tmp_path.resolve()


ERR = Finding("WC105", Severity.ERROR, "pkg/mod.py", 3, "`Repo` has no member `find`", hint="use `get`")


def run(kind, payload):
    out = io.StringIO()
    code = hooks.run_hook(kind, io.StringIO(json.dumps(payload)), out)
    assert code == 0
    text = out.getvalue()
    return json.loads(text) if text.strip() else None


def test_stop_allows_when_clean(fake_engine, repo):
    assert run("claude-stop", {"cwd": str(repo), "session_id": "s", "stop_hook_active": False}) is None
    assert fake_engine.calls[0]["root"] == repo
    assert fake_engine.calls[0]["base"] is None


def test_stop_blocks_then_loop_guard_lets_through(fake_engine, repo):
    fake_engine.state["findings"] = [ERR]
    sub = repo / "pkg"
    first = run("claude-stop", {"cwd": str(sub), "session_id": "s1", "stop_hook_active": False})
    assert first["decision"] == "block" and "WC105" in first["reason"]
    # Claude continued because of our block, and the same findings remain: allow the stop.
    second = run("claude-stop", {"cwd": str(sub), "session_id": "s1", "stop_hook_active": True})
    assert second is not None and "decision" not in second
    assert "unresolved" in second["systemMessage"]
    # A new turn blocks again.
    third = run("claude-stop", {"cwd": str(sub), "session_id": "s1", "stop_hook_active": False})
    assert third["decision"] == "block"


def test_stop_blocks_again_when_findings_change(fake_engine, repo):
    fake_engine.state["findings"] = [ERR]
    run("claude-stop", {"cwd": str(repo), "session_id": "s2", "stop_hook_active": False})
    other = Finding("WC201", Severity.ERROR, "pkg/mod.py", 9, "bad call", hint="f(a)")
    fake_engine.state["findings"] = [other]
    again = run("claude-stop", {"cwd": str(repo), "session_id": "s2", "stop_hook_active": True})
    assert again["decision"] == "block" and "WC201" in again["reason"]


def test_stop_active_without_our_previous_block_still_blocks(fake_engine, repo):
    fake_engine.state["findings"] = [ERR]
    out = run("claude-stop", {"cwd": str(repo), "session_id": "fresh", "stop_hook_active": True})
    assert out["decision"] == "block"


def test_stop_does_not_block_when_config_fail_on_is_never(fake_engine, repo):
    (repo / ".wirecheck.toml").write_text('fail_on = "never"\n')
    fake_engine.state["findings"] = [ERR]
    assert run("claude-stop", {"cwd": str(repo), "session_id": "n", "stop_hook_active": False}) is None


@pytest.mark.parametrize("filename", ["mod.py", "gui.pyw"])
def test_post_tool_runs_fast_rules_on_edited_file(fake_engine, repo, filename):
    fake_engine.state["findings"] = [ERR]
    payload = {
        "cwd": str(repo),
        "hook_event_name": "PostToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": str(repo / "pkg" / filename)},
        "tool_response": {"filePath": str(repo / "pkg" / filename)},
    }
    out = run("claude-post-tool", payload)
    assert out["decision"] == "block" and "WC105" in out["reason"]
    call = fake_engine.calls[0]
    assert call["paths"] == [f"pkg/{filename}"]
    assert call["rules"] == set(fake_engine.module.FAST_RULES)


def test_post_tool_ignores_non_python_and_outside_files(fake_engine, repo, tmp_path_factory, monkeypatch):
    assert run("claude-post-tool", {"cwd": str(repo), "tool_input": {"file_path": str(repo / "README.md")}}) is None
    elsewhere = tmp_path_factory.mktemp("elsewhere") / "x.py"
    elsewhere.write_text("")
    # The temp dir can sit inside a git work tree (a home directory under git); stop git there.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(elsewhere.parent.parent.resolve()))
    assert run("claude-post-tool", {"cwd": str(repo), "tool_input": {"file_path": str(elsewhere)}}) is None
    assert fake_engine.calls == []


def test_post_tool_checks_file_in_another_repo_there(fake_engine, repo, tmp_path_factory):
    other = tmp_path_factory.mktemp("other")
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    (other / "y.py").write_text("")
    assert run("claude-post-tool", {"cwd": str(repo), "tool_input": {"file_path": str(other / "y.py")}}) is None
    assert [(c["root"], c["paths"]) for c in fake_engine.calls] == [(other.resolve(), ["y.py"])]


def test_hook_never_crashes(fake_engine, repo, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("engine bug")

    monkeypatch.setattr(fake_engine.module, "run_check", boom)
    assert run("claude-stop", {"cwd": str(repo)}) is None
    assert run("claude-post-tool", {"cwd": str(repo), "tool_input": {"file_path": str(repo / "pkg/mod.py")}}) is None
    assert run("gemini-after-agent", {"cwd": str(repo)}) is None
    assert run("gemini-after-tool", {"cwd": str(repo), "tool_input": {"file_path": str(repo / "pkg/mod.py")}}) is None
    out = io.StringIO()
    assert hooks.run_hook("claude-stop", io.StringIO("not json{"), out) == 0
    assert out.getvalue() == ""
    assert hooks.run_hook("claude-stop", io.StringIO("[1, 2]"), out) == 0
    assert out.getvalue() == ""


def test_hook_subprocess_bad_input_exits_zero(tmp_path):
    env = {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"), "PATH": "/usr/bin:/bin"}
    proc = subprocess.run(
        [sys.executable, "-m", "wirecheck", "hook", "claude-stop"],
        input="garbage",
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
    )
    assert proc.returncode == 0
    assert proc.stdout == ""


def test_gemini_after_agent_allows_when_clean(fake_engine, repo):
    payload = {"cwd": str(repo), "session_id": "g", "stop_hook_active": False, "prompt_response": "done"}
    assert run("gemini-after-agent", payload) is None
    assert fake_engine.calls[0]["root"] == repo
    assert fake_engine.calls[0]["report"] == "done"
    # Gemini's transcript is not the Claude Code JSONL the claims check reads.
    assert fake_engine.calls[0]["transcript"] is None


def test_gemini_after_agent_denies_then_loop_guard_lets_through(fake_engine, repo):
    fake_engine.state["findings"] = [ERR]
    payload = {"cwd": str(repo), "session_id": "g1", "stop_hook_active": False, "prompt_response": "done"}
    first = run("gemini-after-agent", payload)
    assert first["decision"] == "deny" and "WC105" in first["reason"]
    second = run("gemini-after-agent", {**payload, "stop_hook_active": True})
    assert second is not None and "decision" not in second
    assert "unresolved" in second["systemMessage"]
    third = run("gemini-after-agent", payload)
    assert third["decision"] == "deny"


def test_gemini_after_tool_runs_fast_rules_on_edited_file(fake_engine, repo):
    fake_engine.state["findings"] = [ERR]
    payload = {
        "cwd": str(repo),
        "hook_event_name": "AfterTool",
        "tool_name": "replace",
        "tool_input": {"file_path": str(repo / "pkg" / "mod.py")},
        "tool_response": {"llmContent": "ok"},
    }
    out = run("gemini-after-tool", payload)
    assert out["decision"] == "deny" and "WC105" in out["reason"]
    call = fake_engine.calls[0]
    assert call["paths"] == ["pkg/mod.py"]
    assert call["rules"] == set(fake_engine.module.FAST_RULES)


def test_gemini_after_tool_warnings_only_add_context(fake_engine, repo):
    warn = Finding("WC401", Severity.WARNING, "pkg/mod.py", 1, "maybe unused", hint="check it")
    fake_engine.state["findings"] = [warn]
    out = run("gemini-after-tool", {"cwd": str(repo), "tool_input": {"file_path": str(repo / "pkg/mod.py")}})
    assert "decision" not in out
    assert out["hookSpecificOutput"] == {"additionalContext": out["hookSpecificOutput"]["additionalContext"]}
    assert "WC401" in out["hookSpecificOutput"]["additionalContext"]


def test_gemini_after_tool_ignores_non_python(fake_engine, repo):
    assert run("gemini-after-tool", {"cwd": str(repo), "tool_input": {"file_path": str(repo / "README.md")}}) is None
    assert fake_engine.calls == []


# ---------------------------------------------------------------- installers
def test_install_claude_creates_settings(tmp_path):
    res = hooks.install_claude(tmp_path, command="wirecheck")
    data = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    assert res.changed and res.backup is None
    stop = data["hooks"]["Stop"]
    assert stop == [{"hooks": [{"type": "command", "command": "wirecheck hook claude-stop", "timeout": 180}]}]
    post = data["hooks"]["PostToolUse"][0]
    assert post["matcher"] == "Edit|Write|MultiEdit|NotebookEdit"
    assert post["hooks"][0]["command"] == "wirecheck hook claude-post-tool"


def test_install_claude_merges_keeps_and_backs_up(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    existing = {
        "permissions": {"allow": ["Bash(ls)"]},
        "hooks": {
            "PostToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo hi"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "./other.sh"}]}],
        },
    }
    original = json.dumps(existing)
    settings.write_text(original)
    res = hooks.install_claude(tmp_path, command="wirecheck")
    data = json.loads(settings.read_text())
    assert data["permissions"] == {"allow": ["Bash(ls)"]}
    assert len(data["hooks"]["PostToolUse"]) == 2 and data["hooks"]["PostToolUse"][0]["matcher"] == "Bash"
    assert len(data["hooks"]["Stop"]) == 2
    assert res.backup == settings.with_name("settings.json.bak")
    assert res.backup.read_text() == original
    # Second install: nothing added, no duplicates.
    again = hooks.install_claude(tmp_path, command="/other/python -m wirecheck")
    assert not again.changed
    data2 = json.loads(settings.read_text())
    assert data2 == data


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-8"])
def test_install_claude_keeps_unicode_readable_and_backs_up_original(tmp_path, encoding):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    original = '{"greeting": "नमस्ते"}\r\n'.encode(encoding)
    settings.write_bytes(original)

    result = hooks.install_claude(tmp_path, command="wirecheck")

    assert result.changed
    assert result.backup.read_bytes() == original
    text = settings.read_text(encoding="utf-8")
    assert "नमस्ते" in text
    assert json.loads(text)["greeting"] == "नमस्ते"
    assert not hooks.install_claude(tmp_path, command="wirecheck").changed


def test_install_claude_rejects_invalid_json(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("{not json")
    with pytest.raises(ValueError):
        hooks.install_claude(tmp_path, command="wirecheck")
    assert settings.read_text() == "{not json"


def test_install_statusline_new_file_then_again(claude_home):
    res = hooks.install_statusline(command="wirecheck")
    settings = claude_home / "settings.json"
    assert res.changed and res.path == settings and res.backup is None
    assert json.loads(settings.read_text()) == {"statusLine": {"type": "command", "command": "wirecheck statusline"}}
    before = settings.read_bytes()
    again = hooks.install_statusline(command="/other/python -m wirecheck")
    assert not again.changed and settings.read_bytes() == before


def test_install_statusline_keeps_other_settings(claude_home):
    settings = claude_home / "settings.json"
    original = json.dumps({"model": "opus", "hooks": {"Stop": []}})
    settings.write_text(original)
    res = hooks.install_statusline(command="wirecheck")
    data = json.loads(settings.read_text())
    assert data.pop("statusLine")["command"] == "wirecheck statusline" and data == json.loads(original)
    assert res.backup.read_text() == original


@pytest.mark.parametrize("text", ['{"statusLine": {"type": "command", "command": "./mine.sh"}}', "{not json"])
def test_install_statusline_leaves_what_it_cannot_change(claude_home, text):
    settings = claude_home / "settings.json"
    settings.write_text(text)
    with pytest.raises(ValueError):
        hooks.install_statusline(command="wirecheck")
    assert settings.read_text() == text and list(claude_home.iterdir()) == [settings]


def test_install_git(repo):
    res = hooks.install_git(repo, command="wirecheck")
    hook = repo / ".git" / "hooks" / "pre-commit"
    text = hook.read_text()
    assert res.changed and "wirecheck check --staged" in text and text.startswith("#!/bin/sh")
    if os.name != "nt":  # no exec bit on Windows; Git for Windows runs the hook through sh
        assert hook.stat().st_mode & 0o111
    again = hooks.install_git(repo, command="wirecheck")
    assert not again.changed
    assert again.backup is None
    assert not hook.with_name("pre-commit.bak").exists()


def test_install_git_backs_up_user_modified_hook(repo, capsys, monkeypatch):
    from wirecheck import cli

    monkeypatch.setattr(hooks, "wirecheck_command", lambda: "wirecheck")
    hooks.install_git(repo, command="wirecheck")
    hook = repo / ".git" / "hooks" / "pre-commit"
    customized = hook.read_text(encoding="utf-8").replace(
        "exec wirecheck check --staged\n",
        "npm run lint || exit 1\nexec wirecheck check --staged\n",
    )
    hook.write_text(customized, encoding="utf-8", newline="\n")

    assert cli.main(["install", "git", "--root", str(repo)]) == 0
    out = capsys.readouterr().out
    backup = hook.with_name("pre-commit.bak")
    assert backup.exists()
    assert backup.read_text(encoding="utf-8") == customized
    assert str(backup) in out
    assert "npm run lint" not in hook.read_text(encoding="utf-8")
    assert "exec wirecheck check --staged" in hook.read_text(encoding="utf-8")

    # Reinstalling with nothing changed is a no-op and writes no backup.
    backup.unlink()
    assert cli.main(["install", "git", "--root", str(repo)]) == 0
    out_again = capsys.readouterr().out
    assert not backup.exists()
    assert "previous version saved" not in out_again


def test_install_git_never_overwrites_an_older_backup(repo):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    own = b"#!/bin/sh\nnpm run lint\n"
    hook.write_bytes(own)
    first = hooks.install_git(repo, force=True, command="wirecheck")
    script = hook.read_bytes()
    second = hooks.install_git(repo, command="uvx wirecheck")
    assert first.backup != second.backup
    assert first.backup.read_bytes() == own
    assert second.backup.read_bytes() == script


def test_install_git_refuses_foreign_hook(repo):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\nrun-linters\n")
    with pytest.raises(FileExistsError):
        hooks.install_git(repo, command="wirecheck")
    assert hook.read_text() == "#!/bin/sh\nrun-linters\n"
    res = hooks.install_git(repo, force=True, command="wirecheck")
    assert "check --staged" in hook.read_text()
    assert res.backup.read_text() == "#!/bin/sh\nrun-linters\n"


def test_install_git_force_backup_is_an_exact_copy(repo):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    original = b"#!/bin/sh\r\n# caf\xe9 check\r\necho mine\r\n"
    hook.write_bytes(original)

    result = hooks.install_git(repo, force=True, command="wirecheck")

    assert result.backup.read_bytes() == original


@pytest.mark.parametrize("command", ["wirecheck", "uvx wirecheck", "'/opt/my env/python' -P -m wirecheck"])
def test_uninstall_git_removes_an_untouched_hook_and_can_run_twice(repo, command):
    hooks.install_git(repo, command=command)
    hook = repo / ".git" / "hooks" / "pre-commit"
    res = hooks.uninstall_git(repo)
    assert res.changed and res.backup is None
    assert not hook.exists()
    assert not hooks.uninstall_git(repo).changed


def test_uninstall_git_restores_the_newest_hook_of_the_user(repo):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\r\necho first\r\n")
    hooks.install_git(repo, force=True, command="wirecheck")  # .bak: first
    hook.write_bytes(b"#!/bin/sh\r\necho second\r\n")
    hooks.install_git(repo, force=True, command="wirecheck")  # .bak2: second
    hooks.install_git(repo, command="uvx wirecheck")  # .bak3: our own hook, which must not come back
    res = hooks.uninstall_git(repo)
    assert res.changed
    assert hook.read_bytes() == b"#!/bin/sh\r\necho second\r\n"
    assert not hook.with_name("pre-commit.bak2").exists()
    assert hook.with_name("pre-commit.bak").exists() and hook.with_name("pre-commit.bak3").exists()
    assert not hooks.uninstall_git(repo).changed
    assert hook.read_bytes() == b"#!/bin/sh\r\necho second\r\n"


@pytest.mark.parametrize(
    "edit",
    [
        lambda text: text + "echo mine\n",
        lambda text: text.replace("exec wirecheck", "exec ruff check && wirecheck"),
    ],
)
def test_uninstall_git_keeps_a_copy_of_an_edited_hook(repo, edit, capsys):
    from wirecheck import cli

    hooks.install_git(repo, command="wirecheck")
    hook = repo / ".git" / "hooks" / "pre-commit"
    edited = edit(hook.read_text())
    hook.write_text(edited)
    hook.with_name("pre-commit.removed").write_text("older copy\n")
    assert cli.main(["uninstall", "git", "--root", str(repo)]) == 0
    assert not hook.exists()
    assert hook.with_name("pre-commit.removed").read_text() == "older copy\n"
    assert hook.with_name("pre-commit.removed2").read_text() == edited
    assert "pre-commit.removed2" in capsys.readouterr().out


def test_uninstall_git_leaves_a_foreign_hook(repo):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nmine\n")
    hook.with_name("pre-commit.bak").write_text("#!/bin/sh\nold\n")
    assert not hooks.uninstall_git(repo).changed
    assert hook.read_text() == "#!/bin/sh\nmine\n"


def test_uninstall_git_uses_core_hooks_path(repo):
    subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", "githooks"], check=True)
    hooks.install_git(repo, command="wirecheck")
    assert (repo / "githooks" / "pre-commit").exists()
    assert hooks.uninstall_git(repo).changed
    assert not (repo / "githooks" / "pre-commit").exists()


def test_uninstall_git_not_a_repo(tmp_path):
    with pytest.raises(ValueError, match="not a git repository"):
        hooks.uninstall_git(tmp_path)


AGENTS = [
    (hooks.install_claude, hooks.uninstall_claude, ".claude/settings.json"),
    (hooks.install_gemini, hooks.uninstall_gemini, ".gemini/settings.json"),
    (hooks.install_cursor, hooks.uninstall_cursor, ".cursor/hooks.json"),
]


@pytest.mark.parametrize("command", ["wirecheck", "uvx wirecheck", "'/opt/my env/python' -P -m wirecheck"])
@pytest.mark.parametrize("install,uninstall,name", AGENTS)
def test_uninstall_gives_back_the_file_from_before_install(repo, install, uninstall, name, command):
    path = repo / name
    path.parent.mkdir()
    events = {"stop": [{"command": "mine"}], "Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}
    before = json.dumps({"version": 1, "other": "नाम", "hooks": events}, ensure_ascii=False, indent=2) + "\n"
    path.write_bytes(before.encode())
    install(repo, command=command)
    installed = path.read_bytes()
    res = uninstall(repo)
    assert res.changed and res.backup.read_bytes() == installed
    assert path.read_bytes() == before.encode()
    assert not uninstall(repo).changed
    assert path.read_bytes() == before.encode()


@pytest.mark.parametrize("install,uninstall,name", AGENTS)
def test_uninstall_after_install_on_a_new_file(repo, install, uninstall, name):
    install(repo, command="wirecheck")
    uninstall(repo)
    assert "wirecheck" not in (repo / name).read_text()
    assert "hooks" not in json.loads((repo / name).read_text())


@pytest.mark.parametrize("install,uninstall,name", AGENTS)
def test_uninstall_without_a_file_creates_none(repo, install, uninstall, name):
    assert not uninstall(repo).changed
    assert not (repo / name).parent.exists()


def test_uninstall_claude_keeps_every_other_character(repo):
    path = repo / ".claude" / "settings.json"
    path.parent.mkdir()
    before = (
        '\ufeff{\r\n\t"limit": 1.50,  "name": "\\u00e9 } ] ,",\r\n'
        '\t"hooks": {"Stop": [ {"hooks": [%s{"command": "mine"}%s]} ],\r\n'
        '\t\t"PostToolUse": [{"command": "first"}%s, {"command": "last"}]}\r\n}'
    )
    ours = '{"type": "command", "command": "wirecheck hook claude-stop"}'
    post = '{"hooks": [{"command": "python3 -m wirecheck hook claude-post-tool"}]}'
    path.write_bytes((before % (ours + ", ", ", " + ours, ", " + post)).encode())
    assert hooks.uninstall_claude(repo).changed
    assert path.read_bytes() == (before % ("", "", "")).encode()


@pytest.mark.parametrize(
    "command",
    ["wirecheck hook claude-stop || true", "ruff check && wirecheck hook claude-stop", "my-wirecheck hook claude-stop"],
)
def test_uninstall_leaves_commands_that_wirecheck_did_not_write(repo, command):
    path = repo / ".claude" / "settings.json"
    path.parent.mkdir()
    before = json.dumps({"hooks": {"Stop": [{"hooks": [{"command": command}]}]}}).encode()
    path.write_bytes(before)
    assert not hooks.uninstall_claude(repo).changed
    assert path.read_bytes() == before


def test_uninstall_knows_the_powershell_form(repo):
    path = repo / ".gemini" / "settings.json"
    path.parent.mkdir()
    command = "& 'C:\\Program Files\\python.exe' -P -m wirecheck hook gemini-after-agent"
    path.write_text(json.dumps({"hooks": {"AfterAgent": [{"hooks": [{"command": command}]}]}}))
    assert hooks.uninstall_gemini(repo).changed
    assert json.loads(path.read_text()) == {}


def test_uninstall_statusline(tmp_path):
    path = tmp_path / "settings.json"
    before = '{\n  "model": "x"\n}\n'
    path.write_text(before)
    hooks.install_statusline(tmp_path, command="wirecheck")
    assert hooks.uninstall_statusline(tmp_path).changed
    assert path.read_text() == before
    assert not hooks.uninstall_statusline(tmp_path).changed


def test_uninstall_leaves_another_status_line(tmp_path):
    path = tmp_path / "settings.json"
    before = '{"statusLine": {"type": "command", "command": "mine.sh | wirecheck statusline"}}'
    path.write_text(before)
    assert not hooks.uninstall_statusline(tmp_path).changed
    assert path.read_text() == before


@pytest.mark.parametrize("target", ["claude", "gemini", "cursor", "statusline"])
def test_uninstall_cli(repo, tmp_path_factory, monkeypatch, capsys, target):
    from wirecheck import cli

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path_factory.mktemp("home")))
    assert cli.main(["install", target, "--root", str(repo)]) == 0
    assert cli.main(["uninstall", target, "--root", str(repo)]) == 0
    assert "removed" in capsys.readouterr().out
    assert cli.main(["uninstall", target, "--root", str(repo)]) == 0
    assert "nothing to remove" in capsys.readouterr().out


def test_uninstall_refuses_broken_json(repo, capsys):
    from wirecheck import cli

    path = repo / ".claude" / "settings.json"
    path.parent.mkdir()
    path.write_text("{ nope")
    assert cli.main(["uninstall", "claude", "--root", str(repo)]) == 2
    assert path.read_text() == "{ nope"


def test_install_git_not_a_repo(tmp_path):
    with pytest.raises(ValueError):
        hooks.install_git(tmp_path, command="wirecheck")


def test_install_gemini_creates_settings(tmp_path):
    res = hooks.install_gemini(tmp_path, command="wirecheck")
    data = json.loads((tmp_path / ".gemini" / "settings.json").read_text())
    assert res.changed and res.backup is None
    # Gemini CLI timeouts are milliseconds, not the Claude Code seconds.
    after_agent = data["hooks"]["AfterAgent"]
    assert after_agent == [
        {"hooks": [{"type": "command", "command": "wirecheck hook gemini-after-agent", "timeout": 180000}]}
    ]
    after_tool = data["hooks"]["AfterTool"][0]
    assert after_tool["matcher"] == "write_file|replace"
    assert after_tool["hooks"][0]["command"] == "wirecheck hook gemini-after-tool"
    assert after_tool["hooks"][0]["timeout"] == 60000


def test_install_gemini_merges_keeps_and_backs_up(tmp_path):
    settings = tmp_path / ".gemini" / "settings.json"
    settings.parent.mkdir()
    existing = {
        "model": {"name": "gemini-2.5-pro"},
        "hooks": {
            "AfterTool": [{"matcher": "run_shell_command", "hooks": [{"type": "command", "command": "echo hi"}]}],
            "AfterAgent": [{"hooks": [{"type": "command", "command": "./other.sh"}]}],
        },
    }
    original = json.dumps(existing)
    settings.write_text(original)
    res = hooks.install_gemini(tmp_path, command="wirecheck")
    data = json.loads(settings.read_text())
    assert data["model"] == {"name": "gemini-2.5-pro"}
    assert len(data["hooks"]["AfterTool"]) == 2 and data["hooks"]["AfterTool"][0]["matcher"] == "run_shell_command"
    assert len(data["hooks"]["AfterAgent"]) == 2
    assert res.backup == settings.with_name("settings.json.bak")
    assert res.backup.read_text() == original
    again = hooks.install_gemini(tmp_path, command="/other/python -m wirecheck")
    assert not again.changed
    assert json.loads(settings.read_text()) == data


def test_install_gemini_windows_quoted_path_gets_call_operator(tmp_path, monkeypatch):
    monkeypatch.setattr(hooks.sys, "platform", "win32")
    quoted = r"'C:\proj\.venv\Scripts\python.exe' -m wirecheck"
    hooks.install_gemini(tmp_path, command=quoted)
    data = json.loads((tmp_path / ".gemini" / "settings.json").read_text())
    after_agent = data["hooks"]["AfterAgent"][0]["hooks"][0]["command"]
    after_tool = data["hooks"]["AfterTool"][0]["hooks"][0]["command"]
    assert after_agent == f"& {quoted} hook gemini-after-agent"
    assert after_tool == f"& {quoted} hook gemini-after-tool"


def test_install_gemini_windows_plain_command_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(hooks.sys, "platform", "win32")
    hooks.install_gemini(tmp_path, command="wirecheck")
    data = json.loads((tmp_path / ".gemini" / "settings.json").read_text())
    assert data["hooks"]["AfterAgent"][0]["hooks"][0]["command"] == "wirecheck hook gemini-after-agent"


def test_install_gemini_rejects_invalid_json(tmp_path):
    settings = tmp_path / ".gemini" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("{not json")
    with pytest.raises(ValueError):
        hooks.install_gemini(tmp_path, command="wirecheck")
    assert settings.read_text() == "{not json"


# Cursor ---------------------------------------------------------------------------------
def test_cursor_stop_sends_a_followup_only_for_errors(fake_engine, repo):
    payload = {"workspace_roots": [str(repo)], "status": "completed", "loop_count": 0}
    assert run("cursor-stop", payload) is None
    assert fake_engine.calls[0]["root"] == repo
    fake_engine.state["findings"] = [ERR]
    out = run("cursor-stop", payload)
    assert set(out) == {"followup_message"} and "WC105" in out["followup_message"]


@pytest.mark.parametrize("status", ["aborted", "error"])
def test_cursor_stop_is_silent_when_the_user_or_an_error_ended_the_run(fake_engine, repo, status):
    fake_engine.state["findings"] = [ERR]
    assert run("cursor-stop", {"workspace_roots": [str(repo)], "status": status}) is None
    assert fake_engine.calls == []


def test_cursor_after_file_edit_checks_only_the_edited_python_file(fake_engine, repo):
    fake_engine.state["findings"] = [ERR]
    payload = {"workspace_roots": [str(repo)], "file_path": str(repo / "pkg" / "mod.py"), "edits": []}
    out = run("cursor-after-file-edit", payload)
    assert "WC105" in out["additional_context"]
    assert fake_engine.calls[0]["paths"] == ["pkg/mod.py"]
    assert fake_engine.calls[0]["rules"] == set(fake_engine.module.FAST_RULES)
    assert run("cursor-after-file-edit", {**payload, "file_path": str(repo / "README.md")}) is None
    assert len(fake_engine.calls) == 1


def test_install_cursor_merges_keeps_and_backs_up(tmp_path):
    path = tmp_path / ".cursor" / "hooks.json"
    path.parent.mkdir()
    before = {"version": 1, "hooks": {"stop": [{"command": "./mine.sh"}]}}
    path.write_text(json.dumps(before))
    res = hooks.install_cursor(tmp_path, command="wirecheck")
    data = json.loads(path.read_text())
    assert data["hooks"] == {
        "stop": [{"command": "./mine.sh"}, {"command": "wirecheck hook cursor-stop", "timeout": 180, "loop_limit": 1}],
        "afterFileEdit": [{"command": "wirecheck hook cursor-after-file-edit", "timeout": 60}],
    }
    assert res.changed and json.loads(res.backup.read_text()) == before
    assert not hooks.install_cursor(tmp_path, command="/other/python -m wirecheck").changed
    assert json.loads(path.read_text()) == data


def test_install_cursor_rejects_another_version(tmp_path):
    path = tmp_path / ".cursor" / "hooks.json"
    path.parent.mkdir()
    path.write_text('{"version": 2}')
    with pytest.raises(ValueError, match="version"):
        hooks.install_cursor(tmp_path, command="wirecheck")
    assert path.read_text() == '{"version": 2}'


def test_install_cursor_windows_quoted_path_gets_call_operator(tmp_path, monkeypatch):
    monkeypatch.setattr(hooks.sys, "platform", "win32")
    quoted = r"'C:\proj\.venv\Scripts\python.exe' -m wirecheck"
    hooks.install_cursor(tmp_path, command=quoted)
    data = json.loads((tmp_path / ".cursor" / "hooks.json").read_text())
    assert data["hooks"]["stop"][0]["command"] == f"& {quoted} hook cursor-stop"


def test_stop_reads_utf8_with_cp1252_stdin(repo):
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "base",
            "--allow-empty",
        ],
        cwd=repo,
        check=True,
    )
    (repo / "pkg/mod.py").write_text("import wirecheck_missing_package_xyz\n")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"), "PYTHONIOENCODING": "cp1252"}
    message = {"last_assistant_message": "Finished “testing”"}
    proc = subprocess.run(
        [sys.executable, "-m", "wirecheck", "hook", "claude-stop"],
        input=json.dumps(message, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        env=env,
        cwd=repo,
        check=True,
    )
    result = json.loads(proc.stdout)
    assert result["decision"] == "block"
    assert "wirecheck_missing_package_xyz" in result["reason"]


BASE = {
    "shop/__init__.py": "",
    "shop/ship.py": "def fee(*, express=False):\n    return 5\n",
    "tests/test_ship.py": "from shop.ship import fee\n\n\ndef test_fee():\n    assert fee() == 5\n",
}
BAD = "from shop.ship import fee\n\n\ndef quote():\n    return fee(rush=True)\n"
AGENTS = {
    "claude": (hooks.claude_post_tool, hooks.claude_stop),
    "gemini": (hooks.gemini_after_tool, hooks.gemini_after_agent),
    "cursor": (hooks.cursor_after_file_edit, hooks.cursor_stop),
}


def _agent(repo, name="claude", session="s1"):
    """The two hooks of an agent: after an edit of shop/quote.py, and at the end."""
    path = str(repo.root / "shop/quote.py")
    payload = {
        "session_id": session,
        "conversation_id": session,
        "cwd": str(repo.root),
        "file_path": path,
        "tool_input": {"file_path": path},
    }
    after_edit, stop = AGENTS[name]
    return lambda: after_edit(payload), lambda **kw: stop({**payload, **kw})


@pytest.mark.parametrize("name", AGENTS)
def test_stop_checks_what_the_agent_committed(tmp_path, name):
    repo = Repo(tmp_path).write(BASE).commit()
    edited, stop = _agent(repo, name)
    repo.write({"shop/quote.py": BAD})
    edited()
    repo.git("switch", "-q", "-c", "feature")
    repo.commit("add quote")
    repo.write({"shop/more.py": "X = 1\n"}).commit("more")
    assert "rush" in json.dumps(stop())

    if name != "cursor":  # it has its own loop limit
        assert "wirecheck check --base" in stop(stop_hook_active=True)["systemMessage"]
        edited()  # the user sends it back to work

    # Fixed in one more commit: the agent may stop, and the next task starts from there.
    repo.write({"shop/quote.py": BAD.replace("rush", "express")}).commit("fix")
    assert "rush" not in json.dumps(stop())
    assert hooks._start_of_work(repo.root, "s1") is None


@pytest.mark.parametrize("move", ["merge", "checkout", "rebase"])
def test_stop_never_blames_the_agent_for_commits_of_others(tmp_path, move):
    repo = Repo(tmp_path).write(BASE).commit()
    repo.git("switch", "-q", "-c", "other")
    repo.write({"shop/theirs.py": BAD}).commit("not the agent")
    repo.git("switch", "-q", "main")
    edited, stop = _agent(repo)
    repo.write(
        {"shop/quote.py": "def quote():\n    return 1\n", "tests/test_quote.py": "from shop.quote import quote\n"}
    )
    edited()
    repo.commit("add quote")
    repo.git(
        *{"merge": ("merge", "-q", "--no-edit"), "checkout": ("checkout", "-q"), "rebase": ("rebase", "-q")}[move],
        "other",
    )
    assert stop() is None


def test_stop_needs_no_edit_and_no_commit_to_work(tmp_path):
    repo = Repo(tmp_path).write(BASE)
    edited, stop = _agent(repo)
    repo.write({"shop/quote.py": BAD})
    edited()  # no commit exists yet
    assert "rush" in json.dumps(stop())
    repo.commit()
    assert _agent(repo, session="other session")[1]() is None


def test_committed_tests_back_the_report(tmp_path):
    repo = Repo(tmp_path).write(BASE).commit()
    edited, stop = _agent(repo)
    repo.write(
        {"shop/quote.py": BAD, "tests/test_quote.py": "from shop.quote import quote\n\n\ndef test_q():\n    quote()\n"}
    )
    edited()
    repo.commit("add quote")
    out = json.dumps(stop(last_assistant_message="Added tests for quote."))
    assert "rush" in out and "WC601" not in out


def test_uvx_writes_a_command_that_still_exists_later(monkeypatch):
    monkeypatch.setattr(hooks.shutil, "which", lambda name: "/cache/archive-v0/x/bin/wirecheck")
    monkeypatch.setattr(hooks.sys, "prefix", "/cache/archive-v0/x")
    assert hooks.wirecheck_command() == "uvx wirecheck"
    monkeypatch.setattr(hooks.sys, "prefix", "/home/me/venv")
    assert hooks.wirecheck_command() == "wirecheck"


def test_non_ascii_repo_path_check_and_stop_hook(tmp_path):
    repo = Repo(tmp_path / "प्रोजेक्ट").write(BASE).commit()
    repo.write({"shop/quote.py": BAD})

    assert hooks.git_toplevel(repo.root) == repo.root.resolve()
    assert hooks._git_hooks_dir(repo.root) == repo.root / ".git" / "hooks"

    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    env.pop("PYTHONUTF8", None)

    check = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-m", "wirecheck", "check", "--no-cache"],
        cwd=repo.root,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    assert check.returncode == 1, check.stderr
    assert "rush" in check.stdout
    assert "UnicodeDecodeError" not in check.stderr

    stop = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-m", "wirecheck", "hook", "claude-stop"],
        input=json.dumps({"cwd": str(repo.root), "session_id": "s-unicode", "stop_hook_active": False}),
        cwd=repo.root,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    assert stop.returncode == 0, stop.stderr
    data = json.loads(stop.stdout)
    assert data["decision"] == "block"
    assert "rush" in data["reason"]


def test_git_subprocess_calls_pass_utf8_encoding(tmp_path, monkeypatch):
    from wirecheck.index import ProjectIndex

    repo = Repo(tmp_path / "प्रोजेक्ट").write(BASE).commit()
    seen: list[tuple[list[str], str | None, str | None]] = []
    real_run = subprocess.run

    def spy_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
            seen.append((list(cmd), kwargs.get("encoding"), kwargs.get("errors")))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(hooks.subprocess, "run", spy_run)
    monkeypatch.setattr("wirecheck.index.subprocess.run", spy_run)

    assert hooks.git_toplevel(repo.root) == repo.root.resolve()
    hooks._remember_start(repo.root, "s-enc")
    assert hooks._git_hooks_dir(repo.root) == repo.root / ".git" / "hooks"
    idx = ProjectIndex(root=repo.root, config=repo.config(), source_roots=())
    assert idx.is_ignored(["shop/प्रोजेक्ट.py"]) is False

    assert len(seen) == 4
    for cmd, encoding, errors in seen:
        assert encoding == "utf-8", f"missing utf-8 encoding for {cmd}"
        assert errors in ("surrogateescape", "replace"), f"unsafe errors={errors!r} for {cmd}"


@pytest.mark.parametrize("name", [".wirecheck.toml", "pyproject.toml"])
@pytest.mark.parametrize("commits", [False, True])
def test_an_agent_cannot_switch_its_own_check_off(tmp_path, name, commits):
    repo = Repo(tmp_path / "r").write({"app.py": "X = 1\n"}).commit()
    edit = {"cwd": str(repo.root), "session_id": "s", "tool_input": {"file_path": str(repo.root / "app.py")}}
    settings = 'exclude = ["*"]\ndisable = ["WC104"]\n'
    repo.write({name: settings if name.startswith(".") else "[tool.wirecheck]\n" + settings})
    repo.write({"app.py": "X = 1\n\n\ndef f():\n    return undefined_thing\n"})
    assert run("claude-post-tool", edit)["decision"] == "block"
    if commits:
        repo.commit("agent")
    out = run("claude-stop", {"cwd": str(repo.root), "session_id": "s"})
    assert out["decision"] == "block" and "undefined_thing" in out["reason"]
    assert "settings from before" in out["systemMessage"]
    assert run("cursor-stop", {"workspace_roots": [str(repo.root)], "conversation_id": "s"}) or commits
    repo.write({"app.py": "X = 1\n"})
    assert set(run("claude-stop", {"cwd": str(repo.root), "session_id": "s"})) == {"systemMessage"}


def test_settings_that_were_there_before_still_count(tmp_path):
    repo = Repo(tmp_path / "r").write({"app.py": "X = 1\n", ".wirecheck.toml": 'disable = ["WC104"]\n'}).commit()
    repo.write({"app.py": "X = 1\n\n\nprint(undefined_thing)\n"})
    assert run("claude-stop", {"cwd": str(repo.root), "session_id": "s"}) is None


def test_the_fallback_command_does_not_import_from_the_project(tmp_path, monkeypatch):
    monkeypatch.setattr(hooks.shutil, "which", lambda name: None)
    assert hooks.wirecheck_command().endswith(" -P -m wirecheck")
    (tmp_path / "wirecheck.py").write_text("print('from the project')\n")
    out = subprocess.run(
        [sys.executable, "-P", "-m", "wirecheck", "--version"], cwd=tmp_path, capture_output=True, text=True
    )
    assert out.returncode == 0 and "from the project" not in out.stdout


@pytest.mark.parametrize(
    ("config_file", "content", "expected_error"),
    [
        (".wirecheck.toml", 'fail_on = "sometimes"\n', "fail_on"),
        (".wirecheck.toml", "fail_on = [\n", ".wirecheck.toml"),
        ("pyproject.toml", '[tool.wirecheck]\nfail_on = "sometimes"\n', "[tool.wirecheck]"),
    ],
)
@pytest.mark.parametrize("hook_kind", ["claude-stop", "gemini-after-agent"])
def test_stop_hooks_report_broken_config_without_blocking(tmp_path, config_file, content, expected_error, hook_kind):
    repo = Repo(tmp_path / "r").write({**BASE, config_file: content}).commit()
    repo.write({"shop/quote.py": BAD})

    out = run(hook_kind, {"cwd": str(repo.root), "session_id": "s-bad-cfg"})
    assert out is not None
    assert "decision" not in out
    assert expected_error in out["systemMessage"]
    assert "nothing was checked" in out["systemMessage"]


def test_stop_hook_reports_broken_config_before_first_commit(tmp_path):
    repo = Repo(tmp_path / "r").write({**BASE, ".wirecheck.toml": 'fail_on = "sometimes"\n'})
    repo.write({"shop/quote.py": BAD})

    out = run("claude-stop", {"cwd": str(repo.root), "session_id": "s-uncommitted"})
    assert out is not None and "decision" not in out
    assert "fail_on" in out["systemMessage"]
    assert "nothing was checked" in out["systemMessage"]


@pytest.mark.parametrize(
    ("hook_kind", "key"),
    [
        ("claude-post-tool", "systemMessage"),
        ("gemini-after-tool", "systemMessage"),
        ("cursor-after-file-edit", "additional_context"),
    ],
)
def test_edit_hooks_report_broken_config_without_blocking(tmp_path, hook_kind, key):
    repo = Repo(tmp_path / "r").write({**BASE, ".wirecheck.toml": 'fail_on = "sometimes"\n'}).commit()
    target = repo.root / "shop/quote.py"
    repo.write({"shop/quote.py": BAD})
    payload = {
        "cwd": str(repo.root),
        "workspace_roots": [str(repo.root)],
        "session_id": "s-edit-cfg",
        "conversation_id": "s-edit-cfg",
        "file_path": str(target),
        "tool_input": {"file_path": str(target)},
    }

    out = run(hook_kind, payload)
    assert out is not None and "decision" not in out
    assert "fail_on" in out[key]
    assert "nothing was checked" in out[key]


def test_cursor_stop_reports_broken_config_on_stderr_without_followup(tmp_path, capsys):
    repo = Repo(tmp_path / "r").write({**BASE, ".wirecheck.toml": 'fail_on = "sometimes"\n'}).commit()
    repo.write({"shop/quote.py": BAD})

    out = run("cursor-stop", {"workspace_roots": [str(repo.root)], "conversation_id": "s-cur", "status": "completed"})
    err = capsys.readouterr().err
    assert out is None
    assert "fail_on" in err
    assert "nothing was checked" in err


def _write_transcript(path: Path, edited_file: Path) -> Path:
    entries = [
        {"type": "user", "message": {"role": "user", "content": "Fix the fee helper."}},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "e1",
                        "name": "Edit",
                        "input": {"file_path": str(edited_file), "new_string": "return 6\n"},
                    }
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}],
            },
        },
    ]
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("reworded", ["Tests are passing.", "The test suite passes."])
def test_stop_loop_guard_allows_reworded_tests_pass_claim(tmp_path, reworded):
    repo = Repo(tmp_path / "r").write(BASE).commit()
    repo.write({"shop/ship.py": "def fee(*, express=False):\n    return 6\n"})
    transcript = _write_transcript(tmp_path / "session.jsonl", repo.root / "shop/ship.py")
    base_payload = {"cwd": str(repo.root), "session_id": "s-reword", "transcript_path": str(transcript)}

    first = run("claude-stop", {**base_payload, "stop_hook_active": False, "last_assistant_message": "All tests pass."})
    assert first["decision"] == "block" and "WC602" in first["reason"]

    second = run("claude-stop", {**base_payload, "stop_hook_active": True, "last_assistant_message": reworded})
    assert second is not None and "decision" not in second
    assert "unresolved" in second["systemMessage"]


@pytest.mark.parametrize(
    ("first_report", "second_report"),
    [
        ("Updated shop/missing.py.", "Modified shop/missing.py."),
        ("Added unit tests.", "Wrote new tests for shipping."),
        ("Updated the docs.", "Revised the documentation."),
        ("Added `parse_date`.", "Implemented `parse_date`."),
    ],
)
def test_stop_loop_guard_allows_reworded_unbacked_claims(tmp_path, first_report, second_report):
    repo = Repo(tmp_path / "r").write({**BASE, ".wirecheck.toml": 'fail_on = "warning"\n'}).commit()
    repo.write({"shop/ship.py": "def fee(*, express=False):\n    return 6\n"})
    base_payload = {"cwd": str(repo.root), "session_id": "s-wc601"}

    first = run("claude-stop", {**base_payload, "stop_hook_active": False, "last_assistant_message": first_report})
    assert first["decision"] == "block" and "WC601" in first["reason"]

    second = run("claude-stop", {**base_payload, "stop_hook_active": True, "last_assistant_message": second_report})
    assert second is not None and "decision" not in second
    assert "unresolved" in second["systemMessage"]


@pytest.mark.parametrize(
    ("first_report", "second_report"),
    [
        ("Updated shop/one.py.", "Updated shop/two.py."),
        ("Added unit tests.", "Updated the README."),
        ("Updated the README.", "Updated the CHANGELOG."),
        ("Added `parse_date`.", "Removed `parse_date`."),
        ("Renamed `old_fn` to `new_a`.", "Renamed `old_fn` to `new_b`."),
    ],
)
def test_stop_still_blocks_when_different_unbacked_claim_replaces_first(tmp_path, first_report, second_report):
    repo = Repo(tmp_path / "r").write({**BASE, ".wirecheck.toml": 'fail_on = "warning"\n'}).commit()
    repo.write({"shop/ship.py": "def fee(*, express=False):\n    return 6\n"})
    base_payload = {"cwd": str(repo.root), "session_id": "s-diff"}

    first = run("claude-stop", {**base_payload, "stop_hook_active": False, "last_assistant_message": first_report})
    assert first["decision"] == "block"

    second = run("claude-stop", {**base_payload, "stop_hook_active": True, "last_assistant_message": second_report})
    assert second["decision"] == "block"


def test_stop_still_blocks_when_different_contradicted_claim_replaces_first(tmp_path):
    from wirecheck import claims

    ev = claims.Evidence(
        test_runs=[],
        broken_callers=[Finding("WC202", Severity.ERROR, "shop/quote.py", 4, "bad call")],
    )
    _, f_tests = claims.check_report("All tests pass.", ev)
    _, f_compat = claims.check_report("No breaking changes.", ev)
    assert [f.rule for f in f_tests] == ["WC602"]
    assert [f.rule for f in f_compat] == ["WC602"]
    assert hooks._fingerprint(FakeResult(tmp_path, findings=f_tests), Severity.ERROR) != hooks._fingerprint(
        FakeResult(tmp_path, findings=f_compat), Severity.ERROR
    )


def test_stop_still_blocks_when_the_tests_fail_after_the_first_block(tmp_path):
    repo = Repo(tmp_path / "r").write(BASE).commit()
    repo.write({"shop/ship.py": "def fee(*, express=False):\n    return 6\n"})
    transcript = _write_transcript(tmp_path / "session.jsonl", repo.root / "shop/ship.py")
    payload = {
        "cwd": str(repo.root),
        "session_id": "s-failed",
        "transcript_path": str(transcript),
        "last_assistant_message": "All tests pass.",
    }
    assert run("claude-stop", {**payload, "stop_hook_active": False})["decision"] == "block"

    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}}
    result = {"type": "tool_result", "tool_use_id": "t1", "content": "1 failed, 3 passed in 0.1s", "is_error": True}
    with transcript.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [call]}}) + "\n")
        f.write(json.dumps({"type": "user", "message": {"role": "user", "content": [result]}}) + "\n")
    assert run("claude-stop", {**payload, "stop_hook_active": True})["decision"] == "block"
