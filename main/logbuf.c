#include "logbuf.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"

#define LOGBUF_SIZE (64 * 1024)
#define LINE_MAX_LEN 256

static char *s_buf;
static uint64_t s_total;    /* bytes ever written; position = s_total % LOGBUF_SIZE */
static portMUX_TYPE s_mux = portMUX_INITIALIZER_UNLOCKED;
static vprintf_like_t s_orig;

static void append(const char *p, size_t n)
{
    portENTER_CRITICAL(&s_mux);
    for (size_t i = 0; i < n; i++) {
        s_buf[(s_total + i) % LOGBUF_SIZE] = p[i];
    }
    s_total += n;
    portEXIT_CRITICAL(&s_mux);
}

static int log_hook(const char *fmt, va_list ap)
{
    char line[LINE_MAX_LEN];
    va_list copy;
    va_copy(copy, ap);
    int n = vsnprintf(line, sizeof(line), fmt, copy);
    va_end(copy);
    if (n > 0) {
        append(line, n < (int)sizeof(line) ? (size_t)n : sizeof(line) - 1);
    }
    return s_orig(fmt, ap);
}

void logbuf_init(void)
{
    s_buf = heap_caps_malloc(LOGBUF_SIZE, MALLOC_CAP_SPIRAM);
    if (s_buf) {
        s_orig = esp_log_set_vprintf(log_hook);
    }
}

size_t logbuf_read(uint64_t since, char *out, size_t max, uint64_t *next)
{
    if (!s_buf) {
        *next = 0;
        return 0;
    }
    portENTER_CRITICAL(&s_mux);
    uint64_t end = s_total;
    uint64_t start = since;
    if (end > LOGBUF_SIZE && start < end - LOGBUF_SIZE) {
        start = end - LOGBUF_SIZE;      /* older text was overwritten */
    }
    if (start > end) {
        start = end;
    }
    size_t n = (size_t)(end - start);
    if (n > max) {
        n = max;
    }
    for (size_t i = 0; i < n; i++) {
        out[i] = s_buf[(start + i) % LOGBUF_SIZE];
    }
    portEXIT_CRITICAL(&s_mux);
    *next = start + n;
    return n;
}
