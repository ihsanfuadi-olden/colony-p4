#include "recorder.h"

#include <inttypes.h>
#include <math.h>
#include <string.h>
#include "camera.h"
#include "driver/jpeg_encode.h"
#include "driver/ppa.h"
#include "esp_attr.h"
#include "esp_cache.h"
#include "esp_check.h"
#include "esp_cpu.h"
#include "esp_h264_alloc.h"
#include "esp_h264_enc_single_hw.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_task_wdt.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "isp_tune.h"
#include "mp4_mux.h"
#include "ov5647_mode.h"
#include "segq.h"
#include "timekeep.h"

#define REC_FPS             10
#define REC_SHARP_A         90          /* sharpen gain x64 on the distance-1 Laplacian (64 = 1.0) */
#define REC_SHARP_A2        52          /* gain x64 on the distance-2 Laplacian (mid band) */
#define REC_SHARP_CORE      5           /* Laplacian below core is noise and is left alone; core grows with luma: */
#define REC_SHARP_CORE_DIV  9           /*   core = REC_SHARP_CORE + luma / REC_SHARP_CORE_DIV (bright areas are noisier) */
#define REC_SHARP_LIMIT     12          /* sharpening may overshoot the 4-neighbour range by at most this (no halos) */
#define REC_TF_SHARE        16          /* temporal filter: share of a change taken per frame on a still pixel, x64 (16 = 1/4).
                                         * 6 with a threshold of 10 removed the bedding grain but left trails behind moving mice */
#define REC_TF_PIX          32          /* weight x64 of a pixel's own change against the threshold (32: grain up to 2x the
                                         * threshold is averaged unless its neighbours changed too) */
#define REC_TF_THRESH       7           /* temporal filter: a luma change below this is noise and is averaged */
#define REC_MOT_FRAMES      4           /* a pixel that moved is treated as un-denoised for this many frames */
#define REC_MOT_CORE        40          /* extra sharpen noise floor on those pixels: their grain is not averaged yet and the
                                         * 70 ms exposure blurs them anyway, so only their outline is sharpened (8 left the fur
                                         * of moving mice grainy) */
#define REC_DESPIKE_T       6           /* an isolated pixel may differ from its 4 neighbours by at most this */
#define REC_BITRATE         4000000     /* high enough that the QP bounds, not the bitrate, decide quality */
/* segq's MIN_FREE_PSRAM_BLOCK is sized for two of these. Above about 2.4 Mbps a segment closes early
 * (bench maximum so far 2.15 MB per segment). */
#define SEG_DATA_CAP        (3 * 1024 * 1024)
#define SEG_MAX_SAMPLES     200         /* 10 s at 10 fps with margin for a late IDR */
#define H264_OUT_CAP        (512 * 1024)
#define CACHE_ALIGN         128
#define STALL_REBOOT_US     (30 * 1000000LL)   /* no frames for 30 s: reboot (Pi: systemd watchdog) */
#define NO_SEGMENT_REBOOT_US (60 * 1000000LL)  /* recording but no segment for 60 s (Pi: same rule) */
#define MAX_FAULT_REBOOTS   3       /* then stop rebooting (a wedged sensor would loop forever) */
#define MIN_KEEP_SEGMENT_MS 9500    /* partial segments at stop/reboot are dropped, like the Pi */
#define FAULT_MAGIC         0x5d0e0001u
#define QUEUE_STUCK_US      (5 * 60 * 1000000LL)   /* every segment dropped at the hand-off this long */
/* Frame-rate lock: the sensor's crystal is not the server's clock, so a fixed frame length
 * drifts by tens of ppm (files per day not exactly 8640, names stepping 9 or 11 s now and then).
 * A slow phase-locked loop keeps every frame on a 100 ms grid of the (server-synced) dome clock
 * by trimming the frame length a line at a time (20.3 us, 203 ppm) and dithering between
 * neighbouring lengths. Frames sit at x.x50 s, 50 ms from any second boundary, so 100-frame
 * files are exactly 10.000 s and their names exactly 10 s apart. Simulated against +-300 ppm
 * sensor error, 3 ms arrival jitter, late dequeues and clock slews: phase within 2 ms. */
#define LOCK_PHASE_US       50000
#define LOCK_LINE_US        (OV5647_MODE_LINE_NS / 1000.0f)
#define LOCK_KP             (1.0f / (200.0f * LOCK_LINE_US))   /* phase error removed over ~200 frames */
#define LOCK_KI             (LOCK_KP / 400.0f)                 /* frequency learnt over ~400 frames */
#define LOCK_OUTLIER_US     8000        /* late dequeue (busy recorder): ignore the sample */
#define LOCK_REACQUIRE      50          /* that many outliers in a row = the clock moved: follow it */
#define LOCK_LOCKED_US      5000
#define LOCK_LATE_RUN       3           /* outliers in a row that can be late dequeues (camera buffers);
                                           a longer run is the clock moving */
#define VTS_BACKOFF_FRAMES  50          /* after a failed frame-length write (sensor bus trouble) */
#define TASK_STACK          8192
#define TASK_PRIO           10

static const char *TAG = "recorder";

/* Survive software resets: consecutive fault reboots without a good segment in between. */
static RTC_NOINIT_ATTR uint32_t s_fault_magic;
static RTC_NOINIT_ATTR uint32_t s_fault_reboots;

static esp_h264_enc_handle_t s_enc;
static esp_h264_enc_param_handle_t s_enc_param;

static ppa_client_handle_t s_ppa;
static uint8_t *s_scaled;
static TaskHandle_t s_helper;
static SemaphoreHandle_t s_helper_done;
static volatile int s_job_pass;
static void helper_task(void *arg);
static uint8_t *s_mot;                 /* frames left in which this pixel's temporal average is still settling after motion */
static uint8_t s_rowmot[REC_OUT_HEIGHT];   /* row has a non-zero s_mot flag: lets the sharpen pass skip the motion lookups on quiet rows */
static uint16_t *s_tf;                 /* recursive temporal average of the luma, 1/16 levels */
static uint8_t *s_luma;                /* luma plane copy for the sharpen pass (640x480) */
static const uint8_t *s_sharp_map;     /* sharpening strength per pixel for this frame (isp_tune_sharp_map), or NULL */
static const uint8_t *s_noise_map;     /* noise level per pixel for this frame (isp_tune_noise_map), or NULL */
static uint8_t s_sharp_unity[REC_OUT_WIDTH] __attribute__((aligned(16)));   /* 64 = 1.0: the row used without a map */
/* Live tuning (recorder_set_tune, not stored): temporal average share per frame x64 at noise 1.0, its threshold, and the
 * stream's JPEG quality. */
static volatile int s_tf_share = REC_TF_SHARE, s_tf_thresh = REC_TF_THRESH, s_tf_pix = REC_TF_PIX, s_stream_q = REC_STREAM_QUALITY;
static uint32_t s_scaled_size;
static uint8_t *s_h264_out;
static uint32_t s_h264_out_size;

static mp4_seg_t s_seg;
static bool s_seg_open;
static bool s_cut_pending;
static int64_t s_seg_start_us;

static volatile bool s_enabled = true;
static bool s_was_enabled;
static bool s_armed;                   /* recording-enabled edge seen by the task loop */
static int64_t s_last_segment_us;      /* last successful segment, or when recording (re)started */
static recorder_stats_t s_stats;
static SemaphoreHandle_t s_stats_lock;
static bool s_started;

/* Snapshot hand-off between the HTTP task and the recorder task. */
static jpeg_encoder_handle_t s_jpeg;
static uint8_t *s_jpeg_out;
static size_t s_jpeg_out_size;
static uint8_t *s_snap_rgb;
static size_t s_snap_rgb_size;
static SemaphoreHandle_t s_snap_lock;     /* one snapshot at a time */
static SemaphoreHandle_t s_snap_done;
static volatile bool s_snap_full;
static volatile int s_snap_quality;
static esp_err_t s_snap_result;
static uint32_t s_snap_len;
/* A request is pending while req != done. The recorder latches the request number before it
 * starts, so a late answer to a timed-out request is never handed to a newer one. */
static uint32_t s_snap_req_seq;
static uint32_t s_snap_done_seq;
/* MJPEG stream: the recorder task encodes each 640x480 frame while a client is connected, into its own
 * buffer (the snapshot buffer is read by the HTTP task after the hand-off), then publishes a copy. A
 * reader holds the lock only for a memcpy, so a slow client cannot stall the recorder. */
static uint8_t *s_stream_out;           /* encoder output (hardware-aligned) */
static size_t s_stream_out_size;
static uint8_t *s_stream_buf;           /* newest published JPEG */
static uint32_t s_stream_len;
static uint32_t s_stream_seq;
static SemaphoreHandle_t s_stream_lock;
static int s_stream_clients;
static bool s_wdt_on;
static int64_t s_handoff_stuck_since;   /* first of an unbroken run of hand-off drops, 0 = none */
static bool s_queue_stuck;

