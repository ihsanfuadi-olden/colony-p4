#include "segq.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#include "esp_check.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "mp4_mux.h"
#include "storage.h"
#include "timekeep.h"

#define ROOT        STORAGE_MOUNT_POINT "/p4dome"
#define BACKLOG     ROOT "/backlog"
#define UNSYNC      ROOT "/unsync"
#define CORRUPT     ROOT "/corrupt"
#define MAX_DIR_ENTRIES   1024
#define WORKER_PERIOD_MS  1000
#define HANDOFF_DEPTH     16
#define HANDOFF_WAIT_MS   100
#define API_LOCK_MS       5000              /* HTTP callers give up (503) rather than hang on a slow card */
#define GUARD_DELETES_PER_TICK  25          /* attempts, so a read-only card cannot stall the worker */
#if P4DOME_FAULT_disk
#define GUARD_KEEP_HOURS        0           /* disk-full test build: exercise the guard in minutes */
#define GUARD_MIN_KEEP          30
#else
#define GUARD_KEEP_HOURS        2           /* never delete from the two newest hour directories */
#define GUARD_MIN_KEEP          0           /* (count floor only in the test build: counts can drift) */
#endif
#define GUARD_SKIP_SLOTS        8           /* files whose delete keeps failing are skipped */
#define UNSYNC_RENAMES_PER_TICK 50
#define SPILLS_PER_TICK         10
#define MIN_FREE_PSRAM_BLOCK    (6 * 1024 * 1024)   /* room to finalize + serve a segment */
#define SD_FAIL_REMOUNT         5
#define SD_REMOUNT_INTERVAL_US  (30 * 1000000LL)
#define SD_REMOUNT_MAX_US       (3600 * 1000000LL)  /* back-off cap for remounts that do not cure the errors */
#define SD_BACKOFF_QUIET_US     (600 * 1000000LL)   /* this long without a card error resets the back-off */
#define SD_MOUNT_RETRY_MAX_US   (600 * 1000000LL)   /* back-off cap for a card that does not mount; a new
                                                     * card is still found within 10 minutes */
#define READ_FAIL_SLOTS         32
#define QUARANTINE_AFTER_FAILS  8           /* read errors; spans at least one remount (SD_FAIL_REMOUNT) */
#define QUARANTINE_BAD_CONTENT  2           /* reads that succeed but fail the content check */
#define RESCAN_AFTER_ERROR_MS   (5 * 60 * 1000)
#define CARD_CHECK_MS           (60 * 60 * 1000)    /* SD self-test between scans: one tiny write an hour */
#define MONO_HOUR_US            3600000000LL
#define SD_DMA_ALIGN            128         /* PSRAM cache line: aligned buffers go to the SD card by DMA directly */

#if P4DOME_FAULT_disk
/* Disk-full test build: thresholds settable at runtime (/api/debug/guard), so the guard can be
 * exercised without filling the whole card. */
static int s_guard_high = SEGQ_DISK_HIGH_PCT, s_guard_low = SEGQ_DISK_LOW_PCT;
void segq_debug_set_guard(int high_pct, int low_pct)
{
    s_guard_high = high_pct;
    s_guard_low = low_pct;
}
#define GUARD_HIGH_PCT s_guard_high
#define GUARD_LOW_PCT  s_guard_low
#else
#define GUARD_HIGH_PCT SEGQ_DISK_HIGH_PCT
#define GUARD_LOW_PCT  SEGQ_DISK_LOW_PCT
#endif

static const char *TAG = "segq";

typedef struct seg {
    struct seg *next;
    uint8_t *data;
    size_t len;
    int64_t mono_start_us;
    uint32_t frames;
    uint32_t duration_ms;
    char name[SEGQ_NAME_MAX];   /* empty until the clock is valid */
} seg_t;

typedef struct {
    char name[SEGQ_NAME_MAX];
    uint8_t fails;
    uint32_t used;
} read_fail_t;

/* s_lock: the RAM queue, s_stats and every change on the SD card. s_pub_lock: the stats
 * snapshot status readers get, so they never wait for SD I/O. */
static SemaphoreHandle_t s_lock;
static SemaphoreHandle_t s_pub_lock;
static QueueHandle_t s_handoff;
static seg_t *s_head;
static seg_t *s_tail;
static char s_uid[32];
static segq_stats_t s_stats;
static segq_stats_t s_pub;
static volatile uint32_t s_dropped_handoff;
static uint32_t s_sd_fail_streak;
static volatile int s_sd_read_err;  /* card error seen by a reader without the lock; see note_read_error() */
static int64_t s_last_remount_us;
static int64_t s_remount_backoff_us = SD_REMOUNT_INTERVAL_US;
static int64_t s_mount_retry_us = SD_REMOUNT_INTERVAL_US;
static int64_t s_last_card_err_us;
static TaskHandle_t s_scan_task;
static volatile bool s_scanning;    /* no remount while the scan task walks the card */
static bool s_unsync_work = true;   /* nameable pre-sync files may exist */
static read_fail_t s_read_fails[READ_FAIL_SLOTS];
static uint32_t s_read_fail_clock;
static char s_guard_skip[GUARD_SKIP_SLOTS][SEGQ_NAME_MAX];
static int s_guard_skip_next;

static bool move_to_corrupt(const char *path, const char *name, const char *why);

/* ---- locking ---- */

static void publish(void)
{
    xSemaphoreTake(s_pub_lock, portMAX_DELAY);
    s_pub = s_stats;
    xSemaphoreGive(s_pub_lock);
}

static void lock(void)
{
    xSemaphoreTake(s_lock, portMAX_DELAY);
}

static bool lock_for(uint32_t ms)
{
    return xSemaphoreTake(s_lock, pdMS_TO_TICKS(ms)) == pdTRUE;
}

static void unlock(void)
{
    publish();
    xSemaphoreGive(s_lock);
}

/* ---- SD helpers ---- */

static bool sd_ok(void)
{
    return storage_mounted();
}

static int sd_used_pct(void)
{
    storage_info_t info;
    storage_get_info(&info);
    if (!info.mounted || !info.total_bytes) {
        return 0;
    }
    return (int)(100 - info.free_bytes * 100 / info.total_bytes);
}

/* Errors that point at the card or its connection. A full card, a full directory or a name
 * clash is not a reason to remount. */
static bool card_error(int e)
{
    return e == EIO || e == ENODEV || e == ETIMEDOUT || e == ENXIO;
}

/* Result of a write (or rename, delete). A read that works says nothing about writes (a worn
 * card turns read-only), so reads use sd_note_read_ok(). */
static void sd_note(int e)
{
    if (e == 0) {
        s_sd_fail_streak = 0;
        s_stats.sd_check = SEGQ_SD_OK;
        return;
    }
    s_stats.sd_errors++;
    if (card_error(e)) {
        /* Errors after a quiet spell are a new episode (a loose contact a remount cured): remounts
         * start again from SD_REMOUNT_INTERVAL_US. Errors that keep coming back (a bad directory
         * the listings hit, whatever the self-test after each remount says) keep the back-off. */
        int64_t now = esp_timer_get_time();
        if (now - s_last_card_err_us > SD_BACKOFF_QUIET_US) {
            s_remount_backoff_us = SD_REMOUNT_INTERVAL_US;
        }
        s_last_card_err_us = now;
        s_sd_fail_streak++;
        s_stats.sd_check = SEGQ_SD_FAILING;
    }
}

static void sd_note_read_ok(void)
{
    s_sd_fail_streak = 0;
}

/* Listings and stat() also run in the scan task without the lock: they only record a card
 * error here, and the worker counts it (sd_note) under the lock. */
static void note_read_error(int e)
{
    if (card_error(e)) {
        s_sd_read_err = e;
    }
}

static int err_no(void)
{
    return errno ? errno : EIO;
}

static void mkdirs(const char *path)
{
    char tmp[128];
    strlcpy(tmp, path, sizeof(tmp));
    for (char *p = tmp + strlen(STORAGE_MOUNT_POINT) + 1; *p; p++) {
        if (*p == '/') {
            *p = 0;
            mkdir(tmp, 0775);
            *p = '/';
        }
    }
    mkdir(tmp, 0775);
}

