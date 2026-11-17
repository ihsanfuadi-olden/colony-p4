# p4-dome firmware

ESP32-P4 replacement for the Raspberry Pi dome recorder (Pfizer "local server" version).
Target board for development: Waveshare ESP32-P4-ETH (ESP32-P4NRW32, chip rev v1.3, IP101 Ethernet,
OV5647 on the 22-pin MIPI-CSI connector, 4-bit microSD).

## What it does

```
OV5647 RAW10 1280x960 (2x2 binned, 10 fps, fixed exposure/gain)
  -> P4 ISP (demosaic, BGGR)                     -> YUV420 1280x960, limited range
  -> PPA bilinear 2x downscale                   -> YUV420 640x480
  -> hardware H.264 (Constrained Baseline, GOP 10, QP 25-28)
  -> 10 s MP4 segments, moov first, cut on IDR   -> <uid>_video_YYYYmmdd-HHMMSS.mp4
     (each ends with a SHA-256 of its content in a 'free' box, which players ignore)
  -> RAM queue (PSRAM, 6 segments) -> SD spillover /sdcard/p4dome/backlog/YYYYmmdd/HH/
  -> server pulls over HTTP, verifies SHA-256, then deletes from the dome
```

Recording settings match the Pi's `record.sh` (640x480, 10 fps, I-frame every 10 frames,
QP 25-28, 10 s segments, Pi file naming). Exposure defaults to the Pi's fixed 30 ms at base gain.

## Layout

| File | Role |
|---|---|
| `main/main.c` | Boot order and wiring |
| `main/net_eth.c` | Ethernet (EMAC + IP101), DHCP with link-local fallback, mDNS |
| `main/camera.c` | OV5647 + esp_video V4L2 capture, exposure/gain, SCCB register access |
| `main/ov5647_mode.c` | Dome sensor mode: 1280x960 binned, 10 fps, AEC/AGC off, BLC fix, BGGR |
| `main/recorder.c` | Frame loop: scale, encode, segment, snapshots, stall watchdog |
| `main/mp4_mux.c` | Minimal faststart MP4 writer for H.264 |
| `main/segq.c` | Segment queue: RAM, SD spillover, disk-full guard, pre-sync naming, list/read/delete |
| `main/timekeep.c` | Clock validity, SNTP, timezone, monotonic-to-wall-clock mapping |
| `main/storage.c` | SD card mount (never formats) |
| `main/http_api.c` | Device HTTP API (see below) |
| `main/ota.c` | Network firmware update with rollback |
| `main/logbuf.c` | Recent log text kept in PSRAM for `/api/logs` |
| `main/config.c` | NVS settings: uid, exposure, gain, Bayer order |
| `tools/` | Build wrapper, serial log capture, puller, soak test and checkers |

## Build and flash

ESP-IDF **v5.5.5** (not 5.5.6: its MIPI-CSI driver rejects the RAW-to-YUV path that esp_video 2.5
uses on P4 silicon older than v3.0). Installed at `%USERPROFILE%\esp\v5.5.5\esp-idf`.

```powershell
powershell -ExecutionPolicy Bypass -File tools\idf.ps1 build
powershell -ExecutionPolicy Bypass -File tools\idf.ps1 -p COM4 -b 921600 flash
python tools\serial_log.py --reset --seconds 20      # boot log without an interactive monitor
```

The build targets P4 rev < 3.0 (`CONFIG_ESP32P4_SELECTS_REV_LESS_V3`). v3 silicon needs a separate
build; the two are not binary compatible.

Firmware update over the network once a board runs 0.2.0 or later:

```powershell
curl.exe -X POST --data-binary "@build\p4_dome.bin" http://<dome>/api/ota
```

The new image reboots in "pending verify" and keeps itself only once it has worked end to end
(see below). If it crashes, hangs or never gets there, the bootloader returns to the previous image.

## HTTP API (port 80)

