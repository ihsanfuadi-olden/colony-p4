#include "http_api.h"

#include <errno.h>
#include <inttypes.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <unistd.h>
#include "camera.h"
#include "cJSON.h"
#include "config.h"
#include "driver/temperature_sensor.h"
#include "esp_app_desc.h"
#include "esp_cam_sensor_types.h"
#include "esp_check.h"
#include "esp_heap_caps.h"
#include "esp_http_server.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "logbuf.h"
#include "lwip/sockets.h"
#include "mbedtls/sha256.h"
#include "net_eth.h"
#include "isp_tune.h"
#include "ota.h"
#include "ov5647_mode.h"
#include "recorder.h"
#include "segq.h"
#include "storage.h"
#include "timekeep.h"

#define SNAPSHOT_DEFAULT_QUALITY 80
#define LIST_MAX 100
#define LOG_CHUNK (8 * 1024)

static const char *TAG = "http_api";

static temperature_sensor_handle_t s_tsens;
static char s_token[sizeof(((dome_config_t *)0)->token)];

typedef esp_err_t (*handler_fn_t)(httpd_req_t *req);

/* ---- auth: optional shared token, set with /api/setup {"token": ...} ---- */

static bool token_matches(const char *got)
{
    size_t n = strlen(s_token);
    if (strlen(got) != n) {
        return false;
    }
    uint8_t diff = 0;
    for (size_t i = 0; i < n; i++) {
        diff |= (uint8_t)(got[i] ^ s_token[i]);
    }
    return diff == 0;
}

static volatile int64_t s_last_contact_us;

int64_t http_api_last_server_contact_us(void)
{
    return s_last_contact_us;
}

/* A web page on another site can make a browser send simple GETs and form POSTs to the dome
 * (request forgery: stop recording, set the clock or the token). Browsers mark such requests
 * with Origin or Sec-Fetch-Site; the server's clients send neither. */
static bool from_web_page(httpd_req_t *req)
{
    /* A page on a rebound DNS name reaches us as same-origin: accept only an address or
     * <name>.local as Host (what the server's clients use). */
    char host[80] = "";
    if (httpd_req_get_hdr_value_len(req, "Host") > 0) {
        if (httpd_req_get_hdr_value_str(req, "Host", host, sizeof(host)) != ESP_OK) {
            return true;
        }
        char *colon = strrchr(host, ':');
        if (colon && host[0] != '[') {
            *colon = 0;     /* port */
        }
        size_t n = strlen(host);
        bool ipv4 = n > 0 && strspn(host, "0123456789.") == n;
        bool local = n > 6 && strcasecmp(host + n - 6, ".local") == 0;
        if (!ipv4 && !local && host[0] != '[') {
            return true;
        }
    }
    char site[16] = "";
    if (httpd_req_get_hdr_value_len(req, "Origin") > 0) {
        return true;
    }
    if (httpd_req_get_hdr_value_len(req, "Sec-Fetch-Site") == 0) {
        return false;
    }
    if (httpd_req_get_hdr_value_str(req, "Sec-Fetch-Site", site, sizeof(site)) != ESP_OK) {
        return true;
    }
    return strcmp(site, "none") != 0 && strcmp(site, "same-origin") != 0;   /* "none": URL typed in */
}

static esp_err_t guarded_handler(httpd_req_t *req)
{
    if (from_web_page(req)) {
        ESP_LOGW(TAG, "rejected %s: request from a web page", req->uri);
        return httpd_resp_send_err(req, HTTPD_403_FORBIDDEN, "not from web pages");
    }
    if (s_token[0]) {
        char got[sizeof(s_token)] = "";
        if (httpd_req_get_hdr_value_str(req, "X-Dome-Token", got, sizeof(got)) != ESP_OK || !token_matches(got)) {
            ESP_LOGW(TAG, "rejected %s: missing or wrong X-Dome-Token", req->uri);
            httpd_resp_set_status(req, "401 Unauthorized");
            httpd_resp_set_type(req, "application/json");
            return httpd_resp_sendstr(req, "{\"error\":\"X-Dome-Token required\"}");
        }
    }
    s_last_contact_us = esp_timer_get_time();
    return ((handler_fn_t)req->user_ctx)(req);
}

/* ---- helpers ---- */

static esp_err_t send_json(httpd_req_t *req, cJSON *root)
{
    char *body = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (!body) {
        return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "json");
    }
    httpd_resp_set_type(req, "application/json");
    esp_err_t err = httpd_resp_sendstr(req, body);
    free(body);
    return err;
}

static int hex_val(char c)
{
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    if (c >= 'a' && c <= 'f') {
        return c - 'a' + 10;
    }
    if (c >= 'A' && c <= 'F') {
        return c - 'A' + 10;
    }
    return -1;
}

/* Reads ?key= into val, percent-decoded (httpd_query_key_value returns the raw bytes, and
 * clients encode e.g. the commas of a POSIX TZ rule as %2C). '+' is kept literally because
 * TZ rules such as "<+03>-3" contain it. 1 if present, 0 if absent, -1 if the query or the
 * value did not fit. */
static int query_key(httpd_req_t *req, const char *key, char *val, size_t len)
{
    char q[512];
    esp_err_t err = httpd_req_get_url_query_str(req, q, sizeof(q));
    if (err == ESP_OK) {
        err = httpd_query_key_value(q, key, val, len);
    }
    if (err != ESP_OK) {
        return err == ESP_ERR_HTTPD_RESULT_TRUNC ? -1 : 0;
    }
    char *out = val;
    for (const char *p = val; *p; p++) {
        int hi, lo;
        if (p[0] == '%' && (hi = hex_val(p[1])) >= 0 && (lo = hex_val(p[2])) >= 0) {
            *out++ = (char)(hi << 4 | lo);
            p += 2;
        } else {
            *out++ = *p;
        }
    }
    *out = 0;
    return 1;
}

/* Present and not truncated. */
static bool query(httpd_req_t *req, const char *key, char *val, size_t len)
{
    return query_key(req, key, val, len) == 1;
}

static bool query_float(httpd_req_t *req, const char *key, float *out, bool *bad)
{
    char val[16];
    int got = query_key(req, key, val, sizeof(val));
    if (got <= 0) {
        *bad |= got < 0;
        return false;
    }
    char *end = NULL;
    float f = strtof(val, &end);
    if (!val[0] || *end || !isfinite(f)) {
        *bad = true;
        return false;
    }
    *out = f;
    return true;
}

/* A whole number lo..hi in ?key=, else as query_float. */
static bool query_int(httpd_req_t *req, const char *key, int lo, int hi, int *out, bool *bad)
{
    float f;
    if (!query_float(req, key, &f, bad)) {
        return false;
    }
    if (f != floorf(f) || f < lo || f > hi) {
        *bad = true;
        return false;
    }
    *out = (int)f;
    return true;
}

/* A whole number 0..max in ?key=. Absent: false. Present but not one (or truncated): false and
 * *bad set. */
