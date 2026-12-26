"""Threaded Imou RTSP stream reader with anti-lag latest-frame buffer and auto-reconnect."""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

from src.config import CameraConfig

logger = logging.getLogger(__name__)


@dataclass
class StreamStats:
    """Live health metrics for a single camera stream."""

    camera_id: str
    camera_name: str
    connected: bool = False
    frames_read: int = 0
    reconnect_count: int = 0
    last_frame_epoch: float | None = None
    last_error: str | None = None


class RTSPFrameGrabber:
    """Continuously drains an RTSP stream in a background thread and keeps only the latest frame.

    Keeping a dedicated reader thread avoids OpenCV/FFmpeg internal buffer bloat, ensuring
    YOLOv8 always runs inference on a fresh real-time frame instead of a 15-second-old frame.
    """

    def __init__(
        self,
        camera: CameraConfig,
        reconnect_initial_delay: float = 2.0,
        reconnect_max_delay: float = 30.0,
        read_fail_threshold: int = 15,
    ) -> None:
        self.camera = camera
        self.reconnect_initial_delay = reconnect_initial_delay
        self.reconnect_max_delay = reconnect_max_delay
        self.read_fail_threshold = read_fail_threshold

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._latest_frame: Any = None
        self._latest_frame_epoch: float | None = None
        self._stats = StreamStats(camera_id=camera.camera_id, camera_name=camera.name)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        # TCP transport avoids smeared/corrupted frames over Wi-Fi on Imou cameras.
        os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"rtsp-{self.camera.camera_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def get_latest_frame(self) -> tuple[Any, float | None]:
        """Return a copy of the latest BGR frame and its UNIX epoch timestamp."""
        with self._lock:
            if self._latest_frame is None:
                return None, None
            return self._latest_frame.copy(), self._latest_frame_epoch

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "camera_id": self._stats.camera_id,
                "camera_name": self._stats.camera_name,
                "connected": self._stats.connected,
                "frames_read": self._stats.frames_read,
                "reconnect_count": self._stats.reconnect_count,
                "last_frame_epoch": self._stats.last_frame_epoch,
                "last_error": self._stats.last_error,
            }

    def _open_capture(self) -> Any:
        import cv2

        cap = cv2.VideoCapture(self.camera.rtsp_url, cv2.CAP_FFMPEG)
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:  # pragma: no cover - backend dependent
            pass
        return cap

    def _run(self) -> None:
        delay = self.reconnect_initial_delay
        logger.info(
            "[%s] Starting RTSP grabber for %s (%s)",
            self.camera.camera_id,
            self.camera.name,
            self.camera.masked_rtsp_url,
        )

        while not self._stop_event.is_set():
            cap = self._open_capture()
            if not cap.isOpened():
                err = f"Không thể mở luồng RTSP: {self.camera.masked_rtsp_url}"
                logger.warning("[%s] %s. Thử lại sau %.1fs...", self.camera.camera_id, err, delay)
                with self._lock:
                    self._stats.connected = False
                    self._stats.reconnect_count += 1
                    self._stats.last_error = err
                cap.release()
                self._stop_event.wait(delay)
                delay = min(self.reconnect_max_delay, delay * 2)
                continue

            logger.info("[%s] Connected to RTSP stream (%s)", self.camera.camera_id, self.camera.name)
            delay = self.reconnect_initial_delay
            consecutive_failures = 0

            with self._lock:
                self._stats.connected = True
                self._stats.last_error = None

            try:
                while not self._stop_event.is_set():
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        consecutive_failures += 1
                        if consecutive_failures >= self.read_fail_threshold:
                            raise RuntimeError(
                                f"Mất tín hiệu RTSP sau {consecutive_failures} khung hình lỗi liên tiếp."
                            )
                        time.sleep(0.05)
                        continue

                    consecutive_failures = 0
                    now = time.time()
                    with self._lock:
                        self._latest_frame = frame
                        self._latest_frame_epoch = now
                        self._stats.frames_read += 1
                        self._stats.last_frame_epoch = now
            except Exception as exc:
                logger.warning(
                    "[%s] RTSP stream interrupted (%s). Reconnecting in %.1fs...",
                    self.camera.camera_id,
                    exc,
                    delay,
                )
                with self._lock:
                    self._stats.connected = False
                    self._stats.reconnect_count += 1
                    self._stats.last_error = str(exc)
            finally:
                cap.release()

            if not self._stop_event.is_set():
                self._stop_event.wait(delay)
                delay = min(self.reconnect_max_delay, delay * 2)

        with self._lock:
            self._stats.connected = False
        logger.info("[%s] RTSP grabber stopped.", self.camera.camera_id)


def capture_single_frame(camera: CameraConfig, timeout: float = 12.0) -> Any:
    """Connect to an Imou RTSP camera, wait for 1 valid frame, and close immediately."""
    grabber = RTSPFrameGrabber(camera)
    grabber.start()
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            frame, _ = grabber.get_latest_frame()
            if frame is not None:
                return frame
            time.sleep(0.15)
        stats = grabber.get_stats()
        raise TimeoutError(
            f"Quá thời gian ({timeout:.0f}s) không đọc được khung hình từ {camera.masked_rtsp_url}. "
            f"Chi tiết: {stats.get('last_error') or 'Kiểm tra lại IP, mật khẩu Safety Code và mạng LAN.'}"
        )
    finally:
        grabber.stop()


def fetch_http_snapshot(
    snapshot_url: str,
    username: str | None = None,
    password: str | None = None,
    timeout: float = 5.0,
) -> Any | None:
    """Optionally fetch a high-resolution snapshot via Imou/Dahua HTTP CGI endpoint."""
    import cv2
    import numpy as np
    import requests
    from requests.auth import HTTPBasicAuth, HTTPDigestAuth

    auth_candidates: list[Any] = []
    if username and password:
        auth_candidates.append(HTTPDigestAuth(username, password))
        auth_candidates.append(HTTPBasicAuth(username, password))
    else:
        auth_candidates.append(None)

    for auth in auth_candidates:
        try:
            resp = requests.get(snapshot_url, auth=auth, timeout=timeout)
            if resp.status_code == 200 and resp.content:
                buf = np.frombuffer(resp.content, dtype=np.uint8)
                image = cv2.imdecode(buf, cv2.IMREAD_COLOR)
                if image is not None:
                    return image
        except requests.RequestException as exc:
            logger.debug("HTTP snapshot fetch failed (%s): %s", snapshot_url, exc)
    return None