static bool file_exists(const char *path)
{
    struct stat st;
    errno = 0;
    if (stat(path, &st) == 0) {
        return true;
    }
    note_read_error(errno);     /* missing is ENOENT; a dead card must not look like "free" for long */
    return false;
}

/* 1 = the entry exists (size set if asked), 0 = it does not (ENOENT), -1 = the card could not
 * say. Opens the file rather than stat(), which may answer from another task's readdir cache. */
static int entry_size(const char *path, size_t *size)
{
    errno = 0;
    int fd = open(path, O_RDONLY);
    if (fd < 0) {
        return errno == ENOENT ? 0 : -1;
    }
    struct stat st;
    int r = fstat(fd, &st) == 0 ? 1 : -1;
    if (r == 1 && size) {
        *size = (size_t)st.st_size;
    }
    close(fd);
    return r;
}

static bool ends_with(const char *s, const char *suffix)
{
    size_t l = strlen(s), n = strlen(suffix);
    return l > n && strcmp(s + l - n, suffix) == 0;
}

/* ---- names and paths ---- */

/* name "<uid>_video_YYYYmmdd-HHMMSS.mp4" -> backlog dir ".../YYYYmmdd/HH" */
static bool backlog_dir_for(const char *name, char *dir, size_t len)
{
    const char *ts = strstr(name, "_video_");
    if (!ts || strlen(ts) < 7 + 15) {
        return false;
    }
    ts += 7;
    snprintf(dir, len, BACKLOG "/%.8s/%.2s", ts, ts + 9);
    return true;
}

/* Pre-sync files: "<boot>_<mono>.mp4" in unsync/<boot>/<mono hour>/, at most 360 per directory
 * (a FAT directory holds about 21k such entries; one flat directory would fill in 60 hours). */
static void unsync_name(uint32_t boot, int64_t mono, char *name, size_t len)
{
    snprintf(name, len, "%08" PRIx32 "_%013" PRId64 ".mp4", boot, mono);
}

static bool parse_unsync_name(const char *name, uint32_t *boot, int64_t *mono)
{
    int n = 0;
    return strlen(name) == 8 + 1 + 13 + 4 && sscanf(name, "%8" SCNx32 "_%13" SCNd64 ".mp4%n", boot, mono, &n) == 2 &&
           n == (int)strlen(name);
}

static void unsync_dir_for(uint32_t boot, int64_t mono, char *dir, size_t len)
{
    snprintf(dir, len, UNSYNC "/%08" PRIx32 "/%04" PRId64, boot, mono / MONO_HOUR_US);
}

/* Full SD path of a backlog or pre-sync file name. */
static bool path_for(const char *name, char *path, size_t len, bool *is_unsync)
{
    char dir[64];
    uint32_t boot;
    int64_t mono;
    *is_unsync = parse_unsync_name(name, &boot, &mono);
    if (*is_unsync) {
        unsync_dir_for(boot, mono, dir, sizeof(dir));
    } else if (!backlog_dir_for(name, dir, sizeof(dir))) {
        return false;
    }
    snprintf(path, len, "%s/%s", dir, name);
    return true;
}

static bool valid_name(const char *name)
{
    return name && name[0] && !strchr(name, '/') && !strstr(name, "..") && strlen(name) < SEGQ_NAME_MAX &&
           ends_with(name, ".mp4");
}

/* Writes data to dir/name via "<name>.<boot id>.tmp". Never replaces an existing file (EEXIST),
 * and only renames after every write, flush and the size check pass. The boot id keeps the
 * scan away from files this boot is still writing. Returns 0 or an errno. rename_failed (may be
 * NULL) is set when the rename returned an error, even if the file ended up in place: the card
 * is in trouble, and a moved-aside tmp may share its clusters. */
static int write_file(const char *dir, const char *name, const uint8_t *data, size_t len, bool *rename_failed)
{
    char path[160], tmp[176];
    mkdirs(dir);
    snprintf(path, sizeof(path), "%s/%s", dir, name);
    if (file_exists(path)) {
        return EEXIST;
    }
    snprintf(tmp, sizeof(tmp), "%s.%08" PRIx32 ".tmp", path, timekeep_boot_id());
    /* Never reopen a tmp left by an earlier failed rename (O_EXCL): truncating it would free
     * clusters its registered final entry may share. Move it aside instead. */
    errno = 0;
    int fd = open(tmp, O_WRONLY | O_CREAT | O_EXCL, 0666);
    if (fd < 0 && errno == EEXIST) {
        if (!move_to_corrupt(tmp, name, "leftover of a failed rename")) {
            return EIO;
        }
        errno = 0;
        fd = open(tmp, O_WRONLY | O_CREAT | O_EXCL, 0666);
    }
    if (fd < 0) {
        return err_no();
    }
    FILE *f = fdopen(fd, "wb");
    if (!f) {
        int e = err_no();
        close(fd);
        unlink(tmp);
        return e;
    }
    int e = 0;
    if (fwrite(data, 1, len, f) != len) {
        e = errno ? errno : ENOSPC;     /* a short write without an error is a full card */
    }
    if (fflush(f) != 0 && !e) {
        e = err_no();
    }
    if (fsync(fileno(f)) != 0 && !e) {
        e = err_no();
    }
    /* The size of the open file: stat() can answer from the scan task's last readdir (vfs_fat
     * caches one entry, unlocked), which may predate this write. */
    struct stat st;
    if (!e && (fstat(fileno(f), &st) != 0 || (size_t)st.st_size != len)) {
        e = EIO;
    }
    if (fclose(f) != 0 && !e) {
        e = err_no();
    }
    if (!e && rename(tmp, path) != 0) {
        e = err_no();
        if (rename_failed) {
            *rename_failed = true;
        }
        /* FatFs registers the new entry before it removes the old one, and can report an error
         * after both (a failed sync): read back where the file is. */
        size_t final_size = 0;
        int final = entry_size(path, &final_size);
        if (final < 0) {
            return e;           /* cannot tell whether the new entry exists: leave the tmp alone */
        }
        if (final == 1) {
            /* Both names may be there on the same clusters: never unlink the tmp, move it aside. */
            if (entry_size(tmp, NULL) != 0 && !move_to_corrupt(tmp, name, "leftover of a failed rename")) {
                return EIO;
            }
            return final_size == len ? 0 : e;   /* 0: in place under its final name */
        }
    }
    if (e) {
        unlink(tmp);    /* our own unfinished file, not renamed: no other entry uses its clusters */
    }
    return e;
}

typedef enum { CMP_SAME, CMP_DIFFERENT, CMP_UNKNOWN } cmp_t;

/* Whether path holds exactly these bytes: a retry after a write whose rename reported an error
 * but went through finds its own segment under the name, already stored. CMP_UNKNOWN if the
 * file could not be read (then nothing may be decided: storing it again under another name
 * would deliver the same video twice). */
static cmp_t content_compare(const char *path, const uint8_t *data, size_t len)
{
    enum { CHUNK = 4096 };
    FILE *f = fopen(path, "rb");
    if (!f) {
        return CMP_UNKNOWN;
    }
    struct stat st;
    uint8_t *buf = heap_caps_malloc(CHUNK, MALLOC_CAP_SPIRAM);
    cmp_t r = !buf || fstat(fileno(f), &st) != 0 ? CMP_UNKNOWN :
              (size_t)st.st_size != len ? CMP_DIFFERENT : CMP_SAME;
    for (size_t off = 0; r == CMP_SAME && off < len; off += CHUNK) {
        size_t n = len - off < CHUNK ? len - off : CHUNK;
        if (fread(buf, 1, n, f) != n) {
            r = CMP_UNKNOWN;        /* read error, not a difference */
        } else if (memcmp(buf, data + off, n) != 0) {
            r = CMP_DIFFERENT;
        }
    }
    free(buf);
    fclose(f);
    return r;
}

typedef enum { FILE_OK, FILE_BAD, FILE_IOERR } file_check_t;

