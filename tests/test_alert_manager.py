"""Unit tests for AlertPolicy, active hours, SnapshotStore, and AlertDispatcher."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

from src.alert_manager import (
    AlertDispatcher,
    AlertPolicy,
    AlertTask,
    SnapshotStore,
    is_within_active_hours,
)
from src.config import AlertConfig
from src.detector import Detection
from src.zalo_client import ZaloBotError


def _fake_people(count: int = 1) -> list[Detection]:
    return [
        Detection(x1=100 + i * 10, y1=100, x2=220 + i * 10, y2=340, confidence=0.87, area_ratio=0.04)
        for i in range(count)
    ]


class TestAlertManager(unittest.TestCase):
    def test_active_hours_daytime_and_overnight(self) -> None:
        # Daytime 08:00-18:00
        self.assertTrue(is_within_active_hours((8 * 60, 18 * 60), datetime(2026, 12, 25, 12, 0)))
        self.assertFalse(is_within_active_hours((8 * 60, 18 * 60), datetime(2026, 12, 25, 20, 0)))

        # Overnight 22:00-06:00
        self.assertTrue(is_within_active_hours((22 * 60, 6 * 60), datetime(2026, 12, 25, 23, 30)))
        self.assertTrue(is_within_active_hours((22 * 60, 6 * 60), datetime(2026, 12, 25, 3, 15)))
        self.assertFalse(is_within_active_hours((22 * 60, 6 * 60), datetime(2026, 12, 25, 14, 0)))

    def test_presence_mode_alerts_once_and_does_not_repeat_while_person_stays(self) -> None:
        policy = AlertPolicy(
            confirm_frames=2,
            active_minute_range=(0, 23 * 60 + 59),
            alert_on_new_entry_only=True,
            exit_clear_seconds=20.0,
            alert_on_count_increase=True,
        )
        now = datetime(2026, 12, 26, 10, 0)

        # Frame 1 -> not confirmed yet
        self.assertFalse(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=100.0))
        # Frame 2 -> confirmed! Fires ONCE
        self.assertTrue(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=101.0))

        # Same person stays for 10 full minutes (far beyond 60s cooldown) -> NEVER re-alerts!
        for t in (162.0, 250.0, 400.0, 700.0):
            self.assertFalse(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=t))

        # Brief 5-second occlusion/flicker (< 20s exit_clear_seconds) -> stays occupied, does NOT re-alert!
        self.assertFalse(policy.evaluate("cam_1", [], 60, now_dt=now, now_monotonic=705.0))
        self.assertFalse(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=706.0))
        self.assertFalse(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=707.0))

        # Second person enters while first is still present -> confirmed over 2 frames -> fires ONCE!
        self.assertFalse(policy.evaluate("cam_1", _fake_people(2), 60, now_dt=now, now_monotonic=730.0))
        self.assertTrue(policy.evaluate("cam_1", _fake_people(2), 60, now_dt=now, now_monotonic=731.0))

        # Flicker 2 -> 1 -> 2 does NOT spam again
        self.assertFalse(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=750.0))
        self.assertFalse(policy.evaluate("cam_1", _fake_people(2), 60, now_dt=now, now_monotonic=751.0))
        self.assertFalse(policy.evaluate("cam_1", _fake_people(2), 60, now_dt=now, now_monotonic=752.0))

        # Everyone leaves for >= 20 seconds -> re-arms!
        self.assertFalse(policy.evaluate("cam_1", [], 60, now_dt=now, now_monotonic=775.0))
        self.assertFalse(policy.get_camera_presence("cam_1")["occupied"])

        # After cooldown (731 + 60 = 791), new person enters -> fires fresh alert!
        self.assertFalse(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=800.0))
        self.assertTrue(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=801.0))
        self.assertEqual(policy.get_total_alerts("cam_1"), 3)

    def test_classic_periodic_mode_still_enforces_cooldown(self) -> None:
        policy = AlertPolicy(
            confirm_frames=2,
            active_minute_range=(0, 23 * 60 + 59),
            alert_on_new_entry_only=False,
        )
        now = datetime(2026, 12, 25, 13, 0)

        self.assertFalse(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=100.0))
        self.assertFalse(policy.evaluate("cam_1", [], 60, now_dt=now, now_monotonic=101.0))
        self.assertFalse(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=102.0))
        self.assertTrue(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=103.0))

        # Within 60s cooldown -> suppressed
        self.assertFalse(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=120.0))
        self.assertFalse(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=121.0))

        # After cooldown -> fires again in classic mode
        self.assertTrue(policy.evaluate("cam_1", _fake_people(1), 60, now_dt=now, now_monotonic=164.0))
        self.assertEqual(policy.get_total_alerts("cam_1"), 2)

    def test_snapshot_store_prunes_old_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SnapshotStore(Path(tmp), max_keep=3)
            for idx in range(5):
                saved = store.save("cam_1", b"fakejpg", datetime(2026, 12, 25, 13, 0, idx))
                # Ensure distinct ascending mtimes across fast filesystems
                os.utime(saved, (1_700_000_000 + idx, 1_700_000_000 + idx))
            remaining = list(Path(tmp).glob("*.jpg"))
            self.assertEqual(len(remaining), 3)

    def test_dispatcher_falls_back_to_text_if_photo_fails(self) -> None:
        mock_zalo = MagicMock()
        mock_zalo.send_photo.side_effect = ZaloBotError("Image upload failed", status_code=424)
        mock_zalo.send_message.return_value = {"ok": True}

        dispatcher = AlertDispatcher(
            zalo_client=mock_zalo,
            alert_config=AlertConfig(send_text_fallback=True),
        )
        task = AlertTask(
            camera_id="cam_1",
            camera_name="Cổng Trước",
            chat_ids=["group_family"],
            caption="🚨 Phát hiện 1 người",
            jpeg_bytes=b"jpgdata",
            filename="snap.jpg",
        )
        dispatcher.deliver_sync(task)

        mock_zalo.send_photo.assert_called_once()
        mock_zalo.send_message.assert_called_once()
        self.assertEqual(dispatcher.get_stats()["alerts_sent"], 1)


if __name__ == "__main__":
    unittest.main()