static float s_lock_f, s_lock_resid, s_lock_avg;
static bool s_lock_have_avg;
static int s_lock_skips;
static int s_lock_vts = OV5647_MODE_VTS;
static int s_vts_backoff;

/* fps over a sliding window */
static int64_t s_win_start_us;
static uint32_t s_win_frames;

static esp_err_t init_encoder(void)
{
    esp_h264_enc_cfg_hw_t cfg = {
        .pic_type = ESP_H264_RAW_FMT_O_UYY_E_VYY,
        .gop = REC_GOP,
        .fps = REC_FPS,
        .res = {.width = REC_OUT_WIDTH, .height = REC_OUT_HEIGHT},
        .rc = {.bitrate = REC_BITRATE, .qp_min = REC_QP_MIN, .qp_max = REC_QP_MAX},
    };
    ESP_RETURN_ON_FALSE(esp_h264_enc_hw_new(&cfg, &s_enc) == ESP_H264_ERR_OK, ESP_FAIL, TAG, "h264 new");
    ESP_RETURN_ON_FALSE(esp_h264_enc_open(s_enc) == ESP_H264_ERR_OK, ESP_FAIL, TAG, "h264 open");
    esp_h264_enc_param_hw_handle_t hw_param;
    ESP_RETURN_ON_FALSE(esp_h264_enc_hw_get_param_hd(s_enc, &hw_param) == ESP_H264_ERR_OK, ESP_FAIL, TAG, "h264 param");
    s_enc_param = &hw_param->base;

    s_scaled = esp_h264_aligned_calloc(CACHE_ALIGN, 1, REC_OUT_WIDTH * REC_OUT_HEIGHT * 3 / 2,
                                       &s_scaled_size, MALLOC_CAP_SPIRAM);
    s_h264_out = esp_h264_aligned_calloc(CACHE_ALIGN, 1, H264_OUT_CAP, &s_h264_out_size, MALLOC_CAP_SPIRAM);
    s_luma = heap_caps_aligned_calloc(CACHE_ALIGN, 1, REC_OUT_WIDTH * REC_OUT_HEIGHT, MALLOC_CAP_SPIRAM);
    memset(s_sharp_unity, 64, sizeof(s_sharp_unity));
    s_helper_done = xSemaphoreCreateBinary();
    ESP_RETURN_ON_FALSE(s_helper_done && xTaskCreatePinnedToCore(helper_task, "rec_helper", 4096, NULL, 5, &s_helper, 0) == pdPASS,
                        ESP_ERR_NO_MEM, TAG, "helper task");
    s_tf = heap_caps_calloc(REC_OUT_WIDTH * REC_OUT_HEIGHT, 2, MALLOC_CAP_SPIRAM);
    s_mot = heap_caps_aligned_calloc(CACHE_ALIGN, 1, REC_OUT_WIDTH * REC_OUT_HEIGHT, MALLOC_CAP_SPIRAM);
    ESP_RETURN_ON_FALSE(s_scaled && s_h264_out && s_luma && s_tf && s_mot, ESP_ERR_NO_MEM, TAG, "encoder buffers");

    ppa_client_config_t ppa_cfg = {.oper_type = PPA_OPERATION_SRM, .max_pending_trans_num = 1};
    ESP_RETURN_ON_ERROR(ppa_register_client(&ppa_cfg, &s_ppa), TAG, "ppa client");

    camera_info_t cam;
    camera_get_info(&cam);
    jpeg_encode_engine_cfg_t eng_cfg = {.timeout_ms = 500};
    ESP_RETURN_ON_ERROR(jpeg_new_encoder_engine(&eng_cfg, &s_jpeg), TAG, "jpeg engine");
    jpeg_encode_memory_alloc_cfg_t mem_cfg = {.buffer_direction = JPEG_ENC_ALLOC_OUTPUT_BUFFER};
    s_jpeg_out = jpeg_alloc_encoder_mem(cam.width * cam.height, &mem_cfg, &s_jpeg_out_size);
    ESP_RETURN_ON_FALSE(s_jpeg_out, ESP_ERR_NO_MEM, TAG, "jpeg out buffer");
    s_snap_rgb_size = cam.width * cam.height * 2;
    s_snap_rgb = heap_caps_aligned_calloc(CACHE_ALIGN, 1, s_snap_rgb_size, MALLOC_CAP_SPIRAM);
    ESP_RETURN_ON_FALSE(s_snap_rgb, ESP_ERR_NO_MEM, TAG, "snapshot buffer");

    s_stream_out = jpeg_alloc_encoder_mem(REC_STREAM_JPEG_CAP, &mem_cfg, &s_stream_out_size);
    s_stream_buf = heap_caps_malloc(REC_STREAM_JPEG_CAP, MALLOC_CAP_SPIRAM);
    ESP_RETURN_ON_FALSE(s_stream_out && s_stream_buf, ESP_ERR_NO_MEM, TAG, "stream buffers");

    return mp4_seg_init(&s_seg, SEG_DATA_CAP, SEG_MAX_SAMPLES, REC_OUT_WIDTH, REC_OUT_HEIGHT, REC_FPS);
}

/* Light sharpen of the scaled luma, brightness-aware. The ISP's own sharpener cannot do this: it has one
 * noise floor for the whole frame, so any gain that restores detail also puts white noise in bright areas and
 * black dots in clipped white. Here the noise floor rises with luma, and a pixel that differs from all four
 * neighbours by more than REC_DESPIKE_T is pulled back first, so dots are not sharpened.
 * The frame is packed YUV420 (O_UYY_E_VYY): groups of 3 bytes, chroma then two luma. */
static const camera_frame_t *s_job_frame;

/* 2x2 box average of the 1280x960 luma (the PPA's bilinear 2x downscale does not average the block, which
 * aliases straight lines into stair steps and lets grain through), then the temporal average. The camera
 * frame is packed YUV420 (O_UYY_E_VYY): per row 1920 bytes, groups of 3 = chroma, luma, luma. */
static int16_t s_drow[2][REC_OUT_WIDTH + 6] __attribute__((aligned(16)));   /* per core: a row's change, padded by 2|4 */

static void gather_rows(int r0, int r1)
{
    enum { W = REC_OUT_WIDTH, IROW = W * 2 / 2 * 3 };
    int16_t *dd = s_drow[esp_cpu_get_core_id()] + 2;
    for (int r = r0; r < r1; r++) {
        const uint8_t *i0 = s_job_frame->data + (2 * r) * IROW, *i1 = i0 + IROW;
        uint8_t *l = s_luma + r * W;
        uint16_t *st = s_tf + r * W;
        const uint8_t *nz = s_noise_map ? s_noise_map + r * W : s_sharp_unity;   /* noise level, 64 = 1.0 */
        const int tf_thresh = s_tf_thresh, tf_share64 = s_tf_share * 64, tf_pix = s_tf_pix;
        uint8_t any = 0;
        for (int g = 0; g < W / 2; g++) {
            const int b = 6 * g;
            for (int k = 0; k < 2; k++) {
                const int x = 2 * g + k, o = b + 3 * k + 1;
                dd[x] = (int16_t)(((i0[o] + i0[o + 1] + i1[o] + i1[o + 1]) << 2) - st[x]);   /* 4 pixels, x16 / 4 */
            }
        }
        dd[-2] = dd[-1] = dd[0];
        dd[W] = dd[W + 1] = dd[W + 2] = dd[W + 3] = dd[W - 1];
        /* Motion is judged on the change summed over 5 pixels (x-2..x+2) as well as the pixel's own: grain changes at
         * random from pixel to pixel and cancels in the sum, while something moving changes its neighbours the same
         * way. So a white mouse over white bedding is seen as motion (judged per pixel at a threshold above the
         * grain, it was averaged into a trail) while grain up to 64/tf_pix times the threshold is still averaged. */
        int sum = dd[-2] + dd[-1] + dd[0] + dd[1] + dd[2];
        for (int x = 0; x < W; x++) {
            const int d = dd[x], ad = d < 0 ? -d : d, as = sum < 0 ? -sum : sum;
            const int ea = (as * 26) >> 6, ep = (ad * tf_pix) >> 6;          /* 2 x the mean over 5; the pixel's own */
            const int e = ea > ep ? ea : ep;
            sum += dd[x + 3] - dd[x - 2];
            uint8_t *m = s_mot + r * W + x;
            /* The average follows a change by REC_TF_SHARE/64 per frame; the share grows smoothly to 1 (a restart)
             * between REC_TF_THRESH and twice that, so there is no step for faint motion to flip across,
             * which showed as patches. */
            /* Where LSC lifted the image its noise is lifted as much: the threshold follows it, and a
             * still pixel averages over proportionally more frames (REC_TF_SHARE/64 per frame at gain 1, half that at 2,
             * a third at 3), which keeps the remaining grain near that of an uncorrected pixel. */
            const int t16 = (tf_thresh * 16 * nz[x]) >> 6;
            const int b64 = tf_share64 / nz[x];
            const int a64 = e <= t16 ? b64 : (e >= 2 * t16 ? 64 : b64 + (e - t16) * (64 - b64) / t16);
            st[x] += (d * a64) >> 6;
            if (e > t16) {
                *m = REC_MOT_FRAMES;
            } else if (*m) {
                (*m)--;
            }
            any |= *m;
            l[x] = (st[x] + 8) >> 4;
        }
        s_rowmot[r] = any;
    }
}

