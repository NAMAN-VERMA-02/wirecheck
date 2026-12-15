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


def test_post_tool_runs_fast_rules_on_edited_file(fake_engine, repo):
    fake_engine.state["findings"] = [ERR]
    payload = {
        "cwd": str(repo),
        "hook_event_name": "PostToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": str(repo / "pkg" / "mod.py")},
        "tool_response": {"filePath": str(repo / "pkg" / "mod.py")},
    }
    out = run("claude-post-tool", payload)
    assert out["decision"] == "block" and "WC105" in out["reason"]
    call = fake_engine.calls[0]
    assert call["paths"] == ["pkg/mod.py"]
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


# ---------------------------------------------------------------- installers
def test_install_claude_creates_settings(tmp_path):
    res = hooks.install_claude(tmp_path, command="wirecheck")
    data = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    assert res.changed and res.backup is None
    stop = data["hooks"]["Stop"]
    assert stop == [{"hooks": [{"type": "command", "command": "wirecheck hook claude-stop", "timeout": 180}]}]
    post = data["hooks"]["PostToolUse"][0]
    assert post["matcher"] == "Edit|Write|MultiEdit"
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


def test_install_claude_rejects_invalid_json(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("{not json")
    with pytest.raises(ValueError):
        hooks.install_claude(tmp_path, command="wirecheck")
    assert settings.read_text() == "{not json"


def test_install_git(repo):
    res = hooks.install_git(repo, command="wirecheck")
    hook = repo / ".git" / "hooks" / "pre-commit"
    text = hook.read_text()
    assert res.changed and "wirecheck check --staged" in text and text.startswith("#!/bin/sh")
    if os.name != "nt":  # no exec bit on Windows; Git for Windows runs the hook through sh
        assert hook.stat().st_mode & 0o111
    assert not hooks.install_git(repo, command="wirecheck").changed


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


def test_install_git_not_a_repo(tmp_path):
    with pytest.raises(ValueError):
        hooks.install_git(tmp_path, command="wirecheck")
