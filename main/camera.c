#include "camera.h"

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/time.h>
#include <unistd.h>
#include "driver/i2c_master.h"
#include "esp_check.h"
#include "esp_log.h"
#include "esp_video_device.h"
#include "esp_video_init.h"
#include "esp_video_ioctl.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "isp_tune.h"
#include "linux/videodev2.h"
#include "ov5647_mode.h"

/* Waveshare ESP32-P4-ETH camera connector: SCCB on I2C0 SCL=GPIO8 SDA=GPIO7,
 * no reset/powerdown lines, module has its own oscillator. */
#define CAM_SCCB_PORT     0
#define CAM_SCCB_SCL      8
#define CAM_SCCB_SDA      7
#define CAM_SCCB_FREQ     100000
#define CAM_SENSOR_ADDR   0x36   /* OV5647 7-bit SCCB address */
#define CAM_BUF_COUNT     3      /* one in use by the recorder, two in flight */
#define CAM_DQBUF_TIMEOUT_MS 2000

static const char *TAG = "camera";

static int s_fd = -1;
static uint8_t *s_bufs[CAM_BUF_COUNT];
static camera_info_t s_info;
static bool s_streaming;

/* We own the I2C bus so we can talk to the sensor directly alongside esp_video. */
static i2c_master_bus_handle_t s_i2c_bus;
static i2c_master_dev_handle_t s_sensor;

static esp_err_t open_sccb(void)
{
    i2c_master_bus_config_t bus_cfg = {
        .i2c_port = CAM_SCCB_PORT,
        .sda_io_num = CAM_SCCB_SDA,
        .scl_io_num = CAM_SCCB_SCL,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,
    };
    ESP_RETURN_ON_ERROR(i2c_new_master_bus(&bus_cfg, &s_i2c_bus), TAG, "I2C bus");

    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = CAM_SENSOR_ADDR,
        .scl_speed_hz = CAM_SCCB_FREQ,
    };
    return i2c_master_bus_add_device(s_i2c_bus, &dev_cfg, &s_sensor);
}

esp_err_t camera_read_reg(uint16_t reg, uint8_t *val)
{
    ESP_RETURN_ON_FALSE(s_sensor, ESP_ERR_INVALID_STATE, TAG, "no sensor handle");
    uint8_t addr[2] = {reg >> 8, reg & 0xff};
    return i2c_master_transmit_receive(s_sensor, addr, sizeof(addr), val, 1, 100);
}

/* Frame length in lines. Over the lock's range (4893..4943 = 0x131d..0x134f) only the low byte
 * changes, so one register write updates it atomically. UINT32_MAX = not known. */
static uint32_t s_vts = OV5647_MODE_VTS;

static esp_err_t write_reg_ms(uint16_t reg, uint8_t val, int timeout_ms)
{
    ESP_RETURN_ON_FALSE(s_sensor, ESP_ERR_INVALID_STATE, TAG, "no sensor handle");
    if (reg == 0x380e || reg == 0x380f) {
        s_vts = UINT32_MAX;     /* until camera_set_vts confirms both bytes */
    }
    uint8_t buf[3] = {reg >> 8, reg & 0xff, val};
    return i2c_master_transmit(s_sensor, buf, sizeof(buf), timeout_ms);
}

esp_err_t camera_write_reg(uint16_t reg, uint8_t val)
{
    return write_reg_ms(reg, val, 100);
}

esp_err_t camera_set_exposure_us(uint32_t us)
{
    uint32_t lines = (uint32_t)(((uint64_t)us * 1000 + OV5647_MODE_LINE_NS / 2) / OV5647_MODE_LINE_NS);
    if (lines < 1) {
        lines = 1;
    } else if (lines > OV5647_MODE_MAX_EXP_LINES) {
        lines = OV5647_MODE_MAX_EXP_LINES;
    }
    /* 0x3500-0x3502 hold the exposure in 1/16 lines; group hold makes the three writes land together. */
    uint32_t v = lines << 4;
    esp_err_t err = ESP_FAIL;
    for (int i = 0; i < 2 && err != ESP_OK; i++) {     /* a new start replaces a partly written group */
        err = camera_write_reg(0x3208, 0x00);
        err |= camera_write_reg(0x3500, (v >> 16) & 0x0f);
        err |= camera_write_reg(0x3501, (v >> 8) & 0xff);
        err |= camera_write_reg(0x3502, v & 0xf0);
        err |= camera_write_reg(0x3208, 0x10);
        err |= camera_write_reg(0x3208, 0xa0);
    }
    if (err != ESP_OK) {
        /* A group left open would hold every later sensor write, the frame-rate lock's too. What
         * landed is unknown: report what the sensor has. */
        camera_write_reg(0x3208, 0x10);
        camera_write_reg(0x3208, 0xa0);
        uint8_t r0, r1, r2;
        if (camera_read_reg(0x3500, &r0) == ESP_OK && camera_read_reg(0x3501, &r1) == ESP_OK &&
            camera_read_reg(0x3502, &r2) == ESP_OK) {
            uint32_t got = (((uint32_t)(r0 & 0x0f) << 16) | ((uint32_t)r1 << 8) | r2) >> 4;
            s_info.exposure_us = (uint32_t)(((uint64_t)got * OV5647_MODE_LINE_NS) / 1000);
        }
        ESP_LOGE(TAG, "exposure write failed");
        return ESP_FAIL;
    }

    s_info.exposure_us = (uint32_t)(((uint64_t)lines * OV5647_MODE_LINE_NS) / 1000);
    return ESP_OK;
}