/* Reads a whole file and checks structure and integrity hash. */
static file_check_t check_file(const char *path)
{
    FILE *f = fopen(path, "rb");
    if (!f) {
        return FILE_IOERR;
    }
    struct stat st;
    long sz = fstat(fileno(f), &st) == 0 ? (long)st.st_size : -1;
    uint8_t *buf = sz > 0 ? heap_caps_aligned_alloc(SD_DMA_ALIGN, sz, MALLOC_CAP_SPIRAM) : NULL;
    bool read_ok = buf && fread(buf, 1, sz, f) == (size_t)sz;
    fclose(f);
    file_check_t r = sz == 0 ? FILE_BAD : !read_ok ? FILE_IOERR :
                     mp4_file_verify(buf, sz) == ESP_OK ? FILE_OK : FILE_BAD;
    free(buf);
    return r;
}

/* Byte comparison; CMP_UNKNOWN if either file could not be read completely. */
static cmp_t files_compare(const char *a, const char *b)
{
    struct stat sa, sb;
    if (stat(a, &sa) != 0 || stat(b, &sb) != 0) {
        return CMP_UNKNOWN;
    }
    if (sa.st_size != sb.st_size) {
        return CMP_DIFFERENT;
    }
    FILE *fa = fopen(a, "rb"), *fb = fopen(b, "rb");
    char *ba = fa && fb ? heap_caps_malloc(8192, MALLOC_CAP_SPIRAM) : NULL;
    cmp_t r = ba ? CMP_SAME : CMP_UNKNOWN;
    long left = sa.st_size;
    while (r == CMP_SAME && left > 0) {
        size_t want = left < 4096 ? left : 4096;
        size_t na = fread(ba, 1, want, fa), nb = fread(ba + 4096, 1, want, fb);
        if (na != want || nb != want) {
            r = CMP_UNKNOWN;        /* read error, not a difference */
        } else if (memcmp(ba, ba + 4096, want) != 0) {
            r = CMP_DIFFERENT;
        }
        left -= want;
    }
    free(ba);
    if (fa) {
        fclose(fa);
    }
    if (fb) {
        fclose(fb);
    }
    return r;
}

/* Moves a file out of the way into corrupt/<boot>/ (rename only: never unlink a file whose
 * clusters may be shared with another directory entry after a reset during a rename). */
static bool move_to_corrupt(const char *path, const char *name, const char *why)
{
    char dir[64], to[192];
    snprintf(dir, sizeof(dir), CORRUPT "/%08" PRIx32, timekeep_boot_id());
    mkdirs(dir);
    snprintf(to, sizeof(to), "%s/%.56s.%lld", dir, name, (long long)esp_timer_get_time());
    if (rename(path, to) == 0) {
        s_stats.sd_corrupt++;
        ESP_LOGE(TAG, "%s: %s moved to %s", why, name, dir);
        return true;
    }
    ESP_LOGE(TAG, "%s: %s could not be moved aside", why, name);
    return false;
}

/* ---- directory walking ---- */

static int cmp_str(const void *a, const void *b)
{
    return strcmp(*(const char *const *)a, *(const char *const *)b);
}

typedef enum { LIST_DIRS, LIST_MP4, LIST_TMP, LIST_FILES } list_kind_t;

/* Sorted entry names of `dir`; -1 if the directory could not be read. Free with free_names(). */
static int list_sorted(const char *dir, char ***out, list_kind_t kind)
{
    *out = NULL;
    errno = 0;
    DIR *d = opendir(dir);
    if (!d) {
        note_read_error(errno);
        return -1;
    }
    char **names = heap_caps_calloc(MAX_DIR_ENTRIES, sizeof(char *), MALLOC_CAP_SPIRAM);
    if (!names) {
        closedir(d);
        return -1;
    }
    int n = 0;
    while (n < MAX_DIR_ENTRIES) {
        errno = 0;
        struct dirent *e = readdir(d);
        if (!e) {
            note_read_error(errno);     /* end of the directory leaves errno at 0 */
            break;
        }
        if (e->d_name[0] == '.') {
            continue;
        }
        bool is_dir = e->d_type == DT_DIR;
        bool mp4 = !is_dir && ends_with(e->d_name, ".mp4");
        bool tmp = !is_dir && ends_with(e->d_name, ".tmp");
        bool want = (kind == LIST_DIRS && is_dir) || (kind == LIST_MP4 && mp4) ||
                    (kind == LIST_TMP && tmp) || (kind == LIST_FILES && (mp4 || tmp));
        if (!want) {
            continue;
        }
        names[n] = heap_caps_malloc(strlen(e->d_name) + 1, MALLOC_CAP_SPIRAM);
        if (names[n]) {
            strcpy(names[n++], e->d_name);
        }
    }
    closedir(d);
    qsort(names, n, sizeof(char *), cmp_str);
    *out = names;
    return n;
}

static void free_names(char **names, int n)
{
    for (int i = 0; i < n; i++) {
        free(names[i]);
    }
    free(names);
}

/* Callback per file, oldest first; return false to stop. */
typedef bool (*visit_cb_t)(const char *dir, const char *name, void *ctx);

typedef struct {
    const char *from_l1;        /* skip first-level directories sorting before this */
    const char *from_l2;        /* ... and second-level ones before this inside from_l1 */
    bool (*want_l1)(const char *l1);
} visit_opts_t;

/* Walks root/<l1>/<l2>/<file>. Returns false if any directory could not be read, so a walk
 * that found nothing is not taken as proof that nothing is there. */
static bool visit_tree(const char *root, list_kind_t files, const visit_opts_t *o, visit_cb_t cb, void *ctx)
{
    char **l1;
    int n1 = list_sorted(root, &l1, LIST_DIRS);
    if (n1 < 0) {
        return false;
    }
    bool ok = true, go = true;
    for (int i = 0; go && i < n1; i++) {
        if (o && ((o->from_l1 && strcmp(l1[i], o->from_l1) < 0) || (o->want_l1 && !o->want_l1(l1[i])))) {
            continue;
        }
        bool first = o && o->from_l1 && o->from_l2 && strcmp(l1[i], o->from_l1) == 0;
        char d1[80];
        snprintf(d1, sizeof(d1), "%s/%s", root, l1[i]);
        char **l2;
        int n2 = list_sorted(d1, &l2, LIST_DIRS);
        ok = ok && n2 >= 0;
        for (int j = 0; go && j < n2; j++) {
            if (first && strcmp(l2[j], o->from_l2) < 0) {
                continue;
            }
            char d2[96];
            snprintf(d2, sizeof(d2), "%s/%s", d1, l2[j]);
            char **names;
            int nf = list_sorted(d2, &names, files);
            ok = ok && nf >= 0;
            for (int k = 0; go && k < nf; k++) {
                go = cb(d2, names[k], ctx);
            }
            free_names(names, nf > 0 ? nf : 0);
        }
        free_names(l2, n2 > 0 ? n2 : 0);
    }
    free_names(l1, n1);
    return ok;
}

static void remove_empty_parents(const char *dir)
{
    if (rmdir(dir) == 0) {
        char up[96];
        strlcpy(up, dir, sizeof(up));
        char *slash = strrchr(up, '/');
        if (slash) {
            *slash = 0;
            rmdir(up);
        }
    }
}

static uint32_t boot_of_dir(const char *dir)
{
    uint32_t boot = 0;
    sscanf(dir + strlen(UNSYNC) + 1, "%8" SCNx32, &boot);
    return boot;
}

/* Pre-sync files of boots that can be named (this boot once its anchor is saved, or an earlier
 * boot that had valid time) vs. boots that never had valid time. */
static bool boot_nameable(uint32_t boot)
{
    int64_t epoch;
    return timekeep_boot_epoch(boot, 0, &epoch);
}

static bool l1_unnameable(const char *l1)
{
    uint32_t boot = 0;
    sscanf(l1, "%8" SCNx32, &boot);
    return boot != timekeep_boot_id() && !boot_nameable(boot);
}

static bool l1_nameable(const char *l1)
{
    uint32_t boot = 0;
    sscanf(l1, "%8" SCNx32, &boot);
    return boot_nameable(boot);
}

