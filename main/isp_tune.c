#include "isp_tune.h"

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <math.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include "camera.h"
#include "esp_check.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "recorder.h"
#include "esp_video_device.h"
#include "esp_video_isp_ioctl.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "linux/videodev2.h"
#include "nvs.h"

#define NVS_NS          "dome"
#define NVS_KEY         "isp_tune"
#define TUNE_VERSION    3           /* 2 (0.3.12-0.3.24): no lsc (its byte was padding) */
#define TUNE_VERSION_V2 2
#define TUNE_VERSION_V1 1           /* 0.3.11: no white point, its curve ended at 255 */
#define EDGE_SHARPEN_MAX 200
#define SHARP_BLOCK     4           /* the sharpening map is evaluated once per 4x4 block of output pixels */
#define LSC_GRID_PX     64          /* the ISP's LSC grid: a node every 32 Bayer quads */
#define LSC_NODES(px)   (((px) - 1) / LSC_GRID_PX + 2)
#define LSC_TABLE_MAX   560         /* ISP_LL_LUT_LSC_SIZE_MAX */
#define SHARPEN_H_THRESH 56         /* detail above this gets h_coeff (the JSON's value) */
#define SHARPEN_H_RATIO 0.68f       /* h_coeff / m_coeff, as in the JSON (0.425 / 0.625) */

static const char *TAG = "isp_tune";

/* The look ipa/ov5647_dome.json produced before these moved here. One difference remains: the
 * IPA used no colour matrix while the mean luma was below 28, which needs its statistics. */
static const isp_tune_t DEFAULTS = {
    .denoise = 2,           /* 5 (0.4.0) smeared the texture: detail 6.2 -> 7.9 at 2 with no more noise; the recorder's
                             * temporal average takes the grain on still areas instead */
    .sharpen = 1.0f,        /* the 2x2 downscale averages most of it away; 2 and above added dots and noise and made files
                             * 2-3x larger. The recorder sharpens after the downscale */
    .sharpen_floor = 6,
    .demosaic = 0.5f,
    .color_matrix = 0.0f,   /* the image is grayscale, so the matrix only adds noise */
    .gamma = 0.8f,          /* 0.68 left the shadows grey; 0.8 gives real black and clips fewer white mice */
    .contrast = 180,
    .brightness = -55,      /* deep blacks like the reference video */
    .white_point = 190,     /* with the 20 ms, 3.5x exposure in config.c */
    .lsc = 60,              /* the IR lighting and the lens leave the corners dark */
    .lsc_tl = 200,          /* water bottle corner */
    .lsc_br = 255,          /* food hopper corner */
    .edge_sharpen = 50,     /* the lens resolves less toward the corners LSC lifts */
};

/* Espressif's OV5647 colour matrix (rows sum to 1, so grey stays grey, but it amplifies the
 * differences between channels: noise and demosaic errors). */
static const float ESPRESSIF_CCM[3][3] = {
    {2.0f, -0.5459f, -0.4541f},
    {-0.4751f, 1.7696f, -0.2945f},
    {-0.2002f, -0.7998f, 2.0f},
};

typedef struct {
    uint8_t version;
    isp_tune_t tune;
} stored_t;

/* white_point and lsc took padding after brightness, so version 1 and 2 blobs have this size too. Firmware
 * before lsc does not read a version 3 blob (it uses its defaults), so one is written only when lsc is on. */
_Static_assert(sizeof(stored_t) == 32, "stored_t must keep the version 1 size");
_Static_assert(offsetof(isp_tune_t, sharpen) == 4 && offsetof(isp_tune_t, sharpen_floor) == 8 &&
               offsetof(isp_tune_t, demosaic) == 12 && offsetof(isp_tune_t, color_matrix) == 16 &&
               offsetof(isp_tune_t, gamma) == 20 && offsetof(isp_tune_t, contrast) == 24 &&
               offsetof(isp_tune_t, brightness) == 25 && offsetof(isp_tune_t, white_point) == 26,
               "fields stored by earlier firmware must keep their offsets");

/* Per-pixel maps for the recorder (64 = 1.0), double-buffered: built in the free buffer, then published. */
typedef struct {
    uint8_t *buf[2];
    uint8_t *volatile cur;      /* NULL: 1.0 everywhere */
} rec_map_t;
static rec_map_t s_sharp;       /* sharpening strength (edge_sharpen) */
static rec_map_t s_noise;       /* noise level relative to an uncorrected pixel: the LSC gain */
#define REC_SHARP_PCT 100    /* recorder sharpening everywhere, percent of recorder.c's REC_SHARP_A */
static int s_rec_sharp = REC_SHARP_PCT;   /* isp_tune_set_rec_sharp, not stored */

