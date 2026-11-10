#include "ota.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "esp_timer.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "http_api.h"
#include "recorder.h"
#include "segq.h"
#include "timekeep.h"

#define OTA_CHUNK          (16 * 1024)
#define MAX_RECV_TIMEOUTS  3        /* httpd recv timeout is 5 s */
#define HEALTHY_SEGMENTS   3        /* 30 s of finished segments */
#define HEALTHY_IDLE_FRAMES 300     /* 30 s of camera frames while recording is stopped */
#define CONFIRM_TIMEOUT_S  300
#define WAITING_LOG_S      3600     /* local checks pass, only the server has not pulled yet: say so hourly */

static const char *TAG = "ota";

/* A confirm by the server and the rollback decision both rewrite otadata: one at a time, and no
 * confirm once the rollback is committed (it would be reported as kept, then undone). Created
 * only while an image is pending. */
static SemaphoreHandle_t s_verify_lock;
static bool s_rolling_back;
/* An update is written and the reboot into it is under way: a second upload would erase it. */
static bool s_update_written;

const char *ota_running_slot(void)
{
    const esp_partition_t *p = esp_ota_get_running_partition();
    return p ? p->label : "?";
}

bool ota_pending_verify(void)
{
    esp_ota_img_states_t state;
    return esp_ota_get_state_partition(esp_ota_get_running_partition(), &state) == ESP_OK &&
           state == ESP_OTA_IMG_PENDING_VERIFY;
}

static void reboot_task(void *arg)
{
    vTaskDelay(pdMS_TO_TICKS(500));
    segq_prepare_restart(10000);    /* keep the RAM queue across the restart */
    esp_restart();
}

esp_err_t ota_post_handler(httpd_req_t *req)
{
    if (s_update_written) {
        httpd_resp_set_status(req, "409 Conflict");
        return httpd_resp_sendstr(req, "an update is written; the dome is restarting into it");
    }
    const esp_partition_t *target = esp_ota_get_next_update_partition(NULL);
    if (!target || req->content_len == 0 || req->content_len > target->size) {
        return httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "no OTA slot or bad image size");
    }
    char *buf = heap_caps_malloc(OTA_CHUNK, MALLOC_CAP_SPIRAM);
    if (!buf) {
        return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, "no memory");
    }

    ESP_LOGI(TAG, "update to %s, %u bytes", target->label, (unsigned)req->content_len);
    esp_ota_handle_t ota = 0;
    /* Erase only what the image needs, not the whole 4 MB slot (shorter flash stalls). */
    esp_err_t err = esp_ota_begin(target, req->content_len, &ota);
    size_t remaining = req->content_len;
    int timeouts = 0;
    while (err == ESP_OK && remaining > 0) {
        int n = httpd_req_recv(req, buf, remaining < OTA_CHUNK ? remaining : OTA_CHUNK);
        if (n == HTTPD_SOCK_ERR_TIMEOUT) {
            /* The sender vanished (cable pulled, laptop asleep): give up instead of holding
             * the only HTTP task forever. */
            if (++timeouts >= MAX_RECV_TIMEOUTS) {
                err = ESP_ERR_TIMEOUT;
                break;
            }
            continue;
        }
        if (n <= 0) {
            err = ESP_FAIL;
            break;
        }
        timeouts = 0;
        err = esp_ota_write(ota, buf, n);
        remaining -= n;
    }
    free(buf);
    if (err == ESP_OK) {
        err = esp_ota_end(ota);     /* verifies the image */
    } else if (ota) {
        esp_ota_abort(ota);
    }
    if (err == ESP_OK) {
        err = esp_ota_set_boot_partition(target);
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "update failed: %s", esp_err_to_name(err));
        return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, esp_err_to_name(err));
    }

    ESP_LOGI(TAG, "update written, rebooting into %s", target->label);
    s_update_written = true;    /* httpd is one task: the next upload sees it */
    httpd_resp_sendstr(req, "{\"updated\":true,\"rebooting\":true}");
    if (xTaskCreate(reboot_task, "ota_reboot", 6144, NULL, 5, NULL) != pdPASS) {
        reboot_task(NULL);      /* no memory for the task: restart from here */
    }
    return ESP_OK;
}

/* POST /api/ota/confirm: the server keeps a pending image by hand (e.g. after checking it
 * itself). Normally not needed: confirm_task does this once the image is healthy. */
esp_err_t ota_confirm_handler(httpd_req_t *req)
{
    if (s_verify_lock) {
        xSemaphoreTake(s_verify_lock, portMAX_DELAY);
    }
    if (s_rolling_back) {
        if (s_verify_lock) {
            xSemaphoreGive(s_verify_lock);
        }
        httpd_resp_set_status(req, "409 Conflict");
        return httpd_resp_sendstr(req, "image is being rolled back");
    }
    bool was_pending = ota_pending_verify();
    esp_err_t err = was_pending ? esp_ota_mark_app_valid_cancel_rollback() : ESP_OK;
    if (s_verify_lock) {
        xSemaphoreGive(s_verify_lock);
    }
    if (err != ESP_OK) {
        return httpd_resp_send_err(req, HTTPD_500_INTERNAL_SERVER_ERROR, esp_err_to_name(err));
    }
    if (was_pending) {
        ESP_LOGW(TAG, "image in %s confirmed by the server", ota_running_slot());
    }
    char body[64];
    snprintf(body, sizeof(body), "{\"confirmed\":true,\"was_pending\":%s}", was_pending ? "true" : "false");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_sendstr(req, body);
}

