#pragma once

#include <stdint.h>
#include "esp_err.h"

/* Persistent device settings (NVS namespace "dome"). */

typedef struct {
    char uid[32];           /* device id used in segment names; default "p4-" + the 12 hex digits of the MAC */
    uint32_t exposure_us;   /* sensor exposure time */
    uint32_t gain_x16;      /* sensor gain, 16 = 1x */
    uint8_t bayer;          /* esp_cam_sensor_bayer_pattern_t; applied at boot */
    char token[65];         /* API token (X-Dome-Token); empty = API open */
} dome_config_t;

void config_load(dome_config_t *cfg);
esp_err_t config_save(const dome_config_t *cfg);
