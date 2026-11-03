"""任务计划 + git 检查点。

- 计划持久化在状态存储（键 ``tp-<仓库 id>``），进程中断后用 plan_resume 接着做。
- 创建计划时从当前 HEAD 开一个工作分支 ``dap/<标题>-<id>``；之后所有提交都只发生在这个分支上。
- 每完成一步：先跑测试命令，通过（或显式 ``allow_failing_tests``）且改动里没有疑似密钥，才 ``git add -A`` 并提交一个检查点。
  提交走正常的 git 流程（hooks、签名配置照常生效），不使用 ``--no-verify``。
- 回滚只在工作分支上、只回到本计划的检查点（必须是 HEAD 的祖先）：先建备份分支 ``dap-backup/...``，
  有未提交改动时要求 ``discard_uncommitted``（并先 ``git stash`` 保存），然后 ``reset --hard``。
- 从不 force push、不改动用户自己的分支历史、不自动合并；plan_close 只给出合并建议。
"""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime
from typing import Any

from dev_agent_plugins.errors import PluginError
from dev_agent_plugins.gitutil import (
    Repo,
    current_branch,
    dirty_files,
    git,
    git_ok,
    head_sha,
    require_git,
)
from dev_agent_plugins.ports import StateStore
from dev_agent_plugins.secrets_scan import scan
from dev_agent_plugins.testdiag.runner import detect_command, run_tests

NO_TESTS = "none"
MAX_STEPS = 50


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:30].strip("-") or "task"


