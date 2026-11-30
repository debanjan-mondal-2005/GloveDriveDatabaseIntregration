// ESP32-CAM (AI-Thinker pinout) - Fast RAW1 RGB565 streaming (zero software JPEG lag)
// The sensor outputs raw RGB565 pixels (2 bytes/pixel). Instead of slow ~2 FPS on-chip frame2jpg(),
// port 81 (/raw) streams RAW1-framed RGB565 buffers with TCP_NODELAY and 32 KB chunk writes so the
// laptop hub encodes fast frames for the browser and feeds live computer vision at high FPS.
//
// Arduino IDE: Board = "AI Thinker ESP32-CAM", Partition Scheme = "Huge APP (3MB No OTA/1MB SPIFFS)"
//              Tools -> PSRAM = "Enabled"  (needed for dual frame buffers at HQVGA/QVGA)
// Libraries: "WebSockets" (Markus Sattler), "ArduinoJson" 7.x
// Power it from a solid 5 V supply (>= 500 mA).

#include "esp_camera.h"
#include <WiFi.h>
#include "esp_http_server.h"
#include <WebSocketsClient.h>
#include <ArduinoJson.h>
#include <lwip/sockets.h>

// ---------------- NETWORK (edit these) ----------------
const char*    WIFI_SSID = "AiPoweredCam";
const char*    WIFI_PASS = "AiPoweredCam7";
const char*    HUB_HOST  = "192.168.137.1";
const uint16_t HUB_PORT  = 8000;
const char*    DEVICE_ID = "cam";

#define HEARTBEAT_MS    1000
#define RAW_STREAM_PORT 81
#define RAW_CHUNK_BYTES 32768

// ---------------- CAMERA SETTINGS ----------------
// Default resolution: HQVGA (240x176) balances crisp clarity with fast Wi-Fi FPS.
// Hub dashboard can switch at runtime via cam_res ("hqvga", "qqvga", "qvga").
#define PIXEL_FORMAT    PIXFORMAT_RGB565
#define DEFAULT_RES     "hqvga"
#define XCLK_HZ         20000000             // 20 MHz sensor clock (dual PSRAM FB handles smoothly)
#define FLIP_VERTICAL   false
#define FLIP_MIRROR     false

// ---------------- AI-THINKER CAMERA PINS ----------------
#define PWDN_GPIO_NUM     32
#define RESET_GPIO_NUM    -1
#define XCLK_GPIO_NUM      0
#define SIOD_GPIO_NUM     26
#define SIOC_GPIO_NUM     27
#define Y9_GPIO_NUM       35
#define Y8_GPIO_NUM       34
#define Y7_GPIO_NUM       39
#define Y6_GPIO_NUM       36
#define Y5_GPIO_NUM       21
#define Y4_GPIO_NUM       19
#define Y3_GPIO_NUM       18
#define Y2_GPIO_NUM        5
#define VSYNC_GPIO_NUM    25
#define HREF_GPIO_NUM     23
#define PCLK_GPIO_NUM     22

// ---------------- WEB SERVER & RAW1 PROTOCOL ----------------
httpd_handle_t pageServer   = NULL;   // port 80: status page + single raw frame (/capture)
httpd_handle_t streamServer = NULL;   // port 81: continuous RAW1 RGB565 stream (/raw)

WebSocketsClient ws;
volatile uint32_t framesServed = 0;
bool     camOk  = false;
esp_err_t camErr = ESP_OK;

String activeRes = DEFAULT_RES;
volatile bool hasPendingRes = false;
String pendingRes = "";
volatile bool streamInFb = false;
volatile bool forceHeartbeat = false;

static const char INDEX_HTML[] =
  "<!DOCTYPE html><html><head><meta name='viewport' content='width=device-width, initial-scale=1'>"
  "<title>Car Cam (RAW1)</title>"
  "<style>body{font-family:sans-serif;background:#111;color:#eee;text-align:center;margin:0;padding:12px}"
  "a{color:#4fc3f7}</style></head><body>"
  "<h3>Car Cam (RAW1 RGB565)</h3>"
  "<p>Continuous RAW1 stream on port 81 (/raw). Read &amp; decoded by the laptop hub.</p>"
  "</body></html>";

