#!/usr/bin/env python3
"""Run the Pfizer GUI patched for ESP32-P4 domes (server/pfizer_p4) on a Linux bench (WSL Ubuntu).

Copies server/pfizer_p4 into a run folder, so neither the generated tree nor a server install
is touched. The code is refreshed on every start; the dome list and address map are kept:
  <run>/server.conf        VIDEOS_DIR=<videos>
  <run>/src/constants.py   dome list (--dome and the GUI's Add dialog add to it)
  <run>/dome_hosts.txt     uid=address lines, passed as DOME_HOSTS (WSL has no mDNS)
  <run>/log/               GUI log and alert files (PFI_LOG_DIR)
On the standalone Ubuntu server none of this is needed: install.sh layout, mDNS, /var/log/pfi-server.
WSL setup: python3 -m venv ~/.venvs/p4-gui && ~/.venvs/p4-gui/bin/pip install -r server/pfizer_ref/requirements.txt
Without `sudo apt install vlc xdg-utils`, <run>/bin gets shims that use Windows VLC and Explorer
(the server's install.sh installs vlc; Ubuntu desktop has xdg-open).

Usage: ~/.venvs/p4-gui/bin/python tools/run_p4_gui.py [--dome p4d07f25=169.254.38.127 ...]
                                                      [--run ~/p4-gui-run] [--videos DIR]
"""
import argparse
import ast
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.normpath(os.path.join(HERE, "..", "server", "pfizer_p4"))
KEEP = ("constants.py", "server.conf", "dome_hosts.txt")
# WSL has neither by default (the GUI aborts when Videos finds no xdg-open); use the Windows programs.
WSL_SHIMS = {
    "xdg-open": ("/mnt/c/Windows/explorer.exe",
                 '#!/bin/sh\nexec /mnt/c/Windows/explorer.exe "$(wslpath -w "$1")"\n'),
    "vlc": ("/mnt/c/Program Files/VideoLAN/VLC/vlc.exe",
            '#!/bin/bash\nargs=("$@")\nn=${#args[@]}\nargs[n-1]=$(wslpath -w "${args[n-1]}")  # the video path\n'
            'exec "/mnt/c/Program Files/VideoLAN/VLC/vlc.exe" "${args[@]}"\n'),
}


def add_uids(constants, uids):
    """Same format setup_dome.sh writes: one '"uid": "uid",' line before the closing brace."""
    text = open(constants, encoding="utf-8").read()
    lines = text.splitlines()
    for uid in uids:
        if f'"{uid}":' not in text:
            close = max(i for i, l in enumerate(lines) if l.strip() == "}")
            lines.insert(close, f'    "{uid}": "{uid}",')
            text = "\n".join(lines) + "\n"
    ast.parse(text)
    with open(constants, "w", encoding="utf-8") as f:
        f.write(text)


def prepare(run, videos=None, domes=None):
    """Lay out <run> and return the environment the GUI needs. domes: {uid: address}."""
    run = os.path.abspath(os.path.expanduser(run))
    shutil.copytree(SRC, run, dirs_exist_ok=True, ignore=lambda d, names: [
        n for n in names if n == "__pycache__" or (n in KEEP and os.path.exists(os.path.join(run, os.path.relpath(d, SRC), n)))])
    # server.conf keeps its other lines (NTP_SERVER=...); VIDEOS_DIR from --videos, else the one set before
    conf = os.path.join(run, "server.conf")
    lines = [l.rstrip("\n") + "\n" for l in open(conf)] if os.path.exists(conf) else []
    old = next((l.split("=", 1)[1].strip().strip('"') for l in lines if l.startswith("VIDEOS_DIR=")), None)
    default = os.path.join(run, "dome_videos")
    videos = os.path.abspath(os.path.expanduser(videos or old or default))
    with open(conf, "w") as f:
        f.writelines([l for l in lines if not l.startswith("VIDEOS_DIR=")] + [f'VIDEOS_DIR="{videos}"\n'])
    if videos == default:   # another folder (a running puller's output) is only read, never created in
        for sub in ("raw", "concatenated", "used_raw_videos", "quarantine"):
            os.makedirs(os.path.join(videos, sub), exist_ok=True)
    os.makedirs(os.path.join(run, "log"), exist_ok=True)

    hosts_file = os.path.join(run, "dome_hosts.txt")
    hosts = {}
    if os.path.exists(hosts_file):
        hosts = dict(l.strip().split("=", 1) for l in open(hosts_file) if "=" in l)
    hosts.update(domes or {})
    with open(hosts_file, "w") as f:
        f.writelines(f"{u}={a}\n" for u, a in hosts.items())
    add_uids(os.path.join(run, "src", "constants.py"), list(domes or {}))

    env = dict(os.environ, PFI_LOG_DIR=os.path.join(run, "log"))
    if "WSL_DISTRO_NAME" in env and "WAYLAND_DISPLAY" in env:
        env.setdefault("QT_QPA_PLATFORM", "wayland")  # WSLg; Qt's xcb plugin would need 8 apt packages
    if "WSL_DISTRO_NAME" in env:
        shims = os.path.join(run, "bin")
        shutil.rmtree(shims, ignore_errors=True)    # rebuilt each start: an apt-installed program wins
        os.makedirs(shims)
        path = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if p != shims)
        for name, (target, script) in WSL_SHIMS.items():
            if not shutil.which(name, path=path) and os.path.exists(target):
                with open(os.path.join(shims, name), "w") as f:
                    f.write(script)
                os.chmod(os.path.join(shims, name), 0o755)
        env["PATH"] = shims + os.pathsep + path
    if hosts:
        env["DOME_HOSTS"] = ",".join(f"{u}={a}" for u, a in hosts.items())
    return run, videos, env


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dome", action="append", default=[], metavar="UID=ADDR",
                    help="add a dome and its address (repeatable; kept for later runs)")
    ap.add_argument("--run", default="~/p4-gui-run")
    ap.add_argument("--videos", help="VIDEOS_DIR, e.g. a puller's output folder for Preview "
                                     "(kept for later runs; default <run>/dome_videos)")
    args = ap.parse_args()
    if os.name == "nt":
        sys.exit("run this in Linux (WSL Ubuntu), like the server: wsl -d Ubuntu")
    domes = dict(d.split("=", 1) for d in args.dome)
    run, videos, env = prepare(args.run, args.videos, domes)
    print(f"run folder {run}, videos {videos}, DOME_HOSTS={env.get('DOME_HOSTS', '')}")
    sys.exit(subprocess.call([sys.executable, "gui.py"], cwd=run, env=env))


if __name__ == "__main__":
    main()
