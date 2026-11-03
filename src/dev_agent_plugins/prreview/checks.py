"""PR 的程序化检查。每条发现：``{"check", "severity", "file", "line", "message"}``；severity 为 blocker / warn / info。"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

from dev_agent_plugins.codemap.index import is_test_path
from dev_agent_plugins.prreview.diff import FileDiff
from dev_agent_plugins.secrets_scan import scan

SIZE_WARN, SIZE_BLOCK = 400, 1000
FILES_WARN = 20
LARGE_LINE_FILE = 1500
SOURCE_EXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs",
              ".swift", ".c", ".cc", ".cpp", ".h", ".hpp", ".vue", ".svelte"}
GENERATED = re.compile(r"(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|uv\.lock|poetry\.lock|Cargo\.lock|go\.sum)$|\.min\.(js|css)$|(^|/)(dist|build|vendor)/")
MANIFESTS = re.compile(r"(^|/)(pyproject\.toml|requirements[^/]*\.txt|uv\.lock|package\.json|package-lock\.json|pnpm-lock\.yaml|yarn\.lock)$")
ENV_FILE = re.compile(r"(^|/)\.env(\.[\w-]+)?$")
ENV_SAFE = re.compile(r"\.(example|sample|template|dist)$")

DEBUG_RULES: list[tuple[re.Pattern[str], str, str, set[str]]] = [
    (re.compile(r"^\s*(breakpoint\(\)|import i?pdb|i?pdb\.set_trace\(\))"), "blocker", "调试断点", {".py"}),
    (re.compile(r"^\s*print\("), "info", "print 调试输出？", {".py"}),
    (re.compile(r"^\s*debugger;?\s*$"), "blocker", "debugger 语句", {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"}),
    (re.compile(r"\bconsole\.(log|debug|trace)\("), "warn", "console 调试输出", {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"}),
    (re.compile(r"\b(it|test|describe)\.only\(|\b(fit|fdescribe)\("), "blocker", ".only 会让 CI 只跑这一个测试", {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}),
    (re.compile(r"@pytest\.mark\.skip\b(?!if)"), "info", "新增无条件 skip", {".py"}),
]
TODO = re.compile(r"\b(TODO|FIXME|XXX|HACK)\b")
CONFLICT = re.compile(r"^(<{7}|={7}|>{7})( |$)")


def _ext(path: str) -> str:
    return PurePosixPath(path).suffix.lower()


def _is_source(path: str) -> bool:
    return _ext(path) in SOURCE_EXT and not is_test_path(path) and not GENERATED.search(path)


def run_checks(files: list[FileDiff]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    counted = [f for f in files if not GENERATED.search(f.path)]
    added = sum(len(f.added) for f in counted)
    removed = sum(f.removed for f in counted)
    total = added + removed
    top_dirs = {f.path.split("/")[0] if "/" in f.path else "." for f in files}
    stats = {"files": len(files), "added": added, "removed": removed, "generated_files": len(files) - len(counted),
             "top_level_dirs": sorted(top_dirs)}

    if total > SIZE_BLOCK:
        findings.append({"check": "size", "severity": "warn", "file": "", "line": None,
                         "message": f"改动 {total} 行（不含锁文件 / 生成文件），超过 {SIZE_BLOCK} 行，很难认真审；考虑拆分。"})
    elif total > SIZE_WARN:
        findings.append({"check": "size", "severity": "info", "file": "", "line": None,
                         "message": f"改动 {total} 行，偏大（>{SIZE_WARN}）。"})
    if len(files) > FILES_WARN:
        findings.append({"check": "size", "severity": "info", "file": "", "line": None,
                         "message": f"涉及 {len(files)} 个文件。"})
    if len(top_dirs) > 4:
        findings.append({"check": "scope", "severity": "info", "file": "", "line": None,
                         "message": f"跨 {len(top_dirs)} 个顶层目录，确认是一个主题的改动。"})

    source = [f for f in files if _is_source(f.path) and f.status != "deleted" and f.added]
    tests = [f for f in files if is_test_path(f.path)]
    if source and not tests:
        findings.append({"check": "tests", "severity": "warn", "file": "", "line": None,
                         "message": "改了源码但没有改动或新增测试：" + "，".join(f.path for f in source[:8])
                                    + ("…" if len(source) > 8 else "")})

    for f in files:
        ext = _ext(f.path)
        if ENV_FILE.search(f.path) and not ENV_SAFE.search(f.path) and f.status != "deleted":
            findings.append({"check": "secrets", "severity": "blocker", "file": f.path, "line": None,
                             "message": "提交了 .env 文件；它通常含有凭据，应加入 .gitignore，只提交 .env.example。"})
        if f.binary and f.status != "deleted":
            findings.append({"check": "large-file", "severity": "info", "file": f.path, "line": None,
                             "message": "二进制文件；确认需要进仓库（大文件考虑 Git LFS）。"})
        if len(f.added) > LARGE_LINE_FILE and not GENERATED.search(f.path):
            findings.append({"check": "large-file", "severity": "warn", "file": f.path, "line": None,
                             "message": f"单个文件新增 {len(f.added)} 行；是生成文件的话应排除或标注。"})
        if MANIFESTS.search(f.path):
            findings.append({"check": "dependencies", "severity": "info", "file": f.path, "line": None,
                             "message": "依赖清单有变化；可用 deps_audit 检查新增依赖的漏洞和许可证。"})
        if f.mode_change.endswith("755") and ext in SOURCE_EXT:
            findings.append({"check": "mode", "severity": "info", "file": f.path, "line": None,
                             "message": "文件变成了可执行。"})
        lock = bool(GENERATED.search(f.path))
        for line_no, text in f.added:
            for hit in scan(text):
                findings.append({"check": "secrets", "severity": "blocker", "file": f.path, "line": line_no,
                                 "message": f"疑似密钥（{hit.rule}）：{hit.redacted}"})
            if lock:
                continue
            if CONFLICT.match(text):
                findings.append({"check": "conflict", "severity": "blocker", "file": f.path, "line": line_no,
                                 "message": "残留的合并冲突标记。"})
            for pattern, severity, label, exts in DEBUG_RULES:
                if ext in exts and pattern.search(text) and not (label.startswith("print") and is_test_path(f.path)):
                    findings.append({"check": "debug", "severity": severity, "file": f.path, "line": line_no,
                                     "message": f"{label}：{text.strip()[:120]}"})
            if TODO.search(text):
                findings.append({"check": "todo", "severity": "info", "file": f.path, "line": line_no,
                                 "message": f"新增 {TODO.search(text).group(1)}：{text.strip()[:120]}"})
    return stats, findings
