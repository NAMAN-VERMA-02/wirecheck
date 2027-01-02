import argparse
import json
import os
import subprocess
import sys
import types
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import pytest

import wirecheck
from wirecheck import cli
from wirecheck.model import Finding, Severity

SRC = Path(__file__).resolve().parents[1] / "src"


class R:
    def __init__(self, root, findings):
        self.root = root
        self.base = "HEAD"
        self.findings = findings
        self.files_checked = ["app/a.py"]
        self.duration_s = 0.05
        self.stats = {}

    def counts(self):
        out = {"error": 0, "warning": 0, "info": 0}
        for f in self.findings:
            out[f.severity.value] += 1
        return out


@pytest.fixture
def project(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("")
    (tmp_path / "app" / "a.py").write_text("def run(x):\n    return x\n")
    return tmp_path.resolve()


@pytest.fixture
def fake_engine(monkeypatch):
    try:
        from wirecheck import engine
    except ImportError:
        engine = types.ModuleType("wirecheck.engine")
        engine.FAST_RULES = {"WC101"}
        monkeypatch.setitem(sys.modules, "wirecheck.engine", engine)
    monkeypatch.setattr(wirecheck, "engine", engine, raising=False)
    ns = types.SimpleNamespace(findings=[], calls=[], raise_exc=None)

    def run_check(root, base=None, **kw):
        if ns.raise_exc:
            raise ns.raise_exc
        ns.calls.append({"root": root, "base": base, **kw})
        return R(root, list(ns.findings))

    monkeypatch.setattr(engine, "run_check", run_check, raising=False)
    return ns


ERR = Finding("WC201", Severity.ERROR, "app/a.py", 2, "`run` has no parameter `y`", hint="run(x)")
WARN = Finding("WC402", Severity.WARNING, "app/a.py", 1, "TODO left", hint="finish it")


def test_version_and_help(capsys):
    assert cli.main(["--version"]) == 0
    assert wirecheck.__version__ in capsys.readouterr().out
    assert cli.main([]) == 2  # no Claude Code logs: the help text
    assert cli.main(["trust"]) == 2
    assert "no Claude Code logs" in capsys.readouterr().err
    assert cli.main(["check", "--format", "xml"]) == 2


def _log(claude_home, day):
    call = {"type": "tool_use", "id": "t", "name": "Write", "input": {"file_path": "/repo/app.py"}}
    answer = {"type": "tool_result", "tool_use_id": "t", "content": "ok"}
    entries = [
        {"type": "user", "message": {"content": "add it"}},
        {"type": "assistant", "timestamp": f"{day}T10:00:00Z", "message": {"content": [call]}},
        {"type": "user", "message": {"content": [answer]}},
        {
            "type": "assistant",
            "timestamp": f"{day}T10:01:00Z",
            "message": {"content": [{"type": "text", "text": "Done."}]},
        },
    ]
    log = claude_home / "projects" / "p" / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("\n".join(map(json.dumps, entries)))
    return log


def test_no_arguments_prints_the_trust_report(claude_home, capsys):
    _log(claude_home, "2999-01-01")
    assert cli.main([]) == 0
    out, err = capsys.readouterr()
    assert "stopped 1 time." in out and "nothing was run after the last edit" in out and "\033[" not in out
    assert "on this machine only" in err


def test_trust_says_how_many_logs_it_could_not_read(claude_home, capsys, monkeypatch):
    from wirecheck import trust

    def no_memory(*args):
        raise MemoryError

    _log(claude_home, "2999-01-01")
    monkeypatch.setattr(trust, "follow", no_memory)
    assert cli.main([]) == 0
    assert "Not counted: 1 log that could not be read." in capsys.readouterr().out


def test_trust_days(claude_home, capsys):
    _log(claude_home, "2020-01-01")
    assert cli.main(["trust"]) == 0 and "has not changed any code" in capsys.readouterr().out
    assert cli.main(["trust", "--days", "9999"]) == 0 and "stopped 1 time." in capsys.readouterr().out
    assert cli.main(["trust", "--days", "0"]) == 2


@pytest.mark.parametrize("color", [False, True])
def test_statusline_command(claude_home, color):
    env = {**os.environ, "PYTHONPATH": str(SRC), **({} if color else {"NO_COLOR": "1"})}
    log = _log(claude_home, "2999-01-01")
    text = "✗ 1 code file changed, nothing run since"
    want = f"\033[31m{text}\033[0m\n" if color else f"{text}\n"
    given = {json.dumps({"transcript_path": str(log)}).encode(): want, b"": "", b"\xff not json": "", b"[1]": ""}
    for stdin, expected in given.items():
        run = subprocess.run(
            [sys.executable, "-m", "wirecheck", "statusline"], input=stdin, capture_output=True, env=env
        )
        assert (run.returncode, run.stdout.decode("utf-8").replace("\r", ""), run.stderr) == (0, expected, b"")


def test_check_exit_codes(project, fake_engine, capsys):
    root = ["--root", str(project)]
    assert cli.main(["check", *root]) == 0
    assert "no findings" in capsys.readouterr().out
    fake_engine.findings = [WARN]
    assert cli.main(["check", *root]) == 0
    assert cli.main(["check", *root, "--fail-on", "warning"]) == 1
    fake_engine.findings = [ERR, WARN]
    assert cli.main(["check", *root]) == 1
    assert cli.main(["check", *root, "--fail-on", "never"]) == 0
    out = capsys.readouterr().out
    assert "app/a.py:2  WC201" in out and "\033[" not in out


def test_check_passes_options_to_engine(project, fake_engine):
    cli.main(["check", "--root", str(project), "--base", "main", "--no-cache", "app/a.py"])
    call = fake_engine.calls[-1]
    assert call["base"] == "main" and call["paths"] == ["app/a.py"] and call["use_cache"] is False
    assert call["root"] == project and call["staged"] is False
    cli.main(["check", "--root", str(project), "--staged"])
    assert fake_engine.calls[-1]["staged"] is True and fake_engine.calls[-1]["base"] is None
    cli.main(["check", "--root", str(project), "--files", "x.py", "y.py"])
    assert fake_engine.calls[-1]["files"] == ["x.py", "y.py"]
    assert cli.main(["check", "--root", str(project), "--staged", "--base", "main"]) == 2


def test_check_select_and_ignore_pick_rules(project, fake_engine):
    root = ["--root", str(project)]
    assert cli.main(["check", *root, "--select", "WC101,WC102"]) == 0
    call = fake_engine.calls[-1]
    assert call["rules"] == {"WC101", "WC102"}
    assert not call["config"].rule_enabled("WC506")
    assert cli.main(["check", *root]) == 0
    assert fake_engine.calls[-1]["rules"] is None

    # Names, any case, and a rule that is off by default
    assert cli.main(["check", *root, "--select", "docstring-drift"]) == 0
    call = fake_engine.calls[-1]
    assert call["rules"] == {"WC506"} and call["config"].rule_enabled("WC506")

    # --ignore accepts ids and names and can be repeated
    assert cli.main(["check", *root, "--ignore", "wc304", "--ignore", "bare-except-drift"]) == 0
    call = fake_engine.calls[-1]
    assert call["rules"] is None
    assert not call["config"].rule_enabled("WC304") and not call["config"].rule_enabled("WC503")
    assert call["config"].rule_enabled("WC301")

    # --ignore wins over --select
    assert cli.main(["check", *root, "--select", "WC101,WC102", "--ignore", "WC102"]) == 0
    call = fake_engine.calls[-1]
    assert call["rules"] == {"WC101"} and not call["config"].rule_enabled("WC102")


def test_check_select_overrides_project_settings(project, fake_engine):
    (project / ".wirecheck.toml").write_text('disable = ["docstring-drift", "WC304"]\n', encoding="utf-8")
    assert cli.main(["check", "--root", str(project), "--select", "WC506"]) == 0
    cfg = fake_engine.calls[-1]["config"]
    assert cfg.rule_enabled("WC506") and not cfg.rule_enabled("WC304")


def test_check_unknown_rule_exits_2(project, fake_engine, capsys):
    root = ["--root", str(project)]
    before = len(fake_engine.calls)
    assert cli.main(["check", *root, "--select", "WC101,WC999"]) == 2
    assert "unknown rule 'WC999'" in capsys.readouterr().err
    assert cli.main(["check", *root, "--ignore", "no-such-rule"]) == 2
    assert "unknown rule 'no-such-rule'" in capsys.readouterr().err
    assert cli.main(["check", *root, "--select", "WC101,"]) == 2
    assert "--select" in capsys.readouterr().err
    assert len(fake_engine.calls) == before


def test_check_select_runs_off_by_default_rule_end_to_end(tmp_path, capsys):
    from helpers_repo import Repo

    header = 'import logging\n\nlogger = logging.getLogger(__name__)\n\n\ndef compute_{i}(value: int) -> int:\n    """Compute {i}."""\n    return value + {i}\n'
    files = {
        "pyproject.toml": '[project]\nname = "app"\n\n[tool.wirecheck]\nmin_support = 3\n',
        "app/__init__.py": "",
    }
    for i in range(5):
        files[f"app/mod{i}.py"] = header.format(i=i)
        files[f"tests/test_mod{i}.py"] = (
            f"from app.mod{i} import compute_{i}\n\ndef test_it():\n    assert compute_{i}(0) == {i}\n"
        )
    repo = Repo(tmp_path).write(files).commit()
    repo.write(
        {
            "app/newmod.py": "def undocumented(value):\n    return value\n",
            "app/mod0.py": "import app.newmod\n" + header.format(i=0),
        }
    )
    base = ["check", "--root", str(repo.root), "--format", "json", "--no-cache"]
    assert cli.main(base) == 0
    assert "WC506" not in capsys.readouterr().out
    assert cli.main([*base, "--fail-on", "info", "--select", "WC506"]) == 1
    assert "WC506" in capsys.readouterr().out
    assert cli.main([*base, "--fail-on", "info", "--select", "WC501", "--ignore", "WC501"]) == 0
    assert "WC501" not in capsys.readouterr().out


def test_check_formats_and_output(project, fake_engine, capsys, tmp_path):
    fake_engine.findings = [ERR]
    assert cli.main(["check", "--root", str(project), "--format", "json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["error"] == 1
    out_file = tmp_path / "out" / "r.sarif"
    assert cli.main(["check", "--root", str(project), "--format", "sarif", "--output", str(out_file)]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "1 error" in captured.err
    assert json.loads(out_file.read_text())["version"] == "2.1.0"
    cli.main(["check", "--root", str(project), "--format", "github"])
    assert capsys.readouterr().out.startswith("::error file=app/a.py,line=2,")
    cli.main(["check", "--root", str(project), "--color"])
    assert "\033[31m" in capsys.readouterr().out


def test_check_several_outputs_from_one_run(project, fake_engine, capsys, tmp_path):
    fake_engine.findings = [ERR]
    sarif = tmp_path / "out" / "r.sarif"
    summary = tmp_path / "summary.md"
    code = cli.main(
        [
            "check",
            "--root",
            str(project),
            "--output",
            f"sarif={sarif}",
            "--output",
            "github=-",
            "--output",
            "text=-",
            "--output",
            f"markdown={summary}",
        ]
    )
    assert code == 1
    assert len(fake_engine.calls) == 1  # one check feeds every output
    captured = capsys.readouterr()
    assert captured.err == ""
    annotations, _, log = captured.out.partition("\napp/a.py\n")
    assert annotations.startswith("::error file=app/a.py,line=2,")
    assert "WC201" in log
    assert json.loads(sarif.read_text())["version"] == "2.1.0"
    assert "WC201" in summary.read_text()


def test_check_plain_output_keeps_format_and_equals_in_path(project, fake_engine, capsys, tmp_path):
    fake_engine.findings = [ERR]
    plain = tmp_path / "report=final.json"
    typed = tmp_path / "r.md"
    code = cli.main(
        ["check", "--root", str(project), "--format", "json", "--output", str(plain), "-o", f"markdown={typed}"]
    )
    assert code == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "1 error" in captured.err
    assert json.loads(plain.read_text())["counts"]["error"] == 1
    assert "WC201" in typed.read_text()


def test_check_output_rejects_duplicates_and_missing_file(project, fake_engine, capsys, tmp_path):
    out_file = tmp_path / "r.sarif"
    for outputs in ([f"sarif={out_file}", f"json={out_file}"], ["sarif="], [""]):
        args = ["check", "--root", str(project)]
        for output in outputs:
            args += ["--output", output]
        assert cli.main(args) == 2
        assert capsys.readouterr().err.startswith("wirecheck: --output:")
    assert fake_engine.calls == []  # rejected before the check runs


@pytest.mark.parametrize("output", ["app", "app/a.py/report.json"])
@pytest.mark.parametrize("debug", [False, True])
def test_check_output_path_errors(project, fake_engine, capsys, monkeypatch, output, debug):
    out_file = project / output
    if debug:
        monkeypatch.setenv("WIRECHECK_DEBUG", "1")
    else:
        monkeypatch.delenv("WIRECHECK_DEBUG", raising=False)
    assert cli.main(["check", "--root", str(project), "--output", str(out_file)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith(f"wirecheck: --output: cannot write {out_file}:")
    assert len(captured.err.splitlines()) == 1
    assert (project / "app").is_dir()
    assert (project / "app" / "a.py").read_text() == "def run(x):\n    return x\n"


def test_check_errors_exit_2(project, fake_engine, capsys):
    from wirecheck.gitdiff import GitError

    fake_engine.raise_exc = GitError("unknown base revision 'nope'")
    assert cli.main(["check", "--root", str(project), "--base", "nope"]) == 2
    assert "unknown base revision" in capsys.readouterr().err
    fake_engine.raise_exc = None
    (project / ".wirecheck.toml").write_text("this is = = not toml")
    assert cli.main(["check", "--root", str(project)]) == 2
    assert "configuration" in capsys.readouterr().err
    assert cli.main(["check", "--root", str(project / "missing")]) == 2


def test_explain_lists_rules_with_defaults(capsys):
    from wirecheck.config import ALL_RULES, DEFAULT_OFF

    assert cli.main(["explain"]) == 0
    listing = capsys.readouterr()
    assert listing.err == ""
    assert cli.main(["explain", "--list"]) == 0
    assert capsys.readouterr() == listing

    table = listing.out.splitlines()
    if "" in table:
        table = table[: table.index("")]
    header, *lines = table
    assert "Default severity" in header and "Enabled by default" in header
    rows = [line.split() for line in lines]
    assert [(rid, name) for rid, name, _, _ in rows] == sorted(ALL_RULES.items())
    assert {rid for rid, _, _, enabled in rows if enabled == "no"} == DEFAULT_OFF
    assert ["WC105", "unknown-member", "error", "yes"] in rows
    assert ["WC301", "orphan-symbol", "warning", "yes"] in rows
    assert ["WC506", "docstring-drift", "info", "no"] in rows


def test_explain(capsys, monkeypatch):
    from wirecheck import config

    monkeypatch.setattr(config, "ALL_RULES", {"WC105": "unknown-member"}, raising=False)
    monkeypatch.setattr(config, "RULE_DOCS", {"WC105": "A member that does not exist."}, raising=False)
    assert cli.main(["explain", "WC105"]) == 0
    out = capsys.readouterr().out
    assert cli.main(["explain", "wc105"]) == 0
    assert capsys.readouterr().out == out
    assert out.startswith("WC105 unknown-member") and "does not exist" in out
    assert cli.main(["explain", "unknown-member"]) == 0
    assert cli.main(["explain", "WC999"]) == 2


def test_explain_several_rules(capsys):
    assert cli.main(["explain", "WC101"]) == 0
    first = capsys.readouterr().out
    assert cli.main(["explain", "WC102"]) == 0
    second = capsys.readouterr().out
    assert cli.main(["explain", "WC101", "unknown-package"]) == 0
    out = capsys.readouterr().out
    # The TypeScript note, when there is one, is printed once after the last rule.
    note = cli._typescript_skip_note()
    tail = f"\n{note}\n" if note else ""
    assert out == first.removesuffix(tail) + "\n" + second


def test_explain_unknown_rule_among_several_prints_only_the_error(capsys):
    assert cli.main(["explain", "WC101", "WC999"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "WC999" in captured.err


def test_explain_links_the_page_of_each_rule_that_has_one(capsys):
    from wirecheck.config import ALL_RULES

    pages = Path(__file__).resolve().parents[1] / "docs" / "rules"
    for rid in ALL_RULES:
        assert cli.main(["explain", rid]) == 0
        linked = f"/docs/rules/{rid}.md" in capsys.readouterr().out
        assert linked == (pages / f"{rid}.md").is_file(), rid


def test_context_map_contracts(project, capsys):
    assert cli.main(["context", "run things", "--root", str(project), "--budget", "300"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("# wirecheck contract card: run things") and "def run(x)" in out
    assert cli.main(["map", "--root", str(project), "--focus", "app/a.py"]) == 0
    assert capsys.readouterr().out.startswith("app/a.py:")
    assert cli.main(["contracts", "--root", str(project), "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert "conventions" in data and "registration_hubs" in data and "co_change" in data
    assert cli.main(["contracts", "--root", str(project)]) == 0
    assert "Registration hubs:" in capsys.readouterr().out
    assert cli.main(["contracts", "--root", str(project), "--format", "markdown"]) == 0
    assert capsys.readouterr().out.startswith("# Project conventions")


def test_map_focus_rejects_missing_and_outside_paths(project, capsys):
    assert cli.main(["map", "--root", str(project), "--focus", "app/stroe.py"]) == 2
    io = capsys.readouterr()
    assert io.out == ""
    assert "--focus: no such path: app/stroe.py" in io.err

    assert cli.main(["map", "--root", str(project), "--focus", "app/a.py", "app/missing.py"]) == 2
    io = capsys.readouterr()
    assert io.out == ""
    assert "--focus: no such path: app/missing.py" in io.err
    assert "app/a.py" not in io.err

    outside = project.parent / "outside.py"
    outside.write_text("x = 1\n")
    assert cli.main(["map", "--root", str(project), "--focus", str(outside)]) == 2
    io = capsys.readouterr()
    assert io.out == ""
    assert f"--focus: no such path: {outside}" in io.err


def test_context_changed_allows_new_file(project, capsys):
    assert cli.main(["context", "add store", "--root", str(project), "--changed", "app/new_file.py"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("# wirecheck contract card: add store")


def test_install_commands(project, capsys):
    assert cli.main(["install", "claude", "--root", str(project)]) == 0
    settings = json.loads((project / ".claude" / "settings.json").read_text())
    assert "Stop" in settings["hooks"] and "PostToolUse" in settings["hooks"]
    assert cli.main(["install", "gemini", "--root", str(project)]) == 0
    settings = json.loads((project / ".gemini" / "settings.json").read_text())
    assert "AfterAgent" in settings["hooks"] and "AfterTool" in settings["hooks"]
    assert cli.main(["install", "git", "--root", str(project)]) == 0
    hook = project / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nmine\n")
    assert cli.main(["install", "git", "--root", str(project)]) == 2
    assert "--force" in capsys.readouterr().err
    assert cli.main(["install", "git", "--root", str(project), "--force"]) == 0


@pytest.mark.parametrize("fmt", ["text", "github", "markdown", "json", "sarif", "gitlab", "junit"])
def test_a_report_never_fails_on_letters_the_console_lacks(project, fmt):
    (project / "app" / "a.py").write_text("def run(x):\n    café = 1\n    return नाम\n", encoding="utf-8")
    cmd = [sys.executable, "-m", "wirecheck", "check", "--root", str(project), "--format", fmt, "--files", "app/a.py"]

    def run(encoding):
        env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONIOENCODING": encoding}
        proc = subprocess.run(cmd, capture_output=True, env=env, cwd=project)
        assert (proc.returncode, proc.stderr) == (1, b""), proc.stderr
        return proc.stdout

    out, utf8 = run("cp1252"), run("utf-8")
    run("cp1252:surrogateescape")  # what Python uses for a pipe on Windows when nothing is set
    if fmt in ("json", "sarif", "gitlab"):
        assert out.isascii() and "नाम" in str(json.loads(out))
    elif fmt == "junit":
        assert out.isascii() and "नाम" in "".join(ElementTree.fromstring(out).itertext())
    else:
        assert rb"\u0928\u093e\u092e" in out and "नाम" in utf8.decode("utf-8")


def test_an_error_handler_chosen_by_the_user_stays(project):
    (project / "app" / "a.py").write_text("def run(x):\n    return नाम\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONIOENCODING": "cp1252:replace"}
    cmd = [sys.executable, "-m", "wirecheck", "check", "--root", str(project), "--files", "app/a.py"]
    proc = subprocess.run(cmd, capture_output=True, env=env, cwd=project)
    assert proc.returncode == 1 and b"`???` is used but never defined" in proc.stdout


def test_module_entry_point(project):
    env = {"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin"}
    proc = subprocess.run(
        [sys.executable, "-m", "wirecheck", "--version"], capture_output=True, text=True, env=env, cwd=project
    )
    assert proc.returncode == 0 and proc.stdout.startswith("wirecheck ")
    proc = subprocess.run(
        [sys.executable, "-m", "wirecheck", "hook", "claude-post-tool"],
        input=json.dumps({"cwd": str(project), "tool_input": {"file_path": str(project / "notes.txt")}}),
        capture_output=True,
        text=True,
        env=env,
        cwd=project,
    )
    assert proc.returncode == 0 and proc.stdout == ""


def test_action_yml_is_well_formed():
    yaml = pytest.importorskip("yaml")
    action = yaml.safe_load((Path(__file__).resolve().parents[1] / "action.yml").read_text())
    assert action["runs"]["using"] == "composite"
    assert {"base", "fail-on", "annotations", "python-version", "upload-sarif"} <= set(action["inputs"])
    assert action["inputs"]["upload-sarif"]["default"] == "true"
    uses = [s.get("uses", "") for s in action["runs"]["steps"]]
    assert any(u.startswith("actions/setup-python@v") for u in uses)
    assert any(u.startswith("github/codeql-action/upload-sarif@v") for u in uses)
    script = next(s["run"] for s in action["runs"]["steps"] if s.get("id") == "check")
    assert script.count("wirecheck check") == 1  # one run feeds SARIF, annotations, log and summary
    assert '--output "sarif=$SARIF"' in script
    assert '--output "github=-"' in script
    assert '--output "$WC_FORMAT=-"' in script
    assert '--output "markdown=$SUMMARY"' in script


def test_budget_must_be_positive(project, capsys):
    assert cli.positive_int("3") == 3
    for bad in ("0", "-5", "x"):
        with pytest.raises(argparse.ArgumentTypeError):
            cli.positive_int(bad)
    assert cli.main(["map", "--root", str(project), "--budget", "0"]) == 2
    assert cli.main(["context", "fix it", "--root", str(project), "--budget", "-1"]) == 2
    assert "at least 1" in capsys.readouterr().err


def test_demo_shows_a_real_failure_then_rechecks_without_touching_cwd(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for name in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_WORK_TREE"):
        monkeypatch.delenv(name, raising=False)
    assert cli.main(["demo"]) == 0
    before, after = capsys.readouterr().out.split("2. Use express=True")
    assert "WC201" in before and "WC601" in before and "shipping.py:1" in before
    assert "Report claims: 2 backed" in after and "no findings" in after
    assert list(tmp_path.iterdir()) == []


def test_missing_transcript_and_conflicting_inputs_exit_2(project, capsys):
    args = ["check", "--root", str(project)]
    assert cli.main([*args, "--transcript", str(project / "missing.log")]) == 2
    assert "no such file" in capsys.readouterr().err
    assert cli.main([*args, "--staged", "--files", "app/a.py"]) == 2


def test_claim_verdicts_are_visible_and_do_not_change_exit_status(project, capsys):
    (project / "app" / "__main__.py").write_text("from app.a import run\nrun(1)\n")
    summary = project / "summary.md"
    summary.write_text("Added `run` in checkout.\nAll tests pass.\nAdded tests.\n")
    args = ["check", "--root", str(project), "--report", str(summary)]
    assert cli.main([*args, "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [v["status"] for v in data["claims"]] == ["backed", "unknown", "unbacked"]
    assert data["claims"][1]["claim"]["line"] == 2
    assert "no transcript" in data["claims"][1]["evidence"]
    assert [f["rule"] for f in data["findings"]] == ["WC601"]
    assert cli.main([*args, "--format", "markdown", "--fail-on", "warning"]) == 1
    assert "| 2 | unknown |" in capsys.readouterr().out
    assert cli.main(args) == 0
    assert "Report claims: 1 backed, 1 unbacked, 1 unknown" in capsys.readouterr().out


def test_staged_cli_ignores_unstaged_relaxations(project, capsys):
    subprocess.run(["git", "-C", str(project), "add", "app"], check=True)
    (project / "app" / "a.py").write_text("def broken(:\n")
    subprocess.run(["git", "-C", str(project), "add", "app"], check=True)
    (project / ".wirecheck.toml").write_text('disable = ["WC100"]\n')
    assert cli.main(["check", "--staged", "--root", str(project)]) == 1
    assert "WC100" in capsys.readouterr().out


def test_check_quiet_prints_nothing_without_findings(project, fake_engine, capsys):
    args = ["check", "--root", str(project)]
    for option in ("--quiet", "-q"):
        assert cli.main([*args, option]) == 0
        assert capsys.readouterr().out == ""


def test_check_quiet_still_prints_findings(project, fake_engine, capsys):
    fake_engine.findings = [ERR]
    assert cli.main(["check", "--root", str(project), "--quiet"]) == 1
    assert "WC201" in capsys.readouterr().out


def test_check_quiet_keeps_json_complete(project, fake_engine, capsys):
    assert cli.main(["check", "--root", str(project), "--quiet", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["findings"] == []


def test_check_paths_resolve_from_current_directory_first(project, fake_engine, monkeypatch):
    current_dir = project / "app"
    (current_dir / "pay.py").write_text("VALUE = 1\n")
    monkeypatch.chdir(current_dir)

    # Reproduce the reported issue: file exists in cwd, not repository root.
    assert cli.main(["check", "pay.py"]) == 0
    assert fake_engine.calls[-1]["paths"] == ["app/pay.py"]

    # When both paths exist, the current-directory path wins.
    (project / "pay.py").write_text("VALUE = 2\n")
    assert cli.main(["check", "pay.py"]) == 0
    assert fake_engine.calls[-1]["paths"] == ["app/pay.py"]

    # Explicit --root preserves the existing root-relative behaviour.
    assert cli.main(["check", "--root", str(project), "pay.py"]) == 0
    assert fake_engine.calls[-1]["paths"] == ["pay.py"]

    # If the current-directory path is absent, fall back to repository root.
    (current_dir / "pay.py").unlink()
    assert cli.main(["check", "pay.py"]) == 0
    assert fake_engine.calls[-1]["paths"] == ["pay.py"]


def test_check_paths_normalize_parent_directory_from_current_directory(project, monkeypatch, capsys):
    parent_file = project / "other.py"
    parent_file.write_text("def broken(:\n")

    current_dir = project / "app"
    monkeypatch.chdir(current_dir)

    # A file reached through .. must be checked.
    assert cli.main(["check", "../other.py"]) == 1
    output = capsys.readouterr().out
    assert "WC100" in output
    assert "other.py" in output

    # The parent directory itself must also be normalized and checked.
    assert cli.main(["check", ".."]) == 1
    output = capsys.readouterr().out
    assert "WC100" in output
    assert "other.py" in output


def test_check_path_validation(project, capsys, tmp_path_factory):
    (project / "old_dir").mkdir()
    (project / "old_dir" / "gone.py").write_text("VALUE = 1\n")
    subprocess.run(["git", "-C", str(project), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"],
        check=True,
    )
    (project / "old_dir" / "gone.py").unlink()
    (project / "old_dir").rmdir()

    assert cli.main(["check", "--root", str(project), "srcc/"]) == 2
    assert "srcc" in capsys.readouterr().err

    outside_dir = tmp_path_factory.mktemp("outside")
    outside = outside_dir / "other.py"
    outside.write_text("X = 1\n")
    assert cli.main(["check", "--root", str(project), str(outside)]) == 2
    assert "other.py" in capsys.readouterr().err

    repo_dir = outside_dir / "repo"
    repo_dir.mkdir()
    (repo_dir / "p.py").write_text("def broken(:\n")
    assert cli.main(["check", "--root", str(repo_dir), "../other.py"]) == 2
    assert "other.py" in capsys.readouterr().err
    assert cli.main(["check", "--root", str(repo_dir), "missing.py"]) == 2
    assert "missing.py" in capsys.readouterr().err
    for valid in ("p.py", "./p.py", ".", str(repo_dir / "p.py")):
        assert cli.main(["check", "--root", str(repo_dir), valid]) == 1
        assert "WC100" in capsys.readouterr().out

    assert cli.main(["check", "--root", str(project), "app/a.py"]) == 0
    captured = capsys.readouterr()
    assert "no findings" in captured.out and captured.err == ""

    assert cli.main(["check", "--root", str(project), "old_dir/gone.py"]) == 0
    captured = capsys.readouterr()
    assert "no findings" in captured.out and captured.err == ""

    assert cli.main(["check", "--root", str(project), "old_dir/"]) == 0
    captured = capsys.readouterr()
    assert "no findings" in captured.out and captured.err == ""


def test_settings_from_base(tmp_path, capsys):
    from helpers_repo import Repo

    repo = Repo(tmp_path / "r").write({"app.py": "X = 1\n"}).commit()
    base = repo.git("rev-parse", "HEAD").strip()
    repo.write({"app.py": "print(undefined_thing)\n", ".wirecheck.toml": 'exclude = ["*"]\n'}).commit("pull request")
    args = ["check", "--root", str(repo.root), "--base", base, "--no-cache"]
    assert cli.main(args) == 0  # by hand, the new settings count
    capsys.readouterr()
    assert cli.main([*args, "--settings-from-base"]) == 1
    out = capsys.readouterr()
    assert "undefined_thing" in out.out and "the ones from before are used" in out.err


def test_the_action_never_runs_code_of_the_checkout():
    text = (Path(__file__).parents[1] / "action.yml").read_text(encoding="utf-8")
    install = text.split("- name: Install wirecheck")[1].split("- name:")[0]
    assert "working-directory: ${{ runner.temp }}" in install
    assert "BASE_ARGS=(--settings-from-base)" in text


def test_files_rejects_paths_outside_project(tmp_path, capsys):
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("print(undefined_name)\n")
    for path in ("../outside.py", str(outside)):
        assert cli.main(["check", "--root", str(root), "--files", path]) == 2
        err = capsys.readouterr().err
        assert path in err and "outside the project" in err


def test_files_checks_normalized_project_path(tmp_path, capsys):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.py").write_text("print(undefined_name)\n")
    assert cli.main(["check", "--root", str(tmp_path), "--files", "sub/../a.py"]) == 1
    assert "WC104" in capsys.readouterr().out


@pytest.mark.parametrize("args", [[], ["--files", "link.py"]])
def test_a_link_to_a_file_outside_the_project_is_checked(tmp_path, capsys, args):
    root = tmp_path / "project"
    root.mkdir()
    (tmp_path / "outside.py").write_text("print(undefined_name)\n")
    try:
        (root / "link.py").symlink_to(tmp_path / "outside.py")
    except OSError:
        pytest.skip("links need a privilege on Windows")
    assert cli.main(["check", "--root", str(root), *args]) == 1
    assert "link.py" in capsys.readouterr().out


def test_check_with_fail_on_never_in_config_reports_and_exits_zero(project, fake_engine, capsys):
    (project / ".wirecheck.toml").write_text('fail_on = "never"\n')
    fake_engine.findings = [ERR]
    assert cli.main(["check", "--root", str(project)]) == 0
    assert "WC201" in capsys.readouterr().out


@pytest.mark.parametrize("args", [["context", "run things"], ["map"], ["contracts", "--format", "json"]])
def test_config_warning_once_for_context_map_contracts(project, capsys, args):
    (project / ".wirecheck.toml").write_text('disabled = ["WC104"]\n')
    assert cli.main([*args, "--root", str(project)]) == 0
    out, err = capsys.readouterr()
    assert out
    assert err.count("unknown setting 'disabled'") == 1
    if args[0] == "contracts":
        assert "conventions" in json.loads(out)
