#include "isp_tune.h"

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <math.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include "esp_check.h"
#include "esp_log.h"
#include "esp_video_device.h"
#include "esp_video_isp_ioctl.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "linux/videodev2.h"
#include "nvs.h"

#define NVS_NS          "dome"
#define NVS_KEY         "isp_tune"
#define TUNE_VERSION    2           /* 1 (0.3.11): no white point, its curve ended at 255 */
#define TUNE_VERSION_V1 1
#define SHARPEN_H_THRESH 56         /* detail above this gets h_coeff (the JSON's value) */
#define SHARPEN_H_RATIO 0.68f       /* h_coeff / m_coeff, as in the JSON (0.425 / 0.625) */

static const char *TAG = "isp_tune";

/* The look ipa/ov5647_dome.json produced before these moved here. One difference remains: the
 * IPA used no colour matrix while the mean luma was below 28, which needs its statistics. */
static const isp_tune_t DEFAULTS = {
    .denoise = 3,           /* 2 at 62 ms; a bit more for the gain of a 20 ms exposure */
    .sharpen = 0.5f,        /* higher gains put black dots in clipped white areas and white noise in bright ones, for no detail gain */
    .sharpen_floor = 6,
    .demosaic = 0.5f,
    .color_matrix = 0.0f,   /* the image is grayscale, so the matrix only adds noise */
    .gamma = 0.68f,
    .contrast = 178,
    .brightness = -66,
    .white_point = 150,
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

/* white_point took padding after brightness, so a version 1 blob has this size too. */
_Static_assert(sizeof(stored_t) == 32, "stored_t must keep the version 1 size");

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
           t->white_point >= 128;
}

bool isp_tune_same(const isp_tune_t *a, const isp_tune_t *b)
{
    return a->denoise == b->denoise && a->sharpen == b->sharpen && a->sharpen_floor == b->sharpen_floor &&
           a->demosaic == b->demosaic && a->color_matrix == b->color_matrix && a->gamma == b->gamma &&
           a->contrast == b->contrast && a->brightness == b->brightness && a->white_point == b->white_point;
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
            /* A white point of 255 is the version 1 look: 0.3.11 can read it if an update rolls back. */
            stored_t s = {.version = t->white_point == 255 ? TUNE_VERSION_V1 : TUNE_VERSION, .tune = *t};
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
    if (err == ESP_OK && len == sizeof(s) && (s.version == TUNE_VERSION_V1 || s.version == TUNE_VERSION)) {
        if (s.version == TUNE_VERSION_V1) {
            s.tune.white_point = 255;       /* the curve it was tuned with */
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
             "to white %u, contrast %u, brightness %d%s", isp_tune_same(&s_tune, &DEFAULTS) ? "defaults" : "stored",
             s_tune.denoise, s_tune.sharpen, s_tune.sharpen_floor, s_tune.demosaic, s_tune.color_matrix,
             s_tune.gamma, s_tune.white_point, s_tune.contrast, s_tune.brightness,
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
