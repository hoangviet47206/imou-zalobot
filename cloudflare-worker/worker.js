/**
 * Cloudflare Worker: Imou Open Platform Webhook -> Zalo Bot Platform (0 VND, 24/7 Serverless)
 *
 * Luồng hoạt động:
 *   Camera Imou (AI phát hiện người)
 *     -> Imou Cloud Webhook (HTTPS POST /imou-webhook)
 *     -> Cloudflare Worker (trả 200 OK ngay, chạy nền qua ctx.waitUntil)
 *        * Nếu ảnh picurlArray là JPEG thuần -> gửi thẳng Zalo
 *        * Nếu ảnh picurlArray là định dạng DHAV mã hóa -> tự gọi Imou `setDeviceSnapEnhanced`
 *          để lấy ảnh JPEG thuần từ camera rồi gửi sang Zalo!
 *     -> Zalo Bot Platform API (POST /bot<TOKEN>/sendPhoto)
 *     -> Nhóm Zalo Gia Đình
 *
 * Biến cần thiết trong Cloudflare Worker -> Settings -> Variables and Secrets:
 *   - ZALO_BOT_TOKEN    (Secret): Token Bot Zalo
 *   - ZALO_CHAT_IDS     (Text)  : ID nhóm Zalo gia đình (nhiều nhóm cách nhau bằng dấu phẩy)
 *   - WEBHOOK_SECRET    (Secret): Chuỗi bí mật bảo vệ link Webhook
 *   - IMOU_APP_ID       (Text)  : AppId từ https://open.imoulife.com (để chụp ảnh JPEG chuẩn khi ảnh webhook bị mã hóa DHAV)
 *   - IMOU_APP_SECRET   (Secret): AppSecret từ https://open.imoulife.com
 *   - IMOU_CLOUD_REGION (Text, tùy chọn, mặc định: sg)
 *   - DEVICE_NAMES_JSON (Text, tùy chọn): {"SERIAL_CAM_1":"Camera Cổng Trước","SERIAL_CAM_2":"Camera Sân Sau"}
 *   - COOLDOWN_SECONDS  (Text, tùy chọn, mặc định: 60)
 *   - ACTIVE_HOURS      (Text, tùy chọn, mặc định: 00:00-23:59)
 *   - ONLY_HUMAN_EVENTS (Text, tùy chọn, mặc định: true)
 */

const ZALO_DEFAULT_BASE_URL = "https://bot-api.zaloplatforms.com";
const MAX_ZALO_PHOTO_BYTES = 10 * 1024 * 1024; // 10MB multipart upload limit
const MAX_CAPTION_LENGTH = 2000;

const IMOU_REGION_HOSTS = {
  sg: "https://openapi-sg.easy4ip.com:443",
  fk: "https://openapi-fk.easy4ip.com:443",
  or: "https://openapi-or.easy4ip.com:443",
  global: "https://openapi.easy4ip.com:443",
};

// Known Imou numeric alarm types for Human Detection (verified on IPC-S2E-R1S, IPC-K7C-V0W, Rex, Ranger)
const IMOU_HUMAN_ALARM_TYPES = new Set(["34500", "312200", "1001", "1101"]);

// In-memory isolate state (zero DB required)
const recentAlarmIds = new Map();
const lastAlertByDevice = new Map();
const recentDebugLogs = [];
let cachedImouToken = { token: "", expiresAt: 0 };

function pushDebugLog(entry) {
  recentDebugLogs.unshift({ at: new Date().toISOString(), ...entry });
  if (recentDebugLogs.length > 15) recentDebugLogs.pop();
}

