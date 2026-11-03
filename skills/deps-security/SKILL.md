---
name: deps-security
description: 「依赖与安全」：用户问「依赖有没有漏洞」「哪些包该升级」「许可证有没有问题」「检查一下依赖」时使用。解析 pyproject / requirements / uv.lock / package.json / package-lock，查询 OSV 漏洞、许可证、过时程度并给出升级建议。联网操作是显式的，离线时明确报错。需要 dev_agent MCP 服务。
---

# 依赖与安全

这个技能依赖 MCP 服务 `dev_agent`（命令 `dev-agent-plugins mcp`）。工具名在不同宿主里前缀不同：
DSH 是 `mcp__dev_agent__<工具>`，Claude Code 是 `mcp__plugin_dev-agent-plugins_dev-agent__<工具>`
（或 `mcp__dev-agent__<工具>`），Codex 直接显示短名。下文只写工具的短名。所有工具都接受可选的 `repo`（默认当前项目目录）。

## 工具

- `deps_list`（不联网）：列出依赖、来源文件、是否开发依赖、锁定版本；没能解析的行在 `unparsed` 里。
- `deps_audit`（联网：api.osv.dev，许可证查 PyPI / npm）：已知漏洞（严重度、CVE、修复版本）和直接依赖的许可证分类
  （permissive / weak-copyleft / copyleft / other / unknown）。只有精确版本（锁文件或 `==`）的包能查漏洞，其余列在 `skipped`，要说明给用户。
- `deps_outdated`（联网：PyPI / npm）：最新版本、落后程度（major / minor / patch）、最新版发布于多久前（超过 2 年视为可能停更）、是否已弃用。
- `deps_upgrade_plan`（联网）：综合以上，按优先级给出升级建议和命令（uv / pip / npm）。**不修改任何文件**；要升级时按计划改，并用 `tests_run` 验证。

## 规则

- 联网前告诉用户要访问哪些服务。`DAP_OFFLINE=1` 或网络不通时工具直接报错（说明是哪个主机），不要假装查过。
- major 升级可能有破坏性变化：建议先读 changelog，单独一步做，配合 `plan_checkpoint`。
