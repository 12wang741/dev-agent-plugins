# DSH 适配

这是一个**配置型 bundle**（与 DSH 自带模板 `templates/mcp/` 同格式）：`package.json` 声明
`dsh.bundle.patch`，`cordis.patch.yml` 插入内置的 `@deepseek-ai/dsh-mcp-client`，用 stdio 启动
`dev-agent-plugins mcp`。没有 JS 入口文件。

## 安装

```bash
# 1. 安装 Python 包（让 dev-agent-plugins 出现在 PATH 上）
uv tool install git+https://github.com/12wang741/dev-agent-plugins.git   # 或 pipx install / pip install -e .

# 2. 安装 bundle（在本仓库根目录）
dsh plugin --profile dev add ./adapters/dsh   # dsh 0.2.1-rc.5 要求 --profile；profile 不存在时会新建

# 3. 安装技能（DSH 与 Codex 共用 ~/.agents/skills）
dev-agent-plugins install-skills

# 4. 检查
dsh --profile dev --dump-config | grep -A20 dev-agent-plugins-mcp

# 5. 使用
dsh --profile dev
```

工具名形如 `mcp__dev_agent__memory_search`、`mcp__dev_agent__plan_checkpoint`（完整列表见根目录 README）。
技能：`project-memory`、`codebase-map`、`task-plan`、`test-diagnosis`、`pr-review`、`deps-security`。

## 会话开始注入项目记忆

DSH 会把 MCP 服务 `initialize` 返回的 `instructions` 放进系统提示。本服务的 instructions 末尾附带当前项目的记忆摘要
（约定 / 坑 / 决定，最多约 6000 字符，先做过期检查）。不想注入时设 `DAP_MEMORY_IN_INSTRUCTIONS=0`。

服务的工作目录是启动 DSH 的目录；在哪个项目里启动 DSH，默认就操作哪个项目（每个工具也可以传 `repo` 指定）。

## 环境变量

`cordis.patch.yml` 用 `!!js process.env.X ?? ''` 显式转交（启动 DSH 前在 shell 里设置；空值表示用默认）：

| 变量 | 含义 | 默认 |
| --- | --- | --- |
| `DAP_DATA_DIR` | 数据目录（记忆、索引缓存、计划、审查报告） | `~/.dev-agent-plugins` |
| `DAP_REPO` | 默认仓库目录 | 服务工作目录 |
| `DAP_TEST_COMMAND` | 默认测试命令 | 自动识别 |
| `DAP_OFFLINE` | `1` 时依赖相关的联网工具直接报错 | `0` |
| `DAP_MEMORY_IN_INSTRUCTIONS` | 是否把记忆摘要放进 instructions | `1` |

`ci_failures` 和 `review_diff pr=…` 调用本机 `gh`，用的是 gh 自己保存的登录（`gh auth login`），不需要转交令牌。
