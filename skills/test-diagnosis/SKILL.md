---
name: test-diagnosis
description: 「测试与 CI 诊断」：用户说「跑一下测试」「测试挂了」「CI 红了」「看看这个报错」或贴出测试 / CI 日志时使用。运行 pytest / jest / vitest 并读取结构化报告，或解析日志（含 GitHub Actions），给出测试 id、文件:行、错误、简短堆栈和原因提示。需要 dev_agent MCP 服务。
---

# 测试与 CI 诊断

这个技能依赖 MCP 服务 `dev_agent`（命令 `dev-agent-plugins mcp`）。工具名在不同宿主里前缀不同：
DSH 是 `mcp__dev_agent__<工具>`，Claude Code 是 `mcp__plugin_dev-agent-plugins_dev-agent__<工具>`
（或 `mcp__dev-agent__<工具>`），Codex 直接显示短名。下文只写工具的短名。所有工具都接受可选的 `repo`（默认当前项目目录）。

## 工具

- `tests_run`：运行测试（`command` 默认 `DAP_TEST_COMMAND` 或自动识别；`paths` 只跑部分；`timeout` 秒）。
  会给 pytest 加 `--junitxml`、给 jest 加 `--json`、给 vitest 加 json reporter，从报告读结果。
  没生成报告（命令不对、收集阶段就崩了）时返回 ok=false 和输出末尾，照实说明，不要猜结果。
- `tests_parse_log`：用户贴的日志或保存的 CI 日志。`framework` 默认自动识别；认不出时 `generic` 只摘出错误行（结果里会标明）。
- `ci_failures`：用 `gh` 取最近一次失败的 GitHub Actions 运行（或指定 `run_id` / `branch`）的失败日志并解析。需要本机 gh 已登录；
  没装或没登录会返回错误，告诉用户怎么做（`gh auth login`），不要绕过。

## 怎么用结果

每条失败有 `test_id`、`file`、`line`、`error_type`、`message`、`traceback`（已截短）和 `hints`。hints 是基于规则的线索（导入错误、
语法、快照、超时、网络、fixture、空值、断言差异、环境 / 权限，以及失败位置是否在本次改动的文件里等），不是结论：先读对应源码和测试再下判断。
修复后只重跑失败的测试（`paths`），全部通过后再跑一次全量。
