from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from conftest import resolve_repo, write

from dev_agent_plugins.errors import PluginError
from dev_agent_plugins.testdiag.parsers import (
    clean_ci_log,
    parse_jest_json,
    parse_junit,
)
from dev_agent_plugins.testdiag.runner import (
    ci_failures,
    detect_command,
    diagnose_log,
    framework_of,
    run_tests,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_parse_pytest_log():
    res = diagnose_log(fixture("pytest_fail.log"))
    assert res["framework"] == "pytest" and res["summary"] == {"failed": 1, "passed": 1, "error": 1}
    total, client = res["failures"]
    assert (total["test_id"], total["file"], total["line"], total["error_type"]) == (
        "tests/test_api.py::test_total", "tests/test_api.py", 8, "AssertionError")
    assert total["message"] == "assert 3 == 4" and "断言失败" in total["hints"][0]
    assert client["error_type"] == "Error" and "fixture" in client["hints"][0]


def test_parse_jest_and_vitest_logs():
    jest = diagnose_log(fixture("jest_fail.log"))
    assert jest["framework"] == "jest" and jest["summary"] == {"failed": 1, "passed": 2, "total": 3}
    assert jest["failures"][0]["file"] == "src/sum.test.js" and jest["failures"][0]["line"] == 4
    vitest = diagnose_log(fixture("vitest_fail.log"))
    assert vitest["framework"] == "vitest"
    failure = vitest["failures"][0]
    assert failure["test_id"] == "src/math.test.ts > math > divides" and failure["line"] == 9
    assert failure["error_type"] == "TypeError" and "空值" in failure["hints"][0]


def test_parse_jest_json_report():
    res = parse_jest_json(json.loads(fixture("jest_report.json")), Path("/repo"))
    assert res["summary"]["failed"] == 1
    assert [(f["test_id"], f["file"], f["line"]) for f in res["failures"]] == [("src/sum.test.js › sum breaks", "src/sum.test.js", 7)]
    with pytest.raises(PluginError):
        parse_jest_json({"nope": 1})


def test_parse_junit_errors():
    with pytest.raises(PluginError):
        parse_junit("<not xml")
    empty = parse_junit("<testsuites><testsuite tests='0'/></testsuites>")
    assert empty["summary"]["total"] == 0 and "note" in empty["summary"]


def test_actions_log_cleaning_and_generic():
    raw = ("build\tRun tests\t2026-11-03T08:00:00.1234567Z ##[group]Run make\n"
           "build\tRun tests\t2026-11-03T08:00:01.0000000Z \x1b[31merror: linker failed\x1b[0m\n"
           "build\tRun tests\t2026-11-03T08:00:01.5000000Z ##[error]Process completed with exit code 2.\n")
    cleaned = clean_ci_log(raw)
    assert cleaned.splitlines() == ["Run make", "error: linker failed", "Process completed with exit code 2."]
    res = diagnose_log(raw)
    assert res["framework"] == "generic" and res["failures"][0]["message"] == "error: linker failed"
    with pytest.raises(PluginError):
        diagnose_log("   ")
    with pytest.raises(PluginError):
        diagnose_log("x", framework="mocha")


def test_detect_command(tmp_path):
    with pytest.raises(PluginError):
        detect_command(tmp_path)
    write(tmp_path, {"tests/test_x.py": "", "uv.lock": ""})
    assert detect_command(tmp_path) == "uv run pytest"
    js = tmp_path / "js"
    write(js, {"package.json": json.dumps({"scripts": {"test": "vitest"}}), "pnpm-lock.yaml": ""})
    assert detect_command(js) == "pnpm test"
    assert framework_of(["pnpm", "test"], js) == "vitest"
    write(js, {"package.json": json.dumps({"devDependencies": {"jest": "^29"}})})
    assert detect_command(js) == "pnpm exec jest"


def test_run_real_pytest(make_repo):
    root = make_repo({
        "calc.py": "def add(a, b):\n    return a - b\n",
        "test_calc.py": "from calc import add\n\ndef test_add():\n    assert add(2, 2) == 4\n\ndef test_ok():\n    assert True\n",
    })
    repo = resolve_repo(root)
    res = run_tests(repo, f"{sys.executable} -m pytest -q")
    assert res["ok"] and res["passed"] is False and res["framework"] == "pytest"
    assert res["summary"] == {"total": 2, "failed": 1, "skipped": 0, "passed": 1}
    failure = res["failures"][0]
    assert (failure["test_id"], failure["file"], failure["line"]) == ("test_calc.py::test_add", "test_calc.py", 4)
    assert "测试失败" in res["display"]
    only_ok = run_tests(repo, f"{sys.executable} -m pytest -q", paths=["test_calc.py::test_ok"])
    assert only_ok["passed"] is True
    assert not list(root.rglob("__pycache__")) and not (root / ".pytest_cache").exists()


def test_run_generic_and_missing_command(make_repo):
    repo = resolve_repo(make_repo({"README.md": "x\n"}))
    res = run_tests(repo, f"{sys.executable} -c \"import sys; print('error: boom'); sys.exit(3)\"")
    assert res["framework"] == "generic" and res["passed"] is False and res["exit_code"] == 3
    assert res["failures"][0]["message"] == "error: boom"
    with pytest.raises(PluginError):
        run_tests(repo, "definitely-not-a-command-xyz")
    with pytest.raises(PluginError):
        run_tests(repo, "")


def test_pytest_that_never_writes_report(make_repo):
    repo = resolve_repo(make_repo({"README.md": "x\n"}))
    res = run_tests(repo, f"{sys.executable} -m pytest --definitely-bad-flag")
    assert res["ok"] is False and "结构化报告" in res["detail"]


@pytest.fixture
def fake_gh(tmp_path, monkeypatch):
    """PATH 上放一个假的 gh：按参数返回预置输出，并记录调用。"""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "gh_calls.txt"
    runs = [{"databaseId": 11, "conclusion": "success", "name": "CI", "headBranch": "main"},
            {"databaseId": 42, "conclusion": "failure", "name": "CI", "displayTitle": "fix", "headBranch": "feat",
             "headSha": "abc", "createdAt": "2026-11-03T08:00:00Z", "url": "https://github.com/o/r/actions/runs/42"}]
    log = "\n".join("test\tRun pytest\t2026-11-03T08:00:00.0000000Z " + line for line in fixture("pytest_fail.log").splitlines())
    (tmp_path / "runs.json").write_text(json.dumps(runs), encoding="utf-8")
    (tmp_path / "log.txt").write_text(log, encoding="utf-8")
    script = bindir / "gh"
    script.write_text(f"""#!/bin/sh
echo "$@" >> {calls}
case "$*" in
  "run list"*) cat {tmp_path / 'runs.json'} ;;
  *"--log-failed"*) cat {tmp_path / 'log.txt'} ;;
  "run view 7 "*) echo 'boom: not found' >&2; exit 1 ;;
  *) echo unexpected >&2; exit 9 ;;
esac
""", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return calls


def test_ci_failures_with_fake_gh(make_repo, fake_gh):
    repo = resolve_repo(make_repo({"README.md": "x\n"}))
    res = ci_failures(repo, branch="feat")
    assert res["run"]["id"] == 42 and res["run"]["url"].endswith("/42")
    job = res["jobs"][0]
    assert job["job"] == "test" and job["failed_steps"] == ["Run pytest"] and job["framework"] == "pytest"
    assert job["failures"][0]["test_id"] == "tests/test_api.py::test_total"
    calls = fake_gh.read_text().splitlines()
    assert calls[0].startswith("run list") and "--branch feat" in calls[0] and calls[1].startswith("run view 42 --log-failed")
    with pytest.raises(PluginError, match="boom"):
        ci_failures(repo, run_id="7")
    with pytest.raises(PluginError):
        ci_failures(repo, run_id="abc")
