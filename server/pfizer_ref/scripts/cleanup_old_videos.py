#!/usr/bin/env python3
"""
Video Cleanup Service Script - Safety-First Version

This script implements a tiered cleanup strategy to protect server storage:
1. Purge Used Raw: Keep only the 30 newest files per dome.
2. Purge Concatenated: If disk > 90%, delete oldest until 10 remain system-wide.
3. Emergency Halt: If disk still > 90%, pause dome upload process.
"""

import logging
import os
import threading
import time
from logging.handlers import RotatingFileHandler

from src.utils import (
    ensure_videos_dirs,
    get_disk_usage,
    get_uid_mappings,
    get_videos_dir,
    run_remote_command,
    smart_print,
)

BASE_DIR = get_videos_dir()
CONCAT_DIR = os.path.join(BASE_DIR, "concatenated")
USED_RAW_DIR = os.path.join(BASE_DIR, "used_raw_videos")
QUARANTINE_DIR = os.path.join(BASE_DIR, "quarantine")

CONCAT_EMERGENCY_FLOOR = 10  # Keep only 10 videos if disk hits 90%
USED_RAW_LIMIT = 30  # Keep at most 30 newest used_raw_videos per dome
QUARANTINE_RETENTION_DAYS = 30  # Purge quarantine files older than this
DISK_THRESHOLD_HIGH = 90  # Trigger cleanup
DISK_THRESHOLD_TARGET = 80  # Cleanup until below this (80%)
INTERVAL_TIME = 60 * 3  # 3 minutes
PHASE3_MONITOR_INTERVAL = 10  # Seconds between disk checks during Phase 3

DOME_USER = "oldendome"  # Standardized user
DOME_SSH_PORT = 22
UPLOAD_PAUSE_FLAG = "/dev/shm/upload_paused"
PHASE3_ALERT_FILE = "/var/log/pfi-server/phase3_alert.txt"
UPLOADS_PAUSED_MARKER = "/var/log/pfi-server/uploads_paused"

# Phase 3 monitor thread state
_phase3_monitor_thread = None
_phase3_stop_event = threading.Event()

# Setup logging
logger = logging.getLogger("video_cleanup")
logger.setLevel(logging.INFO)
log_dir = "/var/log/pfi-server"

file_handler = RotatingFileHandler(
    f"{log_dir}/video_cleanup_service.txt", maxBytes=10 * 1024 * 1024, backupCount=10
)
file_handler.setFormatter(
    logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
)
logger.addHandler(file_handler)
logger.addHandler(logging.StreamHandler())


def get_all_files_sorted(directory):
    if not os.path.exists(directory):
        return []
    files = []
    for root, _, filenames in os.walk(directory):
        for f in filenames:
            path = os.path.join(root, f)
            if os.path.isfile(path):
                files.append((path, os.path.getmtime(path)))
    return sorted(files, key=lambda x: x[1])  # Oldest first


def pause_uploads_on_all_domes():
    smart_print(
        "CRITICAL: DISK REMAINING FULL. PAUSING UPLOADS ON ALL DOMES.",
        sp_logger=logger,
        level="error",
    )
    for uid, hostname in get_uid_mappings(BASE_DIR).items():
        dome_addr = f"{hostname}.local"
        smart_print(
            f"Pausing upload on {uid} ({dome_addr})...",
            sp_logger=logger,
            level="warning",
        )
        run_remote_command(
            f"touch {UPLOAD_PAUSE_FLAG}",
            hostname=dome_addr,
            username=DOME_USER,
            port=DOME_SSH_PORT,
            logger=logger,
        )
    with open(UPLOADS_PAUSED_MARKER, "w"):
        pass


def resume_uploads_on_all_domes():
    smart_print(
        "Disk usage recovered. Resuming uploads on all domes.", sp_logger=logger
    )
    for uid, hostname in get_uid_mappings(BASE_DIR).items():
        dome_addr = f"{hostname}.local"
        smart_print(f"Resuming upload on {uid} ({dome_addr})...", sp_logger=logger)
        run_remote_command(
            f"rm -f {UPLOAD_PAUSE_FLAG}",
            hostname=dome_addr,
            username=DOME_USER,
            port=DOME_SSH_PORT,
            logger=logger,
        )
    try:
        os.remove(UPLOADS_PAUSED_MARKER)
    except FileNotFoundError:
        pass


