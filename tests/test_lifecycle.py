"""State machine: table rows + property tests of the invariants (DESIGN §4.2, E15)."""
import pytest
from hypothesis import given, settings, strategies as hs

from de.platform.lifecycle import (ACTIVE, CANCELLED, CLOSED, DELIVERED, FAILED, PAUSED, QUEUED, TERMINAL, WAITING,
                                   Lifecycle, PhaseSpec, Rejected, after_deliver, check_invariants, transition)

RESEARCHER = PhaseSpec(("scope", "work", "verify", "revise", "wrapup"), "optional", "explore")
READER = PhaseSpec(("work", "wrapup"), "off", None)
OPS = PhaseSpec(("work", "verify", "revise", "wrapup"), "off", "diagnose")


def test_happy_path_researcher():
    lc = transition(Lifecycle(), "claim", RESEARCHER)
    assert (lc.status, lc.phase) == (ACTIVE, "scope")
    lc = transition(lc, "advance", RESEARCHER)
    assert (lc.phase, lc.mode) == ("work", "explore")
    lc = transition(lc, "switch_mode", RESEARCHER, mode="write")
    lc = transition(lc, "finish", RESEARCHER)
    assert lc.phase == "verify" and lc.mode is None
    lc = transition(lc, "revise", RESEARCHER)
    lc = transition(lc, "finish", RESEARCHER)
    assert lc.phase == "verify"
    lc = transition(lc, "deliver", RESEARCHER, open_issues=0)
    assert lc.status == DELIVERED
    lc = transition(lc, "revise", RESEARCHER)  # human reject
    assert (lc.status, lc.phase) == (ACTIVE, "revise")


def test_reader_skips_verify_and_auto_closes():
    lc = transition(Lifecycle(), "claim", READER)
    assert lc.phase == "work"
    lc = transition(lc, "finish", READER)
    assert lc.status == DELIVERED
    assert after_deliver(lc, READER).status == CLOSED


def test_wait_and_resume_to_phase():
    lc = transition(transition(Lifecycle(), "claim", OPS), "wait", OPS, reason="approval")
    assert (lc.status, lc.resume_to) == (WAITING, "work")
    lc = transition(lc, "wake", OPS)
    assert (lc.status, lc.phase, lc.mode) == (ACTIVE, "work", "diagnose")


def test_pause_restores_full_state_including_waiting():
    lc = transition(transition(Lifecycle(), "claim", OPS), "wait", OPS, reason="human")
    paused = transition(lc, "pause", OPS)
    assert paused.status == PAUSED
    assert transition(paused, "resume", OPS) == lc


def test_terminal_is_immutable():
    lc = transition(transition(Lifecycle(), "claim", OPS), "fail", OPS, reason="budget")
    for intent in ("claim", "wake", "resume", "cancel", "revise", "finish"):
        with pytest.raises(Rejected):
            transition(lc, intent, OPS)


def test_wrapup_only_from_scope_or_work():
    lc = transition(Lifecycle(), "claim", RESEARCHER)
    assert transition(lc, "wrapup", RESEARCHER).phase == "wrapup"
    v = transition(transition(transition(lc, "advance", RESEARCHER), "finish", RESEARCHER), "revise", RESEARCHER)
    with pytest.raises(Rejected):
        transition(v, "wrapup", RESEARCHER)


def test_work_with_verify_cannot_deliver_directly():
    lc = transition(transition(Lifecycle(), "claim", RESEARCHER), "advance", RESEARCHER)
    with pytest.raises(Rejected):
        transition(lc, "deliver", RESEARCHER)


INTENTS = ["claim", "advance", "switch_mode", "finish", "wait", "wake", "wrapup", "revise", "deliver", "close",
           "fail", "pause", "resume", "cancel"]
KW = {"switch_mode": {"mode": "write"}, "wait": {"reason": "human"}, "close": {"reason": "accepted"},
      "fail": {"reason": "budget"}, "cancel": {"reason": "x"}, "deliver": {"open_issues": 0, "force": True}}


@settings(max_examples=400, deadline=None)
@given(hs.sampled_from([RESEARCHER, READER, OPS]),
       hs.lists(hs.tuples(hs.sampled_from(INTENTS), hs.sampled_from(["human", "approval", "children", "timer", "infra"])),
                max_size=40))
def test_invariants_hold_for_any_sequence(spec, seq):
    """E15: for any event sequence, every reachable state satisfies the invariants; terminal never changes."""
    lc = Lifecycle()
    terminal_at = None
    for intent, reason in seq:
        kw = dict(KW.get(intent, {}))
        if intent == "wait":
            kw["reason"] = reason
        try:
            nxt = transition(lc, intent, spec, **kw)
        except Rejected:
            continue
        assert terminal_at is None, "I1 violated: terminal state changed"
        if nxt.status == DELIVERED:
            nxt = after_deliver(nxt, spec)
        errs = check_invariants(nxt, spec)
        assert not errs, (intent, nxt, errs)
        lc = nxt
        if lc.status in TERMINAL:
            terminal_at = intent
