"""Agent and git integrations: Claude Code, Gemini CLI and Cursor hooks and hook installers.

Claude Code hook protocol (https://code.claude.com/docs/en/hooks):

* The hook command reads one JSON object on stdin. Common fields include ``cwd``,
  ``session_id`` and ``hook_event_name``. ``Stop`` adds ``stop_hook_active`` (true when
  Claude is already continuing because a Stop hook blocked); ``PostToolUse`` adds
  ``tool_name``, ``tool_input`` (``file_path`` for Edit/Write/MultiEdit, ``notebook_path``
  for NotebookEdit) and ``tool_response``.
* On exit 0 the hook may print one JSON object: ``{"decision": "block", "reason": ...}``
  for Stop and PostToolUse, ``hookSpecificOutput.additionalContext`` for non-blocking
  context, and ``systemMessage`` for a warning shown to the user.

Gemini CLI hook protocol (https://geminicli.com/docs/hooks/reference/):

* Same JSON on stdin and stdout. ``AfterAgent`` is the full gate: it adds ``prompt``,
  ``prompt_response`` and ``stop_hook_active`` (true on a retry forced by this hook),
  and ``{"decision": "deny", "reason": ...}`` rejects the response and forces a retry.
  ``AfterTool`` adds ``tool_name``, ``tool_input`` (``file_path`` for write_file/replace)
  and ``tool_response``; ``deny`` replaces the tool result with ``reason`` and
  ``hookSpecificOutput.additionalContext`` appends context to it.
* Hooks live in ``.gemini/settings.json`` in the same shape as Claude Code settings,
  except ``timeout`` is in milliseconds, not seconds.

Cursor hook protocol (https://cursor.com/docs/agent/hooks):

* Hooks live in ``.cursor/hooks.json`` with ``version`` 1. Common stdin fields include
  ``conversation_id``, ``hook_event_name``, ``workspace_roots`` and ``transcript_path``.
  ``afterFileEdit`` adds ``file_path`` and ``edits``. ``stop`` adds ``status`` and
  ``loop_count``.
* ``stop`` may print ``{"followup_message": ...}`` to submit one more user message.
  Cursor documents no output fields for ``afterFileEdit``, so its context is best effort
  and the ``stop`` hook is the gate that can send findings back to the agent.

A wirecheck bug must never block an agent: every hook entry point swallows its own
errors, prints nothing and exits 0.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from .gitdiff import PYTHON_SUFFIXES
from .model import Severity

STATE_FILE = "stop_state.json"
PY_SUFFIXES = (*PYTHON_SUFFIXES, ".pyi", ".ipynb")


# ------------------------------------------------------------------ helpers
def git_toplevel(start: Path | str) -> Path | None:
    """The git top level containing `start`, or None outside a git work tree."""
    try:
        out = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode == 0 and out.stdout.strip():
        return Path(out.stdout.strip()).resolve()
    return None


def find_repo_root(start: Path | str) -> Path:
    """The git top level containing `start`, else `start` itself."""
    start = Path(start).resolve()
    return git_toplevel(start) or start


_OLD_SETTINGS = (
    "wirecheck: this change edits wirecheck's own settings. It was checked with the settings from before; "
    "the new ones count once they are committed and new work starts."
)


def _with_note(out: dict | None, note: str) -> dict | None:
    if not note:
        return out
    return {**(out or {}), "systemMessage": " ".join(filter(None, [(out or {}).get("systemMessage"), note]))}


def _config_error_message(exc: SystemExit) -> str:
    detail = (
        exc.code.strip()
        if isinstance(exc.code, str) and exc.code.strip()
        else "wirecheck: could not read configuration"
    )
    return f"{detail}; nothing was checked."


_CLAIM_RULES = frozenset({"WC601", "WC602"})


def _finding_key(f: Any) -> str:
    # Claim findings quote the report sentence in `message`, so rewording the same false claim
    # must still hash to the same fingerprint for the Stop hook's loop guard. The evidence after the quote
    # counts: "no test ran" and then "the tests failed" are two problems, even for the same claim.
    if f.rule in _CLAIM_RULES and f.symbol:
        return f"{f.rule}|{f.path}|{f.symbol}|{f.message.rpartition('), but ')[2]}"
    return f"{f.rule}|{f.path}|{f.symbol}|{f.message}"


def _fingerprint(result: Any, threshold: Severity) -> str:
    items = sorted(
        _finding_key(f)
        for f in (getattr(result, "findings", []) or [])
        if Severity(str(f.severity)).rank >= threshold.rank
    )
    return hashlib.sha1("\n".join(items).encode("utf-8")).hexdigest()


def _state_path(root: Path) -> Path:
    return root / ".wirecheck" / STATE_FILE


def _load_state(root: Path) -> dict:
    try:
        data = json.loads(_state_path(root).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(root: Path, state: dict) -> None:
    p = _state_path(root)
    try:
        p.parent.mkdir(exist_ok=True)
        gi = p.parent / ".gitignore"
        if not gi.exists():
            gi.write_text("*\n", encoding="utf-8")
        _atomic_write(p, json.dumps(state))
    except OSError:
        pass


def _atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _remember_start(root: Path, session: str) -> None:
    """Note where HEAD was at the first edit, so the final gate also sees what the agent commits after it."""
    state = _load_state(root)
    entry = state.get(session) if isinstance(state.get(session), dict) else {}
    if "base" in entry:
        return
    out = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "-q", "HEAD"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if out.returncode == 0:
        state[session] = {**entry, "base": out.stdout.strip()}
        _save_state(root, state)


def _start_of_work(root: Path, session: str) -> str | None:
    """The commit from before the agent's own commits, or None when HEAD is the right base.

    Only plain commits may lie in between. After a pull, rebase, merge or checkout of another
    commit the difference would hold other people's work, and that must never block the agent.
    """
    entry = _load_state(root).get(session)
    base = entry.get("base") if isinstance(entry, dict) else None
    if not base:
        return None
    out = subprocess.run(
        ["git", "-C", str(root), "reflog", "show", "-n", "200", "--format=%H %gs", "HEAD", "--"],
        capture_output=True,
        timeout=15,
    )
    moves = [line.partition(" ") for line in out.stdout.decode("utf-8", "replace").splitlines()]
    for i, (commit, _, action) in enumerate(moves):
        if commit == base:
            return base if i else None
        moved = i + 1 >= len(moves) or moves[i + 1][0] != commit  # `git switch -c` moves nothing
        if moved and not action.startswith(("commit:", "commit (amend):")):
            return None
    return None


# ------------------------------------------------------------- hook runners
def _session(payload: dict, prefix: str = "", key: str = "session_id") -> str:
    return f"{prefix}{payload.get(key) or ''}"


def _full_gate(payload: dict, message: Any, transcript: Any, make_payload: Any, session: str) -> dict | None:
    """Full gate on what the agent changed, committed or not, shared by Claude Stop and Gemini AfterAgent.

    None lets the agent finish. The loop guard lets it finish anyway when it already
    retried once because of exactly these findings and could not resolve them.
    """
    from . import engine
    from .config import config_before

    root = find_repo_root(payload.get("cwd") or os.getcwd())
    base = _start_of_work(root, session)
    try:
        cfg, changed = config_before(root, base)  # the agent must not switch its own check off
    except SystemExit as exc:
        return {"systemMessage": _config_error_message(exc)}
    note = _OLD_SETTINGS if changed else ""
    threshold = cfg.fail_on
    result = engine.run_check(
        root,
        base,
        config=cfg,
        include_contracts=False,
        report=message if isinstance(message, str) else None,
        transcript=transcript if transcript and Path(transcript).is_file() else None,
    )
    out = make_payload(result, threshold)
    state = _load_state(root)
    if out is None:
        if state.pop(session, None) is not None:
            _save_state(root, state)
        return _with_note(None, note)
    fp = _fingerprint(result, threshold)
    previous = state.get(session, {}) if isinstance(state.get(session), dict) else {}
    if payload.get("stop_hook_active") and previous.get("fingerprint") == fp:
        # The agent already continued once because of exactly these findings and could not
        # resolve them: let it stop rather than loop, and tell the user.
        state.pop(session, None)
        _save_state(root, state)
        n = sum(1 for f in result.findings if Severity(str(f.severity)).rank >= threshold.rank)
        message = (
            f"wirecheck: {n} finding(s) remain unresolved after one retry; allowing stop. "
            f"Run `wirecheck check{f' --base {base[:12]}' if base else ''}` to review them."
        )
        return _with_note({"systemMessage": message}, note)
    state[session] = {**previous, "fingerprint": fp}
    _save_state(root, state)
    return _with_note(out, note)


def claude_stop(payload: dict) -> dict | None:
    """Full gate on Claude Code Stop. None lets Claude stop."""
    from . import report

    return _full_gate(
        payload,
        payload.get("last_assistant_message"),
        payload.get("transcript_path"),
        report.claude_stop_payload,
        _session(payload),
    )


def gemini_after_agent(payload: dict) -> dict | None:
    """Full gate on Gemini CLI AfterAgent. None lets Gemini finish.

    The final response is checked as the report. Gemini's transcript_path is a JSON
    session transcript, not the Claude Code JSONL the claims check reads, so it is
    not passed on. The state key is prefixed so a Gemini session can never share
    loop guard state with a Claude Code session in the same repository.
    """
    from . import report

    return _full_gate(
        payload,
        payload.get("prompt_response"),
        None,
        report.gemini_after_agent_payload,
        _session(payload, "gemini:"),
    )


def _post_tool(payload: dict, make_payload: Any, session: str, error_key: str = "systemMessage") -> dict | None:
    """Fast per-file check of the file a file-writing tool just touched."""
    tool_input = payload.get("tool_input") or {}
    file_path = tool_input.get("file_path") or tool_input.get("path") or tool_input.get("notebook_path")
    if not file_path or not str(file_path).endswith(PY_SUFFIXES):
        return None
    cwd = Path(payload.get("cwd") or os.getcwd())
    target = Path(file_path)
    if not target.is_absolute():
        target = cwd / target
    target = target.resolve()
    root = find_repo_root(cwd)
    if not target.is_relative_to(root):
        # Edited a file in another repository: check it there, but never a stray file.
        root = git_toplevel(target.parent) if target.parent.exists() else None
        if root is None or not target.is_relative_to(root):
            return None
    rel = target.relative_to(root).as_posix()
    from . import engine
    from .config import config_before

    _remember_start(root, session)

    try:
        cfg, _ = config_before(root, _start_of_work(root, session))
    except SystemExit as exc:
        return {error_key: _config_error_message(exc)}
    result = engine.run_check(root, config=cfg, paths=[rel], rules=set(engine.FAST_RULES), include_contracts=False)
    return make_payload(result)


def claude_post_tool(payload: dict) -> dict | None:
    """Fast check after a Claude Code Edit/Write/MultiEdit/NotebookEdit."""
    from . import report

    return _post_tool(payload, report.claude_post_tool_payload, _session(payload))


def gemini_after_tool(payload: dict) -> dict | None:
    """Fast check after a Gemini CLI write_file/replace."""
    from . import report

    return _post_tool(payload, report.gemini_after_tool_payload, _session(payload, "gemini:"))


def _cursor_workspace(payload: dict) -> Path:
    roots = payload.get("workspace_roots")
    if isinstance(roots, list):
        for root in roots:
            if isinstance(root, str) and root:
                return Path(root)
    return Path(payload.get("cwd") or os.environ.get("CURSOR_PROJECT_DIR") or os.getcwd())


def cursor_stop(payload: dict) -> dict | None:
    """Full gate on what the agent changed, committed or not. None lets Cursor stop."""
    if payload.get("status") in ("aborted", "error"):
        return None
    from . import engine, report
    from .config import config_before

    root = find_repo_root(_cursor_workspace(payload))
    session = _session(payload, "cursor:", "conversation_id")
    base = _start_of_work(root, session)
    try:
        cfg, _ = config_before(root, base)  # Cursor has no message for the user, so nothing is said about new settings
    except SystemExit as exc:
        sys.stderr.write(_config_error_message(exc) + "\n")
        return None
    result = engine.run_check(root, base, config=cfg, include_contracts=False)
    out = report.cursor_stop_payload(result, cfg.fail_on)
    state = _load_state(root)
    if out is None and state.pop(session, None) is not None:
        _save_state(root, state)
    return out


def cursor_after_file_edit(payload: dict) -> dict | None:
    """Fast check of the file Cursor just edited."""
    from . import report

    edit = {"cwd": str(_cursor_workspace(payload)), "tool_input": {"file_path": payload.get("file_path")}}
    return _post_tool(
        edit,
        report.cursor_after_file_edit_payload,
        _session(payload, "cursor:", "conversation_id"),
        error_key="additional_context",
    )


HOOKS = {
    "claude-stop": claude_stop,
    "claude-post-tool": claude_post_tool,
    "gemini-after-agent": gemini_after_agent,
    "gemini-after-tool": gemini_after_tool,
    "cursor-stop": cursor_stop,
    "cursor-after-file-edit": cursor_after_file_edit,
}


def run_hook(kind: str, stdin: IO[str] | None = None, stdout: IO[str] | None = None) -> int:
    """Entry point for `wirecheck hook KIND`. Always exits 0; prints JSON or nothing."""
    stdout = stdout or sys.stdout
    try:
        raw = stdin.read() if stdin is not None else sys.stdin.buffer.read().decode("utf-8")
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            return 0
        out = HOOKS[kind](payload)
        if out:
            stdout.write(json.dumps(out) + "\n")
            stdout.flush()
    except BaseException as exc:  # noqa: BLE001 - never block the agent on our own bug
        if isinstance(exc, KeyboardInterrupt):
            return 0
        if os.environ.get("WIRECHECK_DEBUG"):
            import traceback

            traceback.print_exc(file=sys.stderr)
    return 0


# ---------------------------------------------------------------- installers
@dataclass
class InstallResult:
    path: Path
    changed: bool
    message: str
    backup: Path | None = None


def wirecheck_command() -> str:
    """How hooks should invoke wirecheck: the console script if on PATH, else this Python."""
    if "archive-v0" in Path(sys.prefix).parts:  # `uvx`: its console script is on PATH only while it runs
        return "uvx wirecheck"
    exe = shutil.which("wirecheck")
    if exe:
        return "wirecheck"
    return f"{shlex.quote(sys.executable)} -P -m wirecheck"  # -P: never import from the project


def _is_wirecheck_command(command: str) -> bool:
    """Whether `command` is a form that `wirecheck_command` returns, or returned in an older version."""
    if command in ("wirecheck", "uvx wirecheck"):
        return True
    try:
        python = shlex.split(command)[0]
    except (ValueError, IndexError):
        return False
    return command in (f"{shlex.quote(python)} -P -m wirecheck", f"{shlex.quote(python)} -m wirecheck")


def _has_command(entries: Any, needle: str) -> bool:
    if not isinstance(entries, list):
        return False
    for group in entries:
        if not isinstance(group, dict):
            continue
        if needle in str(group.get("command", "")):
            return True
        for h in group.get("hooks") or []:
            if isinstance(h, dict) and needle in str(h.get("command", "")):
                return True
    return False


def _read_settings(path: Path) -> tuple[dict, str | None]:
    """A Claude Code settings file as data, with its original text when there is one."""
    if not path.exists():
        return {}, None
    # Keep the original BOM and line endings for the backup, not the JSON parser.
    original = path.read_bytes().decode("utf-8")
    text = original.removeprefix("\ufeff")
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON ({exc}); fix it or remove it first") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not contain a JSON object")
    return data, original


def _save_settings(path: Path, data: dict, original: str | None) -> Path | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if original is not None:
        backup = path.with_name(path.name + ".bak")
        _atomic_write(backup, original)
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return backup


def _user_settings(home: Path | None) -> Path:
    """Claude Code's settings file for every project."""
    return (home or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")) / "settings.json"


def install_statusline(home: Path | None = None, command: str | None = None) -> InstallResult:
    """Show the test state in Claude Code's status bar, in every project. Never replaces a status line."""
    command = f"{command or wirecheck_command()} statusline"
    path = _user_settings(home)
    data, original = _read_settings(path)
    now = data.get("statusLine")
    if now:
        if isinstance(now, dict) and "wirecheck" in str(now.get("command", "")):
            return InstallResult(path, False, f"the wirecheck status line is already in {path}")
        raise ValueError(
            f"{path} already has a status line, which was left alone. "
            f"To show both, have your script pass its stdin to `{command}` and print the answer."
        )
    data["statusLine"] = {"type": "command", "command": command}
    backup = _save_settings(path, data, original)
    return InstallResult(path, True, f"added the status line to {path}", backup)


def _install_hooks(root: Path, settings_dir_name: str, wanted: list, command: str | None) -> InstallResult:
    """Merge our hooks into `<settings_dir_name>/settings.json`, keeping everything else."""
    command = command or wirecheck_command()
    path = root / settings_dir_name / "settings.json"
    data, original = _read_settings(path)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f'"hooks" in {path} is not a JSON object')

    added = []
    for event, matcher, sub, timeout in wanted:
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            raise ValueError(f'"hooks.{event}" in {path} is not a list')
        if _has_command(entries, f"wirecheck {sub}") or _has_command(entries, sub):
            continue
        group: dict[str, Any] = {}
        if matcher:
            group["matcher"] = matcher
        group["hooks"] = [{"type": "command", "command": f"{command} {sub}", "timeout": timeout}]
        entries.append(group)
        added.append(event)

    if not added:
        return InstallResult(path, False, f"wirecheck hooks already present in {path}")
    backup = _save_settings(path, data, original)
    return InstallResult(path, True, f"added {', '.join(added)} hook(s) to {path}", backup)


