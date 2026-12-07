"""Blocking / crash isolation (DESIGN §5.8): CPU-heavy and native-extension parsing runs in a child
process with a timeout. A segfault or hang only fails this one tool call."""
from __future__ import annotations

import asyncio
import multiprocessing as mp
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

_POOL: ProcessPoolExecutor | None = None


def _orphan_guard(parent_pid: int):
    """Runs in each pool child: exit as soon as the worker that owns us dies (kill -9 leaves no cleanup)."""
    import os
    import threading
    import time

    def watch():
        while True:
            if os.getppid() != parent_pid:
                os._exit(0)
            time.sleep(0.5)
    threading.Thread(target=watch, daemon=True).start()


def _pool() -> ProcessPoolExecutor:
    global _POOL
    if _POOL is None:
        import os
        _POOL = ProcessPoolExecutor(max_workers=2, mp_context=mp.get_context("spawn"),
                                    initializer=_orphan_guard, initargs=(os.getpid(),))
    return _POOL


def _reset():
    global _POOL
    if _POOL is not None:
        _POOL.shutdown(wait=False, cancel_futures=True)
        for p in list(getattr(_POOL, "_processes", {}).values()):
            try:
                p.kill()
            except Exception:
                pass
    _POOL = None


class IsolatedFailure(Exception):
    def __init__(self, kind: str, message: str = ""):
        super().__init__(message or kind)
        self.kind = kind


async def run_isolated(fn, *args, timeout: float = 30):
    loop = asyncio.get_running_loop()
    try:
        fut = loop.run_in_executor(_pool(), fn, *args)
        return await asyncio.wait_for(fut, timeout=timeout)
    except asyncio.TimeoutError:
        _reset()
        raise IsolatedFailure("parse_timeout", f"解析超过 {timeout}s，子进程已终止")
    except BrokenProcessPool:
        _reset()
        raise IsolatedFailure("parse_crash", "解析子进程崩溃")
