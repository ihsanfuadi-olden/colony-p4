#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "config.h"
#include "esp_err.h"

/*
 * OV5647 on MIPI-CSI through the ESP32-P4 ISP. The sensor runs the dome mode
 * (ov5647_mode.h) with firmware-controlled exposure and gain; the ISP outputs
 * packed YUV420 at the sensor resolution. Frames have a single consumer (the recorder).
 */

typedef struct {
    char sensor[32];        /* V4L2 card name reported by esp_video */
    uint32_t width;
    uint32_t height;
    uint32_t pixfmt;        /* V4L2 fourcc */
    uint32_t fps;
    uint32_t exposure_us;   /* actual value after rounding to whole lines */
    uint32_t gain_x16;      /* 16 = 1x */
    uint8_t bayer;          /* esp_cam_sensor_bayer_pattern_t given to the ISP */
} camera_info_t;

typedef struct {
    int index;
    uint8_t *data;
    size_t len;
} camera_frame_t;

esp_err_t camera_start(const dome_config_t *cfg);
bool camera_ready(void);
void camera_get_info(camera_info_t *out);

/* Blocks for the next frame (ESP_ERR_TIMEOUT after 2 s); return it with camera_put_frame(). */
esp_err_t camera_get_frame(camera_frame_t *f);
void camera_put_frame(const camera_frame_t *f);

/* Live exposure/gain changes; values are clamped to what the mode allows. */
esp_err_t camera_set_exposure_us(uint32_t us);
esp_err_t camera_set_gain_x16(uint32_t gain_x16);

/* Frame length in lines (OV5647_MODE_VTS +/- OV5647_LOCK_MAX_LINES), for the frame-rate lock. */
esp_err_t camera_set_vts(uint32_t vts);

/* Direct OV5647 register access (16-bit address, 8-bit value) for diagnostics and tuning. */
esp_err_t camera_read_reg(uint16_t reg, uint8_t *val);
esp_err_t camera_write_reg(uint16_t reg, uint8_t val);