def install_claude(root: Path, command: str | None = None) -> InstallResult:
    """Merge our Stop and PostToolUse hooks into `.claude/settings.json`, keeping everything else."""
    wanted = [
        ("Stop", None, "hook claude-stop", 180),
        ("PostToolUse", "Edit|Write|MultiEdit|NotebookEdit", "hook claude-post-tool", 60),
    ]
    return _install_hooks(root, ".claude", wanted, command)


def _powershell_safe(command: str) -> str:
    """The command as Gemini CLI and Cursor can run it: both use PowerShell on Windows, where a
    quoted path at the start of a line is only a string. The call operator runs it."""
    if sys.platform == "win32" and command[:1] in ("'", '"'):
        return f"& {command}"
    return command


def install_gemini(root: Path, command: str | None = None) -> InstallResult:
    """Merge our AfterAgent and AfterTool hooks into `.gemini/settings.json`, keeping everything else.

    Gemini CLI timeouts are in milliseconds, so these are the Claude Code values times 1000.
    """
    wanted = [
        ("AfterAgent", None, "hook gemini-after-agent", 180_000),
        ("AfterTool", "write_file|replace", "hook gemini-after-tool", 60_000),
    ]
    return _install_hooks(root, ".gemini", wanted, _powershell_safe(command or wirecheck_command()))


