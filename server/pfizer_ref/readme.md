# Pfizer Server & Dome System

Automation system for managing Raspberry Pi "Domes" and centralized video processing.

## 1. Server Setup

Run the following command on your primary Linux machine to install dependencies (FFmpeg, VLC, Python venv, Avahi) and configure the system.

```bash
cd pfizer-server
sudo ./install.sh
```

After the installation finished, the server code will be moved to `/opt/server`.

---

## 2. Add Dome To Server

### Use GUI Onboarding

1. Open the app
2. Click Plus button
3. Write the dome uids
4. Click Add

### Initializing Single Dome (Alternative)
Use this to add single dome to server

```bash
# Setup a single Dome
./setup_dome.sh <dome uid>
```

### Initializing Multiple Domes (Batch)
Use this to add multiple domes to server

```bash
# Provide list of IPs
./setup_domes_batch.sh <dome uid1> <dome uid2>
```

---

## 3. Running the GUI

The GUI allows you to manage recording status and preview videos across your fleet.

```bash
source .venv/bin/activate
python3 gui.py
```

or by clicking the app icon in Desktop

### Dome Status Meanings:
- **OFFLINE**: Server cannot reach the dome.
- **STOPPED**: dome is online and pause capturing video.
- **RECORDING**: dome is online and active capturing video.
- **UNKNOWN**: an unexpected issue in dome.

---

## 4. File Locations

All video files is stored in the `<install path>/dome_videos` directory:
- `/raw`: save videos uploaded by dome (organized by UUID).
- `/concatenated`: save the concatenated (merge) videos.
- `/used_raw_videos`: save the raw video files after it has been successfully concatenated.
- `/quarantine`: save the raw video files that failed to be concatenated.

---

## 5. Troubleshooting

If a Dome is not appearing or behaving correctly, check the mapping file:
`src/constants.py` contains the `UID_TO_HOSTNAME_MAPPINGS`.

To view logs for a specific Dome:
```bash
ssh oldendome@d<dome uid>.local
sudo journalctl -f -u video-upload.service
```