/* Healthy = the whole chain works end to end on this image:
 *   - the clock is valid
 *   - recording: 3 segments (30 s) finished without a segment error, and the server pulled and
 *     deleted at least one segment recorded in this boot (proves recording, queueing, the
 *     segment API and the network all work)
 *   - recording stopped by the operator: the camera keeps delivering frames
 *   - an authenticated server request within the last minute
 * An image that breaks any of these is never kept, so it can always be replaced.
 * The SD card is not part of it: a dome whose card is dead, missing or not FAT32 must still take
 * updates. Status reports the card (sd.health), and releases are QA'd and rolled out in stages,
 * which is what catches an image that breaks the card. */
typedef enum {
    NOT_HEALTHY,
    WAITING_FOR_SCAN,       /* recording works; the SD backlog scan is still running */
    WAITING_FOR_SERVER,     /* everything local works; the server has not pulled or called yet */
    HEALTHY,
} health_t;

static health_t health(void)
{
    recorder_stats_t rs;
    recorder_get_stats(&rs);
    segq_stats_t qs;
    segq_get_stats(&qs);
    int64_t contact = http_api_last_server_contact_us();
    bool server = contact && esp_timer_get_time() - contact < 60 * 1000000LL;
    /* 3 good segments in a row: one transient error (a dropped hand-off) must not doom the image. */
    static uint32_t errors_seen, segments_at_error;
    if (rs.segment_errors != errors_seen) {
        errors_seen = rs.segment_errors;
        segments_at_error = rs.segments;
    }
    bool recording = rs.enabled && rs.segments - segments_at_error >= HEALTHY_SEGMENTS;
    bool idle = !rs.enabled && !rs.camera_failed && rs.frames >= HEALTHY_IDLE_FRAMES &&
                rs.last_frame_age_ms < 2000;
    if (!timekeep_valid() || !(recording || idle)) {
        return NOT_HEALTHY;
    }
    /* Not kept before the boot scan has run (an image that crashes in it must roll back), but a
     * month of files can take longer than CONFIRM_TIMEOUT_S, so this counts as waiting. A card
     * that fails ends the scan early. */
    if (!segq_ready()) {
        return WAITING_FOR_SCAN;
    }
    return server && (idle || qs.delivered_ram >= 1) ? HEALTHY : WAITING_FOR_SERVER;
}

static void confirm_task(void *arg)
{
    health_t h = NOT_HEALTHY;
    int failing_s = 0;
    for (int s = 0;; s++) {
        if (!ota_pending_verify()) {
            vTaskDelete(NULL);      /* confirmed by the server (/api/ota/confirm) */
        }
        h = health();
        if (h == HEALTHY) {
            esp_err_t err = esp_ota_mark_app_valid_cancel_rollback();
            if (err == ESP_OK) {
                ESP_LOGI(TAG, "new image confirmed (%s)", ota_running_slot());
                vTaskDelete(NULL);
            }
            ESP_LOGE(TAG, "marking the image valid failed: %s (retrying)", esp_err_to_name(err));
        }
        /* An image that records fine but whose server is frozen, paused (disk full) or
         * restarting, or whose SD scan is still running, waits as long as it takes: rolling
         * back means a restart, and a restart loses video. One not working locally for
         * CONFIRM_TIMEOUT_S in a row is rolled back (a brief bad reading after a long wait for
         * the server must not undo it). While it waits, a restart for any reason still rolls
         * back, and the dome refuses another update until it is confirmed. */
        failing_s = h == NOT_HEALTHY ? failing_s + 1 : 0;
        if (failing_s >= CONFIRM_TIMEOUT_S) {
            break;
        }
        if (s > 0 && s % WAITING_LOG_S == 0) {
            ESP_LOGW(TAG, "new image still unconfirmed after %d h (%s)", s / 3600,
                     h == WAITING_FOR_SERVER ? "no segment pulled by the server yet" :
                     h == WAITING_FOR_SCAN ? "SD scan still running" : "local check failing");
        }
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
    ESP_LOGE(TAG, "new image not healthy for %d s, rolling back", CONFIRM_TIMEOUT_S);
    segq_prepare_restart(10000);
    xSemaphoreTake(s_verify_lock, portMAX_DELAY);   /* held to the reset: a confirm now gets 409 */
    s_rolling_back = true;
    if (!ota_pending_verify()) {
        /* The server confirmed it by hand during the flush: keep it. The queue stays locked
         * after the flush, so restart anyway. */
        ESP_LOGW(TAG, "confirmed during the rollback flush, keeping %s", ota_running_slot());
        esp_restart();
    }
    esp_ota_mark_app_invalid_rollback_and_reboot();
    esp_restart();      /* only reached if marking failed; a reset while pending still rolls back */
}

/* Call first thing in app_main, so an image that hangs during init is rolled back too. */
void ota_confirm_when_healthy(void)
{
    if (ota_pending_verify()) {
        ESP_LOGW(TAG, "running unconfirmed image in %s", ota_running_slot());
        s_verify_lock = xSemaphoreCreateMutex();
        if (!s_verify_lock || xTaskCreate(confirm_task, "ota_confirm", 6144, NULL, 3, NULL) != pdPASS) {
            ESP_LOGE(TAG, "no confirm task: the image stays pending (rolled back at the next reset)");
        }
    }
}
