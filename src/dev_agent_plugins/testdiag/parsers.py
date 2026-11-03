"""把测试报告 / 日志解析成统一的失败列表。

每条失败：``{"test_id", "file", "line", "error_type", "message", "traceback", "hints"}``，
``file`` 尽量是仓库相对路径，``traceback`` 最多 ``TRACE_LINES`` 行。
结构化报告（pytest junitxml、jest / vitest JSON）最可靠；文本解析用于用户贴来的日志和 CI 日志。
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from dev_agent_plugins.errors import PluginError

TRACE_LINES = 15
MESSAGE_CHARS = 600
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_ACTIONS_TS = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
_PY_LOC = re.compile(r"^([\w./\\-]+\.py):(\d+):(?: (\w+(?:Error|Exception|Warning)?\w*))?")
_JS_FRAME = re.compile(r"\(?((?:/|\.{0,2}/?)[\w@./\\-]+\.(?:[cm]?[jt]sx?|vue|svelte)):(\d+):(\d+)\)?")


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def _rel(path: str, root: Path | None) -> str:
    path = path.replace("\\", "/")
    if root is not None and path.startswith("/"):
        try:
            return Path(path).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            return path
    return path.removeprefix("./")


def _trace(text: str) -> str:
    lines = [line for line in strip_ansi(text).strip("\n").splitlines() if line.strip()]
    return "\n".join(lines[-TRACE_LINES:]) if len(lines) > TRACE_LINES else "\n".join(lines)


def _failure(test_id: str, file: str, line: int | None, error_type: str, message: str, traceback: str) -> dict[str, Any]:
    return {"test_id": test_id, "file": file, "line": line, "error_type": error_type,
            "message": strip_ansi(message).strip()[:MESSAGE_CHARS], "traceback": _trace(traceback), "hints": []}


def _error_type(message: str) -> str:
    match = re.search(r"\b([A-Z]\w*(?:Error|Exception|Failure|Exit))\b", message)
    return match.group(1) if match else ""


# ---- 结构化报告 ----

def parse_junit(xml_text: str, root: Path | None = None) -> dict[str, Any]:
    try:
        tree = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise PluginError(f"junit XML 无法解析：{exc}") from exc
    failures, total, skipped = [], 0, 0
    for case in tree.iter("testcase"):
        total += 1
        if case.find("skipped") is not None:
            skipped += 1
        for tag in ("failure", "error"):
            node = case.find(tag)
            if node is None:
                continue
            body = node.text or ""
            classname, name = case.get("classname", ""), case.get("name", "")
            file = case.get("file") or (classname.replace(".", "/") + ".py" if classname else "")
            locations = [m for m in (_PY_LOC.match(line.strip()) for line in body.splitlines()) if m]
            in_test = [m for m in locations if _rel(m.group(1), root) == _rel(file, root)]
            loc = (in_test or locations or [None])[-1]
            line = int(loc.group(2)) if loc else (int(case.get("line")) + 1 if case.get("line") else None)
            cls = classname.rsplit(".", 1)[-1] if classname and classname.rsplit(".", 1)[-1][:1].isupper() else ""
            test_id = "::".join(p for p in (_rel(file, root), cls, name) if p)
            body_lines = body.strip().splitlines()
            message = node.get("message") or (body_lines[-1] if body_lines else "")
            error_type = node.get("type") or _error_type(body) or ("error" if tag == "error" else "")
            failures.append(_failure(test_id, _rel(file, root), line, error_type.rsplit(".", 1)[-1], message, body))
    summary = {"total": total, "failed": len(failures), "skipped": skipped, "passed": total - len(failures) - skipped}
    if not total and tree.find(".//error") is None:
        summary["note"] = "没有收集到测试"
    return {"framework": "pytest", "summary": summary, "failures": failures}


def parse_jest_json(data: dict[str, Any], root: Path | None = None, framework: str = "jest") -> dict[str, Any]:
    """jest ``--json`` 输出；vitest 的 json reporter 是同样的结构。"""
    if not isinstance(data, dict) or "testResults" not in data:
        raise PluginError(f"{framework} JSON 报告缺少 testResults 字段。")
    failures = []
    for suite in data["testResults"]:
        file = _rel(suite.get("name") or suite.get("testFilePath", ""), root)
        cases = suite.get("assertionResults") or suite.get("testResults") or []
        for case in cases:
            if case.get("status") != "failed":
                continue
            messages = "\n".join(case.get("failureMessages") or [])
            line = (case.get("location") or {}).get("line")
            if line is None:
                frames = [m for m in _JS_FRAME.finditer(messages) if _rel(m.group(1), root) == file]
                line = int(frames[0].group(2)) if frames else None
            title = case.get("fullName") or " › ".join([*case.get("ancestorTitles", []), case.get("title", "")])
            first = next((l for l in strip_ansi(messages).splitlines() if l.strip()), "")
            failures.append(_failure(f"{file} › {title}", file, line, _error_type(first) or "AssertionError",
                                     first, messages))
        if suite.get("status") == "failed" and not any(c.get("status") == "failed" for c in cases):
            message = suite.get("message") or suite.get("failureMessage") or "测试文件加载失败"
            frames = [m for m in _JS_FRAME.finditer(message) if "node_modules" not in m.group(1)]
            failures.append(_failure(f"{file}（整个文件）", _rel(frames[0].group(1), root) if frames else file,
                                     int(frames[0].group(2)) if frames else None, _error_type(strip_ansi(message)) or "SuiteError",
                                     next((l for l in strip_ansi(message).splitlines() if l.strip()), message), message))
    summary = {"total": data.get("numTotalTests", 0), "failed": data.get("numFailedTests", 0),
               "passed": data.get("numPassedTests", 0),
               "skipped": data.get("numPendingTests", 0) + data.get("numTodoTests", 0),
               "failed_suites": data.get("numFailedTestSuites", 0)}
    return {"framework": framework, "summary": summary, "failures": failures}


# ---- 文本日志 ----

def clean_ci_log(text: str) -> str:
    """去掉 GitHub Actions 日志的时间戳、``gh run view --log-failed`` 的「作业\\t步骤\\t」前缀和 ``##[...]`` 标记。"""
    out = []
    for raw in strip_ansi(text).splitlines():
        line = raw
        parts = line.split("\t", 2)
        if len(parts) == 3 and _ACTIONS_TS.match(parts[2]):
            line = parts[2]
        line = _ACTIONS_TS.sub("", line)
        line = re.sub(r"^##\[(?:error|warning)\]", "", line)
        if re.match(r"^##\[(?:group|endgroup)\]", line):
            line = re.sub(r"^##\[(?:group|endgroup)\]", "", line)
        out.append(line)
    return "\n".join(out)


