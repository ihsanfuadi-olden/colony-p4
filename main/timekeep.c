#include "timekeep.h"

#include <inttypes.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>
#include <time.h>
#include "esp_log.h"
#include "esp_netif_sntp.h"
#include "esp_random.h"
#include "esp_sntp.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "nvs.h"

#define NVS_NS          "dome"
#define DEFAULT_TZ      "UTC0"
#define MIN_VALID_YEAR  2024
#define MIN_VALID_EPOCH_MS 1704067200000LL   /* 2024-01-01T00:00:00Z */
#define MAX_VALID_EPOCH_MS 4102444800000LL   /* 2100-01-01T00:00:00Z */

static const char *TAG = "timekeep";

static char s_tz[64] = DEFAULT_TZ;
static char s_ntp[64];
static bool s_valid;
static bool s_sntp_started;
static uint32_t s_boot_id;

/* A boot's clock model, so its pre-sync segments can be named after a reboot: the offset
 * (epoch - monotonic) at ref_mono, drifting at freq_ppb like the live clock. */
typedef struct {
    uint32_t boot_id;
    int64_t offset_us;
    int64_t ref_mono;
    int64_t freq_ppb;
} anchor_t;

typedef struct {            /* NVS "anchors", firmware 0.3.5 and earlier: constant offset */
    uint32_t boot_id;
    int64_t offset_us;
} anchor_v1_t;

#define ANCHOR_RESAVE_US 100000     /* save again when the clock leaves the saved model by this */

/* The dome clock is epoch = monotonic (esp_timer, crystal) + offset, where the offset also
 * runs at the crystal's learnt frequency error (like NTP's drift file), so the clock keeps time
 * through a long server outage. Corrections up to STEP_ABOVE_US are slewed in at SLEW_PPM, so
 * file names and the frame-rate lock never see a jump; larger errors (first set, after a power
 * cut) step it. The system clock is only kept in line for soft reboots, never read while running. */
#define SLEW_PPM        200
#define STEP_ABOVE_US   1000000LL
#define FREQ_WINDOW_US  (600 * 1000000LL)  /* learn the frequency from 10 minutes of corrections */
#define FREQ_STEP_PPB   50000              /* change it by at most 50 ppm per window */
#define FREQ_MAX_PPB    300000
#define OUTLIER_RATE_PPB (2 * FREQ_MAX_PPB)  /* a correction implying more is a bad time sample */
#define OUTLIER_MIN_US  5000                /* ... unless it is within measurement noise */

static portMUX_TYPE s_clock_mux = portMUX_INITIALIZER_UNLOCKED;
static int64_t s_off_us;            /* offset at s_ref_mono */
static int64_t s_slew_us;           /* correction being slewed in, from s_ref_mono on */
static int64_t s_ref_mono;
static int64_t s_freq_ppb;          /* crystal error: offset drift per monotonic time */
static int64_t s_win_start;         /* frequency learning window */
static int64_t s_win_drift_us;
static int s_win_n;
static int64_t s_last_corr_mono;    /* previous correction, for the outlier check */
static timekeep_info_t s_clock_info;

static anchor_t s_anchors[TIMEKEEP_ANCHORS];    /* newest first; boot_id 0 = empty; under s_clock_mux */
static bool s_anchor_saved;
static anchor_t s_saved;                        /* this boot's anchor as saved in NVS */

static void load_str(const char *key, char *out, size_t len)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READONLY, &h) == ESP_OK) {
        size_t l = len;
        nvs_get_str(h, key, out, &l);   /* missing key leaves the default in place */
        nvs_close(h);
    }
}

static esp_err_t save_str(const char *key, const char *val)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open(NVS_NS, NVS_READWRITE, &h);
    if (err == ESP_OK) {
        err = nvs_set_str(h, key, val);
        if (err == ESP_OK) {
            err = nvs_commit(h);
        }
        nvs_close(h);
    }
    return err;
}

/* Part of the pending slew applied by monotonic time `mono`; caller holds s_clock_mux. */
static int64_t slewed_at(int64_t mono)
{
    if (s_slew_us == 0 || mono <= s_ref_mono) {
        return 0;
    }
    int64_t moved = (mono - s_ref_mono) * SLEW_PPM / 1000000;
    int64_t limit = s_slew_us > 0 ? s_slew_us : -s_slew_us;
    moved = moved < limit ? moved : limit;
    return s_slew_us > 0 ? moved : -moved;
}

