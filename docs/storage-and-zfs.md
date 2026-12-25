# Storage Options & ZFS Guide for AVE

AVE offers two ways to manage your video folders. **Option A** is the safest default for everyone; **Option B** is available in the `☰ Menu -> Storage & External Library` popup when you want AVE to read directly from a large drive or ZFS pool.

---

## Option A: Standard `/watch` Drop-Box (Default)
* **How it works:** Drop videos into `~/containers/ave/watch`. AVE converts them into `output/`, moves your original files safely into `watch/_originals/`, and moves any broken files into `watch/_failed/`.
* **Using a Large Drive with Option A:** During installation (`./ave-install.sh`), set your **Host data path** directly on your large drive (for example, `/mnt/zfs_pool/ave`). Everything stays self-contained with zero extra setup.

---

## Option B: External Library Folder (Opt-In)
* **How it works:** Point AVE directly at an existing folder mounted into `/mnt` or `/media` (such as `/mnt/zfs_pool/Movies`).
* **Originals Stay Safe:** By default, AVE leaves your original files untouched in place and tracks completed encodes in `config/processed_ledger.json` so power loss or restarts never re-encode finished videos.
* **Errors Still Quarantine Safely:** Any unreadable or failed video is copied to `watch/_failed/` with a full `.error.txt` report showing its exact origin path.

---

## Important ZFS & Mount Tips
1. **Prevent ZFS Snapshot Block Bloat:**
   * If your output or scratch folder lives on a ZFS dataset with automatic snapshots enabled, creating and deleting temporary `.part` video files will hold onto gigabytes of deleted blocks until old snapshots expire.
   * **Recommended Fix:** Enable **Smart RAM Scratch (`/dev/shm`)** in AVE's Settings so temporary encodes stay in memory, or disable auto-snapshots on AVE's working dataset:
     ```bash
     zfs set com.sun:auto-snapshot=false your_pool/ave_data
     ```
2. **Rootless Podman Folder Ownership:**
   * AVE runs as your regular user account (never `root`). Make sure your user owns any mounted drive folder:
     ```bash
     sudo chown -R "USER":"USER" /mnt/your_drive/videos
     ```
3. **Mount the Drive into AVE:**
   * Re-run `./ave-install.sh` (or edit `~/.config/containers/systemd/ave.container`) to pass an optional extra volume mount such as `Volume=/mnt/your_drive:/mnt/library:Z`.

