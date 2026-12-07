"""Material quality checks shared by every acquisition tool (DESIGN §11.2)."""
from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "gclid", "fbclid", "ref", "spm"}


def normalize_url(url: str) -> str:
    u = urlsplit(url.strip())
    scheme = "https" if u.scheme in ("http", "https") else u.scheme
    netloc = u.netloc.lower().removeprefix("www.")
    path = u.path.rstrip("/") or "/"
    q = urlencode(sorted((k, v) for k, v in parse_qsl(u.query) if k.lower() not in _TRACKING))
    return urlunsplit((scheme, netloc, path, q, ""))


class _Extract(HTMLParser):
    SKIP = {"script", "style", "noscript", "nav", "footer", "header", "svg", "form", "aside"}
    BLOCK = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "tr", "br", "section", "article", "pre", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.title, self._skip, self._in_title = [], "", 0, False
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        style = (a.get("style") or "").replace(" ", "").lower()
        if tag in self.SKIP or "display:none" in style:
            self._skip += 1
            if "display:none" in style and tag not in self.SKIP:
                self.hidden.append(tag)
        if tag == "title":
            self._in_title = True
        if tag in self.BLOCK:
            self.out.append("\n")
        if tag in ("h1", "h2", "h3"):
            self.out.append("## ")

    def handle_endtag(self, tag):
        if tag in self.SKIP or (self.hidden and tag == self.hidden[-1]):
            self._skip = max(0, self._skip - 1)
            if self.hidden and tag == self.hidden[-1]:
                self.hidden.pop()
        if tag == "title":
            self._in_title = False
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.out.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    """Runs inside the isolation process pool."""
    p = _Extract()
    try:
        p.feed(html)
    except Exception:
        pass
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.out))
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return p.title.strip(), text


def pdf_to_text(data: bytes, max_pages: int = 40) -> tuple[str, str, int, bool]:
    import io
    from pypdf import PdfReader

    r = PdfReader(io.BytesIO(data))
    n = len(r.pages)
    parts = []
    for i, page in enumerate(r.pages[:max_pages]):
        parts.append(f"[第{i + 1}页]\n" + (page.extract_text() or ""))
    title = (r.metadata.title if r.metadata and r.metadata.title else "") or ""
    return title, "\n\n".join(parts), n, n > max_pages


_PAYWALL = re.compile(r"subscribe to (continue|read)|create a free account to|订阅后(继续)?阅读|登录后(查看|阅读)|"
                      r"this content is for (subscribers|members)", re.I)
_CAPTCHA = re.compile(r"verify you are (a )?human|are you a robot|captcha|请完成安全验证|人机验证|"
                      r"checking your browser", re.I)


def classify(status: int, raw_len: int, text: str) -> tuple[str, str] | None:
    """Return (error_type, hint) when the page is not usable material."""
    if status in (401, 403):
        return f"http_{status}", "站点拒绝访问，尝试该内容的其他来源或使用搜索结果摘要"
    if status == 404:
        return "http_404", "页面不存在，换一个来源"
    if status >= 500:
        return f"http_{status}", "站点暂时不可用，可稍后重试或换来源"
    if status >= 400:
        return f"http_{status}", "请求失败，换来源"
    if _CAPTCHA.search(text[:3000]):
        return "captcha", "遇到人机验证页，换一个来源"
    if _PAYWALL.search(text[:3000]) and len(text) < 3000:
        return "paywall", "付费墙/登录墙，换一个来源"
    if len(text) < 200 and raw_len > 20000:
        return "js_rendered", "页面需要 JS 渲染、正文为空，换来源（首版不接入无头浏览器）"
    if len(text.strip()) < 40:
        return "empty_content", "正文过短，换来源"
    return None


LOW_QUALITY_DOMAINS = {"contentfarm.example", "seo-spam.example", "copycat.example"}


def chunk(text: str, size: int = 800, overlap: int = 100) -> list[str]:
    if len(text) <= size:
        return [text]
    out, i = [], 0
    while i < len(text):
        out.append(text[i:i + size])
        i += size - overlap
    return out
