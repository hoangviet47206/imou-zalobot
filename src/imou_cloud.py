"""Zero-dependency client for Imou Open Platform API (open.imoulife.com).

Used to:
- Verify `IMOU_APP_ID` / `IMOU_APP_SECRET` and fetch `accessToken`
- List bound Imou cameras (`deviceBaseList`) to retrieve device serials & names
- Register, inspect, or disable the real-time Webhook callback (`setMessageCallback` / `getMessageCallback`)
  pointing to the 24/7 free Cloudflare Worker.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

IMOU_DATACENTER_URLS = {
    "sg": "https://openapi-sg.easy4ip.com:443",  # Singapore (Vietnam / APAC - default)
    "fk": "https://openapi-fk.easy4ip.com:443",  # Frankfurt (Europe)
    "or": "https://openapi-or.easy4ip.com:443",  # Oregon (North America)
    "global": "https://openapi.easy4ip.com:443",
}


class ImouCloudError(RuntimeError):
    """Raised when the Imou Open Platform API returns an error."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


def build_imou_sign(timestamp: int, nonce: str, app_secret: str) -> str:
    """Compute standard Imou Open Platform MD5 signature."""
    raw = f"time:{timestamp},nonce:{nonce},appSecret:{app_secret}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def resolve_imou_base_url(region_or_url: str = "sg") -> str:
    raw = (region_or_url or "sg").strip()
    if raw.startswith(("http://", "https://")):
        return raw.rstrip("/")
    key = raw.lower()
    if key in IMOU_DATACENTER_URLS:
        return IMOU_DATACENTER_URLS[key]
    raise ValueError(
        f"Khu vực Imou không hợp lệ: {region_or_url!r}. "
        f"Chọn một trong {list(IMOU_DATACENTER_URLS)} hoặc nhập URL đầy đủ."
    )


class ImouOpenClient:
    """Minimal zero-dependency client for Imou Open Platform REST RPC endpoints."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        region_or_url: str = "sg",
        timeout: float = 20.0,
        http_post: Any | None = None,
    ) -> None:
        if not app_id or not app_id.strip():
            raise ValueError("IMOU_APP_ID không được để trống (lấy từ https://open.imoulife.com).")
        if not app_secret or not app_secret.strip():
            raise ValueError("IMOU_APP_SECRET không được để trống (lấy từ https://open.imoulife.com).")

        self.app_id = app_id.strip()
        self.app_secret = app_secret.strip()
        self.base_url = resolve_imou_base_url(region_or_url)
        self.timeout = float(timeout)
        self._http_post = http_post or self._default_post
        self._access_token: str | None = None

    def _default_post(self, url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = Request(
            url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(raw)
        except HTTPError as err:
            raw = err.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {"raw": raw}
            return err.code, parsed
        except (URLError, TimeoutError, OSError) as exc:
            raise ImouCloudError(f"Lỗi kết nối tới Imou Open Platform ({url}): {exc}") from exc

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call an Imou Open Platform endpoint `/openapi/<method>` with signed envelope."""
        ts = int(time.time())
        nonce = uuid.uuid4().hex
        req_id = uuid.uuid4().hex
        sign = build_imou_sign(ts, nonce, self.app_secret)

        envelope = {
            "system": {
                "ver": "1.0",
                "appId": self.app_id,
                "sign": sign,
                "time": ts,
                "nonce": nonce,
            },
            "id": req_id,
            "params": params or {},
        }
        url = f"{self.base_url}/openapi/{method}"
        status, resp = self._http_post(url, envelope)
        if status >= 400:
            raise ImouCloudError(f"Imou API {method} trả về HTTP {status}: {resp}")

        result = resp.get("result")
        if not isinstance(result, dict):
            raise ImouCloudError(f"Phản hồi không hợp lệ từ Imou API {method}: {resp}")

        code = str(result.get("code", ""))
        if code != "0":
            msg = result.get("msg") or "Unknown Imou API error"
            raise ImouCloudError(f"Imou API {method} báo lỗi (code={code}): {msg}", code=code)

        return result.get("data") or {}

    def get_access_token(self, force_refresh: bool = False) -> str:
        """Obtain administrator accessToken from `/openapi/accessToken`."""
        if self._access_token and not force_refresh:
            return self._access_token
        data = self.call("accessToken", {})
        token = str(data.get("accessToken") or "").strip()
        if not token:
            raise ImouCloudError(f"Không nhận được accessToken từ Imou: {data}")
        self._access_token = token
        return token

    def list_devices(self, limit: int = 20) -> list[dict[str, Any]]:
        """List devices bound to the Imou developer account."""
        token = self.get_access_token()
        # Try `listDeviceDetailsByPage` (current official endpoint), fall back to `deviceBaseList`
        try:
            data = self.call(
                "listDeviceDetailsByPage",
                {
                    "token": token,
                    "source": "bindAndShare",
                    "page": 1,
                    "pageSize": limit,
                },
            )
            devices = data.get("deviceList")
            if isinstance(devices, list):
                return devices
        except ImouCloudError:
            pass

        data = self.call(
            "deviceBaseList",
            {
                "token": token,
                "bindId": -1,
                "limit": limit,
                "type": "bindAndShare",
                "needApInfo": "false",
            },
        )
        devices = data.get("deviceList")
        return devices if isinstance(devices, list) else []

    def get_message_callback(self) -> dict[str, Any]:
        """Inspect currently configured Imou Webhook callback settings."""
        token = self.get_access_token()
        return self.call("getMessageCallback", {"token": token})

    def set_message_callback(
        self,
        callback_url: str,
        *,
        status: str = "on",
        callback_flag: str = "capabilityEvent,alarm",
        base_push: str = "1",
    ) -> dict[str, Any]:
        """Enable or disable real-time Imou Cloud Webhook push (`setMessageCallback`)."""
        token = self.get_access_token()
        params: dict[str, Any] = {
            "token": token,
            "status": status,
        }
        if status == "on":
            if not callback_url or not callback_url.startswith("https://"):
                raise ValueError("callback_url phải là đường dẫn HTTPS công khai (VD: https://...workers.dev/imou-webhook).")
            params["callbackUrl"] = callback_url.strip()
            params["callbackFlag"] = callback_flag.strip()
            params["basePush"] = str(base_push)
        return self.call("setMessageCallback", params)