static int s_fd = -1;
static isp_tune_t s_tune;
static bool s_applied;
static bool s_stored;
static SemaphoreHandle_t s_lock;

static bool valid(const isp_tune_t *t)
{
    return (t->denoise == 0 || (t->denoise >= 2 && t->denoise <= 20)) &&
           t->sharpen >= 0.0f && t->sharpen <= 7.9f &&
           t->sharpen_floor <= 254 &&
           (t->demosaic == 0.0f || (t->demosaic >= 0.1f && t->demosaic <= 3.9f)) &&
           t->color_matrix >= 0.0f && t->color_matrix <= 1.0f &&
           t->gamma >= 0.3f && t->gamma <= 2.0f &&
           t->brightness >= -127 &&
           t->white_point >= 128 &&
           t->edge_sharpen <= EDGE_SHARPEN_MAX;     /* lsc and lsc_*: any value, the gain stops below 4.0 */
}

static bool lsc_on(const isp_tune_t *t)
{
    return t->lsc || t->lsc_tl || t->lsc_tr || t->lsc_bl || t->lsc_br;
}

static bool lsc_same(const isp_tune_t *a, const isp_tune_t *b)
{
    return a->lsc == b->lsc && a->lsc_tl == b->lsc_tl && a->lsc_tr == b->lsc_tr && a->lsc_bl == b->lsc_bl &&
           a->lsc_br == b->lsc_br;
}

/* Settings that need a version 3 blob (older firmware does not read them). */
static bool v3_needed(const isp_tune_t *t)
{
    return lsc_on(t) || t->edge_sharpen;
}

/* LSC gain at a point, dx and dy from -1 to 1 across the frame (0 = centre). See set_lsc(). */
static float lsc_gain_at(const isp_tune_t *t, float dx, float dy)
{
    float r2 = (dx * dx + dy * dy) / 2.0f;     /* 1 at the corners; points past the edge go a bit above */
    float u = fminf(fmaxf((dx + 1.0f) / 2.0f, 0.0f), 1.0f), v = fminf(fmaxf((dy + 1.0f) / 2.0f, 0.0f), 1.0f);
    float tl = t->lsc + t->lsc_tl, tr = t->lsc + t->lsc_tr, bl = t->lsc + t->lsc_bl, br = t->lsc + t->lsc_br;
    float amount = (1 - u) * (1 - v) * tl + u * (1 - v) * tr + (1 - u) * v * bl + u * v * br;
    float a = sqrtf(1.0f + amount / 100.0f) - 1.0f;
    float g = (1.0f + a * r2) * (1.0f + a * r2);
    return g > 1023.0f / 256.0f ? 1023.0f / 256.0f : g;    /* the ISP's 2.8 fixed point stops below 4.0 */
}

/* Builds one recorder map in its buffer not in use and publishes it; scale is applied to (gain - 1):
 * value = 64 x (1 + scale x (gain - 1)). The recorder reads a published map once per frame; two changes
 * within a frame could rewrite the one it reads, which only mixes two maps for that frame. */
static void build_map(rec_map_t *map, const isp_tune_t *t, float scale, float global)
{
    if (!map->buf[0]) {
        map->cur = NULL;
        return;
    }
    if (scale <= 0.0f || !lsc_on(t)) {
        scale = 0.0f;
    }
    if (scale == 0.0f && global == 1.0f) {
        map->cur = NULL;
        return;
    }
    enum { W = REC_OUT_WIDTH, H = REC_OUT_HEIGHT };
    uint8_t *m = map->cur == map->buf[0] ? map->buf[1] : map->buf[0];
    for (int by = 0; by < H; by += SHARP_BLOCK) {
        for (int bx = 0; bx < W; bx += SHARP_BLOCK) {
            float dx = (bx + SHARP_BLOCK / 2.0f - W / 2.0f) / (W / 2.0f);
            float dy = (by + SHARP_BLOCK / 2.0f - H / 2.0f) / (H / 2.0f);
            float s = 64.0f * global * (1.0f + (scale > 0.0f ? scale * (lsc_gain_at(t, dx, dy) - 1.0f) : 0.0f));
            uint8_t q = (uint8_t)(s > 255.0f ? 255 : lroundf(s));
            for (int y = by; y < by + SHARP_BLOCK; y++) {
                memset(m + y * W + bx, q, SHARP_BLOCK);
            }
        }
    }
    map->cur = m;
}

