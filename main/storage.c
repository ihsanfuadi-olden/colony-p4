#include "storage.h"

#include <string.h>
#include "driver/sdmmc_host.h"
#include "esp_check.h"
#include "esp_log.h"
#include "esp_vfs_fat.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "nvs.h"
#include "sd_pwr_ctrl_by_on_chip_ldo.h"
#include "sdmmc_cmd.h"

/* Waveshare ESP32-P4-ETH: 4-bit SD on GPIO43 CLK, 44 CMD, 39-42 D0-D3,
 * card I/O powered from the P4's on-chip LDO channel 4. */
#define SD_PIN_CLK     43
#define SD_PIN_CMD     44
#define SD_PIN_D0      39
#define SD_PIN_D1      40
#define SD_PIN_D2      41
#define SD_PIN_D3      42
#define SD_LDO_CHAN    4

static const char *TAG = "storage";

static sdmmc_card_t *s_card;
static sd_pwr_ctrl_handle_t s_pwr;
static SemaphoreHandle_t s_lock;    /* mount state vs. status readers on other tasks */

static void lock(void)
{
    if (!s_lock) {
        s_lock = xSemaphoreCreateMutex();   /* first call is storage_mount() in app_main */
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
}

static void unlock(void)
{
    xSemaphoreGive(s_lock);
}

static esp_err_t mount_locked(void)
{
    sdmmc_host_t host = SDMMC_HOST_DEFAULT();
    host.max_freq_khz = SDMMC_FREQ_HIGHSPEED;

    if (!s_pwr) {
        sd_pwr_ctrl_ldo_config_t ldo_cfg = {.ldo_chan_id = SD_LDO_CHAN};
        ESP_RETURN_ON_ERROR(sd_pwr_ctrl_new_on_chip_ldo(&ldo_cfg, &s_pwr), TAG, "SD LDO");
    }
    host.pwr_ctrl_handle = s_pwr;

    sdmmc_slot_config_t slot = SDMMC_SLOT_CONFIG_DEFAULT();
    slot.width = 4;
    slot.clk = SD_PIN_CLK;
    slot.cmd = SD_PIN_CMD;
    slot.d0 = SD_PIN_D0;
    slot.d1 = SD_PIN_D1;
    slot.d2 = SD_PIN_D2;
    slot.d3 = SD_PIN_D3;
    slot.flags |= SDMMC_SLOT_FLAG_INTERNAL_PULLUP;

    esp_vfs_fat_sdmmc_mount_config_t mount_cfg = {
        .format_if_mount_failed = false,
        .max_files = 8,
        .allocation_unit_size = 16 * 1024,
    };
    esp_err_t err = esp_vfs_fat_sdmmc_mount(STORAGE_MOUNT_POINT, &host, &slot, &mount_cfg, &s_card);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "SD mount failed: %s (card missing, or not FAT32?)", esp_err_to_name(err));
        s_card = NULL;
        return err;
    }
    sdmmc_card_print_info(stdout, s_card);
    if (!storage_card_expected()) {
        nvs_handle_t h;
        if (nvs_open("dome", NVS_READWRITE, &h) == ESP_OK) {
            nvs_set_u8(h, "had_sd", 1);
            nvs_commit(h);
            nvs_close(h);
        }
    }
    return ESP_OK;
}

bool storage_card_expected(void)
{
    uint8_t had = 0;
    nvs_handle_t h;
    if (nvs_open("dome", NVS_READONLY, &h) == ESP_OK) {
        nvs_get_u8(h, "had_sd", &had);
        nvs_close(h);
    }
    return had != 0;
}

esp_err_t storage_mount(void)
{
    lock();
    esp_err_t err = s_card ? ESP_OK : mount_locked();
    unlock();
    return err;
}

esp_err_t storage_remount(void)
{
    lock();
    if (s_card) {
        esp_vfs_fat_sdcard_unmount(STORAGE_MOUNT_POINT, s_card);
        s_card = NULL;
    }
    esp_err_t err = mount_locked();
    unlock();
    return err;
}

bool storage_mounted(void)
{
    return s_card != NULL;
}

static storage_info_t s_info_cache;     /* last storage_get_info result, under s_info_mux */
static portMUX_TYPE s_info_mux = portMUX_INITIALIZER_UNLOCKED;

void storage_get_info(storage_info_t *out)
{
    memset(out, 0, sizeof(*out));
    lock();
    if (s_card) {
        out->mounted = true;
        strlcpy(out->name, s_card->cid.name, sizeof(out->name));
        esp_vfs_fat_info(STORAGE_MOUNT_POINT, &out->total_bytes, &out->free_bytes);
    }
    unlock();
    portENTER_CRITICAL(&s_info_mux);
    s_info_cache = *out;
    portEXIT_CRITICAL(&s_info_mux);
}

void storage_get_info_cached(storage_info_t *out)
{
    /* Not s_lock: storage_get_info holds it through FatFs, and remounts through card retries. */
    portENTER_CRITICAL(&s_info_mux);
    *out = s_info_cache;
    portEXIT_CRITICAL(&s_info_mux);
    out->mounted = s_card != NULL;
}
