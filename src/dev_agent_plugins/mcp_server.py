"""MCP stdio 服务（JSON-RPC 2.0，每行一条消息）。

这是唯一的错误边界：工具里抛出的 :class:`PluginError`（参数不合法、git 失败、网络不可用……）变成
``isError`` 结果，原因是中文；其他异常同样以 ``isError`` 返回（带异常类型），并把 traceback 打到 stderr。
模型可以自行纠正的情况（重复的记忆、测试没过、工作区不干净）不是错误，返回 ``{"ok": false, "detail": ...}``。

工具（名字符合 ``^[a-zA-Z0-9_-]{1,64}$``，DSH 里显示为 ``mcp__dev_agent__<工具名>``），每个工具都接受可选的 ``repo``
（仓库内任意目录；默认 DAP_REPO 或服务启动时的工作目录）：

- 项目记忆：memory_summary / search / list / add / update / delete / check
- 代码库地图：codemap_overview / find_definition / who_calls / impact / file
- 任务计划与检查点：plan_create / status / resume / step_start / checkpoint / rollback / revise / close
- 测试与 CI 诊断：tests_run / tests_parse_log / ci_failures
- PR 审查：review_diff / review_report
- 依赖与安全：deps_list / deps_audit / deps_outdated / deps_upgrade_plan
"""

from __future__ import annotations

import json
import re
import sys
import traceback
from collections.abc import Callable
from typing import Any, TextIO

from dev_agent_plugins import __version__
from dev_agent_plugins.errors import PluginError
from dev_agent_plugins.registry import App
from dev_agent_plugins.testdiag.runner import (
    ci_failures,
    detect_command,
    diagnose_log,
    run_tests,
)

PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
DEFAULT_PROTOCOL = "2025-06-18"
TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
MAX_LOG_CHARS = 2_000_000
INSTRUCTION_MEMORY_CHARS = 6000

Handler = Callable[[App, dict[str, Any]], Any]

BASE_INSTRUCTIONS = (
    "开发辅助插件（dev_agent）：项目记忆、代码库地图、任务计划与 git 检查点、测试与 CI 诊断、PR 审查、依赖与安全。\n"
    "- 动手改代码前：用 memory_search 查项目约定 / 踩过的坑；不熟悉的代码先 codemap_overview，改函数前用 codemap_impact 看影响面。\n"
    "- 发现项目约定、做出有取舍的决定（写清原因）或踩坑后：memory_add 记下来，引用相关文件 / 符号（refs），以便代码变化时自动标记过期。\n"
    "- 多步骤任务：plan_create 建计划（会开工作分支），每完成一步 plan_checkpoint（先跑测试再提交），出错 plan_rollback，中断后 plan_resume。\n"
    "- 测试失败：tests_run 或 tests_parse_log 得到结构化失败；CI 红了用 ci_failures。\n"
    "- 审查改动：review_diff → 逐条评语 → review_report（只保存本地，不发到 GitHub）。依赖检查：deps_audit / deps_outdated（需要网络）。\n"
    "- 结果里的 display 字段可以直接展示给用户。"
)

_REPO = {"type": "string", "description": "仓库内任意目录（可选，默认当前项目）"}


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": {**properties, "repo": _REPO}, "required": required, "additionalProperties": False}


def _str(args: dict[str, Any], key: str, default: str | None = None) -> str:
    value = args.get(key, default)
    if not isinstance(value, str):
        raise PluginError(f"参数 {key} 需要是字符串。")
    return value


