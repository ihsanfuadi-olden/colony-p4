#!/usr/bin/env python3
"""
Main service for concatenating videos in the background

Original Author: Michal Kaca
Copyright @2026 Olden Labs
"""

import datetime
import getpass
import json
import logging
import os
import subprocess
import time
from collections import defaultdict
from logging.handlers import RotatingFileHandler

import yaml

from src.utils import ensure_videos_dirs, get_videos_dir, get_uid_mappings, smart_print

_VIDEOS_DIR = get_videos_dir()
VIDEO_DIR = os.path.join(_VIDEOS_DIR, "raw")
CONCAT_DIR = os.path.join(_VIDEOS_DIR, "concatenated")
USED_RAW_VIDEOS_DIR = os.path.join(_VIDEOS_DIR, "used_raw_videos")
QUARANTINE_DIR = os.path.join(_VIDEOS_DIR, "quarantine")
TRACK_FILE = "/var/log/pfi-server/latest_processed.yaml"
CHECK_INTERVAL = 20  # seconds
MAX_CONCAT_RETRIES = 5

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("video_concat_service")


file_handler = RotatingFileHandler(
    "/var/log/pfi-server/log_concat.txt", maxBytes=10 * 1024 * 1024, backupCount=10
)
file_handler.setLevel(logging.INFO)
file_handler.setFormatter(
    logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
)
logger.addHandler(file_handler)

ensure_videos_dirs(_VIDEOS_DIR)


def load_tracking_file():
    try:
        with open(TRACK_FILE, "r") as f:
            data = yaml.safe_load(f)
    except Exception as e:
        logger.error(f"Corrupt tracking file, resetting progress: {e}")
        data = None

    res = defaultdict(lambda: {"video": "", "fail_count": 0})
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, str):
                # Migration for old format
                res[k] = {"video": v, "fail_count": 0}
            else:
                res[k] = v
    return res


def save_tracking_file(data):
    tmp = TRACK_FILE + ".tmp"
    with open(tmp, "w") as f:
        yaml.dump(dict(data), f)
    os.replace(tmp, TRACK_FILE)


def get_sorted_raw_videos(uid):
    uid_path = os.path.join(VIDEO_DIR, uid)
    if not os.path.exists(uid_path):
        return []
    files = [f for f in os.listdir(uid_path) if f.endswith(".mp4")]
    return sorted(
        files, key=lambda f: parse_timestamp_from_filename(f) or datetime.datetime.min
    )


def concatenate_videos(uid, video_files, output_file):
    concat_list_file = f"/tmp/concat_list_{uid}.txt"
    try:
        with open(concat_list_file, "w") as f:
            for vf in video_files:
                full_path = os.path.join(VIDEO_DIR, uid, vf)
                f.write(f"file '{full_path}'\n")

        os.makedirs(os.path.join(CONCAT_DIR, uid), exist_ok=True)
        output_path = os.path.join(CONCAT_DIR, uid, output_file)
        start_time = time.time()

        result = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "quiet",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                concat_list_file,
                "-c",
                "copy",
                output_path,
            ],
            capture_output=True,
            text=True,
        )

        if result.returncode != 0:
            logger.error(
                f"FFmpeg failed with return code {result.returncode} for {uid}. Range: {video_files[0]} -> {video_files[-1]}. Error: {result.stderr}"
            )
            return False

        # Verify output file exists and is not empty
        if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
            logger.error(
                f"Concatenated file {output_path} is missing or empty for {uid}. Range: {video_files[0]} -> {video_files[-1]}"
            )
            return False

        # move all processed videos to used_raw_videos folder
        os.makedirs(os.path.join(USED_RAW_VIDEOS_DIR, uid), exist_ok=True)
        for vf in video_files:
            os.rename(
                os.path.join(VIDEO_DIR, uid, vf),
                os.path.join(USED_RAW_VIDEOS_DIR, uid, vf),
            )

        smart_print(
            f"Concatenated {len(video_files)} videos in {time.time() - start_time:.2f}s for {uid}. Range: {video_files[0]} -> {video_files[-1]}",
            sp_logger=logger,
            level="info",
        )
        return True
    except Exception as e:
        logger.error(f"Unexpected error during concatenation for {uid}: {e}")
        return False
    finally:
        if os.path.exists(concat_list_file):
            os.remove(concat_list_file)


def move_to_quarantine(uid, video_files):
    os.makedirs(os.path.join(QUARANTINE_DIR, uid), exist_ok=True)
    for vf in video_files:
        src = os.path.join(VIDEO_DIR, uid, vf)
        dst = os.path.join(QUARANTINE_DIR, uid, vf)
        if os.path.exists(src):
            os.rename(src, dst)
            logger.info(f"Moved poison file to quarantine: {vf} for {uid}")


