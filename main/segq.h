#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

/*
 * Finished segments waiting for the server.
 *
 * The recorder hands segments over without taking any lock (a FreeRTOS queue), so a slow or
 * stalling SD card can never block recording. A worker task names them, keeps them in PSRAM
 * (like /dev/shm on the Pi) and, when more than SEGQ_RAM_MAX_SEGMENTS are waiting (server slow
 * or down) or PSRAM runs short, spills the oldest to SD under /sdcard/p4dome/backlog/YYYYmmdd/HH/.
 * Segments leave the device only when the server deletes them after storing them, so the SD
 * card holds exactly what the server is missing. If the card passes SEGQ_DISK_HIGH_PCT, the
 * oldest backlog files are deleted down to SEGQ_DISK_LOW_PCT (Pi recorder: 85% / 75%), a
 * bounded number per second.
 *
 * Names follow the Pi recorder: <uid>_video_YYYYmmdd-HHMMSS.mp4 (local time of the first
 * frame). Existing files are never overwritten: a name already used in RAM or on SD (clock
 * stepped back, DST fall-back) is bumped by whole seconds.
 *
 * Segments recorded before the clock is valid go to /sdcard/p4dome/unsync/<boot>/<hour>/ as
 * <boot>_<monotonic us>.mp4 if they have to leave RAM. They get their real name once that boot
 * has valid time, also after a reboot (the boot's time anchor is kept in NVS). Files from a boot
 * that never had valid time cannot be named; they are listed separately (where=unsync) so the
 * server can keep them for manual review.
 *
 * Every file carries a SHA-256 of its content (see mp4_mux.h); files read from SD are checked
 * before they are served, so SD corruption is reported instead of delivered.
 */

#define SEGQ_RAM_MAX_SEGMENTS 6             /* 1 minute: all a power cut during a server outage can lose */
#define SEGQ_RAM_MAX_BYTES    (12 * 1024 * 1024)
#define SEGQ_DISK_HIGH_PCT    85
#define SEGQ_DISK_LOW_PCT     75
#define SEGQ_NAME_MAX         64

typedef enum {
    SEGQ_WHERE_RAM,
    SEGQ_WHERE_SD,          /* named backlog */
    SEGQ_WHERE_UNSYNC,      /* pre-sync files from boots that never had valid time */
} segq_where_t;

typedef struct {
    char name[SEGQ_NAME_MAX];
    uint32_t size;
    bool on_sd;
} segq_item_t;

/* Whether the mounted card works: a write / rename / read / delete self-test after every scan
 * (boot, remount), then each SD operation's result. */
typedef enum {
    SEGQ_SD_UNCHECKED,      /* no card mounted, or the self-test has not run yet */
    SEGQ_SD_OK,
    SEGQ_SD_FAILING,        /* the card or its connection returned an error: no backup */
} segq_sd_check_t;

typedef struct {
    uint32_t ram_count;
    uint32_t ram_bytes;
    uint32_t ram_unnamed;           /* waiting for valid time */
    uint32_t sd_count;              /* named backlog files; counted at boot, adjusted since */
    bool sd_count_ready;            /* false until the first count after boot */
    bool backlog;                   /* SD holds segments the server has not pulled (true while counting) */
    uint32_t sd_unsync;             /* pre-sync files that cannot be named (listed with where=unsync) */
    uint32_t sd_unsync_pending;     /* pre-sync files that will be named (at least this many) */
    uint32_t sd_corrupt;            /* unreadable or damaged files moved to /sdcard/p4dome/corrupt */
    uint32_t ram_damaged;           /* RAM segments whose content check failed: in corrupt/, not served */
    uint32_t tmp_recovered;         /* complete .tmp files renamed at boot (reset before the rename) */
    uint32_t pushed;
    uint32_t delivered;             /* deleted by the server after it stored them */
    uint32_t delivered_ram;         /* ... of which straight from RAM (recorded in this boot) */
    uint32_t spilled;
    uint32_t dropped_disk_full;
    uint32_t dropped_no_space;      /* RAM overflow with no usable SD */
    uint32_t dropped_handoff;       /* recorder hand-off queue full (worker stuck) */
    uint32_t sd_errors;
    uint32_t sd_remounts;
    bool disk_full_other_data;      /* card full of data other than ours; guard stopped */
    segq_sd_check_t sd_check;
    char newest[SEGQ_NAME_MAX];
} segq_stats_t;

esp_err_t segq_init(const char *uid);

/* Takes ownership of `file` (heap_caps PSRAM buffer). Never blocks on the SD card.
 * ESP_ERR_TIMEOUT: hand-off queue full, segment dropped (see dropped_handoff). */
esp_err_t segq_push(uint8_t *file, size_t len, int64_t mono_start_us, uint32_t frames, uint32_t duration_ms);

/* Oldest-first items after `after` (NULL or "" = from the start). Returns the count written,
 * or -1 if the queue stayed busy (SD slow). */
int segq_list(segq_item_t *items, int max, segq_where_t where, const char *after);

/* Copies a segment into a new PSRAM buffer (caller frees).
 * ESP_FAIL = SD read error or damaged file (retry later; a damaged file is moved to corrupt/
 * after repeated failures, a damaged RAM segment at once), ESP_ERR_TIMEOUT = queue busy. */
esp_err_t segq_read(const char *name, uint8_t **data, size_t *len);

/* expected_size: the size the server stored; a mismatch is refused (0 = no check). */
esp_err_t segq_delete(const char *name, uint32_t expected_size);

/* Writes every RAM segment to SD and keeps the queue locked: call right before esp_restart(). */
esp_err_t segq_prepare_restart(uint32_t timeout_ms);

/* The queue is running and the boot scan of the SD card has finished (a card that fails ends
 * the scan early; no card, at once). */
bool segq_ready(void);

/* The uid in segment names: the configured one as of boot (a change applies at the next start). */
const char *segq_uid(void);

/* Never blocks on the SD card (a snapshot published after every queue operation). */
void segq_get_stats(segq_stats_t *out);
