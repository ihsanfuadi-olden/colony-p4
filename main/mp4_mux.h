#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

/*
 * Minimal single-track H.264 MP4 writer for short segments held in RAM.
 * Samples are collected first, then the file is emitted as ftyp + moov + mdat
 * (moov first, same layout as ffmpeg's "+faststart").
 *
 * Timestamps use a 90 kHz timescale. Sample durations come from capture times,
 * quantised to whole frame periods, so a steady stream is exactly constant-rate
 * and a dropped frame shows up as a double-length sample instead of being hidden.
 */

#define MP4_TIMESCALE 90000

typedef struct {
    uint8_t *data;          /* length-prefixed NAL units for every sample (mdat payload) */
    size_t data_len;
    size_t data_cap;
    uint32_t *sizes;
    uint32_t *deltas;       /* sample durations in MP4_TIMESCALE units */
    uint8_t *keyframe;
    uint32_t count;
    uint32_t max_samples;
    int64_t last_t_us;
    uint32_t frame_ticks;   /* nominal frame period in MP4_TIMESCALE units */
    uint32_t frame_us;
    uint8_t sps[64];
    size_t sps_len;
    uint8_t pps[64];
    size_t pps_len;
    uint16_t width;
    uint16_t height;
} mp4_seg_t;

esp_err_t mp4_seg_init(mp4_seg_t *s, size_t data_cap, uint32_t max_samples,
                       uint16_t width, uint16_t height, uint32_t fps);
void mp4_seg_reset(mp4_seg_t *s);

/* Adds one encoded access unit (Annex-B, start codes). SPS/PPS are moved into avcC. */
esp_err_t mp4_seg_add(mp4_seg_t *s, const uint8_t *au, size_t len, bool keyframe, int64_t t_us);

/* Total presentation time of the samples added so far, in microseconds. */
int64_t mp4_seg_duration_us(const mp4_seg_t *s);

/* Ends the segment where the next one starts (that segment's first frame at t_us), so a frame
 * dropped just before a cut lengthens this file's last sample, as within a segment. */
void mp4_seg_end_at(mp4_seg_t *s, int64_t t_us);

/* Where a frame arriving at t_us would start, measured from the first sample in whole frame
 * periods (the same rounding the sample durations use), in microseconds. */
int64_t mp4_seg_elapsed_us(const mp4_seg_t *s, int64_t t_us);

/* Builds the complete file in a new PSRAM buffer (caller frees with free()).
 * The file ends with an integrity box, 'free' { "p4sha256", SHA-256 of every byte before
 * this box }, which players ignore and the dome checks before serving a file from SD. */
esp_err_t mp4_seg_finalize(const mp4_seg_t *s, uint32_t creation_time_1904,
                           uint8_t **out, size_t *out_len);

/* Checks a complete file: top-level boxes add up to len, moov and mdat present, and the
 * integrity box (if present; files from older firmware have none) matches.
 * ESP_OK, ESP_ERR_INVALID_SIZE (structure) or ESP_ERR_INVALID_CRC (hash mismatch). */
esp_err_t mp4_file_verify(const uint8_t *buf, size_t len);
