"""Workspace files (DESIGN §11.3). Events + blobs are the truth; files are a materialized view."""
from __future__ import annotations

import hashlib
from pathlib import PurePosixPath

from ..registry import IDEMPOTENT, PURE, ToolError, ToolResult, obj, tool


def _safe(path: str) -> str:
    p = PurePosixPath(path.strip().lstrip("/"))
    if ".." in p.parts or not str(p):
        raise ToolError("bad_path", "路径必须位于工作区内")
    return str(p)


@tool("write_file", "在工作区写入文件（整体覆盖）。交付物写到岗位规定的路径。",
      obj({"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
      effect=IDEMPOTENT, permissions=("workspace.write",), max_result_chars=600)
async def write_file(args, ctx):
    path = _safe(args["path"])
    content = args["content"]
    if ctx.plugins is not None and path == ctx.role.deliverable_path:
        content = ctx.plugins.render_deliverable(content, ctx.state, ctx)
    h = hashlib.sha256(content.encode()).hexdigest()[:16]
    cur = ctx.state.artifacts.get(path)
    if cur and cur["hash"] == h:  # idempotent replay / no-op rewrite
        return ToolResult(True, f"{path} 内容未变化（v{cur['version']}）")
    version = (cur["version"] + 1) if cur else 1
    blob = ctx.blobs.put(content)
    ctx.emit("artifact.written", {"path": path, "version": version, "content_blob": blob, "hash": h,
                                  "chars": len(content)})
    ctx.materialize_file(path, content, version)
    return ToolResult(True, f"已写入 {path} v{version}（{len(content)} 字符）")


@tool("read_file", "读取工作区文件。", obj({"path": {"type": "string"}}, ["path"]), effect=PURE, max_result_chars=12000)
async def read_file(args, ctx):
    path = _safe(args["path"])
    a = ctx.state.artifacts.get(path)
    if not a:
        raise ToolError("not_found", f"工作区中没有 {path}", hint=f"已有文件：{list(ctx.state.artifacts)}")
    return ctx.blobs.get_text(a["blob"])
