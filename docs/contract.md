# 插件合约

六个插件共用一个 Python 核心库 `dev_agent_plugins`。宿主（DSH / Claude Code / Codex / 其他 MCP 客户端）只通过
MCP 工具或 `ports.py` 的两个 Protocol 与它交互。

## 端口（`ports.py`）

| Protocol | 方法 | 默认实现 | 用途 |
| --- | --- | --- | --- |
| `StateStore` | `load(key) -> dict \| None`、`save(key, dict)` | `stores.JsonFileStore(root)`：`<root>/<key>.json`，原子写 | 所有持久状态 |
| `HttpClient` | `get_json(url)`、`post_json(url, payload)` | `deps.net.RequestsHttp(offline)` | OSV / PyPI / npm |

`StateStore` 与 study-agent-plugins 的同名接口签名相同（结构化类型，两个包互不依赖），宿主可以给两套插件同一种存储实现。
命名空间靠**不同的 store 实例**隔开（`registry.NAMESPACES`），默认是数据目录下的子目录：

| 命名空间 | 键 | 内容 |
| --- | --- | --- |
| `project-memory/` | `pm-<repo_id>` | `{"entries": [...]}` 项目记忆 |
| `codemap/` | `codemap-<repo_id>` | `{"version", "files": {path: {sha1, lang, symbols, calls, imports}}}` 解析缓存 |
| `taskplans/` | `tp-<repo_id>` | `{"plans": {id: plan}, "active": id 或 ""}` |
| `reviews/` | `review-<r-xxxxxxxx>` | 审查会话；报告写到 `reviews/reports/<id>.md` 和 `.json` |

`repo_id` = 仓库目录名 + sha1(origin 地址 或 仓库绝对路径) 前 10 位，所以同一仓库的不同克隆共用项目记忆。
学习记忆（study-agent-plugins）用自己的数据目录和键前缀，与这里不重叠。

`build_app(settings, stores={命名空间: StateStore}, http=HttpClient)` 可以替换任意一个。

## 配置（环境变量，`config.load_settings` 只读一次）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DAP_DATA_DIR` | `~/.dev-agent-plugins` | 数据目录 |
| `DAP_REPO` | 进程工作目录 | 工具不传 `repo` 时操作的目录 |
| `DAP_TEST_COMMAND` | 空（自动识别） | 默认测试命令 |
| `DAP_OFFLINE` | `0` | `1` 时联网工具直接报错 |
| `DAP_MEMORY_IN_INSTRUCTIONS` | `1` | 把记忆摘要放进 MCP `initialize.instructions` |

布尔值只接受 `1/0/true/false/yes/no/on/off`，其他值启动时报错。

## 错误约定

- **唯一的错误边界**在 `mcp_server.Server.call`（命令行是 `cli.main`）。工具内部不吞异常、不层层兜底。
- `PluginError`（参数不合法、目录不是 git 仓库、git / gh 失败、网络不可用、离线模式）→ MCP `isError: true`，中文原因。
- 其他异常 → `isError: true`，带异常类型，traceback 写到 stderr。
- 模型可以自行纠正的情况不是错误，返回 `{"ok": false, "detail": "…"}`：重复的记忆、引用不存在、测试没过、工作区不干净、
  没生成测试报告、审查评语不完整等。
- 成功结果 `{"ok": true, …}`，大多带 `display`（可直接展示的中文 Markdown）。

## 各插件的不变量

### 项目记忆
- 类型：`convention` / `decision`（`rationale` 必填）/ `pitfall`。标题 2–120 字符，正文 2–2000 字符，最多 10 个 refs、8 个标签。
- 写入前：密钥扫描（命中即拒绝）→ refs 必须存在（文件存在；带 symbol 时该文件里有这个定义）→ 去重（同类同标题或词集
  Jaccard ≥ 0.6 拒绝并返回 `duplicate_of`；≥ 0.35 在 `similar` 里提示）。
- 过期检测：`memory_check` / `memory_summary` 时，refs 指向的文件或符号不存在 → `status: stale` + `stale_reason`。
  **从不改写正文，也不自动恢复**；`stale` 列表里每条带 `now_resolves`（引用又能找到了），由模型核对后 `memory_update`。
- 检索：BM25（英文按词并拆 camelCase / snake_case，中文按字二元组），默认只搜 active。

### 代码库地图
- tree-sitter：Python、JavaScript、TypeScript、TSX（`.py .js .jsx .mjs .cjs .ts .tsx .mts .cts`）。
- 文件来自 `git ls-files`（含未跟踪但未忽略的文件）；非 git 目录遍历时跳过 `.git node_modules .venv` 等。大于 1 MB 跳过。
- 增量：按文件内容 sha1 复用缓存；`EXTRACTOR_VERSION` 变化时整体重建。
- 调用关系按名字匹配，`precision` 字段说明局限。

### 任务计划与检查点
- 同一仓库同时最多一个进行中的计划。创建要求工作区干净，从 HEAD 新建 `dap/<slug>-<id>` 分支。
- 检查点只在工作分支上提交：跑测试（失败默认不提交）→ 扫描改动和未跟踪文件里的密钥 → `git add -A` → `git commit`
  （hooks 照常执行）。提交信息 `dap: step N: <标题>`。
- 回滚：只能回到本计划在当前分支历史里的检查点；先建 `dap-backup/<plan>-<时间>` 分支；有未提交改动时必须
  `discard_uncommitted`，会先 `git stash push -u`；然后 `git reset --hard`。之后的步骤回到 pending。
- 从不 force push、不 rebase、不合并、不删除分支。

### 测试与 CI 诊断
- 结构化报告：pytest `--junitxml`（xunit1，带 file/line），jest `--json --outputFile`，vitest json reporter。没有报告 → `ok: false`。
- 失败记录：`test_id`、`file`、`line`、`error_type`、`message`、`traceback`（≤ 15 行）、`hints`（≤ 3 条规则线索）。
- `ci_failures`：`gh run list --status failure` / `gh run view <id> --log-failed`，去掉时间戳和 `##[group]` 等标记后解析。

### PR 审查
- 检查：规模、文件数、跨目录、改源码没改测试、`.env` 文件、二进制、大文件、依赖清单变化、可执行位变化、密钥、冲突标记、
  调试残留、新增 TODO/FIXME。严重度 blocker / warn / info。
- 清单：R 项（程序化发现按检查分组）+ M1–M7 人工项。报告要求每项都有 verdict，blocker / warn 必须有 comment；
  有 blocker 判为 issue 时不能 approve。只写本地文件，不调用任何发布接口。

### 依赖与安全
- 解析：`pyproject.toml`（project、optional-dependencies、dependency-groups、tool.uv.dev-dependencies、poetry）、
  `requirements*.txt`（跟随 `-r`）、`uv.lock`、`package.json`、`package-lock.json`（v1/v2/v3）。
  解析不了的行（URL、本地路径、选项）放进 `unparsed`；yarn.lock / pnpm-lock / poetry.lock 只提示“不支持”。
- 漏洞：OSV `querybatch` + `vulns/<id>`；只查有精确版本的包，其余在 `skipped`。修复版本 = 比当前版本新的最小修复版本。
- 联网是显式的：只有 `deps_audit` / `deps_outdated` / `deps_upgrade_plan` 访问网络；离线或连接失败直接报错并说明主机。
- 不修改任何文件。
