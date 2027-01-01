import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

import wirecheck
from wirecheck import mcp_server
from wirecheck.model import Finding, Severity

SRC = Path(__file__).resolve().parents[1] / "src"


def write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


@pytest.fixture
def project(tmp_path):
    write(tmp_path, "app/__init__.py", "")
    write(
        tmp_path,
        "app/repo.py",
        "class UserRepo:\n    table = 'users'\n\n    def __init__(self, db):\n        self.db = db\n\n"
        "    def get_by_email(self, email, *, active=True):\n        return None\n\n"
        "    @staticmethod\n    def normalise(email):\n        return email.lower()\n\n\n"
        "def create_user(email, name=None):\n    return UserRepo(None)\n",
    )
    return tmp_path


class Client:
    def __init__(self, cwd):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "wirecheck", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd,
            env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin"},
        )
        self.next_id = 0

    def send(self, obj):
        self.proc.stdin.write((obj if isinstance(obj, str) else json.dumps(obj)) + "\n")
        self.proc.stdin.flush()

    def recv(self):
        line = self.proc.stdout.readline()
        assert line, self.proc.stderr.read()
        return json.loads(line)

    def request(self, method, params=None):
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        reply = self.recv()
        assert reply["id"] == self.next_id
        return reply

    def close(self):
        self.proc.stdin.close()
        code = self.proc.wait(timeout=10)
        self.proc.stdout.close()
        self.proc.stderr.close()
        return code


@pytest.fixture
def client(project):
    c = Client(project)
    yield c
    if c.proc.poll() is None:
        c.close()


def test_handshake_tools_and_calls(client, project):
    init = client.request(
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    )["result"]
    assert init["protocolVersion"] == "2025-06-18"
    assert init["serverInfo"]["name"] == "wirecheck"
    assert "tools" in init["capabilities"]
    client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert client.request("ping")["result"] == {}

    tools = client.request("tools/list")["result"]["tools"]
    names = {t["name"] for t in tools}
    assert names == {"wirecheck_check", "wirecheck_context", "wirecheck_contracts", "wirecheck_lookup", "wirecheck_explain"}
    for t in tools:
        assert t["inputSchema"]["type"] == "object" and t["description"]

    look = client.request(
        "tools/call", {"name": "wirecheck_lookup", "arguments": {"root": str(project), "name": "UserRepo"}}
    )
    res = look["result"]
    assert res["isError"] is False
    text = res["content"][0]["text"]
    assert res["content"][0]["type"] == "text"
    assert "class app.repo.UserRepo  (app/repo.py:1)" in text
    assert "get_by_email(self, email, *, active)" in text
    assert "normalise(email) [static]" in text
    assert "table" in text and "db" in text

    dotted = client.request(
        "tools/call", {"name": "wirecheck_lookup", "arguments": {"root": str(project), "name": "app.repo.create_user"}}
    )["result"]["content"][0]["text"]
    assert "function app.repo.create_user" in dotted and "def create_user(email, name=None)" in dotted

    missing = client.request(
        "tools/call", {"name": "wirecheck_lookup", "arguments": {"root": str(project), "name": "find_by_email"}}
    )["result"]
    assert missing["isError"] is False and "No symbol" in missing["content"][0]["text"]

    ctx = client.request(
        "tools/call",
        {"name": "wirecheck_context", "arguments": {"root": str(project), "task": "look up users by email"}},
    )["result"]
    assert ctx["isError"] is False and "app/repo.py:" in ctx["content"][0]["text"]

    contracts = client.request("tools/call", {"name": "wirecheck_contracts", "arguments": {"root": str(project)}})
    assert contracts["result"]["isError"] is False

    bad_args = client.request("tools/call", {"name": "wirecheck_context", "arguments": {"root": str(project)}})
    assert bad_args["result"]["isError"] is True and "task" in bad_args["result"]["content"][0]["text"]

    bad_root = client.request("tools/call", {"name": "wirecheck_lookup", "arguments": {"root": "/nope/x", "name": "a"}})
    assert bad_root["result"]["isError"] is True

    unknown_tool = client.request("tools/call", {"name": "nope", "arguments": {}})
    assert unknown_tool["error"]["code"] == -32602
    assert client.request("does/not/exist")["error"]["code"] == -32601
    assert client.close() == 0


