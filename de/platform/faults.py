"""Fault injection for crash-point and chaos experiments (DESIGN §15 E1/E12/E13).

DE_FAULT_KILL_AT="<event_type>:<n>"    SIGKILL this process right after the n-th append of that type
DE_FAULT_CRASH_TOOL="<tool>[:<arg substring>]"   SIGKILL before executing a matching tool call
DE_FAULT_HANG_TOOL="<tool>"            make a matching tool call hang forever (watchdog / step timeout)
"""
from __future__ import annotations

import asyncio
import json
import os
import signal

_counts: dict[str, int] = {}


def _kill():
    os.kill(os.getpid(), signal.SIGKILL)


def after_append(event):
    spec = os.environ.get("DE_FAULT_KILL_AT")
    if not spec:
        return
    typ, _, n = spec.rpartition(":")
    if event.type == typ:
        _counts[typ] = _counts.get(typ, 0) + 1
        if _counts[typ] == int(n):
            _kill()


async def before_tool(name: str, args: dict):
    spec = os.environ.get("DE_FAULT_CRASH_TOOL")
    if spec:
        tool, _, sub = spec.partition(":")
        if name == tool and (not sub or sub in json.dumps(args, ensure_ascii=False)):
            _kill()
    hang = os.environ.get("DE_FAULT_HANG_TOOL")
    if hang and hang == name:
        await asyncio.sleep(10 ** 6)