esp_err_t camera_set_vts(uint32_t vts)
{
    ESP_RETURN_ON_FALSE(vts >= OV5647_MODE_VTS - OV5647_LOCK_MAX_LINES && vts <= OV5647_MODE_VTS + OV5647_LOCK_MAX_LINES,
                        ESP_ERR_INVALID_ARG, TAG, "vts out of range");
    /* Short timeout: this runs in the recorder loop (a 3-byte write takes well under 1 ms). */
    esp_err_t err = ESP_OK;
    if ((vts >> 8) != (s_vts >> 8)) {
        err = write_reg_ms(0x380e, vts >> 8, 20);
    }
    err |= write_reg_ms(0x380f, vts & 0xff, 20);
    if (err == ESP_OK) {
        s_vts = vts;
    }
    return err == ESP_OK ? ESP_OK : ESP_FAIL;
}

esp_err_t camera_set_gain_x16(uint32_t gain_x16)
{
    if (gain_x16 < 16) {
        gain_x16 = 16;
    } else if (gain_x16 > 0x3ff) {
        gain_x16 = 0x3ff;
    }
    esp_err_t err = camera_write_reg(0x350a, (gain_x16 >> 8) & 0x03);
    err |= camera_write_reg(0x350b, gain_x16 & 0xff);
    ESP_RETURN_ON_FALSE(err == ESP_OK, ESP_FAIL, TAG, "gain write failed");

    s_info.gain_x16 = gain_x16;
    return ESP_OK;
}

static esp_err_t open_capture(esp_cam_sensor_bayer_pattern_t bayer)
{
    s_fd = open(ESP_VIDEO_MIPI_CSI_DEVICE_NAME, O_RDONLY);
    ESP_RETURN_ON_FALSE(s_fd >= 0, ESP_FAIL, TAG, "open %s failed (errno %d)", ESP_VIDEO_MIPI_CSI_DEVICE_NAME, errno);

    struct v4l2_capability cap = {0};
    ESP_RETURN_ON_FALSE(ioctl(s_fd, VIDIOC_QUERYCAP, &cap) == 0, ESP_FAIL, TAG, "QUERYCAP");
    strlcpy(s_info.sensor, (const char *)cap.card, sizeof(s_info.sensor));

    /* Replace the driver's default mode with the dome mode before any buffers exist. */
    const esp_cam_sensor_format_t *mode = ov5647_mode_960p10(bayer);
    ESP_RETURN_ON_FALSE(ioctl(s_fd, VIDIOC_S_SENSOR_FMT, mode) == 0, ESP_FAIL, TAG, "S_SENSOR_FMT");
    s_info.fps = mode->fps;
    s_info.bayer = bayer;
    ESP_LOGI(TAG, "sensor mode %s, bayer %s", mode->name, ov5647_bayer_name(bayer));

    /* ISP output: packed YUV420 (O_UYY_E_VYY), the native input of the PPA and H.264 encoder. */
    struct v4l2_format fmt = {.type = V4L2_BUF_TYPE_VIDEO_CAPTURE};
    ESP_RETURN_ON_FALSE(ioctl(s_fd, VIDIOC_G_FMT, &fmt) == 0, ESP_FAIL, TAG, "G_FMT");
    fmt.fmt.pix.pixelformat = V4L2_PIX_FMT_YUV420;
    /* Limited range (16-235), what decoders assume for H.264 without a range flag.
     * Measured on the recorded colour-bar pattern: white Y=235, black Y=16. */
    fmt.fmt.pix.quantization = V4L2_QUANTIZATION_LIM_RANGE;
    ESP_RETURN_ON_FALSE(ioctl(s_fd, VIDIOC_S_FMT, &fmt) == 0, ESP_FAIL, TAG, "S_FMT YUV420");
    s_info.width = fmt.fmt.pix.width;
    s_info.height = fmt.fmt.pix.height;
    s_info.pixfmt = fmt.fmt.pix.pixelformat;
    ESP_LOGI(TAG, "capture %" PRIu32 "x%" PRIu32 " YUV420", s_info.width, s_info.height);

    struct v4l2_requestbuffers req = {
        .count = CAM_BUF_COUNT,
        .type = V4L2_BUF_TYPE_VIDEO_CAPTURE,
        .memory = V4L2_MEMORY_MMAP,
    };
    ESP_RETURN_ON_FALSE(ioctl(s_fd, VIDIOC_REQBUFS, &req) == 0, ESP_FAIL, TAG, "REQBUFS");

    for (int i = 0; i < CAM_BUF_COUNT; i++) {
        struct v4l2_buffer buf = {
            .type = V4L2_BUF_TYPE_VIDEO_CAPTURE,
            .memory = V4L2_MEMORY_MMAP,
            .index = i,
        };
        ESP_RETURN_ON_FALSE(ioctl(s_fd, VIDIOC_QUERYBUF, &buf) == 0, ESP_FAIL, TAG, "QUERYBUF");
        s_bufs[i] = mmap(NULL, buf.length, PROT_READ | PROT_WRITE, MAP_SHARED, s_fd, buf.m.offset);
        ESP_RETURN_ON_FALSE(s_bufs[i] != MAP_FAILED && s_bufs[i] != NULL, ESP_ERR_NO_MEM, TAG, "mmap");
        ESP_RETURN_ON_FALSE(ioctl(s_fd, VIDIOC_QBUF, &buf) == 0, ESP_FAIL, TAG, "QBUF");
    }

    /* Bounded wait so a stalled sensor is reported instead of blocking forever. */
    struct timeval tmo = {.tv_sec = CAM_DQBUF_TIMEOUT_MS / 1000, .tv_usec = (CAM_DQBUF_TIMEOUT_MS % 1000) * 1000};
    ioctl(s_fd, VIDIOC_S_DQBUF_TIMEOUT, &tmo);

    int type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    ESP_RETURN_ON_FALSE(ioctl(s_fd, VIDIOC_STREAMON, &type) == 0, ESP_FAIL, TAG, "STREAMON");
    return ESP_OK;
}

