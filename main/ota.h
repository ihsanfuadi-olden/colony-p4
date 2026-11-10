#pragma once

#include <stdbool.h>
#include "esp_err.h"
#include "esp_http_server.h"

/*
 * Network firmware update with rollback (A/B: two app slots, ota_0 and ota_1).
 *   POST /api/ota           body = p4_dome.bin; writes the inactive slot, verifies it, reboots into it.
 *   POST /api/ota/confirm   keep a pending image by hand (normally automatic, see ota.c healthy()).
 * A new image starts "pending verify". It is kept only once it has worked end to end; if it
 * crashes, hangs (watchdog) or fails its local checks for 5 minutes in a row, the previous image
 * boots again. One that only waits for the server keeps recording and waits (ota.c). The running image is never written.
 */

esp_err_t ota_post_handler(httpd_req_t *req);
esp_err_t ota_confirm_handler(httpd_req_t *req);

/* Starts a task that confirms a pending image after it has run healthily. Call first in app_main. */
void ota_confirm_when_healthy(void);

/* "ota_0"/"ota_1" and whether the running image is still pending confirmation. */
const char *ota_running_slot(void);
bool ota_pending_verify(void);
