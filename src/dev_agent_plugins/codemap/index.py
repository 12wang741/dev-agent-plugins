"""代码库地图：按文件内容哈希增量缓存的符号索引，以及定义查找、调用方、改动影响、仓库概览。

所有「谁调用了它」都是**按名字**匹配（tree-sitter 只看语法，不做类型解析）：同名函数会混在一起，
动态调用（getattr、字符串分发）看不到。结果里的 ``precision`` 字段如实说明这一点。
"""

from __future__ import annotations

import hashlib
import posixpath
import re
from collections import Counter, defaultdict
from typing import Any

from dev_agent_plugins.codemap.parser import EXTRACTOR_VERSION, extract, language_for
from dev_agent_plugins.errors import PluginError
from dev_agent_plugins.gitutil import Repo, list_files
from dev_agent_plugins.ports import StateStore

MAX_FILE_BYTES = 1_000_000
PRECISION = "按名字匹配，未做类型解析：同名符号会合并，动态调用（反射、字符串分发）检测不到。"
_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]+\.py$|_test\.py$|\.(test|spec)\.[cm]?[jt]sx?$")
_JS_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")


def is_test_path(path: str) -> bool:
    return bool(_TEST_PATH.search(path))


def python_module(path: str) -> str:
    parts = path[:-3].split("/") if path.endswith(".py") else path.split("/")
    if parts and parts[0] in {"src", "lib"} and len(parts) > 1:
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