/* One output pixel. The row's horizontal taps (c: x-2..x+2, m: motion flags x-2..x+2) come in as values so the
 * interior loop carries them in registers (one new load each per pixel instead of five). Inlined into three
 * loops (left edge, interior, right edge). mrow: some row within 2 has a motion flag. */
static inline __attribute__((always_inline)) void sharpen_px(int x, int xl, int xr,
        int cl2, int cl, int cc, int cr, int cr2, int ml2, int ml, int mc, int mr, int mr2, bool mrow,
        const uint8_t *u, const uint8_t *d, const uint8_t *u2, const uint8_t *d2,
        const uint8_t *mu, const uint8_t *md, const uint8_t *mu2, const uint8_t *md2, const uint8_t *g, uint8_t *o)
{
    int v = cc;
    const int n0 = u[x], n1 = d[x], n2 = cl, n3 = cr;
    int nmin = n0 < n1 ? n0 : n1, nmax = n0 < n1 ? n1 : n0;
    if (n2 < nmin) nmin = n2;
    if (n2 > nmax) nmax = n2;
    if (n3 < nmin) nmin = n3;
    if (n3 > nmax) nmax = n3;
    if (v > nmax + REC_DESPIKE_T) {
        v = nmax + REC_DESPIKE_T;
    } else if (v < nmin - REC_DESPIKE_T) {
        v = nmin - REC_DESPIKE_T;
    }
    int core = REC_SHARP_CORE + v / REC_SHARP_CORE_DIV;
    /* Moving: the grain here is not averaged yet, so smooth it and sharpen less. The flag is the
     * largest within 2 pixels (not per pixel), so the treatment covers a whole patch and does not
     * speckle. */
    if (mrow) {
        int m = mc;
        if (ml > m) m = ml;
        if (mr > m) m = mr;
        if (ml2 > m) m = ml2;
        if (mr2 > m) m = mr2;
        if (mu[x] > m) m = mu[x];
        if (md[x] > m) m = md[x];
        if (mu2[x] > m) m = mu2[x];
        if (md2[x] > m) m = md2[x];
        if (m) {
            /* 1-2-1 kernel over the 3x3 block */
            const int dg = u[xl] + u[xr] + d[xl] + d[xr];
            v = (4 * v + 2 * (n0 + n1 + n2 + n3) + dg + 8) >> 4;
            core += REC_MOT_CORE;
        }
    }
    const int lap = 4 * v - n0 - n1 - n2 - n3;
    const int lap2 = 4 * v - u2[x] - d2[x] - cl2 - cr2;
    int add = 0;
    if (lap > core) add += ((lap - core) * REC_SHARP_A) >> 6;
    else if (lap < -core) add += ((lap + core) * REC_SHARP_A) >> 6;
    if (lap2 > core) add += ((lap2 - core) * REC_SHARP_A2) >> 6;
    else if (lap2 < -core) add += ((lap2 + core) * REC_SHARP_A2) >> 6;
    add = (add * g[x]) >> 6;            /* strength map (isp_tune_sharp_map), 64 = 1.0 */
    v += add;
    if (v < nmin - REC_SHARP_LIMIT) v = nmin - REC_SHARP_LIMIT;
    if (v > nmax + REC_SHARP_LIMIT) v = nmax + REC_SHARP_LIMIT;
    o[3 * (x >> 1) + 1 + (x & 1)] = v < 0 ? 0 : (v > 255 ? 255 : v);
}

static void __attribute__((unused)) sharpen_rows_scalar(int r0, int r1, uint8_t *dst0)
{
    enum { W = REC_OUT_WIDTH, H = REC_OUT_HEIGHT, OROW = W / 2 * 3 };
    for (int r = r0; r < r1; r++) {
        const int ru = r > 0 ? r - 1 : 0, rd = r < H - 1 ? r + 1 : H - 1;
        const int ru2 = r > 1 ? r - 2 : 0, rd2 = r < H - 2 ? r + 2 : H - 1;
        const uint8_t *c = s_luma + r * W;
        const uint8_t *u = s_luma + ru * W, *d = s_luma + rd * W;
        const uint8_t *u2 = s_luma + ru2 * W, *d2 = s_luma + rd2 * W;
        const uint8_t *m0 = s_mot + r * W;
        const uint8_t *mu = s_mot + ru * W, *md = s_mot + rd * W;
        const uint8_t *mu2 = s_mot + ru2 * W, *md2 = s_mot + rd2 * W;
        uint8_t *o = (dst0 ? dst0 : s_scaled + r * OROW);
        const uint8_t *g = s_sharp_map ? s_sharp_map + r * W : s_sharp_unity;
        const bool mrow = s_rowmot[r] | s_rowmot[ru] | s_rowmot[rd] | s_rowmot[ru2] | s_rowmot[rd2];
#define EDGE(X, XL, XR, XL2, XR2) \
        sharpen_px(X, XL, XR, c[XL2], c[XL], c[X], c[XR], c[XR2], m0[XL2], m0[XL], m0[X], m0[XR], m0[XR2], \
                   mrow, u, d, u2, d2, mu, md, mu2, md2, g, o)
        EDGE(0, 0, 1, 0, 2);
        EDGE(1, 0, 2, 0, 3);
        int cl2 = c[0], cl = c[1], cc = c[2], cr = c[3];
        int ml2 = m0[0], ml = m0[1], mc = m0[2], mr = m0[3];
        for (int x = 2; x < W - 2; x++) {
            const int cr2 = c[x + 2], mr2 = m0[x + 2];
            sharpen_px(x, x - 1, x + 1, cl2, cl, cc, cr, cr2, ml2, ml, mc, mr, mr2, mrow, u, d, u2, d2, mu, md, mu2, md2, g, o);
            cl2 = cl; cl = cc; cc = cr; cr = cr2;
            ml2 = ml; ml = mc; mc = mr; mr = mr2;
        }
        EDGE(W - 2, W - 3, W - 1, W - 4, W - 1);
        EDGE(W - 1, W - 2, W - 1, W - 3, W - 1);
#undef EDGE
    }
}

/* ---- PIE (SIMD) sharpen: the same arithmetic as sharpen_px(), 8 pixels per vector in 16-bit lanes, no branches
 * (checked equal to the scalar code on 20 M random neighbourhoods; REC_SIMD_VERIFY compares it on the device).
 * Horizontal neighbours cannot be loaded unaligned, so each row gets shifted copies in internal RAM first. ---- */
#define REC_SIMD_VERIFY 0
typedef struct {
    uint8_t cm2[REC_OUT_WIDTH], cm1[REC_OUT_WIDTH], cp1[REC_OUT_WIDTH], cp2[REC_OUT_WIDTH];
    uint8_t um1[REC_OUT_WIDTH], up1[REC_OUT_WIDTH], dm1[REC_OUT_WIDTH], dp1[REC_OUT_WIDTH];
    uint8_t mot[REC_OUT_WIDTH];     /* non-zero: a motion flag within 2 pixels (plus shape) */
    uint8_t out[REC_OUT_WIDTH];     /* sharpened luma of the row */
    uint8_t ref[REC_OUT_WIDTH / 2 * 3];
} simd_ctx_t;
static simd_ctx_t s_sctx[2] __attribute__((aligned(16)));
static const int16_t s_k[11][8] __attribute__((aligned(16))) = {
#define KV(n) {n, n, n, n, n, n, n, n}
    KV(0), KV(4), KV(5), KV(6), KV(8), KV(12), KV(52), KV(57), KV(90), KV(255), KV(REC_MOT_CORE)
#undef KV
};
enum { K0, K4, K5, K6, K8, K12, K52, K57, K90, K255, KMOT };

