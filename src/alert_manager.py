"""Alert anti-spam policy, snapshot storage pruning, and async Zalo delivery queue."""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.config import AlertConfig
from src.detector import Detection
from src.zalo_client import ZaloBotClient, ZaloBotError

logger = logging.getLogger(__name__)


def get_zoneinfo(tz_name: str) -> ZoneInfo | timezone:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        logger.warning("Timezone %r not found; falling back to UTC.", tz_name)
        return timezone.utc


def is_within_active_hours(active_range: tuple[int, int], now: datetime) -> bool:
    """Return True if `now` falls inside the configured `(start_min, end_min)` window.

    Supports both normal daytime windows (e.g., 08:00-18:00) and overnight windows
    (e.g., 22:00-06:00).
    """
    start_min, end_min = active_range
    current_min = now.hour * 60 + now.minute
    if start_min <= end_min:
        return start_min <= current_min <= end_min
    return current_min >= start_min or current_min <= end_min


@dataclass
class CameraAlertState:
    consecutive_hits: int = 0
    increase_hits: int = 0
    occupied: bool = False
    alerted_person_count: int = 0
    last_seen_monotonic: float | None = None
    last_alert_monotonic: float | None = None
    total_alerts: int = 0


class AlertPolicy:
    """Stateful anti-spam gatekeeper enforcing confirm frames, presence tracking, active hours, and cooldown.

    When `alert_on_new_entry_only=True` (default):
    - Fires ONCE when a person newly enters an empty scene (after `confirm_frames` consecutive hits).
    - Suppresses repeated alerts while that person remains in the scene (even for hours or across
      brief < `exit_clear_seconds` detection flickers).
    - Optionally fires ONCE more if additional people enter (`len(detections) > alerted_person_count`
      confirmed over `confirm_frames` frames).
    - Re-arms only after the scene has had 0 detected people continuously for `exit_clear_seconds`.
    """

    def __init__(
        self,
        confirm_frames: int = 2,
        active_minute_range: tuple[int, int] = (0, 23 * 60 + 59),
        *,
        alert_on_new_entry_only: bool = True,
        exit_clear_seconds: float = 20.0,
        alert_on_count_increase: bool = True,
    ) -> None:
        self.confirm_frames = max(1, int(confirm_frames))
        self.active_minute_range = active_minute_range
        self.alert_on_new_entry_only = bool(alert_on_new_entry_only)
        self.exit_clear_seconds = max(1.0, float(exit_clear_seconds))
        self.alert_on_count_increase = bool(alert_on_count_increase)
        self._states: dict[str, CameraAlertState] = {}
        self._lock = threading.Lock()

    def evaluate(
        self,
        camera_id: str,
        detections: list[Detection],
        cooldown_seconds: int,
        *,
        now_dt: datetime,
        now_monotonic: float | None = None,
    ) -> bool:
        """Return True iff an alert should fire for `camera_id` on this frame."""
        mono = time.monotonic() if now_monotonic is None else now_monotonic
        person_count = len(detections)

        with self._lock:
            state = self._states.setdefault(camera_id, CameraAlertState())

            if person_count == 0:
                state.consecutive_hits = 0
                state.increase_hits = 0
                if (
                    state.occupied
                    and state.last_seen_monotonic is not None
                    and (mono - state.last_seen_monotonic) >= self.exit_clear_seconds
                ):
                    logger.info(
                        "[%s] Scene clear for %.0fs -> re-armed for next person entry.",
                        camera_id,
                        self.exit_clear_seconds,
                    )
                    state.occupied = False
                    state.alerted_person_count = 0
                return False

            # At least 1 person is currently visible
            state.last_seen_monotonic = mono

            if not self.alert_on_new_entry_only:
                # Classic periodic cooldown mode
                state.consecutive_hits += 1
                if state.consecutive_hits < self.confirm_frames:
                    return False
                if not is_within_active_hours(self.active_minute_range, now_dt):
                    state.consecutive_hits = 0
                    return False
                if (
                    state.last_alert_monotonic is not None
                    and (mono - state.last_alert_monotonic) < cooldown_seconds
                ):
                    return False
                state.last_alert_monotonic = mono
                state.consecutive_hits = 0
                state.occupied = True
                state.alerted_person_count = person_count
                state.total_alerts += 1
                return True

            # Presence-based Entry/Exit mode
            if not state.occupied:
                state.consecutive_hits += 1
                if state.consecutive_hits < self.confirm_frames:
                    return False

                if not is_within_active_hours(self.active_minute_range, now_dt):
                    state.consecutive_hits = 0
                    return False

                if (
                    state.last_alert_monotonic is not None
                    and (mono - state.last_alert_monotonic) < cooldown_seconds
                ):
                    # Still mark occupied so we don't fire later while the same person lingers
                    state.occupied = True
                    state.alerted_person_count = person_count
                    state.consecutive_hits = 0
                    return False

                state.occupied = True
                state.alerted_person_count = person_count
                state.consecutive_hits = 0
                state.increase_hits = 0
                state.last_alert_monotonic = mono
                state.total_alerts += 1
                return True

            # Already occupied: suppress alerts while same person(s) stay in frame,
            # unless person count genuinely increases above the session high-water mark.
            if self.alert_on_count_increase and person_count > state.alerted_person_count:
                state.increase_hits += 1
                if state.increase_hits < self.confirm_frames:
                    return False

                if not is_within_active_hours(self.active_minute_range, now_dt):
                    state.increase_hits = 0
                    return False

                min_increase_gap = min(cooldown_seconds, 15) if cooldown_seconds > 0 else 0
                if (
                    state.last_alert_monotonic is not None
                    and (mono - state.last_alert_monotonic) < min_increase_gap
                ):
                    return False

                state.alerted_person_count = person_count
                state.increase_hits = 0
                state.last_alert_monotonic = mono
                state.total_alerts += 1
                return True

            state.increase_hits = 0
            return False

    def get_total_alerts(self, camera_id: str) -> int:
        with self._lock:
            state = self._states.get(camera_id)
            return state.total_alerts if state else 0

    def get_camera_presence(self, camera_id: str) -> dict[str, Any]:
        with self._lock:
            state = self._states.get(camera_id)
            if state is None:
                return {"occupied": False, "alerted_person_count": 0, "alerts_triggered": 0}
            return {
                "occupied": state.occupied,
                "alerted_person_count": state.alerted_person_count,
                "alerts_triggered": state.total_alerts,
            }