/* dt_us * ppb / 1e9 without overflow for any uptime: seconds and the rest separately. */
static int64_t scale_ppb(int64_t dt_us, int64_t ppb)
{
    return (dt_us / 1000000) * ppb / 1000 + (dt_us % 1000000) * ppb / 1000000000LL;
}

/* Offset (epoch - monotonic) at monotonic time `mono`; caller holds s_clock_mux. */
static int64_t offset_at(int64_t mono)
{
    return s_off_us + scale_ppb(mono - s_ref_mono, s_freq_ppb) + slewed_at(mono);
}

static int64_t anchor_offset(const anchor_t *a, int64_t mono)
{
    return a->offset_us + scale_ppb(mono - a->ref_mono, a->freq_ppb);
}

static void learn_frequency(int64_t mono, int64_t drift_us)
{
    /* A correction the crystal cannot explain (a time sample that arrived late, say) is applied
     * to the clock, but kept out of the frequency estimate. */
    int64_t since = mono - s_last_corr_mono;
    s_last_corr_mono = mono;
    int64_t mag = drift_us > 0 ? drift_us : -drift_us;
    if (mag > OUTLIER_MIN_US && (since <= 0 || mag * 1000000000LL / since > OUTLIER_RATE_PPB)) {
        return;
    }
    if (!s_win_start) {
        s_win_start = mono;
        s_win_drift_us = 0;
        s_win_n = 0;
        return;
    }
    s_win_drift_us += drift_us;
    s_win_n++;
    int64_t span = mono - s_win_start;
    if (span < FREQ_WINDOW_US || s_win_n < 5) {
        return;
    }
    /* Drift the model missed over the window, per unit time: half of it goes into the estimate. */
    int64_t rate_ppb = s_win_drift_us * 1000000000LL / span;
    int64_t step = rate_ppb / 2;
    step = step > FREQ_STEP_PPB ? FREQ_STEP_PPB : step < -FREQ_STEP_PPB ? -FREQ_STEP_PPB : step;
    s_freq_ppb += step;
    s_freq_ppb = s_freq_ppb > FREQ_MAX_PPB ? FREQ_MAX_PPB : s_freq_ppb < -FREQ_MAX_PPB ? -FREQ_MAX_PPB : s_freq_ppb;
    s_win_start = mono;
    s_win_drift_us = 0;
    s_win_n = 0;
}

static void set_system_clock(int64_t epoch_us)
{
    struct timeval tv = {.tv_sec = epoch_us / 1000000, .tv_usec = epoch_us % 1000000};
    settimeofday(&tv, NULL);
}

static void on_sntp_sync(struct timeval *tv)
{
    /* SNTP has set the system clock; feed its time into the dome clock (slewed when close). */
    timekeep_set_epoch_ms((int64_t)tv->tv_sec * 1000 + tv->tv_usec / 1000);
    ESP_LOGI(TAG, "SNTP sync from %s", s_ntp);
}

static void start_sntp(void)
{
    if (s_sntp_started) {
        esp_netif_sntp_deinit();
        s_sntp_started = false;
    }
    if (!s_ntp[0]) {
        return;
    }
    esp_sntp_config_t cfg = ESP_NETIF_SNTP_DEFAULT_CONFIG(s_ntp);
    cfg.sync_cb = on_sntp_sync;
    if (esp_netif_sntp_init(&cfg) == ESP_OK) {
        s_sntp_started = true;
        ESP_LOGI(TAG, "SNTP server %s", s_ntp);
    }
}