class CodeMap:
    def __init__(self, store: StateStore) -> None:
        self.store = store

    def _key(self, repo: Repo) -> str:
        return f"codemap-{repo.id}"

    def refresh(self, repo: Repo) -> tuple[dict[str, Any], dict[str, int]]:
        """更新缓存：内容哈希没变的文件直接复用，删除的文件移出索引。返回 (索引, 统计)。"""
        cached = self.store.load(self._key(repo))
        old_files = cached["files"] if cached and cached.get("version") == EXTRACTOR_VERSION else {}
        files: dict[str, Any] = {}
        stats = {"parsed": 0, "reused": 0, "removed": 0, "skipped_large": 0}
        for rel in list_files(repo):
            lang = language_for(rel)
            if lang is None:
                continue
            data = (repo.root / rel).read_bytes()
            if len(data) > MAX_FILE_BYTES:
                stats["skipped_large"] += 1
                continue
            digest = hashlib.sha1(data).hexdigest()
            previous = old_files.get(rel)
            if previous and previous["sha1"] == digest:
                files[rel] = previous
                stats["reused"] += 1
                continue
            files[rel] = {"sha1": digest, "lang": lang, **extract(data, lang)}
            stats["parsed"] += 1
        stats["removed"] = len(set(old_files) - set(files))
        index = {"version": EXTRACTOR_VERSION, "root": str(repo.root), "files": files}
        if stats["parsed"] or stats["removed"] or not cached or cached.get("version") != EXTRACTOR_VERSION:
            self.store.save(self._key(repo), index)
        return index, stats

    # ---- 查询 ----

    def find_definition(self, repo: Repo, name: str, limit: int = 20) -> dict[str, Any]:
        name = _clean_name(name)
        index, stats = self.refresh(repo)
        rows = _definitions(index, name)
        return {"ok": True, "name": name, "count": len(rows), "definitions": rows[:limit], "cache": stats}

    def who_calls(self, repo: Repo, name: str, limit: int = 50) -> dict[str, Any]:
        name = _clean_name(name)
        index, stats = self.refresh(repo)
        sites = _call_sites(index, name.rsplit(".", 1)[-1])
        callers = sorted({f"{s['path']}::{s['in']}" for s in sites})
        return {"ok": True, "name": name, "count": len(sites), "sites": sites[:limit], "truncated": len(sites) > limit,
                "caller_functions": callers[:limit], "defined_in": [f"{d['path']}:{d['line']}" for d in _definitions(index, name)],
                "precision": PRECISION, "cache": stats}

    def file_outline(self, repo: Repo, path: str) -> dict[str, Any]:
        index, stats = self.refresh(repo)
        rel = _rel(repo, path)
        entry = index["files"].get(rel)
        if entry is None:
            raise PluginError(f"索引里没有 {rel}（只支持 .py / .js / .jsx / .ts / .tsx，且文件要被 git 跟踪或未被忽略）。")
        return {"ok": True, "path": rel, "lang": entry["lang"], "symbols": [
            {k: s[k] for k in ("qualname", "kind", "line", "end_line", "signature")} for s in entry["symbols"]],
            "imports": [i["module"] for i in entry["imports"]], "parse_errors": entry["errors"], "cache": stats}

    def impact(self, repo: Repo, target: str, depth: int = 3, limit: int = 40) -> dict[str, Any]:
        """改动 ``target``（符号名或文件路径）可能影响到的地方：调用链上游、导入它所在文件的文件、相关测试。"""
        index, stats = self.refresh(repo)
        files = index["files"]
        rel = _rel(repo, target) if ("/" in target or language_for(target)) else None
        if rel is not None and rel in files:
            seeds = [s["name"] for s in files[rel]["symbols"] if s["top_level"]]
            def_files = {rel}
            kind = "file"
        else:
            name = _clean_name(target)
            defs = _definitions(index, name)
            if not defs:
                raise PluginError(f"没有找到 {target} 的定义（符号名或支持的源文件路径）。")
            seeds = [name.rsplit(".", 1)[-1]]
            def_files = {d["path"] for d in defs}
            kind = "symbol"
        levels: list[list[dict[str, Any]]] = []
        seen_names = set(seeds)
        frontier = seeds
        for _ in range(max(1, min(depth, 5))):
            level: dict[str, dict[str, Any]] = {}
            for callee in frontier:
                for site in _call_sites(index, callee):
                    key = f"{site['path']}::{site['in']}"
                    row = level.setdefault(key, {"caller": key, "calls": set(), "lines": []})
                    row["calls"].add(callee)
                    row["lines"].append(site["line"])
            rows = [{"caller": r["caller"], "calls": sorted(r["calls"]), "lines": sorted(r["lines"])[:5]}
                    for r in sorted(level.values(), key=lambda r: r["caller"])]
            if not rows:
                break
            levels.append(rows[:limit])
            next_names = {r["caller"].split("::", 1)[1].rsplit(".", 1)[-1] for r in rows} - {"<module>"} - seen_names
            seen_names |= next_names
            frontier = sorted(next_names)
            if not frontier:
                break
        importers = sorted({path for path in files if path not in def_files
                            and any(_imports_file(path, imp, target_file, files) for imp in files[path]["imports"]
                                    for target_file in def_files)})
        touched = {r["caller"].split("::", 1)[0] for level in levels for r in level} | set(importers)
        tests = sorted(path for path in touched | def_files if is_test_path(path))
        return {"ok": True, "target": target, "kind": kind, "defined_in": sorted(def_files),
                "callers_by_depth": levels, "importers": importers[:limit], "importer_count": len(importers),
                "tests": tests, "untested": not tests, "precision": PRECISION, "cache": stats}

    def overview(self, repo: Repo, max_files: int = 40) -> dict[str, Any]:
        index, stats = self.refresh(repo)
        files = index["files"]
        langs = Counter(entry["lang"] for entry in files.values())
        dirs: dict[str, dict[str, int]] = defaultdict(lambda: {"files": 0, "symbols": 0, "tests": 0})
        for path, entry in files.items():
            top = "/".join(path.split("/")[:2]) if path.count("/") >= 2 else (path.split("/")[0] if "/" in path else ".")
            dirs[top]["files"] += 1
            dirs[top]["symbols"] += len(entry["symbols"])
            dirs[top]["tests"] += int(is_test_path(path))
        defined = {s["name"] for entry in files.values() for s in entry["symbols"]}
        called = Counter(c["name"] for entry in files.values() for c in entry["calls"] if c["name"] in defined)
        external = Counter(i["module"].split("/")[0] if not i["module"].startswith(".") else "" for path, entry in files.items()
                           for i in entry["imports"] if not i["module"].startswith(".") and not i["level"])
        ranked = sorted(files, key=lambda p: (-sum(called[s["name"]] for s in files[p]["symbols"]), p))
        outline = [{"path": p, "symbols": [f"{s['kind'][0]}:{s['name']}" for s in files[p]["symbols"] if s["top_level"]][:10]}
                   for p in ranked[:max_files] if not is_test_path(p)]
        lines = [f"# 代码库地图：{repo.root.name}", "",
                 f"源文件 {len(files)} 个（" + "，".join(f"{k} {v}" for k, v in langs.most_common()) + "），"
                 f"符号 {sum(len(e['symbols']) for e in files.values())} 个，测试文件 {sum(1 for p in files if is_test_path(p))} 个。", "",
                 "## 目录", *[f"- {d}：{v['files']} 文件，{v['symbols']} 符号" + (f"，{v['tests']} 测试" if v["tests"] else "")
                              for d, v in sorted(dirs.items(), key=lambda kv: -kv[1]["files"])[:25]], "",
                 "## 被调用最多的本仓库符号", *[f"- {name}（{count} 处）" for name, count in called.most_common(15)], "",
                 "## 主要外部依赖（按导入次数）", "，".join(f"{m}×{c}" for m, c in external.most_common(15) if m) or "（无）", "",
                 "## 文件大纲（按被调用次数排序；f 函数 / c 类 / m 方法 / i 接口 / t 类型）",
                 *[f"- {row['path']}：{', '.join(row['symbols']) or '（无顶层符号）'}" for row in outline]]
        return {"ok": True, "markdown": "\n".join(lines), "files": len(files), "languages": dict(langs),
                "parse_error_files": sorted(p for p, e in files.items() if e["errors"])[:20], "cache": stats}

    def symbol_exists(self, repo: Repo, path: str, symbol: str) -> bool:
        """项目记忆的过期检查用：``path`` 里有没有名为 ``symbol``（或限定名）的定义。

        只解析这一个文件（内容没变时复用缓存里的结果），不刷新整个索引，所以会话开始时的检查很快。
        """
        lang = language_for(path)
        file = repo.root / path
        if lang is None or not file.is_file():
            return False
        data = file.read_bytes()
        cached = self.store.load(self._key(repo))
        entry = (cached or {}).get("files", {}).get(path) if (cached or {}).get("version") == EXTRACTOR_VERSION else None
        if entry is None or entry["sha1"] != hashlib.sha1(data).hexdigest():
            entry = extract(data, lang)
        return any(s["qualname"] == symbol or s["name"] == symbol for s in entry["symbols"])

