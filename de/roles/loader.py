"""Role definitions (DESIGN §13.2). A role is declarations + plugins; no platform code.

At task creation the declarative bundle (role.yaml + prompts + rubric + modes) is pinned as a blob and
the task records `role_version` (§5.11). Plugin *code* is not pinned: the runtime is a stateless
"next step from state" function and newer code can take over old tasks.
"""
from __future__ import annotations

import copy
import hashlib
import importlib
import json
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ..platform.lifecycle import PhaseSpec

ROLES_DIR = Path(__file__).parent

DEFAULTS = {
    "name": "",
    "description": "",
    "models": {},
    "phases": ["scope", "work", "verify", "revise", "wrapup"],
    "work_modes": {},
    "tools": [],
    "control_tools": ["update_plan", "ask_human", "report_progress", "finish"],
    "subagents": [],
    "acceptance": {"confirm": "auto", "confirm_timeout_minutes": 10, "human_acceptance": "optional",
                   "acceptance_timeout_hours": 72, "fixed_criteria": None},
    "deliverable": {"path": "report.md", "required_sections": [], "citation_exempt_sections": []},
    "review": {"enabled": False, "max_rounds": 2, "max_human_rounds": 3, "unsupported_citation_threshold": 0.1},
    "escalation": {"stalled": {"start_level": 1, "check_within_steps": 5},
                   "drifting": {"start_level": 1, "check_within_steps": 5},
                   "low_quality": {"start_level": 1, "check_within_steps": 8},
                   "at_risk": {"start_level": 2, "check_within_steps": 3},
                   "allow_ask_human": True, "ask_timeout_minutes": 30},
    "monitor": {"every_n_steps": 5},
    "context_policy": {"recent_steps_tokens": 20000, "working_memory_tokens": 8000,
                       "compaction_trigger_tokens": 24000, "recent_steps_min": 4},
    "budgets": {"max_steps": 100, "max_cost_usd": 5, "max_active_minutes": 60},
    "finalize_reserve": 0.15,
    "trigger": {"kind": "manual"},
    "permissions": [],
    "approval_required_tools": [],
    "memory_scopes": ["task"],
    "child_timeout_minutes": 10,
    "partial_children_ratio": 1.0,
}


def _merge(a, b):
    if isinstance(a, dict) and isinstance(b, dict):
        out = dict(a)
        for k, v in b.items():
            out[k] = _merge(a.get(k), v) if k in a else v
        return out
    return copy.deepcopy(b)


@dataclass
class RoleDef:
    id: str
    spec: dict
    texts: dict = field(default_factory=dict)  # prompt, methodology, rubric, modes/<m>
    version: str = ""

    def __getattr__(self, k):
        try:
            return self.__dict__["spec"][k]
        except KeyError:
            raise AttributeError(k)

    @property
    def phase_spec(self) -> PhaseSpec:
        return PhaseSpec(phases=tuple(self.spec["phases"]),
                         human_acceptance=self.spec["acceptance"]["human_acceptance"],
                         initial_mode=self.spec["work_modes"].get("initial") if self.spec["work_modes"] else None)

    @property
    def deliverable_path(self) -> str:
        return self.spec["deliverable"]["path"]

    def modes(self) -> dict:
        return {k: v for k, v in (self.spec.get("work_modes") or {}).items() if k != "initial"}

    def bundle(self) -> dict:
        return {"id": self.id, "spec": self.spec, "texts": self.texts}


def load_role(role_id: str, overrides: dict | None = None) -> RoleDef:
    d = ROLES_DIR / role_id
    if not (d / "role.yaml").exists():
        raise FileNotFoundError(f"role {role_id} not found in {ROLES_DIR}")
    raw = yaml.safe_load((d / "role.yaml").read_text(encoding="utf-8")) or {}
    spec = _merge(DEFAULTS, raw)
    if overrides:
        spec = _merge(spec, overrides)
    ha = spec["acceptance"].get("human_acceptance")
    if ha is False or ha is None:  # YAML 1.1 parses `off` as False
        spec["acceptance"]["human_acceptance"] = "off"
    elif ha is True:
        spec["acceptance"]["human_acceptance"] = "required"
    texts = {}
    for name in ("prompt", "methodology", "rubric"):
        f = d / (spec.get(name) or f"{name}.md")
        if isinstance(spec.get(name), str) and f.exists():
            texts[name] = f.read_text(encoding="utf-8")
        elif (d / f"{name}.md").exists():
            texts[name] = (d / f"{name}.md").read_text(encoding="utf-8")
    for m, mspec in (spec.get("work_modes") or {}).items():
        if isinstance(mspec, dict) and mspec.get("prompt") and (d / mspec["prompt"]).exists():
            texts[f"modes/{m}"] = (d / mspec["prompt"]).read_text(encoding="utf-8")
    r = RoleDef(id=role_id, spec=spec, texts=texts)
    r.version = hashlib.sha256(json.dumps(r.bundle(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]
    validate_role(r)
    return r


def role_from_bundle(bundle: dict) -> RoleDef:
    from ..platform.tools.registry import load_builtin_tools
    load_builtin_tools()
    load_plugins(bundle["id"])  # role tools register on import
    r = RoleDef(id=bundle["id"], spec=bundle["spec"], texts=bundle.get("texts", {}))
    r.version = hashlib.sha256(json.dumps(r.bundle(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]
    return r


def validate_role(r: RoleDef):
    from ..platform.tools.registry import REGISTRY, load_builtin_tools
    from ..runtime.control_tools import CONTROL_TOOLS

    load_builtin_tools()
    load_plugins(r.id)
    unknown = [t for t in r.spec["tools"] if t not in REGISTRY]
    if unknown:
        raise ValueError(f"role {r.id}: unknown domain tools {unknown}")
    bad_ctl = [t for t in r.spec["control_tools"] if t not in CONTROL_TOOLS]
    if bad_ctl:
        raise ValueError(f"role {r.id}: unknown control tools {bad_ctl}")
    r.phase_spec  # raises on bad phase declarations


_PLUGINS: dict = {}


def load_plugins(role_id: str):
    """Import roles/<id>/plugins.py (registers role tools as a side effect)."""
    if role_id not in _PLUGINS:
        try:
            _PLUGINS[role_id] = importlib.import_module(f"de.roles.{role_id}.plugins")
        except ModuleNotFoundError as e:
            if e.name != f"de.roles.{role_id}.plugins":
                raise
            _PLUGINS[role_id] = None
    return _PLUGINS[role_id]


def list_roles() -> list[str]:
    return sorted(p.name for p in ROLES_DIR.iterdir() if (p / "role.yaml").exists())
