"""paper_search via the arXiv API (DESIGN §11.4)."""
from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from urllib.parse import quote

import httpx

from ..registry import PURE, ToolError, ToolResult, obj, tool


@tool("paper_search", "在 arXiv 检索论文，返回标题、作者、摘要、PDF 链接（可用 fetch_url 读取 PDF）。",
      obj({"query": {"type": "string"}, "n": {"type": "integer"}}, ["query"]), effect=PURE, timeout_s=40,
      retries=1, permissions=("network.read",), acquires=True)
async def paper_search(args, ctx):
    n = min(10, int(args.get("n", 5)))
    if os.environ.get("DE_WEB", "").startswith("mock:"):
        res, _ = await ctx.web.search("arxiv " + args["query"], n)
        if not res:
            return "未检索到论文"
        return "\n".join(f"{i}. {r['title']}\n   {r['url']}\n   {r['snippet']}" for i, r in enumerate(res, 1))
    url = f"http://export.arxiv.org/api/query?search_query=all:{quote(args['query'])}&max_results={n}"
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(url)
    except httpx.HTTPError as e:
        raise ToolError("connection", str(e), retriable=True)
    if r.status_code != 200:
        raise ToolError(f"http_{r.status_code}", "arXiv 不可用", retriable=r.status_code >= 500)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(r.text)
    out = []
    for i, e in enumerate(root.findall("a:entry", ns), 1):
        title = " ".join((e.findtext("a:title", "", ns) or "").split())
        authors = ", ".join(a.findtext("a:name", "", ns) for a in e.findall("a:author", ns))[:120]
        pdf = next((l.get("href") for l in e.findall("a:link", ns) if l.get("title") == "pdf"), e.findtext("a:id", "", ns))
        summary = " ".join((e.findtext("a:summary", "", ns) or "").split())[:300]
        out.append(f"{i}. {title}（{authors}，{(e.findtext('a:published', '', ns) or '')[:10]}）\n   {pdf}\n   {summary}")
    return ToolResult(True, "\n".join(out) if out else "未检索到论文")