def install_cursor(root: Path, command: str | None = None) -> InstallResult:
    """Merge our afterFileEdit and stop hooks into `.cursor/hooks.json`, keeping everything else."""
    command = _powershell_safe(command or wirecheck_command())
    path = root / ".cursor" / "hooks.json"
    data, original = _read_settings(path)
    version = data.get("version")
    if "version" in data and (not isinstance(version, int) or isinstance(version, bool) or version != 1):
        raise ValueError(f'"version" in {path} is not 1; fix it or remove it first')
    changed = "version" not in data
    data["version"] = 1
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f'"hooks" in {path} is not a JSON object')

    added = []
    wanted = [
        ("afterFileEdit", "hook cursor-after-file-edit", 60, None),
        ("stop", "hook cursor-stop", 180, 1),
    ]
    for event, sub, timeout, loop_limit in wanted:
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            raise ValueError(f'"hooks.{event}" in {path} is not a list')
        if _has_command(entries, sub):
            continue
        entry: dict[str, Any] = {"command": f"{command} {sub}", "timeout": timeout}
        if loop_limit is not None:
            entry["loop_limit"] = loop_limit
        entries.append(entry)
        added.append(event)

    if not added and not changed:
        return InstallResult(path, False, f"wirecheck hooks already present in {path}")
    backup = _save_settings(path, data, original)
    if added:
        message = f"added {', '.join(added)} hook(s) to {path}"
    else:
        message = f"added version 1 to {path}"
    return InstallResult(path, True, message, backup)


