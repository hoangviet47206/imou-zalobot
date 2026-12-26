"""Client for the official Zalo Bot Platform API (bot-api.zaloplatforms.com).

Compatible with the same Zalo Bot Platform protocol used by `nhok3296/zalo-bot-ha`:
- POST /bot<TOKEN>/getMe
- POST /bot<TOKEN>/getUpdates
- POST /bot<TOKEN>/deleteWebhook
- POST /bot<TOKEN>/sendMessage
- POST /bot<TOKEN>/sendPhoto (supports both multipart/form-data file upload <= 10MB and HTTPS URL <= 2MB)
"""

from __future__ import annotations

import logging
import mimetypes
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import json
import uuid

try:
    import requests
except ImportError:  # pragma: no cover - stdlib fallback when requests is not installed
    requests = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

MAX_MULTIPART_PHOTO_BYTES = 10 * 1024 * 1024  # 10 MB per Zalo Bot Platform docs
MAX_CAPTION_LENGTH = 2000
RETRYABLE_HTTP_STATUS = {408, 429, 500, 502, 503, 504}


class ZaloBotError(RuntimeError):
    """Raised when the Zalo Bot Platform API returns an error or network failure."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        error_code: int | str | None = None,
        description: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.description = description


@dataclass(frozen=True)
class ChatUpdateInfo:
    """Normalized summary extracted from a Zalo `getUpdates` event."""

    chat_id: str
    chat_type: str
    sender_name: str
    text: str
    event_name: str
    raw: dict[str, Any]


def mask_token(token: str) -> str:
    if len(token) <= 8:
        return "***"
    return f"{token[:4]}...{token[-4:]}"


class _SimpleResponse:
    """Minimal response adapter shared by the stdlib urllib fallback."""

    def __init__(self, status_code: int, raw_body: bytes) -> None:
        self.status_code = status_code
        self.text = raw_body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)


def _encode_multipart(
    fields: dict[str, Any],
    file_field: str,
    file_tuple: tuple[str, bytes, str],
) -> tuple[bytes, str]:
    boundary = f"----ImouZaloBotBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for key, val in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
        chunks.append(f"{val}\r\n".encode("utf-8"))

    filename, content, content_type = file_tuple
    safe_name = filename.replace('"', "_")
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'.encode(
            "utf-8"
        )
    )
    chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
    chunks.append(content)
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class _UrllibSession:
    """Zero-dependency HTTP POST session fallback using Python stdlib urllib."""

    def post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
        timeout: float = 30.0,
    ) -> _SimpleResponse:
        headers: dict[str, str] = {}
        body: bytes = b""
        if files:
            file_key, file_tuple = next(iter(files.items()))
            body, content_type = _encode_multipart(data or {}, file_key, file_tuple)
            headers["Content-Type"] = content_type
        elif json is not None:
            body = _json_dumps(json).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = Request(url, data=body, headers=headers, method="POST")
        try:
            with urlopen(req, timeout=timeout) as resp:
                return _SimpleResponse(resp.status, resp.read())
        except HTTPError as err:
            return _SimpleResponse(err.code, err.read())

    def close(self) -> None:
        return None


def _json_dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


class ZaloBotClient:
    """Synchronous HTTP client for Zalo Bot Platform API with retries."""

    def __init__(
        self,
        bot_token: str,
        api_base_url: str = "https://bot-api.zaloplatforms.com",
        timeout: float = 30.0,
        max_retries: int = 3,
        retry_backoff: float = 1.5,
        session: Any | None = None,
    ) -> None:
        if not bot_token or not bot_token.strip():
            raise ValueError("ZALO_BOT_TOKEN không được để trống.")
        self.bot_token = bot_token.strip()
        self.api_base_url = api_base_url.rstrip("/")
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.retry_backoff = float(retry_backoff)
        if session is not None:
            self._session = session
            self._owns_session = False
        elif requests is not None:
            self._session = requests.Session()
            self._owns_session = True
        else:
            self._session = _UrllibSession()
            self._owns_session = True

    def close(self) -> None:
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> "ZaloBotClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _endpoint(self, method: str) -> str:
        return f"{self.api_base_url}/bot{self.bot_token}/{method}"

    def _request(
        self,
        method: str,
        *,
        json_payload: dict[str, Any] | None = None,
        form_data: dict[str, Any] | None = None,
        photo_bytes: tuple[str, bytes, str] | None = None,
        timeout: float | None = None,
        retry_enabled: bool = True,
    ) -> dict[str, Any]:
        url = self._endpoint(method)
        req_timeout = self.timeout if timeout is None else timeout
        attempts = self.max_retries if retry_enabled else 1
        last_error: Exception | None = None

        for attempt in range(1, attempts + 1):
            files = None
            if photo_bytes is not None:
                filename, content, content_type = photo_bytes
                files = {"photo": (filename, content, content_type)}

            network_errors: tuple[type[BaseException], ...] = (URLError, TimeoutError, OSError)
            if requests is not None:
                network_errors = (requests.RequestException, *network_errors)

            try:
                response = self._session.post(
                    url,
                    json=json_payload,
                    data=form_data,
                    files=files,
                    timeout=req_timeout,
                )
            except network_errors as exc:
                last_error = ZaloBotError(
                    f"Lỗi kết nối tới Zalo Bot API ({method}, bot={mask_token(self.bot_token)}): {exc}"
                )
                if attempt < attempts:
                    sleep_sec = self.retry_backoff * attempt
                    logger.warning(
                        "Zalo API %s failed on attempt %d/%d (%s). Retrying in %.1fs...",
                        method,
                        attempt,
                        attempts,
                        exc,
                        sleep_sec,
                    )
                    time.sleep(sleep_sec)
                    continue
                raise last_error from exc

            payload: dict[str, Any] | None = None
            try:
                payload = response.json()
            except ValueError:
                payload = None

            if response.status_code in RETRYABLE_HTTP_STATUS and attempt < attempts:
                sleep_sec = self.retry_backoff * attempt
                logger.warning(
                    "Zalo API %s returned HTTP %d on attempt %d/%d. Retrying in %.1fs...",
                    method,
                    response.status_code,
                    attempt,
                    attempts,
                    sleep_sec,
                )
                time.sleep(sleep_sec)
                continue

            if response.status_code >= 400:
                description = (
                    (payload or {}).get("description")
                    or (payload or {}).get("message")
                    or response.text[:300]
                )
                error_code = (payload or {}).get("error_code", response.status_code)
                raise ZaloBotError(
                    f"Zalo API {method} trả về lỗi HTTP {response.status_code}: {description}",
                    status_code=response.status_code,
                    error_code=error_code,
                    description=description,
                )

            if not isinstance(payload, dict):
                raise ZaloBotError(
                    f"Zalo API {method} trả về định dạng không hợp lệ (không phải JSON object).",
                    status_code=response.status_code,
                )

            if payload.get("ok") is False:
                description = payload.get("description") or payload.get("message") or "Unknown error"
                error_code = payload.get("error_code")
                raise ZaloBotError(
                    f"Zalo API {method} từ chối yêu cầu (code={error_code}): {description}",
                    status_code=response.status_code,
                    error_code=error_code,
                    description=description,
                )

            return payload

        raise last_error or ZaloBotError(f"Zalo API {method} thất bại sau {attempts} lần thử.")

    def get_me(self) -> dict[str, Any]:
        """Verify bot token and return bot account metadata."""
        payload = self._request("getMe")
        return payload.get("result", payload)

    def delete_webhook(self) -> dict[str, Any]:
        """Remove configured webhook so long-polling `getUpdates` can work."""
        return self._request("deleteWebhook")

    def get_updates(self, timeout: int = 30) -> list[dict[str, Any]]:
        """Poll recent updates from Zalo Bot Platform.

        Note: Zalo Bot API returns `result` as a single object (unlike Telegram's list).
        This method normalizes both object and list responses into a list of dicts.
        """
        http_timeout = max(self.timeout, float(timeout) + 10.0)
        payload = self._request(
            "getUpdates",
            json_payload={"timeout": int(timeout)},
            timeout=http_timeout,
            retry_enabled=False,
        )
        result = payload.get("result")
        if not result:
            return []
        if isinstance(result, dict):
            return [result]
        if isinstance(result, list):
            return [item for item in result if isinstance(item, dict)]
        return []

    @staticmethod
    def extract_chat_info(update: dict[str, Any]) -> ChatUpdateInfo | None:
        """Extract `chat_id`, `chat_type`, sender, and text from a Zalo update payload."""
        message = update.get("message")
        if not isinstance(message, dict):
            return None
        chat = message.get("chat")
        if not isinstance(chat, dict) or not chat.get("id"):
            return None

        sender = message.get("from") if isinstance(message.get("from"), dict) else {}
        return ChatUpdateInfo(
            chat_id=str(chat["id"]),
            chat_type=str(chat.get("chat_type") or "UNKNOWN"),
            sender_name=str(sender.get("display_name") or sender.get("id") or "Unknown"),
            text=str(message.get("text") or ""),
            event_name=str(update.get("event_name") or ""),
            raw=update,
        )

    def send_message(self, chat_id: str, text: str) -> dict[str, Any]:
        """Send a plain text message to a Zalo user or group chat."""
        if not chat_id:
            raise ValueError("chat_id không được để trống.")
        if not text:
            raise ValueError("text không được để trống.")
        return self._request(
            "sendMessage",
            json_payload={"chat_id": str(chat_id), "text": text},
        )

    def send_photo(
        self,
        chat_id: str,
        photo: str | Path | bytes,
        caption: str | None = None,
        filename: str = "snapshot.jpg",
    ) -> dict[str, Any]:
        """Send a photo to a Zalo user or group chat.

        Supports:
        - Local file path (`Path` or `str`) -> uploaded via `multipart/form-data` (<= 10MB)
        - Raw image `bytes` -> uploaded via `multipart/form-data` (<= 10MB)
        - Public HTTPS image URL (`str` starting with `http://` or `https://`) -> JSON payload (<= 2MB)
        """
        if not chat_id:
            raise ValueError("chat_id không được để trống.")

        clean_caption = caption[:MAX_CAPTION_LENGTH] if caption else None

        # Case 1: Public URL
        if isinstance(photo, str) and photo.startswith(("http://", "https://")):
            body: dict[str, Any] = {"chat_id": str(chat_id), "photo": photo}
            if clean_caption:
                body["caption"] = clean_caption
            return self._request("sendPhoto", json_payload=body)

        # Case 2: Raw bytes or local file path
        if isinstance(photo, (bytes, bytearray)):
            raw_bytes = bytes(photo)
            upload_name = filename
        else:
            file_path = Path(photo)
            if not file_path.is_file():
                raise FileNotFoundError(f"Không tìm thấy file ảnh để gửi Zalo: {file_path}")
            raw_bytes = file_path.read_bytes()
            upload_name = file_path.name

        if not raw_bytes:
            raise ValueError("Dữ liệu ảnh trống (0 bytes).")
        if len(raw_bytes) > MAX_MULTIPART_PHOTO_BYTES:
            raise ValueError(
                f"Kích thước ảnh ({len(raw_bytes) / (1024 * 1024):.2f}MB) vượt giới hạn 10MB của Zalo Bot API."
            )

        content_type, _ = mimetypes.guess_type(upload_name)
        if content_type not in {"image/jpeg", "image/png", "image/webp"}:
            content_type = "image/jpeg"

        form_data: dict[str, Any] = {"chat_id": str(chat_id)}
        if clean_caption:
            form_data["caption"] = clean_caption

        return self._request(
            "sendPhoto",
            form_data=form_data,
            photo_bytes=(upload_name, raw_bytes, content_type),
        )
