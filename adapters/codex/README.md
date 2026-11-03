# Codex 适配

1. 安装 Python 包：`uv tool install git+https://github.com/12wang741/dev-agent-plugins.git`（或 `pipx install` / `pip install -e .`）。
2. 把 `config.toml` 的内容追加到 `~/.codex/config.toml`。在项目目录里启动 Codex，服务默认操作该目录的仓库。
3. 安装技能：`dev-agent-plugins install-skills`（复制到 `~/.agents/skills`，Codex 与 DSH 共用）。
4. 把 `AGENTS.md` 那一节合并进项目的 `AGENTS.md` 或 `~/.codex/AGENTS.md`。

Codex 是否把 MCP `instructions` 放进上下文取决于版本，所以 AGENTS.md 里要求会话开始先调用 `memory_summary`。
