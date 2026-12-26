"""Configuration loader for Imou Life RTSP -> YOLOv8 -> Zalo Bot service."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - lightweight .env parser when python-dotenv is absent
    def load_dotenv(dotenv_path: str | Path | None = None, override: bool = False, **_kwargs: Any) -> bool:
        if not dotenv_path:
            return False
        path = Path(dotenv_path)
        if not path.is_file():
            return False
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and (override or key not in os.environ):
                os.environ[key] = val
        return True

try:
    import yaml
except ImportError:  # pragma: no cover - only required when cameras.yaml is used
    yaml = None


def build_imou_rtsp_url(
    ip: str,
    password: str,
    user: str = "admin",
    port: int = 554,
    channel: int = 1,
    subtype: int = 1,
) -> str:
    """Build standard Imou/Dahua RTSP stream URL with proper credential escaping."""
    encoded_user = quote(user, safe="")
    encoded_password = quote(password, safe="")
    return (
        f"rtsp://{encoded_user}:{encoded_password}@{ip}:{port}"
        f"/cam/realmonitor?channel={channel}&subtype={subtype}"
    )


def mask_rtsp_url(url: str) -> str:
    """Hide password in RTSP/HTTP URLs before logging."""
    if "://" not in url or "@" not in url:
        return url
    scheme, rest = url.split("://", 1)
    credentials, host_part = rest.rsplit("@", 1)
    if ":" in credentials:
        username, _ = credentials.split(":", 1)
        return f"{scheme}://{username}:***@{host_part}"
    return f"{scheme}://***@{host_part}"


def parse_bool(value: str | bool | None, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def parse_roi_box(value: str | list[float] | tuple[float, ...] | None) -> tuple[float, float, float, float] | None:
    """Parse normalized ROI box [x1, y1, x2, y2] where each coordinate is in [0.0, 1.0]."""
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        parts = [float(p.strip()) for p in stripped.split(",")]
    else:
        parts = [float(p) for p in value]

    if len(parts) != 4:
        raise ValueError(f"ROI_BOX must have exactly 4 values (x1,y1,x2,y2), got: {value!r}")

    x1, y1, x2, y2 = parts
    if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
        raise ValueError(
            f"ROI_BOX coordinates must satisfy 0<=x1<x2<=1 and 0<=y1<y2<=1, got: {parts}"
        )
    return (x1, y1, x2, y2)


def parse_active_hours(value: str) -> tuple[int, int]:
    """Parse 'HH:MM-HH:MM' into (start_minute_of_day, end_minute_of_day)."""
    raw = (value or "00:00-23:59").strip()
    if "-" not in raw:
        raise ValueError(f"ACTIVE_HOURS must follow 'HH:MM-HH:MM', got: {raw!r}")
    start_str, end_str = [part.strip() for part in raw.split("-", 1)]

    def _to_minutes(hhmm: str) -> int:
        if ":" not in hhmm:
            raise ValueError(f"Invalid time format: {hhmm!r}")
        h_str, m_str = hhmm.split(":", 1)
        hour, minute = int(h_str), int(m_str)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"Time out of range: {hhmm!r}")
        return hour * 60 + minute

    return _to_minutes(start_str), _to_minutes(end_str)


@dataclass(frozen=True)
class CameraConfig:
    """Configuration for a single Imou camera stream."""

    camera_id: str
    name: str
    rtsp_url: str
    snapshot_url: str | None = None
    snapshot_user: str | None = None
    snapshot_password: str | None = None
    cooldown_seconds: int = 60
    roi_box: tuple[float, float, float, float] | None = None
    chat_ids: list[str] | None = None
    enabled: bool = True

    @property
    def masked_rtsp_url(self) -> str:
        return mask_rtsp_url(self.rtsp_url)


@dataclass(frozen=True)
class ZaloConfig:
    """Configuration for Zalo Bot Platform API."""

    bot_token: str
    chat_ids: list[str]
    api_base_url: str = "https://bot-api.zaloplatforms.com"
    request_timeout: float = 30.0
    max_retries: int = 3


@dataclass(frozen=True)
class DetectorConfig:
    """Configuration for YOLOv8 person detection & snapshot rendering."""

    model_path: str = "yolov8n.pt"
    confidence: float = 0.5
    img_size: int = 640
    detect_fps: float = 2.0
    confirm_frames: int = 2
    min_box_area_ratio: float = 0.005
    draw_bounding_box: bool = True
    snapshot_max_width: int = 1280
    snapshot_jpeg_quality: int = 85


@dataclass(frozen=True)
class AlertConfig:
    """Configuration for alert scheduling, storage, and formatting."""

    cooldown_seconds: int = 60
    alert_on_new_entry_only: bool = True
    exit_clear_seconds: float = 20.0
    alert_on_count_increase: bool = True
    active_hours: str = "00:00-23:59"
    timezone: str = "Asia/Ho_Chi_Minh"
    snapshot_dir: Path = Path("data/snapshots")
    snapshot_max_keep: int = 200
    send_text_fallback: bool = True
    caption_template: str = (
        "🚨 Phát hiện {person_count} người tại {camera_name}\n"
        "🕒 Thời gian: {timestamp}\n"
        "🎯 Độ tin cậy: {max_confidence:.0%}"
    )

    @property
    def active_minute_range(self) -> tuple[int, int]:
        return parse_active_hours(self.active_hours)


@dataclass(frozen=True)
class HealthServerConfig:
    """Configuration for built-in HTTP healthcheck & status endpoint."""

    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 8080


@dataclass(frozen=True)
class AppConfig:
    """Top-level application configuration."""

    zalo: ZaloConfig
    detector: DetectorConfig
    alert: AlertConfig
    health: HealthServerConfig
    cameras: list[CameraConfig] = field(default_factory=list)
    log_level: str = "INFO"


def _parse_chat_ids(raw: str | list[str] | None) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    return [item.strip() for item in raw.split(",") if item.strip()]


def _load_cameras_from_yaml(
    yaml_path: Path,
    default_cooldown: int,
    default_roi: tuple[float, float, float, float] | None,
) -> list[CameraConfig]:
    if yaml is None:
        raise RuntimeError(
            "PyYAML is required to load cameras.yaml. Install with `pip install PyYAML`."
        )

    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    raw_cameras = data.get("cameras", [])
    if not isinstance(raw_cameras, list):
        raise ValueError(f"'cameras' in {yaml_path} must be a list")

    cameras: list[CameraConfig] = []
    for idx, item in enumerate(raw_cameras, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Camera entry #{idx} in {yaml_path} must be a mapping")
        if not parse_bool(item.get("enabled", True), default=True):
            continue

        camera_id = str(item.get("id") or f"cam_{idx}")
        name = str(item.get("name") or f"Camera {idx}")
        rtsp_url = str(item.get("rtsp_url") or "").strip()
        user = str(item.get("user") or "admin")
        password = str(item.get("password") or "")
        if not rtsp_url:
            ip = str(item.get("ip") or "").strip()
            if not ip:
                raise ValueError(f"Camera {camera_id!r} requires either 'rtsp_url' or 'ip'")
            rtsp_url = build_imou_rtsp_url(
                ip=ip,
                password=password,
                user=user,
                port=int(item.get("port", 554)),
                channel=int(item.get("channel", 1)),
                subtype=int(item.get("subtype", 1)),
            )

        roi = parse_roi_box(item.get("roi_box")) if "roi_box" in item else default_roi
        chat_ids = _parse_chat_ids(item.get("chat_ids")) or None

        cameras.append(
            CameraConfig(
                camera_id=camera_id,
                name=name,
                rtsp_url=rtsp_url,
                snapshot_url=str(item.get("snapshot_url") or "").strip() or None,
                snapshot_user=user if password else None,
                snapshot_password=password or None,
                cooldown_seconds=int(item.get("cooldown_seconds", default_cooldown)),
                roi_box=roi,
                chat_ids=chat_ids,
                enabled=True,
            )
        )
    return cameras


def load_config(
    env_file: str | Path | None = ".env",
    require_cameras: bool = True,
    require_chat_ids: bool = True,
) -> AppConfig:
    """Load application configuration from environment variables and optional cameras.yaml."""
    if env_file is not None and Path(env_file).exists():
        load_dotenv(dotenv_path=env_file, override=False)

    bot_token = os.getenv("ZALO_BOT_TOKEN", "").strip()
    chat_ids = _parse_chat_ids(os.getenv("ZALO_CHAT_IDS", ""))

    if require_chat_ids and not chat_ids:
        raise ValueError(
            "Thiếu ZALO_CHAT_IDS. Hãy chạy `python -m src.cli get-chat-id` để lấy ID nhóm Zalo."
        )

    zalo = ZaloConfig(
        bot_token=bot_token,
        chat_ids=chat_ids,
        api_base_url=os.getenv("ZALO_API_BASE_URL", "https://bot-api.zaloplatforms.com").rstrip("/"),
        request_timeout=float(os.getenv("ZALO_REQUEST_TIMEOUT", "30")),
        max_retries=int(os.getenv("ZALO_MAX_RETRIES", "3")),
    )

    detector = DetectorConfig(
        model_path=os.getenv("YOLO_MODEL", "yolov8n.pt").strip(),
        confidence=float(os.getenv("YOLO_CONFIDENCE", "0.50")),
        img_size=int(os.getenv("YOLO_IMG_SIZE", "640")),
        detect_fps=max(0.1, float(os.getenv("DETECT_FPS", "2.0"))),
        confirm_frames=max(1, int(os.getenv("CONFIRM_FRAMES", "2"))),
        min_box_area_ratio=max(0.0, float(os.getenv("MIN_BOX_AREA_RATIO", "0.005"))),
        draw_bounding_box=parse_bool(os.getenv("DRAW_BOUNDING_BOX"), default=True),
        snapshot_max_width=max(320, int(os.getenv("SNAPSHOT_MAX_WIDTH", "1280"))),
        snapshot_jpeg_quality=min(100, max(30, int(os.getenv("SNAPSHOT_JPEG_QUALITY", "85")))),
    )

    raw_template = os.getenv(
        "ALERT_CAPTION_TEMPLATE",
        "🚨 Phát hiện {person_count} người tại {camera_name}\\n"
        "🕒 Thời gian: {timestamp}\\n"
        "🎯 Độ tin cậy: {max_confidence:.0%}",
    )
    caption_template = raw_template.replace("\\n", "\n")

    default_cooldown = max(0, int(os.getenv("ALERT_COOLDOWN_SECONDS", "60")))
    active_hours = os.getenv("ACTIVE_HOURS", "00:00-23:59").strip()
    parse_active_hours(active_hours)  # Validate early

    alert = AlertConfig(
        cooldown_seconds=default_cooldown,
        alert_on_new_entry_only=parse_bool(os.getenv("ALERT_ON_NEW_ENTRY_ONLY"), default=True),
        exit_clear_seconds=max(1.0, float(os.getenv("EXIT_CLEAR_SECONDS", "20"))),
        alert_on_count_increase=parse_bool(os.getenv("ALERT_ON_COUNT_INCREASE"), default=True),
        active_hours=active_hours,
        timezone=os.getenv("TIMEZONE", "Asia/Ho_Chi_Minh").strip(),
        snapshot_dir=Path(os.getenv("SNAPSHOT_DIR", "data/snapshots")),
        snapshot_max_keep=max(1, int(os.getenv("SNAPSHOT_MAX_KEEP", "200"))),
        send_text_fallback=parse_bool(os.getenv("SEND_TEXT_FALLBACK"), default=True),
        caption_template=caption_template,
    )

    health = HealthServerConfig(
        enabled=parse_bool(os.getenv("HEALTH_SERVER_ENABLED"), default=True),
        host=os.getenv("HEALTH_SERVER_HOST", "0.0.0.0").strip(),
        port=int(os.getenv("HEALTH_SERVER_PORT", "8080")),
    )

    default_roi = parse_roi_box(os.getenv("ROI_BOX", ""))
    cameras_file = os.getenv("CAMERAS_CONFIG_FILE", "cameras.yaml").strip()
    cameras: list[CameraConfig] = []

    if cameras_file and Path(cameras_file).exists():
        cameras = _load_cameras_from_yaml(Path(cameras_file), default_cooldown, default_roi)
    else:
        rtsp_url = os.getenv("IMOU_RTSP_URL", "").strip()
        cam_ip = os.getenv("IMOU_CAMERA_IP", "").strip()
        cam_user = os.getenv("IMOU_CAMERA_USER", "admin").strip()
        cam_pass = os.getenv("IMOU_CAMERA_PASSWORD", "").strip()
        if not rtsp_url and cam_ip:
            rtsp_url = build_imou_rtsp_url(
                ip=cam_ip,
                password=cam_pass,
                user=cam_user,
                port=int(os.getenv("IMOU_CAMERA_PORT", "554")),
                channel=int(os.getenv("IMOU_CAMERA_CHANNEL", "1")),
                subtype=int(os.getenv("IMOU_CAMERA_SUBTYPE", "1")),
            )
        if rtsp_url:
            cameras.append(
                CameraConfig(
                    camera_id="cam_1",
                    name=os.getenv("IMOU_CAMERA_NAME", "Camera Imou").strip(),
                    rtsp_url=rtsp_url,
                    snapshot_url=os.getenv("IMOU_SNAPSHOT_URL", "").strip() or None,
                    snapshot_user=cam_user if cam_pass else None,
                    snapshot_password=cam_pass or None,
                    cooldown_seconds=default_cooldown,
                    roi_box=default_roi,
                    chat_ids=None,
                    enabled=True,
                )
            )

    if require_cameras and not cameras:
        raise ValueError(
            "Chưa cấu hình camera nào. Hãy điền IMOU_CAMERA_IP/IMOU_RTSP_URL trong .env "
            "hoặc tạo file cameras.yaml."
        )

    return AppConfig(
        zalo=zalo,
        detector=detector,
        alert=alert,
        health=health,
        cameras=cameras,
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
    )