static void load_anchors(void)
{
    memset(s_anchors, 0, sizeof(s_anchors));
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READONLY, &h) != ESP_OK) {
        return;
    }
    anchor_t v2[TIMEKEEP_ANCHORS] = {{0}};
    size_t len = sizeof(v2);
    if (nvs_get_blob(h, "anchors2", v2, &len) != ESP_OK || len != sizeof(v2)) {
        memset(v2, 0, sizeof(v2));
    }
    anchor_v1_t v1[TIMEKEEP_ANCHORS] = {{0}};
    len = sizeof(v1);
    if (nvs_get_blob(h, "anchors", v1, &len) != ESP_OK || len != sizeof(v1)) {
        memset(v1, 0, sizeof(v1));
    }
    nvs_close(h);
    /* Older firmware (after a rollback to it) prepends its boots to "anchors" only, so the
     * entries before the first boot both lists know are newer than "anchors2": they go first.
     * Stop there: a stale "anchors" (its write failed after "anchors2" succeeded) must not bring
     * back boots that already dropped off. */
    int n = 0;
    for (int i = 0; i < TIMEKEEP_ANCHORS && v1[i].boot_id; i++) {
        bool known = false;
        for (int j = 0; j < TIMEKEEP_ANCHORS && !known; j++) {
            known = v2[j].boot_id == v1[i].boot_id;
        }
        if (known) {
            break;
        }
        s_anchors[n++] = (anchor_t){.boot_id = v1[i].boot_id, .offset_us = v1[i].offset_us};
    }
    for (int j = 0; j < TIMEKEEP_ANCHORS && n < TIMEKEEP_ANCHORS; j++) {
        if (v2[j].boot_id) {
            s_anchors[n++] = v2[j];
        }
    }
}

void timekeep_persist_anchor(void)
{
    if (!s_valid) {
        return;
    }
    /* Keep the system clock (which survives a soft reboot) on the dome clock once a slew is done. */
    portENTER_CRITICAL(&s_clock_mux);
    int64_t mono = esp_timer_get_time();
    int64_t offset = offset_at(mono);
    bool slewing = slewed_at(mono) != s_slew_us;
    int64_t freq = s_freq_ppb;
    portEXIT_CRITICAL(&s_clock_mux);
    /* Keep the learnt frequency across reboots (it is a property of this board's crystal). */
    static int64_t s_saved_freq = INT64_MIN;
    if (s_saved_freq == INT64_MIN) {
        s_saved_freq = freq;
    } else if (freq - s_saved_freq > 1000 || s_saved_freq - freq > 1000) {
        nvs_handle_t fh;
        if (nvs_open(NVS_NS, NVS_READWRITE, &fh) == ESP_OK) {
            if (nvs_set_i64(fh, "freq_ppb", freq) == ESP_OK && nvs_commit(fh) == ESP_OK) {
                s_saved_freq = freq;
            }
            nvs_close(fh);
        }
    }
    struct timeval tv;
    gettimeofday(&tv, NULL);
    int64_t sys_err = (int64_t)tv.tv_sec * 1000000 + tv.tv_usec - (mono + offset);
    if (!slewing && (sys_err > 50000 || sys_err < -50000)) {
        set_system_clock(mono + offset);
    }
    int64_t diff = s_anchor_saved ? offset - anchor_offset(&s_saved, mono) : 0;
    if (s_anchor_saved && diff < ANCHOR_RESAVE_US && diff > -ANCHOR_RESAVE_US) {
        return;
    }
    /* This boot goes first; earlier boots shift down, the oldest drops off. */
    anchor_t mine = {.boot_id = s_boot_id, .offset_us = offset, .ref_mono = mono, .freq_ppb = freq};
    anchor_t list[TIMEKEEP_ANCHORS] = {mine};
    int n = 1;
    for (int i = 0; i < TIMEKEEP_ANCHORS && n < TIMEKEEP_ANCHORS; i++) {
        if (s_anchors[i].boot_id && s_anchors[i].boot_id != s_boot_id) {
            list[n++] = s_anchors[i];
        }
    }
    nvs_handle_t h;
    esp_err_t err = nvs_open(NVS_NS, NVS_READWRITE, &h);
    if (err == ESP_OK) {
        err = nvs_set_blob(h, "anchors2", list, sizeof(list));
        /* Also the 0.3.5 layout (offset at this moment), so a rollback can still name these boots. */
        anchor_v1_t v1[TIMEKEEP_ANCHORS] = {{0}};
        for (int i = 0; i < TIMEKEEP_ANCHORS; i++) {
            /* Only this boot's model can be evaluated at this boot's monotonic time. */
            int64_t off = i == 0 ? anchor_offset(&list[i], mono) : list[i].offset_us;
            v1[i] = (anchor_v1_t){.boot_id = list[i].boot_id, .offset_us = off};
        }
        if (err == ESP_OK) {
            err = nvs_set_blob(h, "anchors", v1, sizeof(v1));
        }
        if (err == ESP_OK) {
            err = nvs_commit(h);
        }
        nvs_close(h);
    }
    if (err == ESP_OK) {
        portENTER_CRITICAL(&s_clock_mux);
        memcpy(s_anchors, list, sizeof(list));
        s_saved = mine;
        s_anchor_saved = true;
        portEXIT_CRITICAL(&s_clock_mux);
        ESP_LOGI(TAG, "time anchor saved for boot %08" PRIx32, s_boot_id);
    } else {
        ESP_LOGW(TAG, "time anchor not saved: %s", esp_err_to_name(err));
    }
}

