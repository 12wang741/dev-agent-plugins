"""默认状态存储（与 study-agent-plugins 的 ``flow.stores`` 相同的格式和键规则）。"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from dev_agent_plugins.errors import PluginError

_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def check_key(key: str) -> str:
    if not isinstance(key, str) or not _KEY.fullmatch(key) or key in {".", ".."}:
        raise PluginError("存储键只能包含字母、数字、点、下划线和连字符（≤80 字符）。")
    return key


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class JsonFileStore:
    """每个键一个 JSON 文件：``<root>/<key>.json``。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        return self.root / f"{check_key(key)}.json"

    def load(self, session_id: str) -> dict[str, Any] | None:
        path = self._path(session_id)
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def save(self, session_id: str, state: dict[str, Any]) -> None:
        write_json_atomic(self._path(session_id), state)


class MemoryStore:
    """进程内存储（测试和临时宿主用）。"""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def load(self, session_id: str) -> dict[str, Any] | None:
        row = self.rows.get(check_key(session_id))
        return copy.deepcopy(row) if row is not None else None

    def save(self, session_id: str, state: dict[str, Any]) -> None:
        self.rows[check_key(session_id)] = copy.deepcopy(state)
