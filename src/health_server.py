"""Lightweight HTTP healthcheck and on-demand snapshot trigger server (stdlib only)."""

from __future__ import annotations

import json
import logging
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)


class HealthServer:
    """Minimal HTTP server exposing `/health`, `/api/status`, and `POST /api/snapshot`."""

    def __init__(
        self,
        host: str,
        port: int,
        status_provider: Callable[[], dict[str, Any]],
        snapshot_trigger: Callable[[str | None], dict[str, Any]] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self._status_provider = status_provider
        self._snapshot_trigger = snapshot_trigger
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        status_provider = self._status_provider
        snapshot_trigger = self._snapshot_trigger

        class _Handler(BaseHTTPRequestHandler):
            def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/health":
                    self._send_json(HTTPStatus.OK, {"status": "ok"})
                    return
                if parsed.path == "/api/status":
                    self._send_json(HTTPStatus.OK, status_provider())
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/api/snapshot" and snapshot_trigger is not None:
                    params = parse_qs(parsed.query)
                    camera_id = params.get("camera_id", [None])[0]
                    try:
                        result = snapshot_trigger(camera_id)
                        self._send_json(HTTPStatus.OK, result)
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                logger.debug("HealthServer: " + format, *args)

        self._server = ThreadingHTTPServer((self.host, self.port), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="health-http-server",
            daemon=True,
        )
        self._thread.start()
        logger.info("Health server listening on http://%s:%d (/health, /api/status)", self.host, self.port)

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