def test_version_negotiation_falls_back_to_latest(client):
    init = client.request("initialize", {"protocolVersion": "1999-01-01", "capabilities": {}})["result"]
    assert init["protocolVersion"] == mcp_server.LATEST_LEGACY


def test_parse_and_invalid_requests(client):
    client.send("{not json")
    assert client.recv() == {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
    client.send({"id": 5, "method": "ping"})  # missing jsonrpc
    assert client.recv()["error"]["code"] == -32600
    client.send([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    assert client.recv()["error"]["code"] == -32600
    # Notifications get no reply: the next reply belongs to the ping.
    client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
    assert client.request("ping")["result"] == {}


def test_modern_per_request_meta(client):
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    disc = client.request("server/discover", {"_meta": meta})["result"]
    assert disc["resultType"] == "complete"
    assert "2026-07-28" in disc["supportedVersions"] and "2025-11-25" in disc["supportedVersions"]
    assert disc["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "wirecheck"
    tools = client.request("tools/list", {"_meta": meta})["result"]
    assert tools["resultType"] == "complete" and len(tools["tools"]) == 5
    bad = client.request("tools/list", {"_meta": {**meta, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}})
    assert bad["error"]["code"] == -32022
    assert bad["error"]["data"]["requested"] == "1900-01-01"
    missing = client.request("tools/list", {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}})
    assert missing["error"]["code"] == -32602


def test_stdout_only_protocol(client):
    client.request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}})
    client.request("tools/list")
    client.proc.stdin.close()
    rest = client.proc.stdout.read()
    assert rest == ""
    assert client.proc.wait(timeout=10) == 0


def test_check_tool_in_process(project, monkeypatch):
    try:
        from wirecheck import engine
    except ImportError:
        engine = types.ModuleType("wirecheck.engine")
        monkeypatch.setitem(sys.modules, "wirecheck.engine", engine)
    monkeypatch.setattr(wirecheck, "engine", engine, raising=False)
    seen = {}

    class R:
        root = project
        base = "HEAD"
        files_checked = ["app/repo.py"]
        duration_s = 0.0
        findings = [Finding("WC105", Severity.ERROR, "app/repo.py", 3, "no member `x`", hint="use `y`")]

    def run_check(root, base=None, **kw):
        print("noise that must not reach stdout")
        seen.update(root=root, base=base, **kw)
        return R()

    monkeypatch.setattr(engine, "run_check", run_check, raising=False)
    server = mcp_server.Server()
    reply = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "wirecheck_check", "arguments": {"root": str(project), "paths": ["app/repo.py"]}},
        }
    )
    res = reply["result"]
    assert res["isError"] is False
    assert "app/repo.py:3  WC105" in res["content"][0]["text"]
    assert seen["paths"] == ["app/repo.py"] and seen["base"] is None

    def boom(*a, **k):
        raise RuntimeError("engine bug")

    monkeypatch.setattr(engine, "run_check", boom)
    err = server.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "wirecheck_check", "arguments": {}}}
    )
    assert err["result"]["isError"] is True and "engine bug" in err["result"]["content"][0]["text"]


def test_mcp_explain_by_id_and_name_and_unknown_rule(client):
    client.request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}})
    client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    by_id = client.request(
        "tools/call", {"name": "wirecheck_explain", "arguments": {"rule": "WC303"}}
    )["result"]
    assert by_id["isError"] is False
    text = by_id["content"][0]["text"]
    assert text.startswith("WC303") and len(text) > 40

    docs = mcp_server.tool_explain({"rule": "WC303"})
    assert docs.startswith("WC303 ") and "missed-registration" in docs
    names = __import__("wirecheck.report", fromlist=["rule_names"]).rule_names()
    name = next(iter(names.values()))
    by_name = client.request(
        "tools/call", {"name": "wirecheck_explain", "arguments": {"rule": name}}
    )["result"]
    assert by_name["isError"] is False and by_name["content"][0]["text"].startswith(names and next(
        rid for rid, value in names.items() if value == name
    ))

    unknown = client.request(
        "tools/call", {"name": "wirecheck_explain", "arguments": {"rule": "WC999"}}
    )["result"]
    assert unknown["isError"] is True and "unknown rule" in unknown["content"][0]["text"]
    missing = client.request(
        "tools/call", {"name": "wirecheck_explain", "arguments": {}}
    )["result"]
    assert missing["isError"] is True and "`rule` is required" in missing["content"][0]["text"]
    assert client.close() == 0
