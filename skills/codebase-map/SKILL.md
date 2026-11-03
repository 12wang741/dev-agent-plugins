---
name: codebase-map
description: 「代码库地图」：刚接触一个仓库、用户问「这个函数在哪」「谁调用了它」「改这里会影响什么」、或修改公共函数 / 类之前使用。基于 tree-sitter 解析 Python 与 JS/TS，按文件哈希增量缓存。需要 dev_agent MCP 服务。
---

# 代码库地图

这个技能依赖 MCP 服务 `dev_agent`（命令 `dev-agent-plugins mcp`）。工具名在不同宿主里前缀不同：
DSH 是 `mcp__dev_agent__<工具>`，Claude Code 是 `mcp__plugin_dev-agent-plugins_dev-agent__<工具>`
（或 `mcp__dev-agent__<工具>`），Codex 直接显示短名。下文只写工具的短名。所有工具都接受可选的 `repo`（默认当前项目目录）。

## 工具

- `codemap_overview`：目录分布、被调用最多的符号、外部依赖、主要文件大纲。第一次看陌生仓库时用。
- `codemap_find_definition`：按名字找定义；同名多处时用 `Class.method` 限定。
- `codemap_who_calls`：谁调用了它。
- `codemap_impact`：改一个符号或文件前必看——逐层调用方（`depth` 默认 3）、导入它的文件、相关测试。
  `untested: true` 表示没找到覆盖它的测试：先补测试或在计划里说明风险。
- `codemap_file`：单个文件的符号（带行号、签名）和导入。

## 精度

调用关系按**名字**匹配（不做类型推断），结果里的 `precision` 有说明：同名函数会被合并、动态调用（getattr、字符串分派、依赖注入）
找不到。把结果当作线索，关键结论用阅读源码确认。只支持 Python、JavaScript、TypeScript（含 JSX/TSX）；大于 1 MB 的文件跳过。
