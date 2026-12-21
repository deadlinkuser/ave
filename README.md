# AVE — Automatic Video Encoder

**Status:** `v1.1.0-beta` — Feature-complete public beta.

AVE is a self-hosted, rootless-container video transcoding queue with a lightweight Web GUI. Drop single files or nested show folders into `watch/`, click **Start Now**, and AVE converts them into predictable, archival-friendly outputs in `output/` while safely archiving verified originals.

## Key Features

* **Zero-Config Boot:** Starts in an `IDLE` state with a ready-to-use `HEVC Balanced` preset (`MKV`, max `1080p` without upscaling, `10-bit x265`, `CRF 22`, `fast`, `AAC`, `ENG` audio/subtitles).
* **Deterministic Queue & Folder Affinity:** Processes files in natural human-numeric order (`Episode 2` before `Episode 10`) and finishes an active show folder completely before moving on to newly added folders.
* **Optional Hardware Acceleration (VAAPI):** Supports `/dev/dri` GPU pass-through (`hevc_vaapi` / `h264_vaapi`) with automatic fallback to CPU encoding if a file or GPU does not support a requested format. *(Intel 8th-Gen or newer is recommended for 10-bit HEVC; AMD VCN quality varies by generation.)*
* **Built-In Safety & QA:**
  * Verifies file stability before reading so active file transfers are never cut short.
  * Validates encoded outputs (`> 100 KB` and duration match within `±2.0s`) before moving originals to `watch/_originals/`.
  * Quarantines corrupt or unreadable sources to `watch/_failed/` alongside a plain-English `.error.txt` report.
  * Automatically backs up custom presets (`custom_presets.json.bak`) and recovers from JSON corruption on startup.
* **Courtesy Throttling & Smart RAM Scratch:** Yields CPU (`nice`) and disk I/O (`ionice`) automatically when external host workloads spike, restores full speed once load clears, and optionally encodes in `/dev/shm` when safe memory headroom exists.
* **Optional LAN Login Guard:** Binds to `127.0.0.1` by default, or exposes on your LAN with `AVE_WEB_PASSWORD` enabled to require a session login prompt.

---

## Quick Start

One command downloads the standalone installer, fetches the latest pre-built container image, and registers the systemd service:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/deadlinkuser/ave/main/ave-install.sh)"
```

> **Note:** Run as your standard user (do **not** use `sudo`), and avoid `bash <(curl ...)` process substitution.

Then open **`http://127.0.0.1:8488`** in your browser.

### Everyday Lifecycle Commands
```bash
~/ave-install.sh --upgrade     # Backs up config/, pulls latest image, and restarts AVE
~/ave-install.sh --backup      # Saves a lightweight config/ archive to ~/backups/ave/
~/ave-install.sh --uninstall   # Removes container/service while keeping ~/containers/ave safe
```

---

## Directory Layout

- **Direct Rip-to-Watch Workflow:** You can skip intermediate conversion utilities and feed raw disc rips or camera dumps straight into `watch/`. *(Optical disc ripping itself is intentionally kept outside AVE so encoding stays predictable and isolated.)*
* **Runtime Data (`~/containers/ave`):** Contains `watch/`, `watch/_originals/`, `watch/_failed/`, `output/`, and `config/`.
* **Config Backups (`~/backups/ave`):** Stores lightweight `.tar.gz` snapshots of your presets and settings.

> **Storage Best Practice (Local Disk vs. NAS / ZFS):**
> Copy media onto local storage (`~/containers/ave/watch`) rather than mounting remote SMB/NFS network shares directly. Keeping `watch/` and `output/` on the same local filesystem ensures atomic file moves and avoids network drop failures. If your host uses **ZFS** with automated snapshots, exclude `~/containers/ave` from frequent snapshot schedules so temporary `.part` files and archived `_originals` do not bloat snapshot blocks.

---

## How Smart RAM Scratch (`/dev/shm`) Works

When enabled under **Engine & Safety Settings**, AVE checks available Linux shared memory (`/dev/shm`) before starting each file:
- **Safety Formula:** AVE only encodes in RAM when `free_shm > (source_file_size × 1.5) + 2 GB`.
- **Automatic Disk Fallback:** If a large 4K movie exceeds safe RAM headroom, AVE automatically falls back to standard disk scratch (`output/*.part`) so it never triggers an out-of-memory kill.
- **Why Use It:** Eliminates temporary `.part` write wear on SSDs and keeps temporary encode blocks out of ZFS snapshots.


## Accessing AVE

* **On the host computer:** Open **`http://127.0.0.1:8488`** in your browser.
* **From other devices on your LAN:** During setup, answer **`y`** when prompted **`Allow access from other devices on your LAN? (y/N)`** (and optionally set a Web GUI username/password, or configure it anytime under **Login Security**), then open **`http://<your-host-lan-ip>:8488`**.


## Reporting Issues

If a video fails to encode or gets quarantined under `_failed`:
* Click **Copy Report** next to the file in the Web UI (copies the exact preset, `ffprobe` stream details, and `ffmpeg` error log to your clipboard) and paste it into a [GitHub Issue](https://github.com), click **Report Issue** directly, or click **Email Report** (which pre-fills an email to **`deadlinkuser [at] proton [dot] me`** for users without a GitHub account).

## Companion Projects

* **[AVF — Automatic Video Finder](https://github.com/deadlinkuser/avf):** Read-only media library scanner that finds oversized or legacy-codec folders and queues them directly into AVE.
* **[easy-jellyfin-setup](https://github.com/deadlinkuser/easy-jellyfin-setup):** Rootless container installer and backup utility for Jellyfin Media Server—pair it with AVE to keep your media library compact, standardized, and direct-play friendly.
* **[ABR - Automatic Batch Renamer](https://github.com/deadlinkuser/abr):** Rootless container Web GUI for batch-renaming Jellyfin and Plex media libraries with reusable saved rules, one-click Jellyfin/Plex cleanup presets, live colorblind-safe diff previews.

---

## Feedback & Bug Reports

Feedback, feature ideas, and bug reports are always welcome!
* See **[REPORTING_BUGS.txt](REPORTING_BUGS.txt)** for step-by-step instructions on exporting logs.
* Submit feedback or issues anytime at **[GitHub Issues](https://github.com/deadlinkuser/ave/issues)**.

## License

Licensed under the **GNU Affero General Public License v3.0 (AGPLv3)**. See [LICENSE](LICENSE) for full terms.