# --------------------------------------------------------------- uninstallers
def _is_our_hook(entry: Any, sub: str) -> bool:
    """Whether the command of `entry` is exactly what an installer writes for `sub`."""
    command = entry.get("command") if isinstance(entry, dict) else None
    if not isinstance(command, str) or not command.endswith(f" {sub}"):
        return False
    return _is_wirecheck_command(command.removesuffix(f" {sub}").removeprefix("& "))


def _our_hooks(data: dict, subs: tuple[str, ...]) -> tuple[list[tuple], list[str]]:
    """The paths to cut from `data` to take out our hooks, and the events that held them.

    A group, event or "hooks" object that would be left empty goes as a whole.
    """

    def ours(entry: Any) -> bool:
        return any(_is_our_hook(entry, sub) for sub in subs)

    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return [], []
    paths: list[tuple] = []
    events: list[str] = []
    emptied = 0
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        cut: list[tuple] = []
        whole = 0
        for i, group in enumerate(groups):
            inner = group.get("hooks") if isinstance(group, dict) else None
            found = [j for j, hook in enumerate(inner) if ours(hook)] if isinstance(inner, list) else []
            if ours(group) or (found and len(found) == len(inner)):
                cut.append(("hooks", event, i))
                whole += 1
            else:
                cut += [("hooks", event, i, "hooks", j) for j in found]
        if not cut:
            continue
        events.append(event)
        if whole == len(groups):
            cut = [("hooks", event)]
            emptied += 1
        paths += cut
    if emptied and emptied == len(hooks):
        paths = [("hooks",)]
    return paths, events