/* The PIE load/store address must be in x8-x15 (a0-a5, s0, s1); a5 is used as the address register of all of them. */
#define PIE_ADDR(insn, p) asm volatile("mv a5, %0\n\t" insn :: "r"(p) : "a5", "memory")
#define LDX(hi, T, TR, p) do { if (hi) PIE_ADDR("esp.vldext.u8.ip " #TR ", " #T ", a5, 0", p); \
                               else PIE_ADDR("esp.vldext.u8.ip " #T ", " #TR ", a5, 0", p); } while (0)
#define LDK(q, k) do { const int16_t *kp_ = s_k[k]; PIE_ADDR("esp.vld.128.ip " #q ", a5, 0", kp_); } while (0)
#define VOP(op, z, x, y) asm volatile("esp." #op " " #z ", " #x ", " #y)
#define VLD(q, p) PIE_ADDR("esp.vld.128.ip " #q ", a5, 0", p)
#define VST(q, p) PIE_ADDR("esp.vst.128.ip " #q ", a5, 0", p)

static inline __attribute__((always_inline)) void pie_half(const int hi, const bool mrow,
        const uint8_t *pu, const uint8_t *pd, const uint8_t *pu2, const uint8_t *pd2, const uint8_t *pc,
        const uint8_t *pg, const simd_ctx_t *cx, int x, int16_t *sp_nmin, int16_t *sp_nmax)
{
    const uint8_t *pcm1 = cx->cm1 + x, *pcp1 = cx->cp1 + x, *pcm2 = cx->cm2 + x, *pcp2 = cx->cp2 + x;
    pu += x; pd += x; pu2 += x; pd2 += x; pc += x; pg += x;
    LDX(hi, q0, q7, pu); LDX(hi, q1, q7, pd);
    VOP(vmin.s16, q2, q0, q1); VOP(vmax.s16, q3, q0, q1); VOP(vadd.s16, q6, q0, q1);
    LDX(hi, q4, q7, pcm1); LDX(hi, q5, q7, pcp1);
    VOP(vmin.s16, q2, q2, q4); VOP(vmin.s16, q2, q2, q5); VOP(vmax.s16, q3, q3, q4); VOP(vmax.s16, q3, q3, q5);
    VOP(vadd.s16, q6, q6, q4); VOP(vadd.s16, q6, q6, q5);                 /* q6 = n0+n1+n2+n3 */
    LDX(hi, q0, q7, pc); LDK(q1, K6);                                    /* despike: clamp to [nmin-6, nmax+6] */
    VOP(vsub.s16, q4, q2, q1); VOP(vmax.s16, q0, q0, q4); VOP(vadd.s16, q4, q3, q1); VOP(vmin.s16, q0, q0, q4);
    VST(q2, sp_nmin); VST(q3, sp_nmax);
    LDK(q4, K0); VOP(vmax.s16, q1, q0, q4);                              /* core = 5 + v/9 = 5 + (((v*57)>>6)*8)>>6 */
    LDK(q4, K57); VOP(vmul.s16, q1, q1, q4); LDK(q4, K8); VOP(vmul.s16, q1, q1, q4);
    LDK(q4, K5); VOP(vadd.s16, q1, q1, q4);
    if (mrow) {
        const uint8_t *pm = cx->mot + x, *pum1 = cx->um1 + x, *pup1 = cx->up1 + x, *pdm1 = cx->dm1 + x, *pdp1 = cx->dp1 + x;
        LDX(hi, q4, q3, pm); LDK(q5, K0); VOP(vcmp.gt.s16, q4, q4, q5);    /* q4 = motion mask */
        LDX(hi, q5, q3, pum1); LDX(hi, q2, q3, pup1); VOP(vadd.s16, q5, q5, q2);
        LDX(hi, q2, q3, pdm1); VOP(vadd.s16, q5, q5, q2); LDX(hi, q2, q3, pdp1); VOP(vadd.s16, q5, q5, q2);
        VOP(vadd.s16, q2, q6, q6); VOP(vadd.s16, q5, q5, q2);              /* + 2*(n0+..+n3) */
        VOP(vadd.s16, q2, q0, q0); VOP(vadd.s16, q2, q2, q2); VOP(vadd.s16, q5, q5, q2);   /* + 4v */
        LDK(q2, K8); VOP(vadd.s16, q5, q5, q2);
        LDK(q2, K4); VOP(vmul.s16, q5, q5, q2);                            /* (x*4)>>6 = x>>4 */
        VOP(andq, q5, q5, q4); asm volatile("esp.notq q2, q4"); VOP(andq, q0, q0, q2); VOP(orq, q0, q0, q5);
        LDK(q2, KMOT); VOP(andq, q2, q2, q4); VOP(vadd.s16, q1, q1, q2);   /* core += REC_MOT_CORE where moving */
    }
    VOP(vadd.s16, q4, q0, q0); VOP(vadd.s16, q4, q4, q4);                /* 4v */
    VOP(vsub.s16, q5, q4, q6);                                           /* lap */
    LDX(hi, q6, q3, pu2); LDX(hi, q2, q3, pd2); VOP(vadd.s16, q6, q6, q2);
    LDX(hi, q2, q3, pcm2); VOP(vadd.s16, q6, q6, q2); LDX(hi, q2, q3, pcp2); VOP(vadd.s16, q6, q6, q2);
    VOP(vsub.s16, q6, q4, q6);                                           /* lap2 */
    LDK(q4, K0); VOP(vsub.s16, q4, q4, q1);                              /* -core */
    VOP(vmin.s16, q2, q5, q1); VOP(vmax.s16, q2, q2, q4); VOP(vsub.s16, q5, q5, q2);   /* lap beyond +-core */
    VOP(vmin.s16, q2, q6, q1); VOP(vmax.s16, q2, q2, q4); VOP(vsub.s16, q6, q6, q2);
    LDK(q4, K90); VOP(vmul.s16, q5, q5, q4); LDK(q4, K52); VOP(vmul.s16, q6, q6, q4);
    VOP(vadd.s16, q5, q5, q6);
    LDX(hi, q6, q4, pg); VOP(vmul.s16, q5, q5, q6);                      /* x strength map, 64 = 1.0 */
    VOP(vadd.s16, q0, q0, q5);
    VLD(q2, sp_nmin); VLD(q3, sp_nmax);
    LDK(q4, K12); VOP(vsub.s16, q5, q2, q4); VOP(vmax.s16, q0, q0, q5); VOP(vadd.s16, q5, q3, q4); VOP(vmin.s16, q0, q0, q5);
    LDK(q4, K255); VOP(vmin.s16, q0, q0, q4); LDK(q4, K0); VOP(vmax.s16, q0, q0, q4);
}

static void pie_row(simd_ctx_t *cx, const uint8_t *u, const uint8_t *d, const uint8_t *u2, const uint8_t *d2,
                    const uint8_t *c, const uint8_t *g, bool mrow)
{
    int16_t sp_nmin[8] __attribute__((aligned(16))), sp_nmax[8] __attribute__((aligned(16))), sp_lo[8] __attribute__((aligned(16)));
    uint8_t *po = cx->out;
    asm volatile("li a5, 6\n\tesp.movx.w.sar a5" ::: "a5");
    for (int x = 0; x < REC_OUT_WIDTH; x += 16) {
        pie_half(0, mrow, u, d, u2, d2, c, g, cx, x, sp_nmin, sp_nmax);
        VST(q0, sp_lo);
        pie_half(1, mrow, u, d, u2, d2, c, g, cx, x, sp_nmin, sp_nmax);
        VLD(q1, sp_lo);
        asm volatile("esp.vunzip.8 q1, q0");                              /* 16 x s16 (0..255) -> 16 x u8 */
        VST(q1, po);
        po += 16;
    }
}

static void shift_up(uint8_t *dst, const uint8_t *src, int k)      /* dst[x] = src[max(x-k, 0)] */
{
    const uint32_t *s = (const uint32_t *)src;
    uint32_t *d = (uint32_t *)dst, prev = src[0] * 0x01010101u;
    for (int i = 0; i < REC_OUT_WIDTH / 4; i++) {
        uint32_t w = s[i];
        d[i] = (w << (8 * k)) | (prev >> (32 - 8 * k));
        prev = w;
    }
}

static void shift_down(uint8_t *dst, const uint8_t *src, int k)   /* dst[x] = src[min(x+k, W-1)] */
{
    const uint32_t *s = (const uint32_t *)src;
    uint32_t *d = (uint32_t *)dst;
    for (int i = 0; i < REC_OUT_WIDTH / 4; i++) {
        uint32_t next = i + 1 < REC_OUT_WIDTH / 4 ? s[i + 1] : src[REC_OUT_WIDTH - 1] * 0x01010101u;
        d[i] = (s[i] >> (8 * k)) | (next << (32 - 8 * k));
    }
}

static void sharpen_rows(int r0, int r1)
{
    enum { W = REC_OUT_WIDTH, H = REC_OUT_HEIGHT, OROW = W / 2 * 3 };
    simd_ctx_t *cx = &s_sctx[r0 ? 1 : 0];
    for (int r = r0; r < r1; r++) {
        const int ru = r > 0 ? r - 1 : 0, rd = r < H - 1 ? r + 1 : H - 1;
        const int ru2 = r > 1 ? r - 2 : 0, rd2 = r < H - 2 ? r + 2 : H - 1;
        const uint8_t *c = s_luma + r * W, *u = s_luma + ru * W, *d = s_luma + rd * W;
        const uint8_t *u2 = s_luma + ru2 * W, *d2 = s_luma + rd2 * W;
        const bool mrow = s_rowmot[r] | s_rowmot[ru] | s_rowmot[rd] | s_rowmot[ru2] | s_rowmot[rd2];
        shift_up(cx->cm1, c, 1); shift_up(cx->cm2, c, 2); shift_down(cx->cp1, c, 1); shift_down(cx->cp2, c, 2);
        if (mrow) {
            shift_up(cx->um1, u, 1); shift_down(cx->up1, u, 1); shift_up(cx->dm1, d, 1); shift_down(cx->dp1, d, 1);
            const uint32_t *m0 = (const uint32_t *)(s_mot + r * W), *mu = (const uint32_t *)(s_mot + ru * W);
            const uint32_t *md = (const uint32_t *)(s_mot + rd * W), *mu2 = (const uint32_t *)(s_mot + ru2 * W);
            const uint32_t *md2 = (const uint32_t *)(s_mot + rd2 * W);
            uint32_t *mo = (uint32_t *)cx->mot, prev = (s_mot + r * W)[0] * 0x01010101u;
            for (int i = 0; i < W / 4; i++) {
                const uint32_t w = m0[i], next = i + 1 < W / 4 ? m0[i + 1] : (s_mot + r * W)[W - 1] * 0x01010101u;
                mo[i] = w | (w << 8 | prev >> 24) | (w >> 8 | next << 24) | (w << 16 | prev >> 16) | (w >> 16 | next << 16)
                        | mu[i] | md[i] | mu2[i] | md2[i];
                prev = w;
            }
        }
        pie_row(cx, u, d, u2, d2, c, s_sharp_map ? s_sharp_map + r * W : s_sharp_unity, mrow);
        uint8_t *o = s_scaled + r * OROW;
        const uint32_t *lw = (const uint32_t *)cx->out;
        uint32_t *ow = (uint32_t *)o;
        for (int i = 0; i < W / 8; i++) {         /* 8 luma -> 4 packed groups [128, l, l], chroma included */
            const uint32_t a = lw[2 * i], b = lw[2 * i + 1];
            ow[3 * i] = 128u | (a & 0xFF) << 8 | (a & 0xFF00) << 8 | 128u << 24;
            ow[3 * i + 1] = (a >> 16 & 0xFF) | (a >> 24) << 8 | 128u << 16 | (b & 0xFF) << 24;
            ow[3 * i + 2] = (b >> 8 & 0xFF) | 128u << 8 | (b >> 16 & 0xFF) << 16 | (b >> 24) << 24;
        }
#if REC_SIMD_VERIFY
        sharpen_rows_scalar(r, r + 1, cx->ref);
        int bad = 0;
        for (int x = 0; x < W; x++) {
            if (cx->ref[3 * (x >> 1) + 1 + (x & 1)] != cx->out[x]) {
                if (!bad && s_stats.simd_bad < 8) {
                    ESP_LOGW(TAG, "simd mismatch r=%d x=%d simd=%d scalar=%d mrow=%d", r, x, cx->out[x],
                             cx->ref[3 * (x >> 1) + 1 + (x & 1)], mrow);
                }
                bad++;
            }
        }
        s_stats.simd_bad += bad;
        s_stats.simd_rows++;
#endif
    }
}

/* Both cores: rows 0-239 on the recorder task, 240-479 on rec_helper. Pass 1 temporal-averages the luma into a copy (the
 * sharpen pass reads neighbour rows across the split), pass 2 sharpens it back in place. */
static void run_pass(int pass)
{
    s_job_pass = pass;
    xTaskNotifyGive(s_helper);
    int64_t t0 = esp_timer_get_time();
    if (pass == 1) {
        gather_rows(0, REC_OUT_HEIGHT / 2);
    } else {
        sharpen_rows(0, REC_OUT_HEIGHT / 2);
    }
    uint32_t own = (uint32_t)(esp_timer_get_time() - t0);
    xSemaphoreTake(s_helper_done, portMAX_DELAY);
    uint32_t *dst = pass == 1 ? &s_stats.own_gather_us : &s_stats.own_sharpen_us;
    *dst = *dst ? *dst + ((int32_t)own - (int32_t)*dst) / 16 : own;
}

static void helper_task(void *arg)
{
    for (;;) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        if (s_job_pass == 1) {
            gather_rows(REC_OUT_HEIGHT / 2, REC_OUT_HEIGHT);
        } else {
            sharpen_rows(REC_OUT_HEIGHT / 2, REC_OUT_HEIGHT);
        }
        xSemaphoreGive(s_helper_done);
    }
}

