"""Unit tests for person detection filtering and ASCII label helper."""

from __future__ import annotations

import unittest

from src.detector import filter_person_detections, to_ascii_label


class TestDetectorFiltering(unittest.TestCase):
    def test_filters_non_person_low_conf_and_tiny_boxes(self) -> None:
        raw_boxes = [
            # Valid person (100x200 = 20,000 / 921,600 = 2.17% area)
            (100, 100, 200, 300, 0.88, 0),
            # Car (class 2 -> must ignore)
            (300, 100, 600, 400, 0.95, 2),
            # Person below confidence threshold
            (400, 100, 500, 300, 0.35, 0),
            # Tiny noise person (10x10 = 100 / 921,600 = 0.01% area)
            (10, 10, 20, 20, 0.90, 0),
        ]
        dets = filter_person_detections(
            raw_boxes,
            frame_width=1280,
            frame_height=720,
            min_confidence=0.5,
            min_area_ratio=0.005,
        )
        self.assertEqual(len(dets), 1)
        self.assertAlmostEqual(dets[0].confidence, 0.88)

    def test_roi_box_filters_passerby_outside_gate_zone(self) -> None:
        # ROI is bottom half (y from 50% to 100%)
        roi = (0.0, 0.5, 1.0, 1.0)
        raw_boxes = [
            # Person walking far outside ROI (top area y=10..200 of 1000)
            (100, 10, 200, 200, 0.92, 0),
            # Person standing at gate inside ROI (y=550..900 of 1000)
            (300, 550, 450, 900, 0.81, 0),
        ]
        dets = filter_person_detections(
            raw_boxes,
            frame_width=1000,
            frame_height=1000,
            min_confidence=0.5,
            min_area_ratio=0.005,
            roi_box=roi,
        )
        self.assertEqual(len(dets), 1)
        self.assertEqual(dets[0].x1, 300)

    def test_to_ascii_label_converts_vietnamese(self) -> None:
        self.assertEqual(to_ascii_label("Camera Cổng Trước - Đường Đi"), "Camera Cong Truoc - Duong Di")


if __name__ == "__main__":
    unittest.main()
