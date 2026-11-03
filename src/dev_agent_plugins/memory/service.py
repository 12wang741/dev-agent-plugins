"""项目记忆：按仓库保存三类条目——约定（convention）、决定（decision，带原因）、踩过的坑（pitfall）。

- 写入前去重：同类条目标题相同或文本相似度 ≥ ``DUPLICATE_AT`` 时拒绝，并指出已有条目（请用 memory_update 修改它）。
- 写入前查密钥：命中密钥模式就拒绝（记忆会被注入系统提示，绝不能带凭据）。
- 过期检查：条目引用的文件 / 符号在当前代码里找不到时标记 ``stale`` 并写明原因；**从不改写正文**，
  也不会自动恢复为 active——由人或模型确认后用 memory_update 修改正文或显式设回 active。
- 命名空间：存储键 ``pm-<仓库 id>``，放在数据目录 ``project-memory/`` 下，与学习插件的记忆互不相干。
"""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from dev_agent_plugins.codemap.index import CodeMap
from dev_agent_plugins.codemap.parser import language_for
from dev_agent_plugins.errors import PluginError
from dev_agent_plugins.gitutil import Repo
from dev_agent_plugins.ports import StateStore
from dev_agent_plugins.secrets_scan import scan
from dev_agent_plugins.textmatch import jaccard, rank

Kind = Literal["convention", "decision", "pitfall"]
KIND_TITLES = {"convention": "约定与规范", "pitfall": "踩过的坑", "decision": "决定与原因"}
DUPLICATE_AT = 0.6
SIMILAR_AT = 0.35
SUMMARY_CHARS = 4000
_SYMBOL = re.compile(r"^[A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)*$")


class Ref(BaseModel):
    model_config = {"extra": "forbid"}
    path: str = Field(min_length=1, max_length=300, description="仓库内相对路径")
    symbol: str | None = Field(default=None, max_length=120, description="可选：该文件里的函数 / 类名（可写 Class.method）")

    @field_validator("path")
    @classmethod
    def _relative(cls, value: str) -> str:
        value = value.strip().removeprefix("./")
        if value.startswith("/") or ".." in value.split("/"):
            raise ValueError("path 必须是仓库内的相对路径")
        return value

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, value: str | None) -> str | None:
        if value is not None and not _SYMBOL.fullmatch(value):
            raise ValueError("symbol 需要是标识符或限定名")
        return value


class MemoryIn(BaseModel):
    model_config = {"extra": "forbid"}
    kind: Kind
    title: str = Field(min_length=2, max_length=120)
    body: str = Field(min_length=2, max_length=2000)
    rationale: str = Field(default="", max_length=1000)
    refs: list[Ref] = Field(default_factory=list, max_length=10)
    tags: list[str] = Field(default_factory=list, max_length=8)

    @field_validator("tags")
    @classmethod
    def _tags(cls, value: list[str]) -> list[str]:
        return [tag.strip()[:30] for tag in value if tag.strip()]

    @model_validator(mode="after")
    def _decision_needs_rationale(self) -> MemoryIn:
        if self.kind == "decision" and len(self.rationale.strip()) < 2:
            raise ValueError("decision 必须写 rationale（为什么这样决定）")
        return self


class MemoryPatch(BaseModel):
    model_config = {"extra": "forbid"}
    title: str | None = Field(default=None, min_length=2, max_length=120)
    body: str | None = Field(default=None, min_length=2, max_length=2000)
    rationale: str | None = Field(default=None, max_length=1000)
    refs: list[Ref] | None = Field(default=None, max_length=10)
    tags: list[str] | None = Field(default=None, max_length=8)
    status: Literal["active"] | None = Field(default=None, description="只能设回 active（引用必须仍然有效）")


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _errors(exc: ValidationError) -> str:
    return "；".join(f"{'.'.join(str(p) for p in e['loc']) or '参数'}：{e['msg']}" for e in exc.errors())


def _text(entry: dict[str, Any]) -> str:
    return f"{entry['title']}\n{entry['body']}"


