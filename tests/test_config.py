"""Unit tests for configuration parsing and RTSP URL helpers."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.config import (
    build_imou_rtsp_url,
    load_config,
    mask_rtsp_url,
    parse_active_hours,
    parse_roi_box,
)


class TestConfigHelpers(unittest.TestCase):
    def test_build_imou_rtsp_url_escapes_special_chars(self) -> None:
        url = build_imou_rtsp_url(
            ip="192.168.1.50",
            password="P@ss#word!",
            user="admin",
            port=554,
            channel=1,
            subtype=1,
        )
        self.assertEqual(
            url,
            "rtsp://admin:P%40ss%23word%21@192.168.1.50:554/cam/realmonitor?channel=1&subtype=1",
        )

    def test_mask_rtsp_url_hides_password(self) -> None:
        masked = mask_rtsp_url("rtsp://admin:secret123@192.168.1.100:554/cam/realmonitor?channel=1&subtype=1")
        self.assertNotIn("secret123", masked)
        self.assertIn("admin:***@192.168.1.100:554", masked)

    def test_parse_roi_box_valid_and_invalid(self) -> None:
        self.assertEqual(parse_roi_box("0.1, 0.2, 0.9, 1.0"), (0.1, 0.2, 0.9, 1.0))
        self.assertIsNone(parse_roi_box(""))
        with self.assertRaises(ValueError):
            parse_roi_box("0.8,0.2,0.5,1.0")
        with self.assertRaises(ValueError):
            parse_roi_box("0.1,0.2,0.9")

    def test_parse_active_hours(self) -> None:
        self.assertEqual(parse_active_hours("00:00-23:59"), (0, 23 * 60 + 59))
        self.assertEqual(parse_active_hours("22:30-06:15"), (22 * 60 + 30, 6 * 60 + 15))
        with self.assertRaises(ValueError):
            parse_active_hours("25:00-06:00")

    def test_load_config_single_camera_from_env(self) -> None:
        env = {
            "ZALO_BOT_TOKEN": "tok_test_123456",
            "ZALO_CHAT_IDS": "group_abc, user_xyz",
            "IMOU_CAMERA_IP": "192.168.1.100",
            "IMOU_CAMERA_PASSWORD": "SAFETY_CODE",
            "IMOU_CAMERA_NAME": "Cổng Chính",
            "CAMERAS_CONFIG_FILE": "non_existent_cameras.yaml",
            "ROI_BOX": "0.1,0.2,0.9,0.95",
            "ACTIVE_HOURS": "21:00-06:00",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = load_config(env_file=None)

        self.assertEqual(cfg.zalo.bot_token, "tok_test_123456")
        self.assertEqual(cfg.zalo.chat_ids, ["group_abc", "user_xyz"])
        self.assertEqual(len(cfg.cameras), 1)
        self.assertEqual(cfg.cameras[0].name, "Cổng Chính")
        self.assertEqual(cfg.cameras[0].roi_box, (0.1, 0.2, 0.9, 0.95))
        self.assertIn("192.168.1.100:554", cfg.cameras[0].rtsp_url)

    def test_load_config_multi_camera_from_yaml(self) -> None:
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest("PyYAML not installed in current test interpreter")

        yaml_content = """
cameras:
  - id: front
    name: "Cổng Trước"
    ip: "192.168.1.10"
    password: "pass1"
    cooldown_seconds: 45
  - id: disabled_cam
    name: "Tắt"
    ip: "192.168.1.11"
    password: "pass2"
    enabled: false
"""
        with tempfile.TemporaryDirectory() as tmp:
            yaml_path = Path(tmp) / "cameras.yaml"
            yaml_path.write_text(yaml_content, encoding="utf-8")
            env = {
                "ZALO_BOT_TOKEN": "tok_test",
                "ZALO_CHAT_IDS": "group_1",
                "CAMERAS_CONFIG_FILE": str(yaml_path),
            }
            with patch.dict(os.environ, env, clear=True):
                cfg = load_config(env_file=None)

        self.assertEqual(len(cfg.cameras), 1)
        self.assertEqual(cfg.cameras[0].camera_id, "front")
        self.assertEqual(cfg.cameras[0].cooldown_seconds, 45)


if __name__ == "__main__":
    unittest.main()
