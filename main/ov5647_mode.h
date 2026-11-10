#pragma once

#include "esp_cam_sensor_types.h"

/*
 * Dome capture mode for the OV5647: 1280x960, 2x2 binned (2560x1920 array window),
 * RAW10 over 2-lane MIPI, 10 fps, sensor AEC/AGC disabled (exposure and gain are
 * set explicitly by the firmware, like the Pi recorder's fixed-exposure setup).
 */

#define OV5647_MODE_WIDTH        1280
#define OV5647_MODE_HEIGHT       960
#define OV5647_MODE_FPS          10
#define OV5647_MODE_PCLK_HZ      88333333
#define OV5647_MODE_HTS          1796
#define OV5647_MODE_VTS          4918                     /* PCLK / (HTS * 10 fps) */
#define OV5647_MODE_LINE_NS      20332                    /* HTS / PCLK */
#define OV5647_LOCK_MAX_LINES    25                       /* frame-rate lock trims VTS by up to this */
#define OV5647_MODE_MAX_EXP_LINES (OV5647_MODE_VTS - OV5647_LOCK_MAX_LINES - 4)   /* exposure stays below VTS */

const esp_cam_sensor_format_t *ov5647_mode_960p10(esp_cam_sensor_bayer_pattern_t bayer);

const char *ov5647_bayer_name(esp_cam_sensor_bayer_pattern_t bayer);