// Pure-JS RFC 1321 MD5 (works identically on Cloudflare Workers & Node.js)
export function md5Hex(input) {
  const bytes = new TextEncoder().encode(String(input));
  const len = bytes.length;
  const wordCount = (((len + 8) >>> 6) + 1) * 16;
  const words = new Uint32Array(wordCount);
  for (let i = 0; i < len; i++) {
    words[i >>> 2] |= bytes[i] << ((i % 4) * 8);
  }
  words[len >>> 2] |= 0x80 << ((len % 4) * 8);
  words[wordCount - 2] = (len * 8) >>> 0;
  words[wordCount - 1] = Math.floor((len * 8) / 0x100000000);

  let a = 0x67452301;
  let b = 0xefcdab89;
  let c = 0x98badcfe;
  let d = 0x10325476;

  const s = [
    7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22,
    5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20,
    4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
    6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21,
  ];
  const k = new Uint32Array(64);
  for (let i = 0; i < 64; i++) {
    k[i] = Math.floor(Math.abs(Math.sin(i + 1)) * 0x100000000) >>> 0;
  }

  for (let off = 0; off < wordCount; off += 16) {
    let A = a, B = b, C = c, D = d;
    for (let i = 0; i < 64; i++) {
      let f, g;
      if (i < 16) {
        f = (B & C) | (~B & D);
        g = i;
      } else if (i < 32) {
        f = (D & B) | (~D & C);
        g = (5 * i + 1) % 16;
      } else if (i < 48) {
        f = B ^ C ^ D;
        g = (3 * i + 5) % 16;
      } else {
        f = C ^ (B | ~D);
        g = (7 * i) % 16;
      }
      const temp = D;
      D = C;
      C = B;
      const sum = (A + f + k[i] + words[off + g]) >>> 0;
      const rot = ((sum << s[i]) | (sum >>> (32 - s[i]))) >>> 0;
      B = (B + rot) >>> 0;
      A = temp;
    }
    a = (a + A) >>> 0;
    b = (b + B) >>> 0;
    c = (c + C) >>> 0;
    d = (d + D) >>> 0;
  }

  const toHexLE = (n) =>
    [n & 0xff, (n >>> 8) & 0xff, (n >>> 16) & 0xff, (n >>> 24) & 0xff]
      .map((x) => x.toString(16).padStart(2, "0"))
      .join("");
  return toHexLE(a) + toHexLE(b) + toHexLE(c) + toHexLE(d);
}

export function isPlainImageBytes(buffer) {
  const bytes = new Uint8Array(buffer);
  if (bytes.length < 12) return false;
  // JPEG: FF D8 FF
  if (bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) return true;
  // PNG: 89 50 4E 47
  if (bytes[0] === 0x89 && bytes[1] === 0x50 && bytes[2] === 0x4e && bytes[3] === 0x47) return true;
  // WebP: RIFF....WEBP
  if (
    bytes[0] === 0x52 && bytes[1] === 0x49 && bytes[2] === 0x46 && bytes[3] === 0x46 &&
    bytes[8] === 0x57 && bytes[9] === 0x45 && bytes[10] === 0x42 && bytes[11] === 0x50
  ) {
    return true;
  }
  return false;
}

export function extractDeviceId(payload) {
  if (!payload || typeof payload !== "object") return "default";
  return String(payload.deviceId || payload.did || payload.sn || "default");
}

export function extractChannelId(payload) {
  if (!payload || typeof payload !== "object") return "0";
  const raw = payload.channelId ?? payload.cid ?? "0";
  return String(raw);
}

export function isHumanDetectionEvent(payload, onlyHuman = true) {
  if (!payload || typeof payload !== "object") return false;

  const msgType = String(payload.msgType || payload.eventType || "").toLowerCase();
  const labelType = String(payload.labelType || "").toLowerCase();
  const alarmType = String(payload.type ?? payload.refId ?? "").trim();
  const aiTags = Array.isArray(payload.aiTag)
    ? payload.aiTag.map((t) => String(t).toLowerCase())
    : [];

  // Always ignore pure device online/offline status events
  if (msgType.includes("status") || msgType === "online" || msgType === "offline") {
    return false;
  }

  const isHuman =
    msgType.includes("person") ||
    msgType.includes("human") ||
    labelType.includes("human") ||
    labelType.includes("person") ||
    IMOU_HUMAN_ALARM_TYPES.has(alarmType) ||
    aiTags.some((tag) => tag.includes("person") || tag.includes("human"));

  if (isHuman) return true;
  if (onlyHuman) return false;

  return (
    msgType === "alarm" ||
    msgType.includes("motion") ||
    msgType.includes("detection") ||
    Boolean(extractImageUrl(payload))
  );
}

