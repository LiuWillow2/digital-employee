"""MemoryService (DESIGN §11.7): memory is its own event stream per scope (P1).

Write rule: long-term scopes (role / org) only from CLOSED(accepted) tasks or explicit human writes;
running agents may only write task-level memory (which is just TaskState). Prevents memory poisoning.
"""
from __future__ import annotations

import re
from collections import Counter

from ..events import INPUT, ev, ulid
from ..store import Store

LONG_TERM = ("role/", "org/")


class MemoryError_(Exception):
    pass


class MemoryService:
    def __init__(self, store: Store):
        self.store = store

    def write(self, scope: str, text: str, *, source_task_id: str | None, evidence: list | None = None,
              written_by: str = "system") -> str:
        if scope.startswith(LONG_TERM) and not written_by.startswith("human"):
            row = self.store.task(source_task_id) if source_task_id else None
            if not row or row["status"] != "CLOSED" or '"accepted"' not in (row["lifecycle"] or ""):
                raise MemoryError_("长期记忆只能来自验收通过（CLOSED(accepted)）的任务或人工写入")
        eid = "M" + ulid()[-8:]
        with self.store.tx() as tx:
            tx.append(f"memory:{scope}", [ev("memory.written", {"scope": scope, "entry_id": eid, "text": text,
                                                                "source_task_id": source_task_id,
                                                                "evidence_refs": evidence or [], "written_by": written_by},
                                             actor=written_by)], kind=INPUT)
            tx.conn.execute("INSERT OR REPLACE INTO memory_index VALUES(?,?,?,?,0)", (scope, eid, text, source_task_id))
        return eid

    def revoke(self, scope: str, entry_id: str, reason: str, by: str = "human:cli"):
        with self.store.tx() as tx:
            tx.append(f"memory:{scope}", [ev("memory.revoked", {"scope": scope, "entry_id": entry_id, "reason": reason},
                                             actor=by)], kind=INPUT)
            tx.conn.execute("UPDATE memory_index SET revoked=1 WHERE scope=? AND entry_id=?", (scope, entry_id))

    def search(self, scopes: list[str], query: str, k: int = 3) -> list[dict]:
        if not scopes:
            return []
        qs = ",".join("?" for _ in scopes)
        rows = self.store.conn.execute(f"SELECT * FROM memory_index WHERE revoked=0 AND scope IN ({qs})", scopes).fetchall()
        toks = set(re.findall(r"[\w一-鿿]{2,}", query.lower()))
        scored = []
        for r in rows:
            words = set(re.findall(r"[\w一-鿿]{2,}", r["text"].lower()))
            s = len(toks & words) + (0.5 if r["scope"].startswith("principal/") else 0)
            scored.append((s, r))
        scored.sort(key=lambda x: -x[0])
        return [{"id": r["entry_id"], "scope": r["scope"], "text": r["text"], "source_task_id": r["source_task_id"]}
                for s, r in scored[:k] if s > 0 or r["scope"].startswith("principal/")]

    def scopes_for(self, role, principal: str) -> list[str]:
        out = []
        for s in role.spec.get("memory_scopes", []):
            if s == "principal":
                out.append(f"principal/{principal}")
            elif s == "role":
                out.append(f"role/{role.id}")
            elif s == "org":
                out.append("org/default")
        return out

    def distill_from_task(self, platform, task_id: str, state, role) -> str | None:
        """Minimal experience memory from an accepted task: reliable domains + human comments."""
        cited = set()
        art = state.artifacts.get(role.deliverable_path)
        if art:
            cited = set(re.findall(r"\[(S\d+)\]", platform.blobs.get_text(art["blob"])))
        domains = Counter(state.sources[s].get("domain") for s in cited if s in state.sources and state.sources[s].get("domain"))
        if not domains:
            return None
        text = f"调研「{state.task.get('goal', '')[:40]}」时可靠的来源域名：" + "、".join(d for d, _ in domains.most_common(5))
        fb = [f.get("comments") for f in state.feedback if f.get("verdict") == "accept" and f.get("comments")]
        if fb:
            text += f"；委托人评价：{fb[-1][:100]}"
        try:
            return self.write(f"role/{role.id}", text, source_task_id=task_id, evidence=sorted(cited)[:10])
        except MemoryError_:
            return None
