# [NOTE] Background worker thread orchestrating scanner -> analyzer -> runner -> cooldown -> summary reports.

from __future__ import annotations

import json
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

from .analyzer import MediaAnalyzer, ProbeError
from .config import ConfigManager
from .models import EngineState, Preset
from .presets import PresetManager
from .runner import EncodeRunner
from .scanner import IGNORED_DIRS, VIDEO_EXTENSIONS, QueueScanner


class BatchWorker:
    # [NOTE] Manages the lifecycle of batch transcoding jobs in a background thread for FastAPI.

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = Path(base_dir)
        self.watch_dir = self.base_dir / "watch"
        self.output_dir = self.base_dir / "output"
        self.incomplete_dir = self.base_dir / "incomplete"
        self.config_dir = self.base_dir / "config"
        self.incomplete_dir.mkdir(parents=True, exist_ok=True)

        self.config_mgr = ConfigManager(self.config_dir)
        self.preset_mgr = PresetManager(self.config_dir)
        self.scanner = QueueScanner(self.watch_dir)
        self.analyzer = MediaAnalyzer(self.output_dir)
        self.runner = EncodeRunner(self.watch_dir, self.output_dir, self.config_dir)

        self.preset_mgr.load_all()
        if self.preset_mgr.startup_notice:
            self.runner.status.banner_message = self.preset_mgr.startup_notice

        self._wake_event = threading.Event()
        self._shutdown_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._batch_saved_bytes: dict[Path, list[tuple[str, int, int]]] = {}
        self.active_top_folder: str | None = None

    def start_background_loop(self) -> None:
        # [NOTE] Spawns the daemon worker thread in IDLE state on container boot (or restarts if dead).
        if self._thread and self._thread.is_alive():
            return
        self._shutdown_event.clear()
        self._thread = threading.Thread(target=self._loop, name="ave-batch-worker", daemon=True)
        self._thread.start()

    def trigger_start(self, preset_id: str | None = None) -> None:
        # [NOTE] Resets stop flags, ensures worker thread is alive, and starts a fresh batch cleanly.
        self.start_background_loop()
        cfg = self.config_mgr.load()
        chosen_id = preset_id or cfg.default_preset_id
        self._batch_saved_bytes.clear()
        self._once_stop_retried = False
        self.active_top_folder = self.find_partial_resume_folder()
        self.runner.start_new_batch(active_preset_id=chosen_id)
        self._wake_event.set()

    def request_stop(self, hard: bool = False) -> None:
        # [NOTE] Delegates Stop After Current File (hard=False) or Hard Stop (hard=True) to EncodeRunner.
        self.runner.request_stop(hard=hard)

    KEEP_SIDECAR_EXTS = {
        ".jpg", ".jpeg", ".png", ".webp",
        ".txt",
        ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav",
    }

    def list_leftover_nonvideo_folders(self) -> list[str]:
        leftovers: list[str] = []
        if not self.watch_dir.is_dir():
            return leftovers
        for entry in sorted(self.watch_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir() or entry.name.startswith(".") or entry.name in IGNORED_DIRS:
                continue
            has_video = False
            has_other = False
            for f in entry.rglob("*"):
                if not f.is_file() or f.name.startswith("."):
                    continue
                if f.suffix.lower() in VIDEO_EXTENSIONS or any(f.name.lower().endswith(s) for s in (".part", ".tmp")):
                    has_video = True
                    break
                has_other = True
            if not has_video and has_other:
                leftovers.append(entry.name)
        return leftovers

    def process_leftover_sidecars(self, mode: str | None = None) -> tuple[int, int]:
        active_mode = mode or self.config_mgr.load().sidecar_mode
        if active_mode == "leave":
            return 0, 0

        moved_files = 0
        removed_folders = 0
        for rel_folder in self.list_leftover_nonvideo_folders():
            src_root = self.watch_dir / rel_folder
            if not src_root.is_dir():
                continue
            for f in list(src_root.rglob("*")):
                if not f.is_file():
                    continue
                if active_mode == "keep_media_dump_clutter" and f.suffix.lower() in self.KEEP_SIDECAR_EXTS:
                    rel_file = f.relative_to(self.watch_dir)
                    dest = self.runner._unique_destination(self.output_dir / rel_file)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(f), str(dest))
                    moved_files += 1
                else:
                    f.unlink(missing_ok=True)
            shutil.rmtree(src_root, ignore_errors=True)
            removed_folders += 1

        self.scanner.cleanup_empty_folders()
        return moved_files, removed_folders

    def clear_originals(self) -> tuple[int, int]:
        # [NOTE] Deletes archived source files in /watch/_originals; returns (files_deleted, bytes_reclaimed).
        originals_dir = self.watch_dir / "_originals"
        deleted_files = 0
        reclaimed_bytes = 0
        if not originals_dir.exists():
            return 0, 0

        for item in list(originals_dir.iterdir()):
            if item.is_file():
                reclaimed_bytes += item.stat().st_size
                item.unlink(missing_ok=True)
                deleted_files += 1
            elif item.is_dir():
                for sub in item.rglob("*"):
                    if sub.is_file():
                        reclaimed_bytes += sub.stat().st_size
                        deleted_files += 1
                shutil.rmtree(item, ignore_errors=True)

        return deleted_files, reclaimed_bytes

    def get_reclaimable_originals_bytes(self) -> int:
        # [NOTE] Calculates total size of /watch/_originals for the Web GUI "Clear Originals (X GB)" button.
        originals_dir = self.watch_dir / "_originals"
        if not originals_dir.exists():
            return 0
        return sum(f.stat().st_size for f in originals_dir.rglob("*") if f.is_file())

    def find_partial_resume_folder(self) -> str | None:
        # [NOTE] On start, detects any watch/ folder already partially completed in output/ so AVE finishes it first.
        if not self.watch_dir.is_dir() or not self.output_dir.is_dir():
            return None
        for cand in self.scanner.list_candidates():
            parts = cand.relative_to(self.watch_dir).parts
            if len(parts) > 1:
                top = next(iter(parts))
                for base_check in (self.incomplete_dir, self.output_dir):
                    out_sub = base_check / top
                    if out_sub.is_dir() and any(f.is_file() and not f.name.startswith(".") for f in out_sub.rglob("*")):
                        return top
        return None

    def _get_retry_history(self) -> dict[str, int]:
        hist_file = self.config_dir / "retry_history.json"
        if not hist_file.is_file():
            return {}
        try:
            raw = json.loads(hist_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {k: int(v.get("count", 0)) for k, v in raw.items() if isinstance(v, dict)}
        except Exception:
            pass
        return {}

    def list_failed_items(self) -> list[dict[str, object]]:
        failed_dir = self.watch_dir / "_failed"
        items: list[dict[str, object]] = []
        if not failed_dir.is_dir():
            return items
        cfg = self.config_mgr.load()
        max_allowed = 10 if cfg.retry_mode == "loop" else (1 if cfg.retry_mode == "once_stop" else max(1, min(10, cfg.retry_max_count)))
        hist = self._get_retry_history()
        for err_file in sorted(failed_dir.rglob("*.error.txt")):
            content = err_file.read_text(encoding="utf-8", errors="replace")
            video_path = err_file.with_name(err_file.name[:-len(".error.txt")])
            rel_name = video_path.relative_to(failed_dir).as_posix()
            retry_count = hist.get(rel_name, 0)
            for line in content.splitlines():
                if line.startswith("Retry Count:"):
                    try:
                        retry_count = max(retry_count, int(line.split(":", 1)[1].strip()))
                    except ValueError:
                        pass
            is_hard_dead = ("AVE Pre-Encode Probe Failure" in content) or (retry_count > max_allowed) or (not video_path.is_file())
            items.append({
                "name": rel_name,
                "details": content,
                "hard_dead": is_hard_dead,
                "retry_count": retry_count,
                "err_file": err_file,
                "video_path": video_path,
            })
        return items

    def retry_eligible_failed(self, max_prior_retries: int = 1) -> tuple[int, int]:
        # [NOTE] Moves transient failed videos back to watch/<exact subfolder> while excluding Hard Dead files.
        requeued = 0
        skipped_dead = 0
        failed_dir = self.watch_dir / "_failed"
        for item in self.list_failed_items():
            if item["hard_dead"] or int(item["retry_count"]) > max_prior_retries:
                skipped_dead += 1
                continue
            vid: Path = item["video_path"]  # type: ignore[assignment]
            err: Path = item["err_file"]    # type: ignore[assignment]
            rel = vid.relative_to(failed_dir)
            dest = self.watch_dir / rel
            if dest.exists():
                dest = self.runner._unique_destination(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(vid), str(dest))
            err.unlink(missing_ok=True)
            requeued += 1
        return requeued, skipped_dead

    def _loop(self) -> None:
        # [NOTE] Main worker loop: waits in IDLE until triggered, then drains active folders and queue.
        while not self._shutdown_event.is_set():
            self._wake_event.wait(timeout=1.0)
            self._wake_event.clear()

            while self.runner.status.state == EngineState.RUNNING and not self._shutdown_event.is_set():
                if not self.active_top_folder:
                    self.active_top_folder = self.find_partial_resume_folder()
                if self.active_top_folder:
                    remaining_in_active = [
                        p for p in self.scanner.list_candidates()
                        if len(p.relative_to(self.watch_dir).parts) > 1
                        and next(iter(p.relative_to(self.watch_dir).parts)) == self.active_top_folder
                    ]
                    if not remaining_in_active:
                        self.active_top_folder = None

                candidates = self.scanner.list_candidates(priority_top_folder=self.active_top_folder)
                self.runner.status.pending_count = len(candidates)

                next_file = self.scanner.next_ready_file(
                    stability_wait=3.0,
                    priority_top_folder=self.active_top_folder,
                )
                if next_file is None:
                    cfg = self.config_mgr.load()
                    mode = "once_stop" if (cfg.retry_mode == "off" and cfg.auto_retry_failed) else cfg.retry_mode
                    if mode == "loop":
                        requeued, _ = self.retry_eligible_failed(max_prior_retries=10)
                        if requeued > 0:
                            self.runner.status.banner_message = f"Auto-retrying {requeued} transient failure(s) (continuous)."
                            self.runner._save_status()
                            continue
                    elif mode == "count":
                        limit = max(1, min(10, cfg.retry_max_count))
                        requeued, _ = self.retry_eligible_failed(max_prior_retries=limit)
                        if requeued > 0:
                            self.runner.status.banner_message = f"Auto-retrying {requeued} transient failure(s) (max {limit})."
                            self.runner._save_status()
                            continue
                    elif mode == "once_stop":
                        if not getattr(self, "_once_stop_retried", False):
                            requeued, _ = self.retry_eligible_failed(max_prior_retries=1)
                            if requeued > 0:
                                self._once_stop_retried = True
                                self.runner.status.banner_message = f"Retrying {requeued} transient failure(s) once before stopping."
                                self.runner._save_status()
                                continue
                        self._once_stop_retried = False
                    self.active_top_folder = None
                    self.runner._stop_requested = False
                    self.runner._hard_stop_requested = False
                    self.scanner.cleanup_empty_folders()
                    self._promote_completed_folders()
                    self._flush_batch_summaries()
                    self.runner.status.pending_count = 0
                    self.runner.status.state = EngineState.IDLE
                    self.runner._save_status()
                    break

                rel_parts = next_file.relative_to(self.watch_dir).parts
                if len(rel_parts) > 1:
                    self.active_top_folder = next(iter(rel_parts))

                cfg = self.config_mgr.load()
                preset: Preset = self.preset_mgr.get_preset(self.runner.status.active_preset_id)

                try:
                    media = self.analyzer.probe(next_file, self.watch_dir)
                except ProbeError as exc:
                    self._quarantine_unreadable(next_file, preset, str(exc))
                    continue

                plan = self.analyzer.build_plan(media, preset, enable_ram_scratch=cfg.enable_ram_scratch)
                success = self.runner.execute_plan(plan)

                if success and plan.output_path.exists():
                    out_size = plan.output_path.stat().st_size
                    folder_key = plan.output_path.parent
                    self._batch_saved_bytes.setdefault(folder_key, []).append(
                        (plan.output_path.name, media.size_bytes, out_size)
                    )
                    self.process_leftover_sidecars()
                    self._promote_completed_folders()

                if self.runner.status.state in {EngineState.PAUSING, EngineState.STOPPED}:
                    self.runner._stop_requested = False
                    self.runner._hard_stop_requested = False
                    self.runner.status.state = EngineState.STOPPED
                    self.runner._save_status()
                    break

                if cfg.thermal_cooldown_sec > 0 and self.scanner.list_candidates():
                    max_wait = min(120, max(0, cfg.thermal_cooldown_sec))
                    trig_c = max(0, min(105, int(getattr(cfg, "thermal_trigger_temp_c", 0) or 0)))
                    cur_c = self._read_cpu_temp_c()
                    should_cool = (trig_c == 0) or (cur_c is not None and cur_c >= trig_c)
                    if should_cool and max_wait > 0:
                        self.runner.status.state = EngineState.COOLDOWN
                        if trig_c > 0 and cur_c is not None:
                            self.runner.status.banner_message = f"Thermal cooldown: CPU at {cur_c:.0f}°C (target ≤ {trig_c - 10}°C, max {max_wait}s)"
                        self.runner._save_status()
                        deadline = time.monotonic() + max_wait
                        while time.monotonic() < deadline and self.runner.status.state == EngineState.COOLDOWN:
                            if self.runner._stop_requested or self.runner._hard_stop_requested:
                                break
                            if trig_c > 0:
                                now_c = self._read_cpu_temp_c()
                                if now_c is not None and now_c <= (trig_c - 10):
                                    break
                            time.sleep(1.0)
                        if self.runner.status.state == EngineState.COOLDOWN:
                            self.runner.status.state = EngineState.RUNNING

    @staticmethod
    def _read_cpu_temp_c() -> float | None:
        # [NOTE] Reads highest CPU package/zone temperature in °C from sysfs thermal_zone or hwmon.
        readings: list[float] = []
        for pattern in ("/sys/class/thermal/thermal_zone*/temp", "/sys/class/hwmon/hwmon*/temp*_input"):
            base, glob_pat = pattern.rsplit("/", 1)
            p = Path(base)
            if not p.exists():
                continue
            for tf in p.glob(glob_pat):
                try:
                    mc = int(tf.read_text().strip())
                    if 1000 < mc < 130000:
                        readings.append(mc / 1000.0)
                except Exception:
                    continue
        return max(readings) if readings else None

    def _promote_completed_folders(self) -> None:
        # [NOTE] Moves finished folder sets from /data/incomplete -> /data/output once no videos remain in watch/<top>.
        if not self.incomplete_dir.is_dir():
            return
        pending_tops = {
            p.relative_to(self.watch_dir).parts[0]
            for p in self.scanner.list_candidates()
            if len(p.relative_to(self.watch_dir).parts) > 1
        }
        for staged_dir in list(self.incomplete_dir.iterdir()):
            if not staged_dir.is_dir() or staged_dir.name in pending_tops:
                continue
            for src_file in list(staged_dir.rglob("*")):
                if not src_file.is_file():
                    continue
                rel = src_file.relative_to(self.incomplete_dir)
                dest = self.runner._unique_destination(self.output_dir / rel)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src_file), str(dest))
            shutil.rmtree(staged_dir, ignore_errors=True)

    def _quarantine_unreadable(self, bad_file: Path, preset: Preset, reason: str) -> None:
        rel = bad_file.relative_to(self.watch_dir)
        dest = self.runner._unique_destination(self.watch_dir / "_failed" / rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(bad_file), str(dest))
        report = dest.with_suffix(dest.suffix + ".error.txt")
        report.write_text(
            f"AVE Pre-Encode Probe Failure\n"
            f"Timestamp: {datetime.now().isoformat(timespec='seconds')}\n"
            f"Source File: {rel}\n"
            f"Preset: {preset.name}\n"
            f"Reason: {reason}\n",
            encoding="utf-8",
        )
        self.runner.status.failed_count += 1
        self.runner._save_status()

    def _flush_batch_summaries(self) -> None:
        cfg = self.config_mgr.load()
        if not cfg.write_batch_summaries or not self._batch_saved_bytes:
            return

        for folder, entries in self._batch_saved_bytes.items():
            total_in = sum(e[1] for e in entries)
            total_out = sum(e[2] for e in entries)
            saved_mb = max(0.0, (total_in - total_out) / (1024 * 1024))
            lines = [
                f"AVE Batch Summary — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                f"Files Processed: {len(entries)}",
                f"Total Space Saved: {saved_mb:.1f} MB",
                "-" * 50,
            ]
            for name, in_b, out_b in entries:
                lines.append(f"{name}: {in_b / (1024*1024):.1f} MB -> {out_b / (1024*1024):.1f} MB")

            rf = self.config_mgr.config_file.parent / "results.json"
            hist = json.loads(rf.read_text(encoding="utf-8")) if rf.exists() else []
            hist.insert(0, {"ts": datetime.now().strftime("%Y-%m-%d %H:%M"), "folder": folder.name if folder != self.output_dir else "root", "count": len(entries), "saved_mb": round(saved_mb, 1), "details": "\n".join(lines[4:])})
            rf.write_text(json.dumps(hist[:50], indent=2), encoding="utf-8")

        self._batch_saved_bytes.clear()