static void stage_time(uint32_t *avg, uint32_t *max, int64_t t0);

static esp_err_t box_scale_sharpen(const camera_frame_t *f, const camera_info_t *cam)
{
    if (cam->width != 2 * REC_OUT_WIDTH || cam->height != 2 * REC_OUT_HEIGHT) {
        return ESP_ERR_INVALID_SIZE;
    }
    esp_cache_msync((void *)f->data, cam->width * cam->height * 3 / 2, ESP_CACHE_MSYNC_FLAG_DIR_M2C);
    s_job_frame = f;
    s_sharp_map = isp_tune_sharp_map();     /* one map for the whole frame, both halves */
    s_noise_map = isp_tune_noise_map();
    int64_t t0 = esp_timer_get_time();
    run_pass(1);
    stage_time(&s_stats.gather_us, &s_stats.gather_max_us, t0);
    t0 = esp_timer_get_time();
    run_pass(2);
    stage_time(&s_stats.sharpen_us, &s_stats.sharpen_max_us, t0);
    return ESP_OK;
}

/* Firmware 0.4.0's downscale: PPA bilinear 2x, YUV420 in and out, no range change. */
static esp_err_t ppa_scale_frame(const camera_frame_t *f, const camera_info_t *cam)
{
    ppa_srm_oper_config_t op = {
        .in = {
            .buffer = f->data,
            .pic_w = cam->width,
            .pic_h = cam->height,
            .block_w = cam->width,
            .block_h = cam->height,
            .srm_cm = PPA_SRM_COLOR_MODE_YUV420,
            .yuv_range = PPA_COLOR_RANGE_LIMIT,
            .yuv_std = PPA_COLOR_CONV_STD_RGB_YUV_BT601,
        },
        .out = {
            .buffer = s_scaled,
            .buffer_size = s_scaled_size,
            .pic_w = REC_OUT_WIDTH,
            .pic_h = REC_OUT_HEIGHT,
            .srm_cm = PPA_SRM_COLOR_MODE_YUV420,
            .yuv_range = PPA_COLOR_RANGE_LIMIT,
            .yuv_std = PPA_COLOR_CONV_STD_RGB_YUV_BT601,
        },
        .rotation_angle = PPA_SRM_ROTATION_ANGLE_0,
        .scale_x = (float)REC_OUT_WIDTH / cam->width,
        .scale_y = (float)REC_OUT_HEIGHT / cam->height,
        .mode = PPA_TRANS_MODE_BLOCKING,
    };
    return ppa_do_scale_rotate_mirror(s_ppa, &op);
}

/* Grayscale: sets every chroma byte of the scaled frame to 128, as the Pi's recorder does. The ISP's
 * YUV conversion leaves U at 127 on most pixels even with saturation 0 (V is 128), which showed as
 * a Cb difference from the reference. The frame is packed YUV420 (O_UYY_E_VYY): U or V is the
 * first of every 3 bytes, on odd and even lines. The CPU writes it, so it is flushed before the
 * H.264 encoder reads it. */
static void neutralise_chroma(void)
{
    const uint32_t n = REC_OUT_WIDTH * REC_OUT_HEIGHT * 3 / 2;
    for (uint32_t i = 0; i < n; i += 3) {
        s_scaled[i] = 128;
    }
    esp_cache_msync(s_scaled, s_scaled_size, ESP_CACHE_MSYNC_FLAG_DIR_C2M);
}

