#include "mp4_mux.h"

#include <stdlib.h>
#include <string.h>
#include "esp_check.h"
#include "esp_heap_caps.h"
#include "mbedtls/sha256.h"

static const char *TAG = "mp4_mux";

/* ---- growable big-endian writer ---- */

typedef struct {
    uint8_t *buf;
    size_t len;
    size_t cap;
    bool overflow;
} wr_t;

static void put(wr_t *w, const void *p, size_t n)
{
    if (w->len + n > w->cap) {
        w->overflow = true;
        return;
    }
    memcpy(w->buf + w->len, p, n);
    w->len += n;
}

static void u8(wr_t *w, uint8_t v) { put(w, &v, 1); }
static void u16(wr_t *w, uint16_t v) { uint8_t b[2] = {v >> 8, v}; put(w, b, 2); }
static void u32(wr_t *w, uint32_t v) { uint8_t b[4] = {v >> 24, v >> 16, v >> 8, v}; put(w, b, 4); }

#define MP4_TRAILER_TAG "p4sha256"
#define MP4_TRAILER_LEN (8 + 8 + 32)
static void zeros(wr_t *w, size_t n) { while (n--) u8(w, 0); }

static size_t box_begin(wr_t *w, const char *type)
{
    size_t at = w->len;
    u32(w, 0);
    put(w, type, 4);
    return at;
}

static size_t fullbox_begin(wr_t *w, const char *type, uint8_t version, uint32_t flags)
{
    size_t at = box_begin(w, type);
    u32(w, ((uint32_t)version << 24) | (flags & 0xffffff));
    return at;
}

static void box_end(wr_t *w, size_t at)
{
    if (w->overflow) {
        return;
    }
    uint32_t size = w->len - at;
    w->buf[at] = size >> 24;
    w->buf[at + 1] = size >> 16;
    w->buf[at + 2] = size >> 8;
    w->buf[at + 3] = size;
}

static void unity_matrix(wr_t *w)
{
    static const uint32_t m[9] = {0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000};
    for (int i = 0; i < 9; i++) {
        u32(w, m[i]);
    }
}

/* ---- segment collection ---- */

esp_err_t mp4_seg_init(mp4_seg_t *s, size_t data_cap, uint32_t max_samples,
                       uint16_t width, uint16_t height, uint32_t fps)
{
    memset(s, 0, sizeof(*s));
    s->data = heap_caps_malloc(data_cap, MALLOC_CAP_SPIRAM);
    s->sizes = heap_caps_calloc(max_samples, sizeof(uint32_t), MALLOC_CAP_SPIRAM);
    s->deltas = heap_caps_calloc(max_samples, sizeof(uint32_t), MALLOC_CAP_SPIRAM);
    s->keyframe = heap_caps_calloc(max_samples, 1, MALLOC_CAP_SPIRAM);
    ESP_RETURN_ON_FALSE(s->data && s->sizes && s->deltas && s->keyframe, ESP_ERR_NO_MEM, TAG, "alloc");
    s->data_cap = data_cap;
    s->max_samples = max_samples;
    s->width = width;
    s->height = height;
    s->frame_ticks = MP4_TIMESCALE / fps;
    s->frame_us = 1000000 / fps;
    return ESP_OK;
}

void mp4_seg_reset(mp4_seg_t *s)
{
    s->data_len = 0;
    s->count = 0;
    s->last_t_us = 0;
}

/* Frames are timed by when the recorder dequeues them, which can only be late. A frame that
 * follows the previous one by under half a period shows that a recent "gap" was a late dequeue,
 * not a dropped frame: returns the index of that gap's delta, or -1. Looks back as far as the
 * camera has buffers. */
#define LATE_LOOKBACK 3

static int late_gap(const mp4_seg_t *s)
{
    for (int j = (int)s->count - 2; j >= 0 && j >= (int)s->count - 1 - LATE_LOOKBACK; j--) {
        if (s->deltas[j] > s->frame_ticks) {
            return j;
        }
    }
    return -1;
}

/* Whole frame periods between the last sample and t_us (0 = came too soon, see late_gap). */
static uint32_t periods_since_last(const mp4_seg_t *s, int64_t t_us)
{
    int64_t dt = t_us - s->last_t_us;
    return dt > 0 ? (uint32_t)((dt + s->frame_us / 2) / s->frame_us) : 0;
}

