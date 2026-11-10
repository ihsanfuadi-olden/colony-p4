# Gen2 local, Gen2 and P4: features and implementation

| Name | What it is | Source read in full for this document |
|---|---|---|
| **Gen2 local** | Pfizer local-server Pi dome: records to RAM, rsync pushes to a local server; plus that server (GUI, concat, cleanup, DHCP) | `Pi Codes/061326_pfizer-dome-develop.txt` (all 1468 lines); `061326_pfizer-server-develop.txt` (readme, setup scripts, GUI structure, scripts, concat and cleanup) |
| **Gen2** | Olden edge client 3.0.x for cage devices: uploads to AWS S3, managed over MQTT | `Pi Codes/edge3_02_to_092726_05_source_snapshot.txt` = tag v3.0.2 (commit 472c72f); recorder, uploader, clock state, time sources, health agent, MQTT handlers, updater, calibration; later tags from `_01` and `_07` |
| **P4** | ESP32-P4 dome firmware 0.3.13 and its server side (puller, GUI, rack MQTT bridge) | `p4-dome/main/*`, `p4-dome/server/*`, `p4-dome/tools/puller.py` |

Newest Gen2 by date is tag v3.0.1-rc16 (built on v3.0.3, adds chrony and a Bullseye packaging fix); v3.0.3 differs from v3.0.2 in five files (logs back on RAM, the empty-segment drop commented out). Everything below is v3.0.2 unless stated.

Confidence: every Gen2 local and Gen2 row was checked in the code (file or function named). "Not found" means not in these dumps.

## 0. Architecture

### Gen2 local and Gen2: Linux processes on a Raspberry Pi

Both Pis run Raspberry Pi OS. Each job is a separate Linux process (shell script, Python or ffmpeg) that systemd starts, watches and restarts on its own. ffmpeg records: it reads the Pi's V4L2 hardware H.264 encoder (`/dev/video0`) and stream-copies into 10 s MP4 files. The processes hand files to each other through the file system (tmpfs in RAM, then ext4 on the SD card), so a crash of one process leaves the others running.

| Gen2 local dome (systemd unit) | Role |
|---|---|
| `video-record` (`record.sh`) | Sets the sensor with `v4l2-ctl`, runs ffmpeg into `/dev/shm`; `WatchdogSec=60` |
| `video-upload` (`upload.sh`) | Every 2 s: rsync over SSH to the server, spill to `/var/lib/dome/backlog` past 40 files, pre-sync `unsync` folder and rename, disk guard |
| `http-setup-server` (Python) | `:8080/setup` onboarding endpoint |
| `cpu_health_log` (Python) | Hourly health log |
| `disable-wifi-if-eth`, `disable_act_led`, cron `ping-reset-loop-no-reboot.sh` | Network, LED and WireGuard housekeeping |
| systemd-timesyncd | NTP to the server |

The Gen2 local server is a Linux PC: `gui.py` (PyQt5, SSH to each dome), `video-concat`, `video-cleanup`, `isc-dhcp-server` with `dhcp-server-watcher`/`dhcp-server-guard`, and avahi for `<uid>.local` names. Domes push into it with rsync.

Gen2 is one Debian package (`oldenlabs-edge`) of Python services:

| Gen2 (systemd unit) | Role |
|---|---|
| `oldenlabs-video-ffmpeg-recorder` (`ffmpeg_recorder.sh`) | ffmpeg into tmpfs staging, systemd heartbeat, `mlockall` preload |
| `oldenlabs-video-uploader` | boto3 upload to S3, 4 workers, oldest first across RAM and SD |
| `oldenlabs-health-agent` | 60 s cycle: disk guard, connectivity recovery escalator, time re-sync (NTP, HTTP Date, wifibox), clock state file; `boot_init` sets the clock state at boot |
| `oldenlabs-fleet-agent` | MQTT over TLS to AWS IoT: telemetry, command handlers, update state, log tail |
| `oldenlabs-updater` | `oldenlabs_update_runner.py`: apt install, service check, last-good rollback |
| `oldenlabs-camera-calibrate` | One-off exposure and contrast sweep |

### P4: one firmware image on FreeRTOS

