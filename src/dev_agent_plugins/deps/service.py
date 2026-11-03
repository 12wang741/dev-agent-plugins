"""依赖与安全：漏洞（OSV.dev）、许可证、过时程度、升级建议。

- deps_list 只读本地文件；deps_audit / deps_outdated / deps_upgrade_plan 会访问网络，结果里写明访问了哪些服务。
- 只有精确版本（锁文件或 == 固定）才能查漏洞；范围依赖列入 ``skipped`` 并说明原因，不去猜版本。
- 升级建议只给出命令和理由，不修改任何文件。
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from packaging.utils import canonicalize_name

from dev_agent_plugins.deps import versions
from dev_agent_plugins.deps.manifests import Dependency, collect
from dev_agent_plugins.errors import PluginError
from dev_agent_plugins.gitutil import Repo
from dev_agent_plugins.ports import HttpClient

OSV_BATCH = "https://api.osv.dev/v1/querybatch"
OSV_VULN = "https://api.osv.dev/v1/vulns/{id}"
PYPI = "https://pypi.org/pypi/{name}/json"
NPM = "https://registry.npmjs.org/{name}"
OSV_CHUNK = 1000
MAX_VULN_DETAILS = 150
STALE_DAYS = 730
WORKERS = 8

COPYLEFT = re.compile(r"\b(A?GPL|AGPL|SSPL|EUPL|CC-BY-SA|OSL|RPL|CPAL)\b|GNU (Affero )?General Public", re.IGNORECASE)
WEAK_COPYLEFT = re.compile(r"\b(LGPL|MPL|EPL|CDDL)\b|Lesser General Public|Mozilla Public", re.IGNORECASE)
PERMISSIVE = re.compile(r"\b(MIT|BSD|Apache|ISC|Unlicense|0BSD|Zlib|PSF|Python-2\.0|CC0|BlueOak|WTFPL|Artistic|HPND)\b", re.IGNORECASE)


def classify_license(text: str) -> str:
    text = (text or "").strip()
    if not text or text.upper() in {"UNKNOWN", "NONE", "UNLICENSED"} or text.upper().startswith("SEE LICENSE"):
        return "unknown"
    if COPYLEFT.search(text):
        return "copyleft"
    if WEAK_COPYLEFT.search(text):
        return "weak-copyleft"
    if PERMISSIVE.search(text):
        return "permissive"
    return "other"


def _days_since(iso: str) -> int | None:
    if not iso:
        return None
    moment = datetime.fromisoformat(iso)
    return (datetime.now(UTC) - moment).days


class DepsService:
    def __init__(self, http: HttpClient) -> None:
        self.http = http

    # ---- 本地 ----

    def list(self, repo: Repo, include_transitive: bool = False) -> dict[str, Any]:
        found = collect(repo.root)
        deps = found["dependencies"]
        shown = [d for d in deps if d.direct or include_transitive]
        return {"ok": True, "manifests": found["manifests"], "count": len(shown),
                "direct": sum(1 for d in deps if d.direct), "transitive": sum(1 for d in deps if not d.direct),
                "dependencies": [d.as_dict() for d in shown], "unparsed": found["unparsed"],
                "display": f"依赖文件：{', '.join(found['manifests'])}；直接依赖 {sum(1 for d in deps if d.direct)} 个，"
                           f"锁文件里的间接依赖 {sum(1 for d in deps if not d.direct)} 个。"}

    def _select(self, repo: Repo, include_dev: bool, include_transitive: bool) -> tuple[dict[str, Any], list[Dependency]]:
        found = collect(repo.root)
        deps = [d for d in found["dependencies"] if (include_dev or not d.dev) and (include_transitive or d.direct)]
        return found, deps

    # ---- 漏洞 ----

    def _osv(self, deps: list[Dependency]) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
        ids_for: dict[tuple[str, str, str], list[str]] = {}
        for start in range(0, len(deps), OSV_CHUNK):
            chunk = deps[start:start + OSV_CHUNK]
            body = {"queries": [{"package": {"name": d.name, "ecosystem": d.ecosystem}, "version": d.version} for d in chunk]}
            response = self.http.post_json(OSV_BATCH, body)
            if not isinstance(response, dict) or len(response.get("results", [])) != len(chunk):
                raise PluginError("OSV.dev 返回的结果数量和查询不一致。")
            for dep, result in zip(chunk, response["results"]):
                ids = [v["id"] for v in result.get("vulns") or []]
                if ids:
                    ids_for[(dep.ecosystem, dep.name, dep.version)] = ids
        unique = sorted({i for ids in ids_for.values() for i in ids})
        if len(unique) > MAX_VULN_DETAILS:
            raise PluginError(f"命中 {len(unique)} 个漏洞编号，超过一次详情查询的上限 {MAX_VULN_DETAILS}；用 include_transitive=false 或 include_dev=false 缩小范围。")
        with ThreadPoolExecutor(WORKERS) as pool:
            details = dict(zip(unique, pool.map(lambda vid: self.http.get_json(OSV_VULN.format(id=quote(vid))), unique)))
        out: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for key, ids in ids_for.items():
            out[key] = [_vuln_row(vid, details[vid], *key) for vid in ids]
        return out

    def audit(self, repo: Repo, include_dev: bool = True, include_transitive: bool = True,
              licenses: bool = True) -> dict[str, Any]:
        found, deps = self._select(repo, include_dev, include_transitive)
        pinned = [d for d in deps if d.version and versions.parse(d.ecosystem, d.version) is not None]
        skipped = [{"name": d.name, "ecosystem": d.ecosystem, "spec": d.spec,
                    "reason": "没有精确版本（不是锁文件解析结果，也不是 == 固定），无法确定受影响版本" if not d.version
                    else f"版本号 {d.version} 无法解析"} for d in deps if d not in pinned]
        vulns = self._osv(pinned) if pinned else {}
        rows = []
        for dep in pinned:
            hits = vulns.get((dep.ecosystem, dep.name, dep.version), [])
            if hits:
                fixed = [v["fixed"] for v in hits if v["fixed"]]
                rows.append({**dep.as_dict(), "vulnerabilities": hits,
                             "min_fixed_version": versions.max_version(dep.ecosystem, fixed) if fixed else ""})
        services = ["api.osv.dev"]
        license_rows: list[dict[str, Any]] = []
        if licenses:
            direct = [d for d in deps if d.direct]
            meta = self._registry(direct)
            services += sorted({"pypi.org" if d.ecosystem == "PyPI" else "registry.npmjs.org" for d in direct})
            for dep in direct:
                info = meta[dep.key()]
                text = dep.license or (info["license"] if info else "")
                license_rows.append({"name": dep.name, "ecosystem": dep.ecosystem, "license": text or "（未声明）",
                                     "class": classify_license(text) if info or text else "not-found"})
        flagged = [r for r in license_rows if r["class"] in {"copyleft", "weak-copyleft", "unknown", "not-found", "other"}]
        severe = sum(1 for r in rows for v in r["vulnerabilities"] if v["severity"] in {"CRITICAL", "HIGH"})
        return {"ok": True, "manifests": found["manifests"], "checked": len(pinned), "skipped": skipped,
                "vulnerable": rows, "licenses": license_rows, "license_attention": flagged, "services": services,
                "display": f"检查了 {len(pinned)} 个有精确版本的包：{len(rows)} 个有已知漏洞"
                           f"（高危 / 严重 {severe} 条），{len(skipped)} 个因无精确版本跳过"
                           + (f"；许可证需留意 {len(flagged)} 个" if licenses else "") + "。数据来源：" + "、".join(services)}

    # ---- 注册表元数据 ----

    def _registry(self, deps: list[Dependency]) -> dict[tuple[str, str], dict[str, Any] | None]:
        keys = sorted({d.key() for d in deps})
        with ThreadPoolExecutor(WORKERS) as pool:
            return dict(zip(keys, pool.map(self._meta, keys)))

    def _meta(self, key: tuple[str, str]) -> dict[str, Any] | None:
        ecosystem, name = key
        if ecosystem == "PyPI":
            data = self.http.get_json(PYPI.format(name=quote(name)))
            if data is None:
                return None
            info = data["info"]
            releases = {v: min((f["upload_time_iso_8601"] for f in files), default="")
                        for v, files in (data.get("releases") or {}).items() if files and not all(f.get("yanked") for f in files)}
            license_text = info.get("license_expression") or ""
            if not license_text:
                classifiers = [c.split("::")[-1].strip() for c in info.get("classifiers", []) if c.startswith("License ::")]
                raw = (info.get("license") or "").strip()
                license_text = ", ".join(classifiers) or (raw.splitlines()[0][:80] if raw else "")
            return {"latest": info["version"], "released": releases, "license": license_text}
        data = self.http.get_json(NPM.format(name=quote(name, safe="@")))
        if data is None:
            return None
        latest = (data.get("dist-tags") or {}).get("latest", "")
        times = {v: t for v, t in (data.get("time") or {}).items() if v not in {"created", "modified"}}
        version_meta = (data.get("versions") or {}).get(latest, {})
        license_value = version_meta.get("license") or data.get("license") or ""
        if isinstance(license_value, dict):
            license_value = license_value.get("type", "")
        return {"latest": latest, "released": times, "license": str(license_value),
                "deprecated": version_meta.get("deprecated", "")}

    def outdated(self, repo: Repo, include_dev: bool = True) -> dict[str, Any]:
        found, deps = self._select(repo, include_dev, include_transitive=False)
        meta = self._registry(deps)
        rows, missing = [], []
        for dep in deps:
            info = meta[dep.key()]
            if info is None:
                missing.append({"name": dep.name, "ecosystem": dep.ecosystem, "reason": "注册表里找不到（私有包或拼写错误？）"})
                continue
            latest = info["latest"]
            latest_age = _days_since(info["released"].get(latest, ""))
            current = dep.version
            row = {**dep.as_dict(), "latest": latest, "latest_released_days_ago": latest_age,
                   "bump": versions.bump(dep.ecosystem, current, latest) if current else "unknown",
                   "current_released_days_ago": _days_since(info["released"].get(current, "")) if current else None,
                   "possibly_unmaintained": latest_age is not None and latest_age > STALE_DAYS}
            if info.get("deprecated"):
                row["deprecated"] = info["deprecated"][:200]
            if current and versions.newer(dep.ecosystem, latest, current):
                row["behind"] = True
            elif not current:
                row["behind"] = None
                row["note"] = "没有精确版本，无法判断是否落后（锁文件里也没有）"
            else:
                row["behind"] = False
            rows.append(row)
        behind = [r for r in rows if r["behind"]]
        stale = [r for r in rows if r["possibly_unmaintained"]]
        return {"ok": True, "manifests": found["manifests"], "packages": rows, "not_found": missing,
                "stale_threshold_days": STALE_DAYS, "services": sorted({"pypi.org" if d.ecosystem == "PyPI" else "registry.npmjs.org" for d in deps}),
                "display": f"{len(rows)} 个直接依赖：{len(behind)} 个有新版本"
                           f"（major {sum(1 for r in behind if r['bump'] == 'major')}），"
                           f"{len(stale)} 个最新版发布已超过 {STALE_DAYS // 365} 年（可能无人维护）。"}

    def upgrade_plan(self, repo: Repo, include_dev: bool = True) -> dict[str, Any]:
        audit = self.audit(repo, include_dev=include_dev, include_transitive=True, licenses=False)
        outdated = self.outdated(repo, include_dev=include_dev)
        manager = _manager(audit["manifests"])
        steps = []
        for row in audit["vulnerable"]:
            target = row["min_fixed_version"]
            ids = [v["id"] for v in row["vulnerabilities"]]
            worst = min((v["severity"] for v in row["vulnerabilities"]), key=lambda sev: _SEVERITY_RANK.get(sev, 4))
            steps.append({"priority": 1 if worst in {"CRITICAL", "HIGH"} else 2, "name": row["name"],
                          "ecosystem": row["ecosystem"], "from": row["version"], "to": target or "（暂无修复版本）",
                          "reason": f"安全修复 {', '.join(ids[:5])}（{worst}）", "direct": row["direct"],
                          "bump": versions.bump(row["ecosystem"], row["version"], target) if target else "unknown",
                          "command": _command(manager, row["ecosystem"], row["name"], target, row["direct"]) if target else ""})
        security = {s["name"] for s in steps}
        for row in outdated["packages"]:
            if not row["behind"] or row["name"] in security:
                continue
            risk = {"patch": 3, "minor": 3, "major": 4}.get(row["bump"], 4)
            steps.append({"priority": risk, "name": row["name"], "ecosystem": row["ecosystem"], "from": row["version"],
                          "to": row["latest"], "direct": True, "bump": row["bump"],
                          "reason": "主版本升级，先看变更日志里的破坏性改动" if row["bump"] == "major" else "例行升级，风险低",
                          "command": _command(manager, row["ecosystem"], row["name"], row["latest"], True)})
        for row in outdated["packages"]:
            if row["possibly_unmaintained"] or row.get("deprecated"):
                steps.append({"priority": 5, "name": row["name"], "ecosystem": row["ecosystem"], "from": row.get("version", ""),
                              "to": "", "direct": True, "bump": "replace?", "command": "",
                              "reason": row.get("deprecated") or f"最新版已 {row['latest_released_days_ago']} 天没有更新，考虑替代品"})
        steps.sort(key=lambda s: (s["priority"], s["name"]))
        labels = {1: "立即（高危漏洞）", 2: "尽快（漏洞）", 3: "例行（补丁 / 次版本）", 4: "计划（主版本）", 5: "评估（停更 / 废弃）"}
        lines = ["# 依赖升级计划", ""]
        for priority, label in labels.items():
            group = [s for s in steps if s["priority"] == priority]
            if group:
                lines += [f"## {label}", *[f"- {s['name']} {s['from'] or '?'} → {s['to'] or '—'}：{s['reason']}"
                                           + (f"  `{s['command']}`" if s["command"] else "") for s in group], ""]
        if len(lines) == 2:
            lines.append("没有需要升级的依赖。")
        lines.append("升级后运行测试（tests_run），并在一个单独的提交里完成，方便回滚。")
        return {"ok": True, "steps": steps, "markdown": "\n".join(lines), "skipped": audit["skipped"],
                "services": sorted(set(audit["services"]) | set(outdated["services"])),
                "display": f"升级建议 {len(steps)} 项（安全修复 {len(security)} 项）。没有修改任何文件。"}


_SEVERITY_RANK = {"CRITICAL": 0, "HIGH": 1, "MODERATE": 2, "MEDIUM": 2, "LOW": 3, "UNKNOWN": 4}


def _vuln_row(vid: str, detail: dict[str, Any] | None, ecosystem: str, name: str, current: str) -> dict[str, Any]:
    if detail is None:
        return {"id": vid, "summary": "（OSV 没有该编号的详情）", "severity": "UNKNOWN", "fixed": "", "aliases": [],
                "url": f"https://osv.dev/vulnerability/{vid}"}
    severity = str((detail.get("database_specific") or {}).get("severity", "") or "").upper()
    if not severity:
        for affected in detail.get("affected", []):
            sev = (affected.get("ecosystem_specific") or {}).get("severity") or (affected.get("database_specific") or {}).get("severity")
            if sev:
                severity = str(sev).upper()
                break
    if not severity and detail.get("severity"):
        severity = "CVSS:" + detail["severity"][0].get("score", "")[:60]
    fixed = []
    for affected in detail.get("affected", []):
        package = affected.get("package", {})
        if package.get("ecosystem") != ecosystem:
            continue
        pkg = package.get("name", "")
        if (canonicalize_name(pkg) if ecosystem == "PyPI" else pkg) != name:
            continue
        for rng in affected.get("ranges", []):
            fixed += [e["fixed"] for e in rng.get("events", []) if "fixed" in e]
    return {"id": vid, "aliases": [a for a in detail.get("aliases", []) if a.startswith("CVE-")][:3],
            "summary": (detail.get("summary") or detail.get("details", "")[:160]).strip(),
            "severity": severity if severity in _SEVERITY_RANK else (severity or "UNKNOWN"),
            "fixed": versions.min_newer(ecosystem, fixed, current),
            "url": f"https://osv.dev/vulnerability/{vid}"}


def _manager(manifests: list[str]) -> dict[str, str]:
    return {"PyPI": "uv" if "uv.lock" in manifests else "pip", "npm": "npm"}


def _command(manager: dict[str, str], ecosystem: str, name: str, version: str, direct: bool) -> str:
    if ecosystem == "PyPI":
        if manager["PyPI"] == "uv":
            return f"uv add '{name}>={version}'" if direct else f"uv lock --upgrade-package '{name}=={version}'"
        return f"pip install '{name}>={version}'（并更新 requirements 文件）"
    return f"npm install {name}@^{version}" if direct else f"npm update {name}（或用 overrides 固定 {name}@{version}）"
