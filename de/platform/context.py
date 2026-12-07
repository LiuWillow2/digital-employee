"""Platform: the shared services a worker / CLI process needs."""
from __future__ import annotations

from pathlib import Path

from .blobs import BlobStore
from .config import load_config
from .infra_health import InfraHealth
from .store import Store


class Platform:
    def __init__(self, cfg: dict | None = None, provider=None):
        self.cfg = cfg or load_config()
        self.data_dir = Path(self.cfg["data_dir"])
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.data_dir / "app.db")
        self.blobs = BlobStore(self.data_dir / "blobs")
        self.infra = InfraHealth(self.store, self.cfg["llm"].get("breaker_failures", 5),
                                 self.cfg["llm"].get("breaker_cooldown_s", 60))
        self._provider = provider
        self._gateway = None
        self._web = None
        self._executor = None
        from .notifier import Notifier
        self.notifier = Notifier(self.data_dir)

    @property
    def gateway(self):
        if self._gateway is None:
            from .llm.gateway import LLMGateway
            self._gateway = LLMGateway(self.cfg, self.store, self.infra, provider=self._provider)
        return self._gateway

    @property
    def web(self):
        if self._web is None:
            from .tools.web_client import WebClient
            self._web = WebClient(self.cfg, self.infra)
        return self._web

    @property
    def executor(self):
        if self._executor is None:
            from .tools.executor import ToolExecutor
            from .tools.registry import load_builtin_tools
            load_builtin_tools()
            self._executor = ToolExecutor(self.infra)
        return self._executor

    def workspace(self, task_id: str) -> Path:
        p = self.data_dir / "workspaces" / task_id
        p.mkdir(parents=True, exist_ok=True)
        return p
