"""Event store: fencing, CAS, I8 whitelist, idempotent create, snapshot/rebuild equivalence."""
import pytest

from de.platform.events import EXECUTION, INPUT, ev
from de.platform.store import Conflict, Fenced

from conftest import make_task, run_worker, state


def test_zombie_write_is_fenced(platform):
    p = platform
    tid = make_task(p)
    got = p.store.claim("w1", ttl=0.01)
    assert got == (tid, 1)
    import time
    time.sleep(0.05)  # lease expires (e.g. long GC pause)
    got2 = p.store.claim("w2", ttl=30)
    assert got2 == (tid, 2)
    with pytest.raises(Fenced):  # the old worker wakes up and tries to write
        with p.store.tx() as tx:
            tx.append(tid, [ev("step.started", {"step": 1})], kind=EXECUTION, fence=("w1", 1))
    with p.store.tx() as tx:      # the new holder can
        tx.append(tid, [ev("step.started", {"step": 1})], kind=EXECUTION, fence=("w2", 2))


def test_input_writers_cannot_write_execution_events(platform):
    tid = make_task(platform)
    with pytest.raises(ValueError, match="I8"):
        with platform.store.tx() as tx:
            tx.append(tid, [ev("tool.succeeded", {"call_id": "x"})], kind=INPUT)


def test_cas_on_version(platform):
    tid = make_task(platform)
    with platform.store.tx() as tx:
        v = tx.task(tid)["version"]
        tx.set_lifecycle(tid, {"status": "QUEUED"}, expect_version=v)
    with pytest.raises(Conflict):
        with platform.store.tx() as tx:
            tx.set_lifecycle(tid, {"status": "QUEUED"}, expect_version=v)


def test_create_is_idempotent(platform):
    a = make_task(platform, client_request_id="req-1")
    b = make_task(platform, client_request_id="req-1")
    assert a == b
    assert len(platform.store.tasks()) == 1


def test_snapshot_and_rebuild_equivalence(platform):
    """Projections are disposable: rebuilding from events yields the same lifecycle and outcome."""
    from de.platform.rebuild import rebuild
    from de.runtime.commit import load_state
    from de.runtime.state import STATE_SCHEMA_VERSION
    p = platform
    tid = make_task(p)
    run_worker(p)
    full = state(p, tid)
    p.store.save_snapshot(tid, 40, STATE_SCHEMA_VERSION, __import__("de.runtime.state", fromlist=["fold"]).fold(
        p.store.events(tid, until_seq=40)).to_json())
    via_snap = load_state(p, tid, use_snapshot=True)
    assert via_snap.lc == full.lc and via_snap.notes.keys() == full.notes.keys() and via_snap.issues == full.issues
    before = p.store.task(tid)
    with p.store.tx() as tx:  # corrupt the projection
        tx.conn.execute("UPDATE tasks SET status='QUEUED', lifecycle='{}' WHERE id=?", (tid,))
        tx.conn.execute("DELETE FROM corpus_fts")
    rebuild(p)
    after = p.store.task(tid)
    assert after["status"] == before["status"] and after["lifecycle"] == before["lifecycle"]
    assert p.store.conn.execute("SELECT COUNT(*) c FROM corpus_fts").fetchone()["c"] > 0


def test_incompatible_snapshot_is_dropped(platform):
    from de.runtime.commit import load_state
    p = platform
    tid = make_task(p)
    p.store.save_snapshot(tid, 1, 999, "{not json")
    assert load_state(p, tid).task["id"] == tid


def test_sanitizer_repairs_scalar_for_array():
    """Seen in the real run: save_note(claims="...") wasted a whole step."""
    from de.platform.tools.registry import REGISTRY, load_builtin_tools, validate_args
    load_builtin_tools()
    args = {"source_id": "S1", "claims": "单个论断", "quotes": "原文"}
    assert validate_args(REGISTRY["save_note"], args) is None
    assert args["claims"] == ["单个论断"] and args["quotes"] == ["原文"]
