"""CrashGuard (DESIGN §5.6): detect abnormal previous attempts and handle poison tasks.

previous attempt ended with task.lease_released(shutdown|waiting|terminal|paused|delivered) -> normal
revoked_by_watchdog / step_timeout / platform_error                                       -> stuck (counts)
no release event at all (lease simply expired)                                             -> crash (counts)

poison = consecutive abnormal ends without progress >= N, or the same error fingerprint >= M.
Levels (each checked for effect on the next attempt): 1 skip the triggering call, 2 wrapup, 3 FAILED.
"""
from __future__ import annotations

from ..platform.lifecycle import ACTIVE, SCOPE, WORK

NORMAL_RELEASES = {"shutdown", "waiting", "terminal", "paused", "delivered"}


def previous_attempt_end(events, current_attempt: int) -> tuple[str, int | None]:
    prev_attempt = None
    released = None
    for e in events:
        if e.type == "task.attempt_started" and e.payload.get("attempt", 0) < current_attempt:
            prev_attempt = e.payload.get("attempt")
            released = None
        elif e.type == "task.lease_released" and prev_attempt is not None and \
                (e.payload.get("attempt") in (prev_attempt, None)):
            released = e.payload.get("reason")
    if prev_attempt is None:
        return "first", None
    if released is None:
        return "expired", prev_attempt
    return released, prev_attempt


class CrashGuard:
    def __init__(self, runner):
        self.r = runner
        cg = runner.platform.cfg.get("crash_guard", {})
        self.max_crashes = cg.get("max_crashes_without_progress", 3)
        self.same_fp = cg.get("same_fingerprint", 2)

    def on_attempt_start(self, end_reason: str, prev_attempt):
        r = self.r
        st = r.state
        if end_reason in NORMAL_RELEASES or end_reason == "first":
            return
        # pending call at the time of the crash (invoked without result)
        pending = None
        if st.current:
            for cid in st.current.get("order", []):
                c = st.current["calls"].get(cid)
                if c and c.get("ok") is None and not c.get("observation") and cid not in st.crash.get("skipped", []):
                    pending = f"{c['name']}:{c.get('key')}"
                    pending_cid = cid
                    break
        fp = st.errors[-1]["fingerprint"] if st.errors and \
            st.errors[-1].get("seq", 0) > st.crash.get("prev_attempt_seq", 0) else None
        count = st.crash["count"] + 1
        r.emit("task.crash_detected", {"attempt": prev_attempt, "last_seq": st.last_seq, "crash_count": count,
                                       "kind": "stuck" if end_reason != "expired" else "crash",
                                       "end_reason": end_reason, "fingerprint": fp, "pending_call": pending},
               actor="system")
        poison = st.crash["count"] >= self.max_crashes or (fp and st.crash["fingerprints"].get(fp, 0) >= self.same_fp) \
            or (pending and st.crash.get("pending_crashes", {}).get(pending, 0) >= self.same_fp)
        if not poison or st.status != ACTIVE:
            return
        level = st.crash.get("level", 0) + 1
        if level == 1 and pending:
            r.emit("crash_guard.action", {"level": 1, "action": "skip_call", "call": pending}, actor="system")
            c = st.current["calls"][pending_cid]
            r.emit("tool.failed", {"call_id": pending_cid, "name": c["name"], "error_class": "platform_crash",
                                   "retriable": False,
                                   "message": "这个调用多次导致平台崩溃，已被跳过。不要再次以相同参数调用；换一个来源或方法。"},
                   actor="system", caused_by=[c.get("event")])
            return
        if level <= 2 and st.phase in (SCOPE, WORK):
            r.emit("crash_guard.action", {"level": 2, "action": "wrapup"}, actor="system")
            r.commit_now({"kind": "wrapup", "why": "crash_guard level 2"})
            return
        r.emit("crash_guard.action", {"level": 3, "action": "quarantine"}, actor="system")
        diag = r.blobs.put_json({"last_events": [e.to_dict() for e in r.store.events(r.task_id)[-50:]],
                                 "errors": st.errors[-5:], "crash": st.crash})
        r.emit("error.platform", {"message": "poison task quarantined", "diagnostic_blob": diag,
                                  "fingerprint": "poison"}, actor="system")
        r.commit_now({"kind": "fail", "reason": "poison_task", "why": "crash_guard level 3"})
        r.platform.notifier.send(r.task_id, "poison_task", f"任务反复崩溃已隔离，诊断包 {diag}")
