"""Reporters: turn a check result into text, JSON, SARIF, GitHub annotations, GitLab Code Quality, JUnit XML,
Markdown, or the JSON a Claude Code hook prints.

Every reporter only reads the result; none of them decides pass or fail. The result
object is duck-typed (``root``, ``base``, ``findings``, ``files_checked``,
``duration_s``, ``counts()``), so the reporters work with any ``CheckResult``.
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import __version__
from .claims import MESSAGE_PATH
from .model import Finding, Severity

FORMATS = ("text", "json", "sarif", "github", "markdown", "gitlab", "junit")
JSON_SCHEMA_VERSION = 1
TOOL_NAME = "wirecheck"
INFORMATION_URI = "https://github.com/Naman-verma-02/wirecheck"
RULE_DOCS_BASE_URI = "https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules"
RULE_DOC_PAGES = frozenset(
    {
        "WC100",
        "WC101",
        "WC102",
        "WC103",
        "WC104",
        "WC105",
        "WC201",
        "WC202",
        "WC203",
        "WC301",
        "WC302",
        "WC303",
        "WC304",
        "WC305",
        "WC306",
        "WC307",
        "WC401",
        "WC402",
        "WC403",
        "WC404",
        "WC501",
        "WC502",
        "WC503",
        "WC504",
        "WC505",
        "WC506",
        "WC507",
    }
)
SARIF_SCHEMA = "https://docs.oasis-open.org/sarif/sarif/v2.1.0/errata01/os/schemas/sarif-schema-2.1.0.json"

_SEVERITY_ORDER = (Severity.ERROR, Severity.WARNING, Severity.INFO)
_ANSI = {
    "error": "\033[31m",
    "warning": "\033[33m",
    "info": "\033[36m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "green": "\033[32m",
    "reset": "\033[0m",
}


# ------------------------------------------------------------------ helpers
def rule_names() -> dict[str, str]:
    from . import config

    return dict(getattr(config, "ALL_RULES", {}) or {})


def rule_docs() -> dict[str, str]:
    from . import config

    return dict(getattr(config, "RULE_DOCS", {}) or {})


def _severity(f: Finding) -> Severity:
    sev = f.severity
    return sev if isinstance(sev, Severity) else Severity(str(sev))


def _findings(result: Any) -> list[Finding]:
    return sorted(getattr(result, "findings", []) or [], key=lambda f: (f.path, f.line, f.rule))


def counts_of(result: Any) -> dict[str, int]:
    counter = getattr(result, "counts", None)
    if callable(counter):
        try:
            got = counter()
            return {s.value: int(got.get(s.value, 0)) for s in _SEVERITY_ORDER}
        except Exception:  # noqa: BLE001 - fall back to counting ourselves
            pass
    out = {s.value: 0 for s in _SEVERITY_ORDER}
    for f in getattr(result, "findings", []) or []:
        out[_severity(f).value] += 1
    return out


def _plural(n: int, word: str) -> str:
    if word == "info":
        return f"{n} info"
    return f"{n} {word}" + ("" if n == 1 else "s")


def summary_line(result: Any) -> str:
    c = counts_of(result)
    files = len(getattr(result, "files_checked", []) or [])
    dur = float(getattr(result, "duration_s", 0.0) or 0.0)
    where = f"{files} file{'s' if files != 1 else ''} checked in {dur:.2f}s"
    if not any(c.values()):
        if (
            not files
            and not getattr(result, "claim_verdicts", None)
            and not (getattr(result, "stats", None) or {}).get("deleted_files")
        ):
            return "wirecheck: no findings, because no Python file changed (to check your last commits: wirecheck check --base HEAD~5)"
        return f"wirecheck: no findings ({where})"
    parts = ", ".join(_plural(c[s.value], s.value) for s in _SEVERITY_ORDER)
    return f"wirecheck: {parts} ({where})"


def _rule_label(rule: str) -> str:
    name = rule_names().get(rule)
    return f"{rule} {name}" if name else rule


def _relpath(path: str, root: Any) -> str:
    """Findings carry repo-relative posix paths already; normalise defensively."""
    p = str(path).replace("\\", "/")
    if root and Path(p).is_absolute():
        try:
            return Path(p).resolve().relative_to(Path(root).resolve()).as_posix()
        except ValueError:
            return p
    return p


def _claim_summary(verdicts: list) -> str:
    counts = Counter(v.status for v in verdicts)
    if not counts:
        return "Report claims: no checkable statements found"
    statuses = ("backed", "unbacked", "contradicted", "unknown")
    return "Report claims: " + ", ".join(f"{counts[s]} {s}" for s in statuses if counts[s])


# --------------------------------------------------------------------- text
def render_text(result: Any, color: bool = False) -> str:
    def paint(text: str, style: str) -> str:
        return f"{_ANSI[style]}{text}{_ANSI['reset']}" if color else text

    lines: list[str] = []
    by_path: dict[str, list[Finding]] = {}
    for f in _findings(result):
        by_path.setdefault(_relpath(f.path, getattr(result, "root", None)), []).append(f)
    for path, items in by_path.items():
        lines.append(paint(path, "bold"))
        for f in items:
            sev = _severity(f).value
            loc = f"{path}:{f.line}"
            lines.append(f"  {loc}  {paint(f.rule, sev)}  {paint(sev, sev)}  {f.located_message}")
            if f.hint:
                hint_lines = f.hint.splitlines() or [""]
                lines.append(paint(f"      fix: {hint_lines[0]}", "dim"))
                lines.extend(paint(f"           {h}", "dim") for h in hint_lines[1:])
        lines.append("")
    verdicts = getattr(result, "claim_verdicts", None)
    if verdicts is not None:
        lines.append(paint(_claim_summary(verdicts), "bold"))
        # Failures already have a full finding above. Explain the other statuses too.
        visible = [v for v in verdicts if v.status in ("unknown", "backed")]
        for v in visible[:10]:
            label = paint(v.status, "green" if v.status == "backed" else "dim")
            lines.append(f"  line {v.claim.line}  {label}  {v.claim.text[:100]}")
            lines.append(f"      {v.evidence}")
        if len(visible) > 10:
            lines.append(f"  ... {len(visible) - 10} more. Use --format json for all verdicts.")
        lines.append("")
    summary = summary_line(result)
    c = counts_of(result)
    if c["error"]:
        summary = paint(summary, "error")
    elif c["warning"]:
        summary = paint(summary, "warning")
    elif not any(c.values()):
        summary = paint(summary, "green")
    lines.append(summary)
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------- json
def to_json_obj(result: Any) -> dict:
    root = getattr(result, "root", None)
    data = {
        "version": JSON_SCHEMA_VERSION,
        "tool": {"name": TOOL_NAME, "version": __version__},
        "root": str(root) if root is not None else None,
        "base": getattr(result, "base", None),
        "files_checked": list(getattr(result, "files_checked", []) or []),
        "duration_s": round(float(getattr(result, "duration_s", 0.0) or 0.0), 3),
        "counts": counts_of(result),
        "findings": [
            {**f.to_dict(), "severity": _severity(f).value, "path": _relpath(f.path, root)} for f in _findings(result)
        ],
    }
    verdicts = getattr(result, "claim_verdicts", None)
    if verdicts is not None:
        data["claims"] = [asdict(v) for v in verdicts]
    return data


def render_json(result: Any) -> str:
    return json.dumps(to_json_obj(result), indent=2) + "\n"


# -------------------------------------------------------------------- sarif
_SARIF_LEVEL = {"error": "error", "warning": "warning", "info": "note"}


def _first_sentence(text: str) -> str:
    text = " ".join(text.split())
    for end in (". ", ".\n"):
        i = text.find(end)
        if 0 < i < 200:
            return text[: i + 1]
    return text[:200]


def rule_help_uri(rule_id: str) -> str | None:
    if rule_id in RULE_DOC_PAGES:
        return f"{RULE_DOCS_BASE_URI}/{rule_id}.md"
    return None


def to_sarif_obj(result: Any) -> dict:
    names = rule_names()
    docs = rule_docs()
    findings = _findings(result)
    rule_ids = sorted(set(names) | {f.rule for f in findings})
    rules = []
    index_of: dict[str, int] = {}
    for i, rid in enumerate(rule_ids):
        index_of[rid] = i
        name = names.get(rid, rid)
        doc = docs.get(rid, "")
        rule: dict[str, Any] = {
            "id": rid,
            "name": name,
            "shortDescription": {"text": _first_sentence(doc) if doc else name.replace("-", " ")},
            "help": {"text": doc or f"{rid} {name}: run `wirecheck explain {rid}` for details."},
        }
        if help_uri := rule_help_uri(rid):
            rule["helpUri"] = help_uri
        if doc:
            rule["fullDescription"] = {"text": doc}
        rules.append(rule)
    root = getattr(result, "root", None)
    results = []
    for f in findings:
        text = f.located_message + (f"\nFix: {f.hint}" if f.hint else "")
        res: dict[str, Any] = {
            "ruleId": f.rule,
            "ruleIndex": index_of[f.rule],
            "level": _SARIF_LEVEL[_severity(f).value],
            "message": {"text": text},
            # GitHub rejects the whole upload when one result has no location, so MESSAGE_PATH stays here.
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": quote(_relpath(f.path, root)), "uriBaseId": "%SRCROOT%"},
                        "region": {"startLine": max(1, int(f.line or 1))},
                    }
                }
            ],
            "partialFingerprints": {"wirecheck/v1": f"{f.rule}:{_relpath(f.path, root)}:{f.symbol or f.message}"},
        }
        results.append(res)
    run: dict[str, Any] = {
        "tool": {
            "driver": {
                "name": TOOL_NAME,
                "version": __version__,
                "semanticVersion": __version__,
                "informationUri": INFORMATION_URI,
                "rules": rules,
            }
        },
        "results": results,
        "columnKind": "unicodeCodePoints",
    }
    if root is not None:
        run["originalUriBaseIds"] = {"%SRCROOT%": {"uri": Path(root).resolve().as_uri() + "/"}}
    return {"$schema": SARIF_SCHEMA, "version": "2.1.0", "runs": [run]}


def render_sarif(result: Any) -> str:
    return json.dumps(to_sarif_obj(result), indent=2) + "\n"


# ------------------------------------------------------------------- gitlab
_GITLAB_SEVERITY = {"error": "major", "warning": "minor", "info": "info"}


def render_gitlab(result: Any) -> str:
    """Render the findings as a GitLab Code Quality report."""
    root = getattr(result, "root", None)
    entries = []
    seen: Counter[tuple[str, str, str]] = Counter()
    for f in _findings(result):
        path = _relpath(f.path, root)
        key = (f.rule, path, f.message)
        # GitLab merges equal fingerprints, so number the repeats of one finding within a file.
        identity = json.dumps((*key, seen[key]) if seen[key] else key, separators=(",", ":"))
        seen[key] += 1
        entries.append(
            {
                "description": f.located_message,
                "check_name": f.rule,
                "fingerprint": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
                "severity": _GITLAB_SEVERITY[_severity(f).value],
                "location": {"path": path, "lines": {"begin": max(1, int(f.line or 1))}},
            }
        )
    return json.dumps(entries, indent=2) + "\n"


# -------------------------------------------------------------------- junit
# XML 1.0 has no way to write these characters, not even escaped.
_NOT_XML_RE = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def render_junit(result: Any) -> str:
    """Render the findings as JUnit XML for CI systems that show test results."""
    root = getattr(result, "root", None)
    findings = _findings(result)
    failures = sum(1 for f in findings if _severity(f) is Severity.ERROR)
    suites = ET.Element("testsuites")
    suite = ET.SubElement(
        suites,
        "testsuite",
        name=TOOL_NAME,
        tests=str(len(findings) or 1),
        failures=str(failures),
        errors="0",
        skipped="0",
    )
    if not findings:
        # Some CI systems reject an empty report, so keep one passing case.
        ET.SubElement(suite, "testcase", classname=TOOL_NAME, name="no findings")
    for f in findings:
        path = _relpath(f.path, root)
        line = max(1, int(f.line or 1))
        case = ET.SubElement(
            suite,
            "testcase",
            classname=path or TOOL_NAME,
            name=f"{f.rule} {path}:{line}",
            file=path,
            line=str(line),
        )
        detail = f.located_message + (f"\nFix: {f.hint}" if f.hint else "")
        if _severity(f) is Severity.ERROR:
            failure = ET.SubElement(case, "failure", message=f.located_message, type=f.rule)
            failure.text = detail
        else:
            # Warnings and info stay visible in the report without failing the build.
            out = ET.SubElement(case, "system-out")
            out.text = f"{_severity(f).value}: {detail}"
    ET.indent(suites, space="  ")
    text = _NOT_XML_RE.sub("\ufffd", ET.tostring(suites, encoding="unicode", xml_declaration=True))
    # Pure ASCII with character references, like the JSON formats: valid whatever encoding the output gets.
    return text.encode("ascii", "xmlcharrefreplace").decode("ascii") + "\n"


# ------------------------------------------------------------------- github
_GH_LEVEL = {"error": "error", "warning": "warning", "info": "notice"}


def gh_escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def gh_escape_property(text: str) -> str:
    return gh_escape_data(text).replace(":", "%3A").replace(",", "%2C")


def render_github(result: Any) -> str:
    root = getattr(result, "root", None)
    lines = []
    for f in _findings(result):
        title = f"title={gh_escape_property(_rule_label(f.rule))}"
        if f.path == MESSAGE_PATH:  # no file in the repository; without one, GitHub shows it on the run
            props = title
        else:
            props = f"file={gh_escape_property(_relpath(f.path, root))},line={max(1, int(f.line or 1))},{title}"
        msg = f.located_message + (f"\nFix: {f.hint}" if f.hint else "")
        lines.append(f"::{_GH_LEVEL[_severity(f).value]} {props}::{gh_escape_data(msg)}")
    lines.append(summary_line(result))
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------- markdown
def _md_cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def render_markdown(result: Any, max_rows: int = 50) -> str:
    c = counts_of(result)
    findings = _findings(result)
    root = getattr(result, "root", None)
    out = ["## wirecheck", ""]
    verdicts = getattr(result, "claim_verdicts", None)
    if verdicts is not None:
        out.extend([_claim_summary(verdicts), ""])
        if verdicts:
            out.extend(["| Line | Verdict | Claim | Evidence |", "| --- | --- | --- | --- |"])
            for v in verdicts[:max_rows]:
                out.append(f"| {v.claim.line} | {v.status} | {_md_cell(v.claim.text[:100])} | {_md_cell(v.evidence)} |")
            if len(verdicts) > max_rows:
                out.append("")
                out.append(f"... and {len(verdicts) - max_rows} more (see the full report).")
            out.append("")
    if not findings:
        out.append(f"No findings. {summary_line(result).removeprefix('wirecheck: ')}")
        return "\n".join(out) + "\n"
    out.append(
        f"**{_plural(c['error'], 'error')}**, {_plural(c['warning'], 'warning')}, {_plural(c['info'], 'info')}"
        f" in {len(getattr(result, 'files_checked', []) or [])} changed file(s)."
    )
    out.append("")
    out.append("| Severity | Location | Rule | Finding |")
    out.append("| --- | --- | --- | --- |")
    for f in findings[:max_rows]:
        out.append(
            f"| {_severity(f).value} | `{_md_cell(_relpath(f.path, root))}:{f.line}` | {_md_cell(_rule_label(f.rule))}"
            f" | {_md_cell(f.located_message)} |"
        )
    if len(findings) > max_rows:
        out.append("")
        out.append(f"... and {len(findings) - max_rows} more (see the full report).")
    hinted = [f for f in findings[:max_rows] if f.hint]
    if hinted:
        out.append("")
        out.append(f"<details><summary>How to fix ({len(hinted)})</summary>")
        out.append("")
        current = None
        for f in hinted:
            path = _relpath(f.path, root)
            if path != current:
                out.append(f"**`{path}`**")
                out.append("")
                current = path
            out.append(f"- {f.cell_label or f'line {f.line}'}, {f.rule}: {_md_cell(f.hint)}")
        out.append("")
        out.append("</details>")
    out.append("")
    out.append(f"<sub>{_md_cell(summary_line(result))}</sub>")
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------ dispatch
def render(result: Any, fmt: str = "text", *, color: bool = False) -> str:
    if fmt == "text":
        return render_text(result, color=color)
    if fmt == "json":
        return render_json(result)
    if fmt == "sarif":
        return render_sarif(result)
    if fmt == "github":
        return render_github(result)
    if fmt == "markdown":
        return render_markdown(result)
    if fmt == "gitlab":
        return render_gitlab(result)
    if fmt == "junit":
        return render_junit(result)
    raise ValueError(f"unknown format {fmt!r}; choose one of {', '.join(FORMATS)}")


# ------------------------------------------------------------- agent hooks
# Field names follow the Claude Code hooks reference (https://code.claude.com/docs/en/hooks):
#   Stop:        {"decision": "block", "reason": "..."}  (reason required when blocking)
#   PostToolUse: {"decision": "block", "reason": "...",
#                 "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "..."}}
# Gemini CLI (https://geminicli.com/docs/hooks/reference/) uses the same fields with
# "deny" instead of "block" on AfterAgent and AfterTool, and no hookEventName.
_MAX_LISTED = 25


def _agent_items(findings: Iterable[Finding], root: Any) -> list[str]:
    items = []
    for i, f in enumerate(findings, 1):
        head = (
            f"{i}. {_relpath(f.path, root)}:{f.line} [{_rule_label(f.rule)}, {_severity(f).value}] {f.located_message}"
        )
        items.append(head)
        if f.hint:
            items.append(f"   Ground truth / fix: {' '.join(f.hint.split())}")
    return items


def _agent_reason(findings: list[Finding], root: Any, intro: str, outro: list[str]) -> str:
    shown = findings[:_MAX_LISTED]
    lines = [intro, ""]
    lines.extend(_agent_items(shown, root))
    if len(findings) > len(shown):
        lines.append(f"... and {len(findings) - len(shown)} more; run `wirecheck check` to see all of them.")
    lines.append("")
    lines.extend(outro)
    return "\n".join(lines)


def _at_or_above(result: Any, threshold: Severity) -> list[Finding]:
    return [f for f in _findings(result) if _severity(f).rank >= threshold.rank]


def _stop_payload(result: Any, fail_on: Severity | str, decision: str) -> dict | None:
    """None lets the agent finish; otherwise the hook JSON that blocks it with a reason."""
    if str(fail_on) == "never":
        return None
    threshold = fail_on if isinstance(fail_on, Severity) else Severity(str(fail_on))
    blocking = _at_or_above(result, threshold)
    if not blocking:
        return None
    others = len(_findings(result)) - len(blocking)
    n = len(blocking)
    intro = (
        f"Do not finish yet. wirecheck checked your change against this repository's own code and found "
        f"{n} problem{'s' if n != 1 else ''} that break{'s' if n == 1 else ''} its contracts (code that does not exist, wrong "
        f"signatures, unwired or placeholder code). Each item states what is wrong and the ground truth "
        f"taken from the repository:"
    )
    outro = [
        "What to do: fix every item above in the code, using the ground truth given (the real name, the "
        "real signature, the hub to register in). Do not delete or weaken tests and do not leave stubs to "
        "make this pass.",
        "Only if you are certain an item is a false positive, add `# wirecheck: ignore[RULE]` on that line "
        "and say why in your final message. Then finish.",
    ]
    if others > 0:
        outro.append(f"({others} lower-severity finding{'s' if others != 1 else ''} not listed.)")
    return {"decision": decision, "reason": _agent_reason(blocking, getattr(result, "root", None), intro, outro)}


def claude_stop_payload(result: Any, fail_on: Severity | str = Severity.ERROR) -> dict | None:
    """None lets Claude stop; otherwise the Stop-hook JSON that blocks with a reason."""
    return _stop_payload(result, fail_on, "block")


def gemini_after_agent_payload(result: Any, fail_on: Severity | str = Severity.ERROR) -> dict | None:
    """None lets Gemini finish; otherwise the AfterAgent JSON that denies with a reason."""
    return _stop_payload(result, fail_on, "deny")


def _post_tool_payload(result: Any, decision: str, event_name: str | None) -> dict | None:
    """Feedback right after a file write: blocks (adds the reason next to the tool
    result) on errors, and only adds context for warnings and info.

    `event_name` is the hookEventName Claude Code expects inside hookSpecificOutput;
    Gemini CLI does not use it, and its deny replaces the tool result, so lower
    severity notes are folded into the reason there instead of additionalContext.
    """
    findings = _findings(result)
    if not findings:
        return None
    root = getattr(result, "root", None)
    errors = [f for f in findings if _severity(f) is Severity.ERROR]
    if errors:
        n = len(errors)
        intro = (
            f"wirecheck: the edit you just made has {n} error{'s' if n != 1 else ''} against this repository's "
            f"real code. Ground truth for each:"
        )
        reason = _agent_reason(errors, root, intro, ["Fix these in your next edit before continuing."])
        rest = [f for f in findings if _severity(f) is not Severity.ERROR]
        if rest and event_name is None:
            reason += "\n\n" + _agent_reason(
                rest, root, "wirecheck also noted (not blocking):", ["Address these if they apply."]
            )
        payload: dict[str, Any] = {"decision": decision, "reason": reason}
        if rest and event_name is not None:
            payload["hookSpecificOutput"] = {
                "hookEventName": event_name,
                "additionalContext": _agent_reason(
                    rest, root, "wirecheck also noted (not blocking):", ["Address these if they apply."]
                ),
            }
        return payload
    context = _agent_reason(
        findings,
        root,
        "wirecheck notes on the edit you just made (not blocking, but likely to fail the final check):",
        ["Address these now if they apply."],
    )
    specific: dict[str, Any] = {"additionalContext": context}
    if event_name is not None:
        specific = {"hookEventName": event_name, **specific}
    return {"hookSpecificOutput": specific}


def cursor_stop_payload(result: Any, fail_on: Severity | str = Severity.ERROR) -> dict | None:
    """None lets Cursor stop; otherwise the stop JSON that submits a followup message."""
    payload = _stop_payload(result, fail_on, "block")
    return {"followup_message": payload["reason"]} if payload else None


def claude_post_tool_payload(result: Any) -> dict | None:
    """Feedback right after a Claude Code Edit/Write/MultiEdit."""
    return _post_tool_payload(result, "block", "PostToolUse")


def gemini_after_tool_payload(result: Any) -> dict | None:
    """Feedback right after a Gemini CLI write_file/replace."""
    return _post_tool_payload(result, "deny", None)


def cursor_after_file_edit_payload(result: Any) -> dict | None:
    """Context after an edit. Cursor may only log this, so stop remains the gate."""
    findings = _findings(result)
    if not findings:
        return None
    errors = [f for f in findings if _severity(f) is Severity.ERROR]
    if errors:
        n = len(errors)
        intro = (
            f"wirecheck: the edit you just made has {n} error{'s' if n != 1 else ''} against this repository "
            f"code. Ground truth for each:"
        )
        outro = ["Fix these in your next edit before continuing."]
    else:
        intro = "wirecheck notes on the edit you just made. These may fail the final check:"
        outro = ["Address these now if they apply."]
    context = _agent_reason(findings, getattr(result, "root", None), intro, outro)
    return {"additional_context": context}
