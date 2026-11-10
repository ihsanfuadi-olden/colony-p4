#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

/*
 * microSD (4-bit SDMMC) mounted as FAT at STORAGE_MOUNT_POINT. Never formats the card.
 * The card must be FAT32: ESP-IDF 5.5's FatFs is built without exFAT, so factory-formatted
 * SDXC cards (64 GB and up) need reformatting to FAT32.
 */

#define STORAGE_MOUNT_POINT "/sdcard"

typedef struct {
    bool mounted;
    char name[8];
    uint64_t total_bytes;
    uint64_t free_bytes;
} storage_info_t;

esp_err_t storage_mount(void);

/* Unmounts (if mounted) and mounts again, e.g. after repeated write errors or a re-inserted card. */
esp_err_t storage_remount(void);

bool storage_mounted(void);
void storage_get_info(storage_info_t *out);

/* Same, as of the last storage_get_info call (the queue worker makes one about every second).
 * Never waits for FatFs, which holds its volume lock through a whole segment write. */
void storage_get_info_cached(storage_info_t *out);

/* True once any boot of this dome has mounted a card (kept in NVS). Status tells "card
 * missing or unreadable" from "dome without a card" with it. */
bool storage_card_expected(void);