_JSON_SPACE = re.compile(r"[ \t\r\n]*")


def _skip_space(text: str, i: int) -> int:
    return _JSON_SPACE.match(text, i).end()


def _json_members(text: str, start: int) -> list[tuple[Any, int, int, int]]:
    """(key or index, start, value start, end) of each member of the valid JSON object or array at `start`."""
    decoder = json.JSONDecoder()
    members: list[tuple[Any, int, int, int]] = []
    i = _skip_space(text, start + 1)
    while text[i] not in "}]":
        begin, key = i, len(members)
        if text[start] == "{":
            key, i = decoder.raw_decode(text, i)
            i = _skip_space(text, _skip_space(text, i) + 1)  # past the colon
        _, end = decoder.raw_decode(text, i)
        members.append((key, begin, i, end))
        i = _skip_space(text, end)
        if text[i] == ",":
            i = _skip_space(text, i + 1)
    return members


def _cut_json(text: str, path: tuple) -> str:
    """`text` without the value at `path`. Every other character stays as it is."""
    start = _skip_space(text, 1 if text.startswith("\ufeff") else 0)
    for key in path[:-1]:  # with a repeated key the last one counts, as for json.loads
        start = next(value for k, _, value, _ in reversed(_json_members(text, start)) if k == key)
    members = _json_members(text, start)
    n = max(i for i, member in enumerate(members) if member[0] == path[-1])
    if len(members) == 1:
        begin, end = start + 1, _skip_space(text, members[0][3])
    elif n + 1 < len(members):
        begin, end = members[n][1], members[n + 1][1]
    else:
        begin, end = members[n - 1][3], members[n][3]
    return text[:begin] + text[end:]


