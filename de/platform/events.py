"""Event model (DESIGN §4.3).

Events are the single source of truth for business state. Two kinds:
- execution: written only by the worker holding the lease (fenced by attempt)
- input: written by humans / timers / children / scheduler / InfraHealth (CAS on tasks.version)
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field, asdict
from typing import Any

SCHEMA_VERSION = 1

EXECUTION = "execution"
INPUT = "input"

# Event types that external writers (no lease) are allowed to append.
INPUT_TYPES = {
    "task.created",
    "task.attempt_started",
    "task.lease_released",
    "task.crash_detected",
    "task.status_changed",  # only via lifecycle CAS on un-leased tasks
    "task.control_requested",
    "task.forked",
    "task.retried",
    "task.outcome",
    "task.delivered",
    "timer.scheduled",
    "timer.fired",
    "timer.cancelled",
    "infra.suspended",
    "infra.resumed",
    "human.message",
    "human.responded",
    "human.feedback",
    "human.requested",
    "issue.opened",
    "issue.waived",
    "acceptance.defined",
    "subagent.finished",
    "budget.added",
    "notification.sent",
    "tool.failed",  # CrashGuard level-1 skip, written at attempt start by the claimer
    "error.platform",
    "memory.written",
    "memory.revoked",
}

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid() -> str:
    """Time-sortable unique id (ULID-like)."""
    ms = int(time.time() * 1000)
    rnd = int.from_bytes(os.urandom(10), "big")
    n = (ms << 80) | rnd
    out = []
    for _ in range(26):
        out.append(_CROCKFORD[n & 31])
        n >>= 5
    return "".join(reversed(out))


@dataclass
class Event:
    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    actor: str = "agent"
    step: int | None = None
    caused_by: list[str] = field(default_factory=list)
    # assigned by the store
    id: str = ""
    stream_id: str = ""
    seq: int = 0
    kind: str = EXECUTION
    attempt: int = 0
    ts: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_row(row) -> "Event":
        import json

        return Event(
            id=row["id"],
            stream_id=row["stream_id"],
            seq=row["seq"],
            kind=row["kind"],
            attempt=row["attempt"],
            ts=row["ts"],
            type=row["type"],
            actor=row["actor"],
            step=row["step"],
            caused_by=json.loads(row["caused_by"] or "[]"),
            payload=json.loads(row["payload"] or "{}"),
        )


def ev(type: str, payload: dict | None = None, *, actor: str = "agent", step: int | None = None,
       caused_by: list[str] | str | None = None) -> Event:
    if isinstance(caused_by, str):
        caused_by = [caused_by]
    return Event(type=type, payload=dict(payload or {}), actor=actor, step=step,
                 caused_by=[c for c in (caused_by or []) if c])
