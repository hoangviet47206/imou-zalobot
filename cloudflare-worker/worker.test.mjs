import assert from "node:assert/strict";
import crypto from "node:crypto";
import test from "node:test";

import worker, {
  buildAlertCaption,
  extractImageUrl,
  isHumanDetectionEvent,
  isPlainImageBytes,
  isWithinActiveHours,
  md5Hex,
} from "./worker.js";

test("md5Hex matches Node crypto MD5 exactly for Imou OpenAPI signatures", () => {
  const sample = "time:1710000000,nonce:abc123def456,appSecret:mysecret";
  const expected = crypto.createHash("md5").update(sample).digest("hex");
  assert.equal(md5Hex(sample), expected);
});

test("isPlainImageBytes distinguishes JPEG/PNG/WebP from encrypted Imou DHAV blobs", () => {
  assert.equal(isPlainImageBytes(new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0, 16, 74, 70, 73, 70, 0, 1])), true);
  // Real Imou DHAV header starts with 0x44 0x48 0x41 0x56 ("DHAV")
  assert.equal(isPlainImageBytes(new Uint8Array([0x44, 0x48, 0x41, 0x56, 0xfb, 0, 0, 0, 0, 0, 0, 0])), false);
});

test("isHumanDetectionEvent matches capabilityEvent, labelType humanAlarm, and numeric type 34500", () => {
  assert.equal(isHumanDetectionEvent({ msgType: "detection.person.detected" }, true), true);
  assert.equal(
    isHumanDetectionEvent({ msgType: "detection.motion.detected", labelType: "humanAlarm" }, true),
    true
  );
  assert.equal(
    isHumanDetectionEvent({ msgType: "alarm", type: "34500", did: "DEMO_CAM_SERIAL_1" }, true),
    true
  );
  assert.equal(
    isHumanDetectionEvent({ msgType: "deviceStatus", status: "online" }, false),
    false
  );
  assert.equal(
    isHumanDetectionEvent({ msgType: "detection.motion.detected", labelType: "motionAlarm" }, true),
    false
  );
  assert.equal(
    isHumanDetectionEvent({ msgType: "detection.motion.detected", labelType: "motionAlarm" }, false),
    true
  );
});

test("extractImageUrl handles picurlArray, picUrlArray, and thumbUrl", () => {
  assert.equal(
    extractImageUrl({ picurlArray: ["https://oss.imou.com/a.jpg"] }),
    "https://oss.imou.com/a.jpg"
  );
  assert.equal(
    extractImageUrl({ picUrlArray: ["https://oss.imou.com/b.jpg"] }),
    "https://oss.imou.com/b.jpg"
  );
  assert.equal(
    extractImageUrl({ thumbUrl: "https://oss.imou.com/thumb.jpg" }),
    "https://oss.imou.com/thumb.jpg"
  );
  assert.equal(extractImageUrl({}), null);
});

test("isWithinActiveHours supports daytime and overnight windows in UTC+7", () => {
  const lateNightVN = new Date("2026-12-26T16:30:00Z"); // 23:30 UTC+7
  const afternoonVN = new Date("2026-12-26T07:00:00Z"); // 14:00 UTC+7
  assert.equal(isWithinActiveHours("22:00-06:00", lateNightVN, 7), true);
  assert.equal(isWithinActiveHours("22:00-06:00", afternoonVN, 7), false);
});

test("buildAlertCaption maps legacy `did` and `deviceId` via DEVICE_NAMES_JSON", () => {
  const caption = buildAlertCaption(
    {
      msgType: "alarm",
      type: "34500",
      did: "SER_001",
      localDate: "2026-12-26 10:15:00",
    },
    { DEVICE_NAMES_JSON: JSON.stringify({ SER_001: "Camera Nhà" }) }
  );
  assert.match(caption, /Camera Nhà/);
  assert.match(caption, /2026-12-26 10:15:00/);
});

