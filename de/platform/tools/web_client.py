"""Search / fetch providers with availability-based switching (DESIGN §11.2).

DE_WEB=mock:<fixture.json> switches both search and fetch to an offline fixture (tests, demos, E11).
"""
from __future__ import annotations

import html as htmllib
import json
import os
import re
from pathlib import Path
from urllib.parse import quote_plus, unquote

import httpx

from ..infra_health import InfraHealth
from .registry import ToolError


class MockWeb:
    def __init__(self, path: Path):
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        self.pages = d["pages"]
        self.down = set(d.get("down", []))

    def search(self, query: str, n: int) -> list[dict]:
        flag = os.environ.get("DE_MOCK_SEARCH_DOWN")
        if flag and (flag == "1" or os.path.exists(flag)):
            raise ToolError("search_auth", "mock search provider key revoked", infra="search:mock")
        toks = [t for t in re.split(r"[\s,，、]+", query.lower()) if t]
        scored = []
        for url, p in self.pages.items():
            if p.get("unlisted"):
                continue
            hay = (p.get("title", "") + " " + p.get("text", p.get("html", ""))).lower()
            title = p.get("title", "").lower()
            s = sum(3 if t in title else (1 if t in hay else 0) for t in toks)
            if s:
                scored.append((s, url, p))
        scored.sort(key=lambda x: (-x[0], x[1]))
        out = []
        for s, url, p in scored[:n]:
            body = re.sub(r"<[^>]+>", " ", p.get("text", p.get("html", "")))
            out.append({"title": p.get("title", url), "url": url, "snippet": re.sub(r"\s+", " ", body)[:200]})
        return out

    def fetch(self, url: str) -> tuple[int, str, str, bytes]:
        from .quality import normalize_url
        p = self.pages.get(url) or next((v for k, v in self.pages.items() if normalize_url(k) == normalize_url(url)), None)
        if p is None:
            return 404, url, "text/html", b"not found"
        if p.get("redirect"):
            return self.fetch(p["redirect"])
        body = p.get("html") or f"<html><head><title>{p.get('title', '')}</title></head><body>" + \
            "".join(f"<p>{htmllib.escape(x)}</p>" for x in p.get("text", "").split("\n") if x.strip()) + "</body></html>"
        return p.get("status", 200), url, p.get("content_type", "text/html"), body.encode("utf-8")