static framesize_t parseFrameSize(const String& resName, String& normalizedOut) {
  String r = resName;
  r.toLowerCase();
  r.trim();
  if (r == "qqvga") {
    normalizedOut = "qqvga";
    return FRAMESIZE_QQVGA;  // 160x120
  }
  if (r == "qvga") {
    normalizedOut = "qvga";
    return FRAMESIZE_QVGA;   // 320x240
  }
  normalizedOut = "hqvga";
  return FRAMESIZE_HQVGA;    // 240x176
}

// 16-byte RAW1 frame header:
//   [0..3]  "RAW1" magic
//   [4..5]  width  uint16 LE
//   [6..7]  height uint16 LE
//   [8]     format uint8  (3 = JPEG compressed, 2 = big-endian RGB565, 1 = little-endian RGB565)
//   [9..11] reserved (0)
//   [12..15] byte_len uint32 LE
static void buildRaw1Header(uint8_t out[16], uint16_t w, uint16_t h, uint8_t fmt, uint32_t byteLen) {
  out[0] = 'R'; out[1] = 'A'; out[2] = 'W'; out[3] = '1';
  out[4] = (uint8_t)(w & 0xFF);
  out[5] = (uint8_t)((w >> 8) & 0xFF);
  out[6] = (uint8_t)(h & 0xFF);
  out[7] = (uint8_t)((h >> 8) & 0xFF);
  out[8] = fmt;
  out[9] = 0; out[10] = 0; out[11] = 0;
  out[12] = (uint8_t)(byteLen & 0xFF);
  out[13] = (uint8_t)((byteLen >> 8) & 0xFF);
  out[14] = (uint8_t)((byteLen >> 16) & 0xFF);
  out[15] = (uint8_t)((byteLen >> 24) & 0xFF);
}

static esp_err_t sendAll(httpd_req_t *req, const char *data, size_t len) {
  size_t off = 0;
  while (off < len) {
    if (hasPendingRes || !camOk) return ESP_FAIL;
    int sent = httpd_send(req, data + off, len - off);
    if (sent <= 0) return ESP_FAIL;
    off += (size_t)sent;
  }
  return ESP_OK;
}

struct Raw1JpgCtx {
  uint8_t *dst;
  size_t   cap;
  size_t   len;
  bool     overflow;
};

static size_t raw1JpgOutCb(void *arg, size_t index, const void *data, size_t len) {
  Raw1JpgCtx *ctx = (Raw1JpgCtx *)arg;
  if (index == 0) {
    ctx->len = 0;
    ctx->overflow = false;
  }
  if (len == 0) return 0;
  if (ctx->len + len > ctx->cap) {
    ctx->overflow = true;
    return 0;
  }
  memcpy(ctx->dst + ctx->len, data, len);
  ctx->len += len;
  return len;
}

static esp_err_t index_handler(httpd_req_t *req) {
  httpd_resp_set_type(req, "text/html");
  return httpd_resp_send(req, INDEX_HTML, strlen(INDEX_HTML));
}

static esp_err_t capture_handler(httpd_req_t *req) {
  if (!camOk || hasPendingRes) {
    httpd_resp_send_500(req);
    return ESP_FAIL;
  }
  streamInFb = true;
  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb) {
    streamInFb = false;
    httpd_resp_send_500(req);
    return ESP_FAIL;
  }

  uint8_t hdr[16];
  buildRaw1Header(hdr, (uint16_t)fb->width, (uint16_t)fb->height, 2, (uint32_t)fb->len);
  httpd_resp_set_type(req, "application/octet-stream");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  esp_err_t res = httpd_resp_send_chunk(req, (const char*)hdr, sizeof(hdr));
  for (size_t off = 0; off < fb->len && res == ESP_OK; off += RAW_CHUNK_BYTES) {
    size_t n = fb->len - off;
    if (n > RAW_CHUNK_BYTES) n = RAW_CHUNK_BYTES;
    res = httpd_resp_send_chunk(req, (const char *)(fb->buf + off), n);
  }
  if (res == ESP_OK) res = httpd_resp_send_chunk(req, NULL, 0);

  esp_camera_fb_return(fb);
  streamInFb = false;
  return res;
}

