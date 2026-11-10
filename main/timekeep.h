#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

/*
 * Wall-clock handling. Segments are stamped with the monotonic clock at capture and
 * only get a wall-clock name once time is known, so footage recorded before the first
 * sync (same boot) is named exactly, not estimated.
 */

/* Applies the timezone and starts SNTP if a server is configured (both from NVS). */
void timekeep_init(void);

bool timekeep_valid(void);

/* Set from the server (or SNTP). Marks time valid. An error under 1 s is slewed in at 200 ppm
 * (no jump in file names or frame timing); a larger one, or the first set, steps the clock. */
esp_err_t timekeep_set_epoch_ms(int64_t epoch_ms);

/* Moves a valid clock by delta_us (the server measured it, then sends the difference), so a
 * request that waited in a queue cannot set an old time. Same slew/step rule as above. */
esp_err_t timekeep_adjust_us(int64_t delta_us);

typedef struct {
    uint32_t steps;             /* corrections applied at once */
    uint32_t slews;             /* corrections slewed in */
    int64_t last_error_us;      /* reference minus dome at the last correction (positive = dome was behind) */
    int64_t slew_remaining_us;  /* still to be slewed in */
    int64_t freq_ppb;           /* learnt crystal error applied to the clock (kept in NVS) */
} timekeep_info_t;
void timekeep_get_info(timekeep_info_t *out);

/* Number of clock steps so far (cheap; for code that must tell a step from its own jitter). */
uint32_t timekeep_step_count(void);

/* POSIX TZ string, e.g. "UTC0" or "EST5EDT,M3.2.0,M11.1.0". Persisted. */
esp_err_t timekeep_set_tz(const char *tz);
const char *timekeep_tz(void);

/* SNTP server hostname or IP ("" disables). Persisted, applied immediately. */
esp_err_t timekeep_set_ntp_server(const char *server);
const char *timekeep_ntp_server(void);

int64_t timekeep_now_epoch_us(void);

/* Converts a monotonic esp_timer timestamp to epoch microseconds (requires valid time). */
int64_t timekeep_mono_to_epoch_us(int64_t mono_us);

/* "YYYYmmdd-HHMMSS" in local time. */
void timekeep_format_local(int64_t epoch_us, char *out, size_t len);

/* Random per-boot identifier, used to tag segments recorded before time was known. */
uint32_t timekeep_boot_id(void);

/* Saves this boot's clock model ("anchor": offset at a monotonic time and the crystal frequency)
 * in NVS once time is valid, and again when the clock leaves it by 100 ms (a step, a correction).
 * Cheap when nothing changed: call periodically.
 * The last TIMEKEEP_ANCHORS boots are kept, so segments recorded before the clock was set can
 * still be named exactly after a later reboot, as long as that boot got the time at some point. */
#define TIMEKEEP_ANCHORS 16
void timekeep_persist_anchor(void);

/* Epoch of monotonic time mono_us of the given boot, from its saved anchor (frequency included):
 * the current boot once its anchor is saved, or an earlier one. False if that boot never had
 * valid time. */
bool timekeep_boot_epoch(uint32_t boot_id, int64_t mono_us, int64_t *epoch_us);