def detect_framework(text: str) -> str:
    if re.search(r"=+ (FAILURES|ERRORS|short test summary info) =+|^(FAILED|ERROR) \S+::", text, re.MULTILINE) or \
            re.search(r"=+ .*(passed|failed|error).* in [\d.]+s", text):
        return "pytest"
    if re.search(r"^\s*(❯|>)?\s*\S+\.(test|spec)\.[cm]?[jt]sx? \(\d+ tests?", text, re.MULTILINE) or \
            re.search(r"^\s*Test Files\s+\d+", text, re.MULTILINE) or "⎯⎯" in text:
        return "vitest"
    if re.search(r"^\s*●\s.+›|^Tests:\s+\d+", text, re.MULTILINE):
        return "jest"
    return "generic"


def parse_pytest_text(text: str) -> dict[str, Any]:
    sections: dict[str, str] = {}
    for match in re.finditer(r"^_{3,} (.+?) _{3,}\n(.*?)(?=^_{3,} |^=+ )", text, re.MULTILINE | re.DOTALL):
        sections[match.group(1).strip()] = match.group(2)
    failures, seen = [], set()
    for match in re.finditer(r"^(FAILED|ERROR) (\S+?)(?: - (.*))?$", text, re.MULTILINE):
        test_id, message = match.group(2), match.group(3) or ""
        seen.add(test_id)
        file = test_id.split("::")[0]
        key = ".".join(test_id.split("::")[1:]) or file
        body = sections.get(key) or sections.get(test_id.split("::")[-1]) or next(
            (b for name, b in sections.items() if name.endswith(key) or key.endswith(name)), "")
        locs = [m for m in (_PY_LOC.match(l.strip()) for l in body.splitlines()) if m]
        loc = next((m for m in reversed(locs) if m.group(1) == file), locs[-1] if locs else None)
        e_lines = [l.strip()[1:].strip() for l in body.splitlines() if l.startswith("E ")]
        error_type = (loc.group(3) if loc and loc.group(3) else "") or _error_type(message or " ".join(e_lines)) \
            or ("Error" if match.group(1) == "ERROR" else "")
        failures.append(_failure(test_id, loc.group(1) if loc else file, int(loc.group(2)) if loc else None,
                                 error_type, message or (e_lines[0] if e_lines else ""), body))
    if not failures:  # 没有 short summary（-rN 或截断的日志）：用分节标题
        for name, body in sections.items():
            locs = [m for m in (_PY_LOC.match(l.strip()) for l in body.splitlines()) if m]
            e_lines = [l.strip()[1:].strip() for l in body.splitlines() if l.startswith("E ")]
            loc = locs[-1] if locs else None
            failures.append(_failure(name, loc.group(1) if loc else "", int(loc.group(2)) if loc else None,
                                     (loc.group(3) if loc and loc.group(3) else "") or _error_type(" ".join(e_lines)),
                                     e_lines[0] if e_lines else "", body))
    summary: dict[str, Any] = {}
    tail = re.findall(r"=+ (.*?(?:passed|failed|error|skipped|no tests ran).*?) in [\d.]+s", text)
    if tail:
        for count, word in re.findall(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed)", tail[-1]):
            summary[word.rstrip("s") if word.startswith("error") else word] = int(count)
    summary.setdefault("failed", len(failures))
    return {"framework": "pytest", "summary": summary, "failures": failures}