static esp_err_t raw_stream_handler(httpd_req_t *req) {
  if (!camOk) {
    httpd_resp_send_500(req);
    return ESP_FAIL;
  }

  int sock = httpd_req_to_sockfd(req);
  int nodelay = 1;
  setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof(nodelay));

  // Send a single non-chunked HTTP/1.1 stream header so frames coalesce cleanly without
  // tiny chunk-size/CRLF TCP packets that trigger Windows 200ms Delayed ACK stalls.
  static const char RAW_HTTP_HDR[] =
    "HTTP/1.1 200 OK\r\n"
    "Content-Type: application/octet-stream\r\n"
    "Cache-Control: no-store\r\n"
    "Access-Control-Allow-Origin: *\r\n"
    "Connection: close\r\n\r\n";

  if (sendAll(req, RAW_HTTP_HDR, sizeof(RAW_HTTP_HDR) - 1) != ESP_OK) {
    httpd_sess_trigger_close(streamServer, sock);
    return ESP_OK;
  }

  size_t txCap = psramFound() ? 65536 : 16384;
  uint8_t *txBuf = psramFound() ? (uint8_t *)ps_malloc(txCap) : (uint8_t *)malloc(txCap);
  if (!txBuf && txCap > 16384) {
    txCap = 16384;
    txBuf = (uint8_t *)malloc(txCap);
  }
  if (!txBuf) {
    shutdown(sock, SHUT_WR);
    httpd_sess_trigger_close(streamServer, sock);
    return ESP_OK;
  }

  uint8_t fallbackHdr[16];
  while (!hasPendingRes && camOk) {
    streamInFb = true;
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) {
      streamInFb = false;
      Serial.println("[CAM] RAW1 frame grab failed");
      break;
    }

    uint16_t w = (uint16_t)fb->width;
    uint16_t h = (uint16_t)fb->height;
    uint8_t jpgQuality = (w <= 160) ? 60 : ((w <= 240) ? 56 : 50);

    Raw1JpgCtx jctx = { txBuf + 16, txCap - 16, 0, false };
    bool jpgOk = frame2jpg_cb(fb, jpgQuality, raw1JpgOutCb, &jctx) && !jctx.overflow && jctx.len > 0;

    esp_err_t res = ESP_FAIL;
    if (jpgOk) {
      // Return camera frame buffer immediately so DMA captures next frame during TCP send.
      esp_camera_fb_return(fb);
      streamInFb = false;
      buildRaw1Header(txBuf, w, h, 3, (uint32_t)jctx.len);
      res = sendAll(req, (const char *)txBuf, 16 + jctx.len);
    } else if (fb->len + 16 <= txCap) {
      size_t rawLen = fb->len;
      memcpy(txBuf + 16, fb->buf, rawLen);
      esp_camera_fb_return(fb);
      streamInFb = false;
      buildRaw1Header(txBuf, w, h, 2, (uint32_t)rawLen);
      res = sendAll(req, (const char *)txBuf, 16 + rawLen);
    } else {
      buildRaw1Header(fallbackHdr, w, h, 2, (uint32_t)fb->len);
      res = sendAll(req, (const char *)fallbackHdr, sizeof(fallbackHdr));
      if (res == ESP_OK) {
        res = sendAll(req, (const char *)fb->buf, fb->len);
      }
      esp_camera_fb_return(fb);
      streamInFb = false;
    }

    if (res != ESP_OK) break;  // client closed, timeout, or resolution change requested
    framesServed++;
  }

  free(txBuf);
  streamInFb = false;
  shutdown(sock, SHUT_WR);
  httpd_sess_trigger_close(streamServer, sock);
  return ESP_OK;
}