static bool query_uint(httpd_req_t *req, const char *key, uint32_t max, uint32_t *out, bool *bad)
{
    char val[16];
    int got = query_key(req, key, val, sizeof(val));
    if (got <= 0) {
        *bad |= got < 0;
        return false;
    }
    char *end = NULL;
    errno = 0;
    unsigned long v = strtoul(val, &end, 10);
    if (val[0] < '0' || val[0] > '9' || *end || errno || v > max) {
        *bad = true;
        return false;
    }
    *out = (uint32_t)v;
    return true;
}


static const char *reset_reason_str(void)
{
    switch (esp_reset_reason()) {
    case ESP_RST_POWERON: return "power_on";
    case ESP_RST_SW: return "software";
    case ESP_RST_PANIC: return "panic";
    case ESP_RST_INT_WDT: return "int_watchdog";
    case ESP_RST_TASK_WDT: return "task_watchdog";
    case ESP_RST_WDT: return "watchdog";
    case ESP_RST_BROWNOUT: return "brownout";
    case ESP_RST_EXT: return "external";
    default: return "other";
    }
}

static void add_camera(cJSON *root)
{
    camera_info_t cam;
    camera_get_info(&cam);
    cJSON *c = cJSON_AddObjectToObject(root, "camera");
    cJSON_AddBoolToObject(c, "ok", camera_ready());
    cJSON_AddNumberToObject(c, "exposure_us", cam.exposure_us);
    cJSON_AddNumberToObject(c, "gain", cam.gain_x16 / 16.0);
    cJSON_AddStringToObject(c, "bayer", ov5647_bayer_name(cam.bayer));
    cJSON_AddNumberToObject(c, "sensor_width", cam.width);
    cJSON_AddNumberToObject(c, "sensor_height", cam.height);
    cJSON_AddNumberToObject(c, "fps_mode", cam.fps);
}

/* ---- handlers ---- */

static esp_err_t status_handler(httpd_req_t *req)
{
    dome_config_t cfg;
    config_load(&cfg);
    char mac[18];
    net_eth_mac_str(mac, sizeof(mac));
    esp_netif_ip_info_t ip = {0};
    esp_netif_get_ip_info(net_eth_netif(), &ip);
    char ip_s[16];
    snprintf(ip_s, sizeof(ip_s), IPSTR, IP2STR(&ip.ip));

    cJSON *root = cJSON_CreateObject();
    /* The uid segments are named with; a changed one applies at the next start. */
    cJSON_AddStringToObject(root, "uid", segq_uid());
    if (strcmp(cfg.uid, segq_uid()) != 0) {
        cJSON_AddStringToObject(root, "uid_pending", cfg.uid);
    }
    cJSON_AddStringToObject(root, "fw", esp_app_get_description()->version);
    cJSON_AddStringToObject(root, "fw_built", esp_app_get_description()->date);
    cJSON_AddStringToObject(root, "fw_slot", ota_running_slot());
    cJSON_AddBoolToObject(root, "fw_pending_verify", ota_pending_verify());
    cJSON_AddBoolToObject(root, "auth_required", s_token[0] != 0);
    cJSON_AddNumberToObject(root, "uptime_s", (double)(esp_timer_get_time() / 1000000));
    cJSON_AddStringToObject(root, "reset_reason", reset_reason_str());
    cJSON_AddNumberToObject(root, "heap_free", heap_caps_get_free_size(MALLOC_CAP_INTERNAL));
    cJSON_AddNumberToObject(root, "psram_free", heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
    float temp = 0;
    if (s_tsens && temperature_sensor_get_celsius(s_tsens, &temp) == ESP_OK) {
        cJSON_AddNumberToObject(root, "chip_temp_c", temp);
    }
    cJSON_AddStringToObject(root, "mac", mac);
    cJSON_AddStringToObject(root, "ip", ip_s);

    cJSON *t = cJSON_AddObjectToObject(root, "time");
    cJSON_AddBoolToObject(t, "valid", timekeep_valid());
    int64_t now = timekeep_now_epoch_us();
    cJSON_AddNumberToObject(t, "epoch_ms", (double)(now / 1000));
    char local[20];
    timekeep_format_local(now, local, sizeof(local));
    cJSON_AddStringToObject(t, "local", local);
    cJSON_AddStringToObject(t, "tz", timekeep_tz());
    cJSON_AddStringToObject(t, "ntp", timekeep_ntp_server());
    timekeep_info_t ti;
    timekeep_get_info(&ti);
    cJSON_AddNumberToObject(t, "steps", ti.steps);
    cJSON_AddNumberToObject(t, "slews", ti.slews);
    cJSON_AddNumberToObject(t, "last_error_ms", (double)ti.last_error_us / 1000.0);
    cJSON_AddNumberToObject(t, "slew_remaining_ms", (double)ti.slew_remaining_us / 1000.0);
    cJSON_AddNumberToObject(t, "freq_ppm", (double)ti.freq_ppb / 1000.0);

    add_camera(root);

    recorder_stats_t rs;
    recorder_get_stats(&rs);
    cJSON *r = cJSON_AddObjectToObject(root, "recorder");
    cJSON_AddBoolToObject(r, "enabled", rs.enabled);
    cJSON_AddNumberToObject(r, "fps", rs.fps);
    cJSON_AddNumberToObject(r, "frames", (double)rs.frames);
    cJSON_AddNumberToObject(r, "encoded", (double)rs.encoded);
    cJSON_AddNumberToObject(r, "frame_gaps", rs.frame_gaps);
    cJSON_AddNumberToObject(r, "max_interval_ms", rs.max_interval_ms);
    cJSON_AddNumberToObject(r, "simd_rows", rs.simd_rows);
    cJSON_AddNumberToObject(r, "simd_bad", rs.simd_bad);
    cJSON_AddNumberToObject(r, "own_gather_us", rs.own_gather_us);
    cJSON_AddNumberToObject(r, "own_sharpen_us", rs.own_sharpen_us);
    cJSON_AddNumberToObject(r, "gather_us", rs.gather_us);
    cJSON_AddNumberToObject(r, "gather_max_us", rs.gather_max_us);
    cJSON_AddNumberToObject(r, "sharpen_us", rs.sharpen_us);
    cJSON_AddNumberToObject(r, "sharpen_max_us", rs.sharpen_max_us);
    cJSON_AddNumberToObject(r, "scale_us", rs.scale_us);
    cJSON_AddNumberToObject(r, "scale_max_us", rs.scale_max_us);
    cJSON_AddNumberToObject(r, "encode_us", rs.encode_us);
    cJSON_AddNumberToObject(r, "encode_max_us", rs.encode_max_us);
    cJSON_AddNumberToObject(r, "stream_us", rs.stream_us);
    cJSON_AddNumberToObject(r, "stream_max_us", rs.stream_max_us);
    cJSON_AddNumberToObject(r, "camera_timeouts", rs.camera_timeouts);
    cJSON_AddNumberToObject(r, "segments", rs.segments);
    cJSON_AddNumberToObject(r, "segment_errors", rs.segment_errors);
    cJSON_AddNumberToObject(r, "last_segment_bytes", rs.last_segment_bytes);
    cJSON_AddNumberToObject(r, "last_segment_frames", rs.last_segment_frames);
    cJSON_AddNumberToObject(r, "last_segment_ms", rs.last_segment_ms);
    cJSON_AddNumberToObject(r, "avg_kbps", rs.encoded ? rs.encoded_bytes * 8.0 / (rs.encoded / 10.0) / 1000.0 : 0);
    cJSON_AddNumberToObject(r, "last_frame_age_ms", rs.last_frame_age_ms);
    cJSON_AddNumberToObject(r, "last_segment_age_ms", rs.last_segment_age_ms);
    cJSON_AddNumberToObject(r, "partial_dropped", rs.partial_dropped);
    cJSON_AddNumberToObject(r, "fault_reboots", rs.fault_reboots);
    cJSON_AddBoolToObject(r, "camera_failed", rs.camera_failed);
    cJSON *lk = cJSON_AddObjectToObject(r, "lock");
    cJSON_AddBoolToObject(lk, "locked", rs.locked);
    cJSON_AddNumberToObject(lk, "phase_us", rs.lock_phase_us);
    cJSON_AddNumberToObject(lk, "trim_lines", rs.lock_lines_x100 / 100.0);
    cJSON_AddNumberToObject(lk, "vts", rs.lock_vts);
    cJSON_AddNumberToObject(lk, "vts_errors", rs.lock_vts_errors);

    segq_stats_t qs;
    segq_get_stats(&qs);
    cJSON *q = cJSON_AddObjectToObject(root, "queue");
    cJSON_AddNumberToObject(q, "ram_count", qs.ram_count);
    cJSON_AddNumberToObject(q, "ram_bytes", qs.ram_bytes);
    cJSON_AddNumberToObject(q, "ram_unnamed", qs.ram_unnamed);
    cJSON_AddNumberToObject(q, "sd_count", qs.sd_count);
    cJSON_AddBoolToObject(q, "sd_count_ready", qs.sd_count_ready);
    cJSON_AddNumberToObject(q, "sd_unsync", qs.sd_unsync);
    cJSON_AddNumberToObject(q, "sd_unsync_pending", qs.sd_unsync_pending);
    cJSON_AddNumberToObject(q, "sd_corrupt", qs.sd_corrupt);
    cJSON_AddNumberToObject(q, "tmp_recovered", qs.tmp_recovered);
    cJSON_AddNumberToObject(q, "sd_remounts", qs.sd_remounts);
    cJSON_AddBoolToObject(q, "disk_full_other_data", qs.disk_full_other_data);
    cJSON_AddBoolToObject(q, "backlog", qs.backlog);
    cJSON_AddNumberToObject(q, "pushed", qs.pushed);
    cJSON_AddNumberToObject(q, "delivered", qs.delivered);
    cJSON_AddNumberToObject(q, "delivered_ram", qs.delivered_ram);
    cJSON_AddNumberToObject(q, "spilled", qs.spilled);
    cJSON_AddNumberToObject(q, "dropped_disk_full", qs.dropped_disk_full);
    cJSON_AddNumberToObject(q, "dropped_no_space", qs.dropped_no_space);
    cJSON_AddNumberToObject(q, "dropped_handoff", qs.dropped_handoff);
    cJSON_AddNumberToObject(q, "sd_errors", qs.sd_errors);
    cJSON_AddNumberToObject(q, "ram_damaged", qs.ram_damaged);
    cJSON_AddStringToObject(q, "newest", qs.newest);

    storage_info_t sd;
    storage_get_info_cached(&sd);   /* status must not wait behind a segment write */
    cJSON *s = cJSON_AddObjectToObject(root, "sd");
    cJSON_AddBoolToObject(s, "mounted", sd.mounted);
    /* Updates never wait for the card, so the server has to see a dome that has no backup. */
    bool expected = storage_card_expected();
    cJSON_AddBoolToObject(s, "expected", expected);
    cJSON_AddStringToObject(s, "health", !sd.mounted ? (expected ? "missing" : "none") :
                            qs.sd_check == SEGQ_SD_OK ? "ok" : qs.sd_check == SEGQ_SD_FAILING ? "failing" : "checking");
    cJSON_AddNumberToObject(s, "total_mb", (double)(sd.total_bytes / (1024 * 1024)));
    cJSON_AddNumberToObject(s, "free_mb", (double)(sd.free_bytes / (1024 * 1024)));
    /* Tuning is per dome and survives updates: the server should see which domes differ. */
    bool isp_applied, isp_custom, isp_stored;
    isp_tune_state(&isp_applied, &isp_custom, &isp_stored);
    cJSON *isp = cJSON_AddObjectToObject(root, "isp");
    cJSON_AddBoolToObject(isp, "applied", isp_applied);
    cJSON_AddBoolToObject(isp, "custom", isp_custom);
    cJSON_AddBoolToObject(isp, "stored", isp_stored);
    return send_json(req, root);
}

static esp_err_t send_jpeg(const uint8_t *jpg, size_t len, void *ctx)
{
    httpd_req_t *req = ctx;
    httpd_resp_set_type(req, "image/jpeg");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, (const char *)jpg, len);
}