def parse_jest_text(text: str) -> dict[str, Any]:
    failures = []
    blocks = re.split(r"^\s*● ", text, flags=re.MULTILINE)[1:]
    for block in blocks:
        title, _, body = block.partition("\n")
        if title.startswith("Test suite failed to run"):
            title = "（测试文件加载失败）"
        frames = [m for m in _JS_FRAME.finditer(body) if "node_modules" not in m.group(1)]
        first = next((l.strip() for l in body.splitlines() if l.strip()), "")
        failures.append(_failure(title.strip(), _rel(frames[0].group(1), None) if frames else "",
                                 int(frames[0].group(2)) if frames else None, _error_type(body[:400]) or "AssertionError",
                                 first, body))
    summary: dict[str, Any] = {}
    match = re.search(r"^Tests:\s+(.*)$", text, re.MULTILINE)
    if match:
        for count, word in re.findall(r"(\d+) (failed|passed|skipped|todo|total)", match.group(1)):
            summary[word] = int(count)
    summary.setdefault("failed", len(failures))
    return {"framework": "jest", "summary": summary, "failures": failures}


def parse_vitest_text(text: str) -> dict[str, Any]:
    failures = []
    for match in re.finditer(r"^\s*FAIL\s+(\S+\.[cm]?[jt]sx?)\s+>\s+(.+?)\n(.*?)(?=^\s*FAIL\s|^\s*⎯{3,}\s*\[|\Z)", text, re.MULTILINE | re.DOTALL):
        file, title, body = match.group(1), match.group(2).strip(), match.group(3)
        frames = [m for m in _JS_FRAME.finditer(body) if "node_modules" not in m.group(1)]
        in_file = [m for m in frames if _rel(m.group(1), None).endswith(file)]
        frame = (in_file or frames or [None])[0]
        first = next((l.strip() for l in body.splitlines() if l.strip() and not l.strip().startswith("⎯")), "")
        failures.append(_failure(f"{file} > {title}", file, int(frame.group(2)) if frame else None,
                                 _error_type(first) or "AssertionError", first, body))
    summary: dict[str, Any] = {}
    match = re.search(r"^\s*Tests\s+(.*)$", text, re.MULTILINE)
    if match:
        for count, word in re.findall(r"(\d+) (failed|passed|skipped|todo)", match.group(1)):
            summary[word] = int(count)
        total = re.search(r"\((\d+)\)", match.group(1))
        if total:
            summary["total"] = int(total.group(1))
    summary.setdefault("failed", len(failures))
    return {"framework": "vitest", "summary": summary, "failures": failures}


_GENERIC = re.compile(r"(?i)(\berror\b|\bfailed\b|\bfailure\b|exception|traceback|panic|fatal|exit code [1-9])")


def parse_generic(text: str, max_blocks: int = 10) -> dict[str, Any]:
    """不认识的框架：挑出含 error / failed / exception 的行和后面几行上下文。"""
    lines = text.splitlines()
    blocks, last = [], -10
    for number, line in enumerate(lines):
        if _GENERIC.search(line) and number > last + 3 and len(blocks) < max_blocks:
            blocks.append(_failure(f"第 {number + 1} 行", "", None, _error_type(line), line.strip(),
                                   "\n".join(lines[max(0, number - 2): number + 6])))
            last = number
    return {"framework": "generic", "summary": {"error_blocks": len(blocks)}, "failures": blocks}


PARSERS = {"pytest": parse_pytest_text, "jest": parse_jest_text, "vitest": parse_vitest_text, "generic": parse_generic}


def parse_log(text: str, framework: str = "auto") -> dict[str, Any]:
    cleaned = clean_ci_log(text)
    chosen = detect_framework(cleaned) if framework == "auto" else framework
    if chosen not in PARSERS:
        raise PluginError(f"framework 只能是 auto / {' / '.join(PARSERS)}。")
    result = PARSERS[chosen](cleaned)
    if chosen != "generic" and not result["failures"] and framework == "auto":
        result["note"] = "识别为 " + chosen + "，但没有解析到失败条目；日志可能被截断，或失败不是测试失败（构建、安装步骤）。"
    return result