static void build_maps(const isp_tune_t *t)
{
    build_map(&s_sharp, t, t->edge_sharpen / 100.0f, s_rec_sharp / 100.0f);
    build_map(&s_noise, t, 1.0f, 1.0f);      /* the gain multiplies the sensor noise along with the light */
}

void isp_tune_set_rec_sharp(int pct)
{
    if (!s_lock) {
        return;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    s_rec_sharp = pct;
    build_maps(&s_tune);
    xSemaphoreGive(s_lock);
}

int isp_tune_rec_sharp(void)
{
    return s_rec_sharp;
}

const uint8_t *isp_tune_sharp_map(void)
{
    return s_sharp.cur;
}

const uint8_t *isp_tune_noise_map(void)
{
    return s_noise.cur;
}

static bool alloc_map(rec_map_t *map)
{
    for (int i = 0; i < 2; i++) {
        map->buf[i] = heap_caps_aligned_alloc(16, REC_OUT_WIDTH * REC_OUT_HEIGHT, MALLOC_CAP_SPIRAM);
    }
    if (map->buf[0] && map->buf[1]) {
        return true;
    }
    free(map->buf[0]);
    free(map->buf[1]);
    map->buf[0] = map->buf[1] = NULL;
    return false;
}

bool isp_tune_same(const isp_tune_t *a, const isp_tune_t *b)
{
    return a->denoise == b->denoise && a->sharpen == b->sharpen && a->sharpen_floor == b->sharpen_floor &&
           a->demosaic == b->demosaic && a->color_matrix == b->color_matrix && a->gamma == b->gamma &&
           a->contrast == b->contrast && a->brightness == b->brightness && a->white_point == b->white_point &&
           lsc_same(a, b) && a->edge_sharpen == b->edge_sharpen;
}

static esp_err_t set_ctrl(uint32_t id, void *p, size_t size, int32_t value)
{
    struct v4l2_ext_control c = {.id = id};
    if (p) {
        c.p_u8 = p;
        c.size = size;
    } else {
        c.value = value;
    }
    struct v4l2_ext_controls cs = {.ctrl_class = V4L2_CID_USER_CLASS, .count = 1, .controls = &c};
    if (ioctl(s_fd, VIDIOC_S_EXT_CTRLS, &cs) != 0) {
        ESP_LOGE(TAG, "ISP control 0x%" PRIx32 " failed (errno %d)", id, errno);
        return ESP_FAIL;
    }
    return ESP_OK;
}

static esp_err_t set_bf(const isp_tune_t *t)
{
    esp_video_isp_bf_t bf = {
        .enable = t->denoise != 0,
        .level = t->denoise,
        .matrix = {{1, 2, 1}, {2, 4, 2}, {1, 2, 1}},
    };
    return set_ctrl(V4L2_CID_USER_ESP_ISP_BF, &bf, sizeof(bf), 0);
}

static esp_err_t set_sharpen(const isp_tune_t *t)
{
    uint8_t h_thresh = t->sharpen_floor < SHARPEN_H_THRESH ? SHARPEN_H_THRESH : t->sharpen_floor + 1;
    esp_video_isp_sharpen_t sh = {
        .enable = t->sharpen > 0.0f,
        .h_thresh = h_thresh,
        .l_thresh = t->sharpen_floor,
        .h_coeff = t->sharpen * SHARPEN_H_RATIO,
        .m_coeff = t->sharpen,
        .matrix = {{1, 2, 1}, {2, 2, 2}, {1, 2, 1}},
    };
    return set_ctrl(V4L2_CID_USER_ESP_ISP_SHARPEN, &sh, sizeof(sh), 0);
}

static esp_err_t set_demosaic(const isp_tune_t *t)
{
    /* With YUV output the ISP keeps demosaic running when it is "disabled" (at the last ratio
     * written), so 0 writes the reset ratio instead. */
    esp_video_isp_demosaic_t dm = {.enable = true, .gradient_ratio = t->demosaic > 0.0f ? t->demosaic : 1.0f};
    return set_ctrl(V4L2_CID_USER_ESP_ISP_DEMOSAIC, &dm, sizeof(dm), 0);
}

static esp_err_t set_ccm(const isp_tune_t *t)
{
    esp_video_isp_ccm_t ccm = {.enable = true};
    for (int i = 0; i < 3; i++) {
        for (int j = 0; j < 3; j++) {
            float id = i == j ? 1.0f : 0.0f;
            ccm.matrix[i][j] = id + t->color_matrix * (ESPRESSIF_CCM[i][j] - id);
        }
    }
    return set_ctrl(V4L2_CID_USER_ESP_ISP_CCM, &ccm, sizeof(ccm), 0);
}

static esp_err_t set_gamma(const isp_tune_t *t)
{
    /* 16 points at x = 16, 32, ..., 240, 255 (the ISP needs power-of-2 steps, the last at 255).
     * Input at or above the white point maps to 255. */
    esp_video_isp_gamma_t g = {.enable = true};
    for (int i = 0; i < ISP_GAMMA_CURVE_POINTS_NUM; i++) {
        int x = i == ISP_GAMMA_CURVE_POINTS_NUM - 1 ? 255 : (i + 1) * 16;
        int xw = x < t->white_point ? x : t->white_point;
        long y = lroundf(255.0f * powf((float)xw / t->white_point, t->gamma));
        g.points[i].x = (uint8_t)x;
        g.points[i].y = (uint8_t)(y > 255 ? 255 : y);
    }
    return set_ctrl(V4L2_CID_USER_ESP_ISP_GAMMA, &g, sizeof(g), 0);
}

/* Lens shading correction on the ISP (raw Bayer, before demosaic and denoise). A lens's vignetting
 * follows roughly cos^4 of the field angle, so its correction is gain = (1 + a r^2)^2 with r = 1 at
 * the frame corner; a sets the corner gain to 1 + amount/100. The amount is lsc plus the corner's own
 * extra, blended bilinearly across the frame, so one corner can be lifted more than the others while
 * the centre stays at gain 1. Same gain on all four Bayer channels (the image is grey). esp_video
 * keeps the table pointers and rewrites the ISP's table from them on every restart, so the tables are
 * static. */
static isp_lsc_gain_t s_lsc_gain[LSC_TABLE_MAX];

static esp_err_t set_lsc(const isp_tune_t *t)
{
    esp_video_isp_lsc_t lsc = {.enable = false};
    if (lsc_on(t)) {
        camera_info_t cam;
        camera_get_info(&cam);
        int nx = LSC_NODES(cam.width), ny = LSC_NODES(cam.height);
        ESP_RETURN_ON_FALSE(cam.width && cam.height && nx * ny <= LSC_TABLE_MAX, ESP_FAIL, TAG,
                            "LSC grid %dx%d for %" PRIu32 "x%" PRIu32 " does not fit", nx, ny, cam.width, cam.height);
        float cx = cam.width / 2.0f, cy = cam.height / 2.0f;
        for (int y = 0; y < ny; y++) {
            for (int x = 0; x < nx; x++) {
                float dx = (x * LSC_GRID_PX - cx) / cx, dy = (y * LSC_GRID_PX - cy) / cy;
                long q = lroundf(lsc_gain_at(t, dx, dy) * 256.0f);
                s_lsc_gain[y * nx + x].val = (uint32_t)(q > 1023 ? 1023 : q);   /* 2.8 fixed point, below 4.0 */
            }
        }
        lsc = (esp_video_isp_lsc_t){
            .enable = true,
            .gain_r = s_lsc_gain, .gain_gr = s_lsc_gain, .gain_gb = s_lsc_gain, .gain_b = s_lsc_gain,
            .lsc_gain_size = (size_t)(nx * ny),
        };
    }
    return set_ctrl(V4L2_CID_USER_ESP_ISP_LSC, &lsc, sizeof(lsc), 0);
}

/* Writes the modules whose values differ from prev, or all of them if prev is NULL. Only the
 * changes: before chip revision 3 the ISP has no shadow registers, so each write lands mid-frame,
 * and esp_video stops and restarts the Bayer filter on every write to it. */
static esp_err_t apply(const isp_tune_t *t, const isp_tune_t *prev)
{
    esp_err_t err = ESP_OK;
    if (!prev || t->denoise != prev->denoise) {
        err |= set_bf(t);
    }
    if (!prev || t->sharpen != prev->sharpen || t->sharpen_floor != prev->sharpen_floor) {
        err |= set_sharpen(t);
    }
    if (!prev || t->demosaic != prev->demosaic) {
        err |= set_demosaic(t);
    }
    if (!prev || t->color_matrix != prev->color_matrix) {
        err |= set_ccm(t);
    }
    if (!prev || t->gamma != prev->gamma || t->white_point != prev->white_point) {
        err |= set_gamma(t);
    }
    if (!prev || t->contrast != prev->contrast) {
        err |= set_ctrl(V4L2_CID_CONTRAST, NULL, 0, t->contrast);
    }
    if (!prev || t->brightness != prev->brightness) {
        err |= set_ctrl(V4L2_CID_BRIGHTNESS, NULL, 0, t->brightness);
    }
    if ((!prev && lsc_on(t)) || (prev && !lsc_same(t, prev))) {   /* off at start: nothing to write */
        err |= set_lsc(t);
    }
    return err == ESP_OK ? ESP_OK : ESP_FAIL;
}

/* Grayscale: forces the ISP colour block to saturation 0 and hue 0 and logs what it reads back.
 * The IPA tuning (ipa/ov5647_dome.json) is meant to do this, but the recorded U plane sat at 127
 * instead of 128, so the dome does not rely on it alone. */
static esp_err_t set_grayscale(void)
{
    esp_err_t err = set_ctrl(V4L2_CID_SATURATION, NULL, 0, 0);
    err |= set_ctrl(V4L2_CID_HUE, NULL, 0, 0);
    struct v4l2_ext_control c[2] = {{.id = V4L2_CID_SATURATION}, {.id = V4L2_CID_HUE}};
    struct v4l2_ext_controls cs = {.ctrl_class = V4L2_CID_USER_CLASS, .count = 2, .controls = c};
    if (ioctl(s_fd, VIDIOC_G_EXT_CTRLS, &cs) == 0) {
        ESP_LOGI(TAG, "ISP colour: saturation %d, hue %d", (int)c[0].value, (int)c[1].value);
    } else {
        ESP_LOGW(TAG, "ISP colour: read back failed (errno %d)", errno);
    }
    return err == ESP_OK ? ESP_OK : ESP_FAIL;
}

/* The defaults are not stored: the key is erased, so the dome follows the firmware's defaults. */
static esp_err_t store(const isp_tune_t *t)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open(NVS_NS, NVS_READWRITE, &h);
    if (err == ESP_OK) {
        if (isp_tune_same(t, &DEFAULTS)) {
            err = nvs_erase_key(h, NVS_KEY);
            err = err == ESP_ERR_NVS_NOT_FOUND ? ESP_OK : err;
        } else {
            /* The oldest version that holds the values, so older firmware still reads them after a rollback:
             * without lsc, 0.3.12-0.3.24 (version 2); with a white point of 255 too, 0.3.11 (version 1). */
            stored_t s;
            memset(&s, 0, sizeof(s));
            s.tune = *t;
            s.version = v3_needed(t) ? TUNE_VERSION : t->white_point == 255 ? TUNE_VERSION_V1 : TUNE_VERSION_V2;
            err = nvs_set_blob(h, NVS_KEY, &s, sizeof(s));
        }
        if (err == ESP_OK) {
            err = nvs_commit(h);
        }
        nvs_close(h);
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "tuning not stored: %s", esp_err_to_name(err));
    }
    return err;
}

