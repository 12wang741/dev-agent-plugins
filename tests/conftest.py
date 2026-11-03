from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from dev_agent_plugins.config import load_settings
from dev_agent_plugins.errors import PluginError
from dev_agent_plugins.gitutil import resolve_repo
from dev_agent_plugins.registry import build_app


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """测试里的 git 不读用户的全局配置（hooks、签名），提交身份固定。"""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(key, "Test")
    for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(key, "test@example.invalid")
    (tmp_path / "gitconfig").write_text("[init]\n\tdefaultBranch = main\n[commit]\n\tgpgsign = false\n", encoding="utf-8")


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(list(args), cwd=cwd, check=True, capture_output=True, text=True).stdout


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def commit_all(root: Path, message: str = "commit") -> str:
    sh(root, "git", "add", "-A")
    sh(root, "git", "commit", "-q", "-m", message)
    return sh(root, "git", "rev-parse", "HEAD").strip()


@pytest.fixture
def make_repo(tmp_path: Path):
    counter = {"n": 0}

    def factory(files: dict[str, str], name: str = "") -> Path:
        counter["n"] += 1
        root = tmp_path / (name or f"repo{counter['n']}")
        root.mkdir()
        sh(root, "git", "init", "-q")
        write(root, files)
        commit_all(root, "initial")
        return root

    return factory


class FakeHttp:
    """按 URL 返回预置的 JSON；没预置的 URL 直接让测试失败（确认没有意外的网络访问）。"""

    def __init__(self, get: dict[str, Any] | None = None, post: Any = None) -> None:
        self.get = get or {}
        self.post = post
        self.calls: list[tuple[str, str, Any]] = []

    def get_json(self, url: str) -> Any:
        self.calls.append(("GET", url, None))
        if url not in self.get:
            raise AssertionError(f"unexpected GET {url}")
        return self.get[url]

    def post_json(self, url: str, payload: dict[str, Any]) -> Any:
        self.calls.append(("POST", url, payload))
        return self.post(payload) if callable(self.post) else self.post


class NoNetwork:
    def get_json(self, url: str) -> Any:
        raise AssertionError(f"network access in an offline test: {url}")

    def post_json(self, url: str, payload: dict[str, Any]) -> Any:
        raise AssertionError(f"network access in an offline test: {url}")


@pytest.fixture
def make_app(tmp_path: Path):
    def factory(repo: Path | None = None, http: Any = None, **env: str):
        environ = {"DAP_DATA_DIR": str(tmp_path / "data"), **env}
        settings = load_settings(environ, repo or tmp_path)
        return build_app(settings, http=http or NoNetwork())

    return factory


def payload(result: dict[str, Any]) -> Any:
    assert result["isError"] is False, result["content"][0]["text"]
    return json.loads(result["content"][0]["text"])


__all__ = ["FakeHttp", "PluginError", "commit_all", "payload", "resolve_repo", "sh", "sys", "write"]
