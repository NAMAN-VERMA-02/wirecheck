"""A dependency-free MCP server over stdio (JSON-RPC 2.0, one JSON message per line).

Protocol support (https://modelcontextprotocol.io/specification):

* Legacy, handshake-based revisions 2025-11-25, 2025-06-18, 2025-03-26 and 2024-11-05:
  ``initialize`` negotiates the version (the client's if supported, else the latest
  one here), then ``notifications/initialized``, ``ping``, ``tools/list`` and ``tools/call``.
* The stateless revision 2026-07-28: requests carry
  ``_meta["io.modelcontextprotocol/protocolVersion"]``; ``server/discover`` lists the
  supported versions; an unsupported requested version gets error -32022.

Only protocol messages are written to stdout; logs go to stderr.
"""

from __future__ import annotations

import contextlib
import difflib
import json
import sys
from pathlib import Path
from typing import IO, Any

from . import __version__

LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")  # newest first
MODERN_VERSIONS = ("2026-07-28",)
SUPPORTED_VERSIONS = MODERN_VERSIONS + LEGACY_VERSIONS
LATEST_LEGACY = LEGACY_VERSIONS[0]

META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_CAPS = "io.modelcontextprotocol/clientCapabilities"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
UNSUPPORTED_PROTOCOL_VERSION = -32022

SERVER_INFO = {
    "name": "wirecheck",
    "title": "wirecheck",
    "version": __version__,
}
INSTRUCTIONS = (
    "wirecheck knows this Python repository's real symbols, signatures, registration points and "
    "conventions. Call wirecheck_context before writing code for a task, wirecheck_lookup to get the "
    "real signature or members of a name before using it, and wirecheck_check before saying the work "
    "is done; fix every finding it reports."
)