export function extractImageUrl(payload) {
  if (!payload || typeof payload !== "object") return null;
  const arrays = [payload.picurlArray, payload.picUrlArray, payload.picUrls];
  for (const arr of arrays) {
    if (Array.isArray(arr)) {
      for (const item of arr) {
        if (typeof item === "string" && item.startsWith("http")) {
          return item;
        }
      }
    }
  }
  const singles = [payload.thumbUrl, payload.picUrl, payload.imageUrl];
  for (const url of singles) {
    if (typeof url === "string" && url.startsWith("http")) {
      return url;
    }
  }
  return null;
}

export function parseActiveHours(activeHoursStr = "00:00-23:59") {
  const raw = String(activeHoursStr || "00:00-23:59").trim();
  const parts = raw.split("-");
  if (parts.length !== 2) return [0, 23 * 60 + 59];
  const toMin = (s) => {
    const [h, m] = s.trim().split(":").map(Number);
    if (Number.isNaN(h) || Number.isNaN(m)) return 0;
    return h * 60 + m;
  };
  return [toMin(parts[0]), toMin(parts[1])];
}

export function isWithinActiveHours(activeHoursStr, nowDate, tzOffsetHours = 7) {
  const [startMin, endMin] = parseActiveHours(activeHoursStr);
  const shifted = new Date(nowDate.getTime() + tzOffsetHours * 3600 * 1000);
  const currentMin = shifted.getUTCHours() * 60 + shifted.getUTCMinutes();
  if (startMin <= endMin) {
    return currentMin >= startMin && currentMin <= endMin;
  }
  return currentMin >= startMin || currentMin <= endMin;
}

