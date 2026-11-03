---
name: project-memory
description: 「项目记忆」：开始在一个项目里工作、用户说「记住」「以后都这样」「我们约定」「为什么当初这样做」、或踩坑解决后使用。记录项目约定（convention）、带原因的决定（decision）和踩过的坑（pitfall），写入时去重，引用的文件 / 符号消失时自动标记过期。需要 dev_agent MCP 服务。
---

# 项目记忆

这个技能依赖 MCP 服务 `dev_agent`（命令 `dev-agent-plugins mcp`）。工具名在不同宿主里前缀不同：
DSH 是 `mcp__dev_agent__<工具>`，Claude Code 是 `mcp__plugin_dev-agent-plugins_dev-agent__<工具>`
（或 `mcp__dev-agent__<工具>`），Codex 直接显示短名。下文只写工具的短名。所有工具都接受可选的 `repo`（默认当前项目目录）。

## 什么时候读

- 会话开始：DSH 会把摘要放进系统提示（MCP instructions）；系统提示里没有「## 项目记忆」时，先调用 `memory_summary`。
- 改某个模块、选库、写测试、处理构建 / 部署之前：`memory_search`（关键词，中英文都行），遵守查到的约定。

## 什么时候写（`memory_add`）

- **convention**：用户明确说的规矩，或从代码里确认的一致做法（命名、目录、错误处理、测试方式）。
- **decision**：做了有取舍的选择，`rationale` 必填，写清为什么和放弃了什么。
- **pitfall**：花了时间才解决的问题，写清症状、原因和正确做法。
- 尽量带 `refs`（相关文件，可加 `symbol` 如 `Parser.parse`）。引用的文件或符号以后消失，条目会被标记为过期，而不是悄悄失效。
- 一条只记一件事，正文写成以后能直接照做的句子。**不要写密钥、令牌、密码**（会被拒绝）。

## 返回 ok=false 时

- `duplicate_of`：已有同类相似条目。看那一条，需要补充就 `memory_update` 它，不要再加一条。
- 引用不存在 / 参数不合格：按 `detail` 改了再试。

## 过期条目

`memory_check`（摘要时也会自动跑）只会把条目标成 stale 并写明原因，**不会改正文**。看到过期条目：
核对代码 → 仍然成立就 `memory_update`（修正 refs，或 `status: "active"`）；不再成立就 `memory_delete`。不要替用户猜。