/* ---- naming ---- */

static bool name_taken(const char *name, const seg_t *self)
{
    for (seg_t *s = s_head; s; s = s->next) {
        if (s != self && strcmp(s->name, name) == 0) {
            return true;
        }
    }
    char dir[64], path[160];
    if (!sd_ok() || !backlog_dir_for(name, dir, sizeof(dir))) {
        return false;
    }
    snprintf(path, sizeof(path), "%s/%s", dir, name);
    return file_exists(path);
}

static void name_at(char *out, size_t len, int64_t epoch_us, int bump)
{
    char ts[20];
    timekeep_format_local(epoch_us + bump * 1000000LL, ts, sizeof(ts));
    snprintf(out, len, "%s_video_%s.mp4", s_uid, ts);
}

/* The server parses the timestamp, so collisions are resolved by bumping seconds, never with suffixes. */
static void name_from_epoch(char *out, size_t len, int64_t epoch_us, const seg_t *self)
{
    for (int bump = 0; bump < 10; bump++) {
        name_at(out, len, epoch_us, bump);
        if (!name_taken(out, self)) {
            return;
        }
    }
    ESP_LOGW(TAG, "no free name near %s", out);
}

static void name_segment(seg_t *s)
{
    name_from_epoch(s->name, sizeof(s->name), timekeep_mono_to_epoch_us(s->mono_start_us), s);
}

/* ---- queue maintenance (worker, lock held) ---- */

static void insert_segment(seg_t *s)
{
    if (timekeep_valid()) {
        name_segment(s);
        strlcpy(s_stats.newest, s->name, sizeof(s_stats.newest));
    } else {
        s_stats.ram_unnamed++;
    }
    if (s_tail) {
        s_tail->next = s;
    } else {
        s_head = s;
    }
    s_tail = s;
    s_stats.ram_count++;
    s_stats.ram_bytes += s->len;
    s_stats.pushed++;
    ESP_LOGI(TAG, "segment %s: %" PRIu32 " frames, %" PRIu32 " ms, %u bytes",
             s->name[0] ? s->name : "(awaiting time)", s->frames, s->duration_ms, (unsigned)s->len);
}

static void drain_handoff(void)
{
    seg_t *s;
    while (xQueueReceive(s_handoff, &s, 0) == pdTRUE) {
        insert_segment(s);
    }
}

static void unlink_head(seg_t *s)
{
    s_head = s->next;
    if (!s_head) {
        s_tail = NULL;
    }
    s_stats.ram_count--;
    s_stats.ram_bytes -= s->len;
    if (!s->name[0]) {
        s_stats.ram_unnamed--;
    }
    free(s->data);
    free(s);
}

/* Moves the oldest RAM segment to SD. Returns false if it stayed in RAM. */
static bool spill_oldest(bool allow_drop)
{
    seg_t *s = s_head;
    int e = EIO;
    if (sd_ok()) {
        char dir[64];
        bool rename_failed = false;
        char name[SEGQ_NAME_MAX];
        if (s->name[0]) {
            backlog_dir_for(s->name, dir, sizeof(dir));
            strlcpy(name, s->name, sizeof(name));
        } else {
            unsync_dir_for(timekeep_boot_id(), s->mono_start_us, dir, sizeof(dir));
            unsync_name(timekeep_boot_id(), s->mono_start_us, name, sizeof(name));
        }
        e = write_file(dir, name, s->data, s->len, &rename_failed);
        if (e == EEXIST) {
            /* An earlier attempt may have stored it although its rename reported an error. */
            char path[160];
            snprintf(path, sizeof(path), "%s/%s", dir, name);
            cmp_t c = content_compare(path, s->data, s->len);
            if (c == CMP_SAME) {
                e = 0;
            } else if (c == CMP_UNKNOWN) {
                e = EIO;            /* cannot tell: keep it in RAM and look again next round */
            } else {                /* the name is used by other video: pick a free one */
                if (s->name[0]) {
                    name_segment(s);
                    backlog_dir_for(s->name, dir, sizeof(dir));
                    strlcpy(name, s->name, sizeof(name));
                } else {
                    /* Not expected for this boot's own start time, but it must never block the
                     * queue: 1 us later names the same second once time is known. */
                    unsync_name(timekeep_boot_id(), s->mono_start_us + 1, name, sizeof(name));
                }
                e = write_file(dir, name, s->data, s->len, &rename_failed);
            }
        }
        sd_note(rename_failed && e == 0 ? EIO : e);     /* stored, but the card returned an error */
    }

    if (e == 0) {
        s_stats.spilled++;
        if (s->name[0]) {
            s_stats.sd_count++;
        } else {
            s_stats.sd_unsync_pending++;
            s_unsync_work = true;
        }
    } else if (allow_drop) {
        s_stats.dropped_no_space++;
        ESP_LOGE(TAG, "SD unusable (%s) and RAM full, dropping %s", strerror(e), s->name[0] ? s->name : "(unnamed)");
    } else {
        return false;
    }
    unlink_head(s);
    return true;
}

typedef struct {
    int attempts;
    int deleted;
    int fail_streak;
    uint32_t *counter;
    uint32_t floor;         /* test build: stop once the counter is down to this (0 = no count floor) */
    char protect[96];       /* first protected directory: nothing from here on is deleted ("" = none) */
} guard_ctx_t;

static bool guard_skipped(const char *name)
{
    for (int i = 0; i < GUARD_SKIP_SLOTS; i++) {
        if (strcmp(s_guard_skip[i], name) == 0) {
            return true;
        }
    }
    return false;
}

static bool guard_delete_cb(const char *dir, const char *name, void *ctx)
{
    guard_ctx_t *g = ctx;
    if (g->protect[0] && strcmp(dir, g->protect) >= 0) {
        return false;       /* reached the newest hours (paths sort by time) */
    }
    if (guard_skipped(name)) {
        return true;
    }
    char path[160];
    snprintf(path, sizeof(path), "%s/%s", dir, name);
    g->attempts++;
    errno = 0;
    if (unlink(path) == 0) {
        sd_note(0);
        g->deleted++;
        g->fail_streak = 0;
        s_stats.dropped_disk_full++;
        if (*g->counter) {
            (*g->counter)--;
        }
        ESP_LOGW(TAG, "disk full, deleted oldest %s", name);
        remove_empty_parents(dir);
    } else {
        /* One undeletable file must not stop the guard for good: skip it from now on. Several
         * failures in a row point at the card: stop this round. */
        sd_note(err_no());
        strlcpy(s_guard_skip[s_guard_skip_next], name, SEGQ_NAME_MAX);
        s_guard_skip_next = (s_guard_skip_next + 1) % GUARD_SKIP_SLOTS;
        ESP_LOGE(TAG, "disk full, could not delete %s (skipped from now on)", name);
        g->fail_streak++;
    }
    return g->attempts < GUARD_DELETES_PER_TICK && g->fail_streak < 3 &&
           (g->floor == 0 || *g->counter > g->floor);
}

/* The oldest of the GUARD_KEEP_HOURS newest backlog hour directories, by position rather than
 * by count (counts can drift). False if the backlog could not be listed. */
static bool guard_protected_from(char *out, size_t len)
{
    out[0] = 0;
    if (GUARD_KEEP_HOURS == 0) {
        return true;
    }
    char **days;
    int nd = list_sorted(BACKLOG, &days, LIST_DIRS);
    if (nd < 0) {
        return false;
    }
    int need = GUARD_KEEP_HOURS;
    bool ok = true;
    for (int i = nd - 1; i >= 0 && need > 0; i--) {
        char d1[80];
        snprintf(d1, sizeof(d1), BACKLOG "/%s", days[i]);
        char **hours;
        int nh = list_sorted(d1, &hours, LIST_DIRS);
        ok = ok && nh >= 0;
        for (int j = nh - 1; j >= 0 && need > 0; j--, need--) {
            snprintf(out, len, "%s/%s", d1, hours[j]);
        }
        free_names(hours, nh > 0 ? nh : 0);
    }
    free_names(days, nd);
    return ok;
}