int64_t mp4_seg_elapsed_us(const mp4_seg_t *s, int64_t t_us)
{
    if (!s->count) {
        return 0;
    }
    uint64_t ticks = 0;
    for (uint32_t i = 0; i + 1 < s->count; i++) {
        ticks += s->deltas[i];
    }
    uint32_t frames = periods_since_last(s, t_us);
    if (!frames) {
        frames = 1;
        if (late_gap(s) >= 0) {
            ticks -= s->frame_ticks;    /* as mp4_seg_add will correct it */
        }
    }
    ticks += (uint64_t)frames * s->frame_ticks;
    return (int64_t)(ticks * 1000000 / MP4_TIMESCALE);
}

int64_t mp4_seg_duration_us(const mp4_seg_t *s)
{
    uint64_t ticks = 0;
    for (uint32_t i = 0; i < s->count; i++) {
        ticks += s->deltas[i];      /* the last one is one frame until mp4_seg_end_at */
    }
    return (int64_t)(ticks * 1000000 / MP4_TIMESCALE);
}

/* Sets the last sample's duration from the time of the frame after it (>= 1 period). */
static void set_last_delta(mp4_seg_t *s, int64_t t_us)
{
    uint32_t frames = periods_since_last(s, t_us);
    if (!frames) {
        frames = 1;
        int j = late_gap(s);
        if (j >= 0) {
            s->deltas[j] -= s->frame_ticks;     /* that frame was late, none was dropped */
        }
    }
    s->deltas[s->count - 1] = frames * s->frame_ticks;
}

void mp4_seg_end_at(mp4_seg_t *s, int64_t t_us)
{
    if (s->count) {
        set_last_delta(s, t_us);
    }
}

/* Finds the next Annex-B start code; returns the offset of the NAL payload or len. */
static size_t next_nal(const uint8_t *p, size_t len, size_t from, size_t *sc_len)
{
    for (size_t i = from; i + 3 <= len; i++) {
        if (p[i] == 0 && p[i + 1] == 0) {
            if (p[i + 2] == 1) {
                *sc_len = 3;
                return i;
            }
            if (i + 4 <= len && p[i + 2] == 0 && p[i + 3] == 1) {
                *sc_len = 4;
                return i;
            }
        }
    }
    *sc_len = 0;
    return len;
}

esp_err_t mp4_seg_add(mp4_seg_t *s, const uint8_t *au, size_t len, bool keyframe, int64_t t_us)
{
    ESP_RETURN_ON_FALSE(s->count < s->max_samples, ESP_ERR_NO_MEM, TAG, "too many samples");

    size_t sample_start = s->data_len;
    size_t sc;
    size_t pos = next_nal(au, len, 0, &sc);
    while (pos < len) {
        size_t nal = pos + sc;
        size_t sc_next;
        size_t end = next_nal(au, len, nal, &sc_next);
        size_t nal_len = end - nal;
        uint8_t type = nal_len ? (au[nal] & 0x1f) : 0;

        if (type == 7 && nal_len <= sizeof(s->sps)) {
            memcpy(s->sps, au + nal, nal_len);
            s->sps_len = nal_len;
        } else if (type == 8 && nal_len <= sizeof(s->pps)) {
            memcpy(s->pps, au + nal, nal_len);
            s->pps_len = nal_len;
        } else if (type != 9 && nal_len) {          /* drop access unit delimiters */
            ESP_RETURN_ON_FALSE(s->data_len + 4 + nal_len <= s->data_cap, ESP_ERR_NO_MEM, TAG, "segment buffer full");
            uint8_t *d = s->data + s->data_len;
            d[0] = nal_len >> 24;
            d[1] = nal_len >> 16;
            d[2] = nal_len >> 8;
            d[3] = nal_len;
            memcpy(d + 4, au + nal, nal_len);
            s->data_len += 4 + nal_len;
        }
        pos = end;
        sc = sc_next;
    }

    /* Previous sample's duration: elapsed time rounded to whole frame periods (>= 1). */
    if (s->count) {
        set_last_delta(s, t_us);
    }
    s->sizes[s->count] = s->data_len - sample_start;
    s->deltas[s->count] = s->frame_ticks;
    s->keyframe[s->count] = keyframe;
    s->count++;
    s->last_t_us = t_us;
    return ESP_OK;
}

/* ---- file assembly ---- */

