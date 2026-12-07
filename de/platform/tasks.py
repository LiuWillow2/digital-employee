"""Task creation (idempotent on client_request_id) — DESIGN §4.2.3 row 'create'."""
from __future__ import annotations

import json
import time

from .events import INPUT, ev, ulid
from .lifecycle import Lifecycle


def create_task(platform, tx, role, goal: str, *, constraints: str = "", budgets: dict | None = None,
                parent_id: str | None = None, principal: str = "default", client_request_id: str | None = None,
                overrides: dict | None = None, child_sources: dict | None = None, brief: dict | None = None,
                priority: int = 0, deadline: float | None = None, retry_of: str | None = None,
                forked_from: str | None = None, extra: dict | None = None, actor: str = "human:cli") -> tuple[str, bool]:
    """Returns (task_id, created). Pins the role bundle as a blob (role_version, §5.11)."""
    if client_request_id:
        r = tx.conn.execute("SELECT id FROM tasks WHERE client_request_id=?", (client_request_id,)).fetchone()
        if r:
            return r["id"], False
    tid = "t_" + ulid().lower()[:16]
    bud = dict(role.budgets)
    bud.update(budgets or {})
    role_blob = platform.blobs.put_json(role.bundle())
    now = time.time()
    lc = Lifecycle()
    tx.conn.execute(
        "INSERT INTO tasks(id, role, parent_id, goal, principal, created_at, updated_at, budgets, status, lifecycle, "
        "version, deadline, role_version, role_blob, client_request_id, retry_of, forked_from, priority) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?)",
        (tid, role.id, parent_id, goal, principal, now, now, json.dumps(bud), lc.status, json.dumps(lc.to_dict()),
         deadline, role.version, role_blob, client_request_id, retry_of, forked_from, priority))
    payload = {"id": tid, "role": role.id, "role_version": role.version, "goal": goal, "constraints": constraints,
               "budgets": bud, "parent_id": parent_id, "principal": principal, "overrides": overrides or {},
               "deliverable": role.deliverable, "child_sources": child_sources or {}, "brief": brief,
               "retry_of": retry_of, "forked_from": forked_from, "finalize_reserve": role.finalize_reserve,
               "confirm": role.acceptance.get("confirm")}
    payload.update(extra or {})
    tx.append(tid, [ev("task.created", payload, actor=actor)], kind=INPUT)
    return tid, True
