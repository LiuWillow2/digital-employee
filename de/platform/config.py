from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in (b or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


@lru_cache(maxsize=None)
def load_config(path: str | None = None) -> dict:
    cfg = yaml.safe_load((ROOT / "config" / "default.yaml").read_text())
    extra = path or os.environ.get("DE_CONFIG")
    if extra:
        cfg = _merge(cfg, yaml.safe_load(Path(extra).read_text()) or {})
    if os.environ.get("DE_DATA_DIR"):
        cfg["data_dir"] = os.environ["DE_DATA_DIR"]
    if os.environ.get("DE_LLM_PROVIDER"):
        cfg["llm"]["provider"] = os.environ["DE_LLM_PROVIDER"]
    dd = Path(cfg["data_dir"])
    if not dd.is_absolute():
        dd = Path.cwd() / dd
    cfg["data_dir"] = str(dd)
    return cfg