/* YUV420 -> RGB565 on the PPA, then hardware JPEG (IDF 5.5.5's JPEG encoder has no YUV420 input). */
static esp_err_t yuv_to_jpeg(const uint8_t *yuv, uint32_t w, uint32_t h, ppa_color_range_t range,
                             int quality, uint8_t *out, size_t out_size, uint32_t *out_len)
{
    ppa_srm_oper_config_t op = {
        .in = {
            .buffer = yuv,
            .pic_w = w,
            .pic_h = h,
            .block_w = w,
            .block_h = h,
            .srm_cm = PPA_SRM_COLOR_MODE_YUV420,
            .yuv_range = range,
            .yuv_std = PPA_COLOR_CONV_STD_RGB_YUV_BT601,
        },
        .out = {
            .buffer = s_snap_rgb,
            .buffer_size = s_snap_rgb_size,
            .pic_w = w,
            .pic_h = h,
            .srm_cm = PPA_SRM_COLOR_MODE_RGB565,
        },
        .rotation_angle = PPA_SRM_ROTATION_ANGLE_0,
        .scale_x = 1.0f,
        .scale_y = 1.0f,
        .mode = PPA_TRANS_MODE_BLOCKING,
    };
    esp_err_t err = ppa_do_scale_rotate_mirror(s_ppa, &op);
    if (err != ESP_OK) {
        return err;
    }
    jpeg_encode_cfg_t enc = {
        .width = w,
        .height = h,
        .src_type = JPEG_ENCODE_IN_FORMAT_RGB565,
        .sub_sample = JPEG_DOWN_SAMPLING_YUV422,
        .image_quality = quality,
    };
    return jpeg_encoder_process(s_jpeg, &enc, s_snap_rgb, w * h * 2, out, out_size, out_len);
}

static void serve_snapshot(const uint8_t *yuv, uint32_t w, uint32_t h, ppa_color_range_t range,
                           uint32_t seq, int quality)
{
    s_snap_result = yuv_to_jpeg(yuv, w, h, range, quality, s_jpeg_out, s_jpeg_out_size, &s_snap_len);
    __atomic_store_n(&s_snap_done_seq, seq, __ATOMIC_RELEASE);
    xSemaphoreGive(s_snap_done);
}

/* JPEG of the scaled frame for the stream clients. A failure drops that frame only. */
static void publish_stream_frame(void)
{
    uint32_t len = 0;
    esp_err_t err = yuv_to_jpeg(s_scaled, REC_OUT_WIDTH, REC_OUT_HEIGHT, PPA_COLOR_RANGE_LIMIT,
                                s_stream_q, s_stream_out, s_stream_out_size, &len);
    if (err != ESP_OK || len == 0 || len > REC_STREAM_JPEG_CAP) {
        ESP_LOGW(TAG, "stream frame dropped: %s, %" PRIu32 " bytes", esp_err_to_name(err), len);
        return;
    }
    xSemaphoreTake(s_stream_lock, portMAX_DELAY);
    memcpy(s_stream_buf, s_stream_out, len);
    s_stream_len = len;
    s_stream_seq++;
    xSemaphoreGive(s_stream_lock);
}

/* keep_short: false when closing because recording stops; partial segments are then dropped
 * like the Pi's record.sh did (the server's concat service rejects files under 9.5 s anyway). */
static void close_segment(bool keep_short)
{
    if (!s_seg_open || s_seg.count == 0) {
        s_seg_open = false;
        return;
    }
    s_seg_open = false;
    uint32_t frames = s_seg.count;
    uint32_t dur_ms = (uint32_t)(mp4_seg_duration_us(&s_seg) / 1000);
    if (!keep_short && dur_ms < MIN_KEEP_SEGMENT_MS) {
        ESP_LOGI(TAG, "dropping partial segment (%" PRIu32 " ms) at stop", dur_ms);
        xSemaphoreTake(s_stats_lock, portMAX_DELAY);
        s_stats.partial_dropped++;
        xSemaphoreGive(s_stats_lock);
        return;
    }
    uint8_t *file = NULL;
    size_t len = 0;
    esp_err_t err = mp4_seg_finalize(&s_seg, 0, &file, &len);
    if (err == ESP_OK) {
        err = segq_push(file, len, s_seg_start_us, frames, dur_ms);   /* takes ownership */
    }
    segq_stats_t qs;
    segq_get_stats(&qs);        /* before s_stats_lock: never nest the two */
    uint32_t queue_pushed = qs.pushed;

    xSemaphoreTake(s_stats_lock, portMAX_DELAY);
    if (err == ESP_ERR_TIMEOUT) {
        /* Dropped at the queue hand-off (queue worker stuck on the SD card, counted there as
         * dropped_handoff). The camera works, so this alone is no reason for a fault reboot,
         * unless the queue stays stuck: a hung SD call would otherwise lose everything for good. */
        int64_t now = esp_timer_get_time();
        s_last_segment_us = now;
        s_stats.segment_errors++;
        if (!s_handoff_stuck_since) {
            s_handoff_stuck_since = now;
        } else if (now - s_handoff_stuck_since > QUEUE_STUCK_US) {
            s_queue_stuck = true;
        }
    } else if (err == ESP_OK) {
        s_handoff_stuck_since = 0;
        s_last_segment_us = esp_timer_get_time();
        s_stats.segments++;
        s_stats.last_segment_bytes = len;
        s_stats.last_segment_frames = frames;
        s_stats.last_segment_ms = dur_ms;
        s_stats.camera_failed = false;
        /* Healthy again only once the queue worker takes segments in, not just because one fit in
         * the hand-off queue: a worker hung on the card at every boot would otherwise reset the
         * count each time and reboot forever. */
        if (s_stats.segments - queue_pushed <= 1) {
            s_fault_reboots = 0;
        }
    } else {
        s_stats.segment_errors++;
    }
    xSemaphoreGive(s_stats_lock);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "segment dropped: %s", esp_err_to_name(err));
    }
}

/* Reboot to recover, but at most MAX_FAULT_REBOOTS times in a row: after that keep the
 * network, SD backlog and API alive and report camera_failed instead of looping. */
static void fault_reboot(const char *why)
{
    if (s_fault_reboots >= MAX_FAULT_REBOOTS) {
        if (!s_stats.camera_failed) {
            ESP_LOGE(TAG, "%s; %d fault reboots in a row, not rebooting again", why, MAX_FAULT_REBOOTS);
            xSemaphoreTake(s_stats_lock, portMAX_DELAY);
            s_stats.camera_failed = true;
            xSemaphoreGive(s_stats_lock);
        }
        return;
    }
    s_fault_reboots++;
    ESP_LOGE(TAG, "%s, rebooting (%" PRIu32 "/%d)", why, s_fault_reboots, MAX_FAULT_REBOOTS);
    camera_write_reg(0x0103, 0x01);     /* sensor software reset: the module has no reset line */
    segq_prepare_restart(5000);         /* RAM queue to SD; the SD stays locked until the reset */
    esp_restart();
}

/* t_frame: capture time as far as the frame-rate lock can tell (t_us minus a late dequeue). */
static void encode_frame(int64_t t_us, int64_t t_frame)
{
    bool recording = s_enabled;
    if (recording && !s_was_enabled) {
        esp_h264_enc_force_idr(s_enc_param);    /* start the first segment on an IDR */
    }
    if (!recording && s_was_enabled) {
        close_segment(false);
    }
    s_was_enabled = recording;
    if (!recording) {
        return;
    }

    /* Cut at 10 s: request an IDR for this frame and start the new segment with it. */
    /* Cut at 100 frame periods by the same rounding the sample durations use (a dropped frame
     * counts as the period it left out; a burst of queued frames at start-up does not add one). */
    /* A late dequeue looks like a frame after a dropped one (two periods since the last), which
     * would end a file at 99 frames and shift every later name. So the cut decision, the closed
     * file's end and the new file's start use the capture time; the sample durations inside a
     * file are corrected by the muxer once the next frame shows the gap was a late dequeue. */
    if (s_seg_open && mp4_seg_elapsed_us(&s_seg, t_frame) >= REC_SEGMENT_US) {
        esp_h264_enc_force_idr(s_enc_param);
        s_cut_pending = true;
    }

    esp_h264_enc_in_frame_t in = {
        .raw_data = {.buffer = s_scaled, .len = REC_OUT_WIDTH * REC_OUT_HEIGHT * 3 / 2},
        .pts = (uint32_t)(t_us / 1000),
    };
    esp_h264_enc_out_frame_t out = {
        .raw_data = {.buffer = s_h264_out, .len = s_h264_out_size},
    };
    if (esp_h264_enc_process(s_enc, &in, &out) != ESP_H264_ERR_OK) {
        ESP_LOGE(TAG, "h264 encode failed");
        return;
    }
    bool idr = out.frame_type == ESP_H264_FRAME_TYPE_IDR;

    if (idr && (s_cut_pending || !s_seg_open)) {
        if (s_seg_open) {
            mp4_seg_end_at(&s_seg, t_frame);    /* this file ends where the next one starts */
        }
        close_segment(true);
        mp4_seg_reset(&s_seg);
        s_seg_open = true;
        s_cut_pending = false;
        s_seg_start_us = t_frame;
    }
    if (!s_seg_open) {
        return;     /* waiting for the first IDR */
    }
    if (mp4_seg_add(&s_seg, s_h264_out, out.length, idr, t_us) != ESP_OK) {
        ESP_LOGE(TAG, "segment full, closing early");
        close_segment(true);
        esp_h264_enc_force_idr(s_enc_param);
    }

    xSemaphoreTake(s_stats_lock, portMAX_DELAY);
    s_stats.encoded++;
    s_stats.encoded_bytes += out.length;
    xSemaphoreGive(s_stats_lock);
}

