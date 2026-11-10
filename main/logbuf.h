#pragma once

#include <stddef.h>
#include <stdint.h>

/*
 * Keeps the most recent log output in PSRAM so it can be read over HTTP
 * (replaces `journalctl` over SSH). Output still goes to the UART as well.
 */

void logbuf_init(void);

/* Copies log text written at or after `since` (a running byte counter) into `out`.
 * Returns bytes copied; *next is the counter to pass on the following call. */
size_t logbuf_read(uint64_t since, char *out, size_t max, uint64_t *next);