class TaskPlans:
    def __init__(self, store: StateStore, default_test_command: str = "") -> None:
        self.store = store
        self.default_test_command = default_test_command

    # ---- 存取 ----

    def _load(self, repo: Repo) -> dict[str, Any]:
        return self.store.load(f"tp-{repo.id}") or {"plans": {}, "active": ""}

    def _save(self, repo: Repo, data: dict[str, Any]) -> None:
        self.store.save(f"tp-{repo.id}", data)

    def _plan(self, data: dict[str, Any], plan_id: str) -> dict[str, Any]:
        plan_id = plan_id or data["active"]
        if not plan_id:
            raise PluginError("没有进行中的计划；先用 plan_create 创建。")
        if plan_id not in data["plans"]:
            raise PluginError(f"没有计划 {plan_id}。")
        return data["plans"][plan_id]

    @staticmethod
    def _step(plan: dict[str, Any], step: int) -> dict[str, Any]:
        for row in plan["steps"]:
            if row["id"] == step:
                return row
        raise PluginError(f"计划 {plan['id']} 没有第 {step} 步（现有：{', '.join(str(s['id']) for s in plan['steps'])}）。")

    @staticmethod
    def _next(plan: dict[str, Any]) -> dict[str, Any] | None:
        return next((s for s in plan["steps"] if s["status"] in {"in_progress", "pending"}), None)

    @staticmethod
    def _require_open(plan: dict[str, Any]) -> None:
        if plan["status"] != "open":
            raise PluginError(f"计划 {plan['id']} 已经 {plan['status']}。")

    @staticmethod
    def _on_branch(repo: Repo, plan: dict[str, Any]) -> dict[str, Any] | None:
        branch = current_branch(repo.root)
        if branch != plan["branch"]:
            return {"ok": False, "detail": f"当前在 {branch or '分离 HEAD'}，不在计划的工作分支 {plan['branch']} 上；"
                                           "先用 plan_resume 切回工作分支。"}
        return None

    # ---- 操作 ----

    def create(self, repo: Repo, title: str, steps: list[Any], goal: str = "", test_command: str = "") -> dict[str, Any]:
        require_git(repo)
        title = title.strip()
        if not title or len(title) > 120:
            raise PluginError("title 需要 1–120 个字符。")
        rows = [_step_in(raw) for raw in steps]
        if not rows or len(rows) > MAX_STEPS:
            raise PluginError(f"steps 需要 1–{MAX_STEPS} 步。")
        data = self._load(repo)
        open_plans = [p["id"] for p in data["plans"].values() if p["status"] == "open"]
        if open_plans:
            return {"ok": False, "detail": f"已有进行中的计划 {', '.join(open_plans)}：先 plan_resume 继续，或 plan_close 结束它。"}
        dirty = dirty_files(repo.root)
        if dirty:
            return {"ok": False, "dirty_files": dirty[:30],
                    "detail": "工作区有未提交的改动，先提交或 stash（计划的第一个检查点不能混入无关改动）。"}
        command = (test_command or self.default_test_command).strip() or detect_command(repo.root)
        plan_id = f"p-{secrets.token_hex(3)}"
        branch = f"dap/{_slug(title)}-{plan_id[2:]}"
        base_branch, base_sha = current_branch(repo.root), head_sha(repo.root)
        git(repo.root, "switch", "-c", branch)
        plan = {"id": plan_id, "title": title, "goal": goal.strip(), "status": "open", "branch": branch,
                "base_branch": base_branch, "base_sha": base_sha, "test_command": command,
                "steps": [{"id": n, **row, "status": "pending", "checkpoint": None, "notes": ""} for n, row in enumerate(rows, 1)],
                "next_id": len(rows) + 1, "created_at": _now(), "updated_at": _now(),
                "log": [{"at": _now(), "event": "created", "sha": base_sha}]}
        data["plans"][plan_id] = plan
        data["active"] = plan_id
        self._save(repo, data)
        return {"ok": True, "plan": _public(plan),
                "display": f"已创建计划 {plan_id}「{title}」，共 {len(rows)} 步，工作分支 {branch}（基于 {base_branch or base_sha[:8]}），"
                           f"测试命令：{command}"}

    def status(self, repo: Repo, plan_id: str = "") -> dict[str, Any]:
        require_git(repo)
        data = self._load(repo)
        plan = self._plan(data, plan_id)
        return {"ok": True, "plan": _public(plan), "git": self._git_state(repo, plan), "next_step": self._next(plan)}

    def _git_state(self, repo: Repo, plan: dict[str, Any]) -> dict[str, Any]:
        branch = current_branch(repo.root)
        last = _last_checkpoint(plan)
        head = head_sha(repo.root)
        state: dict[str, Any] = {"current_branch": branch, "on_work_branch": branch == plan["branch"], "head": head,
                                 "last_checkpoint": last, "dirty_files": dirty_files(repo.root)[:30],
                                 "work_branch_exists": git_ok(repo.root, "rev-parse", "--verify", "--quiet",
                                                              f"refs/heads/{plan['branch']}")}
        if state["work_branch_exists"]:
            tip = git(repo.root, "rev-parse", f"refs/heads/{plan['branch']}").strip()
            state["commits_after_checkpoint"] = git(repo.root, "log", "--oneline", f"{last}..{tip}").splitlines()[:20]
        return state

    def resume(self, repo: Repo, plan_id: str = "") -> dict[str, Any]:
        require_git(repo)
        data = self._load(repo)
        plan = self._plan(data, plan_id)
        self._require_open(plan)
        state = self._git_state(repo, plan)
        if not state["work_branch_exists"]:
            return {"ok": False, "detail": f"工作分支 {plan['branch']} 不存在了（被删除？），无法继续；用 plan_close 结束该计划。"}
        switched = False
        if not state["on_work_branch"]:
            if state["dirty_files"]:
                return {"ok": False, "dirty_files": state["dirty_files"],
                        "detail": f"当前在 {state['current_branch'] or '分离 HEAD'} 且有未提交改动，切回 {plan['branch']} 前先处理它们。"}
            git(repo.root, "switch", plan["branch"])
            switched = True
            state = self._git_state(repo, plan)
        data["active"] = plan["id"]
        plan["log"].append({"at": _now(), "event": "resumed"})
        self._save(repo, data)
        diffstat = git(repo.root, "diff", "--stat", "HEAD").strip() if state["dirty_files"] else ""
        nxt = self._next(plan)
        done = sum(1 for s in plan["steps"] if s["status"] == "done")
        lines = [f"继续计划 {plan['id']}「{plan['title']}」：已完成 {done}/{len(plan['steps'])} 步" + ("，已切回工作分支" if switched else "") + "。"]
        if nxt:
            lines.append(f"下一步：第 {nxt['id']} 步 {nxt['title']}（{nxt['status']}）")
        if state["dirty_files"]:
            lines.append(f"上次检查点之后有 {len(state['dirty_files'])} 个文件未提交——可能是中断前做到一半的工作，先检查再继续。")
        if state.get("commits_after_checkpoint"):
            lines.append(f"工作分支在上次检查点之后还有 {len(state['commits_after_checkpoint'])} 个不是检查点的提交。")
        return {"ok": True, "plan": _public(plan), "git": state, "uncommitted_diffstat": diffstat, "next_step": nxt,
                "display": "\n".join(lines)}

    def start_step(self, repo: Repo, step: int, plan_id: str = "") -> dict[str, Any]:
        data = self._load(repo)
        plan = self._plan(data, plan_id)
        self._require_open(plan)
        row = self._step(plan, step)
        if row["status"] in {"done", "skipped"}:
            return {"ok": False, "detail": f"第 {step} 步已经 {row['status']}。"}
        for other in plan["steps"]:
            if other["status"] == "in_progress" and other["id"] != step:
                other["status"] = "pending"
        row["status"] = "in_progress"
        plan["updated_at"] = _now()
        self._save(repo, data)
        return {"ok": True, "step": row, "display": f"开始第 {step} 步：{row['title']}"}

    def checkpoint(self, repo: Repo, step: int, plan_id: str = "", message: str = "", notes: str = "",
                   allow_failing_tests: bool = False) -> dict[str, Any]:
        require_git(repo)
        data = self._load(repo)
        plan = self._plan(data, plan_id)
        self._require_open(plan)
        row = self._step(plan, step)
        if row["status"] in {"done", "skipped"}:
            return {"ok": False, "detail": f"第 {step} 步已经 {row['status']}，不需要再提交检查点。"}
        wrong = self._on_branch(repo, plan)
        if wrong:
            return wrong
        tests: dict[str, Any] = {"skipped": True}
        if plan["test_command"] != NO_TESTS:
            result = run_tests(repo, plan["test_command"])
            if not result["ok"]:
                return {"ok": False, "detail": "测试没能运行：" + result["detail"], "tests": result}
            tests = {"passed": result["passed"], "summary": result["summary"], "framework": result["framework"]}
            if not result["passed"] and not allow_failing_tests:
                return {"ok": False, "detail": "测试没有通过，未提交检查点。修好后再调用；确实要先记录进度时传 allow_failing_tests=true。",
                        "tests": result}
        hits = _scan_worktree(repo)
        if hits:
            return {"ok": False, "secrets": hits,
                    "detail": "改动里有疑似密钥，未提交。移除（改用环境变量 / 密钥管理）后再试；误报的话把值改成明显的占位符。"}
        git(repo.root, "add", "-A")
        subject = f"dap: step {step}: {(message or row['title']).strip()}"[:120]
        body = f"Plan: {plan['id']} {plan['title']}\nTests: " + (
            "skipped" if tests.get("skipped") else ("passed" if tests["passed"] else "FAILING (allowed)"))
        git(repo.root, "commit", "--allow-empty", "-m", subject, "-m", body, timeout=600)
        sha = head_sha(repo.root)
        row.update({"status": "done", "checkpoint": {"sha": sha, "at": _now(), "tests": tests}})
        if notes:
            row["notes"] = notes.strip()[:1000]
        plan["log"].append({"at": _now(), "event": "checkpoint", "step": step, "sha": sha})
        plan["updated_at"] = _now()
        self._save(repo, data)
        nxt = self._next(plan)
        return {"ok": True, "step": row, "sha": sha, "tests": tests, "next_step": nxt,
                "display": f"第 {step} 步完成，检查点 {sha[:8]}" + ("（测试未通过，已按要求提交）" if tests.get("passed") is False else "")
                           + (f"。下一步：第 {nxt['id']} 步 {nxt['title']}" if nxt else "。所有步骤已完成，可以 plan_close。")}

    def rollback(self, repo: Repo, to_step: int, plan_id: str = "", discard_uncommitted: bool = False) -> dict[str, Any]:
        """回到第 ``to_step`` 步的检查点（``to_step=0`` 表示计划开始时的状态）。之后的步骤重置为 pending。"""
        require_git(repo)
        data = self._load(repo)
        plan = self._plan(data, plan_id)
        self._require_open(plan)
        wrong = self._on_branch(repo, plan)
        if wrong:
            return wrong
        if to_step == 0:
            target = plan["base_sha"]
        else:
            row = self._step(plan, to_step)
            if not row["checkpoint"]:
                return {"ok": False, "detail": f"第 {to_step} 步没有检查点。"}
            target = row["checkpoint"]["sha"]
        if not git_ok(repo.root, "merge-base", "--is-ancestor", target, "HEAD"):
            return {"ok": False, "detail": f"检查点 {target[:8]} 不在当前工作分支的历史里，拒绝回滚。"}
        dirty = dirty_files(repo.root)
        if dirty and not discard_uncommitted:
            return {"ok": False, "dirty_files": dirty[:30],
                    "detail": "有未提交的改动；确认要丢弃时传 discard_uncommitted=true（会先 git stash 保存一份）。"}
        stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        backup = f"dap-backup/{plan['id']}-{stamp}"
        suffix = 1
        while git_ok(repo.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{backup}"):
            suffix += 1
            backup = f"dap-backup/{plan['id']}-{stamp}-{suffix}"
        git(repo.root, "branch", backup, "HEAD")
        stash = ""
        if dirty:
            git(repo.root, "stash", "push", "--include-untracked", "-m", f"dap rollback {plan['id']} {stamp}")
            stash = git(repo.root, "rev-parse", "stash@{0}").strip()
        git(repo.root, "reset", "--hard", target)
        position = next((i for i, s in enumerate(plan["steps"]) if s["id"] == to_step), -1)
        reset_steps = []
        for row in plan["steps"][position + 1:]:
            if row["status"] == "done" or row["status"] == "in_progress":
                row.update({"status": "pending", "checkpoint": None})
                reset_steps.append(row["id"])
        plan["log"].append({"at": _now(), "event": "rollback", "to_step": to_step, "sha": target, "backup": backup, "stash": stash})
        plan["updated_at"] = _now()
        self._save(repo, data)
        return {"ok": True, "head": target, "backup_branch": backup, "stash": stash, "reset_steps": reset_steps,
                "display": f"已回到{'计划开始' if to_step == 0 else f'第 {to_step} 步的检查点'} {target[:8]}；"
                           f"回滚前的状态保存在分支 {backup}" + (f"，未提交的改动在 stash {stash[:8]}" if stash else "") + "。"}

    def revise(self, repo: Repo, operations: list[dict[str, Any]], plan_id: str = "") -> dict[str, Any]:
        data = self._load(repo)
        plan = self._plan(data, plan_id)
        self._require_open(plan)
        applied = []
        for op in operations:
            kind = op.get("op")
            if kind == "add":
                row = {"id": plan["next_id"], **_step_in({"title": op.get("title", ""), "detail": op.get("detail", "")}),
                       "status": "pending", "checkpoint": None, "notes": ""}
                plan["next_id"] += 1
                after = op.get("after")
                index = len(plan["steps"]) if after is None else next(
                    (i + 1 for i, s in enumerate(plan["steps"]) if s["id"] == after), None)
                if index is None:
                    raise PluginError(f"after={after} 不是现有步骤。")
                plan["steps"].insert(index, row)
                applied.append(f"新增第 {row['id']} 步：{row['title']}")
            elif kind in {"skip", "edit"}:
                row = self._step(plan, int(op.get("step", -1)))
                if row["status"] == "done":
                    raise PluginError(f"第 {row['id']} 步已完成，不能{'跳过' if kind == 'skip' else '修改'}（需要的话先 plan_rollback）。")
                if kind == "skip":
                    row["status"] = "skipped"
                    row["notes"] = str(op.get("reason", ""))[:500]
                    applied.append(f"跳过第 {row['id']} 步")
                else:
                    changes = _step_in({"title": op.get("title") or row["title"], "detail": op.get("detail", row["detail"])})
                    row.update(changes)
                    applied.append(f"修改第 {row['id']} 步：{row['title']}")
            else:
                raise PluginError(f"未知操作 {kind!r}：只支持 add / skip / edit。")
        if len(plan["steps"]) > MAX_STEPS:
            raise PluginError(f"计划最多 {MAX_STEPS} 步。")
        plan["log"].append({"at": _now(), "event": "revised", "changes": applied})
        plan["updated_at"] = _now()
        self._save(repo, data)
        return {"ok": True, "plan": _public(plan), "display": "；".join(applied) or "没有变化"}

    def close(self, repo: Repo, plan_id: str = "", outcome: str = "completed") -> dict[str, Any]:
        if outcome not in {"completed", "abandoned"}:
            raise PluginError("outcome 只能是 completed 或 abandoned。")
        data = self._load(repo)
        plan = self._plan(data, plan_id)
        self._require_open(plan)
        pending = [s["id"] for s in plan["steps"] if s["status"] in {"pending", "in_progress"}]
        if outcome == "completed" and pending:
            return {"ok": False, "detail": f"还有未完成的步骤 {pending}：完成、plan_revise 跳过，或用 outcome=abandoned。"}
        plan["status"] = outcome
        plan["log"].append({"at": _now(), "event": outcome})
        plan["updated_at"] = _now()
        if data["active"] == plan["id"]:
            data["active"] = ""
        self._save(repo, data)
        base = plan["base_branch"] or plan["base_sha"][:12]
        merge = (f"git switch {base} && git merge --squash {plan['branch']}" if plan["base_branch"]
                 else f"基于分离的 HEAD {base} 创建的，请自行决定合并目标")
        return {"ok": True, "plan": _public(plan), "branch": plan["branch"],
                "display": f"计划 {plan['id']} 已标记为 {outcome}。工作分支 {plan['branch']} 原样保留，没有合并也没有删除。"
                           + (f"\n合并示例（请自行确认后执行）：{merge}" if outcome == "completed" else "")}


def _step_in(raw: Any) -> dict[str, str]:
    if isinstance(raw, str):
        raw = {"title": raw}
    if not isinstance(raw, dict):
        raise PluginError("每一步是字符串或 {title, detail}。")
    title = str(raw.get("title", "")).strip()
    if not title or len(title) > 200:
        raise PluginError("步骤标题需要 1–200 个字符。")
    return {"title": title, "detail": str(raw.get("detail", "") or "").strip()[:2000]}


def _last_checkpoint(plan: dict[str, Any]) -> str:
    done = [s["checkpoint"]["sha"] for s in plan["steps"] if s["checkpoint"]]
    return done[-1] if done else plan["base_sha"]


def _public(plan: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in plan.items() if k not in {"log", "next_id"}} | {"recent_log": plan["log"][-5:]}


def _scan_worktree(repo: Repo) -> list[dict[str, Any]]:
    """检查将要提交的内容（已跟踪文件相对 HEAD 的新增行 + 未跟踪文件），不改动暂存区。"""
    hits = []
    diff = git(repo.root, "diff", "HEAD", "--unified=0", "--no-color", "--no-ext-diff")
    current = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else ""
        elif line.startswith("+") and current:
            hits += [{"file": current, "rule": h.rule, "value": h.redacted} for h in scan(line[1:])]
    for name in git(repo.root, "ls-files", "-z", "--others", "--exclude-standard").split("\0"):
        path = repo.root / name
        if name and path.is_file() and path.stat().st_size <= 1_000_000:
            text = path.read_bytes().decode("utf-8", "replace")
            hits += [{"file": name, "line": h.line, "rule": h.rule, "value": h.redacted} for h in scan(text)]
    return hits[:20]