void startServers() {
  httpd_config_t config = HTTPD_DEFAULT_CONFIG();
  config.stack_size = 8192;
  config.send_wait_timeout = 3;

  httpd_uri_t indexUri   = { "/",        HTTP_GET, index_handler,      NULL };
  httpd_uri_t captureUri = { "/capture", HTTP_GET, capture_handler,    NULL };
  httpd_uri_t rawUri     = { "/raw",     HTTP_GET, raw_stream_handler, NULL };

  config.server_port = 80;
  if (httpd_start(&pageServer, &config) == ESP_OK) {
    httpd_register_uri_handler(pageServer, &indexUri);
    httpd_register_uri_handler(pageServer, &captureUri);
  }

  config.server_port = RAW_STREAM_PORT;
  config.ctrl_port  += 1;
  if (httpd_start(&streamServer, &config) == ESP_OK) {
    httpd_register_uri_handler(streamServer, &rawUri);
  }
}

// ---------------- CAMERA INIT & RUNTIME RESOLUTION SWITCH ----------------
bool startCameraWithSize(framesize_t fsize, const String& normName) {
  camera_config_t config;
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer   = LEDC_TIMER_0;
  config.pin_d0 = Y2_GPIO_NUM;
  config.pin_d1 = Y3_GPIO_NUM;
  config.pin_d2 = Y4_GPIO_NUM;
  config.pin_d3 = Y5_GPIO_NUM;
  config.pin_d4 = Y6_GPIO_NUM;
  config.pin_d5 = Y7_GPIO_NUM;
  config.pin_d6 = Y8_GPIO_NUM;
  config.pin_d7 = Y9_GPIO_NUM;
  config.pin_xclk     = XCLK_GPIO_NUM;
  config.pin_pclk     = PCLK_GPIO_NUM;
  config.pin_vsync    = VSYNC_GPIO_NUM;
  config.pin_href     = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn     = PWDN_GPIO_NUM;
  config.pin_reset    = RESET_GPIO_NUM;
  config.xclk_freq_hz = XCLK_HZ;
  config.pixel_format = PIXEL_FORMAT;
  config.frame_size   = fsize;
  config.jpeg_quality = 12;                    // unused for raw formats
  config.fb_location  = CAMERA_FB_IN_PSRAM;
  config.grab_mode    = CAMERA_GRAB_LATEST;

  String effRes = normName;
  if (psramFound()) {
    config.fb_count = 3;
  } else {
    Serial.println("[CAM] No PSRAM found - forcing 160x120 (QQVGA) in internal DRAM");
    config.fb_count = 1;
    config.fb_location = CAMERA_FB_IN_DRAM;
    config.frame_size = FRAMESIZE_QQVGA;
    effRes = "qqvga";
  }

  camErr = esp_camera_init(&config);
  if (camErr != ESP_OK) {
    Serial.printf("[CAM] Camera init FAILED (0x%x)\n", (unsigned)camErr);
    return false;
  }

  sensor_t *s = esp_camera_sensor_get();
  if (s) {
    s->set_vflip(s, FLIP_VERTICAL ? 1 : 0);
    s->set_hmirror(s, FLIP_MIRROR ? 1 : 0);
  }
  activeRes = effRes;
  Serial.printf("[CAM] Ready (RAW1 RGB565, res=%s, fb=%u)\n", activeRes.c_str(), (unsigned)config.fb_count);
  return true;
}

void handlePendingResChange() {
  if (!hasPendingRes) return;

  String targetName;
  framesize_t targetSize = parseFrameSize(pendingRes, targetName);

  // Wait briefly for raw_stream_handler/capture_handler to release its active frame buffer
  unsigned long waitStart = millis();
  while (streamInFb && millis() - waitStart < 400) {
    delay(5);
  }

  Serial.printf("[CAM] Switching resolution -> %s...\n", targetName.c_str());
  esp_camera_deinit();
  delay(30);
  camOk = startCameraWithSize(targetSize, targetName);
  hasPendingRes = false;
  forceHeartbeat = true;
}

