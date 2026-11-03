"""宿主可以替换的接口。核心库只依赖这些 Protocol。

``StateStore`` 与 study-agent-plugins 的 ``ports.StateStore`` 签名相同（结构化类型，不需要互相依赖），
所以同一个宿主存储可以同时给两套插件用；两边用不同的命名空间（目录或键前缀）隔开，
项目记忆不会和学习记忆混在一起。
"""

from __future__ import annotations

from typing import Any, Protocol


class StateStore(Protocol):
    """保存 JSON 可序列化的 dict。键符合 ``^[A-Za-z0-9_.-]{1,80}$``。默认实现：:class:`stores.JsonFileStore`。"""

    def load(self, session_id: str) -> dict[str, Any] | None: ...

    def save(self, session_id: str, state: dict[str, Any]) -> None: ...


class HttpClient(Protocol):
    """依赖检查用的 HTTP 访问（OSV.dev、PyPI、npm registry）。默认实现：:class:`deps.net.RequestsHttp`。

    网络不可用时抛 :class:`~dev_agent_plugins.errors.PluginError`（说明访问的是哪个主机），不返回空结果。
    """

    def get_json(self, url: str) -> Any: ...

    def post_json(self, url: str, payload: dict[str, Any]) -> Any: ...
