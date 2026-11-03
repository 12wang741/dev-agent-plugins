from __future__ import annotations

import sys

import pytest
from conftest import resolve_repo, sh, write

from dev_agent_plugins.errors import PluginError

PASSING = {
    "calc.py": "def add(a, b):\n    return a + b\n",
    "test_calc.py": "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
}
PYTEST = f"{sys.executable} -m pytest -q"


@pytest.fixture
def ctx(make_repo, make_app):
    root = make_repo(PASSING)
    app = make_app(root)
    return root, app, resolve_repo(root)


def branch(root):
    return sh(root, "git", "branch", "--show-current").strip()


def log(root, ref="HEAD"):
    return sh(root, "git", "log", "--format=%s", ref).splitlines()


def test_full_flow_with_checkpoints(ctx):
    root, app, repo = ctx
    plans = app.plans
    created = plans.create(repo, "Add multiply", ["implement mul", {"title": "test mul", "detail": "edge cases"}], test_command=PYTEST)
    assert created["ok"]
    work = created["plan"]["branch"]
    assert work.startswith("dap/add-multiply-") and branch(root) == work
    assert plans.start_step(repo, 1)["step"]["status"] == "in_progress"
    write(root, {"calc.py": PASSING["calc.py"] + "\ndef mul(a, b):\n    return a * b\n"})
    cp1 = plans.checkpoint(repo, 1)
    assert cp1["ok"] and cp1["tests"]["passed"] is True
    assert log(root)[0] == "dap: step 1: implement mul"
    assert "Tests: passed" in sh(root, "git", "log", "-1", "--format=%b")
    assert not (root / ".pytest_cache").exists()  # 测试运行没在仓库里留下产物
    write(root, {"test_mul.py": "from calc import mul\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"})
    cp2 = plans.checkpoint(repo, 2, message="cover mul")
    assert cp2["ok"] and cp2["next_step"] is None
    assert log(root)[:2] == ["dap: step 2: cover mul", "dap: step 1: implement mul"]
    assert log(root, "main") == ["initial"]  # 用户的分支没被动过
    closed = plans.close(repo)
    assert closed["ok"] and "git merge --squash" in closed["display"]
    assert branch(root) == work  # 不合并、不切换
    assert plans.create(repo, "Next", ["x"], test_command="none")["ok"]


def test_failing_tests_block_checkpoint(ctx):
    root, app, repo = ctx
    app.plans.create(repo, "Break it", ["change add"], test_command=PYTEST)
    write(root, {"calc.py": "def add(a, b):\n    return a - b\n"})
    res = app.plans.checkpoint(repo, 1)
    assert res["ok"] is False and res["tests"]["passed"] is False
    failure = res["tests"]["failures"][0]
    assert failure["test_id"].endswith("test_add") and failure["file"] == "test_calc.py"
    assert log(root)[0] == "initial"
    allowed = app.plans.checkpoint(repo, 1, allow_failing_tests=True)
    assert allowed["ok"] and "FAILING (allowed)" in sh(root, "git", "log", "-1", "--format=%b")


def test_secret_in_worktree_blocks_checkpoint(ctx):
    root, app, repo = ctx
    app.plans.create(repo, "Config", ["add config"], test_command="none")
    key = "AKIA" + "IOSFODNN7EXAMPLQ"
    write(root, {"settings.py": f"AWS_KEY = '{key}'\n"})
    res = app.plans.checkpoint(repo, 1)
    assert res["ok"] is False and res["secrets"]
    assert key not in str(res)
    assert sh(root, "git", "diff", "--cached", "--name-only") == ""  # 没有动暂存区


def test_create_refuses_dirty_tree_and_second_plan(ctx):
    root, app, repo = ctx
    write(root, {"scratch.py": "x = 1\n"})
    res = app.plans.create(repo, "Plan", ["a"], test_command="none")
    assert res["ok"] is False and "scratch.py" in res["dirty_files"]
    (root / "scratch.py").unlink()
    assert app.plans.create(repo, "Plan", ["a"], test_command="none")["ok"]
    assert app.plans.create(repo, "Other", ["b"], test_command="none")["ok"] is False


