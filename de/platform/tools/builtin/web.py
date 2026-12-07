"""web_search / fetch_url (DESIGN §11.2) with the shared material quality checks."""
from __future__ import annotations

import time

from ...isolation import IsolatedFailure, run_isolated
from ..quality import classify, html_to_text, normalize_url, pdf_to_text
from ..registry import PURE, ToolError, ToolResult, obj, tool
from .sources import register_source


@tool("web_search", "网络搜索。返回标题、URL、摘要。摘要只用于判断是否值得打开，不能作为引用依据。",
      obj({"query": {"type": "string"}, "n": {"type": "integer"}}, ["query"]),
      effect=PURE, timeout_s=40, retries=1, permissions=("network.read",), acquires=True)
async def web_search(args, ctx):
    n = min(10, int(args.get("n", 6)))
    key = f"search:{args['query']}:{n}"
    cached = ctx.store.cache_get(key)
    if cached is not None:
        res, prov = cached["results"], cached["provider"]
    else:
        res, prov = await ctx.web.search(args["query"], n)
        ctx.store.cache_put(key, "web_search", {"results": res, "provider": prov}, ttl=24 * 3600)
    if not res:
        return ToolResult(True, f"搜索「{args['query']}」无结果。可换关键词、换语言或换来源类型。", data={"results": []})
    known = {s.get("norm_url"): sid for sid, s in ctx.state.sources.items()}
    lines = []
    for i, r in enumerate(res, 1):
        tag = f"（已获取为 {known[normalize_url(r['url'])]}）" if normalize_url(r["url"]) in known else ""
        lines.append(f"{i}. {r['title']}{tag}\n   {r['url']}\n   {r.get('snippet', '')[:200]}")
    return ToolResult(True, f"[{prov}] 「{args['query']}」的搜索结果：\n" + "\n".join(lines), data={"results": res})


@tool("fetch_url", "获取网页或 PDF 正文并注册为来源（返回 source_id 与预览）。全文用 read_source / search_source 阅读，"
      "或用 delegate_read 交给子 Agent 精读。",
      obj({"url": {"type": "string"}}, ["url"]), effect=PURE, timeout_s=90, retries=2,
      permissions=("network.read",), acquires=True)
async def fetch_url(args, ctx):
    url = args["url"].strip()
    if not url.startswith(("http://", "https://")):
        raise ToolError("invalid_url", "URL 必须以 http(s):// 开头")
    norm = normalize_url(url)
    for sid, s in ctx.state.sources.items():
        if s.get("norm_url") == norm:
            return ToolResult(True, f"该页面已注册为 {sid}：{s['title']}", data={"source_id": sid})
    # cross-task source cache (§11.7): reuse content, keep the original fetched_at
    cache_key = "src:" + norm
    cached = ctx.store.cache_get(cache_key)
    meta = {}
    if cached:
        title, text, fetched_at, meta = cached["title"], ctx.blobs.get_text(cached["blob"]), cached["fetched_at"], cached.get("meta", {})
        meta = dict(meta, from_cache=True)
    else:
        status, final_url, ctype, data = await ctx.web.fetch(url)
        fetched_at = time.time()
        if "pdf" in ctype.lower() or data[:5] == b"%PDF-":
            try:
                title, text, pages, truncated = await run_isolated(pdf_to_text, data, timeout=60)
            except IsolatedFailure as e:
                raise ToolError(e.kind, str(e), hint="该 PDF 无法解析，换一个来源")
            except Exception as e:
                raise ToolError("bad_pdf", f"PDF 解析失败：{e}", hint="换一个来源")
            meta = {"pages": pages, "truncated": truncated, "content_type": "pdf"}
            bad = classify(status, len(data), text)
        else:
            if b"\x00" in data[:2000]:
                raise ToolError("binary_content", "返回的是二进制内容", hint="换一个来源")
            raw = data.decode("utf-8", errors="replace")
            try:
                title, text = await run_isolated(html_to_text, raw, timeout=30)
            except IsolatedFailure as e:
                raise ToolError(e.kind, str(e), hint="页面过大或异常，换一个来源")
            bad = classify(status, len(data), text)
        if bad:
            raise ToolError(bad[0], f"{url} 不可用：{bad[0]}", hint=bad[1], retriable=bad[0].startswith("http_5"))
        if final_url != url:
            meta["final_url"] = final_url
        ctx.store.cache_put(cache_key, "fetch_url", {"title": title, "blob": ctx.blobs.put(text),
                                                     "fetched_at": fetched_at, "meta": meta}, ttl=7 * 24 * 3600)
    sid, new = register_source(ctx, url=url, title=title or url, text=text, kind=meta.get("content_type", "web"),
                               meta=meta, fetched_at=fetched_at)
    s = ctx.state.sources[sid]
    if not new:
        return ToolResult(True, f"内容与已有来源 {sid} 相同（重复内容，未重复注册）", data={"source_id": sid})
    flags = s.get("flags") or []
    warn = f"\n⚠ 该来源被标记：{flags}" if flags else ""
    extra = "（来自跨任务缓存，时效按原始获取时间）" if meta.get("from_cache") else ""
    return ToolResult(True, f"已注册 {sid}{extra}：{s['title']}（{s['chars']} 字符）{warn}\n预览：{s['preview'][:400]}",
                      data={"source_id": sid})
