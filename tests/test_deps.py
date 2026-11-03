from __future__ import annotations

import json

import pytest
import requests
from conftest import FakeHttp, NoNetwork, resolve_repo, write

from dev_agent_plugins.deps.manifests import collect
from dev_agent_plugins.deps.net import RequestsHttp
from dev_agent_plugins.deps.service import DepsService, classify_license
from dev_agent_plugins.errors import PluginError

PYPROJECT = """[project]
name = "demo"
version = "0.1.0"
dependencies = ["requests>=2.0", "Flask==2.0.0", "weird-pkg @@ bad"]
[project.optional-dependencies]
test = ["pytest>=8"]
[dependency-groups]
dev = ["ruff"]
"""
UV_LOCK = """version = 1
[[package]]
name = "demo"
version = "0.1.0"
source = { editable = "." }
[[package]]
name = "requests"
version = "2.25.0"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "urllib3"
version = "1.26.0"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "flask"
version = "2.0.0"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "pytest"
version = "8.3.0"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "ruff"
version = "0.6.0"
source = { registry = "https://pypi.org/simple" }
"""
PACKAGE_JSON = {"name": "web", "dependencies": {"lodash": "^4.17.0"}, "devDependencies": {"left-pad": "1.3.0"}}
PACKAGE_LOCK = {"lockfileVersion": 3, "packages": {
    "": {"name": "web"},
    "node_modules/lodash": {"version": "4.17.20", "license": "MIT"},
    "node_modules/left-pad": {"version": "1.3.0", "dev": True, "license": "WTFPL"},
    "node_modules/lodash/node_modules/nested": {"version": "0.0.1"},
}}


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    write(root, {"pyproject.toml": PYPROJECT, "uv.lock": UV_LOCK, "package.json": json.dumps(PACKAGE_JSON),
                 "package-lock.json": json.dumps(PACKAGE_LOCK), "requirements-dev.txt": "-e .\nblack==24.1.0  # fmt\n",
                 "yarn.lock": ""})
    return root


def osv_post(vulnerable: dict[tuple[str, str], list[str]]):
    def respond(payload):
        return {"results": [{"vulns": [{"id": i} for i in vulnerable.get((q["package"]["name"], q["version"]), [])]}
                            for q in payload["queries"]]}
    return respond


def pypi(version, license_expr="", classifiers=(), released="2026-01-01T00:00:00Z"):
    return {"info": {"version": version, "license_expression": license_expr, "classifiers": list(classifiers)},
            "releases": {version: [{"upload_time_iso_8601": released, "yanked": False}]}}


def npm(latest, license_name, released="2026-01-01T00:00:00Z", deprecated=""):
    meta = {"license": license_name, **({"deprecated": deprecated} if deprecated else {})}
    return {"dist-tags": {"latest": latest}, "time": {latest: released}, "versions": {latest: meta}}


VULNS = {
    "https://api.osv.dev/v1/vulns/GHSA-req": {
        "id": "GHSA-req", "summary": "Proxy-Authorization leak", "aliases": ["CVE-2023-32681"],
        "database_specific": {"severity": "MODERATE"},
        "affected": [{"package": {"ecosystem": "PyPI", "name": "requests"},
                      "ranges": [{"events": [{"introduced": "2.3.0"}, {"fixed": "2.31.0"}]}]}]},
    "https://api.osv.dev/v1/vulns/GHSA-lod": {
        "id": "GHSA-lod", "summary": "Command injection", "database_specific": {"severity": "HIGH"},
        "affected": [{"package": {"ecosystem": "npm", "name": "lodash"},
                      "ranges": [{"events": [{"introduced": "0"}, {"fixed": "4.17.21"}]}]}]},
}


def test_collect_manifests(project):
    found = collect(project)
    assert found["manifests"] == ["pyproject.toml", "requirements-dev.txt", "uv.lock", "package.json", "package-lock.json"]
    deps = {(d.ecosystem, d.name): d for d in found["dependencies"]}
    assert deps[("PyPI", "requests")].version == "2.25.0" and deps[("PyPI", "requests")].direct
    assert deps[("PyPI", "flask")].version == "2.0.0"
    assert deps[("PyPI", "pytest")].dev and deps[("PyPI", "ruff")].dev and deps[("PyPI", "black")].dev
    assert deps[("PyPI", "urllib3")].direct is False
    assert deps[("npm", "lodash")].version == "4.17.20" and deps[("npm", "left-pad")].dev
    assert deps[("npm", "nested")].direct is False
    reasons = {u["source"].split(":")[0] for u in found["unparsed"]}
    assert {"pyproject.toml", "requirements-dev.txt", "yarn.lock"} <= reasons