The P4 runs no operating system in the Linux sense. It boots a single firmware image built with ESP-IDF 5.5, which includes FreeRTOS, a small real-time kernel. FreeRTOS runs tasks, which are threads sharing one address space, scheduled by fixed priority on two cores with a 1 ms tick: when a higher-priority task becomes ready it runs at once. Tasks pass data through FreeRTOS queues and mutexes, and only the backlog touches a file system. Hardware blocks on the chip do the pixel work, so the CPU mostly moves buffers between them.

| Chip resource | Use |
|---|---|
| 2 RISC-V cores at 360 MHz | Core 1 runs only the recorder; core 0 runs the queue, HTTP and network |
| 768 KB internal SRAM | Task stacks, network buffers, driver state (about 270 KB free while recording) |
| 32 MB PSRAM at 200 MHz | 3 camera frame buffers, the segment being recorded, the RAM queue (up to 6 segments), the log ring (about 18 MB free) |
| 16 MB flash | Two 4 MB app slots for A/B OTA, NVS (settings, time anchors, learnt crystal frequency), core dump |
| MIPI CSI receiver and ISP | OV5647 raw Bayer over 2 lanes, demosaic and tuning, YUV420 out |
| PPA (pixel processing accelerator) | 1280x960 to 640x480 |
| H.264 encoder | Hardware encode, GOP 10, QP 25 to 28 |
| EMAC with IP101 PHY | 100 Mbps Ethernet (RMII) |
| SDMMC | microSD, FAT32 |

| FreeRTOS task | Core, priority | What it does |
|---|---|---|
| `recorder` | 1, 10 (highest of ours) | Waits for each frame from the `esp_video` camera device, scales it on the PPA, encodes it, appends it to the segment in PSRAM, runs the frame-rate lock, cuts at 100 frames and hands the segment to a 16-deep queue without taking a lock; registered with the task watchdog |
| `segq` | 0, 4 | Names segments, keeps them in PSRAM, spills to SD when more than 6 wait, serves and deletes them for the server |
| `segq_scan` | 0, 3 | At boot scans the SD backlog, recovers `.tmp` files and names pre-sync files; then runs the disk guard |
| `httpd` | 0, 5 | HTTP API: status, segment list, file GET and DELETE, time, setup, snapshot, logs, OTA |
| `ota_confirm` | 3 | Only after an update: waits for the health checks, then marks the image valid |
| lwIP `tcpip`, EMAC receive, mDNS, `esp_timer` | IDF defaults | Network stack and the monotonic timer the clock is built on |

Data path: sensor, CSI and ISP, frame buffer, then in the `recorder` task PPA, H.264 and muxer into PSRAM, then the queue to `segq`, which keeps the segment in PSRAM or writes it to SD, and `httpd` serves it to the server's puller. The clock (`timekeep`) is a module, not a task: `httpd` corrects it when the puller calls `/api/time`, and the recorder reads it for names and the frame-rate lock.

Boot: the second-stage bootloader picks the OTA slot (and returns to the old one if a new image was never confirmed), then `app_main` starts the log ring, the OTA confirm watch, NVS, Ethernet, the clock, the camera, the SD card, the queue, the recorder, HTTP and mDNS, in that order. A camera or SD failure leaves the network up for diagnosis.

Faults: a task stuck for 30 s (task watchdog) or interrupts blocked for 800 ms (interrupt watchdog) reboots the chip, and a crash writes a core dump to flash and reboots. There is no process isolation: where a Pi restarts one service, the P4 restarts the whole chip, which also restarts recording.

The P4 server is the same Linux PC as Gen2 local, with `p4-puller` (pulls and checks segments, keeps the dome clocks in sync), the patched GUI, concat, cleanup, DHCP and `p4-mqtt-bridge`.

## 1. Capture and encoding

