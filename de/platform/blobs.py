"""Content-addressed blob store (DESIGN §4.5, §5.12): tmp file -> fsync -> rename -> fsync dir."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


class BlobStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, digest: str) -> Path:
        return self.root / digest[:2] / digest[2:]

    def put(self, data: bytes | str) -> str:
        if isinstance(data, str):
            data = data.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        p = self._path(digest)
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(f".tmp{os.getpid()}")
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
            try:
                fd = os.open(p.parent, os.O_RDONLY)
                os.fsync(fd)
                os.close(fd)
            except OSError:
                pass
        return "sha256:" + digest

    def put_json(self, obj) -> str:
        return self.put(json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str))

    def get(self, ref: str) -> bytes:
        digest = ref.split(":", 1)[-1]
        return self._path(digest).read_bytes()

    def get_text(self, ref: str) -> str:
        return self.get(ref).decode("utf-8", errors="replace")

    def get_json(self, ref: str):
        return json.loads(self.get_text(ref))

    def exists(self, ref: str) -> bool:
        return self._path(ref.split(":", 1)[-1]).exists()
