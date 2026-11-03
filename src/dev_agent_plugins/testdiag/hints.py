"""失败原因提示：基于错误类型 / 消息的简单规则。只是给模型的线索，不是结论。"""

from __future__ import annotations

import re
from typing import Any

RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("import", re.compile(r"ModuleNotFoundError|ImportError|Cannot find module|Failed to resolve import|ERR_MODULE_NOT_FOUND"),
     "模块导入失败：检查依赖是否安装（uv sync / npm ci）、包路径或别名配置、是否漏提交新文件。"),
    ("syntax", re.compile(r"SyntaxError|IndentationError|Unexpected token|TS\d{4}:"),
     "语法 / 类型编译错误：先看报错文件的那一行，这类错误会让整个测试文件无法加载。"),
    ("snapshot", re.compile(r"(?i)snapshot.*(mismatch|obsolete|failed)|toMatchSnapshot|toMatchInlineSnapshot"),
     "快照不一致：确认输出变化是有意的再更新快照（jest -u / vitest -u），否则是回归。"),
    ("timeout", re.compile(r"(?i)timed? ?out|Timeout - Async callback|exceeded timeout|deadline exceeded"),
     "超时：可能是未 await 的 Promise、死锁、真实网络调用，或机器慢——先确认不是在等外部服务。"),
    ("network", re.compile(r"(?i)ConnectionError|ECONNREFUSED|ENOTFOUND|getaddrinfo|Name or service not known|network is unreachable|fetch failed"),
     "网络访问失败：测试不应依赖真实网络，考虑 mock；CI 里也可能是服务容器没启动。"),
    ("fixture", re.compile(r"fixture '[^']+' not found|ScopeMismatch|conftest"),
     "pytest fixture 问题：检查 fixture 名称、作用域和 conftest.py 的位置。"),
    ("none", re.compile(r"'NoneType' object|Cannot read propert(y|ies) of (undefined|null)|undefined is not|is not a function"),
     "空值 / 未定义：某个返回值或 mock 是 None/undefined，往上追它的来源。"),
    ("key", re.compile(r"KeyError|IndexError|out of range"),
     "键 / 下标不存在：数据结构和预期不符，打印实际值看看。"),
    ("attribute", re.compile(r"AttributeError|has no attribute|TypeError: .* (argument|positional)"),
     "属性 / 参数不匹配：多半是接口改名或签名变化，搜索调用方是否同步更新（可用 codemap_who_calls）。"),
    ("assertion", re.compile(r"AssertionError|assert |expect\(|toBe|toEqual|Expected|Received"),
     "断言失败：比较期望值与实际值，判断是代码回归还是测试预期过时。"),
    ("env", re.compile(r"(?i)permission denied|EACCES|No such file or directory|ENOENT|environment variable"),
     "环境问题：文件路径、权限或环境变量在这台机器 / CI 上不同。"),
]


def hints_for(failure: dict[str, Any], changed_files: set[str] | None = None) -> list[str]:
    text = " ".join(str(failure.get(key) or "") for key in ("error_type", "message", "traceback"))
    found = [hint for _, pattern, hint in RULES if pattern.search(text)]
    if changed_files and failure.get("file") in changed_files:
        found.append("失败的测试文件本身有未提交的改动。")
    return found[:3]