| Feature | Gen2 local | Gen2 | P4 |
|---|---|---|---|
| Camera path | OV5647, Pi legacy stack, V4L2 hardware H.264, ffmpeg stream copy (`record.sh`) | Same stack and method (`ffmpeg_recorder.sh`), input `-framerate` pinned | OV5647 over MIPI-CSI to the P4 ISP, own 1280x960 binned 10 fps mode, PPA 2x downscale, hardware H.264 |
| Resolution, rate | 640x480, 10 fps | From `config.yaml` (`camera.resolution`, `camera.fps`) | 640x480, 10 fps |
| GOP, QP | I-frame every 10, QP 25 to 28, SPS repeated | I-frame every 100 (default), QP 27 to 35 | I-frame every 10, QP 25 to 28 |
| Grayscale | `saturation=0`, `color_effects=0` | `color_effects=1` (V4L2 black and white) | Saturation 0 in the ISP tuning (verified flat chroma) |
| Exposure | Fixed: `exposure_time_absolute` from `~/exposure.txt` (default 300 = 30 ms); auto exposure toggled 0 then 1 (= manual) after start | Fixed: default 500 (50 ms), same 0-then-1 toggle | Fixed: sensor AEC/AGC off, exposure and gain set by firmware (default 30 ms, 1x) |
| ISO / gain | `iso_sensitivity=1`, auto off | `iso_sensitivity=4`, auto off | Gain register, default 1x |
| White balance | Preset 0 | Preset 0 | Not applicable (mono) |
| Brightness, contrast, sharpness | 48, 60, 40 from `~/*.txt` | 55, 80, 80 from `config.yaml`; settable over MQTT | Set live over HTTP from 0.3.11 (`/api/isp`, stored on the dome): denoise, sharpening, demosaic, colour matrix, tone curve and its white point (0.3.12), contrast, brightness. Not yet in Gen2 local's units or over MQTT |
| Segments | ffmpeg segment muxer, 10 s, `movflags +faststart` | Same muxer, 10 s, no faststart flag; PTS from V4L2 buffer time (immune to clock steps) | Own muxer, cut after 100 frame periods on an IDR, moov first, SHA-256 of the content stored in the file |
| File timing against real time | 100 frames per file at the sensor's own rate, names from the wall clock: about 8640 files a day plus or minus the sensor's crystal error, an occasional 9 or 11 s name step | Same (GOP 100, segment muxer on frame time) | Frame-rate lock: the sensor frame length is trimmed and dithered so frames sit on a 100 ms grid of the synced clock; every file exactly 100 frames / 10.000 s, names exactly 10 s apart, 8640 a day (6 h soak: 2160 of 2160 files) |
| File name | `<uid>_video_YYYYmmdd-HHMMSS.mp4` (local time) | `{UNSYNCED_\|APPROX_}video_YYYYMMDD-HHMMSS_<boot_id>.mp4`; S3 key drops prefix and boot id | Gen2 local scheme; pre-sync `<boot>_<us>.mp4` until named |
| Warm-up | 0.5 s ffmpeg to null | Up to 3 probes of 1 s, must yield 4 KB, else exit for restart | First segment starts on an IDR after the sensor mode is verified |
| Bad segments | Deletes files under 5 KB; at stop, deletes the last file if shorter than 10 s | Drops files under 4 KB (v3.0.2 only), no-duration (no moov) and shorter than 8 s (ffprobe) | Partial segments at stop dropped; files are complete by construction |
| Memory pressure | Not handled | `mlockall` via LD_PRELOAD for ffmpeg and the supervisor | No paging on the MCU; recording never waits for the SD card |
| Camera calibration | Not found | `camera_calibrate`: one-off sweep of exposure, brightness, contrast against a reference luma fingerprint, written to `config.yaml` | Not found |

## 2. Storage and queueing

| Feature | Gen2 local | Gen2 | P4 |
|---|---|---|---|
| Where segments land | `/dev/shm` | tmpfs staging, then RAM ready tree `YYYY/MM/DD/HH` | PSRAM queue |
| Spill to SD | More than 40 files in RAM | tmpfs over 70%, or uploader offline after 5 failures (whole RAM tree to SD) | More than 6 segments or 12 MB, or PSRAM short |
| Before the clock is set | Every 2 s, finished RAM files are moved to the SD `unsync` folder | UNSYNCED segments go straight to SD `ready/1970/...` | Kept in RAM like any other; spilled to `unsync/<boot>/<hour>/` only if more than 6 wait |
| Normal SD writes | None | None | None |
| Power cut during an outage loses | Up to 40 files (about 6.7 min) plus the segment being recorded | Up to the 70% tmpfs mark (minutes) plus the segment being recorded | Up to 6 segments (1 min) plus the segment being recorded |
| Disk guard | At 85% deletes oldest backlog until 75% | Tiered: 90% one per cycle, 95% ten, 98% loop to 95%; also stops recording above 90% until below 80% (pause flag) | At 85% deletes oldest until 75%, never the two newest hours; flags a card full of other data; recording never stops |
| File safety | ext4 journal; `mv` and rsync | ext4 journal; atomic renames | FAT32 (no journal): `.tmp` + fsync + rename; boot recovery; never deletes an entry that may share clusters; content hash |

