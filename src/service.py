"""Main monitoring orchestrator connecting Imou RTSP cameras, YOLOv8, and Zalo Bot."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any

from src.alert_manager import (
    AlertDispatcher,
    AlertPolicy,
    AlertTask,
    SnapshotStore,
    get_zoneinfo,
)
from src.camera_stream import RTSPFrameGrabber, fetch_http_snapshot
from src.config import AppConfig, CameraConfig
from src.detector import Detection, PersonDetector
from src.health_server import HealthServer
from src.zalo_client import ZaloBotClient

logger = logging.getLogger(__name__)


class ImouZaloMonitorService:
    """End-to-end 24/7 Imou Life person detection & Zalo group alert service."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.tz = get_zoneinfo(config.alert.timezone)
        self.zalo_client = ZaloBotClient(
            bot_token=config.zalo.bot_token,
            api_base_url=config.zalo.api_base_url,
            timeout=config.zalo.request_timeout,
            max_retries=config.zalo.max_retries,
        )
        self.detector = PersonDetector(config.detector)
        self.policy = AlertPolicy(
            confirm_frames=config.detector.confirm_frames,
            active_minute_range=config.alert.active_minute_range,
            alert_on_new_entry_only=config.alert.alert_on_new_entry_only,
            exit_clear_seconds=config.alert.exit_clear_seconds,
            alert_on_count_increase=config.alert.alert_on_count_increase,
        )
        self.snapshot_store = SnapshotStore(
            snapshot_dir=config.alert.snapshot_dir,
            max_keep=config.alert.snapshot_max_keep,
        )
        self.dispatcher = AlertDispatcher(
            zalo_client=self.zalo_client,
            alert_config=config.alert,
        )

        self._grabbers: dict[str, RTSPFrameGrabber] = {
            cam.camera_id: RTSPFrameGrabber(cam) for cam in config.cameras
        }
        self._camera_map: dict[str, CameraConfig] = {cam.camera_id: cam for cam in config.cameras}
        self._stop_event = threading.Event()
        self._worker_threads: list[threading.Thread] = []
        self._health_server: HealthServer | None = None
        self._started_at: float | None = None

    def start(self) -> None:
        """Start model warmup, camera grabbers, alert dispatcher, and detection loops."""
        self._started_at = time.time()
        self._stop_event.clear()

        logger.info("Verifying Zalo Bot token...")
        bot_info = self.zalo_client.get_me()
        bot_name = bot_info.get("display_name") or bot_info.get("account_name") or "Zalo Bot"
        logger.info("Connected to Zalo Bot: %s (target chats: %d)", bot_name, len(self.config.zalo.chat_ids))

        # Load YOLOv8 model once upfront before spawning camera worker threads.
        self.detector.load_model()
        self.dispatcher.start()

        for cam in self.config.cameras:
            grabber = self._grabbers[cam.camera_id]
            grabber.start()
            worker = threading.Thread(
                target=self._camera_detection_loop,
                args=(cam, grabber),
                name=f"detect-{cam.camera_id}",
                daemon=True,
            )
            worker.start()
            self._worker_threads.append(worker)

        if self.config.health.enabled:
            self._health_server = HealthServer(
                host=self.config.health.host,
                port=self.config.health.port,
                status_provider=self.get_status,
                snapshot_trigger=self.trigger_manual_snapshot,
            )
            self._health_server.start()

        logger.info(
            "Imou-Zalo monitor is running (%d camera(s), detect_fps=%.1f, confirm_frames=%d, "
            "new_entry_only=%s, exit_clear=%.0fs).",
            len(self.config.cameras),
            self.config.detector.detect_fps,
            self.config.detector.confirm_frames,
            self.config.alert.alert_on_new_entry_only,
            self.config.alert.exit_clear_seconds,
        )

    def wait_forever(self) -> None:
        while not self._stop_event.is_set():
            self._stop_event.wait(0.5)

    def stop(self) -> None:
        logger.info("Stopping Imou-Zalo monitor service...")
        self._stop_event.set()
        if self._health_server is not None:
            self._health_server.stop()
        for worker in self._worker_threads:
            worker.join(timeout=5.0)
        self._worker_threads.clear()
        for grabber in self._grabbers.values():
            grabber.stop()
        self.dispatcher.stop()
        self.zalo_client.close()
        logger.info("Service stopped cleanly.")

    def _build_caption(
        self,
        camera: CameraConfig,
        detections: list[Detection],
        now_dt: datetime,
    ) -> str:
        max_conf = max((d.confidence for d in detections), default=0.0)
        timestamp_str = now_dt.strftime("%H:%M:%S %d/%m/%Y")
        try:
            return self.config.alert.caption_template.format(
                camera_name=camera.name,
                camera_id=camera.camera_id,
                person_count=len(detections),
                timestamp=timestamp_str,
                max_confidence=max_conf,
            )
        except Exception:
            return (
                f"🚨 Phát hiện {len(detections)} người tại {camera.name}\n"
                f"🕒 Thời gian: {timestamp_str}\n"
                f"🎯 Độ tin cậy: {max_conf:.0%}"
            )

    def _prepare_and_dispatch_alert(
        self,
        camera: CameraConfig,
        frame: Any,
        detections: list[Detection],
        now_dt: datetime,
        caption_override: str | None = None,
    ) -> None:
        snapshot_frame = frame
        # Optional HD snapshot via Imou HTTP CGI if configured
        if camera.snapshot_url:
            hd_frame = fetch_http_snapshot(
                camera.snapshot_url,
                username=camera.snapshot_user,
                password=camera.snapshot_password,
            )
            if hd_frame is not None:
                snapshot_frame = hd_frame
                # Re-detect on HD snapshot only if we want matching boxes; otherwise annotate without boxes
                detections = self.detector.detect(snapshot_frame, roi_box=camera.roi_box) or detections

        timestamp_overlay = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        jpeg_bytes = self.detector.annotate_and_encode(
            snapshot_frame,
            detections,
            camera_name=camera.name,
            timestamp_text=timestamp_overlay,
            roi_box=camera.roi_box,
        )
        saved_path = self.snapshot_store.save(camera.camera_id, jpeg_bytes, now_dt)
        caption = caption_override or self._build_caption(camera, detections, now_dt)
        target_chats = camera.chat_ids or self.config.zalo.chat_ids

        self.dispatcher.enqueue(
            AlertTask(
                camera_id=camera.camera_id,
                camera_name=camera.name,
                chat_ids=target_chats,
                caption=caption,
                jpeg_bytes=jpeg_bytes,
                filename=saved_path.name,
                snapshot_path=saved_path,
            )
        )

    def _camera_detection_loop(self, camera: CameraConfig, grabber: RTSPFrameGrabber) -> None:
        interval = 1.0 / self.config.detector.detect_fps
        last_seen_epoch: float | None = None

        while not self._stop_event.is_set():
            loop_start = time.monotonic()
            frame, frame_epoch = grabber.get_latest_frame()

            if frame is not None and frame_epoch != last_seen_epoch:
                last_seen_epoch = frame_epoch
                try:
                    detections = self.detector.detect(frame, roi_box=camera.roi_box)
                    now_dt = datetime.now(self.tz)
                    should_alert = self.policy.evaluate(
                        camera_id=camera.camera_id,
                        detections=detections,
                        cooldown_seconds=camera.cooldown_seconds,
                        now_dt=now_dt,
                    )
                    if should_alert:
                        logger.info(
                            "[%s] Person confirmed (%d detected, max_conf=%.2f). Dispatching Zalo alert...",
                            camera.camera_id,
                            len(detections),
                            detections[0].confidence,
                        )
                        self._prepare_and_dispatch_alert(camera, frame, detections, now_dt)
                except Exception as exc:
                    logger.exception("[%s] Error during detection cycle: %s", camera.camera_id, exc)

            elapsed = time.monotonic() - loop_start
            sleep_for = max(0.05, interval - elapsed)
            self._stop_event.wait(sleep_for)

    def trigger_manual_snapshot(self, camera_id: str | None = None) -> dict[str, Any]:
        """Grab current frame on demand and push to Zalo (via POST /api/snapshot)."""
        targets = (
            [self._camera_map[camera_id]]
            if camera_id and camera_id in self._camera_map
            else list(self._camera_map.values())
        )
        if camera_id and camera_id not in self._camera_map:
            raise ValueError(f"Không tìm thấy camera_id={camera_id!r}")

        dispatched: list[str] = []
        now_dt = datetime.now(self.tz)
        for cam in targets:
            frame, _ = self._grabbers[cam.camera_id].get_latest_frame()
            if frame is None:
                continue
            detections = self.detector.detect(frame, roi_box=cam.roi_box)
            caption = (
                f"📸 Ảnh chụp trực tiếp từ {cam.name}\n"
                f"🕒 Thời gian: {now_dt.strftime('%H:%M:%S %d/%m/%Y')}\n"
                f"👥 Số người trong khung hình: {len(detections)}"
            )
            self._prepare_and_dispatch_alert(cam, frame, detections, now_dt, caption_override=caption)
            dispatched.append(cam.camera_id)

        return {"ok": True, "dispatched_cameras": dispatched}

    def get_status(self) -> dict[str, Any]:
        uptime = int(time.time() - self._started_at) if self._started_at else 0
        cameras_status = []
        for cam_id, grabber in self._grabbers.items():
            stats = grabber.get_stats()
            stats.update(self.policy.get_camera_presence(cam_id))
            cameras_status.append(stats)

        return {
            "status": "running" if not self._stop_event.is_set() else "stopping",
            "uptime_seconds": uptime,
            "cameras": cameras_status,
            "dispatcher": self.dispatcher.get_stats(),
        }