/* Hysteresis: starts at SEGQ_DISK_HIGH_PCT, runs (a bounded batch per tick) until below SEGQ_DISK_LOW_PCT.
 * Deletes the oldest named backlog down to its newest hour, then pre-sync files that cannot be named. */
static void disk_guard(void)
{
    static bool active;
    int used = sd_used_pct();
    if (used >= GUARD_HIGH_PCT) {
        active = true;
    } else if (used < GUARD_LOW_PCT) {
        active = false;
        s_stats.disk_full_other_data = false;
    }
    if (!active || !s_stats.sd_count_ready) {
        return;
    }
    guard_ctx_t g = {.counter = &s_stats.sd_count, .floor = GUARD_MIN_KEEP};
    if (!guard_protected_from(g.protect, sizeof(g.protect))) {
        return;     /* cannot tell which files are the newest: delete nothing this round */
    }
    if (GUARD_MIN_KEEP == 0 || s_stats.sd_count > GUARD_MIN_KEEP) {
        visit_tree(BACKLOG, LIST_MP4, NULL, guard_delete_cb, &g);
    }
    if (g.attempts == 0) {
        /* Backlog down to its newest hours: undeliverable pre-sync files of other boots go next. */
        guard_ctx_t u = {.counter = &s_stats.sd_unsync};
        visit_opts_t o = {.want_l1 = l1_unnameable};
        visit_tree(UNSYNC, LIST_MP4, &o, guard_delete_cb, &u);
        g.attempts = u.attempts;
    }
    if (g.attempts == 0) {
        /* Only our own files are ours to delete: if the card is full of other data, stop and report. */
        if (!s_stats.disk_full_other_data) {
            ESP_LOGE(TAG, "SD %d%% used but only the newest backlog is left: card holds other data", used);
        }
        s_stats.disk_full_other_data = true;
    }
}

typedef struct {
    int budget;
    uint32_t renamed;
    uint32_t seen;
} resolve_ctx_t;

/* Names one pre-sync file of a nameable boot and moves it into the backlog. */
static bool resolve_cb(const char *dir, const char *name, void *ctx)
{
    resolve_ctx_t *r = ctx;
    uint32_t boot;
    int64_t mono, epoch;
    r->seen++;
    if (r->budget <= 0) {
        return false;
    }
    if (!parse_unsync_name(name, &boot, &mono) || !timekeep_boot_epoch(boot, mono, &epoch)) {
        return true;
    }
    r->budget--;
    char from[160];
    snprintf(from, sizeof(from), "%s/%s", dir, name);
    /* A reset during an earlier rename of this file leaves its entry here and a second one on the
     * same clusters in the backlog, possibly at a bumped name or a second off. Find such a twin
     * before naming the file again, and never delete either entry: move this one aside. */
    for (int bump = -1; bump <= 3; bump++) {
        char target[SEGQ_NAME_MAX], tdir[64], to[160];
        name_at(target, sizeof(target), epoch, bump);
        backlog_dir_for(target, tdir, sizeof(tdir));
        snprintf(to, sizeof(to), "%s/%s", tdir, target);
        if (!file_exists(to)) {
            continue;
        }
        cmp_t c = files_compare(from, to);
        if (c == CMP_UNKNOWN) {
            return true;        /* read trouble: try again next round */
        }
        if (c == CMP_SAME) {
            if (move_to_corrupt(from, name, "duplicate entry of an earlier rename") && s_stats.sd_unsync_pending) {
                s_stats.sd_unsync_pending--;
            }
            remove_empty_parents(dir);
            return true;
        }
    }
    for (int bump = 0; bump < 10; bump++) {
        char target[SEGQ_NAME_MAX], tdir[64], to[160];
        name_at(target, sizeof(target), epoch, bump);
        backlog_dir_for(target, tdir, sizeof(tdir));
        snprintf(to, sizeof(to), "%s/%s", tdir, target);
        if (file_exists(to) || name_taken(target, NULL)) {
            continue;       /* taken on SD or by a RAM segment */
        }
        mkdirs(tdir);
        errno = 0;
        if (rename(from, to) == 0) {
            sd_note(0);
            r->renamed++;
            s_stats.sd_count++;
            if (s_stats.sd_unsync_pending) {
                s_stats.sd_unsync_pending--;
            }
            ESP_LOGI(TAG, "named pre-sync segment %s", target);
            remove_empty_parents(dir);
        } else {
            sd_note(err_no());
        }
        return true;
    }
    ESP_LOGW(TAG, "no free name for pre-sync %s", name);
    return true;
}

static void resolve_unsync(void)
{
    if (!s_unsync_work) {
        return;
    }
    resolve_ctx_t r = {.budget = UNSYNC_RENAMES_PER_TICK};
    visit_opts_t o = {.want_l1 = l1_nameable};
    bool ok = visit_tree(UNSYNC, LIST_MP4, &o, resolve_cb, &r);
    if (ok && r.seen == r.renamed && r.budget > 0) {
        s_unsync_work = false;      /* complete pass, nothing left that can be named now */
        if (boot_nameable(timekeep_boot_id())) {
            s_stats.sd_unsync_pending = 0;      /* else this boot's own spills still wait for time */
        }
    }
}

static void maybe_remount(void)
{
    int64_t now = esp_timer_get_time();
    bool failing = sd_ok() && s_sd_fail_streak >= SD_FAIL_REMOUNT;
    /* A pulled card is noticed by its errors and unmounted, so a new card is mounted fresh. But a
     * remount does not cure a bad sector or a broken FAT chain, which fails again on the next
     * listing: back off up to hourly instead of rescanning every 30 s (reset after
     * SD_BACKOFF_QUIET_US without a card error, see sd_note()). */
    int64_t wait = failing ? s_remount_backoff_us : s_mount_retry_us;
    /* Unmounting frees the FAT state under the scan task's open directories: wait for it. */
    if (!(failing || !sd_ok()) || s_scanning || now - s_last_remount_us < wait) {
        return;
    }
    s_last_remount_us = now;
    if (failing) {
        s_remount_backoff_us = s_remount_backoff_us * 2 < SD_REMOUNT_MAX_US ? s_remount_backoff_us * 2 : SD_REMOUNT_MAX_US;
    }
    ESP_LOGW(TAG, "SD %s, remounting", failing ? "failing" : "not mounted");
    esp_err_t err = storage_remount();
    if (err == ESP_OK) {
        s_mount_retry_us = SD_REMOUNT_INTERVAL_US;
    } else if (!failing) {
        /* No card, or one that does not mount (dead, not FAT32): each try holds the lock. */
        s_mount_retry_us = s_mount_retry_us * 2 < SD_MOUNT_RETRY_MAX_US ? s_mount_retry_us * 2 : SD_MOUNT_RETRY_MAX_US;
    }
    if (err == ESP_OK) {
        s_stats.sd_remounts++;
        s_sd_fail_streak = 0;
        s_stats.sd_check = SEGQ_SD_UNCHECKED;      /* checked again after the rescan */
        mkdirs(BACKLOG);
        mkdirs(UNSYNC);
        s_unsync_work = true;
        s_scanning = true;          /* card may have been swapped: recount */
        xTaskNotifyGive(s_scan_task);
    }
}

static bool ram_over_limit(void)
{
    return s_stats.ram_count > SEGQ_RAM_MAX_SEGMENTS || s_stats.ram_bytes > SEGQ_RAM_MAX_BYTES ||
           heap_caps_get_largest_free_block(MALLOC_CAP_SPIRAM) < MIN_FREE_PSRAM_BLOCK;
}