## 3. Transfer

| Feature | Gen2 local | Gen2 | P4 |
|---|---|---|---|
| Direction and protocol | Dome pushes, rsync over SSH (ControlMaster), `--remove-source-files` | Device pushes, boto3 `upload_file` to S3, 4 workers | Server pulls over HTTP, deletes after storing |
| Credentials on the device | SSH key; server key in `authorized_keys` | AWS IoT certificates, short-lived credentials | None; optional API token |
| Check before the local copy goes | rsync's own checksum | None beyond `upload_file` returning | Server checks size and SHA-256, fsyncs, then deletes with the size |
| Order | RAM batch first, then backlog batches of 20 when RAM has under 2 | Oldest across RAM and SD, commit pointer advances only over contiguous done files | RAM first, then SD oldest first |
| Retry | Ping the server before retrying; next 2 s cycle | Backoff 5 to 60 s with jitter, halves every 2 min | Per-file failure count, set aside after 5, dome quarantines unreadable files |
| Pause | Server touches `/dev/shm/upload_paused` on every dome over SSH | Not applicable | Server-side marker, nothing on the dome |
| Server pointers | `recent_file.txt`, `backlog_status.txt` pushed by the dome | `recent_file.txt` in S3 | Written by the puller |

## 4. Time handling (including the APPROX level)