static esp_err_t snapshot_handler(httpd_req_t *req)
{
    char val[8];
    int quality = SNAPSHOT_DEFAULT_QUALITY;
    if (query(req, "q", val, sizeof(val))) {
        int q = atoi(val);
        if (q >= 1 && q <= 100) {
            quality = q;
        }
    }
    bool full = query(req, "full", val, sizeof(val)) && atoi(val) == 1;
    if (recorder_snapshot(full, quality, send_jpeg, req) != ESP_OK) {
        return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "capture failed");
    }
    return ESP_OK;
}

static esp_err_t camera_handler(httpd_req_t *req)
{
    dome_config_t cfg;
    config_load(&cfg);
    bool changed = false, restart_required = false;

    /* All values are checked before any is applied: a typo must not leave black video stored. */
    bool bad = false;
    uint32_t exposure_us, bayer;
    float gain;
    bool set_exposure = query_uint(req, "exposure_us", 1000000, &exposure_us, &bad);
    bool set_gain = query_float(req, "gain", &gain, &bad);
    bool set_bayer = query_uint(req, "bayer", ESP_CAM_SENSOR_BAYER_BGGR, &bayer, &bad);
    if (bad || (set_exposure && exposure_us == 0) || (set_gain && (gain < 1.0f || gain > 64.0f))) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST,
                                   "exposure_us: whole microseconds 1..1000000; gain: 1..64; bayer: 0..3");
    }
    if (set_exposure) {
        if (camera_set_exposure_us(exposure_us) != ESP_OK) {
            return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "exposure failed");
        }
        changed = true;
    }
    if (set_gain) {
        if (camera_set_gain_x16((uint32_t)(gain * 16 + 0.5f)) != ESP_OK) {
            return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "gain failed");
        }
        changed = true;
    }
    if (set_bayer) {
        cfg.bayer = (uint8_t)bayer;
        changed = restart_required = true;
    }
    if (changed) {
        camera_info_t cam;
        camera_get_info(&cam);
        /* Only what was just set: a camera that never started reports 0 for the rest. */
        if (set_exposure) {
            cfg.exposure_us = cam.exposure_us;
        }
        if (set_gain) {
            cfg.gain_x16 = cam.gain_x16;
        }
        if (config_save(&cfg) != ESP_OK) {
            return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "save failed");
        }
    }
    cJSON *root = cJSON_CreateObject();
    add_camera(root);
    cJSON_AddBoolToObject(root, "restart_required", restart_required);
    return send_json(req, root);
}