static void load(isp_tune_t *t)
{
    *t = DEFAULTS;
    stored_t s;
    size_t len = sizeof(s);
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READONLY, &h) != ESP_OK) {
        return;
    }
    esp_err_t err = nvs_get_blob(h, NVS_KEY, &s, &len);
    if (err == ESP_OK && len == sizeof(s) && s.version >= TUNE_VERSION_V1 && s.version <= TUNE_VERSION) {
        if (s.version == TUNE_VERSION_V1) {
            s.tune.white_point = 255;       /* the curve it was tuned with */
        }
        if (s.version < TUNE_VERSION) {
            s.tune.lsc = s.tune.lsc_tl = s.tune.lsc_tr = s.tune.lsc_bl = s.tune.lsc_br = 0;   /* padding then */
            s.tune.edge_sharpen = 0;
        }
        if (valid(&s.tune)) {
            *t = s.tune;
        } else {
            ESP_LOGW(TAG, "stored tuning (version %u) out of range: using the defaults", s.version);
        }
    } else if (err == ESP_OK) {
        ESP_LOGW(TAG, "stored tuning not readable (version %u, %u bytes): using the defaults", s.version, (unsigned)len);
    } else if (err != ESP_ERR_NVS_NOT_FOUND) {
        ESP_LOGW(TAG, "stored tuning not read (%s): using the defaults", esp_err_to_name(err));
    }
    nvs_close(h);
}