| Feature | Gen2 local | Gen2 | P4 |
|---|---|---|---|
| Time sources | NTP to the server (systemd-timesyncd; set at setup) | NTP, HTTP Date from S3, a local "wifibox" over SSH (`time_sources.py`); chrony from rc15 | The server measures the dome clock (round-trip corrected, fastest of 3 probes, every 30 s) and corrects it when over 20 ms off; from 0.3.6 by a relative adjustment, so a delayed request cannot set an old time; from 0.3.8 the dome sends short replies at once (no Nagle), so the measurement is not skewed by a delayed ACK; optional SNTP |
| Corrections | timesyncd slews small offsets, steps large ones | NTP daemon (timesyncd, later chrony) | Under 1 s slewed in at 200 ppm, larger stepped; crystal frequency learnt from the corrections and kept in NVS (like NTP's drift file). Measured: within about 11 ms of the server; 60 min without the server drifted 32 ms (about 9 ppm), then slewed back |
| Trust levels | Synced or not (`/run/systemd/timesync/synchronized`) | SYNCED, APPROX, UNSYNCED with source | Valid or not |
| APPROX | None | Wifibox reports it was synced within 30 days but is not synced now: files get `APPROX_`, upload normally, `Clock-Source: wifibox_drifted` in S3 metadata | None: no second time source exists in the rack |
| Clock at boot | fake-hwclock (last saved time) | fake-hwclock, then a monotonic guard moves the clock past the newest file name to avoid collisions | Kept across a soft reboot, lost on a power cut (no RTC) |
| Pre-sync files, same boot | Renamed after sync with ONE delta: first synced file minus 10 s minus the last pre-sync file (assumes recording ran continuously up to the sync) | Exact: anchor = (wrong clock, real clock) at the step; per file `wrong + offset`; files after the step left as they are | Exact: monotonic capture time + the boot's offset |
| Pre-sync files of an earlier boot | Renamed with the CURRENT boot's delta (wrong if power was off in between) | Exact if that boot recorded an anchor (kept on SD, last 20) | Exact if that boot had valid time (anchor in NVS, last 16) |
| A boot that never got time | Gets the current boot's delta, so a guessed time | "Orphan": uploaded to `<uuid>/unsynced_video/` with `Clock-Unsynced=true` (drain every 30 s) | Pulled to the server's `unsync/<uid>/` for review |

APPROX would need a second time source that survives power loss. A small RTC with a supercapacitor on the custom P4 board would give that (options and plan under Future work); the dev board has none.

## 5. Health, watchdogs, recovery

| Feature | Gen2 local | Gen2 | P4 |
|---|---|---|---|
| Recorder watchdog | systemd `WatchdogSec=60`: no file modified in a minute, the service restarts | systemd heartbeat from the recorder main loop; ffmpeg restarted if it dies | No frame for 30 s or no segment for 60 s: sensor reset and reboot; task watchdog; after 3 in a row reports `camera_failed` |
| Network | Forces Ethernet to 100 Mbps full duplex, blocks Wi-Fi after 10 min on Ethernet, bounces eth0 if it has no address; WireGuard ping-reset every 5 min | Recovery escalator (dhcpcd, wpa_supplicant, link toggle), never reboots for connectivity; prefer-Ethernet; WireGuard tick | Wired only: link events, link-local address, mDNS re-announce |
| Health data | Hourly log file: CPU frequency, load, temperature, throttling, voltage, memory | Telemetry over MQTT: CPU, RAM, swap, temperature, disk, tmpfs, queues, network rates, Wi-Fi signal, pipeline state, read-only FS | `/api/status`: chip temperature, heap, PSRAM, recorder and queue counters, SD size and health (a self-test after every boot and remount and every hour, plus every SD error; ok, failing, missing or none); the server logs it, and the GUI flags a dome whose card is missing, failing or absent ("no backup if the server stops") |
| Thermal action | None | None found (temperature reported only) | None (reported) |

## 6. Management and the server

| Feature | Gen2 local | Gen2 | P4 |
|---|---|---|---|
| Channel | SSH from the server; PyQt5 GUI | MQTT over TLS (port 8883, device certificates), topics `rpi/<id>/...` | HTTP API on the dome, called by the server |
| GUI / fleet view | Status table of all domes, Start/Stop per dome and all, exposure dialog, preview latest video (VLC), add domes, disk bar, cable-swap alert | Cloud side (not in the dump) | The Gen2 local GUI patched for P4 (HTTP first, SSH fallback for Pis); runs under Linux (tested in WSL Ubuntu: 40 of 40 fake-dome checks, 6 of 6 read-only live checks) |
| Cloud fleet | Not available | Each device connects to the broker (MQTT, AWS IoT certificates) | Rack MQTT bridge on the server: one connection publishes every dome on Gen2's topics (`rpi/<uid>/telemetry`, commands, `response/*`, `update/state`); 25 of 25 tests, not yet run against AWS IoT. Video goes to S3 from the server (to do) |
| Commands | Start, stop, exposure, reboot | Reboot, start/stop/restart services, exposure, brightness, contrast, sharpness, timezone, prefer-Ethernet, ACT LED, version, install update | Start, stop, exposure, gain, Bayer, uid, time, timezone, NTP, token, snapshot, logs, log level, sensor registers, reboot, OTA |
| Access control | SSH keys; `:8080/setup` has no authentication | AWS IoT device certificates | Optional API token on every call except status; from 0.3.6 requests from web pages are refused (Origin, Sec-Fetch-Site, Host checks); server tools check the dome's uid before every command |
| Onboarding | `setup_dome.sh`: resolve `<uid>.local`, POST `:8080/setup` with keys, endpoint, NTP, timezone (no auth on that endpoint), exchange keys, add to `constants.py` | BLE provisioning (separate dumps) and AWS IoT certificates | `setup_p4_dome.py`: POST `/api/setup` (timezone, NTP, uid, token), add to `constants.py` |
| Server network | DHCP server on 192.168.4.1 (pool .100 to .200) with a rogue-DHCP probe and a cable-swap check | Not applicable | Same server, pool .20 to .250 (231 addresses for a 96-dome rack); P4 also works without DHCP (link-local) |

## 7. Software update

| Feature | Gen2 local | Gen2 | P4 |
|---|---|---|---|
| Mechanism | `deploy.sh` run by hand as root on each dome, then reboot | `.deb` from an apt repo on S3, triggered over MQTT (`oldenlabs_update_runner.py`) | `POST /api/ota` into the inactive A/B slot |
| Check after update | None | All services `is-active` after 90 s | Records, server pulls one of its segments, server contact, SD backlog scan finished. The card itself is not checked (from 0.3.7): a dome with a dead, missing or non-FAT32 card still takes updates, status reports the card, and an image that breaks the card is caught by QA and the staged rollout. From 0.3.12 a dome waiting only for the server (frozen or paused) keeps recording and waits with no restart; until then it rolled back after an hour |
| Rollout | `deploy.sh` by hand, one dome at a time | One update command per device over MQTT; fleet staging is on the cloud side (not in the dump) | Each release is QA'd, then rolled out in stages: one dome first, checked (recording, pulls, SD health), then the rest |
| Rollback | None | Reinstall the cached `last-good.deb` | Bootloader returns to the previous slot on crash, hang or failed check |

## 8. Lens calibration

Neither Gen2 local nor Gen2 contains lens calibration. It exists in the older cage code (`rpi-code-mk-aug-28`, `setup/calibration/`): a UR5 robot holds a 9x6 checkerboard, `cv2.fisheye` computes the intrinsic matrix K and distortion coefficients D per camera, the matrices are stored in S3 under `<uid>/calibration_matrices/`, and analysis code undistorts coordinates (`common/cv_utils.rectify_coordinates`). The video is never corrected on the device. P4 can follow the same procedure (its snapshot endpoint gives calibration images), but K must be computed for the P4 image: its field of view is the 2560x1920 sensor window, about 1.2% narrower per axis than the Pi's.

## 9. Parity with Gen2 local

| Gen2 local feature | P4 |
|---|---|
| Format, naming, GOP, QP, grayscale, fixed exposure | Done, verified |
| Brightness, contrast, sharpness files | Live ISP settings from 0.3.11 (`/api/isp`); Gen2 local's units and GUI controls to do |
| RAM first, SD backlog, 85/75 guard | Done (6-segment cap) |
| Pre-sync handling | Done, exact instead of estimated |
| Server pointers and pause | Done in the puller |
| Setup endpoint, mDNS hostname | Done, with optional token |
| Recorder watchdog | Done (reboot instead of service restart) |
| Health log | `/api/status`, logged by the server |
| Deploy script | Replaced by A/B OTA with rollback |
| NTP time keeping | Continuous slewed sync from the server, crystal frequency learnt |
| Files of exactly 10 s | Better than Gen2 local: frame-rate lock, exactly 8640 files a day |
| Wi-Fi off, ACT LED, WireGuard, 100 Mbps lock | Not applicable |

## To do

| Item | Plan |
|---|---|
| Image and video tuning | Live settings exist from 0.3.11 and the bench dome is tuned (noise is fine; crispness is limited by the lens). Still to do: match a Pi dome segment of the same module and lens, Gen2 local's units, and GUI controls |
| Brightness, contrast, sharpness | Controls in Gen2 local's units, set from the GUI and over MQTT like Gen2 |
| Upload to S3 | The rack server uploads the segments to S3; the domes stay on the local network. The MQTT bridge already reports every dome on Gen2's topics |
| Signed firmware updates | ESP-IDF 5.5.5 supports "Require signed app images" on the P4 without eFuses (RSA-3072, checked on every update). A test build of 0.3.6 signs, fits its slot and verifies only with its own key. The dome trusts the keys that signed the image it runs, so the first signed release goes on by a normal update and every later one must carry Olden's signature (a release signed with old and new keys moves to a new key). USB flashing still works. Needs a release key kept safe and a signing step; refusal of an unsigned image not yet tested on the board |
| API access | A token on every dome from manufacture, which a replacement server can get without internet access and without a button on the dome (below) |

### API access without a button

Today the token is optional and set by the server at onboarding. Once it is set, nothing gets past it: a replacement server without the token can neither pull video nor send commands, and the dome has no button to reset it. The dome is only a power cord, the rack server may have no internet access, and labs in one university sometimes share domes, so a token per customer does not fit.

| Part | How | Why |
|---|---|---|
| Token per dome, set at manufacture | Computed from one Olden secret and the dome's uid, written during factory flashing | Every dome ships protected. Olden can regenerate any dome's token offline, without a database. Shared domes need nothing special: a lab's server holds the tokens of the domes it uses |
| Token file on the server | A replacement server gets the file for its domes, preloaded by Olden or brought on a USB stick | Works without internet access |
| Power-cord reset | Power the dome, or the whole rack, off and on 3 times with under 10 s on each time. For the next 10 minutes the dome accepts a new token without the old one | The power cord is the only physical input, and nobody on the network can produce this pattern. It costs about a minute of recording |

**Limits.** The Olden secret must be guarded like a signing key: if it leaks, every dome's token can be computed, and domes in the field can move to new tokens only through the power-cord reset. The Aruba switch can power-cycle its ports from its web page, so its admin password guards the reset too. Tokens still cross the rack network in plain HTTP, so someone who can intercept traffic there could read one; TLS on the dome's API would close that later.

## Future work (custom board)

### Firmware protection

Today anyone holding a dome can read its whole flash over USB in about a minute (firmware, settings and the API token) with `esptool`, and the copy runs unchanged on any other P4 board. Nothing on the network API reads the flash, but the update files sit on the server and travel unencrypted over HTTP. The custom board should close this:

| Measure | What it stops | Why this choice |
|---|---|---|
| Flash encryption, with NVS encryption | Reading the firmware and the token off the flash chip; a copied image does not run on another chip | The key is generated inside each chip and never leaves it, so there is no key to manage |
| USB read-out off (secure download mode) | Dumping the flash over USB | Comes with flash encryption in release mode; from then on updates go over the network only, and the A/B rollback is what keeps a bad image from bricking a dome |
| Secure boot V2 with RSA-3072 | Running any image Olden did not sign, including one written to the flash directly | ESP-IDF flags ECDSA secure boot as insecure on this chip (`SECURE_BOOT_V2_ECDSA_INSECURE`); RSA is not affected |
| Encrypted update files (`esp_encrypted_img`) | Reading the firmware from the server or the rack network | A signature proves who made an image; it does not hide its content |

**Cost.** All of these burn one-time eFuses, so a board can never go back. The factory flashing process changes (keys and eFuses per board, and the first boot encrypts the flash in place), returned units can no longer be read out for diagnosis, and a wrong setting can brick a board, so the full process must be practised on spare boards first. Signed updates (To do) need no eFuses and can come first.

**Limit.** A lab-grade attacker (fault injection, decapping) can still get through. The cost of a copy goes from a minute with a USB cable to lab equipment.

### Real-time clock

A power cut loses the time. When the dome is back, the server sets it again, and files recorded in between get exact names once it does. Only when power returns, the server stays unreachable, and power fails again before the server is back does a boot's video end up in the server's `unsync/` folder for review. An RTC would give those files an APPROX time.

| Option | Accuracy | Lasts after a power cut | Cost (estimate) |
|---|---|---|---|
| RV-3028-C7 RTC + small supercapacitor | About 0.1 s a day (1 ppm, factory calibrated) | 1 to 2 weeks (module makers' figures) | $1.50 to $3 |
| PCF85063A RTC + 32 kHz crystal + 0.1 F supercapacitor | About 2 s a day | About 10 days on paper, less after the capacitor's self-discharge | About $1 |
| The P4's own VBAT pin | About 2 s a day with a 32 kHz crystal | About 5 h on a supercapacitor (it draws 7 µA), about 3 years on a coin cell | Under $1 |

**Plan:** put the RV-3028 footprint on the custom board layout but do not fit it, and fit it only for a site that needs it. At about $21 of COGS per camera ($2,000 for 96), $1 to $3 is 5 to 15% of the budget for a rare case, and when the server shares the rack's power both come back together anyway. Users report bugs with the P4's VBAT mode, and a coin cell is a part to replace. Chip prices are estimates: bare-chip prices were not confirmed.

## Assumptions

- The Gen2 local server GUI was read at the level of its functions and dialogs, not every line of layout code.
- `raw_dir`, `ready_dir` and the other Gen2 paths come from `config.yaml`, which is not in the dump; the Gen2 disk cleanup deletes from `raw_dir`, which may or may not be the SD ready tree.
- The Gen2 code comments call the orphan upload a "24 h safety net", but `_drain_unsynced` releases orphans on every 30 s drain; I describe the code.
- Wifibox: a local box reached over SSH that holds the time; its hardware is not in the dumps.
