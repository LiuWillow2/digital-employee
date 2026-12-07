"""Read-only web trace viewer (DESIGN §12.3) — stdlib only, no business logic."""
from __future__ import annotations

import html
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import trace
from .explain import explain

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Trace Viewer</title>
<style>body{{font-family:-apple-system,system-ui,sans-serif;margin:0;display:flex;height:100vh}}
nav{{width:340px;overflow:auto;border-right:1px solid #ddd;padding:8px;font-size:13px}}
main{{flex:1;overflow:auto;padding:12px}} pre{{white-space:pre-wrap;font-size:12px}}
a{{text-decoration:none;color:#0645ad}} .s{{color:#666}} .tabs a{{margin-right:10px}}</style></head>
<body><nav>{nav}</nav><main>{main}</main></body></html>"""

VIEWS = ["timeline", "explain", "plan_history", "acceptance", "issues", "interventions", "errors", "cost", "tree"]


def serve(p, port: int = 8790):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/api/events":
                tid = q.get("task", [""])[0]
                body = json.dumps([e.to_dict() for e in p.store.events(tid)], ensure_ascii=False).encode()
                return self._send(body, "application/json")
            rows = p.store.tasks()
            nav = "".join(f'<div><a href="/?task={r["id"]}">{r["id"][-8:]}</a> <span class="s">{r["role"]} '
                          f'{html.escape(r["status"])}</span><br>{html.escape(r["goal"][:40])}</div><hr>'
                          for r in reversed(rows[-200:]))
            tid = q.get("task", [""])[0]
            view = q.get("view", ["timeline"])[0]
            main = "选择左侧任务"
            if tid:
                tabs = "".join(f'<a href="/?task={tid}&view={v}">{v}</a>' for v in VIEWS)
                if view == "explain":
                    content = explain(p, tid)
                elif view == "step":
                    content = trace.step_detail(p, tid, int(q.get("n", ["1"])[0]))
                else:
                    content = getattr(trace, view)(p, tid)
                main = f'<div class="tabs">{tabs} <a href="/api/events?task={tid}">raw events</a></div>' \
                       f'<pre>{html.escape(content)}</pre>'
            self._send(PAGE.format(nav=nav, main=main).encode(), "text/html; charset=utf-8")

        def _send(self, body, ctype):
            self.send_response(200)
            self.send_header("content-type", ctype)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