def delete_bad_file(uid, vf):
    file_path = os.path.join(VIDEO_DIR, uid, vf)
    try:
        os.remove(file_path)
    except FileNotFoundError:
        pass


def parse_timestamp_from_filename(filename):
    try:
        # Example filename: video_20260408-165200.mp4
        time_str = filename.replace(".mp4", "").split("_")[-1]
        return datetime.datetime.strptime(time_str, "%Y%m%d-%H%M%S")
    except Exception as e:
        logger.error(f"Failed to parse timestamp from {filename}: {e}")
        return None


def get_backlog_status(uid):
    status_file = os.path.join(VIDEO_DIR, uid, "backlog_status.txt")
    if not os.path.exists(status_file):
        return True  # Safe default: assume it MIGHT be uploading
    try:
        with open(status_file, "r") as f:
            status = f.read().strip().lower()
            return status == "true"
    except Exception as e:
        logger.error(f"Failed to read backlog status for {uid}: {e}")
        return True


def validate_video_file(filepath):
    if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
        return False, "file missing or zero-size"
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_streams",
                "-show_format",
                filepath,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return False, "ffprobe rejected file (corrupt header / not a video)"
        info = json.loads(result.stdout)
        streams = info.get("streams", [])
        if not any(s.get("codec_type") == "video" for s in streams):
            return False, "no video stream found"
        duration = float(info.get("format", {}).get("duration", 0))
        if not (9.5 <= duration <= 10.5):
            return False, f"unexpected duration {duration:.1f}s (expected 9.5-10.5s)"
        return True, ""
    except Exception as e:
        return False, f"validation error: {e}"


