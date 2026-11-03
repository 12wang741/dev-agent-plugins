---
name: pr-review
description: 「PR 审查」：用户说「review 一下」「帮我看看这个 PR / 这些改动」「提交前检查一下」时使用。先跑程序化检查（规模、改了源码没改测试、密钥、调试残留、TODO、大文件、冲突标记、依赖变化），再按结构化清单逐项写评语，生成本地 Markdown 报告。需要 dev_agent MCP 服务。
---

# PR 审查

这个技能依赖 MCP 服务 `dev_agent`（命令 `dev-agent-plugins mcp`）。工具名在不同宿主里前缀不同：
DSH 是 `mcp__dev_agent__<工具>`，Claude Code 是 `mcp__plugin_dev-agent-plugins_dev-agent__<工具>`
（或 `mcp__dev-agent__<工具>`），Codex 直接显示短名。下文只写工具的短名。所有工具都接受可选的 `repo`（默认当前项目目录）。

## 流程

1. `review_diff`，改动来源三选一：
   - `pr`：PR 编号或链接（通过 `gh pr diff`，需要 gh 已登录）；
   - `base` / `head`：比较分支（默认 `origin/HEAD...HEAD`，取 merge-base），`include_uncommitted: true` 包含工作区改动和未跟踪文件；
   - `diff`：直接给 diff 文本。
2. 阅读 diff 和返回的清单。R 开头的是程序化发现（带证据和严重度 blocker / warn / info），M 开头的是人工检查项
   （正确性、错误处理、测试质量、接口兼容、安全、性能、可读性）。用 `codemap_impact` 看改动的函数影响到哪里。
3. `review_report`：**每一项**都给 `verdict`（ok / issue / question / na）；blocker、warn 项必须写 `comment` 说明理由；
   整体 `verdict` 为 approve / request_changes / comment。有 blocker 被判为 issue 时不能 approve。
4. 把报告路径和要点告诉用户。

## 规则

- 报告只保存在本地数据目录，**不会发到 GitHub**。用户要求发评论时，把内容给用户确认后再由用户决定怎么发。
- 程序化检查是启发式的：误报就标 `na` 并说明，不要为了“通过”而忽略真问题。