/* Frame-length write with a back-off: a sensor bus that times out must not cost the recorder
 * an I2C timeout on every frame. */
static void write_vts(int vts)
{
    if (s_vts_backoff > 0) {
        s_vts_backoff--;
        return;
    }
    if (camera_set_vts(vts) == ESP_OK) {
        s_lock_vts = vts;
        return;
    }
    s_vts_backoff = VTS_BACKOFF_FRAMES;
    xSemaphoreTake(s_stats_lock, portMAX_DELAY);
    s_stats.lock_vts_errors++;
    xSemaphoreGive(s_stats_lock);
}

static void lock_reset(void)
{
    s_lock_f = s_lock_resid = s_lock_avg = 0;
    s_lock_have_avg = false;
    s_lock_skips = 0;
    if (s_lock_vts != OV5647_MODE_VTS) {
        write_vts(OV5647_MODE_VTS);
    }
}

/* Returns how late this frame was dequeued (us) as far as the lock can tell, else 0: an outlier
 * against a locked phase, in a run no longer than the camera's buffers. Frames are never early,
 * so a phase behind the grid means a dequeue late by the rest of the period. */
static int32_t frame_rate_lock(int64_t t_us)
{
    if (!timekeep_valid()) {
        lock_reset();
        return 0;
    }
    /* After a clock step the phase moved: the outliers that follow are not late dequeues. */
    static uint32_t s_steps_seen;
    uint32_t steps = timekeep_step_count();
    if (steps != s_steps_seen) {
        s_steps_seen = steps;
        s_lock_skips = s_lock_skips > LOCK_LATE_RUN ? s_lock_skips : LOCK_LATE_RUN;
    }
    int64_t e = timekeep_mono_to_epoch_us(t_us) - LOCK_PHASE_US;
    int32_t phi = (int32_t)(((e % 100000) + 100000) % 100000);
    if (phi >= 50000) {
        phi -= 100000;      /* -50..+50 ms; positive = frame later than the grid */
    }
    if (s_lock_have_avg && fabsf(phi - s_lock_avg) > LOCK_OUTLIER_US && s_lock_skips < LOCK_REACQUIRE) {
        s_lock_skips++;
        if (fabsf(s_lock_avg) >= LOCK_LOCKED_US || s_lock_skips > LOCK_LATE_RUN) {
            return 0;
        }
        int32_t late = (int32_t)lroundf(phi - s_lock_avg);
        return late < 0 ? late + 100000 : late;
    }
    /* After a run of outliers the phase really moved (a clock step): start the average there. */
    bool reacquire = s_lock_skips >= LOCK_REACQUIRE;
    s_lock_skips = 0;
    s_lock_avg = s_lock_have_avg && !reacquire ? s_lock_avg + (phi - s_lock_avg) / 16.0f : (float)phi;
    s_lock_have_avg = true;

    s_lock_f -= LOCK_KI * phi;
    s_lock_f = fmaxf(-OV5647_LOCK_MAX_LINES, fminf(OV5647_LOCK_MAX_LINES, s_lock_f));
    float d = s_lock_f - LOCK_KP * phi + s_lock_resid;
    int q = (int)lroundf(d);
    q = q > OV5647_LOCK_MAX_LINES ? OV5647_LOCK_MAX_LINES : q < -OV5647_LOCK_MAX_LINES ? -OV5647_LOCK_MAX_LINES : q;
    s_lock_resid = fmaxf(-1.0f, fminf(1.0f, d - q));
    int vts = OV5647_MODE_VTS + q;
    if (vts != s_lock_vts) {
        write_vts(vts);
    }

    xSemaphoreTake(s_stats_lock, portMAX_DELAY);
    s_stats.lock_phase_us = (int32_t)s_lock_avg;
    s_stats.lock_lines_x100 = (int32_t)(s_lock_f * 100);
    s_stats.lock_vts = s_lock_vts;
    s_stats.locked = fabsf(s_lock_avg) < LOCK_LOCKED_US;
    xSemaphoreGive(s_stats_lock);
    return 0;
}

/* Moving average (1/16) and max of one stage's time, shown in /api/status to find what overruns the 100 ms frame. */
static void stage_time(uint32_t *avg, uint32_t *max, int64_t t0)
{
    uint32_t us = (uint32_t)(esp_timer_get_time() - t0);
    xSemaphoreTake(s_stats_lock, portMAX_DELAY);
    *avg = *avg ? *avg + ((int32_t)us - (int32_t)*avg) / 16 : us;
    if (us > *max) {
        *max = us;
    }
    xSemaphoreGive(s_stats_lock);
}

static void update_frame_stats(int64_t t_us)
{
    xSemaphoreTake(s_stats_lock, portMAX_DELAY);
    if (s_stats.last_frame_mono_us) {
        uint32_t dt_ms = (uint32_t)((t_us - s_stats.last_frame_mono_us) / 1000);
        if (dt_ms > 150) {
            s_stats.frame_gaps++;
        }
        if (dt_ms > s_stats.max_interval_ms) {
            s_stats.max_interval_ms = dt_ms;
        }
    }
    s_stats.frames++;
    s_stats.last_frame_mono_us = t_us;

    if (!s_win_start_us) {
        s_win_start_us = t_us;
    }
    s_win_frames++;
    if (t_us - s_win_start_us >= 10000000) {
        s_stats.fps = (s_win_frames - 1) * 1e6f / (float)(t_us - s_win_start_us);
        s_win_start_us = t_us;
        s_win_frames = 1;
    }
    xSemaphoreGive(s_stats_lock);
}

/* Pi parity: no new segment for 60 s while recording means something below is stuck.
 * Checked every loop, whatever path the frame took (scale or encode failures included). */
static void check_segment_progress(int64_t now)
{
    if (!s_enabled) {
        s_armed = false;
        return;
    }
    /* 64-bit: written and read under s_stats_lock, so status never sees half an update. */
    xSemaphoreTake(s_stats_lock, portMAX_DELAY);
    if (!s_armed) {
        s_armed = true;
        s_last_segment_us = now;
    }
    bool no_segment = now - s_last_segment_us > NO_SEGMENT_REBOOT_US;
    if (no_segment) {
        s_last_segment_us = now;    /* fault reboots exhausted: report, check again later */
    }
    xSemaphoreGive(s_stats_lock);
    if (no_segment) {
        fault_reboot("recording but no segment for 60 s");
    }
    if (s_queue_stuck) {
        s_queue_stuck = false;
        s_handoff_stuck_since = 0;
        fault_reboot("segment queue stuck for 5 min");
    }
}

static void recorder_task(void *arg)
{
    camera_info_t cam;
    camera_get_info(&cam);
    int64_t last_frame_us = esp_timer_get_time();

    while (true) {
        /* A hang in the PPA, encoder or a lock resets the chip, unless hangs already did so
         * MAX_FAULT_REBOOTS times in a row: then run unwatched until a segment succeeds. */
        if (!s_wdt_on && s_fault_reboots < MAX_FAULT_REBOOTS) {
            s_wdt_on = esp_task_wdt_add(NULL) == ESP_OK;
        }
        if (s_wdt_on) {
            esp_task_wdt_reset();
        }
        camera_frame_t f;
        if (camera_get_frame(&f) != ESP_OK) {
            int64_t now = esp_timer_get_time();
            xSemaphoreTake(s_stats_lock, portMAX_DELAY);
            s_stats.camera_timeouts++;
            xSemaphoreGive(s_stats_lock);
            ESP_LOGW(TAG, "no frame from camera");
            if (now - last_frame_us > STALL_REBOOT_US) {
                fault_reboot("camera stalled for 30 s");
                last_frame_us = now;
            }
            check_segment_progress(now);
            continue;
        }
        int64_t t_us = esp_timer_get_time();
        last_frame_us = t_us;
        update_frame_stats(t_us);
        int32_t late_us = frame_rate_lock(t_us);
        check_segment_progress(t_us);

        uint32_t snap_seq = __atomic_load_n(&s_snap_req_seq, __ATOMIC_ACQUIRE);
        bool snap = snap_seq != s_snap_done_seq;
        bool snap_full = s_snap_full;
        int snap_quality = s_snap_quality;
        if (snap && snap_full) {
            serve_snapshot(f.data, cam.width, cam.height, PPA_COLOR_RANGE_LIMIT, snap_seq, snap_quality);
        }
        bool stream = __atomic_load_n(&s_stream_clients, __ATOMIC_RELAXED) > 0;
        bool need_scaled = s_enabled || s_was_enabled || (snap && !snap_full) || stream;
        int64_t t_scale = esp_timer_get_time();
        esp_err_t scaled = ESP_FAIL;
        if (need_scaled) {
            scaled = REC_PIPELINE_040 ? ppa_scale_frame(&f, &cam) : box_scale_sharpen(&f, &cam);
        }
        camera_put_frame(&f);   /* hand the buffer back before encoding */

        if (need_scaled && scaled != ESP_OK) {
            ESP_LOGE(TAG, "scale failed: %s", esp_err_to_name(scaled));
            continue;
        }
        if (need_scaled) {
            if (!REC_PIPELINE_040) {
                neutralise_chroma();
            }
            stage_time(&s_stats.scale_us, &s_stats.scale_max_us, t_scale);
        }
        if (snap && !snap_full) {
            serve_snapshot(s_scaled, REC_OUT_WIDTH, REC_OUT_HEIGHT, PPA_COLOR_RANGE_LIMIT, snap_seq, snap_quality);
        }
        if (need_scaled) {
            int64_t t_enc = esp_timer_get_time();
            encode_frame(t_us, t_us - late_us);
            stage_time(&s_stats.encode_us, &s_stats.encode_max_us, t_enc);
        }
        static uint32_t s_stream_tick;
        if (stream && ++s_stream_tick % REC_STREAM_EVERY == 0) {       /* after the H.264 encode, so recording is never delayed by it */
            int64_t t_str = esp_timer_get_time();
            publish_stream_frame();
            stage_time(&s_stats.stream_us, &s_stats.stream_max_us, t_str);
        }
    }
}