static esp_err_t record_handler(httpd_req_t *req)
{
    bool bad = false;
    uint32_t on;
    if (query_uint(req, "enable", 1, &on, &bad)) {
        recorder_set_enabled(on);
        ESP_LOGI(TAG, "recording %s by API", on ? "started" : "stopped");
    }
    if (bad) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "enable must be 0 or 1");
    }
    recorder_stats_t rs;
    recorder_get_stats(&rs);
    cJSON *root = cJSON_CreateObject();
    cJSON_AddBoolToObject(root, "enabled", rs.enabled);
    return send_json(req, root);
}

static esp_err_t time_handler(httpd_req_t *req)
{
    char val[160];      /* raw query value: each encoded ',' of a TZ rule takes 3 bytes */
    if (query(req, "epoch_ms", val, sizeof(val))) {
        char *end = NULL;
        long long ms = strtoll(val, &end, 10);
        if (!val[0] || *end || timekeep_set_epoch_ms(ms) != ESP_OK) {
            return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "bad epoch_ms");
        }
    }
    /* Relative correction measured by the server: immune to the request waiting in a queue. */
    bool adjusted = false;
    long long adj = 0;
    if (query(req, "adjust_us", val, sizeof(val))) {
        char *end = NULL;
        adj = strtoll(val, &end, 10);
        if (!val[0] || *end || timekeep_adjust_us(adj) != ESP_OK) {
            return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "bad adjust_us (or clock not set)");
        }
        adjusted = true;
    }
    if (query(req, "tz", val, sizeof(val)) && timekeep_set_tz(val) != ESP_OK) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "bad tz");
    }
    if (query(req, "ntp", val, sizeof(val)) && timekeep_set_ntp_server(val) != ESP_OK) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "bad ntp");
    }
    cJSON *root = cJSON_CreateObject();
    int64_t now = timekeep_now_epoch_us();
    char local[20];
    timekeep_format_local(now, local, sizeof(local));
    cJSON_AddBoolToObject(root, "valid", timekeep_valid());
    cJSON_AddNumberToObject(root, "epoch_ms", (double)(now / 1000));
    cJSON_AddNumberToObject(root, "epoch_us", (double)now);     /* exact in a double until year 2255 */
    cJSON_AddStringToObject(root, "local", local);
    cJSON_AddStringToObject(root, "tz", timekeep_tz());
    cJSON_AddStringToObject(root, "ntp", timekeep_ntp_server());
    if (adjusted) {
        cJSON_AddNumberToObject(root, "adjusted_us", (double)adj);
    }
    return send_json(req, root);
}

static esp_err_t config_handler(httpd_req_t *req)
{
    char val[32];
    dome_config_t cfg;
    config_load(&cfg);
    bool restart_required = false;
    if (query(req, "uid", val, sizeof(val))) {
        if (!val[0]) {
            return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "uid: 1 to 31 characters");
        }
        for (const char *p = val; *p; p++) {
            if (!((*p >= 'a' && *p <= 'z') || (*p >= '0' && *p <= '9') || *p == '-')) {
                return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "uid: a-z 0-9 - only");
            }
        }
        strlcpy(cfg.uid, val, sizeof(cfg.uid));
        if (config_save(&cfg) != ESP_OK) {
            return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "save failed");
        }
        restart_required = true;
    }
    cJSON *root = cJSON_CreateObject();
    cJSON_AddStringToObject(root, "uid", cfg.uid);
    cJSON_AddBoolToObject(root, "restart_required", restart_required);
    return send_json(req, root);
}

/*
 * POST /api/setup {"timezone":"EST5EDT,M3.2.0,M11.1.0","ntp_server":"192.168.4.1","uid":"d1234"}
 * Server-side onboarding, the equivalent of the Pi's :8080 /setup. All fields optional.
 */
static esp_err_t setup_handler(httpd_req_t *req)
{
    char body[512];
    int len = req->content_len < sizeof(body) - 1 ? req->content_len : sizeof(body) - 1;
    int got = 0;
    while (got < len) {
        int n = httpd_req_recv(req, body + got, len - got);
        if (n <= 0) {
            return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "body read failed");
        }
        got += n;
    }
    body[got] = 0;
    cJSON *in = cJSON_Parse(body);
    if (!in) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "invalid JSON");
    }

    esp_err_t err = ESP_OK;
    bool restart_required = false;
    const cJSON *tz = cJSON_GetObjectItem(in, "timezone");
    const cJSON *ntp = cJSON_GetObjectItem(in, "ntp_server");
    const cJSON *uid = cJSON_GetObjectItem(in, "uid");
    const cJSON *token = cJSON_GetObjectItem(in, "token");
    if (cJSON_IsString(tz)) {
        err = timekeep_set_tz(tz->valuestring);
    }
    if (err == ESP_OK && cJSON_IsString(ntp)) {
        err = timekeep_set_ntp_server(ntp->valuestring);
    }
    dome_config_t cfg;
    config_load(&cfg);
    if (err == ESP_OK && cJSON_IsString(uid) && strcmp(uid->valuestring, cfg.uid) != 0) {
        if (!uid->valuestring[0] || strlen(uid->valuestring) >= sizeof(cfg.uid) || strspn(uid->valuestring, "abcdefghijklmnopqrstuvwxyz0123456789-") != strlen(uid->valuestring)) {
            err = ESP_ERR_INVALID_ARG;
        } else {
            strlcpy(cfg.uid, uid->valuestring, sizeof(cfg.uid));
            err = config_save(&cfg);
            restart_required = true;
        }
    }
    /* Token: 16-64 chars, takes effect immediately ("" turns auth off). Needs the old token if one is set. */
    if (err == ESP_OK && cJSON_IsString(token)) {
        /* Printable ASCII without space, quotes or backslash: what a header and the server's
         * env file carry unchanged (httpd drops leading spaces; systemd strips quotes). */
        size_t tl = strlen(token->valuestring);
        bool chars_ok = true;
        for (const char *c = token->valuestring; *c; c++) {
            chars_ok &= *c > ' ' && *c <= '~' && *c != '"' && *c != '\'' && *c != '\\';
        }
        if (tl != 0 && (tl < 16 || tl >= sizeof(cfg.token) || !chars_ok)) {
            err = ESP_ERR_INVALID_ARG;
        } else {
            strlcpy(cfg.token, token->valuestring, sizeof(cfg.token));
            err = config_save(&cfg);
            if (err == ESP_OK) {
                strlcpy(s_token, cfg.token, sizeof(s_token));
                ESP_LOGI(TAG, "API token %s", s_token[0] ? "set" : "cleared");
            }
        }
    }
    cJSON_Delete(in);
    if (err != ESP_OK) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, esp_err_to_name(err));
    }

    char mac[18];
    net_eth_mac_str(mac, sizeof(mac));
    cJSON *root = cJSON_CreateObject();
    cJSON_AddStringToObject(root, "device_uid", cfg.uid);
    cJSON_AddStringToObject(root, "mac", mac);
    cJSON_AddStringToObject(root, "timezone", timekeep_tz());
    cJSON_AddStringToObject(root, "ntp_server", timekeep_ntp_server());
    cJSON_AddBoolToObject(root, "auth_required", s_token[0] != 0);
    cJSON_AddBoolToObject(root, "restart_required", restart_required);
    return send_json(req, root);
}

