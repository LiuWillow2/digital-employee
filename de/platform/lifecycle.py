"""Task lifecycle state machine (DESIGN §4.2) as a pure function.

transition(lc, intent, spec, **kw) -> Lifecycle   (raises Rejected)

The lifecycle dimension only. Lease/attempt/heartbeat (the execution dimension) live in the
scheduler metadata and are never touched here.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict, field, replace
from typing import Any

QUEUED, ACTIVE, WAITING, PAUSED, DELIVERED = "QUEUED", "ACTIVE", "WAITING", "PAUSED", "DELIVERED"
CLOSED, FAILED, CANCELLED = "CLOSED", "FAILED", "CANCELLED"
TERMINAL = frozenset({CLOSED, FAILED, CANCELLED})
NON_TERMINAL = frozenset({QUEUED, ACTIVE, WAITING, PAUSED, DELIVERED})
CLAIMABLE = frozenset({QUEUED, ACTIVE})

SCOPE, WORK, VERIFY, REVISE, WRAPUP = "scope", "work", "verify", "revise", "wrapup"
ALL_PHASES = (SCOPE, WORK, VERIFY, REVISE, WRAPUP)
WAIT_REASONS = frozenset({"human", "approval", "children", "timer", "infra"})
CLOSE_REASONS = frozenset({"accepted", "acceptance_timeout", "acceptance_off"})
FAIL_REASONS = frozenset({"poison_task", "budget", "infra_outage", "platform_error"})


class Rejected(Exception):
    """A transition not allowed by the table in §4.2.3."""


@dataclass(frozen=True)
class PhaseSpec:
    """What the lifecycle needs to know about a role (P3: only declarations, no role logic)."""
    phases: tuple[str, ...] = (SCOPE, WORK, VERIFY, REVISE, WRAPUP)
    human_acceptance: str = "optional"  # off | optional | required
    initial_mode: str | None = None

    def __post_init__(self):
        if WORK not in self.phases or WRAPUP not in self.phases:
            raise ValueError("work and wrapup phases are mandatory")
        if REVISE in self.phases and VERIFY not in self.phases:
            raise ValueError("revise requires verify")

    def first_phase(self) -> str:
        return self.phases[0]

    def after(self, phase: str) -> str | None:
        """Next declared phase in the normal path (wrapup is never 'next')."""
        order = [p for p in self.phases if p != WRAPUP]
        if phase not in order:
            return None
        i = order.index(phase)
        nxt = order[i + 1] if i + 1 < len(order) else None
        if nxt == REVISE:  # revise only follows verify on failure
            return None
        return nxt


@dataclass(frozen=True)
class Lifecycle:
    status: str = QUEUED
    phase: str | None = None
    mode: str | None = None
    wait_reason: str | None = None
    resume_to: str | None = None
    wait_detail: dict | None = None
    paused_from: dict | None = None
    reason: str | None = None          # close_reason / fail_reason / cancel_reason
    degraded: bool = False
    open_issues: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict | None) -> "Lifecycle":
        if not d:
            return Lifecycle()
        keys = Lifecycle.__dataclass_fields__.keys()
        return Lifecycle(**{k: v for k, v in d.items() if k in keys})

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL

    def label(self) -> str:
        if self.status == ACTIVE:
            return f"ACTIVE({self.phase}{',' + self.mode if self.mode else ''})"
        if self.status == WAITING:
            return f"WAITING({self.wait_reason}->{self.resume_to})"
        if self.status == DELIVERED:
            return f"DELIVERED(degraded={self.degraded},open_issues={self.open_issues})"
        if self.status in TERMINAL:
            return f"{self.status}({self.reason})"
        return self.status


def _need(cond: bool, msg: str):
    if not cond:
        raise Rejected(msg)


def transition(lc: Lifecycle, intent: str, spec: PhaseSpec, **kw: Any) -> Lifecycle:
    """Pure transition function. Every row of §4.2.3 maps to one branch."""
    _need(not lc.terminal, f"I1: terminal state {lc.status} is immutable")
    s = lc.status

    if intent == "claim":
        _need(s == QUEUED, f"claim from {s}")
        first = spec.first_phase()
        return Lifecycle(status=ACTIVE, phase=first,
                         mode=spec.initial_mode if first == WORK else None)

    if intent == "advance":  # scope ready -> work
        _need(s == ACTIVE and lc.phase == SCOPE, f"advance from {lc.label()}")
        return replace(lc, phase=WORK, mode=spec.initial_mode)

    if intent == "switch_mode":
        _need(s == ACTIVE and lc.phase == WORK, f"switch_mode from {lc.label()}")
        return replace(lc, mode=kw["mode"])

    if intent == "finish":
        _need(s == ACTIVE and lc.phase in (WORK, REVISE), f"finish from {lc.label()}")
        if lc.phase == REVISE:
            return replace(lc, phase=VERIFY, mode=None)
        nxt = spec.after(WORK)
        if nxt == VERIFY:
            return replace(lc, phase=VERIFY, mode=None)
        return _deliver(lc, degraded=False, open_issues=0)

    if intent == "wait":
        reason = kw["reason"]
        _need(s == ACTIVE, f"wait from {s}")
        _need(reason in WAIT_REASONS, f"bad wait reason {reason}")
        return replace(lc, status=WAITING, wait_reason=reason, resume_to=lc.phase,
                       wait_detail=kw.get("detail"))

    if intent == "wake":
        _need(s == WAITING, f"wake from {s}")
        if kw.get("reason") is not None:
            _need(lc.wait_reason in set(kw["reason"]) if isinstance(kw["reason"], (list, tuple, set))
                  else lc.wait_reason == kw["reason"], f"wake reason mismatch {lc.wait_reason}")
        return replace(lc, status=ACTIVE, phase=lc.resume_to, wait_reason=None, resume_to=None,
                       wait_detail=None)

    if intent == "wrapup":
        _need(s == ACTIVE and lc.phase in (SCOPE, WORK), f"wrapup from {lc.label()}")
        return replace(lc, phase=WRAPUP, mode=None)

    if intent == "revise":
        if s == DELIVERED:  # human reject
            _need(REVISE in spec.phases, "role has no revise phase")
            return Lifecycle(status=ACTIVE, phase=REVISE)
        _need(s == ACTIVE and lc.phase == VERIFY, f"revise from {lc.label()}")
        return replace(lc, phase=REVISE)

    if intent == "deliver":
        _need(s == ACTIVE and lc.phase in (WORK, VERIFY, REVISE, WRAPUP), f"deliver from {lc.label()}")
        if lc.phase == WORK:
            _need(VERIFY not in spec.phases or kw.get("force", False),
                  "work phase with verify declared must go through verify")
        return _deliver(lc, degraded=bool(kw.get("degraded", lc.phase == WRAPUP)),
                        open_issues=int(kw.get("open_issues", 0)))

    if intent == "close":
        reason = kw["reason"]
        _need(s == DELIVERED, f"close from {s}")
        _need(reason in CLOSE_REASONS, f"bad close reason {reason}")
        return Lifecycle(status=CLOSED, reason=reason, degraded=lc.degraded, open_issues=lc.open_issues)

    if intent == "fail":
        reason = kw["reason"]
        _need(s in (QUEUED, ACTIVE, WAITING), f"fail from {s}")
        _need(reason in FAIL_REASONS, f"bad fail reason {reason}")
        return Lifecycle(status=FAILED, reason=reason)

    if intent == "pause":
        _need(s in (QUEUED, ACTIVE, WAITING, DELIVERED), f"pause from {s}")
        return Lifecycle(status=PAUSED, paused_from=lc.to_dict())

    if intent == "resume":
        _need(s == PAUSED and lc.paused_from, f"resume from {s}")
        return Lifecycle.from_dict(lc.paused_from)

    if intent == "cancel":
        return Lifecycle(status=CANCELLED, reason=kw.get("reason") or "cancelled")

    raise Rejected(f"unknown intent {intent}")


def _deliver(lc: Lifecycle, degraded: bool, open_issues: int) -> Lifecycle:
    return Lifecycle(status=DELIVERED, degraded=degraded, open_issues=open_issues)


def after_deliver(lc: Lifecycle, spec: PhaseSpec) -> Lifecycle:
    """DELIVERED with human_acceptance=off becomes CLOSED(acceptance_off) in the same transaction."""
    if lc.status == DELIVERED and spec.human_acceptance == "off":
        return transition(lc, "close", spec, reason="acceptance_off")
    return lc


def check_invariants(lc: Lifecycle, spec: PhaseSpec) -> list[str]:
    """Structural invariants checked by property tests (§4.2.5)."""
    errs = []
    if lc.status not in NON_TERMINAL | TERMINAL:
        errs.append(f"unknown status {lc.status}")
    if lc.status == ACTIVE:
        if lc.phase not in spec.phases:
            errs.append(f"ACTIVE with undeclared phase {lc.phase}")
        if lc.mode is not None and lc.phase != WORK:
            errs.append("mode outside work phase")
    elif lc.phase is not None and lc.status != WAITING:
        errs.append(f"phase set in {lc.status}")
    if lc.status == WAITING:
        if lc.wait_reason not in WAIT_REASONS:
            errs.append("WAITING without reason")
        if lc.resume_to not in spec.phases:
            errs.append("I7: WAITING without valid resume_to")
    if lc.status == PAUSED:
        pf = lc.paused_from or {}
        if pf.get("status") not in (QUEUED, ACTIVE, WAITING, DELIVERED):
            errs.append("I7: PAUSED without valid paused_from")
    if lc.status in TERMINAL and not lc.reason:
        errs.append("terminal without reason")
    if lc.status == CLOSED and lc.reason not in CLOSE_REASONS:
        errs.append("bad close reason")
    if lc.status == FAILED and lc.reason not in FAIL_REASONS:
        errs.append("bad fail reason")
    return errs
