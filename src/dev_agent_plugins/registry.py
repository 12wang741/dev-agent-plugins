"""组装各插件的服务。宿主可以替换 ``store``（StateStore）和 ``http``（HttpClient）。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dev_agent_plugins.codemap.index import CodeMap
from dev_agent_plugins.config import Settings
from dev_agent_plugins.deps.net import RequestsHttp
from dev_agent_plugins.deps.service import DepsService
from dev_agent_plugins.gitutil import Repo, resolve_repo
from dev_agent_plugins.memory.service import ProjectMemory
from dev_agent_plugins.ports import HttpClient, StateStore
from dev_agent_plugins.prreview.service import PrReview
from dev_agent_plugins.stores import JsonFileStore
from dev_agent_plugins.taskplan.service import TaskPlans

# 每个插件一个命名空间（数据目录下的子目录）；与 study-agent-plugins 的学习记忆不共用目录和键。
NAMESPACES = ("project-memory", "codemap", "taskplans", "reviews")


@dataclass
class App:
    settings: Settings
    memory: ProjectMemory
    codemap: CodeMap
    plans: TaskPlans
    review: PrReview
    deps: DepsService

    def repo(self, args: dict[str, Any]) -> Repo:
        raw = args.get("repo")
        return resolve_repo(Path(raw).expanduser() if isinstance(raw, str) and raw.strip() else self.settings.repo)


def build_app(settings: Settings, stores: dict[str, StateStore] | None = None, http: HttpClient | None = None) -> App:
    stores = stores or {}
    store = {name: stores.get(name) or JsonFileStore(settings.data_dir / name) for name in NAMESPACES}
    codemap = CodeMap(store["codemap"])
    return App(
        settings=settings,
        memory=ProjectMemory(store["project-memory"], codemap),
        codemap=codemap,
        plans=TaskPlans(store["taskplans"], settings.test_command),
        review=PrReview(store["reviews"], settings.data_dir / "reviews" / "reports"),
        deps=DepsService(http or RequestsHttp(offline=settings.offline)),
    )