static esp_err_t send_busy(httpd_req_t *req)
{
    httpd_resp_set_status(req, "503 Service Unavailable");
    httpd_resp_set_hdr(req, "Retry-After", "10");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_sendstr(req, "{\"error\":\"SD busy or failing, retry\"}");
}

/* where=ram|sd|unsync, after=<name> continues a listing (oldest first). */
static esp_err_t segments_handler(httpd_req_t *req)
{
    char val[8], after[SEGQ_NAME_MAX] = "";
    segq_where_t where = SEGQ_WHERE_RAM;
    if (query(req, "where", val, sizeof(val))) {
        where = strcmp(val, "sd") == 0 ? SEGQ_WHERE_SD : strcmp(val, "unsync") == 0 ? SEGQ_WHERE_UNSYNC : SEGQ_WHERE_RAM;
    }
    query(req, "after", after, sizeof(after));
    int limit = 20;
    if (query(req, "limit", val, sizeof(val))) {
        limit = atoi(val);
        if (limit < 1 || limit > LIST_MAX) {
            limit = 20;
        }
    }
    segq_item_t *items = heap_caps_calloc(limit, sizeof(segq_item_t), MALLOC_CAP_SPIRAM);
    if (!items) {
        return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "no memory");
    }
    int n = segq_list(items, limit, where, after);
    if (n < 0) {
        free(items);
        return send_busy(req);
    }

    segq_stats_t qs;
    segq_get_stats(&qs);
    cJSON *root = cJSON_CreateObject();
    cJSON_AddStringToObject(root, "uid", segq_uid());
    cJSON_AddBoolToObject(root, "time_valid", timekeep_valid());
    cJSON_AddNumberToObject(root, "ram_count", qs.ram_count);
    cJSON_AddNumberToObject(root, "sd_count", qs.sd_count);
    cJSON_AddNumberToObject(root, "sd_unsync", qs.sd_unsync);
    cJSON *arr = cJSON_AddArrayToObject(root, "items");
    for (int i = 0; i < n; i++) {
        cJSON *it = cJSON_CreateObject();
        cJSON_AddStringToObject(it, "name", items[i].name);
        cJSON_AddNumberToObject(it, "size", items[i].size);
        cJSON_AddStringToObject(it, "where", !items[i].on_sd ? "ram" : where == SEGQ_WHERE_UNSYNC ? "unsync" : "sd");
        cJSON_AddItemToArray(arr, it);
    }
    free(items);
    return send_json(req, root);
}

static esp_err_t segment_get_handler(httpd_req_t *req)
{
    char name[SEGQ_NAME_MAX];
    if (!query(req, "name", name, sizeof(name))) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "name required");
    }
    uint8_t *data = NULL;
    size_t len = 0;
    esp_err_t err = segq_read(name, &data, &len);
    if (err == ESP_ERR_NOT_FOUND || err == ESP_ERR_INVALID_ARG) {
        return httpd_resp_send_err(req, HTTPD_404_NOT_FOUND, "no such segment");
    }
    if (err != ESP_OK) {
        return send_busy(req);      /* SD read error, damaged file (moved aside, then gone) or no memory: retry later */
    }

    uint8_t hash[32];
    mbedtls_sha256(data, len, hash, 0);
    char hex[65];
    for (int i = 0; i < 32; i++) {
        sprintf(hex + i * 2, "%02x", hash[i]);
    }
    httpd_resp_set_type(req, "video/mp4");
    httpd_resp_set_hdr(req, "X-SHA256", hex);
    err = httpd_resp_send(req, (const char *)data, len);
    free(data);
    return err;
}

static esp_err_t segment_delete_handler(httpd_req_t *req)
{
    char name[SEGQ_NAME_MAX];
    if (!query(req, "name", name, sizeof(name))) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "name required");
    }
    /* size = what the server stored; a different file under the same name is refused */
    bool bad = false;
    uint32_t size = 0;
    if (!query_uint(req, "size", UINT32_MAX, &size, &bad) || size == 0) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "size required: the stored size in bytes");
    }
    esp_err_t err = segq_delete(name, size);
    if (err == ESP_ERR_INVALID_SIZE) {
        httpd_resp_set_status(req, "409 Conflict");
        httpd_resp_set_type(req, "application/json");
        return httpd_resp_sendstr(req, "{\"error\":\"size mismatch, not deleted\"}");
    }
    if (err == ESP_FAIL || err == ESP_ERR_TIMEOUT) {
        return send_busy(req);
    }
    if (err != ESP_OK) {
        return httpd_resp_send_err(req, HTTPD_404_NOT_FOUND, "no such segment");
    }
    return httpd_resp_sendstr(req, "{\"deleted\":true}");
}

static esp_err_t logs_handler(httpd_req_t *req)
{
    char val[24];
    uint64_t since = query(req, "since", val, sizeof(val)) ? strtoull(val, NULL, 10) : 0;
    char *buf = heap_caps_malloc(LOG_CHUNK, MALLOC_CAP_SPIRAM);
    if (!buf) {
        return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "no memory");
    }
    uint64_t next = 0;
    size_t n = logbuf_read(since, buf, LOG_CHUNK, &next);
    char next_s[24];
    snprintf(next_s, sizeof(next_s), "%" PRIu64, next);
    httpd_resp_set_type(req, "text/plain");
    httpd_resp_set_hdr(req, "X-Log-Next", next_s);
    esp_err_t err = httpd_resp_send(req, buf, n);
    free(buf);
    return err;
}

static esp_err_t loglevel_handler(httpd_req_t *req)
{
    char tag[32] = "*", level[12] = "";
    query(req, "tag", tag, sizeof(tag));
    if (!query(req, "level", level, sizeof(level))) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "level required");
    }
    static const char *names[] = {"none", "error", "warn", "info", "debug", "verbose"};
    for (int i = 0; i < 6; i++) {
        if (strcmp(level, names[i]) == 0) {
            esp_log_level_set(tag, (esp_log_level_t)i);
            return httpd_resp_sendstr(req, "{\"ok\":true}");
        }
    }
    return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "level: none|error|warn|info|debug|verbose");
}

static int reg16(uint16_t hi_reg, uint8_t hi_mask)
{
    uint8_t hi = 0, lo = 0;
    camera_read_reg(hi_reg, &hi);
    camera_read_reg(hi_reg + 1, &lo);
    return ((hi & hi_mask) << 8) | lo;
}