_ROOT_PROP = {
    "type": "string",
    "description": "Absolute path of the repository (defaults to the server's working directory).",
}
TOOLS: list[dict] = [
    {
        "name": "wirecheck_check",
        "title": "Check a change against the repository's contracts",
        "description": (
            "Check the working-tree change (vs HEAD, or vs `base`) for code that does not exist, wrong call "
            "signatures, unwired modules, placeholders and convention drift. Returns each finding with the "
            "ground truth needed to fix it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": _ROOT_PROP,
                "base": {"type": "string", "description": "Git revision to compare against (default HEAD)."},
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Only check these repo-relative paths.",
                },
                "report": {
                    "type": "string",
                    "description": (
                        "Your summary of the work, as you would tell the user. Its claims (tests added, files "
                        "created, symbols added or removed, docs updated) are checked against the change."
                    ),
                },
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "wirecheck_context",
        "title": "Contract card for a task",
        "description": (
            "Before writing code: the registration points, co-change partners and conventions that apply to "
            "a task, plus a ranked map of the most relevant modules with their real signatures."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": _ROOT_PROP,
                "task": {"type": "string", "description": "What you are about to do, in plain words."},
                "budget_tokens": {"type": "integer", "minimum": 100, "description": "Approximate size limit."},
            },
            "required": ["task"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "wirecheck_contracts",
        "title": "Mined contracts of the repository",
        "description": "The conventions and registration hubs mined from the repository, with their evidence.",
        "inputSchema": {"type": "object", "properties": {"root": _ROOT_PROP}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "wirecheck_lookup",
        "title": "Look up a symbol",
        "description": (
            "Find functions, classes, methods and modules by name or dotted path (e.g. `create_user`, "
            "`UserRepo.get_by_email`, `app.services.users`). Returns kind, path:line, the real signature "
            "and, for classes, their members."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": _ROOT_PROP,
                "name": {"type": "string", "description": "Name, qualified name or dotted path."},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "wirecheck_explain",
        "title": "Explain a rule",
        "description": (
            "Explain what a wirecheck rule means by its ID (e.g. `WC303`) or name, using the "
            "project's rule documentation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "rule": {"type": "string", "description": "Rule ID or name, e.g. `WC303`."},
            },
            "required": ["rule"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
]


class ToolError(Exception):
    """A failure to report as an isError tool result."""


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def log(*parts: Any) -> None:
    print("wirecheck-mcp:", *parts, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- tools
def _root(args: dict) -> Path:
    raw = args.get("root") or "."
    if not isinstance(raw, str):
        raise ToolError("`root` must be a string path")
    p = Path(raw).expanduser().resolve()
    if not p.is_dir():
        raise ToolError(f"`root` is not a directory: {p}")
    from .hooks import find_repo_root

    return find_repo_root(p)


def tool_check(args: dict) -> str:
    from . import engine, report

    paths = args.get("paths")
    if paths is not None and not (isinstance(paths, list) and all(isinstance(p, str) for p in paths)):
        raise ToolError("`paths` must be a list of strings")
    base = args.get("base")
    if base is not None and not isinstance(base, str):
        raise ToolError("`base` must be a string")
    summary = args.get("report")
    if summary is not None and not isinstance(summary, str):
        raise ToolError("`report` must be a string")
    result = engine.run_check(_root(args), base, paths=paths or None, report=summary, include_contracts=False)
    return report.render(result, "text")


def tool_context(args: dict) -> str:
    from .repomap import build_context

    task = args.get("task")
    if not isinstance(task, str) or not task.strip():
        raise ToolError("`task` is required")
    budget = args.get("budget_tokens", 2000)
    if not isinstance(budget, int) or isinstance(budget, bool) or budget < 1:
        raise ToolError("`budget_tokens` must be a positive integer")
    return build_context(_root(args), task, budget_tokens=budget)


def tool_contracts(args: dict) -> str:
    from .cli import render_contracts

    return render_contracts(_root(args), "markdown")


def _symbol_entry(index, mod, sym) -> list[str]:
    params = sym.params.render() if getattr(sym, "params", None) else ""
    sig = sym.signature or (f"class {sym.name}({', '.join(sym.bases)})" if sym.kind == "class" else "")
    lines = [f"{sym.kind} {mod.name}.{sym.qualname}  ({sym.path}:{sym.line})"]
    if sig:
        lines.append(f"  signature: {sig}")
    if params:
        lines.append(f"  accepts: {params}")
    if sym.kind == "class":
        info = mod.classes.get(sym.qualname)
        if info is not None:
            if info.bases:
                lines.append(f"  bases: {', '.join(info.bases)}")
            methods = []
            for name in sorted(info.methods):
                spec = info.methods[name]
                kind = info.method_kinds.get(name, "instance")
                rendered = spec.render() if spec else "(...)"
                methods.append(f"{name}{rendered}" + ("" if kind == "instance" else f" [{kind}]"))
            if methods:
                lines.append("  methods: " + "; ".join(methods))
            attrs = sorted((info.class_attrs | info.instance_attrs | set(info.fields)) - set(info.methods))
            if attrs:
                lines.append("  attributes: " + ", ".join(attrs))
            if info.dynamic:
                lines.append(
                    "  note: members are dynamic (__getattr__, metaclass or similar); the list may be incomplete"
                )
    return lines


def lookup(index, name: str, limit: int = 20) -> str:
    name = name.strip()
    out: list[str] = []
    seen: set[tuple[str, str]] = set()

    def add(mod, sym) -> None:
        key = (mod.name, sym.qualname)
        if key in seen or len(seen) >= limit:
            return
        seen.add(key)
        out.extend(_symbol_entry(index, mod, sym))

    if name in index.modules:
        mod = index.modules[name]
        out.append(f"module {name}  ({mod.path})")
        tops = [s for s in sorted(mod.symbols.values(), key=lambda s: s.line) if "." not in s.qualname]
        for s in tops[:40]:
            out.append(f"  {s.kind} {s.qualname}  line {s.line}" + (f": {s.signature}" if s.signature else ""))
    # dotted path: longest module prefix + qualname
    parts = name.split(".")
    for i in range(len(parts) - 1, 0, -1):
        mod = index.modules.get(".".join(parts[:i]))
        if mod is not None:
            sym = mod.symbols.get(".".join(parts[i:]))
            if sym is not None:
                add(mod, sym)
            break
    for mname in sorted(index.modules):
        mod = index.modules[mname]
        for sym in sorted(mod.symbols.values(), key=lambda s: s.line):
            if sym.qualname == name or sym.name == name:
                add(mod, sym)
    if out:
        return "\n".join(out) + "\n"
    names = sorted({s.name for m in index.modules.values() for s in m.symbols.values()})
    last = parts[-1]
    close = difflib.get_close_matches(last, names, n=5, cutoff=0.6)
    msg = f"No symbol or module named `{name}` exists in this repository."
    if close:
        msg += " Closest existing names: " + ", ".join(f"`{c}`" for c in close) + "."
    return msg + "\n"


def tool_lookup(args: dict) -> str:
    name = args.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ToolError("`name` is required")
    from .repomap import load_contracts

    index, _conv, _cfg = load_contracts(_root(args))
    return lookup(index, name)


def tool_explain(args: dict) -> str:
    rule = args.get("rule")
    if not isinstance(rule, str) or not rule.strip():
        raise ToolError("`rule` is required")
    from .report import rule_docs, rule_names

    names = rule_names()
    docs = rule_docs()
    key = rule.strip()
    rid = key.upper()
    if rid not in names and rid not in docs:
        rid = {v.lower(): k for k, v in names.items()}.get(key.lower(), rid)
    if rid not in names and rid not in docs:
        known = ", ".join(sorted(set(names) | set(docs))) or "none"
        raise ToolError(f"unknown rule {rule!r}; known rules: {known}")
    title = f"{rid} {names.get(rid, '')}".strip()
    body = docs.get(rid, "No detailed explanation is available for this rule yet.")
    return title + "\n" + "-" * len(title) + "\n" + body + "\n"


TOOL_FUNCS = {
    "wirecheck_check": tool_check,
    "wirecheck_context": tool_context,
    "wirecheck_contracts": tool_contracts,
    "wirecheck_lookup": tool_lookup,
    "wirecheck_explain": tool_explain,
}


# ---------------------------------------------------------------- server
class Server:
    def __init__(self) -> None:
        self.initialized = False
        self.protocol_version: str | None = None

    # A message in, a response (or None for notifications) out.
    def handle(self, msg: Any) -> dict | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            rid = msg.get("id") if isinstance(msg, dict) else None
            if isinstance(msg, dict) and "method" not in msg and ("result" in msg or "error" in msg):
                return None  # a response to a request we never send; ignore
            return _error(rid, INVALID_REQUEST, "Invalid Request")
        method = msg["method"]
        params = msg.get("params") or {}
        if "id" not in msg:
            self._notification(method, params)
            return None
        rid = msg["id"]
        if rid is None or isinstance(rid, bool) or not isinstance(rid, (str, int)):
            return _error(None, INVALID_REQUEST, "Invalid Request: id must be a string or integer")
        if not isinstance(params, dict):
            return _error(rid, INVALID_PARAMS, "params must be an object")
        try:
            modern = self._modern_version(method, params)
            result = self._dispatch(method, params)
            if modern:
                result = {"resultType": "complete", **result}
                result.setdefault("_meta", {})[META_SERVER_INFO] = dict(SERVER_INFO)
            return {"jsonrpc": "2.0", "id": rid, "result": result}
        except RpcError as exc:
            return _error(rid, exc.code, exc.message, exc.data)
        except Exception as exc:  # noqa: BLE001
            log("internal error:", repr(exc))
            return _error(rid, INTERNAL_ERROR, f"Internal error: {exc}")

    def _notification(self, method: str, params: Any) -> None:
        if method == "notifications/initialized":
            self.initialized = True
        # notifications/cancelled and others: requests run synchronously, nothing to do.

    def _modern_version(self, method: str, params: dict) -> str | None:
        meta = params.get("_meta")
        if method == "initialize" or not isinstance(meta, dict) or META_VERSION not in meta:
            return None
        version = meta.get(META_VERSION)
        if version in MODERN_VERSIONS:
            if META_CLIENT_CAPS not in meta:
                raise RpcError(INVALID_PARAMS, f"Missing required _meta field {META_CLIENT_CAPS}")
            return version
        if version in LEGACY_VERSIONS:
            return None
        raise RpcError(
            UNSUPPORTED_PROTOCOL_VERSION,
            "Unsupported protocol version",
            {"supported": list(SUPPORTED_VERSIONS), "requested": version},
        )

    def _dispatch(self, method: str, params: dict) -> dict:
        if method == "initialize":
            requested = params.get("protocolVersion")
            self.protocol_version = requested if requested in LEGACY_VERSIONS else LATEST_LEGACY
            return {
                "protocolVersion": self.protocol_version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": dict(SERVER_INFO),
                "instructions": INSTRUCTIONS,
            }
        if method == "server/discover":
            return {
                "supportedVersions": list(SUPPORTED_VERSIONS),
                "capabilities": {"tools": {}},
                "_meta": {META_SERVER_INFO: dict(SERVER_INFO)},
                "instructions": INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            return self._call_tool(params)
        raise RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")

    def _call_tool(self, params: dict) -> dict:
        name = params.get("name")
        func = TOOL_FUNCS.get(name) if isinstance(name, str) else None
        if func is None:
            raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return _tool_result("`arguments` must be an object", is_error=True)
        try:
            with contextlib.redirect_stdout(sys.stderr):  # nothing but protocol on stdout
                text = func(args)
        except ToolError as exc:
            return _tool_result(str(exc), is_error=True)
        except SystemExit as exc:  # e.g. a configuration error
            return _tool_result(f"wirecheck could not run: {exc}", is_error=True)
        except Exception as exc:  # noqa: BLE001
            log(f"tool {name} failed:", repr(exc))
            return _tool_result(f"wirecheck failed: {type(exc).__name__}: {exc}", is_error=True)
        return _tool_result(text, is_error=False)


def _tool_result(text: str, is_error: bool) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _error(rid: Any, code: int, message: str, data: Any = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": rid, "error": err}


def serve(stdin: IO[str] | None = None, stdout: IO[str] | None = None) -> int:
    stdout = stdout or sys.stdout
    server = Server()
    log(f"wirecheck {__version__} MCP server on stdio")
    while True:
        line = stdin.readline() if stdin is not None else sys.stdin.buffer.readline()
        if not line:
            return 0
        if not line.strip():
            continue
        try:
            msg = json.loads(line.decode("utf-8") if isinstance(line, bytes) else line)
        except ValueError:
            reply: dict | None = _error(None, PARSE_ERROR, "Parse error")
        else:
            if isinstance(msg, list):
                reply = _error(None, INVALID_REQUEST, "Batch requests are not supported")
            else:
                reply = server.handle(msg)
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()


def main() -> int:
    try:
        return serve()
    except KeyboardInterrupt:
        return 0
