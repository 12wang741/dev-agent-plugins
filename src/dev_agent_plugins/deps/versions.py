"""版本比较：PyPI 用 packaging（PEP 440），npm 用简化的 semver（主.次.补丁[-预发布]）。"""

from __future__ import annotations

import re
from typing import Any

from packaging.version import InvalidVersion, Version

_SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


def parse(ecosystem: str, version: str) -> Any | None:
    """无法解析时返回 None（调用方把该包列入 skipped，并说明原因）。"""
    if ecosystem == "PyPI":
        try:
            return Version(version)
        except InvalidVersion:
            return None
    match = _SEMVER.match(version.strip())
    if not match:
        return None
    major, minor, patch, pre = match.groups()
    pre_key = tuple((0, int(p)) if p.isdigit() else (1, p) for p in pre.split(".")) if pre else ()
    # 预发布版本排在正式版之前：正式版的第 4 位用 (1,) 让它更大
    return (int(major), int(minor), int(patch), (0, pre_key) if pre else (1,))


def is_prerelease(ecosystem: str, version: str) -> bool:
    parsed = parse(ecosystem, version)
    if parsed is None:
        return False
    return parsed.is_prerelease if ecosystem == "PyPI" else parsed[3][0] == 0


def parts(ecosystem: str, version: str) -> tuple[int, int, int] | None:
    parsed = parse(ecosystem, version)
    if parsed is None:
        return None
    if ecosystem == "PyPI":
        release = (*parsed.release, 0, 0)
        return release[0], release[1], release[2]
    return parsed[0], parsed[1], parsed[2]


def bump(ecosystem: str, current: str, target: str) -> str:
    """``major`` / ``minor`` / ``patch`` / ``same`` / ``unknown``。0.x 的次版本升级按 major 计（semver 约定）。"""
    a, b = parts(ecosystem, current), parts(ecosystem, target)
    if a is None or b is None:
        return "unknown"
    if b[0] != a[0] or (a[0] == 0 and b[1] != a[1]):
        return "major"
    if b[1] != a[1]:
        return "minor"
    if b[2] != a[2]:
        return "patch"
    return "same"


def newer(ecosystem: str, left: str, right: str) -> bool:
    a, b = parse(ecosystem, left), parse(ecosystem, right)
    return a is not None and b is not None and a > b


def max_version(ecosystem: str, versions: list[str]) -> str:
    valid = [(parse(ecosystem, v), v) for v in versions if parse(ecosystem, v) is not None]
    return max(valid)[1] if valid else ""


def min_newer(ecosystem: str, candidates: list[str], current: str) -> str:
    """``candidates`` 里比 ``current`` 新的最小版本（漏洞的「最近修复版本」）；没有则为空串。"""
    base = parse(ecosystem, current)
    valid = [(parse(ecosystem, v), v) for v in candidates if parse(ecosystem, v) is not None]
    newer_ones = [pair for pair in valid if base is None or pair[0] > base]
    return min(newer_ones)[1] if newer_ones else ""