static void write_avc1(wr_t *w, const mp4_seg_t *s)
{
    size_t entry = box_begin(w, "avc1");
    zeros(w, 6);
    u16(w, 1);                      /* data reference index */
    zeros(w, 16);
    u16(w, s->width);
    u16(w, s->height);
    u32(w, 0x00480000);             /* 72 dpi */
    u32(w, 0x00480000);
    u32(w, 0);
    u16(w, 1);                      /* frames per sample */
    zeros(w, 32);                   /* compressor name */
    u16(w, 0x0018);                 /* depth */
    u16(w, 0xffff);

    size_t avcc = box_begin(w, "avcC");
    u8(w, 1);                       /* configurationVersion */
    u8(w, s->sps_len > 3 ? s->sps[1] : 66);   /* profile */
    u8(w, s->sps_len > 3 ? s->sps[2] : 0);    /* compatibility */
    u8(w, s->sps_len > 3 ? s->sps[3] : 30);   /* level */
    u8(w, 0xff);                    /* 4-byte NAL lengths */
    u8(w, 0xe1);                    /* one SPS */
    u16(w, s->sps_len);
    put(w, s->sps, s->sps_len);
    u8(w, 1);                       /* one PPS */
    u16(w, s->pps_len);
    put(w, s->pps, s->pps_len);
    box_end(w, avcc);
    box_end(w, entry);
}

static void write_stbl(wr_t *w, const mp4_seg_t *s, uint32_t chunk_offset)
{
    size_t stbl = box_begin(w, "stbl");

    size_t stsd = fullbox_begin(w, "stsd", 0, 0);
    u32(w, 1);
    write_avc1(w, s);
    box_end(w, stsd);

    /* stts: run-length coded durations */
    size_t stts = fullbox_begin(w, "stts", 0, 0);
    size_t n_at = w->len;
    u32(w, 0);
    uint32_t runs = 0;
    for (uint32_t i = 0; i < s->count;) {
        uint32_t j = i;
        while (j < s->count && s->deltas[j] == s->deltas[i]) {
            j++;
        }
        u32(w, j - i);
        u32(w, s->deltas[i]);
        runs++;
        i = j;
    }
    if (!w->overflow) {
        w->buf[n_at] = runs >> 24; w->buf[n_at + 1] = runs >> 16; w->buf[n_at + 2] = runs >> 8; w->buf[n_at + 3] = runs;
    }
    box_end(w, stts);

    size_t stss = fullbox_begin(w, "stss", 0, 0);
    uint32_t keys = 0;
    for (uint32_t i = 0; i < s->count; i++) {
        keys += s->keyframe[i];
    }
    u32(w, keys);
    for (uint32_t i = 0; i < s->count; i++) {
        if (s->keyframe[i]) {
            u32(w, i + 1);
        }
    }
    box_end(w, stss);

    size_t stsc = fullbox_begin(w, "stsc", 0, 0);   /* everything in one chunk */
    u32(w, 1);
    u32(w, 1);
    u32(w, s->count);
    u32(w, 1);
    box_end(w, stsc);

    size_t stsz = fullbox_begin(w, "stsz", 0, 0);
    u32(w, 0);
    u32(w, s->count);
    for (uint32_t i = 0; i < s->count; i++) {
        u32(w, s->sizes[i]);
    }
    box_end(w, stsz);

    size_t stco = fullbox_begin(w, "stco", 0, 0);
    u32(w, 1);
    u32(w, chunk_offset);
    box_end(w, stco);

    box_end(w, stbl);
}

static void write_header(wr_t *w, const mp4_seg_t *s, uint32_t ctime, uint32_t chunk_offset)
{
    uint64_t ticks = 0;
    for (uint32_t i = 0; i < s->count; i++) {
        ticks += s->deltas[i];
    }
    uint32_t dur_ms = (uint32_t)(ticks * 1000 / MP4_TIMESCALE);

    size_t ftyp = box_begin(w, "ftyp");
    put(w, "isom", 4);
    u32(w, 0x200);
    put(w, "isomiso2avc1mp41", 16);
    box_end(w, ftyp);

    size_t moov = box_begin(w, "moov");

    size_t mvhd = fullbox_begin(w, "mvhd", 0, 0);
    u32(w, ctime);
    u32(w, ctime);
    u32(w, 1000);                   /* movie timescale: ms */
    u32(w, dur_ms);
    u32(w, 0x00010000);             /* rate 1.0 */
    u16(w, 0x0100);                 /* volume */
    zeros(w, 10);
    unity_matrix(w);
    zeros(w, 24);
    u32(w, 2);                      /* next track id */
    box_end(w, mvhd);

    size_t trak = box_begin(w, "trak");
    size_t tkhd = fullbox_begin(w, "tkhd", 0, 0x3);
    u32(w, ctime);
    u32(w, ctime);
    u32(w, 1);                      /* track id */
    u32(w, 0);
    u32(w, dur_ms);
    zeros(w, 8);
    u16(w, 0);                      /* layer */
    u16(w, 0);                      /* alternate group */
    u16(w, 0);                      /* volume */
    u16(w, 0);
    unity_matrix(w);
    u32(w, (uint32_t)s->width << 16);
    u32(w, (uint32_t)s->height << 16);
    box_end(w, tkhd);

    size_t mdia = box_begin(w, "mdia");
    size_t mdhd = fullbox_begin(w, "mdhd", 0, 0);
    u32(w, ctime);
    u32(w, ctime);
    u32(w, MP4_TIMESCALE);
    u32(w, (uint32_t)ticks);
    u16(w, 0x55c4);                 /* language "und" */
    u16(w, 0);
    box_end(w, mdhd);

    size_t hdlr = fullbox_begin(w, "hdlr", 0, 0);
    u32(w, 0);
    put(w, "vide", 4);
    zeros(w, 12);
    put(w, "VideoHandler", 13);     /* includes the terminating NUL */
    box_end(w, hdlr);

    size_t minf = box_begin(w, "minf");
    size_t vmhd = fullbox_begin(w, "vmhd", 0, 1);
    zeros(w, 8);
    box_end(w, vmhd);

    size_t dinf = box_begin(w, "dinf");
    size_t dref = fullbox_begin(w, "dref", 0, 0);
    u32(w, 1);
    size_t url = fullbox_begin(w, "url ", 0, 1);     /* data in this file */
    box_end(w, url);
    box_end(w, dref);
    box_end(w, dinf);

    write_stbl(w, s, chunk_offset);

    box_end(w, minf);
    box_end(w, mdia);
    box_end(w, trak);
    box_end(w, moov);
}

