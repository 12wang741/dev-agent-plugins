"""PR 审查：先跑程序化检查，再给出结构化清单，由模型逐条写评语，最后汇总成 Markdown 报告（只保存在本地，不发到任何地方）。"""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dev_agent_plugins.errors import PluginError
from dev_agent_plugins.gitutil import Repo
from dev_agent_plugins.ports import StateStore
from dev_agent_plugins.prreview.checks import run_checks
from dev_agent_plugins.prreview.diff import get_diff, parse_diff
from dev_agent_plugins.stores import write_json_atomic

SEVERITY_ORDER = {"blocker": 0, "warn": 1, "info": 2}
CHECK_TITLES = {"secrets": "密钥与凭据", "conflict": "合并冲突标记", "debug": "调试残留", "tests": "测试覆盖",
                "size": "改动规模", "scope": "改动范围", "large-file": "大文件 / 二进制", "todo": "新增 TODO",
                "dependencies": "依赖变化", "mode": "文件权限"}
CATEGORY_ORDER = {name: n for n, name in enumerate(CHECK_TITLES)}  # 同一严重度内：密钥最先
MANUAL_ITEMS = [
    ("correctness", "正确性：逻辑是否实现了 PR 的目标？边界条件（空值、空集合、并发、时区）有没有处理？"),
    ("errors", "错误处理：错误是在合适的边界统一处理，还是被吞掉 / 层层兜底？失败时用户能看到清楚的信息吗？"),
    ("api", "接口与兼容性：公开函数、CLI、配置、数据格式的改动是否向后兼容？调用方是否都已同步？"),
    ("tests", "测试质量：新测试是否真的覆盖了改动的行为（而不只是跑通）？有没有遗漏的失败路径？"),
    ("security", "安全：外部输入是否校验？有没有注入（SQL / shell / 路径）、权限放宽、敏感信息写日志？"),
    ("readability", "可读性：命名、函数长度、注释是否让下一个人看得懂？有没有可以删掉的死代码？"),
    ("performance", "性能：有没有在循环里做 I/O、N+1 查询、无界的内存增长？"),
]
VERDICTS = {"ok", "issue", "question", "na"}


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class PrReview:
    def __init__(self, store: StateStore, reports_dir: Path) -> None:
        self.store = store
        self.reports_dir = reports_dir

    def review(self, repo: Repo | None, diff_text: str = "", base: str = "", head: str = "HEAD",
               include_uncommitted: bool = False, pr: str = "", max_findings: int = 60) -> dict[str, Any]:
        if diff_text:
            source = "调用方提供的 diff"
        elif repo is None:
            raise PluginError("没有 diff 文本时需要一个仓库。")
        else:
            diff_text, source = get_diff(repo, base, head, include_uncommitted, pr)
        files = parse_diff(diff_text)
        if not files:
            return {"ok": False, "detail": f"{source} 没有改动。"}
        stats, findings = run_checks(files)
        findings.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], f["check"], f["file"], f["line"] or 0))
        items = []
        grouped: dict[str, list[dict[str, Any]]] = {}
        for finding in findings:
            grouped.setdefault(finding["check"], []).append(finding)
        for n, (check, rows) in enumerate(sorted(grouped.items(), key=lambda kv: (
                min(SEVERITY_ORDER[r["severity"]] for r in kv[1]), CATEGORY_ORDER.get(kv[0], len(CATEGORY_ORDER)))), 1):
            severity = min((r["severity"] for r in rows), key=SEVERITY_ORDER.get)
            items.append({"id": f"R{n}", "category": check, "title": CHECK_TITLES.get(check, check), "severity": severity,
                          "evidence": rows[:15], "evidence_count": len(rows),
                          "question": "逐条确认这些发现：真问题（issue）、可接受（ok，说明理由）还是误报（na）？"})
        for n, (category, question) in enumerate(MANUAL_ITEMS, 1):
            items.append({"id": f"M{n}", "category": category, "title": question.split("：")[0], "severity": "review",
                          "question": question, "evidence": [], "evidence_count": 0})
        review_id = f"r-{secrets.token_hex(4)}"
        session = {"id": review_id, "repo": str(repo.root) if repo else None, "source": source, "created_at": _now(), "stats": stats,
                   "items": items, "files": [{"path": f.path, "status": f.status, "added": len(f.added), "removed": f.removed}
                                             for f in files]}
        self.store.save(f"review-{review_id}", session)
        blockers = sum(1 for f in findings if f["severity"] == "blocker")
        warns = sum(1 for f in findings if f["severity"] == "warn")
        return {"ok": True, "review_id": review_id, "source": source, "stats": stats, "files": session["files"][:80],
                "items": items, "findings_total": len(findings), "findings_shown": min(len(findings), max_findings),
                "display": f"审查 {review_id}（{source}）：{stats['files']} 个文件 +{stats['added']}/-{stats['removed']}，"
                           f"程序化检查发现 blocker {blockers}、warn {warns}、info {len(findings) - blockers - warns}。"
                           f"请阅读 diff，对清单 {len(items)} 项逐条写评语后调用 review_report。"}

    def report(self, review_id: str, comments: list[dict[str, Any]], summary: str, verdict: str) -> dict[str, Any]:
        if not re.fullmatch(r"r-[0-9a-f]{8}", review_id):
            raise PluginError("review_id 格式不对（来自 review_diff 的返回）。")
        session = self.store.load(f"review-{review_id}")
        if session is None:
            raise PluginError(f"没有审查 {review_id}。")
        if verdict not in {"approve", "request_changes", "comment"}:
            raise PluginError("verdict 只能是 approve / request_changes / comment。")
        by_id = {}
        for comment in comments:
            item_id, item_verdict = str(comment.get("id", "")), str(comment.get("verdict", ""))
            if item_verdict not in VERDICTS:
                return {"ok": False, "detail": f"{item_id} 的 verdict 只能是 {' / '.join(sorted(VERDICTS))}。"}
            by_id[item_id] = {"verdict": item_verdict, "comment": str(comment.get("comment", "")).strip()}
        unknown = sorted(set(by_id) - {i["id"] for i in session["items"]})
        missing = [i["id"] for i in session["items"] if i["id"] not in by_id or
                   (i["severity"] in {"blocker", "warn"} and not by_id[i["id"]]["comment"])]
        if unknown or missing:
            return {"ok": False, "detail": ("缺少评语：" + "、".join(missing) if missing else "")
                    + ("；未知条目：" + "、".join(unknown) if unknown else "")
                    + "。每一项都需要 verdict，blocker / warn 项还需要写明理由。"}
        open_blockers = [i["id"] for i in session["items"] if i["severity"] == "blocker" and by_id[i["id"]]["verdict"] == "issue"]
        if verdict == "approve" and open_blockers:
            return {"ok": False, "detail": f"{'、'.join(open_blockers)} 是 blocker 且被判定为 issue，不能 approve。"}
        markdown = _render(session, by_id, summary.strip(), verdict)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        path = self.reports_dir / f"{review_id}.md"
        path.write_text(markdown, encoding="utf-8")
        session.update({"comments": by_id, "summary": summary.strip(), "verdict": verdict, "reported_at": _now()})
        write_json_atomic(self.reports_dir / f"{review_id}.json", session)
        issues = sum(1 for c in by_id.values() if c["verdict"] == "issue")
        return {"ok": True, "path": str(path), "markdown": markdown,
                "display": f"审查报告已保存：{path}（结论 {verdict}，{issues} 项问题）。报告没有发到 GitHub；要发表评论请让用户确认后再操作。"}


