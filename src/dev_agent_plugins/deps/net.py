"""默认的 HTTP 实现（requests）。只有 deps_* 工具会访问网络，且只访问 OSV.dev、PyPI 和 npm registry。

离线（``DAP_OFFLINE=1``）时直接报错；连接失败 / 超时 / 非 2xx 响应都抛 PluginError，说明是哪个主机，
不重试、不返回空结果冒充「没有漏洞」。HTTP 404 返回 None（包或漏洞不存在），由调用方说明。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import requests

from dev_agent_plugins import __version__
from dev_agent_plugins.errors import PluginError


class RequestsHttp:
    def __init__(self, offline: bool = False, timeout: float = 20.0) -> None:
        self.offline = offline
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["User-Agent"] = f"dev-agent-plugins/{__version__}"

    def _send(self, method: str, url: str, payload: dict[str, Any] | None = None) -> Any:
        host = urlsplit(url).netloc
        if self.offline:
            raise PluginError(f"已设置 DAP_OFFLINE=1（离线模式），不会访问 {host}。这个工具需要网络。")
        try:
            response = self.session.request(method, url, json=payload, timeout=self.timeout)
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise PluginError(f"无法连接 {host}（{type(exc).__name__}）：检查网络或代理；离线环境请不要用 deps_audit / deps_outdated。") from exc
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise PluginError(f"{host} 返回 HTTP {response.status_code}：{response.text[:200]}")
        return response.json()

    def get_json(self, url: str) -> Any:
        return self._send("GET", url)

    def post_json(self, url: str, payload: dict[str, Any]) -> Any:
        return self._send("POST", url, payload)