class SnapshotStore:
    """Saves JPEG snapshots to disk and prunes oldest files beyond `max_keep`."""

    def __init__(self, snapshot_dir: Path, max_keep: int = 200) -> None:
        self.snapshot_dir = Path(snapshot_dir)
        self.max_keep = max(1, int(max_keep))
        self._lock = threading.Lock()

    def save(self, camera_id: str, jpeg_bytes: bytes, now_dt: datetime) -> Path:
        with self._lock:
            self.snapshot_dir.mkdir(parents=True, exist_ok=True)
            safe_id = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in camera_id)
            stamp = now_dt.strftime("%Y%m%d_%H%M%S_%f")[:19]
            file_path = self.snapshot_dir / f"{safe_id}_{stamp}.jpg"
            file_path.write_bytes(jpeg_bytes)
            self._prune_locked()
            return file_path

    def _prune_locked(self) -> None:
        files = sorted(
            self.snapshot_dir.glob("*.jpg"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in files[self.max_keep :]:
            try:
                stale.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("Failed to prune old snapshot %s: %s", stale, exc)


@dataclass(frozen=True)
class AlertTask:
    """Unit of work dispatched to Zalo Bot API in the background."""

    camera_id: str
    camera_name: str
    chat_ids: list[str]
    caption: str
    jpeg_bytes: bytes
    filename: str
    snapshot_path: Path | None = None


class AlertDispatcher:
    """Non-blocking background worker delivering photo alerts to Zalo chats."""

    def __init__(
        self,
        zalo_client: ZaloBotClient,
        alert_config: AlertConfig,
        max_queue_size: int = 32,
    ) -> None:
        self.zalo_client = zalo_client
        self.alert_config = alert_config
        self._queue: queue.Queue[AlertTask | None] = queue.Queue(maxsize=max_queue_size)
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

        self._stats_lock = threading.Lock()
        self._enqueued = 0
        self._sent = 0
        self._failed = 0
        self._dropped = 0
        self._last_sent_iso: str | None = None
        self._last_error: str | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._worker,
            name="zalo-alert-dispatcher",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def enqueue(self, task: AlertTask) -> bool:
        try:
            self._queue.put_nowait(task)
            with self._stats_lock:
                self._enqueued += 1
            return True
        except queue.Full:
            logger.error(
                "[%s] Alert queue is full; dropping alert to avoid blocking camera loop.",
                task.camera_id,
            )
            with self._stats_lock:
                self._dropped += 1
            return False

    def deliver_sync(self, task: AlertTask) -> None:
        """Deliver one AlertTask synchronously to all configured chat_ids."""
        for chat_id in task.chat_ids:
            try:
                self.zalo_client.send_photo(
                    chat_id=chat_id,
                    photo=task.jpeg_bytes,
                    caption=task.caption,
                    filename=task.filename,
                )
                logger.info(
                    "[%s] Sent person alert photo (%d KB) to Zalo chat_id=%s",
                    task.camera_id,
                    len(task.jpeg_bytes) // 1024,
                    chat_id,
                )
                with self._stats_lock:
                    self._sent += 1
                    self._last_sent_iso = datetime.now(get_zoneinfo(self.alert_config.timezone)).isoformat()
                    self._last_error = None
            except (ZaloBotError, Exception) as exc:
                logger.error(
                    "[%s] Failed to send photo to chat_id=%s: %s",
                    task.camera_id,
                    chat_id,
                    exc,
                )
                fallback_sent = False
                if self.alert_config.send_text_fallback:
                    try:
                        self.zalo_client.send_message(
                            chat_id=chat_id,
                            text=f"{task.caption}\n⚠️ (Không gửi được ảnh đính kèm, vui lòng kiểm tra camera)",
                        )
                        fallback_sent = True
                        logger.warning(
                            "[%s] Sent text-only fallback alert to chat_id=%s",
                            task.camera_id,
                            chat_id,
                        )
                    except Exception as fallback_exc:
                        logger.error(
                            "[%s] Text fallback also failed for chat_id=%s: %s",
                            task.camera_id,
                            chat_id,
                            fallback_exc,
                        )
                with self._stats_lock:
                    if fallback_sent:
                        self._sent += 1
                    else:
                        self._failed += 1
                    self._last_error = str(exc)

    def _worker(self) -> None:
        logger.info("Zalo AlertDispatcher worker started.")
        while not self._stop_event.is_set() or not self._queue.empty():
            try:
                task = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task is None:
                self._queue.task_done()
                break
            try:
                self.deliver_sync(task)
            finally:
                self._queue.task_done()
        logger.info("Zalo AlertDispatcher worker stopped.")

    def get_stats(self) -> dict[str, Any]:
        with self._stats_lock:
            return {
                "queue_size": self._queue.qsize(),
                "alerts_enqueued": self._enqueued,
                "alerts_sent": self._sent,
                "alerts_failed": self._failed,
                "alerts_dropped": self._dropped,
                "last_sent_iso": self._last_sent_iso,
                "last_error": self._last_error,
            }