def _phase3_disk_monitor():
    smart_print("Phase 3 disk monitor started.", sp_logger=logger)
    while not _phase3_stop_event.wait(timeout=PHASE3_MONITOR_INTERVAL):
        _, _, usage = get_disk_usage(BASE_DIR)
        if usage < DISK_THRESHOLD_HIGH:
            smart_print(
                f"Phase 3 monitor: disk recovered ({usage:.1f}%). Resuming uploads.",
                sp_logger=logger,
            )
            resume_uploads_on_all_domes()
            break
    smart_print("Phase 3 disk monitor stopped.", sp_logger=logger)


def _start_phase3_monitor():
    global _phase3_monitor_thread, _phase3_stop_event
    if _phase3_monitor_thread and _phase3_monitor_thread.is_alive():
        return
    _phase3_stop_event.clear()
    _phase3_monitor_thread = threading.Thread(
        target=_phase3_disk_monitor, daemon=True, name="phase3-disk-monitor"
    )
    _phase3_monitor_thread.start()


def _stop_phase3_monitor():
    _phase3_stop_event.set()


def cleanup():
    # Phase 1: Constant Purge (Always active independently of disk usage)
    # This keeps directories healthy on every cycle.
    for uid in get_uid_mappings(BASE_DIR).keys():
        # 1a. Cleanup Used Raw Videos (Original logic: keep 30)
        dome_used_dir = os.path.join(USED_RAW_DIR, uid)
        used_files = get_all_files_sorted(dome_used_dir)

        if len(used_files) > USED_RAW_LIMIT:
            to_delete = used_files[:-USED_RAW_LIMIT]
            for path, _ in to_delete:
                os.remove(path)
            smart_print(
                f"Phase 1: Deleted {len(to_delete)} old used_raw files for {uid}.",
                sp_logger=logger,
            )

        # 1b. Purge quarantine files older than QUARANTINE_RETENTION_DAYS
        dome_quarantine = os.path.join(QUARANTINE_DIR, uid)
        if os.path.isdir(dome_quarantine):
            quarantine_cutoff = time.time() - (QUARANTINE_RETENTION_DAYS * 86400)
            purged = 0
            for fname in os.listdir(dome_quarantine):
                fpath = os.path.join(dome_quarantine, fname)
                try:
                    if os.path.getmtime(fpath) < quarantine_cutoff:
                        os.remove(fpath)
                        purged += 1
                except OSError:
                    pass
            if purged > 0:
                smart_print(
                    f"Phase 1: Purged {purged} quarantine files older than {QUARANTINE_RETENTION_DAYS}d for {uid}.",
                    sp_logger=logger,
                )

    # Show usage after Phase 1
    _, _, usage_after_phase1 = get_disk_usage(BASE_DIR)
    smart_print(
        f"Phase 1 complete. Current disk usage: {usage_after_phase1:.1f}%",
        sp_logger=logger,
    )

    # Disk Threshold Check (Emergency Phases)
    if usage_after_phase1 < DISK_THRESHOLD_HIGH:
        _stop_phase3_monitor()
        if os.path.exists(UPLOADS_PAUSED_MARKER):
            resume_uploads_on_all_domes()
        return

    smart_print(
        f"CRITICAL: Disk usage {usage_after_phase1:.1f}% exceeds threshold. Starting emergency cleanup...",
        sp_logger=logger,
    )

    # Phase 2: Smart Space-Based Cleanup
    # Aim for a middle ground between Target (80%) and High (90%) to be less aggressive.
    loop_threshold = (DISK_THRESHOLD_HIGH + DISK_THRESHOLD_TARGET) / 2

    while True:
        used_gb, total_gb, _pct = get_disk_usage(BASE_DIR)
        if _pct <= loop_threshold:
            break
        target_usage_gb = total_gb * (DISK_THRESHOLD_TARGET / 100)
        bytes_to_free = (used_gb - target_usage_gb) * 1024**3

        if bytes_to_free <= 0:
            break

        # 1. Gather all files eligible for deletion and calculate average file size
        all_eligible_files = []
        total_sample_size = 0
        sample_count = 0

        for uid in get_uid_mappings(BASE_DIR).keys():
            dome_concat_dir = os.path.join(CONCAT_DIR, uid)
            files = get_all_files_sorted(dome_concat_dir)

            if len(files) > CONCAT_EMERGENCY_FLOOR:
                eligible_for_this_dome = files[: len(files) - CONCAT_EMERGENCY_FLOOR]
                for f_path, _ in eligible_for_this_dome:
                    try:
                        f_size = os.path.getsize(f_path)
                        all_eligible_files.append({"path": f_path, "uid": uid})
                        if sample_count < 100:
                            total_sample_size += f_size
                            sample_count += 1
                    except OSError:
                        pass

        if not all_eligible_files:
            smart_print(
                f"All DOMEs have reached the emergency floor of {CONCAT_EMERGENCY_FLOOR} concatenated videos.",
                sp_logger=logger,
            )
            break

        # 2. Calculate average file size and how many need to be deleted
        avg_file_size = (
            (total_sample_size / sample_count)
            if sample_count > 0
            else (50 * 1024 * 1024)
        )
        total_files_to_delete = int((bytes_to_free / avg_file_size) + 1)

        safe_total = min(total_files_to_delete, len(all_eligible_files))
        active_domes = len(set(f["uid"] for f in all_eligible_files))

        if active_domes > 0:
            files_per_dome = int((safe_total / active_domes) + 1)
            smart_print(
                f"Phase 2 Iteration: Need to free {bytes_to_free / (1024**3):.2f} GB. Target: Delete {safe_total} videos (~{files_per_dome} per active DOME).",
                sp_logger=logger,
            )

            # 3. Spread deletions evenly across the domes with eligible files
            bytes_freed_this_iter = 0
            for uid in set(f["uid"] for f in all_eligible_files):
                dome_files = [f for f in all_eligible_files if f["uid"] == uid]
                num_to_delete = min(files_per_dome, len(dome_files))
                to_delete = dome_files[:num_to_delete]

                deleted_this_dome = 0
                for f in to_delete:
                    try:
                        size = os.path.getsize(f["path"])
                        os.remove(f["path"])
                        bytes_freed_this_iter += size
                        deleted_this_dome += 1
                    except OSError:
                        pass

                if deleted_this_dome > 0:
                    smart_print(
                        f"Phase 2: Deleted {deleted_this_dome} oldest videos for {uid}.",
                        sp_logger=logger,
                    )

            if bytes_freed_this_iter == 0:
                smart_print(
                    "Phase 2: No files could be deleted this iteration. Escalating to Phase 3.",
                    sp_logger=logger,
                    level="warning",
                )
                break

        # Briefly pause to let the OS update disk stats
        time.sleep(1)

    # Phase 2 complete. Show usage.
    _, _, usage_after_phase2 = get_disk_usage(BASE_DIR)
    smart_print(
        f"Phase 2 complete. Disk usage after cleanup: {usage_after_phase2:.1f}%",
        sp_logger=logger,
    )

    # Phase 3: Emergency pause (if still above 90% after Phase 2 floor)
    if usage_after_phase2 > DISK_THRESHOLD_HIGH:
        pause_uploads_on_all_domes()
        _start_phase3_monitor()
        smart_print(
            f"Phase 3: Emergency pause triggered. Final disk usage: {usage_after_phase2:.1f}%",
            sp_logger=logger,
        )
        try:
            with open(PHASE3_ALERT_FILE, "w") as f:
                f.write(
                    f"Disk usage critical ({usage_after_phase2:.1f}%). Video uploads paused on all domes. Recording continues."
                )
        except OSError as e:
            smart_print(
                f"Failed to write phase3 alert file: {e}",
                sp_logger=logger,
                level="warning",
            )
    else:
        _stop_phase3_monitor()
        if os.path.exists(UPLOADS_PAUSED_MARKER):
            resume_uploads_on_all_domes()


def main():
    ensure_videos_dirs(BASE_DIR)
    while True:
        try:
            cleanup()
        except Exception as e:
            smart_print(f"Cleanup error: {e}", sp_logger=logger, level="error")
        time.sleep(INTERVAL_TIME)


if __name__ == "__main__":
    main()

