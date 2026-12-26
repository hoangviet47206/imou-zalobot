"""Unit tests for ZaloBotClient matching Zalo Bot Platform API contract."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.zalo_client import (
    MAX_MULTIPART_PHOTO_BYTES,
    ZaloBotClient,
    ZaloBotError,
    _encode_multipart,
)


def _mock_response(status_code: int = 200, json_data: dict | None = None, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("No JSON")
    return resp


class TestZaloBotClient(unittest.TestCase):
    def test_get_me_success(self) -> None:
        session = MagicMock()
        session.post.return_value = _mock_response(
            200,
            {"ok": True, "result": {"id": "bot123", "display_name": "Imou Family Bot"}},
        )
        client = ZaloBotClient("secret_token_9999", session=session)
        result = client.get_me()
        self.assertEqual(result["display_name"], "Imou Family Bot")
        called_url = session.post.call_args[0][0]
        self.assertEqual(called_url, "https://bot-api.zaloplatforms.com/botsecret_token_9999/getMe")

    def test_get_updates_normalizes_single_object_result(self) -> None:
        session = MagicMock()
        session.post.return_value = _mock_response(
            200,
            {
                "ok": True,
                "result": {
                    "event_name": "message.text.received",
                    "message": {
                        "from": {"id": "u1", "display_name": "Minh"},
                        "chat": {"id": "group_family_01", "chat_type": "GROUP"},
                        "text": "@Bot xin chao",
                    },
                },
            },
        )
        client = ZaloBotClient("tok_1", session=session)
        updates = client.get_updates(timeout=20)
        self.assertEqual(len(updates), 1)
        info = client.extract_chat_info(updates[0])
        assert info is not None
        self.assertEqual(info.chat_id, "group_family_01")
        self.assertEqual(info.chat_type, "GROUP")
        self.assertEqual(info.sender_name, "Minh")

    def test_send_photo_multipart_bytes(self) -> None:
        session = MagicMock()
        session.post.return_value = _mock_response(
            200,
            {"ok": True, "result": {"message_id": "m1", "date": 1750000000000}},
        )
        client = ZaloBotClient("tok_1", session=session)
        res = client.send_photo("group_1", b"\xff\xd8\xff\xe0jpegdata", caption="Có người!")
        self.assertTrue(res["ok"])
        kwargs = session.post.call_args.kwargs
        self.assertEqual(kwargs["data"], {"chat_id": "group_1", "caption": "Có người!"})
        self.assertIn("photo", kwargs["files"])
        self.assertEqual(kwargs["files"]["photo"][2], "image/jpeg")

    def test_send_photo_local_file_path(self) -> None:
        session = MagicMock()
        session.post.return_value = _mock_response(200, {"ok": True, "result": {"message_id": "m2"}})
        client = ZaloBotClient("tok_1", session=session)
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "gate.png"
            img_path.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")
            client.send_photo("group_1", img_path, caption="Test PNG")

        kwargs = session.post.call_args.kwargs
        self.assertEqual(kwargs["files"]["photo"][0], "gate.png")
        self.assertEqual(kwargs["files"]["photo"][2], "image/png")

    def test_send_photo_public_url_uses_json(self) -> None:
        session = MagicMock()
        session.post.return_value = _mock_response(200, {"ok": True, "result": {"message_id": "m3"}})
        client = ZaloBotClient("tok_1", session=session)
        client.send_photo("group_1", "https://example.com/test.jpg", caption="URL Photo")
        kwargs = session.post.call_args.kwargs
        self.assertEqual(
            kwargs["json"],
            {
                "chat_id": "group_1",
                "photo": "https://example.com/test.jpg",
                "caption": "URL Photo",
            },
        )
        self.assertIsNone(kwargs["files"])

    def test_send_photo_rejects_oversized_file(self) -> None:
        session = MagicMock()
        client = ZaloBotClient("tok_1", session=session)
        oversized = b"x" * (MAX_MULTIPART_PHOTO_BYTES + 1)
        with self.assertRaises(ValueError):
            client.send_photo("group_1", oversized)

    @patch("src.zalo_client.time.sleep", return_value=None)
    def test_retries_on_http_503_then_succeeds(self, _mock_sleep: MagicMock) -> None:
        session = MagicMock()
        session.post.side_effect = [
            _mock_response(503, {"ok": False, "description": "Service Unavailable"}),
            _mock_response(200, {"ok": True, "result": {"message_id": "m_ok"}}),
        ]
        client = ZaloBotClient("tok_1", max_retries=3, retry_backoff=0.01, session=session)
        resp = client.send_message("group_1", "Hello family")
        self.assertTrue(resp["ok"])
        self.assertEqual(session.post.call_count, 2)

    def test_raises_zalo_bot_error_on_ok_false(self) -> None:
        session = MagicMock()
        session.post.return_value = _mock_response(
            200,
            {"ok": False, "error_code": 400, "description": "Bad Request: chat_id invalid"},
        )
        client = ZaloBotClient("tok_1", max_retries=1, session=session)
        with self.assertRaises(ZaloBotError) as ctx:
            client.send_message("bad_id", "Hello")
        self.assertEqual(ctx.exception.error_code, 400)

    def test_stdlib_multipart_encoder_formats_photo_field(self) -> None:
        body, content_type = _encode_multipart(
            {"chat_id": "group_1", "caption": "Có người"},
            "photo",
            ("snap.jpg", b"\xff\xd8\xff", "image/jpeg"),
        )
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="chat_id"\r\n\r\ngroup_1', body)
        self.assertIn(b'name="photo"; filename="snap.jpg"', body)
        self.assertIn(b"Content-Type: image/jpeg\r\n\r\n\xff\xd8\xff", body)


if __name__ == "__main__":
    unittest.main()