static void maintenance(void)
{
    int read_err = s_sd_read_err;
    if (read_err) {
        s_sd_read_err = 0;
        sd_note(read_err);      /* a listing or stat hit the card's error: status and remount see it */
    }
    /* Before any pre-sync rename of this boot, so it can be repeated after a reset. */
    timekeep_persist_anchor();
    static bool self_nameable;
    if (!self_nameable && boot_nameable(timekeep_boot_id())) {
        self_nameable = true;
        s_unsync_work = true;       /* this boot's own pre-sync spills can be named now */
    }
    if (timekeep_valid()) {
        for (seg_t *s = s_head; s; s = s->next) {
            if (!s->name[0]) {
                name_segment(s);
                s_stats.ram_unnamed--;
                strlcpy(s_stats.newest, s->name, sizeof(s_stats.newest));
                ESP_LOGI(TAG, "named pre-sync segment %s", s->name);
            }
        }
    }
    if (sd_ok() && !s_scanning) {
        resolve_unsync();
    }

    maybe_remount();
    for (int i = 0; i < SPILLS_PER_TICK && s_head && ram_over_limit(); i++) {
        /* Without usable SD, drop the oldest only when RAM is clearly overrun. */
        bool overrun = s_stats.ram_bytes > SEGQ_RAM_MAX_BYTES * 4 / 3 ||
                       heap_caps_get_largest_free_block(MALLOC_CAP_SPIRAM) < MIN_FREE_PSRAM_BLOCK / 2;
        if (!spill_oldest(overrun)) {
            break;      /* SD write failed; retry next round */
        }
    }

    if (sd_ok()) {
        disk_guard();
    }
}

/* ---- backlog scan: own task, so a month of files (~260k) never holds up new segments ---- */

typedef struct {
    uint32_t count;
    uint32_t unnameable;
    uint32_t nameable;
    uint32_t recovered;
    uint32_t removed;
    uint32_t set_aside;
} scan_ctx_t;

/* "<name>.<8 hex boot id>.tmp" -> final path and boot id; older firmware wrote "<name>.tmp". */
static void tmp_final_path(const char *path, char *final, size_t len, uint32_t *boot)
{
    strlcpy(final, path, len);
    size_t n = strlen(final);
    *boot = 0;
    if (n > 13 && final[n - 13] == '.' && sscanf(final + n - 12, "%8" SCNx32 ".tmp", boot) == 1) {
        final[n - 13] = 0;
    } else {
        final[n - 4] = 0;
    }
}

/* A .tmp from an earlier boot: the reset came during a spill. Complete (data synced, rename
 * not done) -> rename it. Final name already there -> the reset came inside the rename and both
 * entries may share the same clusters: move the tmp aside, never delete it. Incomplete -> its
 * own clusters, safe to delete. Unreadable -> leave it for the next boot. */
static void recover_tmp(const char *dir, const char *name, scan_ctx_t *c)
{
    char path[160], final[160];
    uint32_t boot;
    snprintf(path, sizeof(path), "%s/%s", dir, name);
    tmp_final_path(path, final, sizeof(final), &boot);
    if (boot == timekeep_boot_id()) {
        return;     /* being written right now */
    }
    file_check_t check = check_file(path);
    lock();
    if (file_exists(final)) {
        if (move_to_corrupt(path, name, "leftover of an interrupted rename")) {
            c->set_aside++;
        }
    } else if (check == FILE_OK && ends_with(final, ".mp4") && rename(path, final) == 0) {
        sd_note(0);
        c->recovered++;
        if (strncmp(dir, BACKLOG, strlen(BACKLOG)) == 0) {
            c->count++;
        }
        ESP_LOGW(TAG, "recovered segment whose rename was cut: %s", strrchr(final, '/') + 1);
    } else if (check == FILE_BAD) {
        /* Size 0: the reset came before the fsync, no clusters are recorded for it: delete.
         * Any size: it was synced complete, so "bad" means damaged or sharing clusters with a
         * file the server already took: move it aside, never unlink. */
        struct stat st;
        if (stat(path, &st) == 0 && st.st_size == 0) {
            if (unlink(path) == 0) {
                c->removed++;
            }
        } else if (move_to_corrupt(path, name, "damaged half-written file")) {
            c->set_aside++;
        }
    }
    unlock();
}

static bool scan_backlog_cb(const char *dir, const char *name, void *ctx)
{
    scan_ctx_t *c = ctx;
    if (ends_with(name, ".mp4")) {
        c->count++;
    } else {
        recover_tmp(dir, name, c);      /* every scan: a card first mounted late is recovered too */
    }
    return true;
}

static bool scan_unsync_cb(const char *dir, const char *name, void *ctx)
{
    scan_ctx_t *c = ctx;
    if (!ends_with(name, ".mp4")) {
        recover_tmp(dir, name, c);
        return true;
    }
    uint32_t boot = boot_of_dir(dir);
    if (boot == timekeep_boot_id() || boot_nameable(boot)) {
        c->nameable++;
    } else {
        c->unnameable++;
    }
    return true;
}

/* Returns false if the card could not be read completely. */
static bool scan(void)
{
    scan_ctx_t c = {0};
    bool ok = false;
    if (sd_ok()) {
        mkdirs(BACKLOG);
        mkdirs(UNSYNC);
        ok = visit_tree(BACKLOG, LIST_FILES, NULL, scan_backlog_cb, &c);
        ok = visit_tree(UNSYNC, LIST_FILES, NULL, scan_unsync_cb, &c) && ok;
    }
    /* Spills and deliveries during the scan may or may not be counted, depending on where the
     * scan was; the count is a status figure and self-corrects when the backlog lists empty. */
    lock();
    s_stats.sd_count = c.count;
    s_stats.sd_unsync = c.unnameable;
    s_stats.sd_unsync_pending = c.nameable;
    s_stats.sd_count_ready = true;      /* even if partial: the disk guard must keep running */
    s_stats.tmp_recovered += c.recovered;
    if (c.nameable || c.recovered) {
        s_unsync_work = true;       /* a recovered file may be a pre-sync one that can be named now */
    }
    unlock();
    ESP_LOGI(TAG, "SD: %" PRIu32 " backlog, %" PRIu32 " pre-sync (%" PRIu32 " nameable)%s; "
             "%" PRIu32 " half-written recovered, %" PRIu32 " removed, %" PRIu32 " set aside",
             c.count, c.unnameable + c.nameable, c.nameable, ok ? "" : " (scan incomplete, retrying later)",
             c.recovered, c.removed, c.set_aside);
    return ok || !sd_ok();
}

/* Write, rename, read back and delete a probe file, so status says whether the card works
 * before a server outage needs it (spills are its only other writes): after every scan and
 * every CARD_CHECK_MS. A full card counts as working: the guard frees our own files, and
 * disk_full_other_data reports the rest. */
static void check_card(void)
{
    lock();
    if (!sd_ok()) {
        s_stats.sd_check = SEGQ_SD_UNCHECKED;
        unlock();
        return;
    }
    static const uint8_t probe[] = "p4dome SD self-test";
    static uint32_t probes;
    char name[48], path[96];
    /* A new name each time: a probe left by a failed check is never unlinked (below). */
    snprintf(name, sizeof(name), "selftest_%08" PRIx32 "_%" PRIu32 ".bin", timekeep_boot_id(), probes++);
    snprintf(path, sizeof(path), ROOT "/%s", name);
    bool rename_failed = false;
    int e = write_file(ROOT, name, probe, sizeof(probe), &rename_failed);
    storage_info_t info;
    storage_get_info(&info);
    bool full = e == ENOSPC || (e && info.mounted && info.free_bytes < 64 * 1024);     /* FatFs may say EIO */
    uint8_t back[sizeof(probe)] = {0};
    FILE *f = e ? NULL : fopen(path, "rb");
    bool ok = f && fread(back, 1, sizeof(back), f) == sizeof(back) && memcmp(back, probe, sizeof(probe)) == 0;
    if (f) {
        fclose(f);
    }
    if (rename_failed) {
        ok = false;         /* never unlink it: that could free clusters the leftover tmp still uses */
    } else {
        ok = full || (ok && unlink(path) == 0);
    }
    if (ok) {
        sd_note(0);         /* also clears the fail streak (not the remount back-off: it follows a remount) */
    } else {
        s_stats.sd_check = SEGQ_SD_FAILING;
        s_stats.sd_errors++;
        ESP_LOGE(TAG, "SD self-test failed (write %d): the card cannot hold a backlog", e);
    }
    unlock();
}