def process_uid(uid, last_video, fail_count):
    videos = get_sorted_raw_videos(uid)
    if last_video in videos:
        start_index = videos.index(last_video) + 1
    else:
        start_index = 0

    remaining = videos[start_index:]
    if not remaining:
        return None

    chunk = []
    last_dt = None
    should_concatenate = False

    for vf in remaining:
        dt = parse_timestamp_from_filename(vf)
        if not dt:
            smart_print(
                f"Failed to parse timestamp from {vf} for {uid}. Deleting bad file...",
                level="warn",
            )
            delete_bad_file(uid, vf)
            continue

        if last_dt is None:
            chunk.append(vf)
            last_dt = dt
            continue

        gap = (dt - last_dt).total_seconds()

        if 9.0 <= gap <= 11.0:
            chunk.append(vf)
            last_dt = dt
            if len(chunk) >= 30:
                should_concatenate = True
                break
        elif gap < 9.0:
            # Short segment (< 9s) indicates a manual Stop/Start (Hard Cut)
            should_concatenate = True
            smart_print(
                f"Gap of {gap}s detected after {chunk[-1]}. This is a Hard Cut (< 9s). Concatenating {len(chunk)} videos immediately for {uid}",
                sp_logger=logger,
                level="info",
            )
            break
        else:
            # We found a gap > 11 seconds.
            files_after_gap = len(remaining) - remaining.index(vf)
            is_backlog_active = get_backlog_status(uid)

            recent_file_path = os.path.join(VIDEO_DIR, uid, "recent_file.txt")
            is_active_stream = False
            if os.path.exists(recent_file_path):
                # ctime gives the exact time the file was received by the server, ignoring Dome clock drift
                if (time.time() - os.path.getctime(recent_file_path)) < 20:
                    is_active_stream = True

            if not is_backlog_active:
                if is_active_stream:
                    should_concatenate = True
                    smart_print(
                        f"Gap of {gap}s detected after {chunk[-1]}. Dome backlog empty and active live stream confirmed. Bypassing 3 days wait to concatenate {len(chunk)} videos for {uid}",
                        sp_logger=logger,
                        level="info",
                    )
                    break
                elif files_after_gap > 42:
                    # Check if the 2 files after the gap are consecutive
                    dt_next = parse_timestamp_from_filename(
                        remaining[remaining.index(vf) + 1]
                    )
                    if dt_next and 9 <= (dt_next - dt).total_seconds() <= 11:
                        should_concatenate = True
                        smart_print(
                            f"Gap of {gap}s detected after {chunk[-1]}. Dome reports empty backlog and > 42 fresh files received. Bypassing 3 days wait to concatenate {len(chunk)} videos for {uid}",
                            sp_logger=logger,
                            level="info",
                        )
                        break

            # If backlog is still active, the gap could be because the next file is still stuck in backlog.
            # However, if the last file is older than 3 days, we give up timeout and concatenate.
            age_of_last_file = (datetime.datetime.now() - last_dt).total_seconds()
            if age_of_last_file > 60 * 60 * 24 * 3:
                should_concatenate = True
                smart_print(
                    f"Gap of {gap}s detected after {chunk[-1]}, but last file is {int(age_of_last_file / (60 * 60 * 24))}d {int((age_of_last_file % (60 * 60 * 24)) / (60 * 60))}h {int((age_of_last_file % (60 * 60 * 24) % (60 * 60)) / 60)}min {int(age_of_last_file % (60 * 60 * 24) % (60 * 60) % 60)}s old. Giving up timeout and concatenating {len(chunk)} videos for {uid}",
                    sp_logger=logger,
                    level="warning",
                )
                break
            else:
                smart_print(
                    f"Gap of {gap}s detected after {chunk[-1]}. Last file is {int(age_of_last_file / (60 * 60 * 24))}d {int((age_of_last_file % (60 * 60 * 24)) / (60 * 60))}h {int((age_of_last_file % (60 * 60 * 24) % (60 * 60)) / 60)}min {int(age_of_last_file % (60 * 60 * 24) % (60 * 60) % 60)}s old (under 3 days timeout). Waiting for backlog for {uid}",
                    sp_logger=logger,
                    level="info",
                )
                return None  # Wait for missing file

    # FINAL CATCH: If the recording just stopped and no new files are arriving to trigger a gap
    if not should_concatenate and chunk:
        age_of_last_file = (datetime.datetime.now() - last_dt).total_seconds()
        if age_of_last_file > 60 * 60 * 24 * 3:  # 3 days
            should_concatenate = True
            smart_print(
                f"End of files reached for {uid}. No new files arrived, but last file is {int(age_of_last_file / (60 * 60 * 24))}d {int((age_of_last_file % (60 * 60 * 24)) / (60 * 60))}h {int((age_of_last_file % (60 * 60 * 24) % (60 * 60)) / 60)}min {int(age_of_last_file % (60 * 60 * 24) % (60 * 60) % 60)}s old. Giving up timeout and concatenating {len(chunk)} videos for {uid}",
                sp_logger=logger,
                level="warning",
            )

    if should_concatenate:
        validated = []
        for vf in chunk:
            ok, reason = validate_video_file(os.path.join(VIDEO_DIR, uid, vf))
            if not ok:
                smart_print(
                    f"Validation failed for {vf} in chunk for {uid}: {reason}. Deleting file.",
                    sp_logger=logger,
                    level="warning",
                )
                delete_bad_file(uid, vf)
                if validated:
                    break
                continue
            validated.append(vf)

        if not validated:
            return {"video": chunk[-1], "fail_count": 0}

        chunk = validated
        first_filename = chunk[0].replace(f"{uid}_", "", 1)
        output_file = f"{uid}_concat_{first_filename}"
        if concatenate_videos(uid, chunk, output_file):
            return {"video": chunk[-1], "fail_count": 0}
        else:
            new_fail_count = fail_count + 1
            if new_fail_count >= MAX_CONCAT_RETRIES:
                smart_print(
                    f"POISON CHUNK detected for {uid} after {new_fail_count} failures. Moving to quarantine.",
                    sp_logger=logger,
                    level="critical",
                )
                move_to_quarantine(uid, chunk)
                return {"video": chunk[-1], "fail_count": 0}  # Advance to skip
            else:
                smart_print(
                    f"Concatenation failed for {uid} (attempt {new_fail_count}/{MAX_CONCAT_RETRIES}). Files remain in raw directory.",
                    sp_logger=logger,
                    level="error",
                )
                return {"video": last_video, "fail_count": new_fail_count}

    smart_print(
        f"Not enough continuous videos ({len(chunk)}) to concatenate for {uid}, waiting for more videos.",
        sp_logger=logger,
        level="info",
    )
    return None


def main_loop():
    while True:
        try:
            ensure_videos_dirs(_VIDEOS_DIR)
            tracking_data = load_tracking_file()
            any_work_done = False

            for uid in get_uid_mappings(_VIDEOS_DIR):
                data = tracking_data[uid]
                last_processed = data.get("video", "")
                fail_count = data.get("fail_count", 0)

                updated_data = process_uid(uid, last_processed, fail_count)
                if updated_data:
                    # Update tracking data
                    tracking_data[uid] = updated_data
                    save_tracking_file(tracking_data)

                    # If we successfully advanced (concatenated or skipped poison), mark as work done
                    if updated_data.get("video") != last_processed:
                        any_work_done = True

            if any_work_done:
                # Short sleep if we did work, to catch up with backlogs faster
                time.sleep(1)
            else:
                time.sleep(CHECK_INTERVAL)
        except Exception as e:
            logger.error(f"main_loop error, retrying after {CHECK_INTERVAL}s: {e}")
            time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main_loop()