test("webhook detects DHAV encrypted picurlArray and falls back to Imou setDeviceSnapEnhanced plain JPEG -> Zalo", async () => {
  const originalFetch = globalThis.fetch;
  const calls = [];
  const dhavBytes = new Uint8Array([0x44, 0x48, 0x41, 0x56, 0xfb, 0, 0, 0, 0, 0, 0, 0, 1, 2, 3, 4]);
  const plainJpeg = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0, 16, 0x4a, 0x46, 0x49, 0x46, 0, 1, 0xff, 0xd9]);

  globalThis.fetch = async (url, init = {}) => {
    const u = String(url);
    calls.push({ url: u, init });

    if (u.includes(":15201/")) {
      return new Response(dhavBytes, { status: 200, headers: { "content-type": "image/jpeg" } });
    }
    if (u.endsWith("/openapi/accessToken")) {
      return new Response(
        JSON.stringify({ result: { code: "0", data: { accessToken: "At_test_123" } } }),
        { status: 200 }
      );
    }
    if (u.endsWith("/openapi/setDeviceSnapEnhanced")) {
      return new Response(
        JSON.stringify({
          result: { code: "0", data: { url: "https://oss-ap-southeast-1.aliyuncs.com/snap.jpg" } },
        }),
        { status: 200 }
      );
    }
    if (u.includes("aliyuncs.com/snap.jpg")) {
      return new Response(plainJpeg, { status: 200, headers: { "content-type": "image/jpeg" } });
    }
    if (u.includes("bot-api.zaloplatforms.com")) {
      return new Response(JSON.stringify({ ok: true, result: { message_id: "z1" } }), { status: 200 });
    }
    throw new Error(`Unexpected fetch URL: ${u}`);
  };

  try {
    const env = {
      ZALO_BOT_TOKEN: "test_token",
      ZALO_CHAT_IDS: "group_family_1",
      WEBHOOK_SECRET: "test_secret_123",
      IMOU_APP_ID: "app_1",
      IMOU_APP_SECRET: "sec_1",
      COOLDOWN_SECONDS: "0",
      ONLY_HUMAN_EVENTS: "true",
      DEVICE_NAMES_JSON: JSON.stringify({ DEMO_CAM_SERIAL_1: "Camera Nhà" }),
    };

    const pending = [];
    const resp = await worker.fetch(
      new Request("https://w.example.com/imou-webhook?secret=test_secret_123", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          msgType: "alarm",
          did: "DEMO_CAM_SERIAL_1",
          cid: "0",
          type: "34500",
          labelType: "humanAlarm",
          alarmId: "alarm_dhav_test_1",
          localDate: "2026-12-26 13:10:00",
          picurlArray: ["https://cloudreadproxy-online-sg1003.imoulife.com:15201/encrypted.jpg"],
        }),
      }),
      env,
      { waitUntil: (p) => pending.push(p) }
    );
    assert.equal(resp.status, 200);
    await Promise.all(pending);

    const zaloCall = calls.find((c) => c.url.includes("/sendPhoto"));
    assert.ok(zaloCall, "Expected Zalo sendPhoto to be called with plain JPEG from setDeviceSnapEnhanced");
    assert.ok(zaloCall.init.body instanceof FormData);
    assert.equal(zaloCall.init.body.get("chat_id"), "group_family_1");
    assert.match(String(zaloCall.init.body.get("caption")), /Camera Nhà/);

    // Verify /debug endpoint records the sent_photo source
    const dbgResp = await worker.fetch(new Request("https://w.example.com/debug?secret=test_secret_123"), env, {
      waitUntil() {},
    });
    const dbgData = await dbgResp.json();
    assert.equal(dbgData.ok, true);
    assert.equal(dbgData.recent_events[0].action, "sent_photo");
    assert.equal(dbgData.recent_events[0].source, "setDeviceSnapEnhanced");
  } finally {
    globalThis.fetch = originalFetch;
  }
});
