"""Integration tests for the built-in HTTP health and manual snapshot server."""

from __future__ import annotations

import json
import unittest
from urllib.request import Request, urlopen

from src.health_server import HealthServer


class TestHealthServer(unittest.TestCase):
    def test_health_status_and_manual_snapshot_endpoints(self) -> None:
        triggered: list[str | None] = []

        def fake_status() -> dict:
            return {"status": "running", "cameras": [{"camera_id": "cam_1", "connected": True}]}

        def fake_snapshot(camera_id: str | None) -> dict:
            triggered.append(camera_id)
            return {"ok": True, "dispatched_cameras": [camera_id or "cam_1"]}

        server = HealthServer("127.0.0.1", 0, fake_status, fake_snapshot)
        server.start()
        try:
            assert server._server is not None
            port = server._server.server_address[1]

            with urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read()), {"status": "ok"})

            with urlopen(f"http://127.0.0.1:{port}/api/status", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read())
                self.assertEqual(data["status"], "running")

            req = Request(
                f"http://127.0.0.1:{port}/api/snapshot?camera_id=cam_1",
                data=b"",
                method="POST",
            )
            with urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read())["dispatched_cameras"], ["cam_1"])
            self.assertEqual(triggered, ["cam_1"])
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