def _cut_and_save(path: Path, original: str, cuts: list[tuple]) -> Path:
    """Write `original` without `cuts`, keeping the previous version and the file mode."""
    text = original
    for cut in reversed(cuts):  # from the end, so that earlier list indexes stay valid
        text = _cut_json(text, cut)
    mode = path.stat().st_mode
    backup = path.with_name(path.name + ".bak")
    _atomic_write(backup, original, mode)
    _atomic_write(path, text, mode)
    return backup


def _uninstall_hooks(path: Path, subs: tuple[str, ...]) -> InstallResult:
    data, original = _read_settings(path)
    cuts, events = _our_hooks(data, subs)
    if not cuts:
        return InstallResult(path, False, f"nothing to remove: there are no wirecheck hooks in {path}")
    backup = _cut_and_save(path, original, cuts)
    return InstallResult(path, True, f"removed {', '.join(events)} hook(s) from {path}", backup)


def uninstall_claude(root: Path) -> InstallResult:
    return _uninstall_hooks(root / ".claude" / "settings.json", ("hook claude-stop", "hook claude-post-tool"))


def uninstall_gemini(root: Path) -> InstallResult:
    return _uninstall_hooks(root / ".gemini" / "settings.json", ("hook gemini-after-agent", "hook gemini-after-tool"))


def uninstall_cursor(root: Path) -> InstallResult:
    return _uninstall_hooks(root / ".cursor" / "hooks.json", ("hook cursor-after-file-edit", "hook cursor-stop"))


