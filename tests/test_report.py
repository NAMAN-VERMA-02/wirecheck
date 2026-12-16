import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from wirecheck import report
from wirecheck.model import Finding, Severity


@dataclass
class FakeResult:
    root: Path
    base: str | None = "HEAD"
    findings: list = field(default_factory=list)
    files_checked: list = field(default_factory=list)
    duration_s: float = 0.123
    stats: dict = field(default_factory=dict)

    def counts(self):
        out = {"error": 0, "warning": 0, "info": 0}
        for f in self.findings:
            out[f.severity.value] += 1
        return out


def make(tmp_path, findings=None):
    findings = (
        findings
        if findings is not None
        else [
            Finding(
                "WC105",
                Severity.ERROR,
                "app/users.py",
                12,
                "`UserRepo` has no member `find_by_email`",
                hint="use `get_by_email(email)` defined at app/repo.py:40",
                symbol="UserRepo.find_by_email",
            ),
            Finding("WC402", Severity.WARNING, "app/users.py", 3, "give-up marker `TODO`", hint="finish it"),
            Finding("WC305", Severity.INFO, "app/core.py", 7, "method `helper` is used nowhere"),
        ]
    )
    return FakeResult(root=tmp_path, findings=findings, files_checked=["app/users.py", "app/core.py"])


def test_text_groups_by_file_with_fix_and_summary(tmp_path):
    out = report.render(make(tmp_path), "text")
    lines = out.splitlines()
    assert lines[0] == "app/core.py"
    assert "app/users.py:3  WC402" in out
    i = next(n for n, line in enumerate(lines) if "app/users.py:12  WC105" in line)
    assert lines[i + 1].strip().startswith("fix: use `get_by_email(email)`")
    assert lines[-1] == "wirecheck: 1 error, 1 warning, 1 info (2 files checked in 0.12s)"
    assert "\033[" not in out


def test_text_color_and_clean(tmp_path):
    assert "\033[31m" in report.render(make(tmp_path), "text", color=True)
    clean = report.render(make(tmp_path, []), "text")
    assert clean.strip() == "wirecheck: no findings (2 files checked in 0.12s)"


def test_json_schema(tmp_path):
    data = json.loads(report.render(make(tmp_path), "json"))
    assert data["version"] == 1
    assert data["root"] == str(tmp_path)
    assert data["base"] == "HEAD"
    assert data["counts"] == {"error": 1, "warning": 1, "info": 1}
    assert [f["rule"] for f in data["findings"]] == ["WC305", "WC402", "WC105"]
    assert data["findings"][2]["severity"] == "error"
    assert set(data["findings"][0]) >= {"rule", "severity", "path", "line", "message", "hint", "symbol"}


def test_sarif_is_valid_shape(tmp_path, monkeypatch):
    from wirecheck import config

    monkeypatch.setattr(
        config, "RULE_DOCS", {"WC105": "Flags a member that does not exist. Example: x."}, raising=False
    )
    data = json.loads(report.render(make(tmp_path), "sarif"))
    assert data["version"] == "2.1.0"
    assert data["$schema"].endswith("sarif-schema-2.1.0.json")
    run = data["runs"][0]
    driver = run["tool"]["driver"]
    assert driver["name"] == "wirecheck" and driver["version"] and driver["informationUri"].startswith("https://")
    rules = {r["id"]: r for r in driver["rules"]}
    assert {"WC105", "WC402", "WC305"} <= set(rules)
    assert rules["WC105"]["help"]["text"].startswith("Flags a member")
    assert rules["WC105"]["shortDescription"]["text"] == "Flags a member that does not exist."
    for r in rules.values():
        assert r["shortDescription"]["text"] and r["help"]["text"]
    levels = {res["ruleId"]: res["level"] for res in run["results"]}
    assert levels == {"WC105": "error", "WC402": "warning", "WC305": "note"}
    for res in run["results"]:
        assert driver["rules"][res["ruleIndex"]]["id"] == res["ruleId"]
        loc = res["locations"][0]["physicalLocation"]
        assert loc["artifactLocation"]["uri"].startswith("app/")
        assert loc["region"]["startLine"] >= 1
        assert res["message"]["text"]
    assert run["originalUriBaseIds"]["%SRCROOT%"]["uri"].startswith("file://")