/* A number in ?key=: true if present and valid; sets *bad if present but not a number, or too long. */
/* GET /api/isp[?denoise=&sharpen=&sharpen_floor=&demosaic=&color_matrix=&gamma=&contrast=&brightness=
 * &white_point=&lsc=&lsc_tl=&lsc_tr=&lsc_bl=&lsc_br=&edge_sharpen=][&defaults=1]: image tuning, applied live and stored (see isp_tune.h for the
 * ranges). defaults=1 starts from the defaults; the defaults themselves are not stored, so the
 * dome follows them in later firmware. */
static esp_err_t isp_handler(httpd_req_t *req)
{
    isp_tune_t t;
    isp_tune_get(&t);
    char val[8];
    if (query(req, "defaults", val, sizeof(val)) && atoi(val) == 1) {
        isp_tune_defaults(&t);
    }
    bool bad = false;
    int n;
    if (query_int(req, "denoise", 0, 255, &n, &bad)) {
        t.denoise = (uint8_t)n;
    }
    query_float(req, "sharpen", &t.sharpen, &bad);
    if (query_int(req, "sharpen_floor", 0, 255, &n, &bad)) {
        t.sharpen_floor = (uint8_t)n;
    }
    query_float(req, "demosaic", &t.demosaic, &bad);
    query_float(req, "color_matrix", &t.color_matrix, &bad);
    query_float(req, "gamma", &t.gamma, &bad);
    if (query_int(req, "contrast", 0, 255, &n, &bad)) {
        t.contrast = (uint8_t)n;
    }
    if (query_int(req, "brightness", -127, 127, &n, &bad)) {
        t.brightness = (int8_t)n;
    }
    if (query_int(req, "white_point", 0, 255, &n, &bad)) {
        t.white_point = (uint8_t)n;
    }
    if (query_int(req, "lsc", 0, 255, &n, &bad)) {
        t.lsc = (uint8_t)n;
    }
    if (query_int(req, "lsc_tl", 0, 255, &n, &bad)) {
        t.lsc_tl = (uint8_t)n;
    }
    if (query_int(req, "lsc_tr", 0, 255, &n, &bad)) {
        t.lsc_tr = (uint8_t)n;
    }
    if (query_int(req, "lsc_bl", 0, 255, &n, &bad)) {
        t.lsc_bl = (uint8_t)n;
    }
    if (query_int(req, "lsc_br", 0, 255, &n, &bad)) {
        t.lsc_br = (uint8_t)n;
    }
    if (query_int(req, "edge_sharpen", 0, 255, &n, &bad)) {
        t.edge_sharpen = (uint8_t)n;
    }
    if (bad) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "values must be numbers in range (whole numbers "
                                   "for denoise, sharpen_floor, contrast, brightness, white_point, lsc)");
    }
    isp_tune_t cur;
    isp_tune_get(&cur);
    bool applied, custom, stored;
    isp_tune_state(&applied, &custom, &stored);
    /* Any change, or the same values again after a failed apply or store: that retries it. */
    if (httpd_req_get_url_query_len(req) > 0 && (!isp_tune_same(&t, &cur) || !applied || !stored)) {
        esp_err_t err = isp_tune_set(&t);
        if (err == ESP_ERR_INVALID_ARG) {
            return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "value out of range");
        }
        /* ESP_FAIL (the ISP refused) and INVALID_STATE (no camera) applied nothing; any other
         * error is from NVS, after the values were applied. */
        bool not_stored = err != ESP_OK && err != ESP_FAIL && err != ESP_ERR_INVALID_STATE;
        if (not_stored) {
            ESP_LOGE(TAG, "image tuning changed by API but not stored");
            return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR,
                                       "applied, but not stored: the dome returns to the stored tuning at restart");
        }
        if (err != ESP_OK) {
            return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, esp_err_to_name(err));
        }
        ESP_LOGI(TAG, "image tuning changed by API");
    }
    isp_tune_get(&t);
    cJSON *root = cJSON_CreateObject();
    cJSON_AddNumberToObject(root, "denoise", t.denoise);
    cJSON_AddNumberToObject(root, "sharpen", t.sharpen);
    cJSON_AddNumberToObject(root, "sharpen_floor", t.sharpen_floor);
    cJSON_AddNumberToObject(root, "demosaic", t.demosaic);
    cJSON_AddNumberToObject(root, "color_matrix", t.color_matrix);
    cJSON_AddNumberToObject(root, "gamma", t.gamma);
    cJSON_AddNumberToObject(root, "contrast", t.contrast);
    cJSON_AddNumberToObject(root, "brightness", t.brightness);
    cJSON_AddNumberToObject(root, "white_point", t.white_point);
    cJSON_AddNumberToObject(root, "lsc", t.lsc);
    cJSON_AddNumberToObject(root, "lsc_tl", t.lsc_tl);
    cJSON_AddNumberToObject(root, "lsc_tr", t.lsc_tr);
    cJSON_AddNumberToObject(root, "lsc_bl", t.lsc_bl);
    cJSON_AddNumberToObject(root, "lsc_br", t.lsc_br);
    cJSON_AddNumberToObject(root, "edge_sharpen", t.edge_sharpen);
    isp_tune_state(&applied, &custom, &stored);
    cJSON_AddBoolToObject(root, "applied", applied);
    cJSON_AddBoolToObject(root, "custom", custom);
    cJSON_AddBoolToObject(root, "stored", stored);
    return send_json(req, root);
}

/* GET /api/rec_tune[?sharp=&tf_share=&tf_thresh=&tf_pix=&stream_q=]: recorder tuning for trials, applied live and NOT stored (a
 * restart returns to the built-in values). sharp: sharpening in percent 0..300 (built-in 150); see recorder.h for the rest. */
static esp_err_t rec_tune_handler(httpd_req_t *req)
{
    int share, thresh, pix, q, n;
    bool bad = false;
    recorder_get_tune(&share, &thresh, &pix, &q);
    if (query_int(req, "sharp", 0, 300, &n, &bad)) {
        isp_tune_set_rec_sharp(n);
    }
    if (query_int(req, "tf_share", 4, 64, &n, &bad)) {
        share = n;
    }
    if (query_int(req, "tf_thresh", 2, 30, &n, &bad)) {
        thresh = n;
    }
    if (query_int(req, "tf_pix", 8, 64, &n, &bad)) {
        pix = n;
    }
    if (query_int(req, "stream_q", 30, 95, &n, &bad)) {
        q = n;
    }
    if (bad) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "values must be whole numbers in range");
    }
    recorder_set_tune(share, thresh, pix, q);
    cJSON *root = cJSON_CreateObject();
    cJSON_AddNumberToObject(root, "sharp", isp_tune_rec_sharp());
    cJSON_AddNumberToObject(root, "tf_share", share);
    cJSON_AddNumberToObject(root, "tf_thresh", thresh);
    cJSON_AddNumberToObject(root, "tf_pix", pix);
    cJSON_AddNumberToObject(root, "stream_q", q);
    return send_json(req, root);
}

