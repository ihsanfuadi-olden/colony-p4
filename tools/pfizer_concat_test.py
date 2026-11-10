"""Run the unmodified Pfizer concat service logic on segments recorded by the ESP32 dome.

Copies server/pfizer_ref to a work dir, rewrites only the Linux-only paths
(/var/log/pfi-server and /tmp) so it runs on Windows, points VIDEOS_DIR at a copy of the
pulled segments, then drives process_uid() the way main_loop() does until no more work.
Reports concatenated outputs, durations, and anything quarantined or deleted.

Usage: python tools/pfizer_concat_test.py --segments server_data_presoak_001709/raw/p4d07f25 --work <dir>
"""
import argparse
import glob
import importlib.util
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REF = os.path.join(HERE, "..", "server", "pfizer_ref")
FFBIN = r"C:\Users\pratz\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0.2-full_build\bin"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--segments", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--backlog", default="false")
    ap.add_argument("--rounds", type=int, default=200)
    args = ap.parse_args()

    work = os.path.abspath(args.work)
    if os.path.exists(work):
        shutil.rmtree(work)
    code = os.path.join(work, "pfizer-server")
    shutil.copytree(REF, code)
    logs = os.path.join(work, "logs").replace("\\", "/")
    tmp = os.path.join(work, "tmp").replace("\\", "/")
    videos = os.path.join(work, "dome_videos").replace("\\", "/")
    os.makedirs(logs)
    os.makedirs(tmp)

    svc = os.path.join(code, "services", "video_concat_service.py")
    src = open(svc, encoding="utf-8").read()
    src = src.replace("/var/log/pfi-server", logs).replace('"/tmp/', f'"{tmp}/').replace("f\"/tmp/", f"f\"{tmp}/")
    open(svc, "w", encoding="utf-8").write(src)
    with open(os.path.join(code, "server.conf"), "w") as f:
        f.write(f'VIDEOS_DIR="{videos}"\n')

    uid = os.path.basename(os.path.normpath(args.segments))
    # setup_dome.sh adds each dome to this map on a real server
    with open(os.path.join(code, "src", "constants.py"), "w") as f:
        f.write(f"UID_TO_HOSTNAME_MAPPINGS = {{\n    \"{uid}\": \"{uid}\",\n}}\n")
    raw = os.path.join(videos, "raw", uid)
    os.makedirs(raw)
    files = sorted(glob.glob(os.path.join(args.segments, "*.mp4")))
    for f in files:
        shutil.copy2(f, raw)
    with open(os.path.join(raw, "backlog_status.txt"), "w") as f:
        f.write(args.backlog + "\n")
    print(f"copied {len(files)} segments for {uid}")

    os.environ["PATH"] = FFBIN + os.pathsep + os.environ["PATH"]
    sys.path.insert(0, code)
    os.chdir(code)
    spec = importlib.util.spec_from_file_location("vcs", svc)
    vcs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vcs)

    tracking = vcs.load_tracking_file()
    for _ in range(args.rounds):
        progressed = False
        for u in vcs.get_uid_mappings(vcs._VIDEOS_DIR):
            d = tracking[u]
            upd = vcs.process_uid(u, d.get("video", ""), d.get("fail_count", 0))
            if upd:
                tracking[u] = upd
                vcs.save_tracking_file(tracking)
                progressed = progressed or upd.get("video") != d.get("video")
        if not progressed:
            break

    ffprobe = os.path.join(FFBIN, "ffprobe.exe")
    outs = sorted(glob.glob(os.path.join(videos, "concatenated", uid, "*.mp4")))
    print(f"concatenated outputs: {len(outs)}")
    for o in outs:
        r = subprocess.run([ffprobe, "-v", "error", "-count_packets", "-select_streams", "v:0",
                            "-show_entries", "stream=nb_read_packets:format=duration", "-of", "csv=p=0", o],
                           capture_output=True, text=True)
        print(f"  {os.path.basename(o)}: {r.stdout.strip().replace(chr(10), ' ')} {r.stderr.strip()[:80]}")
    left = sorted(os.path.basename(p) for p in glob.glob(os.path.join(raw, "*.mp4")))
    used = glob.glob(os.path.join(videos, "used_raw_videos", uid, "*.mp4"))
    quarantined = glob.glob(os.path.join(videos, "quarantine", uid, "*.mp4"))
    print(f"raw consumed: {len(used)}, left in raw: {len(left)}, quarantined: {len(quarantined)}")
    if left:
        print(f"  left: {left[0]} .. {left[-1]}")
    log = os.path.join(logs, "log_concat.txt")
    if os.path.exists(log):
        lines = open(log, encoding="utf-8", errors="replace").read().splitlines()
        bad = [l for l in lines if "ERROR" in l or "WARN" in l or "Deleting" in l or "quarantine" in l.lower()]
        print(f"concat log: {len(lines)} lines, {len(bad)} warnings/errors")
        for l in bad[:15]:
            print("  " + l[:200])


if __name__ == "__main__":
    main()