esp_err_t isp_tune_init(void)
{
    s_lock = xSemaphoreCreateMutex();
    ESP_RETURN_ON_FALSE(s_lock, ESP_ERR_NO_MEM, TAG, "lock");
    load(&s_tune);
    if (!alloc_map(&s_sharp)) {
        ESP_LOGE(TAG, "no memory for the sharpening map: edge_sharpen has no effect");
    }
    if (!alloc_map(&s_noise)) {
        ESP_LOGE(TAG, "no memory for the noise map: the recorder's denoise ignores the lsc gain");
    }
    build_maps(&s_tune);
    s_stored = true;
    return ESP_OK;
}

esp_err_t isp_tune_start(void)
{
    ESP_RETURN_ON_FALSE(s_lock, ESP_ERR_INVALID_STATE, TAG, "isp_tune_init not called");
    s_fd = open(ESP_VIDEO_ISP1_DEVICE_NAME, O_RDWR);
    ESP_RETURN_ON_FALSE(s_fd >= 0, ESP_FAIL, TAG, "open %s failed (errno %d)", ESP_VIDEO_ISP1_DEVICE_NAME, errno);
    esp_err_t err = apply(&s_tune, NULL);
    err |= set_grayscale();
    s_applied = err == ESP_OK;
    ESP_LOGI(TAG, "%s: denoise %u, sharpen %.2f above %u, demosaic %.2f, colour matrix %.2f, gamma %.2f "
             "to white %u, contrast %u, brightness %d, lsc %u%% (+tl %u tr %u bl %u br %u), edge sharpen %u%%%s",
             isp_tune_same(&s_tune, &DEFAULTS) ? "defaults" : "stored",
             s_tune.denoise, s_tune.sharpen, s_tune.sharpen_floor, s_tune.demosaic, s_tune.color_matrix,
             s_tune.gamma, s_tune.white_point, s_tune.contrast, s_tune.brightness, s_tune.lsc,
             s_tune.lsc_tl, s_tune.lsc_tr, s_tune.lsc_bl, s_tune.lsc_br, s_tune.edge_sharpen,
             err == ESP_OK ? "" : " (not all applied)");
    return err;
}

