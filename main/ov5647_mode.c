/*
 * Register table derived from Espressif's esp_cam_sensor OV5647
 * "MIPI_2lane_24Minput_RAW10_1280x960_binning_45fps" (Apache-2.0).
 * Changes: VTS 1093 -> 4918 (45 -> 10 fps), sensor AEC/AGC off with a
 * 30 ms / 1x default, BLC limits (0x4050/0x4051), correct HTS/VTS and
 * line time in the ISP info, and a caller-selected Bayer order (BGGR is
 * correct for this mode; verified with the colour-bar test pattern).
 */
#include "ov5647_mode.h"

#include <stdint.h>

/* Same layout as esp_cam_sensor's private ov5647_reginfo_t. */
typedef struct {
    uint16_t reg;
    uint8_t val;
} ov5647_reg_t;

#define REG_END 0xffff

/* 30 ms at 20.332 us/line = 1476 lines; exposure registers hold lines * 16. */
#define DEFAULT_EXP_REG  (1476 << 4)

static const ov5647_reg_t s_regs[] = {
    {0x3034, 0x1a},     /* 10-bit */
    {0x3035, 0x21},
    {0x3036, 0x6a},     /* PLL multiplier: PCLK 88.33 MHz from 24 MHz */
    {0x303c, 0x11},
    {0x3106, 0xf5},
    {0x3820, 0x01},     /* vertical binning */
    {0x3821, 0x03},     /* horizontal binning + sensor mirror */
    {0x3827, 0xec},
    {0x370c, 0x03},
    {0x3612, 0x59},
    {0x3618, 0x00},
    {0x5000, 0xff},     /* sensor ISP: LENC + defect pixel correction */
    {0x583e, 0xf0},
    {0x583f, 0x40},

    {0x5003, 0x08},
    {0x5a00, 0x08},
    {0x3000, 0x00},
    {0x3001, 0x00},
    {0x3002, 0x00},
    {0x3016, 0x08},
    {0x3017, 0xe0},
    {0x3018, 0x44},     /* 2-lane MIPI */
    {0x301c, 0xf8},
    {0x301d, 0xf0},
    {0x3a18, 0x03},     /* gain ceiling (unused with AGC off) */
    {0x3a19, 0xff},
    {0x3c00, 0x40},
    {0x3b07, 0x0c},
    {0x380c, 0x07},     /* HTS = 1796 */
    {0x380d, 0x04},
    {0x380e, OV5647_MODE_VTS >> 8},     /* VTS = 4918 -> 10 fps */
    {0x380f, OV5647_MODE_VTS & 0xff},
    {0x3814, 0x31},
    {0x3815, 0x31},
    {0x3808, 0x05},     /* output 1280 x 960 */
    {0x3809, 0x00},
    {0x380a, 0x03},
    {0x380b, 0xc0},
    {0x3800, 0x00},     /* array window x 24..2600, y 12..1944 */
    {0x3801, 0x18},
    {0x3802, 0x00},
    {0x3803, 0x0c},
    {0x3804, 0x0a},
    {0x3805, 0x27},
    {0x3806, 0x07},
    {0x3807, 0x97},
    {0x3811, 0x04},
    {0x3813, 0x02},

    {0x3630, 0x2e},
    {0x3632, 0xe2},
    {0x3633, 0x23},
    {0x3634, 0x44},
    {0x3636, 0x06},
    {0x3620, 0x64},
    {0x3621, 0xe0},
    {0x3600, 0x37},
    {0x3704, 0xa0},
    {0x3703, 0x5a},
    {0x3715, 0x78},
    {0x3717, 0x01},
    {0x3731, 0x02},
    {0x370b, 0x60},
    {0x3705, 0x1a},
    {0x3f05, 0x02},
    {0x3f06, 0x10},
    {0x3f01, 0x0a},

    {0x3a08, 0x01},
    {0x3a09, 0x28},
    {0x3a0a, 0x00},
    {0x3a0b, 0xf6},
    {0x3a0d, 0x08},
    {0x3a0e, 0x06},
    {0x3a0f, 0x58},
    {0x3a10, 0x50},
    {0x3a1b, 0x58},
    {0x3a1e, 0x50},
    {0x3a11, 0x60},
    {0x3a1f, 0x28},
    {0x4001, 0x02},
    {0x4004, 0x04},     /* black level lines */
    {0x4000, 0x09},
    /* BLC limits from the Raspberry Pi / mainline Linux ov5647 driver. Without them the
     * sensor's black-level calibration over-subtracts at high gain with exposure shorter
     * than the frame, clipping the image to black (measured on this board). */
    {0x4050, 0x6e},
    {0x4051, 0x8f},
    {0x4837, 0x16},
    {0x4800, 0x24},

    /* Manual exposure and gain: AEC/AGC off, 30 ms, 1x (firmware overrides from config). */
    {0x3503, 0x03},
    {0x3500, (DEFAULT_EXP_REG >> 16) & 0x0f},
    {0x3501, (DEFAULT_EXP_REG >> 8) & 0xff},
    {0x3502, DEFAULT_EXP_REG & 0xf0},
    {0x350a, 0x00},
    {0x350b, 0x10},

    {0x3212, 0xa0},
    {REG_END, 0x00},
};

static esp_cam_sensor_isp_info_t s_isp_info = {
    .isp_v1_info = {
        .version = 0,
        .pclk = OV5647_MODE_PCLK_HZ,
        .hts = OV5647_MODE_HTS,
        .vts = OV5647_MODE_VTS,
        .tline_ns = OV5647_MODE_LINE_NS,
        .bayer_type = ESP_CAM_SENSOR_BAYER_GBRG,
    },
};

/* esp_cam_sensor keeps a pointer to the active format, so this must be static. */
static esp_cam_sensor_format_t s_format = {
    .name = "dome_RAW10_1280x960_binning_10fps_manual",
    .format = ESP_CAM_SENSOR_PIXFORMAT_RAW10,
    .port = ESP_CAM_SENSOR_MIPI_CSI,
    .xclk = 24000000,
    .width = OV5647_MODE_WIDTH,
    .height = OV5647_MODE_HEIGHT,
    .regs = s_regs,
    .regs_size = sizeof(s_regs) / sizeof(s_regs[0]),
    .fps = OV5647_MODE_FPS,
    .isp_info = &s_isp_info,
    .mipi_info = {
        .mipi_clk = OV5647_MODE_PCLK_HZ * 5,   /* same PLL as the 45 fps mode */
        .lane_num = 2,
        .line_sync_en = true,
    },
    .reserved = NULL,
};

const esp_cam_sensor_format_t *ov5647_mode_960p10(esp_cam_sensor_bayer_pattern_t bayer)
{
    s_isp_info.isp_v1_info.bayer_type = bayer;
    return &s_format;
}

const char *ov5647_bayer_name(esp_cam_sensor_bayer_pattern_t bayer)
{
    static const char *names[] = {"RGGB", "GRBG", "GBRG", "BGGR"};
    return bayer <= ESP_CAM_SENSOR_BAYER_BGGR ? names[bayer] : "?";
}
