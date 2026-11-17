#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

/*
 * Recording core. Owns the camera frames:
 *   1280x960 YUV420 -> PPA bilinear 2x downscale -> 640x480 -> HW H.264 (GOP 10, QP 25-28)
 *   -> 10 s MP4 segments cut on IDR frames -> segq (RAM queue, SD spillover).
 * Snapshots are served from the same frames so they never steal frames from recording.
 */

#define REC_OUT_WIDTH   640
#define REC_OUT_HEIGHT  480
#define REC_SEGMENT_US  10000000
#define REC_GOP         100     /* one IDR per 10 s segment: with a static scene the 1 s keyframes were most of the bytes */
#define REC_QP_MIN      24      /* the Pi uses 25; lower keeps moving areas from blocking, at a cost in size */
#define REC_QP_MAX      30
#define REC_STREAM_QUALITY   70         /* JPEG quality of the MJPEG stream */
#define REC_STREAM_EVERY     2          /* a JPEG every Nth frame: at 10 fps the stream's PPA + JPEG (15 ms) pushed the loop past 100 ms */
#define REC_STREAM_JPEG_CAP  (128 * 1024)   /* largest stream frame; bigger ones are dropped */

typedef struct {
    bool enabled;
    uint64_t frames;            /* frames received from the camera */
    uint64_t encoded;           /* frames encoded while recording */
    uint32_t frame_gaps;        /* intervals longer than 1.5 frame periods */
    uint32_t max_interval_ms;
    uint32_t scale_us, encode_us, stream_us;        /* per-frame stage time, moving average */
    uint32_t gather_us, sharpen_us, gather_max_us, sharpen_max_us;   /* the two passes of scale */
    uint32_t simd_rows, simd_bad;               /* REC_SIMD_VERIFY: rows compared with the scalar sharpen, rows that differ */
    uint32_t own_gather_us, own_sharpen_us;     /* the recorder task's own half of each pass (the other half runs on rec_helper) */
    uint32_t scale_max_us, encode_max_us, stream_max_us;
    uint32_t camera_timeouts;
    float fps;                  /* over the last ~10 s */
    uint32_t segments;
    uint32_t segment_errors;
    uint32_t last_segment_bytes;
    uint32_t last_segment_frames;
    uint32_t last_segment_ms;
    uint64_t encoded_bytes;
    int64_t last_frame_mono_us;
    uint32_t last_frame_age_ms;     /* UINT32_MAX if none yet */
    uint32_t last_segment_age_ms;   /* since the last finished segment or recording start */
    uint32_t partial_dropped;       /* partial segments discarded at stop */
    uint32_t fault_reboots;         /* consecutive recovery reboots (resets after a good segment) */
    bool camera_failed;             /* not recording and no longer rebooting to recover */
    bool locked;                    /* frame-rate lock: frames within 5 ms of the 100 ms grid */
    int32_t lock_phase_us;          /* averaged frame phase against the grid (x.x50 s) */
    int32_t lock_lines_x100;        /* learnt frame-length trim, 1/100 lines (sensor vs dome clock) */
    uint32_t lock_vts;              /* frame length in use */
    uint32_t lock_vts_errors;       /* failed frame-length writes (sensor bus) */
} recorder_stats_t;

typedef esp_err_t (*recorder_jpeg_cb_t)(const uint8_t *jpg, size_t len, void *ctx);

esp_err_t recorder_start(void);
/* The camera or recorder did not start at boot: recording has stopped, so reboot to retry, counted
 * with the recorder's other fault reboots (after 3 in a row the dome stays up, camera_failed). */
void recorder_start_failed(const char *why);
bool recorder_started(void);
void recorder_set_enabled(bool on);
void recorder_get_stats(recorder_stats_t *out);

/* JPEG of the next frame: full = 1280x960 sensor frame, otherwise the 640x480 recorded frame. */
esp_err_t recorder_snapshot(bool full, int quality, recorder_jpeg_cb_t cb, void *ctx);

/* MJPEG stream of the 640x480 recorded frames (10 / REC_STREAM_EVERY fps, greyscale like the recording). The recorder encodes
 * JPEGs only while at least one client holds the stream, so an idle stream costs nothing.
 * acquire: *seq is set so recorder_stream_next only returns frames captured after the call.
 * next: copies the next newer JPEG (at most REC_STREAM_JPEG_CAP bytes) into buf; 0 on timeout. */
esp_err_t recorder_stream_acquire(uint32_t *seq);
void recorder_stream_release(void);
size_t recorder_stream_next(uint8_t *buf, size_t cap, uint32_t *seq, uint32_t timeout_ms);