void isp_tune_get(isp_tune_t *out)
{
    if (!s_lock) {
        *out = DEFAULTS;
        return;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    *out = s_tune;
    xSemaphoreGive(s_lock);
}

void isp_tune_defaults(isp_tune_t *out)
{
    *out = DEFAULTS;
}

void isp_tune_state(bool *applied, bool *custom, bool *stored)
{
    if (!s_lock) {
        *applied = *custom = *stored = false;
        return;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    *applied = s_applied;
    *custom = !isp_tune_same(&s_tune, &DEFAULTS);
    *stored = s_stored;
    xSemaphoreGive(s_lock);
}

esp_err_t isp_tune_set(const isp_tune_t *t)
{
    ESP_RETURN_ON_FALSE(valid(t), ESP_ERR_INVALID_ARG, TAG, "value out of range");
    ESP_RETURN_ON_FALSE(s_lock && s_fd >= 0, ESP_ERR_INVALID_STATE, TAG, "ISP not open (camera not started)");
    xSemaphoreTake(s_lock, portMAX_DELAY);
    /* After a failed write the ISP's state is unknown: write every module. */
    esp_err_t err = apply(t, s_applied ? &s_tune : NULL);
    if (err == ESP_OK) {
        if (!lsc_same(t, &s_tune) || t->edge_sharpen != s_tune.edge_sharpen) {
            build_maps(t);
        }
        s_tune = *t;
        s_applied = true;
        err = store(t);
        s_stored = err == ESP_OK;
    } else {
        s_applied = apply(&s_tune, NULL) == ESP_OK;     /* back to the last values that applied */
    }
    xSemaphoreGive(s_lock);
    return err;
}