export function formatVietnamTime(nowDate, tzOffsetHours = 7) {
  const shifted = new Date(nowDate.getTime() + tzOffsetHours * 3600 * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return (
    `${pad(shifted.getUTCHours())}:${pad(shifted.getUTCMinutes())}:${pad(shifted.getUTCSeconds())} ` +
    `${pad(shifted.getUTCDate())}/${pad(shifted.getUTCMonth() + 1)}/${shifted.getUTCFullYear()}`
  );
}

export function resolveCameraName(payload, env) {
  const deviceId = extractDeviceId(payload);
  if (env.DEVICE_NAMES_JSON) {
    try {
      const mapping = JSON.parse(env.DEVICE_NAMES_JSON);
      if (mapping && typeof mapping === "object" && mapping[deviceId]) {
        return String(mapping[deviceId]);
      }
    } catch {
      // Ignore malformed JSON mapping
    }
  }
  return String(payload.cname || payload.name || `Camera ${deviceId}`);
}

export function buildAlertCaption(payload, env, nowDate = new Date()) {
  const cameraName = resolveCameraName(payload, env);
  const tzOffset = Number(env.TIMEZONE_OFFSET_HOURS ?? 7);
  const timeText = payload.localDate
    ? String(payload.localDate)
    : formatVietnamTime(nowDate, tzOffset);
  const isHuman = isHumanDetectionEvent(payload, true);
  const title = isHuman
    ? `🚨 Phát hiện người tại ${cameraName}`
    : `⚠️ Phát hiện chuyển động tại ${cameraName}`;

  const lines = [title, `🕒 Thời gian: ${timeText}`];
  if (payload.aiCopyWriting) {
    lines.push(`📝 Mô tả AI: ${payload.aiCopyWriting}`);
  }
  return lines.join("\n").slice(0, MAX_CAPTION_LENGTH);
}

function parseChatIds(raw) {
  return String(raw || "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

function parseBool(value, defaultValue = true) {
  if (value === undefined || value === null || value === "") return defaultValue;
  return ["1", "true", "yes", "on"].includes(String(value).trim().toLowerCase());
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function imouApiCall(env, method, params = {}) {
  const appId = String(env.IMOU_APP_ID || "").trim();
  const appSecret = String(env.IMOU_APP_SECRET || "").trim();
  if (!appId || !appSecret) {
    throw new Error("Missing IMOU_APP_ID or IMOU_APP_SECRET");
  }
  const regionKey = String(env.IMOU_CLOUD_REGION || "sg").trim().toLowerCase();
  const baseHost = regionKey.startsWith("http")
    ? regionKey.replace(/\/+$/, "")
    : IMOU_REGION_HOSTS[regionKey] || IMOU_REGION_HOSTS.sg;

  const ts = Math.floor(Date.now() / 1000);
  const nonce = crypto.randomUUID().replace(/-/g, "");
  const sign = md5Hex(`time:${ts},nonce:${nonce},appSecret:${appSecret}`);

  const resp = await fetch(`${baseHost}/openapi/${method}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      system: { ver: "1.0", appId, sign, time: ts, nonce },
      id: crypto.randomUUID().replace(/-/g, ""),
      params,
    }),
  });
  const data = await resp.json().catch(() => ({}));
  const result = data.result || {};
  if (!resp.ok || String(result.code) !== "0") {
    throw new Error(`Imou ${method} failed (code=${result.code}): ${result.msg || resp.status}`);
  }
  return result.data || {};
}

async function getImouAccessToken(env, forceRefresh = false) {
  const now = Date.now();
  if (!forceRefresh && cachedImouToken.token && cachedImouToken.expiresAt > now) {
    return cachedImouToken.token;
  }
  const data = await imouApiCall(env, "accessToken", {});
  const token = String(data.accessToken || "");
  if (!token) throw new Error("Empty accessToken from Imou");
  // Cache token for 12 hours inside Worker isolate
  cachedImouToken = { token, expiresAt: now + 12 * 3600 * 1000 };
  return token;
}

/**
 * Capture a guaranteed plain unencrypted JPEG from the Imou camera via `setDeviceSnapEnhanced`.
 * Camera typically takes 1-2s to upload the JPEG to Aliyun OSS after the API returns the signed URL.
 */
export async function fetchImouPlainSnapshot(env, deviceId, channelId = "0") {
  if (!env.IMOU_APP_ID || !env.IMOU_APP_SECRET || !deviceId || deviceId === "default") {
    return null;
  }

  let token = await getImouAccessToken(env, false);
  let snapData;
  try {
    snapData = await imouApiCall(env, "setDeviceSnapEnhanced", {
      token,
      deviceId: String(deviceId),
      channelId: String(channelId),
    });
  } catch (err) {
    if (String(err).includes("TK1002")) {
      token = await getImouAccessToken(env, true);
      snapData = await imouApiCall(env, "setDeviceSnapEnhanced", {
        token,
        deviceId: String(deviceId),
        channelId: String(channelId),
      });
    } else {
      throw err;
    }
  }

  const snapUrl = snapData.url;
  if (!snapUrl) return null;

  for (let attempt = 1; attempt <= 4; attempt++) {
    await sleep(attempt === 1 ? 1500 : 1200);
    const resp = await fetch(snapUrl);
    if (resp.ok) {
      const buf = await resp.arrayBuffer();
      if (buf.byteLength > 0 && isPlainImageBytes(buf)) {
        return {
          bytes: buf,
          contentType: resp.headers.get("content-type") || "image/jpeg",
          source: "setDeviceSnapEnhanced",
        };
      }
    }
  }
  return null;
}

async function shouldSkipDuplicateOrCooldown(deviceId, alarmId, cooldownSec, env, nowMs) {
  if (alarmId) {
    if (recentAlarmIds.has(alarmId)) return "duplicate_alarm";
    if (env.ALERT_STATE) {
      const seen = await env.ALERT_STATE.get(`alarm:${alarmId}`);
      if (seen) return "duplicate_alarm";
    }
  }

  if (cooldownSec > 0) {
    const lastMem = lastAlertByDevice.get(deviceId) || 0;
    if (nowMs - lastMem < cooldownSec * 1000) return "cooldown";

    if (env.ALERT_STATE) {
      const lastKv = await env.ALERT_STATE.get(`cool:${deviceId}`);
      if (lastKv) return "cooldown";
    }
  }

  if (alarmId) {
    recentAlarmIds.set(alarmId, nowMs);
    if (recentAlarmIds.size > 200) {
      const oldestKey = recentAlarmIds.keys().next().value;
      recentAlarmIds.delete(oldestKey);
    }
    if (env.ALERT_STATE) {
      await env.ALERT_STATE.put(`alarm:${alarmId}`, "1", { expirationTtl: 600 });
    }
  }
  if (cooldownSec > 0) {
    lastAlertByDevice.set(deviceId, nowMs);
    if (env.ALERT_STATE) {
      await env.ALERT_STATE.put(`cool:${deviceId}`, "1", {
        expirationTtl: Math.max(60, cooldownSec),
      });
    }
  }
  return null;
}

async function sendZaloMessage(env, chatId, text) {
  const baseUrl = String(env.ZALO_API_BASE_URL || ZALO_DEFAULT_BASE_URL).replace(/\/+$/, "");
  const endpoint = `${baseUrl}/bot${env.ZALO_BOT_TOKEN}/sendMessage`;
  const resp = await fetch(endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, text }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || data.ok === false) {
    throw new Error(`Zalo sendMessage failed (HTTP ${resp.status}): ${JSON.stringify(data)}`);
  }
  return data;
}

async function uploadBytesToZalo(env, chatId, bytes, contentType, caption) {
  const baseUrl = String(env.ZALO_API_BASE_URL || ZALO_DEFAULT_BASE_URL).replace(/\/+$/, "");
  const endpoint = `${baseUrl}/bot${env.ZALO_BOT_TOKEN}/sendPhoto`;
  const ext = contentType.includes("png") ? "png" : contentType.includes("webp") ? "webp" : "jpg";

  const form = new FormData();
  form.append("chat_id", chatId);
  if (caption) form.append("caption", caption);
  form.append("photo", new Blob([bytes], { type: contentType }), `imou_alert.${ext}`);

  const uploadResp = await fetch(endpoint, { method: "POST", body: form });
  const uploadData = await uploadResp.json().catch(() => ({}));
  if (!uploadResp.ok || uploadData.ok === false) {
    throw new Error(`Zalo multipart sendPhoto failed (HTTP ${uploadResp.status}): ${JSON.stringify(uploadData)}`);
  }
  return uploadData;
}

async function resolveSnapshotBytes(env, imageUrl, deviceId, channelId) {
  // 1. Try downloading the webhook's picurlArray image first — accept only if it's plain JPEG/PNG/WebP (not DHAV)
  if (imageUrl) {
    try {
      const imgResp = await fetch(imageUrl);
      if (imgResp.ok) {
        const buf = await imgResp.arrayBuffer();
        if (buf.byteLength > 0 && buf.byteLength <= MAX_ZALO_PHOTO_BYTES && isPlainImageBytes(buf)) {
          return {
            bytes: buf,
            contentType: imgResp.headers.get("content-type") || "image/jpeg",
            source: "webhook_picurl",
          };
        }
      }
    } catch (err) {
      console.log("Webhook picurl fetch skipped/encrypted, switching to setDeviceSnapEnhanced:", String(err));
    }
  }

  // 2. If webhook image was DHAV-encrypted or on blocked port :15201, capture a fresh plain JPEG via Imou OpenAPI!
  try {
    const snap = await fetchImouPlainSnapshot(env, deviceId, channelId);
    if (snap && snap.bytes.byteLength <= MAX_ZALO_PHOTO_BYTES) {
      return snap;
    }
  } catch (err) {
    console.error("setDeviceSnapEnhanced failed:", String(err));
  }

  return null;
}

async function processImouEvent(payload, env) {
  const deviceId = extractDeviceId(payload);
  const channelId = extractChannelId(payload);
  const onlyHuman = parseBool(env.ONLY_HUMAN_EVENTS, true);

  if (!isHumanDetectionEvent(payload, onlyHuman)) {
    pushDebugLog({
      action: "ignored_non_human",
      deviceId,
      msgType: payload.msgType,
      labelType: payload.labelType,
      type: payload.type,
    });
    return;
  }

  const nowDate = new Date();
  const tzOffset = Number(env.TIMEZONE_OFFSET_HOURS ?? 7);
  if (!isWithinActiveHours(env.ACTIVE_HOURS || "00:00-23:59", nowDate, tzOffset)) {
    pushDebugLog({ action: "skipped_active_hours", deviceId });
    return;
  }

  const alarmId = String(payload.alarmId || payload.id || "");
  const cooldownSec = Math.max(0, Number(env.COOLDOWN_SECONDS ?? 60));

  const skipReason = await shouldSkipDuplicateOrCooldown(
    deviceId,
    alarmId,
    cooldownSec,
    env,
    nowDate.getTime()
  );
  if (skipReason) {
    pushDebugLog({ action: `skipped_${skipReason}`, deviceId, alarmId });
    return;
  }

  const chatIds = parseChatIds(env.ZALO_CHAT_IDS);
  if (!env.ZALO_BOT_TOKEN || chatIds.length === 0) {
    pushDebugLog({ action: "error_missing_zalo_env", deviceId });
    return;
  }

  const imageUrl = extractImageUrl(payload);
  const caption = buildAlertCaption(payload, env, nowDate);
  const snapshot = await resolveSnapshotBytes(env, imageUrl, deviceId, channelId);

  for (const chatId of chatIds) {
    try {
      if (snapshot) {
        await uploadBytesToZalo(env, chatId, snapshot.bytes, snapshot.contentType, caption);
        pushDebugLog({
          action: "sent_photo",
          deviceId,
          source: snapshot.source,
          bytes: snapshot.bytes.byteLength,
          msgType: payload.msgType,
          labelType: payload.labelType,
        });
      } else {
        await sendZaloMessage(
          env,
          chatId,
          `${caption}\n⚠️ (Chưa lấy được ảnh — hãy kiểm tra IMOU_APP_ID / IMOU_APP_SECRET trên Cloudflare Worker)`
        );
        pushDebugLog({ action: "sent_text_fallback", deviceId, msgType: payload.msgType });
      }
    } catch (err) {
      pushDebugLog({ action: "error_zalo_send", deviceId, error: String(err) });
      console.error(`Failed delivering alert to chat_id=${chatId}:`, err);
    }
  }
}

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });
}

function verifySecret(url, request, env) {
  const expected = String(env.WEBHOOK_SECRET || "").trim();
  if (!expected) return true;
  const fromQuery = url.searchParams.get("secret") || "";
  const fromHeader = request.headers.get("x-webhook-secret") || "";
  return fromQuery === expected || fromHeader === expected;
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    // 1. Health check
    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return jsonResponse({
        status: "ok",
        service: "imou-zalobot-cloudflare-worker",
        configured: {
          has_zalo_token: Boolean(env.ZALO_BOT_TOKEN),
          has_imou_snap_api: Boolean(env.IMOU_APP_ID && env.IMOU_APP_SECRET),
          chat_targets: parseChatIds(env.ZALO_CHAT_IDS).length,
          only_human_events: parseBool(env.ONLY_HUMAN_EVENTS, true),
          cooldown_seconds: Number(env.COOLDOWN_SECONDS ?? 60),
          active_hours: env.ACTIVE_HOURS || "00:00-23:59",
        },
      });
    }

    // 2. Debug recent webhook events: GET /debug?secret=...
    if (url.pathname === "/debug") {
      if (!verifySecret(url, request, env)) {
        return jsonResponse({ ok: false, error: "Unauthorized" }, 401);
      }
      return jsonResponse({ ok: true, recent_events: recentDebugLogs });
    }

    // 3. Test text message: GET/POST /test?secret=...
    if (url.pathname === "/test") {
      if (!verifySecret(url, request, env)) {
        return jsonResponse({ ok: false, error: "Unauthorized" }, 401);
      }
      const chatIds = parseChatIds(env.ZALO_CHAT_IDS);
      if (!env.ZALO_BOT_TOKEN || chatIds.length === 0) {
        return jsonResponse(
          { ok: false, error: "Chưa cấu hình ZALO_BOT_TOKEN hoặc ZALO_CHAT_IDS." },
          400
        );
      }
      const text =
        `✅ Cloudflare Worker hoạt động 24/7 thành công!\n` +
        `🕒 Giờ hệ thống: ${formatVietnamTime(new Date(), Number(env.TIMEZONE_OFFSET_HOURS ?? 7))}`;
      try {
        for (const chatId of chatIds) {
          await sendZaloMessage(env, chatId, text);
        }
        return jsonResponse({ ok: true, sent_to: chatIds.length });
      } catch (err) {
        return jsonResponse({ ok: false, error: String(err) }, 502);
      }
    }

    // 4. Live on-demand snapshot via Imou Cloud -> Zalo: GET/POST /snap?secret=...&deviceId=...
    if (url.pathname === "/snap") {
      if (!verifySecret(url, request, env)) {
        return jsonResponse({ ok: false, error: "Unauthorized" }, 401);
      }
      const deviceId = url.searchParams.get("deviceId") || "";
      const channelId = url.searchParams.get("channelId") || "0";
      if (!deviceId) {
        return jsonResponse({ ok: false, error: "Thiếu tham số ?deviceId=<SERIAL_CAMERA>" }, 400);
      }
      const chatIds = parseChatIds(env.ZALO_CHAT_IDS);
      try {
        const snap = await fetchImouPlainSnapshot(env, deviceId, channelId);
        if (!snap) {
          return jsonResponse(
            { ok: false, error: "Không chụp được ảnh từ Imou (kiểm tra IMOU_APP_ID / IMOU_APP_SECRET)." },
            502
          );
        }
        const nowDate = new Date();
        const camName = resolveCameraName({ deviceId }, env);
        const caption =
          `📸 Ảnh chụp trực tiếp từ ${camName}\n` +
          `🕒 Thời gian: ${formatVietnamTime(nowDate, Number(env.TIMEZONE_OFFSET_HOURS ?? 7))}`;
        for (const chatId of chatIds) {
          await uploadBytesToZalo(env, chatId, snap.bytes, snap.contentType, caption);
        }
        return jsonResponse({ ok: true, deviceId, bytes: snap.bytes.byteLength, sent_to: chatIds.length });
      } catch (err) {
        return jsonResponse({ ok: false, error: String(err) }, 502);
      }
    }

    // 5. Imou Open Platform Webhook receiver: /imou-webhook
    if (url.pathname === "/imou-webhook" || url.pathname === "/webhook") {
      if (!verifySecret(url, request, env)) {
        return jsonResponse({ ok: false, error: "Unauthorized" }, 401);
      }

      if (request.method === "GET") {
        return jsonResponse({ ok: true, message: "Imou webhook ready" }, 200);
      }

      if (request.method === "POST") {
        const rawText = await request.text();
        if (!rawText || !rawText.trim()) {
          return jsonResponse({ ok: true, result: "probe_ok" }, 200);
        }

        let payload;
        try {
          payload = JSON.parse(rawText);
        } catch {
          return jsonResponse({ ok: true, result: "non_json_ignored" }, 200);
        }

        ctx.waitUntil(processImouEvent(payload, env));
        return jsonResponse({ ok: true, result: "accepted" }, 200);
      }
    }

    return jsonResponse({ ok: false, error: "Not found" }, 404);
  },
};
