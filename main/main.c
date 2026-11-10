/*
 * p4-dome: ESP32-P4 replacement for the Pi dome recorder.
 * Ethernet + OV5647 (10 fps, manual exposure) -> H.264 640x480 10 s MP4 segments
 * -> RAM queue with SD spillover -> pulled by the server over HTTP.
 */
#include "camera.h"
#include "config.h"
#include "esp_app_desc.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "http_api.h"
#include "isp_tune.h"
#include "logbuf.h"
#include "net_eth.h"
#include "nvs_flash.h"
#include "ota.h"
#include "recorder.h"
#include "segq.h"
#include "storage.h"
#include "timekeep.h"

static const char *TAG = "main";


#if P4DOME_FAULT_crash
/* Test build: crash after boot so the bootloader must roll back an unconfirmed OTA image. */
static void fault_crash_task(void *arg)
{
    vTaskDelay(pdMS_TO_TICKS(8000));
    ESP_LOGE(TAG, "FAULT TEST: deliberate crash");
    abort();
}
#endif

static void init_nvs(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);
}

void app_main(void)
{
    logbuf_init();
    ota_confirm_when_healthy();     /* first: an update that hangs during init still rolls back */
    init_nvs();
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    /* A failed Ethernet start must not abort, nor ever reboot the dome: recording to RAM and SD
     * matters more than the network (a power cycle retries it). */
    esp_err_t net = net_eth_start();
    if (net != ESP_OK) {
        ESP_LOGE(TAG, "Ethernet start failed: %s; recording to SD without a network", esp_err_to_name(net));
    }

    dome_config_t cfg;
    config_load(&cfg);
    ESP_LOGI(TAG, "device uid %s", cfg.uid);
    timekeep_init();
    isp_tune_init();

    /* Keep the network up even if the camera or SD fails, so we can still diagnose them. */
    esp_err_t cam = camera_start(&cfg);
    if (cam != ESP_OK) {
        ESP_LOGE(TAG, "camera start failed: %s", esp_err_to_name(cam));
    }
    storage_mount();
    ESP_ERROR_CHECK(segq_init(cfg.uid));
#if P4DOME_FAULT_crash
    xTaskCreate(fault_crash_task, "fault", 2048, NULL, 5, NULL);
#endif
#if P4DOME_FAULT_norecord
    ESP_LOGE(TAG, "FAULT TEST: recorder not started");
#else
    if (cam != ESP_OK) {
        recorder_start_failed("camera start failed");
    } else {
        esp_err_t rec = recorder_start();
        if (rec != ESP_OK) {
            ESP_LOGE(TAG, "recorder start failed: %s", esp_err_to_name(rec));
            recorder_start_failed("recorder start failed");
        }
    }
#endif

    /* Same rule as Ethernet: without the API the dome still records to RAM and SD. */
    esp_err_t http = http_api_start();
    if (http != ESP_OK) {
        ESP_LOGE(TAG, "HTTP API start failed: %s; recording without the API", esp_err_to_name(http));
    }

    if (net != ESP_OK) {
        return;
    }
    if (net_eth_wait_ip(60000)) {
        esp_netif_ip_info_t ip;
        esp_netif_get_ip_info(net_eth_netif(), &ip);
        ESP_LOGI(TAG, "ready: http://" IPSTR "/api/status", IP2STR(&ip.ip));
    } else {
        ESP_LOGW(TAG, "no IP yet (is the Ethernet cable connected?)");
    }
    if (net_eth_mdns_start(cfg.uid, esp_app_get_description()->version) != ESP_OK) {
        ESP_LOGW(TAG, "mDNS unavailable");
    }
}