def test_sarif_line_zero_becomes_one(tmp_path):
    res = make(tmp_path, [Finding("WC302", Severity.ERROR, "a.py", 0, "unwired")])
    data = report.to_sarif_obj(res)
    assert data["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["region"]["startLine"] == 1


def test_gitlab_code_quality_report(tmp_path):
    data = json.loads(report.render(make(tmp_path), "gitlab"))
    assert len(data) == 3
    by_rule = {entry["check_name"]: entry for entry in data}
    assert {rule: entry["severity"] for rule, entry in by_rule.items()} == {
        "WC105": "major",
        "WC402": "minor",
        "WC305": "info",
    }
    error = by_rule["WC105"]
    assert error["description"] == "`UserRepo` has no member `find_by_email`"
    assert error["location"] == {"path": "app/users.py", "lines": {"begin": 12}}
    assert len({entry["fingerprint"] for entry in data}) == 3
    assert all(len(entry["fingerprint"]) == 64 for entry in data)


def test_gitlab_fingerprint_uses_rule_path_and_message_but_not_line(tmp_path):
    def entry(rule, path, line, message):
        result = make(tmp_path, [Finding(rule, Severity.ERROR, path, line, message)])
        return json.loads(report.render_gitlab(result))[0]

    original = entry("WC105", "app/file.py", 7, "missing décor")
    moved = entry("WC105", r"app\file.py", 16, "missing décor")
    assert moved["location"] == {"path": "app/file.py", "lines": {"begin": 16}}
    assert original["fingerprint"] == moved["fingerprint"]
    assert original["fingerprint"] != entry("WC101", "app/file.py", 7, "missing décor")["fingerprint"]
    assert original["fingerprint"] != entry("WC105", "app/other.py", 7, "missing décor")["fingerprint"]
    assert original["fingerprint"] != entry("WC105", "app/file.py", 7, "different message")["fingerprint"]


def test_gitlab_empty_report(tmp_path):
    assert json.loads(report.render(make(tmp_path, []), "gitlab")) == []


def test_github_annotations_escape(tmp_path):
    f = Finding("WC201", Severity.ERROR, "a,b:c.py", 5, "100% wrong\nsecond line", hint="call f(a, b)")
    out = report.render(make(tmp_path, [f, Finding("WC305", Severity.INFO, "x.py", 1, "m")]), "github")
    first = out.splitlines()[0]
    assert first.startswith("::error file=a%2Cb%3Ac.py,line=5,title=WC201")
    assert first.endswith("::100%25 wrong%0Asecond line%0AFix: call f(a, b)")
    assert out.splitlines()[1].startswith("::notice file=x.py,line=1,")
    assert report.gh_escape_property("a\r\nb") == "a%0D%0Ab"


def test_markdown_comment(tmp_path):
    f = Finding("WC201", Severity.ERROR, "a.py", 5, "bad | call", hint="use g()")
    out = report.render(make(tmp_path, [f]), "markdown")
    assert out.startswith("## wirecheck")
    assert "**1 error**" in out
    assert "| error | `a.py:5` |" in out
    assert "bad \\| call" in out
    assert "<details><summary>How to fix (1)</summary>" in out and "</details>" in out
    assert "No findings" in report.render(make(tmp_path, []), "markdown")


def test_unknown_format(tmp_path):
    with pytest.raises(ValueError):
        report.render(make(tmp_path), "xml")


def test_claude_stop_payload(tmp_path):
    res = make(tmp_path)
    payload = report.claude_stop_payload(res, Severity.ERROR)
    assert set(payload) == {"decision", "reason"}
    assert payload["decision"] == "block"
    reason = payload["reason"]
    assert "app/users.py:12" in reason and "WC105" in reason
    assert "Ground truth / fix: use `get_by_email(email)`" in reason
    assert "WC402" not in reason  # below fail_on
    assert "2 lower-severity findings not listed" in reason
    assert report.claude_stop_payload(res, Severity.WARNING)["reason"].count("Ground truth") == 2
    assert report.claude_stop_payload(make(tmp_path, []), Severity.ERROR) is None
    assert report.claude_stop_payload(res, "never") is None


def test_claude_post_tool_payload(tmp_path):
    res = make(tmp_path)
    payload = report.claude_post_tool_payload(res)
    assert payload["decision"] == "block"
    assert "WC105" in payload["reason"]
    hso = payload["hookSpecificOutput"]
    assert hso["hookEventName"] == "PostToolUse"
    assert "WC402" in hso["additionalContext"]
    warn_only = make(tmp_path, [Finding("WC402", Severity.WARNING, "a.py", 1, "TODO")])
    p2 = report.claude_post_tool_payload(warn_only)
    assert "decision" not in p2 and p2["hookSpecificOutput"]["additionalContext"]
    assert report.claude_post_tool_payload(make(tmp_path, [])) is None


def test_works_with_counts_missing(tmp_path):
    class Bare:
        root = tmp_path
        base = None
        findings = [Finding("WC101", "error", "a.py", 1, "x")]
        files_checked = ["a.py"]
        duration_s = 0.0

    assert report.counts_of(Bare()) == {"error": 1, "warning": 0, "info": 0}
    assert "1 error" in report.render(Bare(), "text")
