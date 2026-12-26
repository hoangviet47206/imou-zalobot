"""YOLOv8 person detector, ROI/area filtering, and snapshot annotation utilities."""

from __future__ import annotations

import logging
import threading
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable

from src.config import DetectorConfig

logger = logging.getLogger(__name__)

COCO_PERSON_CLASS_ID = 0


@dataclass(frozen=True)
class Detection:
    """A single detected person bounding box in pixel coordinates."""

    x1: int
    y1: int
    x2: int
    y2: int
    confidence: float
    area_ratio: float

    @property
    def center(self) -> tuple[float, float]:
        return ((self.x1 + self.x2) / 2.0, (self.y1 + self.y2) / 2.0)

    @property
    def bottom_center(self) -> tuple[float, float]:
        return ((self.x1 + self.x2) / 2.0, float(self.y2))


def to_ascii_label(text: str) -> str:
    """Convert Vietnamese UTF-8 text to clean ASCII for OpenCV Hershey font overlays."""
    replaced = text.replace("đ", "d").replace("Đ", "D")
    normalized = unicodedata.normalize("NFKD", replaced)
    return normalized.encode("ascii", "ignore").decode("ascii")


def _point_in_box(px: float, py: float, box: tuple[float, float, float, float]) -> bool:
    rx1, ry1, rx2, ry2 = box
    return rx1 <= px <= rx2 and ry1 <= py <= ry2


def filter_person_detections(
    raw_boxes: Iterable[tuple[float, float, float, float, float, int]],
    frame_width: int,
    frame_height: int,
    *,
    min_confidence: float = 0.5,
    min_area_ratio: float = 0.005,
    roi_box: tuple[float, float, float, float] | None = None,
) -> list[Detection]:
    """Filter raw YOLO detections to valid 'person' boxes passing confidence, size, and ROI checks.

    Each item in `raw_boxes` is `(x1, y1, x2, y2, confidence, class_id)`.
    """
    if frame_width <= 0 or frame_height <= 0:
        return []

    frame_area = float(frame_width * frame_height)
    roi_pixels: tuple[float, float, float, float] | None = None
    if roi_box is not None:
        rx1, ry1, rx2, ry2 = roi_box
        roi_pixels = (
            rx1 * frame_width,
            ry1 * frame_height,
            rx2 * frame_width,
            ry2 * frame_height,
        )

    valid: list[Detection] = []
    for raw_x1, raw_y1, raw_x2, raw_y2, conf, class_id in raw_boxes:
        if int(class_id) != COCO_PERSON_CLASS_ID:
            continue
        confidence = float(conf)
        if confidence < min_confidence:
            continue

        x1 = max(0, min(frame_width, int(round(raw_x1))))
        y1 = max(0, min(frame_height, int(round(raw_y1))))
        x2 = max(0, min(frame_width, int(round(raw_x2))))
        y2 = max(0, min(frame_height, int(round(raw_y2))))
        if x2 <= x1 or y2 <= y1:
            continue

        area_ratio = float((x2 - x1) * (y2 - y1)) / frame_area
        if area_ratio < min_area_ratio:
            continue

        det = Detection(
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
            confidence=confidence,
            area_ratio=area_ratio,
        )

        if roi_pixels is not None:
            cx, cy = det.center
            bx, by = det.bottom_center
            if not (_point_in_box(cx, cy, roi_pixels) or _point_in_box(bx, by, roi_pixels)):
                continue

        valid.append(det)

    valid.sort(key=lambda item: item.confidence, reverse=True)
    return valid