def _clean_name(name: str) -> str:
    name = (name or "").strip()
    if not re.fullmatch(r"[A-Za-z_$#][\w$#]*(\.[A-Za-z_$#][\w$#]*)*", name):
        raise PluginError("name 需要是标识符或用点连接的限定名（如 Parser.parse）。")
    return name


def _rel(repo: Repo, path: str) -> str:
    candidate = (repo.root / path).resolve()  # 绝对路径时 / 运算直接得到它本身
    if not candidate.is_relative_to(repo.root):
        raise PluginError(f"{path} 不在仓库 {repo.root} 里。")
    return candidate.relative_to(repo.root).as_posix()


def _definitions(index: dict[str, Any], name: str) -> list[dict[str, Any]]:
    rows = []
    for path, entry in sorted(index["files"].items()):
        for s in entry["symbols"]:
            if s["qualname"] == name or (("." not in name) and s["name"] == name) or s["qualname"].endswith("." + name):
                rows.append({"path": path, "line": s["line"], "end_line": s["end_line"], "kind": s["kind"],
                             "qualname": s["qualname"], "signature": s["signature"]})
    return rows


def _call_sites(index: dict[str, Any], name: str) -> list[dict[str, Any]]:
    return [{"path": path, "line": c["line"], "in": c["in"], "callee": c["callee"]}
            for path, entry in sorted(index["files"].items()) for c in entry["calls"] if c["name"] == name]


def _imports_file(importer: str, imp: dict[str, Any], target: str, files: dict[str, Any]) -> bool:
    if target.endswith(".py") and importer.endswith(".py"):
        module = imp["module"]
        if imp["level"]:
            folder = importer.split("/")[:-1]
            base = folder[:len(folder) - (imp["level"] - 1)]
            module = python_module("/".join([*base, *(module.split(".") if module else [])]) + ".py")
        target_module = python_module(target)
        if module == target_module:
            return True
        return any(f"{module}.{name}" == target_module for name in imp["names"])
    if target.endswith(_JS_EXT) and importer.endswith(_JS_EXT) and imp["module"].startswith("."):
        base = posixpath.normpath(posixpath.join(posixpath.dirname(importer), imp["module"]))
        stem = target.rsplit(".", 1)[0]
        return base in {target, stem} or (stem.endswith("/index") and base == stem[: -len("/index")])
    return False