def test_checkpoint_only_on_work_branch(ctx):
    root, app, repo = ctx
    app.plans.create(repo, "Plan", ["a"], test_command="none")
    sh(root, "git", "switch", "-q", "main")
    res = app.plans.checkpoint(repo, 1)
    assert res["ok"] is False
    assert log(root, "main") == ["initial"]


def test_rollback_keeps_backup_and_stashes(ctx):
    root, app, repo = ctx
    plans = app.plans
    plans.create(repo, "Three steps", ["one", "two", "three"], test_command="none")
    shas = []
    for n in (1, 2):
        write(root, {f"f{n}.txt": f"{n}\n"})
        shas.append(plans.checkpoint(repo, n)["sha"])
    write(root, {"f3.txt": "wip\n"})
    refused = plans.rollback(repo, 1)
    assert refused["ok"] is False and "f3.txt" in refused["dirty_files"]
    res = plans.rollback(repo, 1, discard_uncommitted=True)
    assert res["ok"] and res["head"] == shas[0] and res["reset_steps"] == [2]
    assert sh(root, "git", "rev-parse", res["backup_branch"]).strip() == shas[1]
    assert res["stash"] and "dap rollback" in sh(root, "git", "stash", "list")
    assert not (root / "f2.txt").exists() and not (root / "f3.txt").exists()
    status = plans.status(repo)
    assert [s["status"] for s in status["plan"]["steps"]] == ["done", "pending", "pending"]
    to_base = plans.rollback(repo, 0)
    assert to_base["ok"] and sh(root, "git", "rev-parse", "HEAD").strip() == sh(root, "git", "rev-parse", "main").strip()


def test_resume_switches_back_and_reports_wip(ctx):
    root, app, repo = ctx
    created = app.plans.create(repo, "Resume me", ["one", "two"], test_command="none")
    write(root, {"a.txt": "a\n"})
    app.plans.checkpoint(repo, 1)
    sh(root, "git", "switch", "-q", "main")
    res = app.plans.resume(repo)
    assert res["ok"] and branch(root) == created["plan"]["branch"] and res["next_step"]["id"] == 2
    write(root, {"b.txt": "half done\n"})
    again = app.plans.resume(repo)
    assert "未提交" in again["display"]


def test_revise_operations(ctx):
    _root, app, repo = ctx
    app.plans.create(repo, "Revise", ["one", "two"], test_command="none")
    res = app.plans.revise(repo, [{"op": "add", "title": "one and a half", "after": 1},
                                  {"op": "skip", "step": 2, "reason": "not needed"},
                                  {"op": "edit", "step": 1, "title": "first"}])
    steps = res["plan"]["steps"]
    assert [(s["id"], s["title"], s["status"]) for s in steps] == [
        (1, "first", "pending"), (3, "one and a half", "pending"), (2, "two", "skipped")]
    with pytest.raises(PluginError):
        app.plans.revise(repo, [{"op": "add", "title": "x", "after": 99}])
    with pytest.raises(PluginError):
        app.plans.revise(repo, [{"op": "rename"}])
    assert app.plans.close(repo)["ok"] is False  # 还有未完成的步骤
    assert app.plans.close(repo, outcome="abandoned")["ok"]


def test_requires_git(make_app, tmp_path):
    folder = tmp_path / "plain"
    folder.mkdir()
    app = make_app(folder)
    with pytest.raises(PluginError):
        app.plans.create(resolve_repo(folder), "x", ["y"], test_command="none")


def test_commit_hooks_are_respected(ctx):
    root, app, repo = ctx
    app.plans.create(repo, "Hooked", ["one"], test_command="none")
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'lint failed' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    write(root, {"x.txt": "x\n"})
    with pytest.raises(PluginError, match="lint failed"):
        app.plans.checkpoint(repo, 1)
    assert log(root)[0] == "initial"
