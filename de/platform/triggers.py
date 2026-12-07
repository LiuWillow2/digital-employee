"""Triggers (DESIGN §13.4): manual / event (webhook) / scheduled task creation. Generic: the role declares
`trigger: {kind, source, goal_template}`; the event payload becomes the task brief."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..roles.loader import load_role
from .tasks import create_task


def fire(platform, role_id: str, payload: dict, event_id: str) -> tuple[str, bool]:
    role = load_role(role_id)
    trig = role.trigger or {}
    if trig.get("kind") != "event":
        raise ValueError(f"role {role_id} is not event-triggered")
    try:
        goal = trig.get("goal_template", "{payload}").format(payload=json.dumps(payload, ensure_ascii=False), **payload)
    except KeyError:
        goal = f"处理事件：{json.dumps(payload, ensure_ascii=False)}"
    with platform.store.tx() as tx:  # idempotent: the same event never creates two tasks
        return create_task(platform, tx, role, goal, brief=payload, client_request_id=f"trigger:{role_id}:{event_id}",
                           actor=f"trigger:{trig.get('source', 'event')}", priority=10)


def serve(platform, host: str = "127.0.0.1", port: int = 8787):
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            parts = self.path.strip("/").split("/")
            if len(parts) != 2 or parts[0] != "trigger":
                self.send_response(404)
                self.end_headers()
                return
            body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
            try:
                tid, created = fire(platform, parts[1], body, str(body.get("id") or body.get("event_id")))
                out, code = {"task_id": tid, "created": created}, 200
            except Exception as e:
                out, code = {"error": str(e)}, 400
            data = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer((host, port), H)
    return srv
