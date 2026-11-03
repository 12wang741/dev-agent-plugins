# dev-agent-plugins

面向编码智能体（DSH / Claude Code / Codex）的六个开发辅助插件，通过一个 MCP stdio 服务（`dev_agent`）加配套技能（SKILL.md）提供：

| 插件 | 技能 | 工具 | 说明 |
| --- | --- | --- | --- |
| 项目记忆 | `project-memory` | `memory_summary` `memory_search` `memory_list` `memory_add` `memory_update` `memory_delete` `memory_check` | 记录约定 / 带原因的决定 / 踩过的坑；写入去重；引用的文件或符号变化时**标记过期**，从不静默改写 |
| 代码库地图 | `codebase-map` | `codemap_overview` `codemap_find_definition` `codemap_who_calls` `codemap_impact` `codemap_file` | tree-sitter 解析 Python 与 JS/TS，按文件哈希增量缓存 |
| 任务计划与检查点 | `task-plan` | `plan_create` `plan_status` `plan_resume` `plan_step_start` `plan_checkpoint` `plan_rollback` `plan_revise` `plan_close` | 计划持久化；在工作分支上每步跑测试再提交检查点；回滚前先建备份分支；**从不 force push、不改写用户已有历史** |
| 测试与 CI 诊断 | `test-diagnosis` | `tests_run` `tests_parse_log` `ci_failures` | 运行 pytest / jest / vitest 并读取结构化报告，或解析日志（含 GitHub Actions，经 `gh`） |
| PR 审查 | `pr-review` | `review_diff` `review_report` | 程序化检查（规模、改源码没改测试、密钥、调试残留、TODO、大文件、冲突标记、依赖变化）+ 结构化清单；报告只保存本地 |
| 依赖与安全 | `deps-security` | `deps_list` `deps_audit` `deps_outdated` `deps_upgrade_plan` | 解析 pyproject / requirements / uv.lock / package.json / package-lock；OSV 漏洞、许可证、过时程度、升级建议 |

共 29 个工具、6 个技能。工具输入输出契约见 [docs/contract.md](docs/contract.md)。

## 安装

需要 Python ≥ 3.11 和 git。

```bash
uv tool install git+https://github.com/12wang741/dev-agent-plugins   # 或 pipx install …
dev-agent-plugins validate            # 列出工具和技能
dev-agent-plugins install-skills      # 复制技能到 ~/.agents/skills（--target 改位置，--force 覆盖）
```

### DSH

```bash
dsh plugin --profile dev add ./adapters/dsh   # 之后用 dsh --profile dev 启动
```

`adapters/dsh` 是一个 DSH bundle：通过 `@deepseek-ai/dsh-mcp-client` 以 stdio 启动 `dev-agent-plugins mcp`，工作目录为当前目录，并透传下面的环境变量。详见 [adapters/dsh/README.md](adapters/dsh/README.md)。

### Claude Code

仓库根目录就是一个 Claude Code 插件（`.claude-plugin/`、`.mcp.json`、`skills/`、`agents/pr-reviewer.md`）：

```bash
claude plugin marketplace add 12wang741/dev-agent-plugins
claude plugin install dev-agent-plugins@dev-agent-plugins
```

MCP 服务通过 `uv run --project ${CLAUDE_PLUGIN_ROOT}` 启动，数据放在 `${CLAUDE_PLUGIN_DATA}`。

### Codex

把 [adapters/codex/config.toml](adapters/codex/config.toml) 追加到 `~/.codex/config.toml`，把 [adapters/codex/AGENTS.md](adapters/codex/AGENTS.md) 的内容放进项目或全局 AGENTS.md，再运行 `dev-agent-plugins install-skills`。

## 环境变量

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `DAP_DATA_DIR` | `~/.dev-agent-plugins` | 数据目录（记忆、计划、代码地图缓存、审查报告） |
| `DAP_REPO` | 当前目录 | 默认仓库（工具也可以传 `repo` 参数） |
| `DAP_TEST_COMMAND` | 自动检测 | 测试命令，如 `uv run pytest -q` |
| `DAP_OFFLINE` | `0` | 设为 `1` 时禁止联网，联网工具明确报错 |
| `DAP_MEMORY_IN_INSTRUCTIONS` | `1` | 启动时把项目记忆摘要写进 MCP instructions；`0` 时改为提示先调 `memory_summary` |

布尔值只接受 `1/0/true/false/yes/no/on/off`，其他值启动即报错。

## 数据与隐私

- 所有数据只写本地 `DAP_DATA_DIR`，按仓库分命名空间（仓库 id 来自 git remote，没有 remote 时用路径）。不会写入被管理的仓库，除了任务计划在**工作分支**上做的提交。
- 记忆写入和审查时会扫描常见密钥格式；疑似密钥的内容拒绝写入记忆。
- 只有 `deps_audit` / `deps_outdated` / `deps_upgrade_plan` 联网（api.osv.dev、pypi.org、registry.npmjs.org），只发送包名和版本；`ci_failures` 和 `review_diff pr=…` 通过本机 `gh` 访问 GitHub。离线或网络失败时直接报错，不会悄悄返回空结果。

## 开发

```bash
uv venv && uv pip install -e '.[test]'
.venv/bin/python -m pytest -q        # 全部离线：网络用假对象，git 用临时仓库
python scripts/sync_skills.py        # skills/ → 包内技能副本（--check 只检查）
```

错误处理：每次工具调用只有一个错误边界——可预期的问题（参数错、找不到仓库、离线等）返回中文 `isError` 结果；意外异常返回「内部错误」并把堆栈写到 stderr。模型可以自行纠正的情况返回 `{"ok": false, "detail": …}`。

## 许可证

MIT
