# Vigil

A self-hosted monitor for RTSP cameras: live view, recording, AI detection, alerts, and copies to a NAS or the cloud.
Built to run on small, low-power computers. Everything stays on your network unless you add a cloud target, a
notification service or AI descriptions.

## Try it in two minutes

Three looping test cameras, no hardware needed:

```powershell
.venv\Scripts\python -m vigil demo
```

Open the one-time link it prints (it ends in `#setup=…`), create the administrator, and look at **Monitor**. Drag the time rail at the bottom to take
every camera back in time together; press `L` to return to live and `?` for the keyboard shortcuts.
The demo keeps its data in `demo-data`, apart from the real thing.

## Use it with your cameras

```powershell
.venv\Scripts\python -m vigil serve
```

Open the printed link, create the administrator, then **Cameras → Add camera**: scan the network (ONVIF) or paste an RTSP address. Give each camera its *small* (sub)
stream too: that is the one Vigil analyses, and the biggest saving in power there is.

| Option | Meaning |
|---|---|
| `--host 0.0.0.0` | let phones and other computers on your network connect (default: this computer only) |
| `--port 8088` | web address port |
| `--data DIR` | database and recordings (default `./data`) |
| `--tls-cert`, `--tls-key` | serve https |
| `--trust-proxy` | when a reverse proxy such as nginx sits in front |

Locked out? `python -m vigil reset-password --user NAME`

Without `--tls-cert`, passwords and video cross your network unencrypted. Do not forward the port to the internet: use a
VPN (WireGuard, Tailscale) to watch from outside.

### Copies on a NAS or in the cloud

**Storage → Add storage**, choose the kind, press *Test connection*. Copy everything or only events, and set how many days
or GB each place keeps. For a NAS that is already mounted, choose *Folder*; for a Windows share or Synology/QNAP
without mounting, *NAS or file server*.

### Install on another computer

Python 3.10 or newer:

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt      # Windows: .venv\Scripts\pip
```

FFmpeg is taken from the PATH when present, otherwise from the bundled `imageio-ffmpeg` package.
Linux service: [deploy/vigil.service](deploy/vigil.service). It is written but has not been run yet.

Some FFmpeg versions, such as 5.1 and 7.1 (Debian and the container), cannot check the certificate of `rtsps://` cameras:
those need *Accept any certificate*.

### Docker

```
docker compose up -d --build                                    # your cameras; the link to begin with: docker compose logs
docker compose -f docker-compose.demo.yml up -d --build         # the demo, on this computer only
```

Database and recordings are in a Docker volume that stays when the container is replaced; `down -v` deletes it. On Windows and
macOS do not put them in a shared folder instead: that is slow, and not safe for the database. In a container "Scan network"
finds nothing unless it uses host networking (Linux only), so enter the camera's address. `localhost` means the container itself.

## What it does

- **Live**: the camera's own H.264/H.265 straight to the browser, no plug-in and no re-encoding.
- **View only**: the switch "Events and recording" above the picture leaves a camera with live video and nothing else.
- **Recording**: always, on motion, or only when an object is detected, with seconds from before it happened.
- **AI on the device**: people, vehicles, animals and bags; zones, tripwires, loitering, masks. Each camera can use its own
  model, or motion only.
- **Motion** that ignores light changes, and **tamper** alerts for a covered, blurred or moved camera.
- **Events**: searchable, with pictures and clips; star what must never be deleted, and delete one or many, with or without their video.
- **Storage**: this device first, then copies to a NAS (mounted folder, Windows share, or SMB directly), S3-compatible
  clouds (AWS, Cloudflare R2, Backblaze B2, Wasabi, MinIO, Google) and anything rclone reaches (Google Drive, OneDrive,
  Dropbox, Azure, SFTP; rclone must be installed). An outage never stops recording; copies catch up later.
- **Alerts**: ntfy, Telegram, email, MQTT (Home Assistant), webhooks, each with its own filters, hours and cooldown.
- **AI descriptions** (optional, off): sends one picture per event to the Claude API for a one-sentence description.
- **Users**: administrators and viewers.

## Why it is light

1. Video is never re-encoded, only passed on.
2. Only the small stream is decoded, at about 5 pictures a second.
3. The AI looks only where something moved, through one shared queue.
4. In the motion modes nothing is written to disk until something happens.

Python only coordinates. FFmpeg, OpenCV and ONNX Runtime, all native code, do the work.

Measured with four cameras (1080p at 20 fps, plus a 640x480 sub stream) in motion mode, nobody watching, on a laptop with an
Intel i5-1335U that was also busy with other work:

| Scene | Profile | Processor, as a share of **one** core | Memory |
|---|---|---|---|
| Nothing moves | Balanced | 34 % for all four | 210 MB |
| People all the time | Balanced | 190 % | 207 MB |
| People all the time | Eco | 118 % | 204 MB |

Nearly all of the work in a busy scene is the AI, which has one queue and a fixed number of threads: a slower computer looks
less often instead of falling behind. No Raspberry Pi or similar device has been measured yet.

Too many events? **Detection → Motion limit** ignores every movement below a percentage of "Motion now". Sensitivity is not
a limit: it decides what counts as movement at all.

Two different frame rates can be set for each camera. **Detection → Analysis rate and size** only limits how often Vigil looks.
**Stream → Frame rate** changes the camera itself through ONVIF, and with it live view, recordings and network load; not every
camera allows it, and then its own web page does.

Settings → General has three power profiles. On a Raspberry Pi start with **Eco**, `yolox_nano`, and 640 px sub streams.

## Good to know

- Check the law and tell people before recording them, and especially before recording sound.
- Copies on a NAS or in the cloud are plain MP4 files, named `<camera>/<date>/<hour>/<start>.mp4` in UTC. They are not encrypted by Vigil.
- The database holds the camera and storage passwords. Protect the data folder like a password file.
- The detection models are YOLOX (Apache 2.0) by Megvii. Settings → AI detection picks the general one, and each camera can
  choose another under Detection. To add one, put its `.onnx` file in the `models` folder; it must be a YOLOX model with the
  80 standard classes.

## Not tested yet

The test suite and the demo run on Windows and in the Docker container (Linux). They use simulated cameras, a simulated ONVIF device, local folders and local test servers, with
Microsoft Edge. Still to be tried with the real thing: actual cameras, PTZ and changing frame rates, a real NAS, S3 and rclone accounts, the
notification services and the Claude API, macOS and ARM, graphics processors, Safari, Firefox and real
phones, and running for weeks. Try the parts you depend on before you rely on them.

Known limits: HLS addresses (`.m3u8`) and http cameras that redirect are refused for safety; a dead detection stream is
noticed after about 40 seconds.

## For developers

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) has the design and all interfaces, [docs/UI.md](docs/UI.md) the interface brief.

```
.venv/Scripts/python -m pip install -r requirements-dev.txt
.venv/Scripts/python -m pytest -q
```
