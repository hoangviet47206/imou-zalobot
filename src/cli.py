"""Command-line interface for Imou Life -> YOLOv8 -> Zalo Bot."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

from src.alert_manager import get_zoneinfo
from src.camera_stream import capture_single_frame
from src.config import load_config, load_dotenv
from src.detector import PersonDetector
from src.imou_cloud import ImouCloudError, ImouOpenClient
from src.service import ImouZaloMonitorService
from src.zalo_client import ZaloBotClient, ZaloBotError


def _setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _cmd_check_bot(args: argparse.Namespace) -> int:
    cfg = load_config(env_file=args.env, require_cameras=False, require_chat_ids=False)
    with ZaloBotClient(
        bot_token=cfg.zalo.bot_token,
        api_base_url=cfg.zalo.api_base_url,
        timeout=cfg.zalo.request_timeout,
        max_retries=cfg.zalo.max_retries,
    ) as client:
        info = client.get_me()
    print("✅ Kết nối Zalo Bot thành công!")
    print(f"   - Bot ID      : {info.get('id', 'N/A')}")
    print(f"   - Tên hiển thị: {info.get('display_name') or info.get('account_name') or 'N/A'}")
    print(f"   - Loại tài khoản: {info.get('account_type', 'N/A')}")
    return 0


def _cmd_get_chat_id(args: argparse.Namespace) -> int:
    cfg = load_config(env_file=args.env, require_cameras=False, require_chat_ids=False)
    with ZaloBotClient(
        bot_token=cfg.zalo.bot_token,
        api_base_url=cfg.zalo.api_base_url,
        timeout=cfg.zalo.request_timeout,
        max_retries=1,
    ) as client:
        bot_info = client.get_me()
        bot_name = bot_info.get("display_name") or bot_info.get("account_name") or "Zalo Bot"

        if args.delete_webhook:
            print("🧹 Đang xóa Webhook cũ (nếu có) để bật chế độ getUpdates...")
            client.delete_webhook()

        print("=" * 68)
        print(f"🤖 Bot đang lắng nghe: {bot_name}")
        print("📌 Cách lấy chat_id của NHÓM ZALO GIA ĐÌNH:")
        print("   1. Mời Bot vào nhóm Zalo gia đình (từ Zalo Bot Creator).")
        print("   2. Mở nhóm Zalo gia đình và nhắn @tag tên Bot (VD: @TenBot xin chao)")
        print("      hoặc Reply một tin nhắn của Bot trong nhóm.")
        print("   3. Đợi vài giây, chat_id sẽ tự động hiện bên dưới (nhấn Ctrl+C để dừng).")
        print("=" * 68)

        seen_chats: set[str] = set()
        deadline = time.monotonic() + args.duration if args.duration > 0 else None

        try:
            while deadline is None or time.monotonic() < deadline:
                try:
                    updates = client.get_updates(timeout=args.poll_timeout)
                except ZaloBotError as exc:
                    if "timeout" in str(exc).lower() or exc.status_code == 408:
                        continue
                    print(f"⚠️ Lỗi khi gọi getUpdates: {exc}")
                    print(
                        "   Gợi ý: Nếu bot đang gắn Webhook, hãy chạy lại với cờ `--delete-webhook`."
                    )
                    time.sleep(3)
                    continue

                for update in updates:
                    info = client.extract_chat_info(update)
                    if info is None:
                        continue
                    print("\n🎉 Nhận được tin nhắn mới!")
                    print(f"   - chat_id    : {info.chat_id}")
                    print(f"   - chat_type  : {info.chat_type}")
                    print(f"   - Người gửi  : {info.sender_name}")
                    print(f"   - Nội dung   : {info.text or '(không có chữ)'}")
                    if info.chat_id not in seen_chats:
                        seen_chats.add(info.chat_id)
                        print(f"\n👉 Dán dòng này vào file .env của bạn:")
                        print(f"   ZALO_CHAT_IDS={info.chat_id}\n")
                    if args.once:
                        return 0
        except KeyboardInterrupt:
            print("\n⏹ Đã dừng lắng nghe.")
    return 0


def _cmd_test_send(args: argparse.Namespace) -> int:
    cfg = load_config(env_file=args.env, require_cameras=False, require_chat_ids=True)
    target_chats = [args.chat_id] if args.chat_id else cfg.zalo.chat_ids

    with ZaloBotClient(
        bot_token=cfg.zalo.bot_token,
        api_base_url=cfg.zalo.api_base_url,
        timeout=cfg.zalo.request_timeout,
        max_retries=cfg.zalo.max_retries,
    ) as client:
        for chat_id in target_chats:
            if args.photo:
                print(f"📤 Đang gửi ảnh {args.photo} tới chat_id={chat_id}...")
                resp = client.send_photo(
                    chat_id=chat_id,
                    photo=args.photo,
                    caption=args.message,
                )
            else:
                print(f"📤 Đang gửi tin nhắn thử tới chat_id={chat_id}...")
                resp = client.send_message(chat_id=chat_id, text=args.message)
            msg_id = (resp.get("result") or {}).get("message_id", "OK")
            print(f"✅ Gửi thành công tới {chat_id} (message_id={msg_id})")
    return 0


def _cmd_test_camera(args: argparse.Namespace) -> int:
    cfg = load_config(env_file=args.env, require_cameras=True, require_chat_ids=args.send)
    detector = PersonDetector(cfg.detector)
    tz = get_zoneinfo(cfg.alert.timezone)

    zalo_client: ZaloBotClient | None = None
    if args.send:
        zalo_client = ZaloBotClient(
            bot_token=cfg.zalo.bot_token,
            api_base_url=cfg.zalo.api_base_url,
            timeout=cfg.zalo.request_timeout,
            max_retries=cfg.zalo.max_retries,
        )

    try:
        for cam in cfg.cameras:
            if args.camera_id and cam.camera_id != args.camera_id:
                continue
            print(f"🎥 Đang kết nối camera [{cam.camera_id}] {cam.name} ({cam.masked_rtsp_url})...")
            frame = capture_single_frame(cam, timeout=args.timeout)
            h, w = frame.shape[:2]
            print(f"✅ Đã đọc được khung hình kích thước {w}x{h}.")

            detections = detector.detect(frame, roi_box=cam.roi_box)
            print(f"🧠 YOLOv8 phát hiện {len(detections)} người trong khung hình.")
            for idx, det in enumerate(detections, start=1):
                print(
                    f"   #{idx}: conf={det.confidence:.0%}, box=({det.x1},{det.y1},{det.x2},{det.y2}), "
                    f"area={det.area_ratio:.2%}"
                )

            now_dt = datetime.now(tz)
            jpeg_bytes = detector.annotate_and_encode(
                frame,
                detections,
                camera_name=cam.name,
                timestamp_text=now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                roi_box=cam.roi_box,
            )
            out_path = Path(args.output) if args.output else Path(f"test_snapshot_{cam.camera_id}.jpg")
            out_path.write_bytes(jpeg_bytes)
            print(f"💾 Đã lưu ảnh kiểm thử tại: {out_path.resolve()} ({len(jpeg_bytes) // 1024} KB)")

            if zalo_client is not None:
                caption = (
                    f"🧪 Ảnh kiểm thử từ {cam.name}\n"
                    f"🕒 Thời gian: {now_dt.strftime('%H:%M:%S %d/%m/%Y')}\n"
                    f"👥 Số người phát hiện: {len(detections)}"
                )
                for chat_id in cam.chat_ids or cfg.zalo.chat_ids:
                    zalo_client.send_photo(
                        chat_id=chat_id,
                        photo=jpeg_bytes,
                        caption=caption,
                        filename=out_path.name,
                    )
                    print(f"📨 Đã gửi ảnh kiểm thử tới Zalo chat_id={chat_id}")
    finally:
        if zalo_client is not None:
            zalo_client.close()
    return 0


def _build_imou_cloud_client(args: argparse.Namespace) -> ImouOpenClient:
    if args.env and Path(args.env).exists():
        load_dotenv(dotenv_path=args.env, override=False)
    app_id = (getattr(args, "app_id", None) or os.getenv("IMOU_APP_ID", "")).strip()
    app_secret = (getattr(args, "app_secret", None) or os.getenv("IMOU_APP_SECRET", "")).strip()
    region = (getattr(args, "region", None) or os.getenv("IMOU_CLOUD_REGION", "sg")).strip()
    return ImouOpenClient(app_id=app_id, app_secret=app_secret, region_or_url=region)


def _cmd_imou_devices(args: argparse.Namespace) -> int:
    client = _build_imou_cloud_client(args)
    devices = client.list_devices()
    print(f"✅ Kết nối Imou Open Platform ({client.base_url}) thành công!")
    if not devices:
        print("⚠️ Chưa thấy camera nào được liên kết với tài khoản Imou Open Platform này.")
        return 0

    mapping: dict[str, str] = {}
    print(f"📹 Tìm thấy {len(devices)} thiết bị Imou:")
    for idx, dev in enumerate(devices, start=1):
        dev_id = str(dev.get("deviceId") or dev.get("deviceSn") or "N/A")
        name = str(dev.get("deviceName") or dev.get("name") or f"Camera {idx}")
        model = str(dev.get("deviceModel") or dev.get("model") or "N/A")
        status = str(dev.get("status") or dev.get("deviceStatus") or "N/A")
        print(f"   #{idx}: ID={dev_id} | Tên={name} | Model={model} | Trạng thái={status}")
        if dev_id != "N/A":
            mapping[dev_id] = name

    if mapping:
        print("\n👉 Bạn có thể dán dòng sau vào biến DEVICE_NAMES_JSON trên Cloudflare Worker:")
        print(f"   {json.dumps(mapping, ensure_ascii=False)}")
    return 0


def _cmd_imou_get_webhook(args: argparse.Namespace) -> int:
    client = _build_imou_cloud_client(args)
    info = client.get_message_callback()
    print("📡 Cấu hình Imou Webhook hiện tại:")
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def _cmd_imou_set_webhook(args: argparse.Namespace) -> int:
    client = _build_imou_cloud_client(args)
    callback_url = args.url.strip()
    if args.secret and "secret=" not in callback_url:
        sep = "&" if "?" in callback_url else "?"
        callback_url = f"{callback_url}{sep}secret={args.secret.strip()}"

    print(f"🔗 Đang đăng ký Imou Webhook tới: {callback_url.split('?')[0]} ...")
    client.set_message_callback(
        callback_url=callback_url,
        status="on",
        callback_flag=args.flags,
        base_push=args.base_push,
    )
    info = client.get_message_callback()
    print("✅ Đăng ký Imou Webhook thành công! Từ giờ camera sẽ tự gửi cảnh báo 24/7 ngay cả khi tắt máy tính.")
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def _cmd_imou_del_webhook(args: argparse.Namespace) -> int:
    client = _build_imou_cloud_client(args)
    client.set_message_callback(callback_url="", status="off")
    print("🧹 Đã tắt Imou Webhook thành công.")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(env_file=args.env, require_cameras=True, require_chat_ids=True)
    _setup_logging(cfg.log_level)

    service = ImouZaloMonitorService(cfg)

    def _handle_signal(signum: int, _frame: object) -> None:
        logging.getLogger(__name__).info("Received signal %d, shutting down...", signum)
        service.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        service.start()
        service.wait_forever()
    finally:
        service.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="imou-zalobot",
        description="Hệ thống giám sát camera Imou Life (RTSP + YOLOv8) gửi cảnh báo ảnh qua Zalo Bot.",
    )
    parser.add_argument(
        "--env",
        default=".env",
        help="Đường dẫn tới file .env (mặc định: .env)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Chạy dịch vụ giám sát 24/7.")
    p_run.set_defaults(func=_cmd_run)

    p_check = sub.add_parser("check-bot", help="Kiểm tra ZALO_BOT_TOKEN bằng API getMe.")
    p_check.set_defaults(func=_cmd_check_bot)

    p_chat = sub.add_parser("get-chat-id", help="Lắng nghe getUpdates để lấy chat_id nhóm Zalo.")
    p_chat.add_argument("--poll-timeout", type=int, default=25, help="Thời gian chờ mỗi lần poll (giây).")
    p_chat.add_argument("--duration", type=int, default=0, help="Tổng thời gian chạy (0 = không giới hạn).")
    p_chat.add_argument("--once", action="store_true", help="Tự dừng ngay sau khi lấy được 1 chat_id.")
    p_chat.add_argument(
        "--delete-webhook",
        action="store_true",
        help="Xóa webhook đang gắn trên bot trước khi gọi getUpdates.",
    )
    p_chat.set_defaults(func=_cmd_get_chat_id)

    p_send = sub.add_parser("test-send", help="Gửi tin nhắn hoặc ảnh thử nghiệm tới nhóm Zalo.")
    p_send.add_argument(
        "--message",
        default="✅ Tin nhắn kiểm thử từ hệ thống Imou Zalo Bot!",
        help="Nội dung tin nhắn hoặc chú thích ảnh.",
    )
    p_send.add_argument("--photo", default=None, help="Đường dẫn file ảnh local hoặc URL HTTPS (tùy chọn).")
    p_send.add_argument("--chat-id", default=None, help="Ghi đè chat_id đích (tùy chọn).")
    p_send.set_defaults(func=_cmd_test_send)

    p_cam = sub.add_parser("test-camera", help="Kiểm tra kết nối RTSP camera Imou & chạy thử YOLOv8.")
    p_cam.add_argument("--camera-id", default=None, help="Chỉ kiểm tra 1 camera_id cụ thể.")
    p_cam.add_argument("--timeout", type=float, default=12.0, help="Thời gian chờ đọc khung hình (giây).")
    p_cam.add_argument("--output", default=None, help="Đường dẫn lưu ảnh kiểm thử.")
    p_cam.add_argument("--send", action="store_true", help="Gửi luôn ảnh kiểm thử vào nhóm Zalo.")
    p_cam.set_defaults(func=_cmd_test_camera)

    # --- Imou Open Platform Cloud Webhook helpers (for 0 VND 24/7 Cloudflare Worker mode) ---
    def _add_imou_auth_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--app-id", default=None, help="IMOU_APP_ID (mặc định đọc từ .env).")
        p.add_argument("--app-secret", default=None, help="IMOU_APP_SECRET (mặc định đọc từ .env).")
        p.add_argument(
            "--region",
            default=None,
            help="Khu vực Imou Cloud: sg (Việt Nam/ĐNA - mặc định), fk (Châu Âu), or (Mỹ).",
        )

    p_idev = sub.add_parser(
        "imou-devices",
        help="Liệt kê danh sách camera trên Imou Open Platform (open.imoulife.com).",
    )
    _add_imou_auth_args(p_idev)
    p_idev.set_defaults(func=_cmd_imou_devices)

    p_iget = sub.add_parser("imou-get-webhook", help="Xem cấu hình Webhook hiện tại trên Imou Cloud.")
    _add_imou_auth_args(p_iget)
    p_iget.set_defaults(func=_cmd_imou_get_webhook)

    p_iset = sub.add_parser(
        "imou-set-webhook",
        help="Đăng ký URL Cloudflare Worker làm Webhook nhận cảnh báo người 24/7 từ Imou Cloud.",
    )
    _add_imou_auth_args(p_iset)
    p_iset.add_argument(
        "--url",
        required=True,
        help="URL HTTPS của Cloudflare Worker (VD: https://imou-zalobot.xxx.workers.dev/imou-webhook).",
    )
    p_iset.add_argument(
        "--secret",
        default=None,
        help="Chuỗi WEBHOOK_SECRET bạn đã đặt trên Cloudflare Worker (tự gắn vào ?secret=...).",
    )
    p_iset.add_argument(
        "--flags",
        default="capabilityEvent,alarm",
        help="Loại sự kiện đăng ký (mặc định: capabilityEvent,alarm).",
    )
    p_iset.add_argument(
        "--base-push",
        choices=["1", "2"],
        default="1",
        help="1 = vẫn đẩy thông báo về app Imou Life (mặc định), 2 = chỉ đẩy về Webhook.",
    )
    p_iset.set_defaults(func=_cmd_imou_set_webhook)

    p_idel = sub.add_parser("imou-del-webhook", help="Tắt Webhook trên Imou Open Platform.")
    _add_imou_auth_args(p_idel)
    p_idel.set_defaults(func=_cmd_imou_del_webhook)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging("INFO")
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, TimeoutError, ZaloBotError, ImouCloudError) as exc:
        print(f"❌ Lỗi: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