esp_err_t camera_start(const dome_config_t *cfg_in)
{
    ESP_RETURN_ON_ERROR(open_sccb(), TAG, "SCCB setup");

    esp_video_init_csi_config_t csi_cfg = {
        .sccb_config = {
            .init_sccb = false,
            .i2c_handle = s_i2c_bus,
            .freq = CAM_SCCB_FREQ,
        },
        .reset_pin = -1,
        .pwdn_pin = -1,
    };
    esp_video_init_config_t cfg = {.csi = &csi_cfg};
    ESP_RETURN_ON_ERROR(esp_video_init(&cfg), TAG, "esp_video_init (sensor not detected?)");
    ESP_RETURN_ON_ERROR(open_capture((esp_cam_sensor_bayer_pattern_t)cfg_in->bayer), TAG, "capture setup");

    /* Streaming start rewrites the mode table, so apply exposure and gain afterwards. A failed
     * write (one SCCB glitch) is retried; if it still fails the camera records anyway at the mode
     * table's values: not starting the recorder would leave the dome idle with nothing to retry. */
    esp_err_t exp_err = ESP_FAIL, gain_err = ESP_FAIL;
    for (int i = 0; i < 3 && (exp_err != ESP_OK || gain_err != ESP_OK); i++) {
        if (i) {
            vTaskDelay(pdMS_TO_TICKS(50));
        }
        exp_err = exp_err == ESP_OK ? ESP_OK : camera_set_exposure_us(cfg_in->exposure_us);
        gain_err = gain_err == ESP_OK ? ESP_OK : camera_set_gain_x16(cfg_in->gain_x16);
    }
    if (exp_err != ESP_OK || gain_err != ESP_OK) {
        ESP_LOGE(TAG, "exposure/gain not applied (%s / %s): recording with the sensor's mode values",
                 esp_err_to_name(exp_err), esp_err_to_name(gain_err));
    }
    ESP_LOGI(TAG, "exposure %" PRIu32 " us, gain %.2fx", s_info.exposure_us, s_info.gain_x16 / 16.0);

    if (isp_tune_start() != ESP_OK) {
        ESP_LOGW(TAG, "image tuning not (fully) applied: the ISP keeps its own values for the rest");
    }

    s_streaming = true;
    return ESP_OK;
}

bool camera_ready(void)
{
    return s_streaming;
}

void camera_get_info(camera_info_t *out)
{
    *out = s_info;
}

esp_err_t camera_get_frame(camera_frame_t *f)
{
    struct v4l2_buffer buf = {
        .type = V4L2_BUF_TYPE_VIDEO_CAPTURE,
        .memory = V4L2_MEMORY_MMAP,
    };
    if (ioctl(s_fd, VIDIOC_DQBUF, &buf) != 0) {
        return ESP_ERR_TIMEOUT;
    }
    f->index = buf.index;
    f->data = s_bufs[buf.index];
    f->len = buf.bytesused;
    return ESP_OK;
}

void camera_put_frame(const camera_frame_t *f)
{
    struct v4l2_buffer buf = {
        .type = V4L2_BUF_TYPE_VIDEO_CAPTURE,
        .memory = V4L2_MEMORY_MMAP,
        .index = f->index,
    };
    ioctl(s_fd, VIDIOC_QBUF, &buf);
}
