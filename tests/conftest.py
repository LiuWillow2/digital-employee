import os
import subprocess
import sys
import asyncio
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "experiments" / "fixtures" / "mockweb" / "site.json"
GOAL = "对比 Alpha、Beta、Gamma 三款 Coding Agent 在任务规划、工具使用、上下文管理上的差异"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated data dir + fast timings + mock model + offline web."""
    cfg = {"data_dir": str(tmp_path / "data"),
           "lease": {"ttl_s": 3, "renew_every_s": 0.5, "safety_margin_s": 1},
           "scheduler": {"poll_s": 0.05, "infra_probe_every_s": 0.5, "shutdown_grace_s": 2},
           "llm": {"provider": "mock"}}
    cp = tmp_path / "cfg.yaml"
    cp.write_text(yaml.safe_dump(cfg))
    vals = {"DE_CONFIG": str(cp), "DE_WEB": f"mock:{FIXTURE}", "DE_LLM_PROVIDER": "mock", "DE_QUIET": "1",
            "DE_BACKOFF_BASE": "0.01", "DE_DATA_DIR": str(tmp_path / "data")}
    for k, v in vals.items():
        monkeypatch.setenv(k, v)
    for k in ("DE_FAULT_KILL_AT", "DE_FAULT_CRASH_TOOL", "DE_FAULT_HANG_TOOL", "DE_MOCK_SEARCH_DOWN",
              "FAULT_LLM_RATE", "DE_FAULT_KILL_AFTER_RESTART", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    from de.platform.config import load_config
    load_config.cache_clear()
    yield vals
    load_config.cache_clear()


@pytest.fixture
def platform(env):
    from de.platform.context import Platform
    from de.platform.config import load_config
    cfg = load_config()
    return Platform(cfg)


def make_task(p, role="researcher", goal=GOAL, **kw):
    from de.platform.tasks import create_task
    from de.roles.loader import load_role
    kw.setdefault("overrides", {"confirm": "auto"})
    with p.store.tx() as tx:
        tid, _ = create_task(p, tx, load_role(role), goal, **kw)
    return tid


def run_worker(p, seconds=60, only=None, concurrency=4):
    from de.platform.scheduler import Worker
    w = Worker(p, concurrency=concurrency)
    asyncio.run(w.run(until_idle=True, max_seconds=seconds, only=only, wait_timers_s=0))
    return w


def run_worker_subprocess(env_vars: dict, extra: dict | None = None, timeout=120) -> int:
    e = dict(os.environ)
    e.update(env_vars)
    e.update(extra or {})
    r = subprocess.run([sys.executable, "-m", "de.cli", "worker", "--until-idle"], env=e, cwd=ROOT,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
    return r.returncode


def state(p, tid):
    from de.runtime.commit import load_state
    return load_state(p, tid, use_snapshot=False)