bool timekeep_boot_epoch(uint32_t boot_id, int64_t mono_us, int64_t *epoch_us)
{
    bool found = false;
    anchor_t a = {0};
    portENTER_CRITICAL(&s_clock_mux);
    if (boot_id == s_boot_id) {
        /* Only once the anchor is in NVS: a file renamed now must be nameable after a reset too,
         * so this boot is named by the saved model, not the live clock. */
        found = s_valid && s_anchor_saved;
        a = s_saved;
    } else {
        for (int i = 0; i < TIMEKEEP_ANCHORS && !found; i++) {
            if (boot_id && s_anchors[i].boot_id == boot_id) {
                found = true;
                a = s_anchors[i];
            }
        }
    }
    portEXIT_CRITICAL(&s_clock_mux);
    if (found) {
        *epoch_us = mono_us + anchor_offset(&a, mono_us);
    }
    return found;
}

void timekeep_init(void)
{
    s_boot_id = esp_random();
    if (!s_boot_id) {
        s_boot_id = 1;      /* 0 marks an empty anchor slot */
    }
    load_anchors();
    load_str("tz", s_tz, sizeof(s_tz));
    load_str("ntp", s_ntp, sizeof(s_ntp));
    setenv("TZ", s_tz, 1);
    tzset();

    /* The RTC keeps time across software resets, so a valid clock may already be running. */
    struct timeval tv;
    gettimeofday(&tv, NULL);
    time_t now = tv.tv_sec;
    struct tm tm;
    gmtime_r(&now, &tm);
    s_valid = tm.tm_year + 1900 >= MIN_VALID_YEAR;
    s_ref_mono = esp_timer_get_time();
    s_off_us = (int64_t)tv.tv_sec * 1000000 + tv.tv_usec - s_ref_mono;
    nvs_handle_t fh;
    if (nvs_open(NVS_NS, NVS_READONLY, &fh) == ESP_OK) {
        nvs_get_i64(fh, "freq_ppb", &s_freq_ppb);
        nvs_close(fh);
    }
    ESP_LOGI(TAG, "tz %s, clock %s at boot", s_tz, s_valid ? "valid" : "not set");
    start_sntp();
}

bool timekeep_valid(void)
{
    return s_valid;
}

/* Moves the clock to `measured` (epoch - monotonic at `mono`): errors under STEP_ABOVE_US are
 * slewed in, larger ones and the first set are stepped. Caller holds s_clock_mux; returns
 * whether it stepped. */
static bool correct_locked(int64_t mono, int64_t measured, int64_t *err_out)
{
    int64_t current = offset_at(mono);
    int64_t err = measured - current;
    int64_t pending = s_slew_us - slewed_at(mono);
    bool step = !s_valid || err > STEP_ABOVE_US || err < -STEP_ABOVE_US;
    if (step) {
        s_off_us = measured;
        s_slew_us = 0;
        s_win_start = 0;        /* restart frequency learning */
    } else {
        learn_frequency(mono, err - pending);   /* new drift only, not the part still being slewed */
        s_off_us = current;
        s_slew_us = err;
    }
    s_ref_mono = mono;
    s_clock_info.last_error_us = err;
    if (step) {
        s_clock_info.steps++;
    } else {
        s_clock_info.slews++;
    }
    *err_out = err;
    return step;
}

