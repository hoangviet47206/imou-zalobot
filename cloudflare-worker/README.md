# Chạy 24/7 Miễn Phí (0đ) bằng Cloudflare Workers + Imou Open Platform

Chế độ này giúp hệ thống **tự động gửi ảnh phát hiện người vào nhóm Zalo gia đình 24/7 ngay cả khi bạn tắt hoàn toàn máy tính**, không cần mua Raspberry Pi/VPS, không cần thẻ tín dụng và không cần mở port Router.

![Sơ đồ Topology Imou Cloud - Cloudflare Workers 0đ 24/7 - Zalo Bot](../docs/topology-cloudflare.jpg)

---

## Hướng dẫn cài đặt từng bước (chỉ mất ~5 phút)

### Bước 1: Tạo Cloudflare Worker (miễn phí, không cần thẻ Visa)

1. Đăng ký / đăng nhập miễn phí tại [https://dash.cloudflare.com](https://dash.cloudflare.com).
2. Ở menu bên trái chọn **Compute (Workers) → Workers & Pages → Create → Create Worker**.
3. Đặt tên Worker (ví dụ `imou-zalobot`) → bấm **Deploy** để tạo Worker mẫu.
4. Bấm nút **Edit code** → xóa hết code mẫu → **copy toàn bộ nội dung file [`worker.js`](worker.js)** dán vào → bấm **Deploy** (góc trên phải).
5. Ghi lại đường dẫn Worker của bạn, có dạng:
   ```text
   https://imou-zalobot.<ten-cua-ban>.workers.dev
   ```

### Bước 2: Điền biến cấu hình trên Cloudflare Dashboard

Trong trang Worker vừa tạo, vào tab **Settings → Variables and Secrets → Add**:

| Tên biến | Kiểu | Giá trị |
| :--- | :--- | :--- |
| `ZALO_BOT_TOKEN` | **Secret** | Token Zalo Bot bạn đã tạo |
| `ZALO_CHAT_IDS` | Text | `chat_id` nhóm Zalo gia đình (nhiều nhóm cách nhau bởi dấu phẩy) |
| `WEBHOOK_SECRET` | **Secret** | Chuỗi mật khẩu tự đặt để bảo vệ link (VD: `imou_gd_2026`) |
| `IMOU_APP_ID` | Text | `AppId` lấy từ `open.imoulife.com` *(bắt buộc để tự chụp ảnh JPEG chuẩn khi ảnh Webhook bị Imou mã hóa `DHAV`)* |
| `IMOU_APP_SECRET` | **Secret** | `AppSecret` lấy từ `open.imoulife.com` |
| `ONLY_HUMAN_EVENTS` | Text | `true` *(chỉ báo khi phát hiện người; đặt `false` nếu muốn báo mọi chuyển động)* |
| `COOLDOWN_SECONDS` | Text | `60` *(thời gian nghỉ giữa 2 lần báo của cùng 1 camera)* |
| `ACTIVE_HOURS` | Text | `00:00-23:59` *(hoặc `22:00-06:00` nếu chỉ muốn báo ban đêm)* |
| `DEVICE_NAMES_JSON` | Text *(tùy chọn)* | `{"SERIAL_CAM_1":"Camera Cổng Trước","SERIAL_CAM_2":"Camera Sân Sau"}` |

Bấm **Deploy** để lưu biến.

#### Kiểm tra Worker đã nối thông với nhóm Zalo chưa (1 giây):
Mở trình duyệt truy cập (thay đúng link và `WEBHOOK_SECRET` của bạn):
```text
https://imou-zalobot.<ten-cua-ban>.workers.dev/test?secret=imou_gd_2026
```
Nếu nhóm Zalo gia đình nhận ngay tin nhắn `✅ Cloudflare Worker hoạt động 24/7 thành công!` là xong phần Cloudflare!

---

### Bước 3: Lấy `App ID` và `App Secret` từ Imou Open Platform (miễn phí)

1. Vào [https://open.imoulife.com](https://open.imoulife.com) → đăng nhập bằng chính tài khoản **Imou Life** đang quản lý 2 camera của bạn (nếu hỏi tạo tài khoản Developer thì chọn tài khoản cá nhân / Developer).
2. Vào **Console → App Management / My Apps** → tạo 1 ứng dụng mới (hoặc xem app mặc định) → sao chép **`App ID`** và **`App Secret`**.
3. Đảm bảo trong app **Imou Life** trên điện thoại:
   - Cả 2 camera đã bật **Phát hiện con người (Human Detection)** và bật **Thông báo tin nhắn (Message Push)**.
   - Nếu đang bật **Mã hóa đám mây / Stream Encryption**, hãy tắt đi để ảnh gửi qua Webhook là ảnh JPEG chuẩn.

---

### Bước 4: Đăng ký link Cloudflare Worker vào Imou Cloud (chỉ chạy 1 lần duy nhất!)

Mở file `.env` trên máy bạn và điền thêm 2 dòng:
```env
IMOU_APP_ID=app_id_tu_open_imoulife
IMOU_APP_SECRET=app_secret_tu_open_imoulife
IMOU_CLOUD_REGION=sg
```

Sau đó mở PowerShell tại `d:\Github\imou-zalobot` và chạy 2 lệnh sau (không cần cài PyTorch/Docker):

```powershell
# 1. Kiểm tra kết nối Imou Cloud & xem Serial 2 camera (để điền vào DEVICE_NAMES_JSON nếu muốn)
uv run --no-project --python 3.13 python -m src.cli imou-devices

# 2. Đăng ký Webhook Cloudflare Worker vào Imou Cloud (chỉ cần chạy 1 lần duy nhất!)
uv run --no-project --python 3.13 python -m src.cli imou-set-webhook `
  --url "https://imou-zalobot.<ten-cua-ban>.workers.dev/imou-webhook" `
  --secret "imou_gd_2026"
```

Khi thấy dòng **`✅ Đăng ký Imou Webhook thành công!`**, bạn có thể **tắt hẳn máy tính** — đi qua trước mặt 2 camera Imou và chờ 2–3 giây sẽ thấy ảnh chụp tự động nhảy vào nhóm Zalo gia đình!

---

## Các lệnh quản trị nhanh (khi cần)

- Xem Webhook đang đăng ký:
  ```powershell
  uv run --no-project --python 3.13 python -m src.cli imou-get-webhook
  ```
- Tắt Webhook khi không muốn dùng nữa:
  ```powershell
  uv run --no-project --python 3.13 python -m src.cli imou-del-webhook
  ```
- Chạy unit test cho Cloudflare Worker:
  ```powershell
  node --test cloudflare-worker/worker.test.mjs
  ```

## Xử lý sự cố thường gặp

1. **Imou báo lỗi `OP1013` / hết lượt miễn phí cuối tháng:** Gói miễn phí của Imou Open Platform có hạn mức ~30.000 lượt đẩy/tháng. Hãy vào app Imou Life → Cài đặt phát hiện → thu hẹp vùng phát hiện (tránh đường đông xe/người qua lại) và bật chế độ chỉ báo **Phát hiện con người**.
2. **Nhóm Zalo nhận được tin nhắn chữ nhưng báo không tải được ảnh:** Kiểm tra trên app Imou Life xem camera có đang bật mã hóa ảnh/video đám mây không và tắt đi.
3. **Thấy app Imou báo có người nhưng Zalo im re:** Vào Cloudflare Dashboard → Worker → **Observability / Logs** xem sự kiện Imou gửi tới có `msgType`/`labelType` là gì; nếu dòng camera đời cũ chỉ gửi `motionAlarm`, tạm đổi biến `ONLY_HUMAN_EVENTS` thành `false` để kiểm tra.
