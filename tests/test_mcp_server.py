"""MCP 服务：进程内 JSON-RPC、工具表、错误边界、instructions 注入记忆；再用官方 mcp SDK 跑一次真实 stdio 子进程。"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys

import pytest
from conftest import payload

from dev_agent_plugins.mcp_server import TOOL_NAME, Server, serve

GROUPS = {"memory": 7, "codemap": 5, "plan": 8, "tests": 2, "ci": 1, "review": 2, "deps": 4}


@pytest.fixture
def server(make_repo, make_app):
    root = make_repo({"app/core.py": "def run():\n    return helper()\n\ndef helper():\n    return 1\n",
                      "pyproject.toml": "[project]\nname='x'\nversion='0'\ndependencies=['requests==2.25.0']\n"})
    return root, Server(make_app(root))


def test_tool_table(server):
    _root, srv = server
    names = list(srv.tools)
    assert len(names) == 29 == len(set(names))
    assert all(TOOL_NAME.match(n) for n in names)
    counts = {g: sum(1 for n in names if n.split("_")[0] == g) for g in GROUPS}
    assert counts == GROUPS
    for _desc, schema, _handler in srv.tools.values():
        assert schema["type"] == "object" and schema["additionalProperties"] is False and "repo" in schema["properties"]


def test_jsonrpc_handshake_and_errors(server):
    _root, srv = server
    init = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
    assert init["result"]["protocolVersion"] == "2025-03-26" and "tools" in init["result"]["capabilities"]
    odd = srv.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}})
    assert odd["result"]["protocolVersion"] == "2025-06-18"
    assert srv.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert srv.handle({"jsonrpc": "2.0", "id": 3, "method": "nope"})["error"]["code"] == -32601
    listed = srv.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})["result"]["tools"]
    assert len(listed) == 29 and all("inputSchema" in t for t in listed)
    out = io.StringIO()
    serve(srv.app, io.StringIO('not json\n[1]\n\n{"jsonrpc":"2.0","id":9,"method":"ping"}\n'), out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r.get("error", {}).get("code") for r in replies[:2]] == [-32700, -32600]
    assert replies[2] == {"jsonrpc": "2.0", "id": 9, "result": {}}


def test_error_boundary(server, monkeypatch, capsys):
    _root, srv = server
    unknown = srv.call("nope", {})
    assert unknown["isError"] and "没有工具" in unknown["content"][0]["text"]
    assert srv.call("memory_list", [])["isError"]
    typo = srv.call("review_diff", {"diff_text": "x"})
    assert typo["isError"] and "diff_text" in typo["content"][0]["text"]
    bad_arg = srv.call("codemap_overview", {"max_files": "many"})
    assert bad_arg["isError"]
    plugin_error = srv.call("codemap_find_definition", {"name": ""})
    assert plugin_error["isError"]

    def boom(*_args, **_kwargs):
        raise RuntimeError("kaboom")
    monkeypatch.setattr(srv.app.codemap, "overview", boom)
    internal = srv.call("codemap_overview", {})
    assert internal["isError"] and "RuntimeError" in internal["content"][0]["text"]
    assert "kaboom" in capsys.readouterr().err  # traceback 写到 stderr，不进结果


def test_tools_through_server(server):
    root, srv = server
    added = payload(srv.call("memory_add", {"kind": "pitfall", "title": "helper is slow",
                                            "body": "helper() hits disk; cache results in run().",
                                            "refs": [{"path": "app/core.py", "symbol": "helper"}]}))
    assert added["ok"]
    impact = payload(srv.call("codemap_impact", {"target": "helper"}))
    assert impact["callers_by_depth"][0][0]["caller"] == "app/core.py::run"
    deps = payload(srv.call("deps_list", {}))
    assert deps["dependencies"][0]["name"] == "requests"
    review = payload(srv.call("review_diff", {"diff": "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -0,0 +1 @@\n+debugger\n"}))
    assert review["ok"]
    parsed = payload(srv.call("tests_parse_log", {"log": "FAILED tests/t.py::test_a - assert 1 == 2\n== 1 failed in 0.1s ==\n"}))
    assert parsed["failures"][0]["test_id"] == "tests/t.py::test_a"
    other = srv.call("codemap_overview", {"repo": str(root / "app")})
    assert payload(other)["files"] == 1


def test_instructions_include_memory(make_repo, make_app):
    root = make_repo({"a.py": "def f():\n    pass\n"})
    app = make_app(root)
    app.memory.add(app.repo({}), {"kind": "convention", "title": "Use tabs nowhere", "body": "Four spaces everywhere."})
    init = Server(app).handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert "Use tabs nowhere" in init["result"]["instructions"]
    quiet = make_app(root, DAP_MEMORY_IN_INSTRUCTIONS="0")
    text = Server(quiet).handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})["result"]["instructions"]
    assert "Use tabs nowhere" not in text and "memory_summary" in text


def test_instructions_when_cwd_missing(make_app, tmp_path):
    app = make_app(tmp_path / "does-not-exist")
    text = Server(app).handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})["result"]["instructions"]
    assert "项目记忆未加载" in text


def test_real_stdio_with_mcp_sdk(make_repo, tmp_path):
    pytest.importorskip("mcp")
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    root = make_repo({"m.py": "def alpha():\n    return beta()\n\ndef beta():\n    return 0\n"})
    env = {"PATH": os.environ.get("PATH", ""), "DAP_DATA_DIR": str(tmp_path / "data"), "DAP_REPO": str(root),
           "DAP_OFFLINE": "1", "GIT_CONFIG_GLOBAL": os.environ["GIT_CONFIG_GLOBAL"], "GIT_CONFIG_NOSYSTEM": "1"}
    params = StdioServerParameters(command=sys.executable, args=["-m", "dev_agent_plugins", "mcp"], env=env)

    async def run():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                listed = await session.list_tools()
                calls = await session.call_tool("codemap_who_calls", {"name": "beta"})
                offline = await session.call_tool("deps_outdated", {})
                return init, listed, calls, offline

    init, listed, calls, offline = asyncio.run(run())

    def is_error(result) -> bool:  # SDK 1.x 用 isError，新版用 is_error
        return bool(getattr(result, "is_error", None) or getattr(result, "isError", None))

    assert len(listed.tools) == 29 and "项目记忆" in (init.instructions or "")
    assert not is_error(calls) and json.loads(calls.content[0].text)["caller_functions"] == ["m.py::alpha"]
    assert is_error(offline)  # 没有依赖清单 → 清楚的错误