static esp_err_t sensor_handler(httpd_req_t *req)
{
    uint8_t aec_ctrl = 0, e0 = 0, e1 = 0, e2 = 0;
    camera_read_reg(0x3503, &aec_ctrl);
    camera_read_reg(0x3500, &e0);
    camera_read_reg(0x3501, &e1);
    camera_read_reg(0x3502, &e2);

    cJSON *root = cJSON_CreateObject();
    cJSON_AddBoolToObject(root, "aec_manual", aec_ctrl & 0x01);
    cJSON_AddBoolToObject(root, "agc_manual", aec_ctrl & 0x02);
    cJSON_AddNumberToObject(root, "exposure_lines", (((e0 & 0x0f) << 16) | (e1 << 8) | e2) >> 4);
    cJSON_AddNumberToObject(root, "gain", reg16(0x350a, 0x03) / 16.0);
    cJSON_AddNumberToObject(root, "vts", reg16(0x380e, 0xff));
    cJSON_AddNumberToObject(root, "hts", reg16(0x380c, 0xff));
    return send_json(req, root);
}

static esp_err_t reg_handler(httpd_req_t *req)
{
    char addr_s[12], val_s[12];
    if (!query(req, "addr", addr_s, sizeof(addr_s))) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "addr required");
    }
    uint16_t addr = (uint16_t)strtol(addr_s, NULL, 0);
    bool write = query(req, "val", val_s, sizeof(val_s));
    if (write && (addr == 0x380e || addr == 0x380f)) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "frame length belongs to the frame-rate lock");
    }
    if (write && camera_write_reg(addr, (uint8_t)strtol(val_s, NULL, 0)) != ESP_OK) {
        return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "write failed");
    }
    uint8_t val = 0;
    if (camera_read_reg(addr, &val) != ESP_OK) {
        return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "read failed");
    }
    char body[48];
    snprintf(body, sizeof(body), "{\"addr\":\"0x%04x\",\"val\":\"0x%02x\"}", addr, val);
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_sendstr(req, body);
}

static void reboot_task(void *arg)
{
    vTaskDelay(pdMS_TO_TICKS(300));     /* let the HTTP response go out */
    segq_prepare_restart(10000);        /* keep the RAM queue across the restart */
    esp_restart();
}

#if P4DOME_FAULT_disk
/* Test build only: GET /api/debug/fill?mb=N writes N MB to /sdcard/p4dome/filler_*.bin (mb=0 deletes them),
 * to push the card past the disk guard threshold. */
static esp_err_t debug_fill_handler(httpd_req_t *req)
{
    char val[12];
    long mb = query(req, "mb", val, sizeof(val)) ? strtol(val, NULL, 10) : 0;
    char path[64];
    for (int i = 0; i < 16; i++) {
        snprintf(path, sizeof(path), STORAGE_MOUNT_POINT "/p4dome/filler_%d.bin", i);
        unlink(path);
    }
    long wrote = 0;
    char *buf = mb > 0 ? heap_caps_aligned_calloc(128, 1, 1024 * 1024, MALLOC_CAP_SPIRAM) : NULL;
    /* 1 GB per file: FAT32 files stop at 4 GB */
    for (int i = 0; buf && i < 16 && wrote < mb; i++) {
        snprintf(path, sizeof(path), STORAGE_MOUNT_POINT "/p4dome/filler_%d.bin", i);
        FILE *f = fopen(path, "wb");
        bool full = !f;
        for (long n = 0; f && n < 1024 && wrote < mb; n++, wrote++) {
            if (fwrite(buf, 1, 1024 * 1024, f) != 1024 * 1024) {
                full = true;
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(20));     /* let the queue worker (lower priority, same core) at the card */
        }
        if (f) {
            fclose(f);
        }
        if (full) {
            break;
        }
    }
    free(buf);
    char body[64];
    snprintf(body, sizeof(body), "{\"filler_mb\":%ld}", wrote);
    return httpd_resp_sendstr(req, body);
}
void segq_debug_set_guard(int high_pct, int low_pct);

/* Test build only: GET /api/debug/guard?high=&low= moves the disk guard thresholds (percent used). */
static esp_err_t debug_guard_handler(httpd_req_t *req)
{
    char hi[8] = "85", lo[8] = "75";
    query(req, "high", hi, sizeof(hi));
    query(req, "low", lo, sizeof(lo));
    segq_debug_set_guard(atoi(hi), atoi(lo));
    char body[64];
    snprintf(body, sizeof(body), "{\"high\":%d,\"low\":%d}", atoi(hi), atoi(lo));
    return httpd_resp_sendstr(req, body);
}
#endif

static esp_err_t reboot_handler(httpd_req_t *req)
{
    httpd_resp_sendstr(req, "{\"rebooting\":true}");
    xTaskCreate(reboot_task, "reboot", 6144, NULL, 5, NULL);
    return ESP_OK;
}

/* No Nagle: a short reply (/api/time) otherwise goes out in two packets and the second waits for
 * the client's delayed ACK, about 40 ms after the clock was read, which skews the server's clock
 * measurement by half that and made it reject its own probes. */
static esp_err_t on_open(httpd_handle_t hd, int fd)
{
    int one = 1;
    if (setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one)) != 0) {
        ESP_LOGW(TAG, "TCP_NODELAY not set on fd %d", fd);
    }
    return ESP_OK;
}

/* The MJPEG stream (port 8081); P4DOME_STREAM=0 compiles it out. It costs the recorder about 15 ms per streamed frame
 * (REC_STREAM_EVERY in recorder.h), so check fps and the 10 s file spacing under motion after changing it. */
#ifndef P4DOME_STREAM
#define P4DOME_STREAM 1
#endif
#if P4DOME_STREAM
/* ---- MJPEG stream: GET /stream.mjpg on its own server (port 8081) ----
 * Its own httpd so a long-lived stream never blocks the port-80 API (segment pulls, OTA). The httpd task
 * serves one request at a time, so each client is handed to a task of its own (async handler). */
#define STREAM_PORT 8081
#define STREAM_MAX_CLIENTS 2
#define STREAM_IDLE_MS 5000     /* no new frame for this long: end the stream, the client reconnects */

static int s_stream_clients;

/* Header or ?token= : players such as VLC and browsers cannot set X-Dome-Token. */
static bool stream_token_ok(httpd_req_t *req)
{
    if (!s_token[0]) {
        return true;
    }
    char got[sizeof(s_token)] = "";
    if (httpd_req_get_hdr_value_str(req, "X-Dome-Token", got, sizeof(got)) == ESP_OK && token_matches(got)) {
        return true;
    }
    got[0] = 0;
    return query_key(req, "token", got, sizeof(got)) == 1 && token_matches(got);
}