static void corrected(bool step, int64_t err, int64_t epoch_us)
{
    if (step) {
        set_system_clock(epoch_us);
        ESP_LOGI(TAG, "clock %s (error %lld ms)", s_valid ? "stepped" : "set", (long long)(err / 1000));
    } else {
        ESP_LOGD(TAG, "clock slewing %lld us", (long long)err);
    }
    s_valid = true;
}

esp_err_t timekeep_set_epoch_ms(int64_t epoch_ms)
{
    /* Reject garbage (empty value, seconds instead of ms): a bad clock names segments permanently. */
    if (epoch_ms < MIN_VALID_EPOCH_MS || epoch_ms > MAX_VALID_EPOCH_MS) {
        ESP_LOGW(TAG, "rejected clock value %lld ms", (long long)epoch_ms);
        return ESP_ERR_INVALID_ARG;
    }
    int64_t err;
    portENTER_CRITICAL(&s_clock_mux);
    int64_t mono = esp_timer_get_time();
    bool step = correct_locked(mono, epoch_ms * 1000 - mono, &err);
    portEXIT_CRITICAL(&s_clock_mux);
    corrected(step, err, epoch_ms * 1000);
    return ESP_OK;
}

esp_err_t timekeep_adjust_us(int64_t delta_us)
{
    if (!s_valid) {
        return ESP_ERR_INVALID_STATE;       /* nothing to adjust: set it first */
    }
    if (delta_us > 86400LL * 1000000 || delta_us < -86400LL * 1000000) {
        return ESP_ERR_INVALID_ARG;
    }
    int64_t err;
    portENTER_CRITICAL(&s_clock_mux);
    int64_t mono = esp_timer_get_time();
    int64_t measured = offset_at(mono) + delta_us;
    bool step = correct_locked(mono, measured, &err);
    portEXIT_CRITICAL(&s_clock_mux);
    corrected(step, err, mono + measured);
    return ESP_OK;
}

esp_err_t timekeep_set_tz(const char *tz)
{
    if (!tz || !tz[0] || strlen(tz) >= sizeof(s_tz)) {
        return ESP_ERR_INVALID_ARG;
    }
    strlcpy(s_tz, tz, sizeof(s_tz));
    setenv("TZ", s_tz, 1);
    tzset();
    return save_str("tz", s_tz);
}

const char *timekeep_tz(void)
{
    return s_tz;
}

esp_err_t timekeep_set_ntp_server(const char *server)
{
    if (!server || strlen(server) >= sizeof(s_ntp)) {
        return ESP_ERR_INVALID_ARG;
    }
    strlcpy(s_ntp, server, sizeof(s_ntp));
    start_sntp();
    return save_str("ntp", s_ntp);
}

const char *timekeep_ntp_server(void)
{
    return s_ntp;
}

int64_t timekeep_now_epoch_us(void)
{
    portENTER_CRITICAL(&s_clock_mux);
    int64_t mono = esp_timer_get_time();
    int64_t epoch = mono + offset_at(mono);
    portEXIT_CRITICAL(&s_clock_mux);
    return epoch;
}

int64_t timekeep_mono_to_epoch_us(int64_t mono_us)
{
    portENTER_CRITICAL(&s_clock_mux);
    int64_t epoch = mono_us + offset_at(mono_us);
    portEXIT_CRITICAL(&s_clock_mux);
    return epoch;
}

uint32_t timekeep_step_count(void)
{
    return __atomic_load_n(&s_clock_info.steps, __ATOMIC_RELAXED);
}

void timekeep_get_info(timekeep_info_t *out)
{
    portENTER_CRITICAL(&s_clock_mux);
    *out = s_clock_info;
    out->slew_remaining_us = s_slew_us - slewed_at(esp_timer_get_time());
    out->freq_ppb = s_freq_ppb;
    portEXIT_CRITICAL(&s_clock_mux);
}

void timekeep_format_local(int64_t epoch_us, char *out, size_t len)
{
    time_t t = (time_t)(epoch_us / 1000000);
    struct tm tm;
    localtime_r(&t, &tm);
    strftime(out, len, "%Y%m%d-%H%M%S", &tm);
}

uint32_t timekeep_boot_id(void)
{
    return s_boot_id;
}
