"""解析依赖清单：pyproject.toml、requirements*.txt、uv.lock、package.json、package-lock.json。

只读文件，不访问网络。解析不了的行不会被悄悄丢掉，而是放进 ``unparsed`` 返回给调用方。
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from dev_agent_plugins.errors import PluginError

PY_FILES = ("pyproject.toml", "uv.lock")
NPM_FILES = ("package.json", "package-lock.json")


@dataclass
class Dependency:
    ecosystem: str  # "PyPI" / "npm"
    name: str
    spec: str = ""  # 清单里写的范围，如 ">=2.0" / "^1.2.0"
    version: str = ""  # 精确版本（锁文件解析结果或 == 固定），没有则为空
    source: str = ""
    dev: bool = False
    direct: bool = True
    license: str = ""

    def key(self) -> tuple[str, str]:
        return self.ecosystem, self.name

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v not in ("", None)} | {"dev": self.dev, "direct": self.direct}


def _pep508(raw: str, source: str, dev: bool, unparsed: list[dict[str, str]]) -> Dependency | None:
    try:
        req = Requirement(raw)
    except InvalidRequirement as exc:
        unparsed.append({"source": source, "line": raw, "reason": str(exc)[:200]})
        return None
    spec = str(req.specifier)
    pins = [s.version for s in req.specifier if s.operator in {"==", "==="} and "*" not in s.version]
    return Dependency("PyPI", canonicalize_name(req.name), spec, pins[0] if len(req.specifier) == 1 and pins else "",
                      source, dev)


def _poetry_spec(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return str(value.get("version", ""))
    return ""


def parse_pyproject(path: Path, rel: str, unparsed: list[dict[str, str]]) -> list[Dependency]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    out: list[Dependency] = []
    project = data.get("project", {})
    for raw in project.get("dependencies", []):
        if (dep := _pep508(raw, rel, False, unparsed)):
            out.append(dep)
    for group, rows in project.get("optional-dependencies", {}).items():
        for raw in rows:
            if (dep := _pep508(raw, f"{rel} [{group}]", True, unparsed)):
                out.append(dep)
    for group, rows in data.get("dependency-groups", {}).items():
        for raw in rows:
            if isinstance(raw, str) and (dep := _pep508(raw, f"{rel} (group {group})", True, unparsed)):
                out.append(dep)
    for raw in data.get("tool", {}).get("uv", {}).get("dev-dependencies", []):
        if (dep := _pep508(raw, f"{rel} (uv dev)", True, unparsed)):
            out.append(dep)
    poetry = data.get("tool", {}).get("poetry", {})
    sections = [("dependencies", False)] + [(f"group.{g}.dependencies", True) for g in poetry.get("group", {})]
    for section, dev in sections:
        table = poetry
        for part in section.split("."):
            table = table.get(part, {})
        for name, value in table.items():
            if name.lower() == "python":
                continue
            spec = _poetry_spec(value)
            exact = re.fullmatch(r"=*\s*(\d[\w.+-]*)", spec)
            out.append(Dependency("PyPI", canonicalize_name(name), spec, exact.group(1) if exact else "", f"{rel} (poetry)", dev))
    return out


def parse_requirements(path: Path, root: Path, unparsed: list[dict[str, str]], seen: set[Path] | None = None) -> list[Dependency]:
    seen = seen if seen is not None else set()
    resolved = path.resolve()
    if resolved in seen:
        return []
    seen.add(resolved)
    rel = resolved.relative_to(root.resolve()).as_posix() if resolved.is_relative_to(root.resolve()) else str(path)
    dev = bool(re.search(r"dev|test|lint|doc", path.name))
    out: list[Dependency] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = re.sub(r"(^|\s)#.*$", "", line).strip()
        if not line:
            continue
        if line.startswith(("-r ", "--requirement ")):
            target = path.parent / line.split(None, 1)[1]
            if not target.is_file():
                raise PluginError(f"{rel}:{number} 引用的 {target.name} 不存在。")
            out += parse_requirements(target, root, unparsed, seen)
            continue
        if line.startswith(("-", ".", "/")) or "://" in line:
            unparsed.append({"source": f"{rel}:{number}", "line": line, "reason": "选项 / 本地路径 / URL 依赖，不检查"})
            continue
        if (dep := _pep508(line.split(" --hash")[0].rstrip("\\ "), f"{rel}:{number}", dev, unparsed)):
            out.append(dep)
    return out


def parse_uv_lock(path: Path, rel: str) -> list[Dependency]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    out = []
    for package in data.get("package", []):
        source = package.get("source", {})
        if "editable" in source or "virtual" in source or "path" in source or "directory" in source:
            continue  # 项目自身 / 本地包
        out.append(Dependency("PyPI", canonicalize_name(package["name"]), "", str(package.get("version", "")), rel,
                              direct=False))
    return out


def parse_package_json(path: Path, rel: str) -> list[Dependency]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for section, dev in (("dependencies", False), ("devDependencies", True), ("optionalDependencies", False),
                         ("peerDependencies", False)):
        for name, spec in (data.get(section) or {}).items():
            exact = re.fullmatch(r"=?v?(\d+\.\d+\.\d+(?:-[\w.]+)?)", spec.strip())
            out.append(Dependency("npm", name, spec, exact.group(1) if exact else "", f"{rel} ({section})", dev))
    return out


def parse_package_lock(path: Path, rel: str) -> list[Dependency]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    if "packages" in data:
        for key, meta in data["packages"].items():
            if not key or meta.get("link") or "node_modules/" not in key:
                continue
            name = meta.get("name") or key.rsplit("node_modules/", 1)[1]
            if meta.get("version"):
                out.append(Dependency("npm", name, "", meta["version"], rel, bool(meta.get("dev")), False,
                                      str(meta.get("license", "") or "")))
    else:  # lockfileVersion 1
        def walk(deps: dict[str, Any]) -> None:
            for name, meta in deps.items():
                if meta.get("version") and not str(meta["version"]).startswith(("file:", "git", "http")):
                    out.append(Dependency("npm", name, "", meta["version"], rel, bool(meta.get("dev")), False))
                walk(meta.get("dependencies") or {})
        walk(data.get("dependencies") or {})
    return out


def collect(root: Path) -> dict[str, Any]:
    """扫描仓库根目录的依赖文件。返回 ``{"manifests", "dependencies", "unparsed"}``；直接依赖的精确版本取自锁文件。"""
    unparsed: list[dict[str, str]] = []
    found: list[str] = []
    direct: list[Dependency] = []
    locked: list[Dependency] = []
    if (root / "pyproject.toml").is_file():
        found.append("pyproject.toml")
        direct += parse_pyproject(root / "pyproject.toml", "pyproject.toml", unparsed)
    seen: set[Path] = set()
    for req in sorted(root.glob("requirements*.txt")) + sorted((root / "requirements").glob("*.txt")):
        found.append(req.relative_to(root).as_posix())
        direct += parse_requirements(req, root, unparsed, seen)
    if (root / "uv.lock").is_file():
        found.append("uv.lock")
        locked += parse_uv_lock(root / "uv.lock", "uv.lock")
    if (root / "package.json").is_file():
        found.append("package.json")
        direct += parse_package_json(root / "package.json", "package.json")
    if (root / "package-lock.json").is_file():
        found.append("package-lock.json")
        locked += parse_package_lock(root / "package-lock.json", "package-lock.json")
    for other in ("pnpm-lock.yaml", "yarn.lock", "poetry.lock", "Pipfile.lock"):
        if (root / other).is_file():
            unparsed.append({"source": other, "line": "", "reason": "暂不支持该锁文件格式，直接依赖仍按清单检查"})
    if not found:
        raise PluginError(f"{root} 下没有 pyproject.toml / requirements*.txt / uv.lock / package.json / package-lock.json。")
    lock_versions: dict[tuple[str, str], list[Dependency]] = {}
    for dep in locked:
        lock_versions.setdefault(dep.key(), []).append(dep)
    merged: dict[tuple[str, str], Dependency] = {}
    for dep in direct:
        key = dep.key()
        if key in merged:  # 同一个包出现在多个清单：保留第一个，来源合并
            merged[key].source += f", {dep.source}"
            merged[key].dev = merged[key].dev and dep.dev
            continue
        if not dep.version and key in lock_versions:
            dep.version = lock_versions[key][0].version
        same = [d for d in lock_versions.get(key, []) if d.version == dep.version and d.license]
        dep.license = dep.license or (same[0].license if same else "")
        merged[key] = dep
    transitive = []
    for key, rows in lock_versions.items():
        for dep in {d.version: d for d in rows}.values():
            if key in merged and merged[key].version == dep.version:
                continue
            transitive.append(dep)
    return {"manifests": found, "dependencies": list(merged.values()) + transitive, "unparsed": unparsed}