esp_err_t mp4_seg_finalize(const mp4_seg_t *s, uint32_t creation_time_1904,
                           uint8_t **out, size_t *out_len)
{
    ESP_RETURN_ON_FALSE(s->count && s->sps_len && s->pps_len, ESP_ERR_INVALID_STATE, TAG, "empty segment or no SPS/PPS");

    /* Header size is independent of chunk_offset, so measure it first. */
    size_t header_cap = 4096 + s->count * 16;
    /* Cache-line aligned so the SD driver can DMA straight from PSRAM instead of copying in chunks. */
    wr_t w = {.buf = heap_caps_aligned_alloc(128, header_cap + 8 + s->data_len + MP4_TRAILER_LEN, MALLOC_CAP_SPIRAM),
              .cap = header_cap};
    ESP_RETURN_ON_FALSE(w.buf, ESP_ERR_NO_MEM, TAG, "file buffer");
    write_header(&w, s, creation_time_1904, 0);
    size_t header_len = w.len;
    if (w.overflow) {
        free(w.buf);
        return ESP_ERR_NO_MEM;
    }

    w.len = 0;
    write_header(&w, s, creation_time_1904, header_len + 8);
    w.cap = header_len + 8 + s->data_len + MP4_TRAILER_LEN;
    u32(&w, 8 + s->data_len);
    put(&w, "mdat", 4);
    put(&w, s->data, s->data_len);
    if (w.overflow) {
        free(w.buf);
        return ESP_ERR_NO_MEM;
    }
    uint8_t hash[32];
    mbedtls_sha256(w.buf, w.len, hash, 0);
    u32(&w, MP4_TRAILER_LEN);
    put(&w, "free", 4);
    put(&w, MP4_TRAILER_TAG, 8);
    put(&w, hash, sizeof(hash));
    *out = w.buf;
    *out_len = w.len;
    return ESP_OK;
}

static uint32_t rd32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
}

esp_err_t mp4_file_verify(const uint8_t *buf, size_t len)
{
    bool moov = false, mdat = false;
    size_t off = 0, last = 0;
    while (off + 8 <= len) {
        uint32_t box = rd32(buf + off);
        if (box < 8 || box > len - off) {
            return ESP_ERR_INVALID_SIZE;
        }
        moov |= memcmp(buf + off + 4, "moov", 4) == 0;
        mdat |= memcmp(buf + off + 4, "mdat", 4) == 0;
        last = off;
        off += box;
    }
    if (off != len || !moov || !mdat || len < 8 || memcmp(buf + 4, "ftyp", 4) != 0) {
        return ESP_ERR_INVALID_SIZE;
    }
    const uint8_t *t = buf + last;
    if (len - last == MP4_TRAILER_LEN && memcmp(t + 4, "free", 4) == 0 && memcmp(t + 8, MP4_TRAILER_TAG, 8) == 0) {
        uint8_t hash[32];
        mbedtls_sha256(buf, last, hash, 0);
        if (memcmp(hash, t + 16, sizeof(hash)) != 0) {
            return ESP_ERR_INVALID_CRC;
        }
    }
    return ESP_OK;
}