Authentication is optional: once a token is set with `POST /api/setup {"token": "..."}`
(16 to 64 characters), every endpoint except `/api/status` and `/api/info` requires the header
`X-Dome-Token: <token>`. The server tools read it from the `DOME_TOKEN` environment variable;
for the puller service put `DOME_TOKEN=<token>` in `/etc/default/p4-puller`. The GUI and
`setup_p4_dome.py` read it from that file when `DOME_TOKEN` is not set, so it must be readable by
the server user (for example owner root, group the server user, mode 0640). `setup_p4_dome.py`
(and the GUI's Add devices) then sets the same token on every dome it onboards; it accepts only
16 to 64 printable ASCII characters without spaces, quotes or backslashes (from 0.3.13 the dome
enforces the same rule). The GUI and the puller read the token only at start: restart both after
changing it.

From 0.3.13 `/api/camera`, `/api/record`, `/api/isp` and `DELETE /api/segment` check their numbers
strictly: a bad or truncated value gets 400 and nothing is applied. The diagnostic endpoints
(`/api/reg`, snapshot quality, list limits) still parse loosely.

| Method, path | Purpose |
|---|---|
| `GET /api/status` | Health, time, camera, recorder counters, queue, SD; `uid` is the one in file names, `uid_pending` a change waiting for a restart |
| `GET /snapshot.jpg?q=80&full=1` | Live JPEG: recorded 640x480 frame, or `full=1` for 1280x960 |
| `GET :8081/stream.mjpg[?token=]` | MJPEG, 10 fps 640x480 greyscale, max 2 clients, own server so port 80 is never blocked. Token via `X-Dome-Token` or `?token=`. Encodes only while a client is connected |
| `GET /api/camera?exposure_us=&gain=&bayer=` | Read or set (persisted) camera settings |
| `GET /api/record?enable=0\|1` | Stop or start recording (not persisted, like the Pi service) |
| `GET /api/time?epoch_ms=&tz=&ntp=` | Read or set clock, POSIX timezone, NTP server |
| `POST /api/setup` | `{"timezone","ntp_server","uid","token"}` onboarding (Pi: `:8080 /setup`); timezone is a POSIX rule |
| `GET /api/config?uid=` | Device id used in file names (applies after reboot) |
| `GET /api/segments?where=ram\|sd\|unsync&limit=N&after=` | Oldest-first list of segments waiting for the server; `after` pages on |
| `GET /api/segment?name=` | Download a segment (`X-SHA256` header); 503 if the SD read failed or the file is damaged |
| `DELETE /api/segment?name=&size=` | Server confirms it stored the segment; `size` is required (400 without it), a mismatch is refused (409) |
| `GET /api/logs?since=N` | Recent log text, `X-Log-Next` header for the next call |
| `GET /api/loglevel?tag=*&level=debug` | Change log verbosity at runtime |
| `GET /api/sensor`, `GET /api/reg?addr=0x3500[&val=]` | Sensor register diagnostics |
| `POST /api/ota` | Firmware update (409 while the dome restarts into one just written, or refused while an update is still pending) |
| `POST /api/ota/confirm` | Keep a pending image now (normally automatic) |
| `GET /api/reboot` | Restart |

## Firmware updates (A/B with rollback)

The flash holds two app slots (`ota_0`, `ota_1`, 4 MB each) plus `otadata`, which records
which slot boots. `POST /api/ota` writes the image into the slot that is not running and only
switches `otadata` after the whole image has been received and verified. An interrupted or
corrupt transfer leaves the running slot untouched.

The new image boots once in "pending verify". It marks itself valid only when all of these hold:
- the clock is valid
- recording: 3 segments (30 s) finished without an error, and the server pulled and deleted at
  least one segment recorded by this image; or, if the operator had stopped recording, the
  camera delivers frames (300 frames, 30 s)
- an authenticated server request within the last minute (`/api/status` is open and does not count)

Until then:
- a crash, watchdog reset or reboot sends the bootloader back to the previous slot
- 300 s in a row of failing local checks triggers the rollback explicitly (RAM queue flushed to
  SD first); an image whose local checks pass but whose server has not pulled yet (server
  frozen, paused or restarting) keeps recording and waits for it, with no restart. It refuses
  another update until it is confirmed, and a restart for any other reason rolls it back.
- the server can keep the image early with `POST /api/ota/confirm`

The confirmation check starts first thing at boot, so an image that hangs during start-up is
rolled back as well. Recordings are not lost across an update or a rollback: the RAM queue is
written to SD before every planned restart, and both images use the same SD layout.

Not covered by A/B: the bootloader and partition table themselves (never updated over the
network), and NVS settings, which both images share.

## SD card layout

FAT32 (exFAT is not enabled in ESP-IDF 5.5). The bench card writes about 0.9 MB/s, enough for
recording (well under a second per segment) but slow for draining a large backlog; production
cards should be checked with 32 KB clusters before sizing for a month at the real bitrate.

Everything lives under `/sdcard/p4dome/` (nothing else on the card is touched):

| Path | Content |
|---|---|
| `backlog/YYYYmmdd/HH/` | Named segments waiting for the server |
| `unsync/<boot>/<hour>/<boot>_<us>.mp4` | Recorded before the clock was valid. Named and moved to `backlog/` once that boot has valid time, also after a reboot (time anchors in NVS). Files of a boot that never had valid time are pulled to the server's `unsync/<uid>/` for review |
| `corrupt/<boot>/` | Unreadable or damaged files, and leftovers of a rename cut by a reset. Never deleted by the firmware. Run `chkdsk /f` (or `fsck.vfat`) on the card before deleting them on a PC: a leftover can share clusters with a live file |

## Server side

| Path | Role |
|---|---|
| `server/dome_client.py` | HTTP replacements for the SSH calls in the Pfizer GUI and cleanup service |
| `server/p4_puller.py`, `p4-puller.service` | Service that pulls from all domes in `src/constants.py` (mDNS `<uid>.local`); install as the server user (see the unit file) |
| `server/setup_p4_dome.py` | ESP32 onboarding (counterpart of `setup_dome.sh`) |
| `server/p4_mqtt_bridge.py`, `p4-mqtt-bridge.service` | One MQTT connection per rack: publishes every dome on the Gen2 topics (`rpi/<uid>/telemetry`, commands, `response/*`, `update/state`) |
| `server/pfizer_ref/` | Pfizer server code extracted from the code dump, unchanged |
| `server/pfizer_p4/`, `server/pfizer_p4.diff` | Same code patched for a mixed Pi / ESP32 fleet (`tools/make_pfizer_p4.py`) |

## Test tools

| Tool | Use |
|---|---|
| `tools/puller.py` | Server-side puller: clock sync, pull, verify, write `raw/<uid>/`, delete on dome |
| `tools/test_puller.py` | Offline puller tests against a fake dome (collisions, 503, wrong uid, token, paging, path checks) |
| `tools/reset_test.py` | Hard resets (EN line) in the middle of SD writes, then pull and validate everything |
| `tools/test_mqtt_bridge.py` | Bridge tests with a local broker and a fake dome; `--live <host>` adds read-only checks |
| `tools/timing_check.py` | Name spacing, frames per file, files per day, dome clock drift from a pulled directory |
| `tools/ota_test.py` | Upload an image and follow it to confirm or rollback (run the puller alongside) |
| `tools/soak_run.py` | Long run with a scripted server outage and soft reboot, health every minute |
| `tools/soak_check.py` | ffprobe every segment, timestamp gaps, coverage, GB/day |
| `tools/snapstats.py` | Snapshot brightness statistics |
| `tools/colorbars.py` | Sensor colour-bar test pattern check (Bayer order) |
| `tools/yuv_levels.py` | Raw Y levels of a recorded frame (range check) |
| `tools/regdump.py` | Read groups of sensor registers |
| `tools/camera_config.py` | Web page with a slider and a reset button per camera setting (exposure, gain, ISP look) and a reset all |
| `tools/pfizer_concat_test.py` | Runs the unmodified Pfizer concat service on pulled segments |
| `tools/make_pfizer_p4.py` | Regenerates `server/pfizer_p4` and the diff from `pfizer_ref` (`--check`: fails if stale) |