def test_audit(project):
    http = FakeHttp(get={**VULNS, "https://pypi.org/pypi/requests/json": pypi("2.32.3", "Apache-2.0"),
                         "https://pypi.org/pypi/flask/json": pypi("3.0.3", classifiers=["License :: OSI Approved :: BSD License"]),
                         "https://pypi.org/pypi/pytest/json": pypi("8.3.3", "MIT"),
                         "https://pypi.org/pypi/ruff/json": pypi("0.7.0", "MIT"),
                         "https://pypi.org/pypi/black/json": None,
                         "https://registry.npmjs.org/lodash": npm("4.17.21", "MIT"),
                         "https://registry.npmjs.org/left-pad": npm("1.3.0", "GPL-3.0")},
                    post=osv_post({("requests", "2.25.0"): ["GHSA-req"], ("lodash", "4.17.20"): ["GHSA-lod"]}))
    res = DepsService(http).audit(resolve_repo(project))
    vuln = {r["name"]: r for r in res["vulnerable"]}
    assert vuln["requests"]["min_fixed_version"] == "2.31.0" and vuln["requests"]["vulnerabilities"][0]["aliases"] == ["CVE-2023-32681"]
    assert vuln["lodash"]["vulnerabilities"][0]["severity"] == "HIGH"
    licenses = {r["name"]: r["class"] for r in res["licenses"]}
    assert licenses == {"requests": "permissive", "flask": "permissive", "pytest": "permissive", "ruff": "permissive",
                        "black": "not-found", "lodash": "permissive", "left-pad": "permissive"}  # 锁文件里的 WTFPL 优先
    osv_calls = [c for c in http.calls if c[0] == "POST"]
    assert len(osv_calls) == 1 and len(osv_calls[0][2]["queries"]) == res["checked"]
    assert {"api.osv.dev", "pypi.org", "registry.npmjs.org"} == set(res["services"])


def test_audit_rejects_mismatched_osv(project):
    http = FakeHttp(post={"results": []})
    with pytest.raises(PluginError, match="OSV"):
        DepsService(http).audit(resolve_repo(project), licenses=False)


def test_outdated_and_upgrade_plan(project):
    get = {**VULNS, "https://pypi.org/pypi/requests/json": pypi("2.32.3"), "https://pypi.org/pypi/flask/json": pypi("3.0.3"),
           "https://pypi.org/pypi/pytest/json": pypi("8.3.0"), "https://pypi.org/pypi/ruff/json": pypi("0.6.0", released="2020-01-01T00:00:00Z"),
           "https://pypi.org/pypi/black/json": pypi("24.1.0"),
           "https://registry.npmjs.org/lodash": npm("4.17.21", "MIT"),
           "https://registry.npmjs.org/left-pad": npm("1.3.0", "WTFPL", deprecated="use String.prototype.padStart")}
    http = FakeHttp(get=get, post=osv_post({("requests", "2.25.0"): ["GHSA-req"], ("lodash", "4.17.20"): ["GHSA-lod"]}))
    service = DepsService(http)
    out = service.outdated(resolve_repo(project))
    rows = {r["name"]: r for r in out["packages"]}
    assert rows["flask"]["bump"] == "major" and rows["flask"]["behind"] is True
    assert rows["pytest"]["behind"] is False and rows["ruff"]["possibly_unmaintained"] is True
    assert rows["left-pad"]["deprecated"].startswith("use String")
    plan = service.upgrade_plan(resolve_repo(project))
    steps = [(s["priority"], s["name"], s["to"]) for s in plan["steps"]]
    assert steps[0] == (1, "lodash", "4.17.21") and (2, "requests", "2.31.0") in steps and (4, "flask", "3.0.3") in steps
    assert {s["name"] for s in plan["steps"] if s["priority"] == 5} == {"ruff", "left-pad"}
    lodash = plan["steps"][0]
    assert lodash["command"] == "npm install lodash@^4.17.21"
    requests_step = next(s for s in plan["steps"] if s["name"] == "requests")
    assert requests_step["command"] == "uv add 'requests>=2.31.0'"
    assert "# 依赖升级计划" in plan["markdown"]


def test_offline_and_network_errors(project, monkeypatch):
    offline = RequestsHttp(offline=True)
    with pytest.raises(PluginError, match="DAP_OFFLINE"):
        DepsService(offline).audit(resolve_repo(project))

    def refuse(*_args, **_kwargs):
        raise requests.ConnectionError("no route")
    online = RequestsHttp()
    monkeypatch.setattr(online.session, "request", refuse)
    with pytest.raises(PluginError, match="无法连接 api.osv.dev"):
        online.post_json("https://api.osv.dev/v1/querybatch", {})
    # 本地工具不碰网络
    assert DepsService(NoNetwork()).list(resolve_repo(project))["direct"] == 7


def test_no_manifest(tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(PluginError):
        collect(tmp_path / "empty")


@pytest.mark.parametrize("text, expected", [("MIT", "permissive"), ("Apache-2.0 OR MIT", "permissive"),
                                            ("GPL-3.0-only", "copyleft"), ("AGPL-3.0", "copyleft"),
                                            ("LGPL-2.1", "weak-copyleft"), ("MPL-2.0", "weak-copyleft"),
                                            ("", "unknown"), ("SEE LICENSE IN LICENSE.txt", "unknown"),
                                            ("Proprietary", "other")])
def test_classify_license(text, expected):
    assert classify_license(text) == expected
