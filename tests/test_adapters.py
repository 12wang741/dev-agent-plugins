"""各宿主适配文件的静态检查（不需要安装 DSH / Claude / Codex）。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from dev_agent_plugins.config import ENV_KEYS, load_settings
from dev_agent_plugins.mcp_server import tool_table
from dev_agent_plugins.registry import build_app

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ["project-memory", "codebase-map", "task-plan", "test-diagnosis", "pr-review", "deps-security"]


class _JsLoader(yaml.SafeLoader):
    pass


_JsLoader.add_constructor("tag:yaml.org,2002:js", lambda loader, node: ("js", loader.construct_scalar(node)))


@pytest.fixture(scope="module")
def tool_names(tmp_path_factory):
    settings = load_settings({"DAP_DATA_DIR": str(tmp_path_factory.mktemp("data"))}, ROOT)
    return {row[0] for row in tool_table(build_app(settings))}


def test_dsh_bundle():
    folder = ROOT / "adapters" / "dsh"
    package = json.loads((folder / "package.json").read_text(encoding="utf-8"))
    patch_path = folder / package["dsh"]["bundle"]["patch"]
    for name in package["files"]:
        if "*" not in name:
            assert (folder / name).is_file(), name
    for locale in ("zh", "en"):
        meta = json.loads((folder / "locale" / f"{locale}.json").read_text(encoding="utf-8"))["meta"]
        assert meta["title"] and meta["description"]
    rows = yaml.load(patch_path.read_text(encoding="utf-8"), Loader=_JsLoader)[0]["insert"]
    assert len(rows) == 1 and rows[0]["name"] == "@deepseek-ai/dsh-mcp-client"
    config = rows[0]["config"]
    assert config["serverName"] == "dev_agent" and config["transport"] == "stdio"
    assert config["command"] == "dev-agent-plugins" and config["args"] == ["mcp"]
    assert config["cwd"] == ("js", "process.cwd()")
    assert set(config["env"]) == set(ENV_KEYS)
    assert all(v[0] == "js" and "process.env." in v[1] for v in config["env"].values())


def test_claude_plugin(tool_names):
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    assert market["plugins"][0]["name"] == plugin["name"] and market["plugins"][0]["source"] == "./"
    server = json.loads((ROOT / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["dev-agent"]
    assert "${CLAUDE_PLUGIN_ROOT}" in server["args"] and server["args"][-2:] == ["dev-agent-plugins", "mcp"]
    agent = (ROOT / "agents" / "pr-reviewer.md").read_text(encoding="utf-8")
    front = yaml.safe_load(agent.split("---")[1])
    prefix = f"mcp__plugin_{plugin['name']}_dev-agent__"
    mcp_tools = [t.strip()[len(prefix):] for t in front["tools"].split(",") if t.strip().startswith("mcp__")]
    assert mcp_tools and set(mcp_tools) <= tool_names
    assert all(t.strip().startswith(prefix) for t in front["tools"].split(",") if t.strip().startswith("mcp__"))


@pytest.mark.parametrize("name", SKILLS)
def test_skill_frontmatter_and_tool_mentions(name, tool_names):
    text = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
    front = yaml.safe_load(text.split("---")[1])
    assert front["name"] == name and len(front["description"]) > 20
    mentioned = set(re.findall(r"`([a-z]+_[a-z_]+)`", text))
    tool_like = {m for m in mentioned if m.split("_")[0] in {"memory", "codemap", "plan", "tests", "ci", "review", "deps"}}
    assert tool_like and tool_like <= tool_names, tool_like - tool_names


def test_skills_in_sync():
    result = subprocess.run([sys.executable, str(ROOT / "scripts" / "sync_skills.py"), "--check"],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_codex_config(tool_names):
    server = tomllib.loads((ROOT / "adapters" / "codex" / "config.toml").read_text(encoding="utf-8"))["mcp_servers"]["dev_agent"]
    assert server["command"] == "dev-agent-plugins" and server["args"] == ["mcp"]
    assert set(server["env_vars"]) == set(ENV_KEYS)
    text = (ROOT / "adapters" / "codex" / "AGENTS.md").read_text(encoding="utf-8")
    mentioned = set(re.findall(r"`([a-z]+_[a-z_]+)`", text))
    assert {"memory_summary", "plan_checkpoint", "review_report", "deps_audit"} <= mentioned <= tool_names | {"rationale", "duplicate_of", "dev_agent"}


def test_no_workflows_and_no_secrets_committed():
    assert not (ROOT / ".github" / "workflows").exists()
    from dev_agent_plugins.secrets_scan import scan
    tracked = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, capture_output=True, text=True,
                             check=True).stdout.split()
    hits = []
    for rel in tracked:
        path = ROOT / rel
        if rel.startswith("tests/") or path.suffix not in {".py", ".md", ".json", ".toml", ".yml", ".txt"}:
            continue
        hits += [(rel, h.rule) for line in path.read_text(encoding="utf-8").splitlines() for h in scan(line)]
    assert hits == []