static void fault_count_boot(void)
{
    static bool counted;
    if (counted) {
        return;
    }
    counted = true;
    if (s_fault_magic != FAULT_MAGIC) {     /* power-on: RTC no-init memory holds garbage */
        s_fault_magic = FAULT_MAGIC;
        s_fault_reboots = 0;
    } else {
        /* Watchdog and panic resets count as fault reboots too, so a hang that recurs on
         * every boot stops resetting after MAX_FAULT_REBOOTS (counter clears on a good segment). */
        esp_reset_reason_t why = esp_reset_reason();
        if (why == ESP_RST_TASK_WDT || why == ESP_RST_INT_WDT || why == ESP_RST_WDT || why == ESP_RST_PANIC) {
            s_fault_reboots++;
        }
    }
}

void recorder_start_failed(const char *why)
{
    fault_count_boot();
    if (s_fault_reboots >= MAX_FAULT_REBOOTS) {
        ESP_LOGE(TAG, "%s; %d fault reboots in a row, not rebooting again", why, MAX_FAULT_REBOOTS);
        if (s_stats_lock) {     /* the encoder failed after the stats existed: report it like a dead camera */
            xSemaphoreTake(s_stats_lock, portMAX_DELAY);
            s_stats.camera_failed = true;
            xSemaphoreGive(s_stats_lock);
        }
        return;
    }
    s_fault_reboots++;
    ESP_LOGE(TAG, "%s, rebooting (%" PRIu32 "/%d)", why, s_fault_reboots, MAX_FAULT_REBOOTS);
    camera_write_reg(0x0103, 0x01);     /* sensor software reset, if it answers at all */
    segq_prepare_restart(5000);
    esp_restart();
}

esp_err_t recorder_start(void)
{
    fault_count_boot();
    s_stats_lock = xSemaphoreCreateMutex();
    s_snap_lock = xSemaphoreCreateMutex();
    s_snap_done = xSemaphoreCreateBinary();
    s_stream_lock = xSemaphoreCreateMutex();
    ESP_RETURN_ON_FALSE(s_stats_lock && s_snap_lock && s_snap_done && s_stream_lock, ESP_ERR_NO_MEM, TAG, "sync objects");
    ESP_RETURN_ON_ERROR(init_encoder(), TAG, "encoder init");

    BaseType_t ok = xTaskCreatePinnedToCore(recorder_task, "recorder", TASK_STACK, NULL, TASK_PRIO, NULL, 1);
    ESP_RETURN_ON_FALSE(ok == pdPASS, ESP_ERR_NO_MEM, TAG, "task");
    s_started = true;
    if (s_fault_reboots) {
        ESP_LOGW(TAG, "started after %" PRIu32 " fault reboot(s)", s_fault_reboots);
    }
    ESP_LOGI(TAG, "recording %dx%d H.264 @ %d fps, GOP %d, QP %d-%d, %d s segments",
             REC_OUT_WIDTH, REC_OUT_HEIGHT, REC_FPS, REC_GOP, REC_QP_MIN, REC_QP_MAX, REC_SEGMENT_US / 1000000);
    return ESP_OK;
}

void recorder_set_enabled(bool on)
{
    s_enabled = on;
}

bool recorder_started(void)
{
    return s_started;
}

void recorder_get_stats(recorder_stats_t *out)
{
    if (!s_stats_lock) {    /* camera never came up, so the recorder was not started */
        memset(out, 0, sizeof(*out));
        out->enabled = s_enabled;
        out->camera_failed = true;
        out->fault_reboots = s_fault_reboots;
        return;
    }
    int64_t now = esp_timer_get_time();
    xSemaphoreTake(s_stats_lock, portMAX_DELAY);
    *out = s_stats;
    out->enabled = s_enabled;
    int64_t last_segment_us = s_last_segment_us;
    bool armed = s_armed;
    xSemaphoreGive(s_stats_lock);
    out->last_frame_age_ms = out->last_frame_mono_us ? (uint32_t)((now - out->last_frame_mono_us) / 1000) : UINT32_MAX;
    /* Until the task loop sees the first frame after a Start, s_last_segment_us is still from before
     * the stop: report the restart instead of a stale age. */
    out->last_segment_age_ms = out->enabled && !armed ? 0 :
                               last_segment_us ? (uint32_t)((now - last_segment_us) / 1000) : UINT32_MAX;
    out->fault_reboots = s_fault_reboots;
}

esp_err_t recorder_snapshot(bool full, int quality, recorder_jpeg_cb_t cb, void *ctx)
{
    ESP_RETURN_ON_FALSE(s_snap_lock && s_started, ESP_ERR_INVALID_STATE, TAG, "not started");
    xSemaphoreTake(s_snap_lock, portMAX_DELAY);
    xSemaphoreTake(s_snap_done, 0);     /* clear a stale give */
    uint32_t seq = s_snap_req_seq + 1;
    s_snap_full = full;
    s_snap_quality = quality;
    __atomic_store_n(&s_snap_req_seq, seq, __ATOMIC_RELEASE);

    esp_err_t ret = ESP_ERR_TIMEOUT;
    int64_t deadline = esp_timer_get_time() + 3000000;
    while (esp_timer_get_time() < deadline) {
        if (xSemaphoreTake(s_snap_done, pdMS_TO_TICKS(200)) == pdTRUE &&
            __atomic_load_n(&s_snap_done_seq, __ATOMIC_ACQUIRE) == seq) {
            ret = s_snap_result;
            if (ret == ESP_OK) {
                ret = cb(s_jpeg_out, s_snap_len, ctx);
            }
            break;
        }
    }
    xSemaphoreGive(s_snap_lock);
    return ret;
}

esp_err_t recorder_stream_acquire(uint32_t *seq)
{
    ESP_RETURN_ON_FALSE(s_stream_lock && s_started, ESP_ERR_INVALID_STATE, TAG, "not started");
    xSemaphoreTake(s_stream_lock, portMAX_DELAY);
    *seq = s_stream_seq;    /* the frame in the buffer may be old: wait for a newer one */
    xSemaphoreGive(s_stream_lock);
    __atomic_add_fetch(&s_stream_clients, 1, __ATOMIC_RELAXED);
    return ESP_OK;
}

void recorder_stream_release(void)
{
    __atomic_sub_fetch(&s_stream_clients, 1, __ATOMIC_RELAXED);
}

size_t recorder_stream_next(uint8_t *buf, size_t cap, uint32_t *seq, uint32_t timeout_ms)
{
    int64_t deadline = esp_timer_get_time() + (int64_t)timeout_ms * 1000;
    do {
        xSemaphoreTake(s_stream_lock, portMAX_DELAY);
        size_t len = 0;
        if (s_stream_seq != *seq && s_stream_len <= cap) {
            len = s_stream_len;
            memcpy(buf, s_stream_buf, len);
            *seq = s_stream_seq;
        }
        xSemaphoreGive(s_stream_lock);
        if (len) {
            return len;
        }
        vTaskDelay(pdMS_TO_TICKS(10));
    } while (esp_timer_get_time() < deadline);
    return 0;
}

void recorder_set_tune(int tf_share, int tf_thresh, int tf_pix, int stream_q)
{
    s_tf_share = tf_share;
    s_tf_pix = tf_pix;
    s_tf_thresh = tf_thresh;
    s_stream_q = stream_q;
}

void recorder_get_tune(int *tf_share, int *tf_thresh, int *tf_pix, int *stream_q)
{
    *tf_share = s_tf_share;
    *tf_pix = s_tf_pix;
    *tf_thresh = s_tf_thresh;
    *stream_q = s_stream_q;
}
