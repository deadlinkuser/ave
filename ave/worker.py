# [NOTE] Background worker orchestrating scanner -> analyzer -> runner -> cooldown -> summaries.

from __future__ import annotations

import json
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

from .analyzer import MediaAnalyzer, ProbeError
from .config import AppConfig, ConfigManager
from .models import EngineState, Preset
from .presets import PresetManager
from .runner import EncodeRunner
from .scanner import IGNORED_DIRS, VIDEO_EXTENSIONS, QueueScanner


class BatchWorker:
    # [NOTE] Manages batch transcoding in a background thread with generation-locked state transitions.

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

        cfg = self.config_mgr.load()
        self.runner.status.active_preset_id = cfg.default_preset_id
        self.runner.status.quiet_mode = cfg.quiet_mode
        self.preset_mgr.load_all()
        if self.preset_mgr.startup_notice:
            self.runner.status.banner_message = self.preset_mgr.startup_notice

        self._state_lock = threading.Lock()
        self._batch_gen = 0
        self._wake_event = threading.Event()
        self._shutdown_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._batch_saved_bytes: dict[Path, list[tuple[str, int, int]]] = {}
        self.active_top_folder: str | None = None
        self.ledger_file = self.config_dir / "processed_ledger.json"

    def active_source_root(self, cfg: AppConfig | None = None) -> tuple[Path, bool]:
        # [NOTE] Resolves Option A (/watch) vs Option B (external library directory).
        c = cfg or self.config_mgr.load()
        if c.source_mode == "library" and c.library_source_dir.strip():
            lib_path = Path(c.library_source_dir.strip())
            if lib_path.is_dir():
                return lib_path, True
        return self.watch_dir, False

    def start_background_loop(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._shutdown_event.clear()
        self._thread = threading.Thread(target=self._loop, name="ave-batch-worker", daemon=True)
        self._thread.start()
    def trigger_start(self, preset_id: str | None = None) -> None:
        # [NOTE] Generation-locked start prevents stale loop cleanup from clobbering a new Start click (#4).
        self.start_background_loop()
        with self._state_lock:
            self._batch_gen += 1
            cfg = self.config_mgr.load()
            chosen_id = preset_id or self.runner.status.active_preset_id or cfg.default_preset_id
            self._batch_saved_bytes.clear()
            self._once_stop_retried = False
            self.active_top_folder = self.find_partial_resume_folder()
            self.runner.start_new_batch(active_preset_id=chosen_id, quiet_mode=cfg.quiet_mode)
            self._wake_event.set()

    def request_stop(self, hard: bool = False) -> None:
        with self._state_lock:
            self.runner.request_stop(hard=hard)

    def _load_ledger(self) -> dict[str, dict[str, object]]:
        # [NOTE] Reads crash-safe ledger of verified Option B library encodes.
        if not self.ledger_file.is_file():
            return {}
        try:
            raw = json.loads(self.ledger_file.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _record_ledger_entry(self, source_root: Path, src_file: Path, out_file: Path) -> None:
        try:
            st = src_file.stat()
            rel = src_file.relative_to(source_root).as_posix()
            ledger = self._load_ledger()
            ledger[rel] = {
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "output": str(out_file),
                "ts": datetime.now().isoformat(timespec="seconds"),
            }
            tmp = self.config_dir / "processed_ledger.json.tmp"
            tmp.write_text(json.dumps(ledger, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(self.ledger_file))
        except OSError:
            pass

    def _ledger_skip_set(self, source_root: Path) -> set[str]:
        # [NOTE] Returns relative paths already verified in Option B mode whose size+mtime still match.
        ledger = self._load_ledger()
        skip: set[str] = set()
        for rel, meta in ledger.items():
            if not isinstance(meta, dict):
                continue
            cand = source_root / rel
            try:
                if cand.is_file():
                    st = cand.stat()
                    if st.st_size == meta.get("size") and st.st_mtime_ns == meta.get("mtime_ns"):
                        skip.add(rel)
            except OSError:
                continue
        return skip

    def build_priority_tree(self) -> dict[str, object]:
        # [NOTE] Groups current source items by top-level folder and standalone root files for Priority UI (#1).
        cfg = self.config_mgr.load()
        src_root, is_lib = self.active_source_root(cfg)
        skip_set = self._ledger_skip_set(src_root) if is_lib else set()
        candidates = self.scanner.list_candidates(
            priority_top_folder=self.active_top_folder,
            source_root=src_root,
            priority_map=cfg.priority_map,
            skip_rel_paths=skip_set,
        )
        folders: dict[str, dict[str, object]] = {}
        root_files: list[dict[str, object]] = []
        for p in candidates:
            rel = p.relative_to(src_root)
            rel_str = rel.as_posix()
            if len(rel.parts) > 1:
                top = rel.parts[0]
                fkey = f"{top}/"
                entry = folders.setdefault(top, {
                    "name": top, "key": fkey,
                    "priority": cfg.priority_map.get(fkey, 100),
                    "is_active": (top == self.active_top_folder),
                    "files": [],
                })
                entry["files"].append({"name": "/".join(rel.parts[1:]), "key": rel_str, "priority": cfg.priority_map.get(rel_str, 100)})
            else:
                root_files.append({"name": rel_str, "key": rel_str, "priority": cfg.priority_map.get(rel_str, 100)})
        return {"folders": list(folders.values()), "root_files": root_files}
    KEEP_SIDECAR_EXTS = {
        ".jpg", ".jpeg", ".png", ".webp", ".txt",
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
        cfg = self.config_mgr.load()
        if cfg.source_mode == "library":
            return 0, 0
        active_mode = mode or cfg.sidecar_mode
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
                    dest = self.runner._unique_destination(self.output_dir / f.relative_to(self.watch_dir))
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
        originals_dir = self.watch_dir / "_originals"
        if not originals_dir.exists():
            return 0
        return sum(f.stat().st_size for f in originals_dir.rglob("*") if f.is_file())
    def find_partial_resume_folder(self) -> str | None:
        cfg = self.config_mgr.load()
        src_root, is_lib = self.active_source_root(cfg)
        if not src_root.is_dir() or not self.output_dir.is_dir():
            return None
        skip_set = self._ledger_skip_set(src_root) if is_lib else set()
        for cand in self.scanner.list_candidates(source_root=src_root, skip_rel_paths=skip_set):
            parts = cand.relative_to(src_root).parts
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
                "name": rel_name, "details": content, "hard_dead": is_hard_dead,
                "retry_count": retry_count, "err_file": err_file, "video_path": video_path,
            })
        return items

    def retry_eligible_failed(self, max_prior_retries: int = 1) -> tuple[int, int]:
        requeued = 0
        skipped_dead = 0
        failed_dir = self.watch_dir / "_failed"
        for item in self.list_failed_items():
            if item["hard_dead"] or int(item["retry_count"]) > max_prior_retries:
                skipped_dead += 1
                continue
            vid: Path = item["video_path"]  # type: ignore[assignment]
            err: Path = item["err_file"]    # type: ignore[assignment]
            dest = self.watch_dir / vid.relative_to(failed_dir)
            if dest.exists():
                dest = self.runner._unique_destination(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(vid), str(dest))
            err.unlink(missing_ok=True)
            requeued += 1
        return requeued, skipped_dead
    def _loop(self) -> None:
        # [NOTE] Generation-aware main worker loop: never clobbers a newly triggered batch (#4).
        while not self._shutdown_event.is_set():
            self._wake_event.wait(timeout=1.0)
            self._wake_event.clear()

            while self.runner.status.state == EngineState.RUNNING and not self._shutdown_event.is_set():
                with self._state_lock:
                    my_gen = self._batch_gen

                cfg = self.config_mgr.load()
                src_root, is_lib = self.active_source_root(cfg)
                skip_set = self._ledger_skip_set(src_root) if is_lib else set()

                if not self.active_top_folder:
                    self.active_top_folder = self.find_partial_resume_folder()
                if self.active_top_folder:
                    rem = [
                        p for p in self.scanner.list_candidates(source_root=src_root, skip_rel_paths=skip_set)
                        if len(p.relative_to(src_root).parts) > 1 and p.relative_to(src_root).parts[0] == self.active_top_folder
                    ]
                    if not rem:
                        self.active_top_folder = None

                candidates = self.scanner.list_candidates(
                    priority_top_folder=self.active_top_folder,
                    source_root=src_root,
                    priority_map=cfg.priority_map,
                    skip_rel_paths=skip_set,
                )
                self.runner.status.pending_count = len(candidates)

                next_file = self.scanner.next_ready_file(
                    stability_wait=3.0,
                    priority_top_folder=self.active_top_folder,
                    source_root=src_root,
                    priority_map=cfg.priority_map,
                    skip_rel_paths=skip_set,
                )
                if next_file is None:
                    if not is_lib and self._try_auto_retry(cfg):
                        continue
                    self._finish_batch_cleanly(my_gen, is_lib)
                    break

                rel_parts = next_file.relative_to(src_root).parts
                if len(rel_parts) > 1:
                    self.active_top_folder = next_file.relative_to(src_root).parts[0]

                preset: Preset = self.preset_mgr.get_preset(self.runner.status.active_preset_id)
                try:
                    media = self.analyzer.probe(next_file, src_root)
                except ProbeError as exc:
                    self._quarantine_unreadable(next_file, src_root, preset, str(exc), is_lib)
                    continue

                plan = self.analyzer.build_plan(media, preset, enable_ram_scratch=cfg.enable_ram_scratch)
                success = self.runner.execute_plan(
                    plan, library_mode=is_lib, library_delete_original=cfg.library_delete_original,
                )
                if success and plan.output_path.exists():
                    if is_lib:
                        self._record_ledger_entry(src_root, next_file, plan.output_path)
                    out_size = plan.output_path.stat().st_size
                    self._batch_saved_bytes.setdefault(plan.output_path.parent, []).append(
                        (plan.output_path.name, media.size_bytes, out_size)
                    )
                    self.process_leftover_sidecars()
                    self._promote_completed_folders()

                if self.runner.status.state in {EngineState.PAUSING, EngineState.STOPPED}:
                    with self._state_lock:
                        if self._batch_gen == my_gen:
                            self.runner._stop_requested = False
                            self.runner._hard_stop_requested = False
                            self.runner.status.state = EngineState.STOPPED
                            pend_upg = self.config_dir / ".pending_upgrade"
                            if pend_upg.is_file():
                                pend_upg.unlink(missing_ok=True)
                                (self.config_dir / ".upgrade_requested").write_text("upgrade\n", encoding="utf-8")
                                self.runner.status.banner_message = "Current file finished — starting automatic upgrade and restart (~15s)..."
                            self.runner._save_status()
                    break

                self._run_thermal_cooldown(cfg)
    def _finish_batch_cleanly(self, my_gen: int, is_lib: bool) -> None:
        self.active_top_folder = None
        if not is_lib:
            self.scanner.cleanup_empty_folders()
        self._promote_completed_folders()
        self._flush_batch_summaries()
        with self._state_lock:
            if self._batch_gen == my_gen:
                self.runner._stop_requested = False
                self.runner._hard_stop_requested = False
                self.runner.status.pending_count = 0
                self.runner.status.state = EngineState.IDLE
                self.runner._save_status()

    def _try_auto_retry(self, cfg: AppConfig) -> bool:
        mode = "once_stop" if (cfg.retry_mode == "off" and cfg.auto_retry_failed) else cfg.retry_mode
        if mode == "loop":
            requeued, _ = self.retry_eligible_failed(max_prior_retries=10)
        elif mode == "count":
            requeued, _ = self.retry_eligible_failed(max_prior_retries=max(1, min(10, cfg.retry_max_count)))
        elif mode == "once_stop" and not getattr(self, "_once_stop_retried", False):
            requeued, _ = self.retry_eligible_failed(max_prior_retries=1)
            if requeued > 0:
                self._once_stop_retried = True
        else:
            self._once_stop_retried = False
            return False
        if requeued > 0:
            self.runner.status.banner_message = f"Auto-retrying {requeued} transient failure(s)."
            self.runner._save_status()
            return True
        return False

    def _run_thermal_cooldown(self, cfg: AppConfig) -> None:
        if cfg.thermal_cooldown_sec <= 0 or not self.scanner.list_candidates():
            return
        max_wait = min(120, max(0, cfg.thermal_cooldown_sec))
        trig_c = max(0, min(105, int(getattr(cfg, "thermal_trigger_temp_c", 0) or 0)))
        cur_c = self._read_cpu_temp_c()
        if not ((trig_c == 0) or (cur_c is not None and cur_c >= trig_c)) or max_wait <= 0:
            return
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
        readings: list[float] = []
        for pattern in ("/sys/class/thermal/thermal_zone*/temp", "/sys/class/hwmon/hwmon*/temp*_input"):
            base, glob_pat = pattern.rsplit("/", 1)
            p = Path(base)
            if p.exists():
                for tf in p.glob(glob_pat):
                    try:
                        mc = int(tf.read_text().strip())
                        if 1000 < mc < 130000:
                            readings.append(mc / 1000.0)
                    except Exception:
                        continue
        return max(readings) if readings else None
    def _promote_completed_folders(self) -> None:
        if not self.incomplete_dir.is_dir():
            return
        cfg = self.config_mgr.load()
        src_root, is_lib = self.active_source_root(cfg)
        skip_set = self._ledger_skip_set(src_root) if is_lib else set()
        pending_tops = {
            p.relative_to(src_root).parts[0]
            for p in self.scanner.list_candidates(source_root=src_root, skip_rel_paths=skip_set)
            if len(p.relative_to(src_root).parts) > 1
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

    def _quarantine_unreadable(self, bad_file: Path, src_root: Path, preset: Preset, reason: str, is_lib: bool) -> None:
        rel = bad_file.relative_to(src_root)
        dest = self.runner._unique_destination(self.watch_dir / "_failed" / rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if is_lib:
            shutil.copy2(str(bad_file), str(dest))
        else:
            shutil.move(str(bad_file), str(dest))
        report = dest.with_suffix(dest.suffix + ".error.txt")
        report.write_text(
            f"AVE Pre-Encode Probe Failure\n"
            f"Timestamp: {datetime.now().isoformat(timespec='seconds')}\n"
            f"Source File: {rel}\n"
            f"Origin Path: {bad_file}\n"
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
            lines = [f"{name}: {in_b / (1024*1024):.1f} MB -> {out_b / (1024*1024):.1f} MB" for name, in_b, out_b in entries]
            rf = self.config_mgr.config_file.parent / "results.json"
            hist = json.loads(rf.read_text(encoding="utf-8")) if rf.exists() else []
            hist.insert(0, {
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "folder": folder.name if folder != self.output_dir else "root",
                "count": len(entries),
                "saved_mb": round(saved_mb, 1),
                "details": "\n".join(lines),
            })
            rf.write_text(json.dumps(hist[:50], indent=2), encoding="utf-8")
        self._batch_saved_bytes.clear()
