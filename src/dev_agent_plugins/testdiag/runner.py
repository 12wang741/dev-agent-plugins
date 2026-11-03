"""运行测试并产出结构化失败列表；也负责 CI（GitHub Actions）失败日志的获取。

运行测试时总是让框架写结构化报告（pytest junitxml、jest / vitest JSON），从报告解析结果；
报告没生成（命令本身没跑起来、被配置覆盖）时如实返回 ``ok: false`` 和输出末尾，不改用文本猜测。
框架识别不出的命令以 ``generic`` 模式运行（只按退出码判定，并摘出错误行），结果里会标明。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from dev_agent_plugins.errors import PluginError
from dev_agent_plugins.gitutil import Repo, dirty_files, run
from dev_agent_plugins.testdiag.hints import hints_for
from dev_agent_plugins.testdiag.parsers import (
    clean_ci_log,
    parse_generic,
    parse_jest_json,
    parse_junit,
    parse_log,
    strip_ansi,
)

OUTPUT_TAIL = 4000
_RUNNERS = {"npm", "pnpm", "yarn", "bun"}


def detect_command(root: Path) -> str:
    """猜测测试命令。猜不出时抛 PluginError，请调用方显式给出 command 或设置 DAP_TEST_COMMAND。"""
    package = root / "package.json"
    if package.is_file():
        data = json.loads(package.read_text(encoding="utf-8"))
        script = (data.get("scripts") or {}).get("test", "")
        deps = {**(data.get("devDependencies") or {}), **(data.get("dependencies") or {})}
        manager = "pnpm" if (root / "pnpm-lock.yaml").is_file() else "yarn" if (root / "yarn.lock").is_file() else "npm"
        if "vitest" in script or ("vitest" in deps and not script):
            return f"{manager} exec vitest run" if not script else f"{manager} test"
        if "jest" in script or ("jest" in deps and not script):
            return f"{manager} exec jest" if not script else f"{manager} test"
    py_markers = ["pytest.ini", "conftest.py", "tox.ini"]
    pyproject = root / "pyproject.toml"
    if any((root / m).is_file() for m in py_markers) or (pyproject.is_file() and "pytest" in pyproject.read_text(encoding="utf-8")) \
            or (root / "tests").is_dir() and any((root / "tests").glob("test_*.py")):
        return "uv run pytest" if (root / "uv.lock").is_file() else "python -m pytest"
    raise PluginError("识别不出测试命令：请传 command（如 \"uv run pytest -q\"），或设置环境变量 DAP_TEST_COMMAND。")


def framework_of(argv: list[str], root: Path) -> str:
    words = [Path(a).name for a in argv]
    for name in ("pytest", "vitest", "jest"):
        if name in words or any(w.startswith(name) for w in words[:4]):
            return name
    if words[:1] and words[0] in _RUNNERS and ("test" in words[:3] or "run" in words[:2]):
        package = root / "package.json"
        if package.is_file():
            scripts = json.loads(package.read_text(encoding="utf-8")).get("scripts") or {}
            target = argv[argv.index("run") + 1] if "run" in argv[:2] and len(argv) > 2 else "test"
            body = scripts.get(target, "")
            for name in ("vitest", "jest"):
                if re.search(rf"\b{name}\b", body):
                    return name
    return "generic"


def _with_report(argv: list[str], framework: str, report: Path) -> list[str]:
    via_script = argv[0] in _RUNNERS and "exec" not in argv[:2] and "dlx" not in argv[:2] and argv[0] != "npx"
    if framework == "pytest":
        # 不写 .pytest_cache：检查点会 git add -A，测试运行不应在仓库里留下产物。
        extra = ["-p", "no:cacheprovider", "-o", "junit_family=xunit1", f"--junitxml={report}"]
    elif framework == "jest":
        extra = ["--json", f"--outputFile={report}"]
    elif framework == "vitest":
        extra = ["--reporter=default", "--reporter=json", f"--outputFile.json={report}"]
    else:
        return argv
    if via_script and "--" not in argv:
        return [*argv, "--", *extra]
    return [*argv, *extra]


def run_tests(repo: Repo, command: str, paths: list[str] | None = None, timeout: int = 900) -> dict[str, Any]:
    argv = shlex.split(command)
    if not argv:
        raise PluginError("测试命令为空。")
    framework = framework_of(argv, repo.root)
    if paths:
        argv = [*argv, *paths] if not (argv[0] in _RUNNERS and framework != "generic" and "--" not in argv) else [*argv, "--", *paths]
    with tempfile.TemporaryDirectory(prefix="dap-test-") as tmp:
        report = Path(tmp) / ("report.xml" if framework == "pytest" else "report.json")
        full = _with_report(argv, framework, report)
        env = {**os.environ, "CI": "1", "FORCE_COLOR": "0", "NO_COLOR": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        started = time.monotonic()
        try:
            proc = subprocess.run(full, cwd=repo.root, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=timeout, env=env, check=False)
        except FileNotFoundError as exc:
            raise PluginError(f"找不到命令 {argv[0]}。") from exc
        except subprocess.TimeoutExpired as exc:
            tail = strip_ansi((exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else exc.stdout or "")
            return {"ok": False, "command": command, "framework": framework,
                    "detail": f"测试在 {timeout} 秒后超时被终止。", "output_tail": tail[-OUTPUT_TAIL:]}
        duration = round(time.monotonic() - started, 1)
        output = strip_ansi(proc.stdout + ("\n" + proc.stderr if proc.stderr.strip() else ""))
        if framework == "generic":
            parsed = parse_generic(output) if proc.returncode else {"framework": "generic", "summary": {}, "failures": []}
            parsed["note"] = "没有识别出测试框架（pytest / jest / vitest），只按退出码判定，失败条目是摘出的错误行。"
        elif not report.is_file() or report.stat().st_size == 0:
            return {"ok": False, "command": command, "framework": framework, "exit_code": proc.returncode,
                    "detail": f"{framework} 没有生成结构化报告（命令可能没跑到测试阶段，或配置覆盖了报告参数）。看输出末尾。",
                    "output_tail": output[-OUTPUT_TAIL:]}
        elif framework == "pytest":
            parsed = parse_junit(report.read_text(encoding="utf-8"), repo.root)
        else:
            parsed = parse_jest_json(json.loads(report.read_text(encoding="utf-8")), repo.root, framework)
    changed = set(dirty_files(repo.root)) if repo.is_git else set()
    for failure in parsed["failures"]:
        failure["hints"] = hints_for(failure, changed)
    passed = proc.returncode == 0
    if framework == "pytest" and proc.returncode == 5:
        parsed["summary"]["note"] = "pytest 没有收集到任何测试（退出码 5）"
    result = {"ok": True, "passed": passed, "exit_code": proc.returncode, "command": command, "framework": framework,
              "duration_s": duration, **parsed}
    if not passed and not parsed["failures"]:
        result["output_tail"] = output[-OUTPUT_TAIL:]
    result["display"] = _display(result)
    return result


def _display(result: dict[str, Any]) -> str:
    if result["passed"]:
        return f"测试通过（{result['framework']}，{result.get('duration_s', '?')} 秒）：{json.dumps(result['summary'], ensure_ascii=False)}"
    lines = [f"测试失败（{result['framework']}，退出码 {result['exit_code']}）：{len(result['failures'])} 条失败"]
    for failure in result["failures"][:8]:
        where = f"{failure['file']}:{failure['line']}" if failure["line"] else failure["file"]
        lines.append(f"- {failure['test_id']} @ {where} — {failure['error_type']}: {failure['message'][:160]}")
    return "\n".join(lines)


def diagnose_log(text: str, framework: str = "auto") -> dict[str, Any]:
    if not text.strip():
        raise PluginError("日志为空。")
    parsed = parse_log(text, framework)
    for failure in parsed["failures"]:
        failure["hints"] = hints_for(failure)
    return {"ok": True, **parsed}


def _gh(repo: Repo, *args: str) -> str:
    proc = run(["gh", *args], repo.root, timeout=180)
    if proc.returncode != 0:
        raise PluginError(f"gh {' '.join(args[:2])} 失败：{proc.stderr.strip()[:600]}（确认已 gh auth login，且仓库有 GitHub 远程）")
    return proc.stdout


def ci_failures(repo: Repo, run_id: str = "", branch: str = "", max_jobs: int = 5) -> dict[str, Any]:
    """取 GitHub Actions 某次运行（默认：最近一次失败的运行）失败步骤的日志并解析。"""
    fields = "databaseId,name,displayTitle,status,conclusion,headBranch,headSha,event,createdAt,url"
    if run_id:
        if not run_id.isdigit():
            raise PluginError("run_id 应是数字（gh run list 里的 ID）。")
        info = json.loads(_gh(repo, "run", "view", run_id, "--json", fields))
    else:
        args = ["run", "list", "--limit", "20", "--json", fields] + (["--branch", branch] if branch else [])
        runs = json.loads(_gh(repo, *args))
        failed = [r for r in runs if r.get("conclusion") in {"failure", "timed_out", "startup_failure"}]
        if not failed:
            return {"ok": True, "run": None, "jobs": [],
                    "display": f"最近 {len(runs)} 次运行里没有失败的" + (f"（分支 {branch}）" if branch else "") + "。"}
        info = failed[0]
    log = _gh(repo, "run", "view", str(info["databaseId"]), "--log-failed")
    by_job: dict[str, list[str]] = {}
    steps: dict[str, set[str]] = {}
    for line in log.splitlines():
        parts = line.split("\t", 2)
        job, step, body = (parts if len(parts) == 3 else ["（未知作业）", "", line])
        by_job.setdefault(job, []).append(body)
        steps.setdefault(job, set()).add(step)
    jobs = []
    for job, lines in list(by_job.items())[:max_jobs]:
        parsed = parse_log("\n".join(lines))
        for failure in parsed["failures"]:
            failure["hints"] = hints_for(failure)
        cleaned = clean_ci_log("\n".join(lines)).splitlines()
        jobs.append({"job": job, "failed_steps": sorted(s for s in steps[job] if s), **parsed,
                     "log_tail": "\n".join(cleaned[-40:])})
    run_info = {"id": info["databaseId"], "workflow": info.get("name"), "title": info.get("displayTitle"),
                "branch": info.get("headBranch"), "sha": info.get("headSha"), "conclusion": info.get("conclusion"),
                "created_at": info.get("createdAt"), "url": info.get("url")}
    if not log.strip():
        return {"ok": True, "run": run_info, "jobs": [], "display": "这次运行没有失败步骤的日志（可能还在进行或被取消）。"}
    return {"ok": True, "run": run_info, "jobs": jobs,
            "display": f"运行 {run_info['id']}（{run_info['workflow']}，{run_info['branch']}）失败作业 {len(by_job)} 个："
                       + "；".join(f"{j['job']} {len(j['failures'])} 条失败（{j['framework']}）" for j in jobs)}
