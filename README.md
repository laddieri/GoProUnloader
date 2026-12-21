# GoPro Unloader

A **Windows desktop app**, a **command-line script**, and an **Android app** that
automate the full offload workflow for a **GoPro Hero 11 Mini**:

1. **Wakes** the camera via Bluetooth LE
2. **Downloads** all videos over WiFi using the [GoPro Open API](https://gopro.github.io/OpenGoPro/)
3. **Deletes** the downloaded files from the camera
4. **Transcodes** them to 1080p H.264/AAC using FFmpeg

| I want to... | Run |
|---|---|
| Browse thumbnails, preview clips, pick what to copy | `python gopro_gui.py` |
| Offload everything unattended | `python gopro_unloader.py` |
| Do it from a phone | the `app/` Android project |

Both Python front ends share `gopro_core.py`, which holds all the BLE, HTTP,
and FFmpeg logic.

---

## Requirements

| Dependency | Purpose |
|---|---|
| Python 3.11+ | Runtime |
| [`bleak`](https://github.com/hbldh/bleak) | Bluetooth LE communication |
| [`requests`](https://docs.python-requests.org/) | HTTP downloads & GoPro API |
| [`tqdm`](https://github.com/tqdm/tqdm) | Download & transcode progress bars (CLI) |
| [`Pillow`](https://python-pillow.org/) | Thumbnail rendering (GUI) — optional; without it FFmpeg draws them instead, just slower |
| [`ffmpeg`](https://ffmpeg.org/) | Video transcoding (must be on `PATH`) |
| `ffplay` | Video preview in the GUI (ships with FFmpeg) |

`tkinter` powers the GUI and ships with the standard python.org Windows
installer. If you get `ModuleNotFoundError: No module named 'tkinter'`,
re-run the installer and tick **tcl/tk and IDLE**.

### Install Python dependencies

```bash
pip install -r requirements.txt
```

### Install FFmpeg

```bash
# macOS
brew install ffmpeg

# Ubuntu / Debian
sudo apt install ffmpeg

# Windows – download from https://ffmpeg.org/download.html
```

---

## Setup

1. **Enable Bluetooth** on your computer.
2. **Enable WiFi** on your computer and connect to the GoPro's WiFi network
   (`SSID` and password are shown in the camera's *Connections → Connect Device* menu).
3. The script will handle waking the camera via BLE automatically.

> **Tip:** If your camera is already on and the WiFi is connected, use `--skip-ble`
> to bypass the Bluetooth step.

---

## Windows app

```bash
python gopro_gui.py
```

![The offload window](docs/gui.png)

### What you can do

**Connect**
- **Connect via Bluetooth** wakes the camera (even from sleep), reads the WiFi
  SSID and password off it, and turns its hotspot on. The credentials appear in
  a banner with a **Copy password** button, and on Windows a **Join
  automatically** button asks the adapter to switch networks for you. If that
  fails, join from the Windows WiFi menu — the app keeps waiting either way.
- **Already on WiFi** skips Bluetooth entirely when the camera is up.
- Battery level shows in the corner once connected, and a keepalive ping runs
  the whole time you're connected so the camera never sleeps mid-transfer.

**Browse**
- Every clip and photo on the card appears as a thumbnail tile pulled straight
  from the camera, with filename, size and duration. The `.LRV`/`.THM` proxy
  files the camera keeps alongside each clip are hidden.
- Videos start pre-selected, photos don't. **All** / **None** select in bulk,
  and the header keeps a running count and total size of what you've picked.

**Preview & delete without copying**
- Click a tile for a full-size preview frame in the sidebar; **Play preview**
  (or double-clicking the tile) streams the clip in an `ffplay` window
  *without downloading it*.
- It streams the camera's low-res `.LRV` proxy when one exists, so preview
  starts in a second or two even for a multi-gigabyte clip. Clips with no
  proxy stream at full resolution and may buffer.
- To discard unwanted clips without copying them to disk, click **Delete** in
  the preview sidebar for the inspected file, or tick files and click
  **Delete selected** in the footer. Both ask for confirmation first and remove
  the clip's `.LRV`/`.THM` sidecars along with it.

**Options** (all in the sidebar, applied when you hit Download)
- **Copy files to** — pick any destination folder.
- **Transcode to 1080p** — turn it off to just copy the originals across.
- **Also keep the full-size original** — with transcoding on, keeps the
  untouched original in `raw/` alongside the 1080p copy in `transcoded/`.
  Off means the original is removed once its 1080p copy is written.
- **Delete from camera after copying** — asks for confirmation first, and only
  ever deletes files that downloaded successfully. Deleting a clip also removes
  its `.LRV`/`.THM` siblings, so the card actually frees up.
- **Skip files already downloaded** — makes re-runs resume instead of refetch.
- **Join camera Wi-Fi automatically** (Windows) — when the Bluetooth step has
  read the credentials, switch the adapter over without waiting for a click.

Every one of these, including the destination folder, is **remembered between
runs**. They're stored as JSON in `%APPDATA%\GoProUnloader\settings.json`
(`~/.config/gopro-unloader/settings.json` elsewhere); delete that file to go
back to defaults. A damaged or hand-edited file falls back to defaults rather
than failing to start.

**During a transfer** a progress bar tracks the whole run file by file, **Stop**
cancels cleanly (partial files are removed), and the log pane at the bottom
carries the same messages the CLI prints.

---

## Command line

```
python gopro_unloader.py [OPTIONS]
```

### Options

| Flag | Default | Description |
|---|---|---|
| `--output-dir`, `-o` | `F:/gopro` | Directory for downloaded and transcoded files |
| `--keep-originals` | off | Keep raw downloaded files alongside transcoded versions (skips the interactive prompt) |
| `--no-delete` | off | Download videos but do **not** delete them from the camera |
| `--no-transcode` | off | Skip the FFmpeg transcoding step entirely |
| `--all`, `-a` | off | Re-download every file, even ones that already exist locally |
| `--list`, `-l` | off | List the files on the camera and exit without downloading |
| `--skip-ble`, `--no-ble` | off | Skip Bluetooth wake (camera is already awake) |
| `--ble-address` | *(auto)* | Manually specify the GoPro BLE address |

If `--keep-originals` is not passed, the script asks once before transcoding whether
to keep the raw downloads.

### Examples

```bash
# Basic usage – download, delete from camera, transcode
python gopro_unloader.py

# Save to a custom directory and keep the raw files
python gopro_unloader.py --output-dir ~/Videos/GoPro --keep-originals

# Camera is already on; skip BLE scan
python gopro_unloader.py --skip-ble

# Download only, don't delete from camera
python gopro_unloader.py --no-delete

# See what's on the camera without downloading anything
python gopro_unloader.py --list
```

---

## Output Structure

```
F:/gopro/         # or whatever --output-dir points at
├── raw/          # Original files downloaded from camera (deleted after transcode
│                 # unless --keep-originals is set or you answer "y" at the prompt)
└── transcoded/   # 1080p H.264/AAC MP4 files
```

---

## How It Works

### 1. Bluetooth Wake
Uses `bleak` to scan for a device whose name starts with `"GoPro"`, connects, and writes a BLE command to the GoPro Command characteristic (`b5f90072-…`). This wakes the camera and brings up the WiFi Access Point.

### 2. WiFi Download
Polls `http://10.5.5.9:8080/gopro/media/list` until the camera's HTTP server responds, then iterates over the media and streams each file down in 64 KiB chunks. A background thread pings `/gopro/camera/keep_alive` every 2.5 s so the camera doesn't sleep part-way through.

### 3. Thumbnails and Preview (GUI)
Tiles try each source in turn and use the first that returns a real JPEG:

1. `/gopro/media/thumbnail?path=…` — the documented endpoint
2. `/gopro/media/screennail?path=…` — larger frame, also used for the sidebar
3. the same two with a `DCIM/` prefix, which some firmware wants
4. the `.THM` sidecar next to the clip, over the same `/videos/DCIM/…` path
   as the downloads
5. a frame decoded out of the `.LRV` proxy with FFmpeg

**The path's `/` must not be percent-encoded.** The camera's HTTP server does
not decode `%2F` and answers `HTTP 400`, so these URLs are built by hand
rather than through requests' `params=`, which would escape it. The same
applies to `media/delete/file`.

Requests go out **one at a time** — the camera drops parallel requests, which
shows up as tiles that never load. Responses are checked for a real JPEG
header, since the camera sometimes answers `200` with a JSON error body. After
a source fails three times it stops being tried, so a card full of clips
doesn't re-probe a dead endpoint for every file.

Preview hands `ffplay` the URL of the clip's `.LRV` proxy so playback streams
off the camera with nothing written to disk.

### 4. Delete from Camera
Sends `DELETE http://10.5.5.9:8080/gopro/media/delete/file?path=<folder>/<name>` for each successfully downloaded file, plus the matching `.LRV` and `.THM` the camera stores beside it.

### 5. FFmpeg Transcode
Calls FFmpeg with:
- Video: `libx264`, `fast` preset, CRF 23
- Scaling: letterbox/pillarbox to exactly `1920×1080`
- Audio: `aac` at 192 kbps
- Container flag: `+faststart` for streaming-friendly output

---

## Building a Windows .exe

No Python installation needed on the machine that runs it.

**From CI (easiest):** the *Build Windows executable* workflow builds it on a
Windows runner. Run it from the **Actions** tab and download the
`GoProUnloader-windows` artifact, or push a `v*` tag to publish it as a
release asset.

**Locally, on Windows:**

```bat
build_windows.bat
```

or by hand:

```bat
pip install -r requirements.txt pyinstaller
pyinstaller GoProUnloader.spec
```

Either way you get `dist\GoProUnloader\`:

| File | What it is |
|---|---|
| `GoProUnloader.exe` | The offload window. No console window behind it |
| `gopro-unloader-cli.exe` | The command-line tool, same flags as the script |
| `gopro-diag.exe` | Thumbnail diagnostics |

**FFmpeg is not bundled** — it is large and separately licensed. The app looks
for `ffmpeg`/`ffprobe`/`ffplay` next to the `.exe`, then in an `ffmpeg`
subfolder, then on `PATH`. So either keep FFmpeg installed normally, or copy
those three binaries into `dist\GoProUnloader\` to get a folder you can move
to another machine as-is.

Preferences still live in `%APPDATA%\GoProUnloader\settings.json`, so they
survive replacing the build with a newer one.

---

## Diagnostics

```bash
python gopro_diag.py          # connect to the camera's WiFi first
```

Probes every thumbnail source against the first few files on the card and
prints exactly what the camera returned — status code, content type, and
whether the body was really a JPEG — then checks whether the camera tolerates
parallel requests. Use it if the grid comes up without thumbnails.

---

## Android App

The `app/` directory contains a native Android application that provides the same
offload workflow as the Python script, optimised for phones and tablets.

### Requirements

| Requirement | Details |
|---|---|
| Android 8.0+ (API 26) | Minimum supported OS |
| Bluetooth LE | Camera wake & WiFi credential reading |
| WiFi | File downloads from the GoPro hotspot |
| Storage | Files saved to `Android/data/com.gopro.unloader/files/Movies/GoProUnloader/` |

### Build

1. Open the `GoProUnloader` folder in **Android Studio Hedgehog** (or newer).
2. Let Gradle sync finish.
3. Connect a device (API 26+) or start an emulator with BLE support.
4. Run **▶ Run 'app'**.

### Usage

1. Tap **Wake Camera** to wake it over Bluetooth and read its battery and
   storage.
2. Tap **Browse & Transfer Files**. The app shows the WiFi SSID and password
   and opens WiFi settings so you can join the camera's hotspot, then lists
   what's on the card.
3. Each row carries a **thumbnail** pulled from the camera, with the filename,
   size and duration. Tick the ones you want and tap **Transfer Selected** —
   the confirmation summarises what's about to happen.

### Options

The **⋮ Options** menu holds the offload settings, and they are **remembered
between launches**:

| Option | Effect |
|---|---|
| Transcode videos to 1080p | Off copies the originals across untouched |
| Also keep the full-size original | Keeps the original beside the 1080p copy; off removes it once the copy is written |
| Delete from camera after copying | Only deletes files that copied successfully, and takes the `.LRV`/`.THM` sidecars with them |
| Skip files already downloaded | Off re-downloads everything |
| Set camera BLE address | Skip scanning when the address is known |

Thumbnails come from the same sources the desktop app uses — the thumbnail and
screennail endpoints, then the `.THM` sidecar — fetched one at a time because
the camera drops parallel requests, and cached so scrolling doesn't refetch.

The `.LRV`/`.THM` sidecars are hidden from the list; they're handled with the
clip they belong to.

### Output Structure

```
Android/data/com.gopro.unloader/files/Movies/GoProUnloader/
├── raw/          # Downloaded originals (removed after transcode unless
│                 # "Also keep the full-size original" is on)
└── transcoded/   # 1080p H.264/AAC MP4 files
```

Finished videos are published to the gallery under `Movies/GoProUnloader`.

---

## Troubleshooting

| Problem | Solution |
|---|---|
| Camera not found via BLE | Ensure Bluetooth is on and camera is within ~10 m. The camera only advertises for 8 hours after sleeping — press the power button once if it's been longer |
| WiFi not reachable | Connect your computer/phone to the GoPro WiFi AP first |
| `ffmpeg not found` | Install FFmpeg and ensure it is on your `PATH` (Python) |
| GUI: `No module named 'tkinter'` | Re-run the python.org installer and tick **tcl/tk and IDLE** |
| GUI: tiles say "no preview" | Run `python gopro_diag.py` — it reports which thumbnail source your camera actually serves. The log pane also names the failure per file. Downloads work regardless |
| GUI: tiles say "install Pillow or FFmpeg" | The thumbnail downloaded fine but nothing can decode it. `pip install Pillow`, or put FFmpeg on `PATH` |
| `pip install -r requirements.txt` ran but a package is still missing | `pip` and `python` may be different interpreters. Use `python -m pip install -r requirements.txt` |
| GUI: **Play preview** does nothing | `ffplay` isn't on `PATH` — it's part of the full FFmpeg build, not the "essentials" one |
| GUI: **Join automatically** fails | Windows-only, and some adapters refuse it; connect from the WiFi menu instead |
| Download fails mid-way | Re-run the script/app; already-deleted files are gone but untouched files can be retried |
| Android: BLE permission denied | Grant *Nearby devices* permission in Android settings |
| Android: transcoding fails | Ensure the phone has sufficient free storage |

---

## License

MIT