def uninstall_statusline(home: Path | None = None) -> InstallResult:
    path = _user_settings(home)
    data, original = _read_settings(path)
    if not _is_our_hook(data.get("statusLine"), "statusline"):
        return InstallResult(path, False, f"nothing to remove: there is no wirecheck status line in {path}")
    backup = _cut_and_save(path, original, [("statusLine",)])
    return InstallResult(path, True, f"removed the status line from {path}", backup)


GIT_HOOK_MARKER = "# installed by wirecheck"


def _git_hooks_dir(root: Path) -> Path:
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--git-path", "hooks"],
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=15,
        )
        if out.returncode == 0 and out.stdout.strip():
            p = Path(out.stdout.strip())
            return p if p.is_absolute() else (root / p)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return root / ".git" / "hooks"


def _git_hook_script(command: str) -> str:
    return (
        "#!/bin/sh\n"
        f"{GIT_HOOK_MARKER}: checks staged changes against the project's contracts.\n"
        "# Skip once with `git commit --no-verify`.\n"
        f"exec {command} check --staged\n"
    )


def _is_untouched_git_hook(text: str) -> bool:
    """Whether `text` is exactly a hook that `install_git` writes, with any form of `wirecheck_command`."""
    head, tail = _git_hook_script("\0").split("\0")
    if not (text.startswith(head) and text.endswith(tail)):
        return False
    return _is_wirecheck_command(text[len(head) : -len(tail)])


def _git_hook_to_restore(path: Path) -> Path | None:
    """The newest backup of `path` that wirecheck did not write."""
    numbered = []
    for backup in path.parent.glob(f"{path.name}.bak*"):
        suffix = backup.name.removeprefix(f"{path.name}.bak")
        if backup.is_file() and (not suffix or suffix.isdecimal()):
            # By number: copy2 keeps the old modification time, so that says nothing about age.
            numbered.append((int(suffix or 1), backup))
    for _, backup in sorted(numbered, reverse=True):
        if GIT_HOOK_MARKER not in backup.read_text(encoding="utf-8", errors="replace"):
            return backup
    return None


def uninstall_git(root: Path) -> InstallResult:
    """Remove our pre-commit hook and put back the hook it replaced. A hook we did not write stays."""
    if not (root / ".git").exists():
        raise ValueError(f"{root} is not a git repository")
    path = _git_hooks_dir(root) / "pre-commit"
    if not path.exists():
        return InstallResult(path, False, f"nothing to remove: there is no pre-commit hook at {path}")
    text = path.read_text(encoding="utf-8", errors="replace")
    if GIT_HOOK_MARKER not in text:
        return InstallResult(path, False, f"nothing to remove: {path} was not written by wirecheck")
    kept = None
    if not _is_untouched_git_hook(text):  # lines that the user added must not be lost
        kept = path.with_name(path.name + ".removed")
        n = 1
        while kept.exists():
            n += 1
            kept = path.with_name(f"{path.name}.removed{n}")
        shutil.copy2(path, kept)
    previous = _git_hook_to_restore(path)
    if previous:
        os.replace(previous, path)
        message = f"removed the wirecheck pre-commit hook and restored {previous.name} to {path}"
    else:
        path.unlink()
        message = f"removed the wirecheck pre-commit hook at {path}"
    return InstallResult(path, True, message, kept)


def install_git(root: Path, force: bool = False, command: str | None = None) -> InstallResult:
    command = command or wirecheck_command()
    if not (root / ".git").exists():
        raise ValueError(f"{root} is not a git repository")
    hooks_dir = _git_hooks_dir(root)
    path = hooks_dir / "pre-commit"
    script = _git_hook_script(command)
    backup = None
    if path.exists():
        existing = path.read_text(encoding="utf-8", errors="replace")
        if existing == script:
            return InstallResult(path, False, f"wirecheck pre-commit hook already installed at {path}")
        if GIT_HOOK_MARKER not in existing and not force:
            raise FileExistsError(f"{path} exists and was not written by wirecheck; re-run with --force to replace it")
        backup = path.with_name(path.name + ".bak")
        n = 1
        while backup.exists():  # an older backup may be the user's own hook
            n += 1
            backup = path.with_name(f"{path.name}.bak{n}")
        shutil.copy2(path, backup)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, script, mode=0o755)
    return InstallResult(path, True, f"installed pre-commit hook at {path}", backup)