static void scan_task(void *arg)
{
    bool ok = scan();
    check_card();
    while (true) {
        s_scanning = false;
        /* Rescan after a remount, or a while after an incomplete scan; between scans, check the
         * card every CARD_CHECK_MS (a card can die or turn read-only while the server keeps up,
         * and only an outage would show it otherwise). */
        bool woken = ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(ok ? CARD_CHECK_MS : RESCAN_AFTER_ERROR_MS)) != 0;
        if (!woken && ok) {
            check_card();
            continue;
        }
        lock();             /* the worker checks s_scanning under the lock before a remount */
        s_scanning = true;
        unlock();
        ok = scan();
        check_card();
    }
}

static void worker_task(void *arg)
{
    int64_t last_maint = 0;
    while (true) {
        seg_t *s;
        if (xQueueReceive(s_handoff, &s, pdMS_TO_TICKS(WORKER_PERIOD_MS)) == pdTRUE) {
            lock();
            insert_segment(s);
            drain_handoff();
            unlock();
        }
        int64_t now = esp_timer_get_time();
        if (now - last_maint < WORKER_PERIOD_MS * 1000LL) {
            continue;
        }
        last_maint = now;
        lock();
        maintenance();
        unlock();
    }
}

/* ---- public API ---- */

esp_err_t segq_init(const char *uid)
{
    strlcpy(s_uid, uid, sizeof(s_uid));
    s_lock = xSemaphoreCreateMutex();
    s_pub_lock = xSemaphoreCreateMutex();
    s_handoff = xQueueCreate(HANDOFF_DEPTH, sizeof(seg_t *));
    ESP_RETURN_ON_FALSE(s_lock && s_pub_lock && s_handoff, ESP_ERR_NO_MEM, TAG, "sync objects");
    publish();
    s_scanning = true;
    BaseType_t ok = xTaskCreatePinnedToCore(scan_task, "segq_scan", 6144, NULL, 3, &s_scan_task, 0);
    if (ok == pdPASS) {
        ok = xTaskCreatePinnedToCore(worker_task, "segq", 6144, NULL, 4, NULL, 0);
    }
    return ok == pdPASS ? ESP_OK : ESP_ERR_NO_MEM;
}

esp_err_t segq_push(uint8_t *file, size_t len, int64_t mono_start_us, uint32_t frames, uint32_t duration_ms)
{
    seg_t *s = s_handoff ? heap_caps_calloc(1, sizeof(seg_t), MALLOC_CAP_SPIRAM) : NULL;
    if (!s) {
        free(file);
        return ESP_ERR_NO_MEM;
    }
    s->data = file;
    s->len = len;
    s->mono_start_us = mono_start_us;
    s->frames = frames;
    s->duration_ms = duration_ms;
    if (xQueueSend(s_handoff, &s, pdMS_TO_TICKS(HANDOFF_WAIT_MS)) != pdTRUE) {
        s_dropped_handoff++;
        ESP_LOGE(TAG, "hand-off queue full (worker stuck on SD?), segment dropped");
        free(file);
        free(s);
        return ESP_ERR_TIMEOUT;
    }
    return ESP_OK;
}

typedef struct {
    segq_item_t *items;
    int max;
    int n;
    int visited;
    const char *after;
    char after_dir[96];     /* names only compare within the directory of `after` (a uid change
                             * would otherwise reorder them); later directories are all newer */
} list_ctx_t;

static bool list_cb(const char *dir, const char *name, void *ctx)
{
    list_ctx_t *c = ctx;
    if (c->after && strcmp(dir, c->after_dir) == 0 && strcmp(name, c->after) <= 0) {
        return true;
    }
    char path[160];
    snprintf(path, sizeof(path), "%s/%s", dir, name);
    c->visited++;
    struct stat st;
    if (stat(path, &st) == 0) {
        strlcpy(c->items[c->n].name, name, SEGQ_NAME_MAX);
        c->items[c->n].size = st.st_size;
        c->items[c->n].on_sd = true;
        c->n++;
    } else {
        sd_note(err_no());
    }
    return c->n < c->max && c->visited < c->max * 4;
}

int segq_list(segq_item_t *items, int max, segq_where_t where, const char *after)
{
    if (after && !after[0]) {
        after = NULL;
    }
    if (!lock_for(API_LOCK_MS)) {
        return -1;
    }
    int n = 0;
    if (where == SEGQ_WHERE_RAM) {
        for (seg_t *s = s_head; s && n < max; s = s->next) {
            if (s->name[0] && (!after || strcmp(s->name, after) > 0)) {
                strlcpy(items[n].name, s->name, SEGQ_NAME_MAX);
                items[n].size = s->len;
                items[n].on_sd = false;
                n++;
            }
        }
    } else if (sd_ok()) {
        list_ctx_t c = {.items = items, .max = max, .after = after};
        char l1[16] = "", l2[24] = "";
        visit_opts_t o = {0};
        uint32_t boot;
        int64_t mono;
        if (where == SEGQ_WHERE_SD) {
            const char *ts = after ? strstr(after, "_video_") : NULL;
            if (ts && strlen(ts) >= 7 + 15) {
                snprintf(l1, sizeof(l1), "%.8s", ts + 7);
                snprintf(l2, sizeof(l2), "%.2s", ts + 7 + 9);
                o.from_l1 = l1;
                o.from_l2 = l2;
                backlog_dir_for(after, c.after_dir, sizeof(c.after_dir));
            }
        } else {
            o.want_l1 = l1_unnameable;
            if (after && parse_unsync_name(after, &boot, &mono)) {
                snprintf(l1, sizeof(l1), "%08" PRIx32, boot);
                snprintf(l2, sizeof(l2), "%04" PRId64, mono / MONO_HOUR_US);
                o.from_l1 = l1;
                o.from_l2 = l2;
                unsync_dir_for(boot, mono, c.after_dir, sizeof(c.after_dir));
            }
        }
        bool ok = visit_tree(where == SEGQ_WHERE_SD ? BACKLOG : UNSYNC, LIST_MP4, &o, list_cb, &c);
        n = c.n;
        if (ok && !after && c.visited == 0 && s_stats.sd_count_ready) {
            /* complete, error-free walk found nothing: correct a drifted count */
            if (where == SEGQ_WHERE_SD) {
                s_stats.sd_count = 0;
            } else {
                s_stats.sd_unsync = 0;
            }
        }
    }
    unlock();
    return n;
}

static read_fail_t *read_fail_slot(const char *name, bool create)
{
    read_fail_t *victim = NULL;
    for (int i = 0; i < READ_FAIL_SLOTS; i++) {
        read_fail_t *r = &s_read_fails[i];
        if (r->name[0] && strcmp(r->name, name) == 0) {
            r->used = ++s_read_fail_clock;
            return r;
        }
        if (!victim || (victim->name[0] && (!r->name[0] || r->used < victim->used))) {
            victim = r;     /* an empty slot, else the least recently used */
        }
    }
    if (!create) {
        return NULL;
    }
    strlcpy(victim->name, name, sizeof(victim->name));
    victim->fails = 0;
    victim->used = ++s_read_fail_clock;
    return victim;
}

/* A file that keeps failing is moved out of the backlog (never deleted). */
static void count_read_failure(const char *path, const char *name, bool is_unsync, int weight)
{
    read_fail_t *rf = read_fail_slot(name, true);
    rf->fails += weight;
    if (rf->fails >= QUARANTINE_AFTER_FAILS && move_to_corrupt(path, name, "unreadable or damaged segment")) {
        uint32_t *count = is_unsync ? &s_stats.sd_unsync : &s_stats.sd_count;
        if (*count) {
            (*count)--;
        }
        rf->name[0] = 0;
    }
}

