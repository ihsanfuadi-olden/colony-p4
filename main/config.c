#include "config.h"

#include <stdio.h>
#include "esp_cam_sensor_types.h"
#include "esp_check.h"
#include "esp_mac.h"
#include "nvs.h"

#define NVS_NS "dome"

/* 62 ms (the Pi's exposure 620) at base gain; the tone curve in isp_tune.c brings it to the reference brightness.
 * Sensor gain made the files much larger for no visible gain. Was 30 ms (0.4.0), 20 ms at 2.125x before that. */
#define DEFAULT_EXPOSURE_US 62000
#define DEFAULT_GAIN_X16    16
#define DEFAULT_BAYER       ESP_CAM_SENSOR_BAYER_BGGR

static const char *TAG = "config";

void config_load(dome_config_t *cfg)
{
    uint8_t mac[6] = {0};
    esp_read_mac(mac, ESP_MAC_ETH);
    /* Whole MAC: unique across a 10k fleet (3 bytes would collide). Domes already set up keep their uid. */
    snprintf(cfg->uid, sizeof(cfg->uid), "p4-%02x%02x%02x%02x%02x%02x", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    cfg->exposure_us = DEFAULT_EXPOSURE_US;
    cfg->gain_x16 = DEFAULT_GAIN_X16;
    cfg->bayer = DEFAULT_BAYER;
    cfg->token[0] = 0;

    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READONLY, &h) != ESP_OK) {
        return;     /* nothing saved yet */
    }
    size_t len = sizeof(cfg->uid);
    nvs_get_str(h, "uid", cfg->uid, &len);
    nvs_get_u32(h, "exp_us", &cfg->exposure_us);
    nvs_get_u32(h, "gain_x16", &cfg->gain_x16);
    nvs_get_u8(h, "bayer", &cfg->bayer);
    len = sizeof(cfg->token);
    nvs_get_str(h, "token", cfg->token, &len);
    nvs_close(h);
}

esp_err_t config_save(const dome_config_t *cfg)
{
    nvs_handle_t h;
    ESP_RETURN_ON_ERROR(nvs_open(NVS_NS, NVS_READWRITE, &h), TAG, "nvs open");
    esp_err_t err = nvs_set_str(h, "uid", cfg->uid);
    if (err == ESP_OK) {
        err = nvs_set_u32(h, "exp_us", cfg->exposure_us);
    }
    if (err == ESP_OK) {
        err = nvs_set_u32(h, "gain_x16", cfg->gain_x16);
    }
    if (err == ESP_OK) {
        err = nvs_set_u8(h, "bayer", cfg->bayer);
    }
    if (err == ESP_OK) {
        err = nvs_set_str(h, "token", cfg->token);
    }
    if (err == ESP_OK) {
        err = nvs_commit(h);
    }
    nvs_close(h);
    return err;
}
