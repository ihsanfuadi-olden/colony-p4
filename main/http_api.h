#pragma once

#include <stdint.h>
#include "esp_err.h"

/*
 * Device HTTP API (port 80). The server pulls recordings and controls the device
 * through it; there is no shell. With a token set (POST /api/setup), every endpoint except
 * /api/status and /api/info needs the X-Dome-Token header.
 *
 *   GET    /api/status                    everything: health, time, camera, recorder, queue, SD
 *   GET    /snapshot.jpg[?q=80&full=1]    recorded 640x480 frame, or full 1280x960 sensor frame
 *   GET    :8081/stream.mjpg[?token=]     MJPEG, 10 fps 640x480 greyscale, max 2 clients (own server, so it
 *                                         never blocks this one); token via X-Dome-Token or ?token=
 *   GET    /api/camera[?exposure_us=&gain=&bayer=]   read / set (persisted) camera settings
 *   GET    /api/record[?enable=0|1]       stop / start recording (not persisted, like the Pi service)
 *   GET    /api/time[?epoch_ms=&tz=&ntp=] read / set clock, timezone, NTP server
 *   GET    /api/config[?uid=]             device id used in segment names (applies after reboot)
 *   GET    /api/segments?where=ram|sd|unsync&limit=N&after=   oldest-first list of segments waiting
 *   GET    /api/segment?name=             download (X-SHA256 header)
 *   DELETE /api/segment?name=&size=       server confirms it stored the segment (size required)
 *   GET    /api/logs[?since=N]            recent log text; X-Log-Next header for the next call
 *   GET    /api/loglevel?tag=*&level=info change log verbosity at runtime
 *   GET    /api/sensor, /api/reg?addr=[&val=]   sensor register diagnostics
 *   GET    /api/reboot
 *   POST   /api/setup  {"timezone","ntp_server","uid"}   onboarding (Pi equivalent: :8080 /setup)
 *   POST   /api/ota    body = p4_dome.bin                firmware update with rollback
 *   POST   /api/ota/confirm                              keep a pending image by hand
 */
esp_err_t http_api_start(void);

/* esp_timer time of the last request that passed the token check (0 if none since boot).
 * /api/status is open, so it does not count. OTA uses it as proof the server can reach us. */
int64_t http_api_last_server_contact_us(void);
