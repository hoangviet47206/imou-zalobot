"""Unit tests for Imou Open Platform cloud client."""

from __future__ import annotations

import hashlib
import unittest

from src.imou_cloud import ImouCloudError, ImouOpenClient, build_imou_sign, resolve_imou_base_url


class TestImouOpenClient(unittest.TestCase):
    def test_build_imou_sign_matches_md5_spec(self) -> None:
        expected = hashlib.md5(b"time:1710000000,nonce:abc123,appSecret:mysecret").hexdigest()
        self.assertEqual(build_imou_sign(1710000000, "abc123", "mysecret"), expected)

    def test_resolve_region_urls(self) -> None:
        self.assertEqual(resolve_imou_base_url("sg"), "https://openapi-sg.easy4ip.com:443")
        self.assertEqual(resolve_imou_base_url("https://custom.imou.example/"), "https://custom.imou.example")
        with self.assertRaises(ValueError):
            resolve_imou_base_url("mars")

    def test_access_token_and_set_message_callback(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_post(url: str, payload: dict) -> tuple[int, dict]:
            calls.append((url, payload))
            if url.endswith("/openapi/accessToken"):
                return 200, {"result": {"code": "0", "data": {"accessToken": "At_mock_token"}}}
            if url.endswith("/openapi/setMessageCallback"):
                return 200, {"result": {"code": "0", "data": {}}}
            if url.endswith("/openapi/getMessageCallback"):
                return 200, {
                    "result": {
                        "code": "0",
                        "data": {
                            "status": "on",
                            "callbackUrl": "https://imou-zalobot.test.workers.dev/imou-webhook?secret=s1",
                        },
                    }
                }
            raise AssertionError(f"Unexpected URL: {url}")

        client = ImouOpenClient("app_123", "sec_456", region_or_url="sg", http_post=fake_post)
        client.set_message_callback(
            "https://imou-zalobot.test.workers.dev/imou-webhook?secret=s1",
            status="on",
            callback_flag="capabilityEvent,alarm",
            base_push="1",
        )
        info = client.get_message_callback()

        self.assertEqual(info["status"], "on")
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1][1]["params"]["token"], "At_mock_token")
        self.assertEqual(calls[1][1]["params"]["callbackFlag"], "capabilityEvent,alarm")
        self.assertEqual(calls[1][1]["params"]["basePush"], "1")

    def test_raises_imou_cloud_error_on_nonzero_code(self) -> None:
        def fake_post(_url: str, _payload: dict) -> tuple[int, dict]:
            return 200, {"result": {"code": "SN1001", "msg": "Invalid sign"}}

        client = ImouOpenClient("app_123", "bad_sec", http_post=fake_post)
        with self.assertRaises(ImouCloudError) as ctx:
            client.get_access_token()
        self.assertEqual(ctx.exception.code, "SN1001")


if __name__ == "__main__":
    unittest.main()
