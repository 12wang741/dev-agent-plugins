from __future__ import annotations

import pytest
from conftest import commit_all, resolve_repo, write

from dev_agent_plugins.codemap.parser import extract
from dev_agent_plugins.errors import PluginError

FILES = {
    "src/pkg/__init__.py": "",
    "src/pkg/core.py": (
        "import os\nfrom .util import helper\n\n"
        "class Engine:\n    def run(self, x: int) -> int:\n        return helper(x)\n\n"
        "def start():\n    return Engine().run(1)\n"
    ),
    "src/pkg/util.py": "def helper(x):\n    return x + 1\n",
    "src/pkg/cli.py": "from pkg.core import start\n\ndef main():\n    start()\n",
    "tests/test_core.py": "from pkg.core import Engine\n\ndef test_run():\n    assert Engine().run(1) == 2\n",
    "web/api.ts": (
        "import { format } from './format';\n"
        "export interface User { name: string }\n"
        "export function greet(u: User): string { return format(u.name); }\n"
        "export class Client { fetchUser(id: number) { return greet({ name: String(id) }); } }\n"
    ),
    "web/format.ts": "export const format = (s: string) => s.trim();\n",
    "web/app.jsx": "import { greet } from './api';\nexport default function App() { return <div>{greet({name: 'x'})}</div>; }\n",
    "notes.txt": "not code\n",
}


@pytest.fixture
def ctx(make_repo, make_app):
    root = make_repo(FILES)
    app = make_app(root)
    return root, app, resolve_repo(root)


def test_extract_python_and_typescript():
    py = extract(FILES["src/pkg/core.py"].encode(), "python")
    assert {s["qualname"] for s in py["symbols"]} >= {"Engine", "Engine.run", "start"}
    run = next(s for s in py["symbols"] if s["qualname"] == "Engine.run")
    assert run["kind"] == "method" and run["line"] == 5 and "x: int" in run["signature"]
    assert any(c["name"] == "helper" for c in py["calls"])
    ts = extract(FILES["web/api.ts"].encode(), "typescript")
    kinds = {s["qualname"]: s["kind"] for s in ts["symbols"]}
    assert kinds["User"] == "interface" and kinds["greet"] == "function" and kinds["Client.fetchUser"] == "method"
    assert [i["module"] for i in ts["imports"]] == ["./format"]
    arrow = extract(FILES["web/format.ts"].encode(), "typescript")
    assert arrow["symbols"][0]["name"] == "format"


def test_find_definition_and_who_calls(ctx):
    _root, app, repo = ctx
    found = app.codemap.find_definition(repo, "Engine.run")
    assert found["count"] == 1 and found["definitions"][0]["path"] == "src/pkg/core.py"
    calls = app.codemap.who_calls(repo, "greet")
    assert set(calls["caller_functions"]) == {"web/api.ts::Client.fetchUser", "web/app.jsx::App"}
    assert "precision" in calls


def test_impact_symbol_and_file(ctx):
    _root, app, repo = ctx
    impact = app.codemap.impact(repo, "helper", depth=3)
    flat = [row["caller"] for level in impact["callers_by_depth"] for row in level]
    assert flat[0] == "src/pkg/core.py::Engine.run"
    assert "tests/test_core.py::test_run" in flat and "src/pkg/core.py::start" in flat
    assert impact["untested"] is False and "tests/test_core.py" in impact["tests"]
    assert impact["importers"] == ["src/pkg/core.py"]  # 相对导入 from .util
    by_file = app.codemap.impact(repo, "web/format.ts")
    assert by_file["kind"] == "file" and by_file["importers"] == ["web/api.ts"] and by_file["untested"] is True
    with pytest.raises(PluginError):
        app.codemap.impact(repo, "does_not_exist")


def test_incremental_cache(ctx):
    root, app, repo = ctx
    _index, first = app.codemap.refresh(repo)
    assert first["parsed"] == 8 and first["reused"] == 0
    _index, second = app.codemap.refresh(repo)
    assert second["parsed"] == 0 and second["reused"] == 8
    write(root, {"src/pkg/util.py": "def helper(x):\n    return x + 2\n\ndef extra():\n    pass\n"})
    (root / "web/format.ts").unlink()
    commit_all(root)
    _index, third = app.codemap.refresh(repo)
    assert third == {"parsed": 1, "reused": 6, "removed": 1, "skipped_large": 0}
    assert app.codemap.find_definition(repo, "extra")["count"] == 1


def test_overview_and_outline(ctx):
    _root, app, repo = ctx
    overview = app.codemap.overview(repo)
    assert overview["files"] == 8 and set(overview["languages"]) == {"python", "typescript", "javascript"}
    assert "# 代码库地图" in overview["markdown"] and "os×1" in overview["markdown"]
    outline = app.codemap.file_outline(repo, "src/pkg/core.py")
    assert [s["qualname"] for s in outline["symbols"]] == ["Engine", "Engine.run", "start"]
    with pytest.raises(PluginError):
        app.codemap.file_outline(repo, "notes.txt")
    with pytest.raises(PluginError):
        app.codemap.file_outline(repo, "../etc/passwd")


def test_untracked_and_ignored_files(ctx):
    root, app, repo = ctx
    write(root, {".gitignore": "build/\n", "build/gen.py": "def generated():\n    pass\n", "new_mod.py": "def fresh():\n    pass\n"})
    assert app.codemap.find_definition(repo, "fresh")["count"] == 1
    assert app.codemap.find_definition(repo, "generated")["count"] == 0


def test_non_git_directory(make_app, tmp_path):
    folder = tmp_path / "plain"
    write(folder, {"a.py": "def alpha():\n    beta()\n\ndef beta():\n    pass\n", "node_modules/x/index.js": "function hidden() {}\n"})
    app = make_app(folder)
    repo = resolve_repo(folder)
    assert repo.is_git is False
    assert app.codemap.who_calls(repo, "beta")["caller_functions"] == ["a.py::alpha"]
    assert app.codemap.find_definition(repo, "hidden")["count"] == 0