static void stream_task(void *arg)
{
    httpd_req_t *req = arg;
    uint8_t *buf = heap_caps_malloc(REC_STREAM_JPEG_CAP, MALLOC_CAP_SPIRAM);
    uint32_t seq = 0;
    if (buf && recorder_stream_acquire(&seq) == ESP_OK) {
        httpd_resp_set_type(req, "multipart/x-mixed-replace;boundary=frame");
        httpd_resp_set_hdr(req, "Cache-Control", "no-store");
        ESP_LOGI(TAG, "stream client connected");
        while (true) {
            size_t len = recorder_stream_next(buf, REC_STREAM_JPEG_CAP, &seq, STREAM_IDLE_MS);
            if (!len) {
                break;
            }
            char head[96];
            int n = snprintf(head, sizeof(head), "--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n",
                             (unsigned)len);
            if (httpd_resp_send_chunk(req, head, n) != ESP_OK ||
                httpd_resp_send_chunk(req, (const char *)buf, len) != ESP_OK ||
                httpd_resp_send_chunk(req, "\r\n", 2) != ESP_OK) {
                break;      /* client gone or too slow (send timeout) */
            }
        }
        recorder_stream_release();
        ESP_LOGI(TAG, "stream client left");
    } else {
        httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "stream unavailable");
    }
    free(buf);
    httpd_req_async_handler_complete(req);
    __atomic_sub_fetch(&s_stream_clients, 1, __ATOMIC_RELAXED);
    vTaskDelete(NULL);
}

static esp_err_t stream_handler(httpd_req_t *req)
{
    if (from_web_page(req)) {
        ESP_LOGW(TAG, "rejected %s: request from a web page", req->uri);
        return httpd_resp_send_err(req, HTTPD_403_FORBIDDEN, "not from web pages");
    }
    if (!stream_token_ok(req)) {
        ESP_LOGW(TAG, "rejected stream: missing or wrong token");
        httpd_resp_set_status(req, "401 Unauthorized");
        httpd_resp_set_type(req, "application/json");
        return httpd_resp_sendstr(req, "{\"error\":\"token required\"}");
    }
    if (__atomic_add_fetch(&s_stream_clients, 1, __ATOMIC_RELAXED) > STREAM_MAX_CLIENTS) {
        __atomic_sub_fetch(&s_stream_clients, 1, __ATOMIC_RELAXED);
        httpd_resp_set_status(req, "503 Service Unavailable");
        return httpd_resp_sendstr(req, "too many stream clients");
    }
    httpd_req_t *copy = NULL;
    if (httpd_req_async_handler_begin(req, &copy) != ESP_OK ||
        xTaskCreatePinnedToCore(stream_task, "mjpeg", 6144, copy, 4, NULL, 0) != pdPASS) {
        if (copy) {
            httpd_req_async_handler_complete(copy);
        }
        __atomic_sub_fetch(&s_stream_clients, 1, __ATOMIC_RELAXED);
        return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "stream unavailable");
    }
    return ESP_OK;
}

static esp_err_t stream_start(void)
{
    httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
    cfg.server_port = STREAM_PORT;
    cfg.ctrl_port = ESP_HTTPD_DEF_CTRL_PORT + 1;
    cfg.stack_size = 6144;
    cfg.max_uri_handlers = 2;
    cfg.max_open_sockets = STREAM_MAX_CLIENTS + 1;     /* one spare to answer a third client with 503 */
    cfg.lru_purge_enable = false;
    cfg.send_wait_timeout = 3;      /* a stalled client ends its stream instead of holding a socket */
    cfg.core_id = 0;
    cfg.open_fn = on_open;
    httpd_handle_t server = NULL;
    ESP_RETURN_ON_ERROR(httpd_start(&server, &cfg), TAG, "stream httpd_start");
    httpd_uri_t u = {.uri = "/stream.mjpg", .method = HTTP_GET, .handler = stream_handler};
    ESP_RETURN_ON_ERROR(httpd_register_uri_handler(server, &u), TAG, "register %s", u.uri);
    ESP_LOGI(TAG, "MJPEG stream on port %d /stream.mjpg", STREAM_PORT);
    return ESP_OK;
}
#endif

esp_err_t http_api_start(void)
{
    temperature_sensor_config_t ts_cfg = TEMPERATURE_SENSOR_CONFIG_DEFAULT(-10, 80);
    if (temperature_sensor_install(&ts_cfg, &s_tsens) == ESP_OK) {
        temperature_sensor_enable(s_tsens);
    }

    httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
    cfg.stack_size = 8192;
    cfg.max_uri_handlers = 24;
    cfg.lru_purge_enable = true;
    cfg.core_id = 0;
    cfg.open_fn = on_open;

    httpd_handle_t server = NULL;
    ESP_RETURN_ON_ERROR(httpd_start(&server, &cfg), TAG, "httpd_start");

    dome_config_t dc;
    config_load(&dc);
    strlcpy(s_token, dc.token, sizeof(s_token));
    if (s_token[0]) {
        ESP_LOGI(TAG, "API token required (X-Dome-Token)");
    }

    /* /api/status stays open so the server can always tell a dome is alive. */
    const struct {
        const char *uri;
        httpd_method_t method;
        handler_fn_t fn;
        bool open;
    } routes[] = {
        {"/api/status", HTTP_GET, status_handler, true},
        {"/api/info", HTTP_GET, status_handler, true},
        {"/snapshot.jpg", HTTP_GET, snapshot_handler, false},
        {"/api/camera", HTTP_GET, camera_handler, false},
        {"/api/record", HTTP_GET, record_handler, false},
        {"/api/time", HTTP_GET, time_handler, false},
        {"/api/config", HTTP_GET, config_handler, false},
        {"/api/segments", HTTP_GET, segments_handler, false},
        {"/api/segment", HTTP_GET, segment_get_handler, false},
        {"/api/segment", HTTP_DELETE, segment_delete_handler, false},
        {"/api/logs", HTTP_GET, logs_handler, false},
        {"/api/loglevel", HTTP_GET, loglevel_handler, false},
        {"/api/sensor", HTTP_GET, sensor_handler, false},
        {"/api/isp", HTTP_GET, isp_handler, false},
        {"/api/rec_tune", HTTP_GET, rec_tune_handler, false},
        {"/api/reg", HTTP_GET, reg_handler, false},
        {"/api/reboot", HTTP_GET, reboot_handler, false},
        {"/api/setup", HTTP_POST, setup_handler, false},
        {"/api/ota", HTTP_POST, ota_post_handler, false},
        {"/api/ota/confirm", HTTP_POST, ota_confirm_handler, false},
#if P4DOME_FAULT_disk
        {"/api/debug/fill", HTTP_GET, debug_fill_handler, false},
        {"/api/debug/guard", HTTP_GET, debug_guard_handler, false},
#endif
    };
    for (size_t i = 0; i < sizeof(routes) / sizeof(routes[0]); i++) {
        httpd_uri_t u = {
            .uri = routes[i].uri,
            .method = routes[i].method,
            .handler = routes[i].open ? routes[i].fn : guarded_handler,
            .user_ctx = routes[i].open ? NULL : (void *)routes[i].fn,
        };
        ESP_RETURN_ON_ERROR(httpd_register_uri_handler(server, &u), TAG, "register %s", u.uri);
    }
    ESP_LOGI(TAG, "HTTP API listening on port %d", cfg.server_port);
#if P4DOME_STREAM
    if (stream_start() != ESP_OK) {     /* the API matters more than the live view */
        ESP_LOGE(TAG, "MJPEG stream not started");
    }
#endif
    return ESP_OK;
}