// ---------------- HUB LINK ----------------
void onWsEvent(WStype_t type, uint8_t* payload, size_t length) {
  switch (type) {
    case WStype_CONNECTED:    Serial.println("[HUB] connected"); forceHeartbeat = true; break;
    case WStype_DISCONNECTED: Serial.println("[HUB] disconnected"); break;
    case WStype_TEXT: {
      JsonDocument doc;
      if (deserializeJson(doc, payload, length)) return;
      const char* cmd = doc["cmd"] | "";
      if (!strcmp(cmd, "ping")) {
        JsonDocument r;
        r["type"] = "pong";
        r["n"] = doc["n"].as<int>();
        char buf[64];
        size_t n = serializeJson(r, buf, sizeof(buf));
        ws.sendTXT((uint8_t*)buf, n);
      } else if (!strcmp(cmd, "cam_res")) {
        const char* reqRes = doc["res"] | "";
        if (reqRes[0]) {
          pendingRes = String(reqRes);
          hasPendingRes = true;
        }
      }
      break;
    }
    default: break;
  }
}

void sendHeartbeat() {
  static unsigned long last = 0;
  static uint32_t seq = 0, prevFrames = 0;
  unsigned long now = millis();
  if (!forceHeartbeat && now - last < HEARTBEAT_MS) return;
  unsigned long dt = now - last;
  if (dt == 0) dt = 1;
  float fps = (framesServed - prevFrames) * 1000.0 / (float)dt;
  prevFrames = framesServed;
  last = now;
  forceHeartbeat = false;
  if (!ws.isConnected()) return;

  char errHex[12];
  snprintf(errHex, sizeof(errHex), "0x%X", (unsigned)camErr);

  JsonDocument doc;
  doc["device"] = DEVICE_ID;
  doc["seq"] = seq++;
  doc["uptime_ms"] = now;
  doc["rssi"] = WiFi.RSSI();
  JsonObject d = doc["data"].to<JsonObject>();
  d["cam_ok"] = camOk;
  d["cam_err"] = errHex;
  d["stream"] = "raw1";
  d["raw_port"] = RAW_STREAM_PORT;
  d["raw_path"] = "/raw";
  d["res"] = activeRes;
  d["fps"] = fps;
  d["free_heap"] = ESP.getFreeHeap();
  d["free_psram"] = ESP.getFreePsram();
  d["ip"] = WiFi.localIP().toString();
  char buf[420];
  size_t n = serializeJson(doc, buf, sizeof(buf));
  ws.sendTXT((uint8_t*)buf, n);
}

void wifiKeepAlive() {
  static unsigned long lastTry = 0;
  static bool wasConnected = false;
  bool connected = (WiFi.status() == WL_CONNECTED);

  if (connected && !wasConnected) {
    Serial.print("[CAM] WiFi connected. RAW1 stream: http://");
    Serial.print(WiFi.localIP());
    Serial.printf(":%d/raw\n", RAW_STREAM_PORT);
  }
  if (!connected && millis() - lastTry > 8000) {
    lastTry = millis();
    Serial.println("[CAM] WiFi reconnecting...");
    WiFi.disconnect(false);
    WiFi.begin(WIFI_SSID, WIFI_PASS);
  }
  wasConnected = connected;
}

// ---------------- SETUP ----------------
void setup() {
  Serial.begin(115200);
  delay(500);
  Serial.println("\n[CAM] Starting RAW1 RGB565 mode...");

  String normName;
  framesize_t fsize = parseFrameSize(DEFAULT_RES, normName);
  camOk = startCameraWithSize(fsize, normName);

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  if (camOk) startServers();

  char url[32];
  snprintf(url, sizeof(url), "/ws/%s", DEVICE_ID);
  ws.begin(HUB_HOST, HUB_PORT, url);
  ws.onEvent(onWsEvent);
  ws.setReconnectInterval(2000);
  ws.enableHeartbeat(10000, 3000, 2);

  Serial.println(camOk ? "[CAM] RAW1 camera OK, waiting for WiFi" : "[CAM] Camera NOT running, hub link only");
}

void loop() {
  wifiKeepAlive();
  if (WiFi.status() == WL_CONNECTED) ws.loop();
  handlePendingResChange();
  sendHeartbeat();
  delay(5);
}