def _render(session: dict[str, Any], comments: dict[str, dict[str, str]], summary: str, verdict: str) -> str:
    labels = {"approve": "✅ 可以合并", "request_changes": "❌ 需要修改", "comment": "💬 仅评论"}
    marks = {"ok": "✅", "issue": "❌", "question": "❓", "na": "➖"}
    stats = session["stats"]
    lines = [f"# 代码审查：{session['source']}", "",
             f"**结论：{labels[verdict]}** · {stats['files']} 个文件 · +{stats['added']} / -{stats['removed']}", ""]
    if summary:
        lines += [summary, ""]
    for title, ids in (("程序化检查", "R"), ("人工审查清单", "M")):
        rows = [i for i in session["items"] if i["id"].startswith(ids)]
        if not rows:
            continue
        lines += [f"## {title}", ""]
        for item in rows:
            c = comments[item["id"]]
            sev = "" if item["severity"] == "review" else f"（{item['severity']}）"
            lines.append(f"### {marks[c['verdict']]} {item['id']} {item['title']}{sev}")
            for ev in item["evidence"][:8]:
                where = f"`{ev['file']}:{ev['line']}`" if ev["line"] else (f"`{ev['file']}`" if ev["file"] else "")
                lines.append(f"- {where} {ev['message']}".replace("-  ", "- "))
            if item["evidence_count"] > 8:
                lines.append(f"- …另有 {item['evidence_count'] - 8} 处")
            if c["comment"]:
                lines += ["", c["comment"]]
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"