esp_err_t segq_read(const char *name, uint8_t **data, size_t *len)
{
    ESP_RETURN_ON_FALSE(valid_name(name), ESP_ERR_INVALID_ARG, TAG, "bad name");
    *data = NULL;
    if (!lock_for(API_LOCK_MS)) {
        return ESP_ERR_TIMEOUT;
    }
    esp_err_t ret = ESP_ERR_NOT_FOUND;
    seg_t *prev = NULL;
    for (seg_t *s = s_head; s; prev = s, s = s->next) {
        if (strcmp(s->name, name) == 0) {
            *data = heap_caps_malloc(s->len, MALLOC_CAP_SPIRAM);
            if (!*data) {
                ret = ESP_ERR_NO_MEM;
                break;
            }
            memcpy(*data, s->data, s->len);
            if (mp4_file_verify(*data, s->len) != ESP_OK) {
                free(*data);
                *data = NULL;
                ret = ESP_FAIL;
                if (mp4_file_verify(s->data, s->len) == ESP_OK) {
                    break;      /* only the copy went wrong: the segment is fine, serve it next time */
                }
                /* Damaged in PSRAM after it was finished: never deliver it (the server's SHA
                 * would be taken over the damaged data). Keep it in corrupt/ for a look, as on SD. */
                char dir[64];
                snprintf(dir, sizeof(dir), CORRUPT "/%08" PRIx32, timekeep_boot_id());
                bool kept = sd_ok() && write_file(dir, s->name, s->data, s->len, NULL) == 0;
                ESP_LOGE(TAG, "%s damaged in RAM, %s", name, kept ? "moved to corrupt/" : "dropped (no SD)");
                s_stats.ram_damaged++;
                if (prev) {
                    prev->next = s->next;
                } else {
                    s_head = s->next;
                }
                if (s_tail == s) {
                    s_tail = prev;
                }
                s_stats.ram_count--;
                s_stats.ram_bytes -= s->len;
                free(s->data);
                free(s);
                publish();
            } else {
                *len = s->len;
                ret = ESP_OK;
            }
            break;
        }
    }
    char path[160];
    bool is_unsync;
    if (ret == ESP_ERR_NOT_FOUND && sd_ok() && path_for(name, path, sizeof(path), &is_unsync)) {
        errno = 0;
        FILE *f = fopen(path, "rb");
        if (!f) {
            if (errno != ENOENT) {
                sd_note(err_no());
                ret = ESP_FAIL;     /* card trouble, not a missing file */
            }
        } else {
            struct stat st;
            long sz = fstat(fileno(f), &st) == 0 ? (long)st.st_size : -1;
            *data = sz > 0 ? heap_caps_aligned_alloc(SD_DMA_ALIGN, sz, MALLOC_CAP_SPIRAM) : NULL;
            errno = 0;
            bool read_ok = *data && fread(*data, 1, sz, f) == (size_t)sz;
            int e = read_ok ? 0 : err_no();
            fclose(f);
            if (read_ok && mp4_file_verify(*data, sz) == ESP_OK) {
                *len = sz;
                ret = ESP_OK;
                sd_note_read_ok();
                read_fail_t *rf = read_fail_slot(name, false);
                if (rf) {
                    rf->name[0] = 0;
                }
            } else if (sz > 0 && !*data) {
                ret = ESP_ERR_NO_MEM;       /* transient: keep the file */
            } else {
                free(*data);
                *data = NULL;
                ret = ESP_FAIL;
                if (sz == 0) {
                    count_read_failure(path, name, is_unsync, QUARANTINE_AFTER_FAILS);  /* empty: never valid */
                } else if (read_ok) {
                    /* Read fine but the content check failed: damaged on the card. */
                    count_read_failure(path, name, is_unsync, QUARANTINE_AFTER_FAILS / QUARANTINE_BAD_CONTENT);
                } else {
                    /* Possibly a transient SD error: only quarantine a file that keeps failing. */
                    sd_note(e);
                    count_read_failure(path, name, is_unsync, 1);
                }
            }
        }
    }
    unlock();
    return ret;
}

esp_err_t segq_delete(const char *name, uint32_t expected_size)
{
    ESP_RETURN_ON_FALSE(valid_name(name), ESP_ERR_INVALID_ARG, TAG, "bad name");
    if (!lock_for(API_LOCK_MS)) {
        return ESP_ERR_TIMEOUT;
    }
    esp_err_t ret = ESP_ERR_NOT_FOUND;
    bool from_ram = false;
    seg_t *prev = NULL;
    for (seg_t *s = s_head; s; prev = s, s = s->next) {
        if (strcmp(s->name, name) == 0) {
            if (expected_size && s->len != expected_size) {
                ret = ESP_ERR_INVALID_SIZE;     /* not the segment the server stored */
                break;
            }
            if (prev) {
                prev->next = s->next;
            } else {
                s_head = s->next;
            }
            if (s_tail == s) {
                s_tail = prev;
            }
            s_stats.ram_count--;
            s_stats.ram_bytes -= s->len;
            free(s->data);
            free(s);
            ret = ESP_OK;
            from_ram = true;
            break;
        }
    }
    char path[160];
    bool is_unsync;
    struct stat st;
    if (ret == ESP_ERR_NOT_FOUND && sd_ok() && path_for(name, path, sizeof(path), &is_unsync) && stat(path, &st) == 0) {
        errno = 0;
        if (expected_size && (uint32_t)st.st_size != expected_size) {
            ret = ESP_ERR_INVALID_SIZE;
        } else if (unlink(path) == 0) {
            sd_note(0);
            uint32_t *count = is_unsync ? &s_stats.sd_unsync : &s_stats.sd_count;
            if (*count) {
                (*count)--;
            }
            char *slash = strrchr(path, '/');
            *slash = 0;
            remove_empty_parents(path);
            ret = ESP_OK;
        } else {
            sd_note(err_no());
            ret = ESP_FAIL;
        }
    }
    if (ret == ESP_OK) {
        s_stats.delivered++;
        if (from_ram) {
            s_stats.delivered_ram++;
        }
    }
    unlock();
    return ret;
}

esp_err_t segq_prepare_restart(uint32_t timeout_ms)
{
    if (!s_lock) {
        return ESP_ERR_INVALID_STATE;
    }
    static bool s_restarting;
    static int64_t s_first_deadline;
    int64_t deadline = esp_timer_get_time() + (int64_t)timeout_ms * 1000;
    if (__atomic_test_and_set(&s_restarting, __ATOMIC_ACQ_REL)) {
        /* Another task is flushing for its own restart: let it finish and reset the chip,
         * rather than resetting in the middle of its SD write. */
        int64_t until = __atomic_load_n(&s_first_deadline, __ATOMIC_ACQUIRE);
        int64_t wait_us = (until ? until : deadline) - esp_timer_get_time() + 2000000;
        vTaskDelay(pdMS_TO_TICKS(wait_us > 0 ? wait_us / 1000 : 0));
        return ESP_ERR_TIMEOUT;
    }
    __atomic_store_n(&s_first_deadline, deadline, __ATOMIC_RELEASE);
    if (!lock_for(timeout_ms)) {
        return ESP_ERR_TIMEOUT;     /* worker stuck on SD: restart anyway */
    }
    uint32_t flushed = 0;
    do {
        drain_handoff();            /* segments the recorder finished meanwhile too */
        while (s_head && esp_timer_get_time() < deadline && spill_oldest(false)) {
            flushed++;
        }
    } while (uxQueueMessagesWaiting(s_handoff) && esp_timer_get_time() < deadline);
    ESP_LOGI(TAG, "flushed %" PRIu32 " RAM segments to SD before restart%s", flushed, s_head ? " (some left)" : "");
    publish();
    /* The lock stays held: nothing may touch the SD card between here and the reset. */
    return s_head ? ESP_FAIL : ESP_OK;
}

const char *segq_uid(void)
{
    return s_uid;
}

bool segq_ready(void)
{
    if (!s_pub_lock) {
        return false;
    }
    xSemaphoreTake(s_pub_lock, portMAX_DELAY);
    bool ready = s_pub.sd_count_ready;
    xSemaphoreGive(s_pub_lock);
    return ready;
}

void segq_get_stats(segq_stats_t *out)
{
    if (!s_pub_lock) {
        memset(out, 0, sizeof(*out));
        return;
    }
    xSemaphoreTake(s_pub_lock, portMAX_DELAY);
    *out = s_pub;
    xSemaphoreGive(s_pub_lock);
    out->backlog = !out->sd_count_ready || out->sd_count > 0;
    out->dropped_handoff = s_dropped_handoff;
}
