#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

/*
 * Image tuning owned by the firmware and set live on the ISP: denoise (Bayer filter), sharpening,
 * demosaic, colour matrix, tone curve, contrast, brightness and lens shading correction.
 *
 * Espressif's IPA layer would pick these from tables in ipa/ov5647_dome.json keyed by the sensor
 * gain it believes in, but this firmware sets the gain on the sensor directly, so the IPA keeps
 * its 1x values at any real gain. These settings are therefore not in the JSON (the IPA keeps
 * saturation 0 and the statistics). Stored in NVS only when they differ from the defaults, so a
 * dome left at the defaults follows a change of them in a later firmware; applied at camera start
 * and on every change.
 */
typedef struct {
    uint8_t denoise;        /* Bayer filter level 2..20; 0 = off */
    /* Extra lens shading gain for one corner each, in percent on top of lsc (below), 0..255; the total gain stops below 4.0: for the
     * corners the lighting leaves darker than the rest (a water bottle, a food hopper). These four take
     * what was padding, so the stored layout of the other fields is unchanged. */
    uint8_t lsc_tl, lsc_tr, lsc_bl;
    float sharpen;          /* sharpening strength 0..7.9 (ISP m_coeff; h_coeff follows); 0 = off */
    uint8_t sharpen_floor;  /* detail below this level is not sharpened (it is mostly noise), 0..254 */
    uint8_t lsc_br;
    /* Extra recorder sharpening where lens shading correction lifts the image, in percent per unit of
     * extra gain, 0..200: strength x (1 + edge_sharpen/100 x (lsc gain - 1)). The lens resolves less
     * toward its corners, which are also the ones LSC lifts. 0 = the same sharpening everywhere. */
    uint8_t edge_sharpen;
    float demosaic;         /* gradient-aware demosaic, ratio 0.1..3.9; 0 = the ISP's reset ratio (1.0) */
    float color_matrix;     /* 0 = none (grey output needs none), 1 = Espressif's colour matrix */
    float gamma;            /* tone curve exponent 0.3..2.0; 1 = linear, below 1 lifts the shadows */
    uint8_t contrast;       /* 128 = unchanged */
    int8_t brightness;      /* -127..127 */
    uint8_t white_point;    /* input level the tone curve maps to full white, 128..255. The ISP's curve
                             * is straight between x = 16, 32, ..., 240, 255, so full white is reached
                             * at the first of these at or above the white point. */
    uint8_t lsc;            /* lens shading correction: extra gain at the frame corners in percent, 0..255
                             * (0 = off, 100 = corners x2), falling off toward the centre like a lens's
                             * vignetting. Lifts the corners that the lens and the IR lighting leave dark. */
} isp_tune_t;

/* Load the stored tuning (after NVS init), so the API reports it even if the camera fails. */
esp_err_t isp_tune_init(void);

/* Apply the loaded tuning. Call once the camera streams. */
esp_err_t isp_tune_start(void);

void isp_tune_get(isp_tune_t *out);

/* The values that reproduce the look before live tuning existed (firmware 0.3.10). */
void isp_tune_defaults(isp_tune_t *out);

bool isp_tune_same(const isp_tune_t *a, const isp_tune_t *b);

/* Apply live and store; also repeats a failed apply or store of the same values. ESP_ERR_INVALID_ARG
 * if a value is out of range and ESP_ERR_INVALID_STATE without a camera: nothing changes. ESP_FAIL
 * if the ISP refused it: the last values are written back (applied says whether that worked). Any
 * other error is from NVS: applied live but not stored, so the dome returns to the stored tuning
 * at the next start. */
esp_err_t isp_tune_set(const isp_tune_t *t);

/* Recorder sharpening strength per output pixel (REC_OUT_WIDTH x REC_OUT_HEIGHT, row-major, 64 = 1.0,
 * 16-byte aligned), built from lsc, edge_sharpen and isp_tune_set_rec_sharp; NULL when it is 1.0 everywhere. */
const uint8_t *isp_tune_sharp_map(void);

/* Recorder sharpening strength everywhere in percent (0..300, built-in 150), on top of edge_sharpen. Live only, not
 * stored: a restart returns to 150. */
void isp_tune_set_rec_sharp(int pct);
int isp_tune_rec_sharp(void);

/* Sensor noise per output pixel relative to an uncorrected one (same layout, 64 = 1.0): the LSC gain,
 * which multiplies the noise along with the light. The recorder's temporal average scales its noise
 * threshold by it. NULL when lsc is off. */
const uint8_t *isp_tune_noise_map(void);

/* applied: the ISP runs isp_tune_get()'s values (false before the camera starts, or if a write
 * failed). custom: they differ from the defaults. stored: they are what the next start loads. */
void isp_tune_state(bool *applied, bool *custom, bool *stored);