class PersonDetector:
    """Thread-safe YOLOv8 person detector wrapper with lazy model loading."""

    def __init__(self, config: DetectorConfig, model: Any | None = None) -> None:
        self.config = config
        self._model = model
        self._infer_lock = threading.Lock()

    def load_model(self) -> Any:
        if self._model is None:
            from ultralytics import YOLO

            logger.info("Loading YOLO model: %s", self.config.model_path)
            self._model = YOLO(self.config.model_path)
            logger.info("YOLO model loaded successfully.")
        return self._model

    def detect(
        self,
        frame: Any,
        roi_box: tuple[float, float, float, float] | None = None,
    ) -> list[Detection]:
        """Run YOLOv8 inference on a BGR OpenCV frame and return filtered person detections."""
        if frame is None:
            return []

        height, width = frame.shape[:2]
        model = self.load_model()

        with self._infer_lock:
            results = model.predict(
                source=frame,
                classes=[COCO_PERSON_CLASS_ID],
                conf=self.config.confidence,
                imgsz=self.config.img_size,
                verbose=False,
            )

        raw_boxes: list[tuple[float, float, float, float, float, int]] = []
        for result in results:
            boxes = getattr(result, "boxes", None)
            if boxes is None or len(boxes) == 0:
                continue
            for box in boxes:
                coords = box.xyxy[0].tolist()
                conf = float(box.conf[0])
                cls_id = int(box.cls[0])
                raw_boxes.append((coords[0], coords[1], coords[2], coords[3], conf, cls_id))

        return filter_person_detections(
            raw_boxes,
            frame_width=width,
            frame_height=height,
            min_confidence=self.config.confidence,
            min_area_ratio=self.config.min_box_area_ratio,
            roi_box=roi_box,
        )

    def annotate_and_encode(
        self,
        frame: Any,
        detections: list[Detection],
        *,
        camera_name: str,
        timestamp_text: str,
        roi_box: tuple[float, float, float, float] | None = None,
    ) -> bytes:
        """Resize, optionally draw bounding boxes & watermark, and JPEG-encode a frame."""
        import cv2

        canvas = frame.copy()
        orig_h, orig_w = canvas.shape[:2]
        scale = 1.0

        if orig_w > self.config.snapshot_max_width:
            scale = self.config.snapshot_max_width / float(orig_w)
            new_w = self.config.snapshot_max_width
            new_h = max(1, int(round(orig_h * scale)))
            canvas = cv2.resize(canvas, (new_w, new_h), interpolation=cv2.INTER_AREA)

        cur_h, cur_w = canvas.shape[:2]

        if self.config.draw_bounding_box:
            # Optional subtle yellow ROI frame
            if roi_box is not None:
                rx1 = int(round(roi_box[0] * cur_w))
                ry1 = int(round(roi_box[1] * cur_h))
                rx2 = int(round(roi_box[2] * cur_w))
                ry2 = int(round(roi_box[3] * cur_h))
                cv2.rectangle(canvas, (rx1, ry1), (rx2, ry2), (0, 220, 255), 1)

            for det in detections:
                x1 = int(round(det.x1 * scale))
                y1 = int(round(det.y1 * scale))
                x2 = int(round(det.x2 * scale))
                y2 = int(round(det.y2 * scale))

                cv2.rectangle(canvas, (x1, y1), (x2, y2), (40, 220, 70), 2)
                label = f"Person {det.confidence:.0%}"
                (tw, th), baseline = cv2.getTextSize(
                    label, cv2.FONT_HERSHEY_SIMPLEX, 0.55, 2
                )
                label_y = max(th + 8, y1)
                cv2.rectangle(
                    canvas,
                    (x1, label_y - th - 8),
                    (x1 + tw + 10, label_y + baseline - 2),
                    (40, 180, 60),
                    -1,
                )
                cv2.putText(
                    canvas,
                    label,
                    (x1 + 5, label_y - 4),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.55,
                    (255, 255, 255),
                    2,
                    cv2.LINE_AA,
                )

        # Clean top-left header bar with ASCII camera name & timestamp
        banner_text = to_ascii_label(f"{camera_name} | {timestamp_text} | People: {len(detections)}")
        (bw, bh), _ = cv2.getTextSize(banner_text, cv2.FONT_HERSHEY_SIMPLEX, 0.55, 1)
        overlay = canvas.copy()
        cv2.rectangle(overlay, (0, 0), (min(cur_w, bw + 20), bh + 18), (20, 20, 20), -1)
        cv2.addWeighted(overlay, 0.65, canvas, 0.35, 0, canvas)
        cv2.putText(
            canvas,
            banner_text,
            (10, bh + 9),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (255, 255, 255),
            1,
            cv2.LINE_AA,
        )

        ok, encoded = cv2.imencode(
            ".jpg",
            canvas,
            [int(cv2.IMWRITE_JPEG_QUALITY), int(self.config.snapshot_jpeg_quality)],
        )
        if not ok:
            raise RuntimeError("Không thể nén ảnh JPEG từ khung hình camera.")
        return encoded.tobytes()