class ProjectMemory:
    def __init__(self, store: StateStore, codemap: CodeMap) -> None:
        self.store = store
        self.codemap = codemap

    def _load(self, repo: Repo) -> dict[str, Any]:
        return self.store.load(f"pm-{repo.id}") or {"repo": str(repo.root), "entries": []}

    def _save(self, repo: Repo, data: dict[str, Any]) -> None:
        data["repo"] = str(repo.root)
        self.store.save(f"pm-{repo.id}", data)

    @staticmethod
    def _find(data: dict[str, Any], entry_id: str) -> dict[str, Any]:
        for entry in data["entries"]:
            if entry["id"] == entry_id:
                return entry
        raise PluginError(f"没有记忆条目 {entry_id}。")

    # ---- 校验 ----

    def ref_problems(self, repo: Repo, refs: list[dict[str, Any]]) -> list[str]:
        problems = []
        for ref in refs:
            path = repo.root / ref["path"]
            if not path.exists():
                problems.append(f"文件 {ref['path']} 不存在")
                continue
            symbol = ref.get("symbol")
            if not symbol:
                continue
            if path.is_file() and language_for(ref["path"]):
                found = self.codemap.symbol_exists(repo, ref["path"], symbol)
            else:
                found = path.is_file() and re.search(rf"\b{re.escape(symbol.rsplit('.', 1)[-1])}\b",
                                                     path.read_text(encoding="utf-8", errors="replace")) is not None
            if not found:
                problems.append(f"{ref['path']} 里找不到 {symbol}")
        return problems

    @staticmethod
    def _secret_problems(*texts: str) -> list[str]:
        hits = [hit for text in texts for hit in scan(text)]
        return [f"疑似密钥（{hit.rule}）：{hit.redacted}" for hit in hits]

    def _duplicates(self, data: dict[str, Any], kind: str, title: str, body: str, skip: str = "") -> tuple[list, list]:
        dupes, similar = [], []
        norm = re.sub(r"\s+", " ", title.strip().lower())
        for entry in data["entries"]:
            if entry["id"] == skip or entry["kind"] != kind:
                continue
            score = 1.0 if re.sub(r"\s+", " ", entry["title"].strip().lower()) == norm else jaccard(_text(entry), f"{title}\n{body}")
            row = {"id": entry["id"], "title": entry["title"], "similarity": round(score, 2)}
            if score >= DUPLICATE_AT:
                dupes.append(row)
            elif score >= SIMILAR_AT:
                similar.append(row)
        return dupes, similar

    # ---- 增删改查 ----

    def add(self, repo: Repo, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            item = MemoryIn.model_validate(payload)
        except ValidationError as exc:
            return {"ok": False, "detail": _errors(exc)}
        refs = [ref.model_dump(exclude_none=True) for ref in item.refs]
        problems = self._secret_problems(item.title, item.body, item.rationale) + self.ref_problems(repo, refs)
        if problems:
            return {"ok": False, "detail": "未写入：" + "；".join(problems)}
        data = self._load(repo)
        dupes, similar = self._duplicates(data, item.kind, item.title, item.body)
        if dupes:
            return {"ok": False, "duplicate_of": dupes,
                    "detail": f"与已有条目 {dupes[0]['id']}「{dupes[0]['title']}」重复（相似度 {dupes[0]['similarity']}），"
                              "未写入。需要补充时用 memory_update 修改那一条。"}
        now = _now()
        entry = {"id": f"m-{secrets.token_hex(4)}", **item.model_dump(exclude={"refs"}), "refs": refs,
                 "status": "active", "stale_reason": "", "created_at": now, "updated_at": now}
        data["entries"].append(entry)
        self._save(repo, data)
        return {"ok": True, "entry": entry, "similar": similar,
                "display": f"已记住（{KIND_TITLES[item.kind]}）：{item.title}〔{entry['id']}〕"}

    def update(self, repo: Repo, entry_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            patch = MemoryPatch.model_validate(payload)
        except ValidationError as exc:
            return {"ok": False, "detail": _errors(exc)}
        data = self._load(repo)
        entry = self._find(data, entry_id)
        changes = patch.model_dump(exclude_none=True, exclude={"status", "refs"})
        if patch.refs is not None:
            changes["refs"] = [ref.model_dump(exclude_none=True) for ref in patch.refs]
        if not changes and patch.status is None:
            return {"ok": False, "detail": "没有要修改的字段。"}
        merged = {**entry, **changes}
        if merged["kind"] == "decision" and len(merged.get("rationale", "").strip()) < 2:
            return {"ok": False, "detail": "decision 必须保留 rationale。"}
        problems = self._secret_problems(merged["title"], merged["body"], merged.get("rationale", ""))
        recheck = "refs" in changes or patch.status == "active" or entry["status"] == "stale"
        if recheck:
            problems += self.ref_problems(repo, merged["refs"])
        if problems:
            return {"ok": False, "detail": "未修改：" + "；".join(problems)}
        dupes, _ = self._duplicates(data, entry["kind"], merged["title"], merged["body"], skip=entry_id)
        if dupes:
            return {"ok": False, "duplicate_of": dupes, "detail": f"修改后与 {dupes[0]['id']} 重复，考虑删掉其中一条。"}
        entry.update(changes)
        if entry["status"] == "stale":  # 引用刚重新核对过且有效：这次修改就是人 / 模型的确认
            entry["status"], entry["stale_reason"] = "active", ""
        entry["updated_at"] = _now()
        self._save(repo, data)
        return {"ok": True, "entry": entry, "display": f"已更新〔{entry_id}〕：{entry['title']}（状态 {entry['status']}）"}

    def delete(self, repo: Repo, entry_id: str) -> dict[str, Any]:
        data = self._load(repo)
        entry = self._find(data, entry_id)
        data["entries"].remove(entry)
        self._save(repo, data)
        return {"ok": True, "display": f"已删除〔{entry_id}〕：{entry['title']}"}

    def list(self, repo: Repo, kind: str | None = None, status: str | None = None) -> dict[str, Any]:
        rows = [e for e in self._load(repo)["entries"] if (kind is None or e["kind"] == kind)
                and (status is None or e["status"] == status)]
        return {"ok": True, "repo": str(repo.root), "count": len(rows), "entries": rows}

    def search(self, repo: Repo, query: str, kind: str | None = None, include_stale: bool = False,
               limit: int = 8) -> dict[str, Any]:
        if not query.strip():
            raise PluginError("query 不能为空。")
        entries = [e for e in self._load(repo)["entries"] if (kind is None or e["kind"] == kind)
                   and (include_stale or e["status"] == "active")]
        docs = [" ".join([e["title"], e["body"], e.get("rationale", ""), *e.get("tags", []),
                          *[r["path"] + " " + r.get("symbol", "") for r in e["refs"]]]) for e in entries]
        scored = sorted(((score, e) for score, e in zip(rank(query, docs), entries) if score > 0),
                        key=lambda pair: -pair[0])[:limit]
        return {"ok": True, "query": query, "results": [{**e, "score": score} for score, e in scored]}

    # ---- 过期检查与摘要 ----

    def check(self, repo: Repo) -> dict[str, Any]:
        data = self._load(repo)
        newly, still = [], []
        for entry in data["entries"]:
            if not entry["refs"]:
                continue
            problems = self.ref_problems(repo, entry["refs"])
            if entry["status"] == "stale":
                still.append({"id": entry["id"], "title": entry["title"], "reason": entry["stale_reason"],
                              "now_resolves": not problems})
            elif problems:
                entry["status"], entry["stale_reason"] = "stale", "；".join(problems)
                entry["checked_at"] = _now()
                newly.append({"id": entry["id"], "title": entry["title"], "reason": entry["stale_reason"]})
        if newly:
            self._save(repo, data)
        return {"ok": True, "newly_stale": newly, "stale": still,
                "display": (f"新标记过期 {len(newly)} 条" if newly else "没有新过期的条目")
                + (f"，仍过期 {len(still)} 条（核对后用 memory_update 改正文 / 引用，或设回 active，或 memory_delete）" if still else "")}

    def summary(self, repo: Repo, max_chars: int = SUMMARY_CHARS) -> dict[str, Any]:
        checked = self.check(repo)
        entries = [e for e in self._load(repo)["entries"] if e["status"] == "active"]
        lines = [f"## 项目记忆：{repo.root.name}", ""]
        used = sum(len(line) + 1 for line in lines)
        shown = 0
        for kind in ("convention", "pitfall", "decision"):
            rows = sorted((e for e in entries if e["kind"] == kind), key=lambda e: e["updated_at"], reverse=True)
            if not rows:
                continue
            header = f"### {KIND_TITLES[kind]}"
            block = [header]
            for e in rows:
                body = re.sub(r"\s+", " ", e["body"]).strip()
                line = f"- 〔{e['id']}〕{e['title']}：{body[:200]}"
                if kind == "decision":
                    rationale = re.sub(r"\s+", " ", e["rationale"])
                    line += f"（原因：{rationale[:120]}）"
                if used + len(line) + len(header) + 2 > max_chars:
                    break
                block.append(line)
                used += len(line) + 1
                shown += 1
            if len(block) > 1:
                lines += [*block, ""]
                used += len(header) + 2
        rest = len(entries) - shown
        stale_count = len(checked["newly_stale"]) + len(checked["stale"])
        if not entries:
            lines.append("（还没有记忆。发现项目约定、做出取舍或踩坑后用 memory_add 记下来。）")
        if rest > 0:
            lines.append(f"还有 {rest} 条未列出，用 memory_search 检索。")
        if stale_count:
            lines.append(f"另有 {stale_count} 条因引用的文件 / 符号已变化被标记为过期，未列出；用 memory_list status=stale 查看并核对。")
        return {"ok": True, "markdown": "\n".join(lines).strip(), "active": len(entries), "shown": shown,
                "stale": stale_count}
