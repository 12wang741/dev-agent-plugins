---
name: task-plan
description: 「任务计划与检查点」：用户给出需要多步完成的开发任务（重构、加功能、迁移）、说「一步步来」「每步跑测试」「出错能回退」、或要继续上次没做完的任务时使用。计划持久化，每完成一步跑测试并在工作分支上提交 git 检查点，可回滚、可续做。需要 dev_agent MCP 服务。
---

# 任务计划与检查点

这个技能依赖 MCP 服务 `dev_agent`（命令 `dev-agent-plugins mcp`）。工具名在不同宿主里前缀不同：
DSH 是 `mcp__dev_agent__<工具>`，Claude Code 是 `mcp__plugin_dev-agent-plugins_dev-agent__<工具>`
（或 `mcp__dev-agent__<工具>`），Codex 直接显示短名。下文只写工具的短名。所有工具都接受可选的 `repo`（默认当前项目目录）。

## 流程

1. **开始**：`plan_create`（`title`、`steps`，可选 `goal`、`test_command`）。要求工作区干净；会从当前 HEAD 新建分支
   `dap/<slug>-<id>` 并切过去。不传 `test_command` 时用 `DAP_TEST_COMMAND` 或自动识别；项目没有测试就传 `"none"`。
   工作区不干净返回 ok=false：把情况告诉用户，由用户决定提交还是 stash，**不要替用户处理他们的改动**。
2. **每一步**：`plan_step_start` → 改代码 → `plan_checkpoint`。检查点会先跑测试，测试不过**不提交**并返回失败详情
   （与 `tests_run` 同格式）；修好再调用。确实要带着失败提交（例如这一步本来就是先写失败测试）时才用 `allow_failing_tests: true`，并说明原因。
   改动里有疑似密钥时拒绝提交。
3. **出错**：`plan_rollback`（`to_step`，0 = 计划开始时）。会先建备份分支 `dap-backup/…`；有未提交改动时需要
   `discard_uncommitted: true`（先 stash，不会直接丢）。回滚后告诉用户备份分支名。
4. **中断后**：`plan_resume` 切回工作分支，告诉你上次检查点后的未提交改动和下一步。
5. **调整**：`plan_revise`（add / skip / edit）。
6. **结束**：`plan_close`（completed / abandoned）。工作分支原样保留，**不合并、不推送**；把返回的合并命令给用户，由用户决定。

## 规则

- 只在计划的工作分支上提交；从不 force push、不改写用户已有的提交。git hooks 照常执行，hook 失败就如实报告。
- 每个检查点提交一个步骤，提交信息形如 `dap: step 2: …`。
