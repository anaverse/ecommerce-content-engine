"""A small HTTP endpoint so an automation tool (n8n, Make, Zapier) can drive the engine.

POST /draft   {"task_id": "...", "event_id": "...", "name": "...", "tags": ["blog"], "description": "<brief>"}
              event_id (or task_id + the exact brief) de-duplicates retries: one paid draft per request.
POST /decide  {"task_id": "...", "decision": "approve"|"reject", "reason": "too-salesy", "note": ""}
GET  /health
Every POST needs the header X-Webhook-Secret: <CONTENT_ENGINE_SECRET>.
"""
from __future__ import annotations

import hmac
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

from .review_queue import InProgress, LostReservation

MAX_BODY = 256 * 1024
LENGTH = re.compile(r"[0-9]{1,10}")   # ASCII only; [0-9] never matches other scripts' digits
READ_TIMEOUT = 15   # seconds a client may take to send its headers and body
Handler = Callable[[dict], dict]


def authorize(route: str, given_secret: str | None, secret: str, handlers: dict[str, Handler],
              content_length: str | None) -> tuple[int, dict] | int:
    """Everything that can be decided from the headers alone, before reading a byte of the body.
    Returns an error response, or the number of body bytes to read."""
    if route not in handlers:
        return 404, {"error": "not found"}
    # Constant-time compare: an accepted /draft call spends money.
    if not given_secret or not hmac.compare_digest(given_secret.encode(), secret.encode()):
        return 401, {"error": "bad or missing X-Webhook-Secret"}
    if content_length is None:
        return 411, {"error": "Content-Length required"}
    # ASCII decimal digits only, and few of them: rejects "-1", "abc", "1e3", Unicode digits
    # that isdigit() accepts but int() refuses, and huge numbers, all before int() runs.
    value = content_length.strip()
    if not LENGTH.fullmatch(value):
        return 400, {"error": "bad Content-Length"}
    length = int(value)
    if length > MAX_BODY:
        return 413, {"error": "request too large"}
    return length


def handle(route: str, raw: bytes, given_secret: str | None, secret: str,
           handlers: dict[str, Handler]) -> tuple[int, dict]:
    """Pure request logic, separate from the socket so it can be tested directly."""
    if route not in handlers:
        return 404, {"error": "not found"}
    if not given_secret or not hmac.compare_digest(given_secret.encode(), secret.encode()):
        return 401, {"error": "bad or missing X-Webhook-Secret"}
    try:
        body = json.loads(raw or b"{}")
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        return 400, {"error": "body must be a JSON object"}
    try:
        return 200, handlers[route](body)
    except (InProgress, LostReservation) as e:   # the same delivery is (or was) drafted by another worker
        return 409, {"error": str(e)}
    except KeyError as e:
        return 400, {"error": f"missing field {e}"}
    except ValueError as e:  # no channel, nothing in the catalog matches, bad decision...
        return 422, {"error": str(e)}


def serve(handlers: dict[str, Handler], host: str = "127.0.0.1", port: int = 8787) -> None:
    secret = os.environ.get("CONTENT_ENGINE_SECRET", "")
    if len(secret) < 16:
        raise SystemExit("Set CONTENT_ENGINE_SECRET (16+ characters; e.g. `openssl rand -hex 32`).")

    class Server(BaseHTTPRequestHandler):
        timeout = READ_TIMEOUT   # applied to the socket: a stalled client can't hold a thread forever

        def _send(self, code: int, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            self._send(200, {"ok": True}) if self.path == "/health" else self._send(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            given = self.headers.get("X-Webhook-Secret")
            checked = authorize(self.path, given, secret, handlers, self.headers.get("Content-Length"))
            if isinstance(checked, tuple):
                self.close_connection = True
                return self._send(*checked)
            try:
                raw = self.rfile.read(checked)
            except OSError:   # includes the read timeout
                self.close_connection = True
                return
            if len(raw) != checked:
                self.close_connection = True
                return self._send(400, {"error": "body shorter than Content-Length"})
            self._send(*handle(self.path, raw, given, secret, handlers))

    print(f"Listening on http://{host}:{port}  (POST /draft, POST /decide, GET /health)")
    ThreadingHTTPServer((host, port), Server).serve_forever()