class WebClient:
    def __init__(self, cfg: dict, infra: InfraHealth | None = None):
        self.cfg = cfg.get("web", {})
        self.infra = infra
        self.mock: MockWeb | None = None
        spec = os.environ.get("DE_WEB", "")
        if spec.startswith("mock:"):
            self.mock = MockWeb(Path(spec[5:]))
        self.ua = self.cfg.get("user_agent", "de-research-bot/0.1")

    def providers(self) -> list[str]:
        if self.mock:
            return ["mock"]
        out = []
        for p in self.cfg.get("search_providers", ["duckduckgo"]):
            if p == "tavily" and not os.environ.get("TAVILY_API_KEY"):
                continue
            if p == "brave" and not os.environ.get("BRAVE_API_KEY"):
                continue
            out.append(p)
        return out or ["duckduckgo"]

    async def search(self, query: str, n: int = 8) -> tuple[list[dict], str]:
        errors = []
        for prov in self.providers():
            dep = f"search:{prov}"
            if self.infra and not self.infra.allow(dep):
                errors.append(f"{prov}: breaker open")
                continue
            try:
                if prov == "mock":
                    res = self.mock.search(query, n)
                else:
                    res = await getattr(self, f"_search_{prov}")(query, n)
                if self.infra:
                    self.infra.record_success(dep)
                return res, prov
            except ToolError as e:
                if self.infra:
                    self.infra.record_failure(dep, infra=bool(e.infra), message=e.message)
                errors.append(f"{prov}: {e.message}")
            except (httpx.HTTPError, ValueError) as e:
                if self.infra:
                    self.infra.record_failure(dep, infra=False, message=str(e))
                errors.append(f"{prov}: {type(e).__name__} {e}")
        raise ToolError("search_unavailable", "所有搜索服务均不可用：" + "; ".join(errors),
                        retriable=True, infra=",".join(f"search:{p}" for p in self.providers()),
                        hint="搜索服务暂不可用")

    async def probe(self) -> bool:
        """Health probe for InfraHealth: true if any provider answers (bypasses breakers)."""
        for prov in self.providers():
            try:
                if prov == "mock":
                    self.mock.search("health check", 1)
                else:
                    await getattr(self, f"_search_{prov}")("health check", 1)
                return True
            except Exception:
                continue
        return False

    async def _search_tavily(self, q, n):
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post("https://api.tavily.com/search",
                             json={"api_key": os.environ["TAVILY_API_KEY"], "query": q, "max_results": n})
        if r.status_code in (401, 403, 432):
            raise ToolError("search_auth", f"tavily {r.status_code}", infra="search:tavily")
        r.raise_for_status()
        return [{"title": x.get("title"), "url": x.get("url"), "snippet": (x.get("content") or "")[:300]}
                for x in r.json().get("results", [])]

    async def _search_brave(self, q, n):
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get("https://api.search.brave.com/res/v1/web/search", params={"q": q, "count": n},
                            headers={"X-Subscription-Token": os.environ["BRAVE_API_KEY"], "Accept": "application/json"})
        if r.status_code in (401, 403, 429):
            raise ToolError("search_auth", f"brave {r.status_code}", infra="search:brave" if r.status_code != 429 else None)
        r.raise_for_status()
        return [{"title": x.get("title"), "url": x.get("url"), "snippet": re.sub("<[^>]+>", "", x.get("description", ""))}
                for x in r.json().get("web", {}).get("results", [])]

    async def _search_duckduckgo(self, q, n):
        async with httpx.AsyncClient(timeout=20, headers={"User-Agent": "Mozilla/5.0 " + self.ua},
                                     follow_redirects=True) as c:
            r = await c.get("https://html.duckduckgo.com/html/?q=" + quote_plus(q))
        r.raise_for_status()
        out = []
        for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>(.*?)'
                             r'(?:<a[^>]+class="result__snippet"[^>]*>(.*?)</a>|</div>)', r.text, re.S):
            href = htmllib.unescape(m.group(1))
            um = re.search(r"uddg=([^&]+)", href)
            url = unquote(um.group(1)) if um else href
            if "duckduckgo.com/y.js" in url:
                continue
            out.append({"title": re.sub("<[^>]+>", "", htmllib.unescape(m.group(2))).strip(), "url": url,
                        "snippet": re.sub("<[^>]+>", "", htmllib.unescape(m.group(4) or "")).strip()[:300]})
            if len(out) >= n:
                break
        return out

    async def fetch(self, url: str) -> tuple[int, str, str, bytes]:
        if self.mock:
            return self.mock.fetch(url)
        max_bytes = self.cfg.get("max_bytes", 15_000_000)
        try:
            async with httpx.AsyncClient(timeout=self.cfg.get("fetch_timeout_s", 30), follow_redirects=True,
                                         headers={"User-Agent": "Mozilla/5.0 " + self.ua}) as c:
                async with c.stream("GET", url) as r:
                    chunks, total = [], 0
                    async for b in r.aiter_bytes():
                        chunks.append(b)
                        total += len(b)
                        if total > max_bytes:
                            break
                    return r.status_code, str(r.url), r.headers.get("content-type", ""), b"".join(chunks)
        except httpx.TimeoutException:
            raise ToolError("timeout", "请求超时", retriable=True)
        except httpx.HTTPError as e:
            raise ToolError("connection", f"{type(e).__name__}: {e}", retriable=True)
