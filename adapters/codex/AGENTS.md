<!-- 把下面这一节合并进项目的 AGENTS.md（或 ~/.codex/AGENTS.md）。 -->

## 开发辅助工具（dev_agent MCP）

本环境接入了 MCP 服务 `dev_agent`（`dev-agent-plugins mcp`）。所有工具都接受可选的 `repo`（默认当前项目）。

1. **会话开始**先调用 `memory_summary`，遵守里面的项目约定，避开记录过的坑。改某个模块前用 `memory_search` 查一下。
2. 发现项目约定、做出有取舍的决定（写清 `rationale`）或踩坑解决后，用 `memory_add` 记下来并带上 `refs`。
   返回 `duplicate_of` 时改用 `memory_update`；过期（stale）条目核对代码后更新或删除，不要猜。
3. 陌生代码先 `codemap_overview`；修改公共函数前用 `codemap_impact` 看调用方和测试。
4. 多步骤任务用 `plan_create` 建计划（会开工作分支 `dap/…`）；每完成一步调用 `plan_checkpoint`（先跑测试，不过不提交）；
   出错用 `plan_rollback`；结束用 `plan_close`，**不要自己合并或推送**。
5. 测试失败用 `tests_run` / `tests_parse_log`，CI 失败用 `ci_failures`；hints 是线索，读源码确认后再改。
6. 审查改动：`review_diff` → 逐项评语 → `review_report`（报告只存本地）。
7. 依赖检查（`deps_audit` / `deps_outdated` / `deps_upgrade_plan`）需要联网，先告诉用户；这些工具不修改文件。
8. 工具返回 `ok: false` 表示需要你按 `detail` 改正后重试，不要绕过。