def _int(args: dict[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = args.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise PluginError(f"参数 {key} 需要是 {low}–{high} 的整数。")
    return value


def _bool(args: dict[str, Any], key: str, default: bool = False) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise PluginError(f"参数 {key} 需要是 true / false。")
    return value


def _list(args: dict[str, Any], key: str, default: list[Any] | None = None) -> list[Any]:
    value = args.get(key, default if default is not None else [])
    if not isinstance(value, list):
        raise PluginError(f"参数 {key} 需要是数组。")
    return value


_KIND = {"type": "string", "enum": ["convention", "decision", "pitfall"],
         "description": "convention 约定 / decision 决定（必须写 rationale）/ pitfall 踩过的坑"}
_REFS = {"type": "array", "maxItems": 10, "description": "相关文件 / 符号；之后它们消失时条目会被标记为过期",
         "items": {"type": "object", "additionalProperties": False, "required": ["path"],
                   "properties": {"path": {"type": "string", "description": "仓库内相对路径"},
                                  "symbol": {"type": "string", "description": "可选：函数 / 类名，可写 Class.method"}}}}
_TAGS = {"type": "array", "items": {"type": "string", "maxLength": 30}, "maxItems": 8}
_ENTRY_ID = {"type": "string", "pattern": "^m-[0-9a-f]{8}$"}
_PLAN = {"type": "string", "description": "计划 id（可选，默认进行中的计划）"}
_STEP = {"type": "integer", "minimum": 0, "description": "步骤编号（plan_status 里的 id）"}
_DEV = {"type": "boolean", "description": "是否包含开发依赖（默认 true）"}


def _memory_payload(args: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: args[key] for key in keys if key in args}


def tool_table(app: App) -> list[tuple[str, str, dict[str, Any], Handler]]:
    m, c, p, r, d = app.memory, app.codemap, app.plans, app.review, app.deps
    entry_fields = ("kind", "title", "body", "rationale", "refs", "tags")
    patch_fields = ("title", "body", "rationale", "refs", "tags", "status")
    return [
        # ---- 项目记忆 ----
        ("memory_summary", "项目记忆摘要（约定 / 踩过的坑 / 决定）。会话开始时调用一次（如果系统提示里还没有），会先做过期检查。",
         _schema({"max_chars": {"type": "integer", "minimum": 500, "maximum": 20000}}, []),
         lambda a, x: m.summary(a.repo(x), _int(x, "max_chars", 4000, 500, 20000))),
        ("memory_search", "按关键词检索项目记忆（中英文都可）。动手改某个模块前先查一下有没有相关约定或坑。",
         _schema({"query": {"type": "string", "minLength": 1}, "kind": _KIND, "include_stale": {"type": "boolean"},
                  "limit": {"type": "integer", "minimum": 1, "maximum": 30}}, ["query"]),
         lambda a, x: m.search(a.repo(x), _str(x, "query"), x.get("kind"), _bool(x, "include_stale"), _int(x, "limit", 8, 1, 30))),
        ("memory_list", "列出项目记忆，可按类型和状态（active / stale）过滤。",
         _schema({"kind": _KIND, "status": {"type": "string", "enum": ["active", "stale"]}}, []),
         lambda a, x: m.list(a.repo(x), x.get("kind"), x.get("status"))),
        ("memory_add", "新增一条项目记忆。与同类已有条目重复时会拒绝并指出那一条（请改用 memory_update）；含疑似密钥会拒绝。",
         _schema({"kind": _KIND, "title": {"type": "string", "maxLength": 120}, "body": {"type": "string", "maxLength": 2000},
                  "rationale": {"type": "string", "maxLength": 1000, "description": "为什么（decision 必填）"},
                  "refs": _REFS, "tags": _TAGS}, ["kind", "title", "body"]),
         lambda a, x: m.add(a.repo(x), _memory_payload(x, entry_fields))),
        ("memory_update", "修改一条项目记忆。过期条目核对后修改正文 / 引用，或传 status=active 确认它仍然成立。",
         _schema({"id": _ENTRY_ID, "title": {"type": "string", "maxLength": 120}, "body": {"type": "string", "maxLength": 2000},
                  "rationale": {"type": "string", "maxLength": 1000}, "refs": _REFS, "tags": _TAGS,
                  "status": {"type": "string", "enum": ["active"]}}, ["id"]),
         lambda a, x: m.update(a.repo(x), _str(x, "id"), _memory_payload(x, patch_fields))),
        ("memory_delete", "删除一条项目记忆（不再成立或已被别的条目取代时）。",
         _schema({"id": _ENTRY_ID}, ["id"]), lambda a, x: m.delete(a.repo(x), _str(x, "id"))),
        ("memory_check", "过期检查：引用的文件 / 符号已不存在的条目标记为 stale（不改写正文，也不自动恢复）。",
         _schema({}, []), lambda a, x: m.check(a.repo(x))),
        # ---- 代码库地图 ----
        ("codemap_overview", "仓库概览（tree-sitter 解析 Python / JS / TS）：目录、被调用最多的符号、外部依赖、文件大纲。按文件哈希增量缓存。",
         _schema({"max_files": {"type": "integer", "minimum": 5, "maximum": 200}}, []),
         lambda a, x: c.overview(a.repo(x), _int(x, "max_files", 40, 5, 200))),
        ("codemap_find_definition", "查找符号的定义位置（函数 / 类 / 方法 / 接口 / 类型），可用 Class.method 限定。",
         _schema({"name": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, ["name"]),
         lambda a, x: c.find_definition(a.repo(x), _str(x, "name"), _int(x, "limit", 20, 1, 100))),
        ("codemap_who_calls", "谁调用了这个函数 / 方法（按名字匹配，结果里说明精度）。",
         _schema({"name": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, ["name"]),
         lambda a, x: c.who_calls(a.repo(x), _str(x, "name"), _int(x, "limit", 50, 1, 200))),
        ("codemap_impact", "改动一个符号或文件可能影响到哪里：逐层调用方（默认 3 层）、导入它的文件、相关测试；没有测试时 untested=true。",
         _schema({"target": {"type": "string", "description": "符号名或仓库内文件路径"},
                  "depth": {"type": "integer", "minimum": 1, "maximum": 5}}, ["target"]),
         lambda a, x: c.impact(a.repo(x), _str(x, "target"), _int(x, "depth", 3, 1, 5))),
        ("codemap_file", "单个文件的大纲：符号（含行号和签名）与导入。",
         _schema({"path": {"type": "string"}}, ["path"]), lambda a, x: c.file_outline(a.repo(x), _str(x, "path"))),
        # ---- 任务计划 ----
        ("plan_create", "为多步骤任务建计划：要求工作区干净，从当前 HEAD 开工作分支 dap/…，记录测试命令（不传则用 DAP_TEST_COMMAND 或自动识别；传 \"none\" 表示不跑测试）。",
         _schema({"title": {"type": "string", "maxLength": 120}, "goal": {"type": "string", "maxLength": 2000},
                  "steps": {"type": "array", "minItems": 1, "maxItems": 50, "items": {
                      "anyOf": [{"type": "string"}, {"type": "object", "additionalProperties": False, "required": ["title"],
                                                     "properties": {"title": {"type": "string"}, "detail": {"type": "string"}}}]}},
                  "test_command": {"type": "string"}}, ["title", "steps"]),
         lambda a, x: p.create(a.repo(x), _str(x, "title"), _list(x, "steps"), _str(x, "goal", ""), _str(x, "test_command", ""))),
        ("plan_status", "计划和 git 状态：每步进度、当前分支、未提交文件、上次检查点。",
         _schema({"plan_id": _PLAN}, []), lambda a, x: p.status(a.repo(x), _str(x, "plan_id", ""))),
        ("plan_resume", "中断后继续：切回工作分支（工作区干净时），报告上次检查点后的未提交改动和下一步。",
         _schema({"plan_id": _PLAN}, []), lambda a, x: p.resume(a.repo(x), _str(x, "plan_id", ""))),
        ("plan_step_start", "把某一步标记为进行中。", _schema({"step": _STEP, "plan_id": _PLAN}, ["step"]),
         lambda a, x: p.start_step(a.repo(x), _int(x, "step", 0, 1, 10_000), _str(x, "plan_id", ""))),
        ("plan_checkpoint", "完成一步：跑测试 → 检查改动里没有密钥 → git add -A 并提交检查点（只在工作分支上，hooks 照常执行）。测试不过时不提交。",
         _schema({"step": _STEP, "plan_id": _PLAN, "message": {"type": "string", "maxLength": 100},
                  "notes": {"type": "string", "maxLength": 1000},
                  "allow_failing_tests": {"type": "boolean", "description": "测试不过也提交（明确知道原因时）"}}, ["step"]),
         lambda a, x: p.checkpoint(a.repo(x), _int(x, "step", 0, 1, 10_000), _str(x, "plan_id", ""), _str(x, "message", ""),
                                   _str(x, "notes", ""), _bool(x, "allow_failing_tests"))),
        ("plan_rollback", "回到某一步的检查点（0 = 计划开始时）。先建备份分支 dap-backup/…；有未提交改动时需 discard_uncommitted=true（会先 stash）。",
         _schema({"to_step": _STEP, "plan_id": _PLAN, "discard_uncommitted": {"type": "boolean"}}, ["to_step"]),
         lambda a, x: p.rollback(a.repo(x), _int(x, "to_step", 0, 0, 10_000), _str(x, "plan_id", ""), _bool(x, "discard_uncommitted"))),
        ("plan_revise", "修改计划：新增步骤（可指定 after）、跳过或修改未完成的步骤。",
         _schema({"plan_id": _PLAN, "operations": {"type": "array", "minItems": 1, "maxItems": 20, "items": {
             "type": "object", "additionalProperties": False, "required": ["op"],
             "properties": {"op": {"type": "string", "enum": ["add", "skip", "edit"]}, "step": {"type": "integer"},
                            "after": {"type": "integer"}, "title": {"type": "string"}, "detail": {"type": "string"},
                            "reason": {"type": "string"}}}}}, ["operations"]),
         lambda a, x: p.revise(a.repo(x), _list(x, "operations"), _str(x, "plan_id", ""))),
        ("plan_close", "结束计划（completed / abandoned）。工作分支原样保留，不合并不删除，只给出合并建议。",
         _schema({"plan_id": _PLAN, "outcome": {"type": "string", "enum": ["completed", "abandoned"]}}, []),
         lambda a, x: p.close(a.repo(x), _str(x, "plan_id", ""), _str(x, "outcome", "completed"))),
        # ---- 测试与 CI ----
        ("tests_run", "运行测试（pytest / jest / vitest，读取结构化报告），返回失败列表：测试 id、文件:行、错误、简短堆栈、原因提示。",
         _schema({"command": {"type": "string", "description": "默认 DAP_TEST_COMMAND 或自动识别"},
                  "paths": {"type": "array", "items": {"type": "string"}, "maxItems": 50, "description": "只跑这些测试文件 / 节点"},
                  "timeout": {"type": "integer", "minimum": 10, "maximum": 3600}}, []),
         _tests_run),
        ("tests_parse_log", "解析一段测试 / CI 日志（pytest、jest、vitest、GitHub Actions 原始日志；认不出时摘出错误行）。",
         _schema({"log": {"type": "string"}, "framework": {"type": "string", "enum": ["auto", "pytest", "jest", "vitest", "generic"]}},
                 ["log"]),
         _tests_parse_log),
        ("ci_failures", "用 gh 取 GitHub Actions 最近一次失败运行（或指定 run_id）的失败日志并解析成结构化失败。需要 gh 已登录。",
         _schema({"run_id": {"type": "string"}, "branch": {"type": "string"},
                  "max_jobs": {"type": "integer", "minimum": 1, "maximum": 20}}, []),
         lambda a, x: ci_failures(a.repo(x), _str(x, "run_id", ""), _str(x, "branch", ""), _int(x, "max_jobs", 5, 1, 20))),
        # ---- PR 审查 ----
        ("review_diff", "审查一组改动：程序化检查（规模、改源码没改测试、密钥、调试残留、TODO、大文件、冲突标记、依赖变化）+ 人工清单。"
         "diff 来源：diff 文本 / pr（gh pr diff）/ base...head（默认 origin/HEAD...HEAD），include_uncommitted 包含工作区改动。",
         _schema({"diff": {"type": "string"}, "pr": {"type": "string"}, "base": {"type": "string"}, "head": {"type": "string"},
                  "include_uncommitted": {"type": "boolean"}}, []),
         _review_diff),
        ("review_report", "对 review_diff 的每一项写评语（verdict: ok / issue / question / na；blocker、warn 项必须写理由），生成 Markdown 报告保存到本地。",
         _schema({"review_id": {"type": "string"}, "summary": {"type": "string", "maxLength": 4000},
                  "verdict": {"type": "string", "enum": ["approve", "request_changes", "comment"]},
                  "comments": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["id", "verdict"],
                                                          "properties": {"id": {"type": "string"},
                                                                         "verdict": {"type": "string", "enum": ["ok", "issue", "question", "na"]},
                                                                         "comment": {"type": "string", "maxLength": 2000}}}}},
                 ["review_id", "comments", "verdict"]),
         lambda a, x: r.report(_str(x, "review_id"), _list(x, "comments"), _str(x, "summary", ""), _str(x, "verdict"))),
        # ---- 依赖 ----
        ("deps_list", "列出依赖（pyproject / requirements / uv.lock / package.json / package-lock），不联网。",
         _schema({"include_transitive": {"type": "boolean"}}, []),
         lambda a, x: d.list(a.repo(x), _bool(x, "include_transitive"))),
        ("deps_audit", "【联网：api.osv.dev、PyPI、npm】查已知漏洞（只查有精确版本的包）和直接依赖的许可证。",
         _schema({"include_dev": _DEV, "include_transitive": {"type": "boolean", "description": "包含锁文件里的间接依赖（默认 true）"},
                  "licenses": {"type": "boolean", "description": "同时检查许可证（默认 true）"}}, []),
         lambda a, x: d.audit(a.repo(x), _bool(x, "include_dev", True), _bool(x, "include_transitive", True), _bool(x, "licenses", True))),
        ("deps_outdated", "【联网：PyPI、npm】直接依赖的最新版本、落后程度（major / minor / patch）、最新版发布时间（超过 2 年视为可能停更）。",
         _schema({"include_dev": _DEV}, []), lambda a, x: d.outdated(a.repo(x), _bool(x, "include_dev", True))),
        ("deps_upgrade_plan", "【联网】综合漏洞和过时信息给出分优先级的升级建议和命令。不修改任何文件。",
         _schema({"include_dev": _DEV}, []), lambda a, x: d.upgrade_plan(a.repo(x), _bool(x, "include_dev", True))),
    ]


def _review_diff(app: App, args: dict[str, Any]) -> Any:
    diff = _str(args, "diff", "")
    # 直接给 diff 文本时不需要仓库（可以审查任意来源的补丁）；显式给了 repo 才解析。
    repo = app.repo(args) if not diff or args.get("repo") else None
    return app.review.review(repo, diff, _str(args, "base", ""), _str(args, "head", "HEAD"),
                             _bool(args, "include_uncommitted"), _str(args, "pr", ""))


def _tests_run(app: App, args: dict[str, Any]) -> Any:
    repo = app.repo(args)
    command = _str(args, "command", "") or app.settings.test_command or detect_command(repo.root)
    paths = [str(item) for item in _list(args, "paths")]
    return run_tests(repo, command, paths, _int(args, "timeout", 900, 10, 3600))


def _tests_parse_log(app: App, args: dict[str, Any]) -> Any:
    log = _str(args, "log")
    if len(log) > MAX_LOG_CHARS:
        raise PluginError(f"日志太长（{len(log)} 字符），只传失败附近的部分（≤ {MAX_LOG_CHARS}）。")
    return diagnose_log(log, _str(args, "framework", "auto"))


def build_instructions(app: App) -> str:
    if not app.settings.memory_in_instructions:
        return BASE_INSTRUCTIONS + "\n\n会话开始时请先调用 memory_summary 读取项目记忆（自动注入已关闭）。"
    try:
        summary = app.memory.summary(app.repo({}), INSTRUCTION_MEMORY_CHARS)
    except PluginError as exc:  # 启动目录不可用：说明原因，工具调用时会再次报告
        return BASE_INSTRUCTIONS + f"\n\n（项目记忆未加载：{exc}）"
    return BASE_INSTRUCTIONS + "\n\n" + summary["markdown"]


class Server:
    def __init__(self, app: App) -> None:
        self.app = app
        self.tools = {name: (description, schema, handler) for name, description, schema, handler in tool_table(app)}

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        msg_id = message.get("id")
        if msg_id is None:  # 通知（notifications/initialized 等）不回复
            return None
        params = message.get("params") or {}
        if method == "initialize":
            asked = params.get("protocolVersion")
            result: Any = {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else DEFAULT_PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "dev-agent-plugins", "version": __version__},
                "instructions": build_instructions(self.app),
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [{"name": name, "description": description, "inputSchema": schema}
                                for name, (description, schema, _handler) in self.tools.items()]}
        elif method == "tools/call":
            result = self.call(params.get("name"), params.get("arguments") or {})
        else:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def call(self, name: Any, args: Any) -> dict[str, Any]:
        entry = self.tools.get(name) if isinstance(name, str) else None
        if entry is None:
            return _error_result(f"没有工具 {name}。")
        if not isinstance(args, dict):
            return _error_result("arguments 需要是对象。")
        unknown = sorted(set(args) - set(entry[1]["properties"]))
        if unknown:  # schema 声明了 additionalProperties: false；拼错的参数不能被悄悄忽略
            return _error_result(f"{name} 不认识参数：{', '.join(unknown)}。可用参数：{', '.join(entry[1]['properties'])}。")
        # 唯一的错误边界。
        try:
            payload = entry[2](self.app, args)
        except PluginError as exc:
            return _error_result(str(exc))
        except Exception as exc:  # noqa: BLE001 - 适配器边界：报告给宿主，不让服务进程退出
            traceback.print_exc(file=sys.stderr)
            return _error_result(f"内部错误（{type(exc).__name__}）：{str(exc)[:300]}")
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=1)}],
                "isError": False}


def _error_result(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def serve(app: App, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
    server = Server(app)
    for line in stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            reply: dict[str, Any] | None = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            if not isinstance(message, dict):
                reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
            else:
                reply = server.handle(message)
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()
