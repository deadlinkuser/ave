# [NOTE] Executes ffmpeg with live telemetry, throttling, stop handling, and post-encode QA.

from __future__ import annotations

import json
import os
import select
import shutil
import subprocess
import threading
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .analyzer import MediaAnalyzer, ProbeError
from .builder import CommandBuilder
from .models import BatchStatus, EncodePlan, EngineState, JobAction


class EncodeRunner:
    # [NOTE] Orchestrates ffmpeg execution, status.json updates, and _originals/_failed routing.

    def __init__(self, watch_dir: Path, output_dir: Path, config_dir: Path) -> None:
        self.watch_dir = Path(watch_dir)
        self.output_dir = Path(output_dir)
        self.config_dir = Path(config_dir)
        self.originals_dir = self.watch_dir / "_originals"
        self.failed_dir = self.watch_dir / "_failed"

        self.originals_dir.mkdir(parents=True, exist_ok=True)
        self.failed_dir.mkdir(parents=True, exist_ok=True)
        self.config_dir.mkdir(parents=True, exist_ok=True)

        self.status_file = self.config_dir / "status.json"
        self.status = BatchStatus()
        self.builder = CommandBuilder()
        self.validator_probe = MediaAnalyzer(output_dir=self.output_dir)

        self._active_proc: subprocess.Popen[str] | None = None
        self._stop_requested: bool = False
        self._hard_stop_requested: bool = False

    def start_new_batch(self, active_preset_id: str, quiet_mode: bool = False) -> None:
        # [NOTE] Resets per-batch HH:MM:SS timer and counters when a fresh batch begins.
        self._stop_requested = False
        self._hard_stop_requested = False
        self.status = BatchStatus(
            state=EngineState.RUNNING,
            active_preset_id=active_preset_id,
            batch_encode_sec=0,
            quiet_mode=quiet_mode,
        )
        self._save_status()

    def request_stop(self, hard: bool = False) -> None:
        # [NOTE] Handles Stop After Current File (hard=False) or Immediate Hard Stop (hard=True).
        self._stop_requested = True
        if hard:
            self._hard_stop_requested = True
            self.status.state = EngineState.STOPPED
            if self._active_proc and self._active_proc.poll() is None:
                try:
                    self._active_proc.terminate()
                except OSError:
                    pass
        else:
            if self.status.state == EngineState.RUNNING:
                self.status.state = EngineState.PAUSING
        self._save_status()
    def execute_plan(
        self,
        plan: EncodePlan,
        force_cpu: bool = False,
        strip_problem_tracks: bool = False,
        library_mode: bool = False,
        library_delete_original: bool = False,
    ) -> bool:
        # [NOTE] Runs ffmpeg subprocess, parses progress into status.json, and handles stops.
        plan.temp_part_path.parent.mkdir(parents=True, exist_ok=True)
        plan.output_path.parent.mkdir(parents=True, exist_ok=True)

        self.status.current_file = str(plan.media.relative_path)
        self.status.current_initial_bytes = plan.media.size_bytes
        self.status.frames_done = 0
        self.status.progress_percent = 0.0
        self.status.fps = 0.0
        self.status.speed_multiplier = 0.0
        self.status.file_elapsed_sec = 0
        self.status.file_eta_sec = 0
        if not self._stop_requested:
            self.status.state = EngineState.RUNNING
        self._save_status()

        if plan.action == JobAction.PASSTHROUGH:
            return self._run_direct_copy(plan, library_mode=library_mode, library_delete_original=library_delete_original)

        cmd = self.builder.build_command(plan, force_cpu=force_cpu, strip_problem_tracks=strip_problem_tracks)
        file_start_mono = time.monotonic()
        batch_sec_before_file = self.status.batch_encode_sec
        last_courtesy_check = 0.0
        last_status_flush = 0.0
        stderr_tail: list[str] = []

        try:
            self._active_proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1
            )
        except Exception as exc:
            self._cleanup_part_file(plan.temp_part_path)
            self.finalize_job(plan, passed=False, error_reason=f"Failed to launch ffmpeg: {exc}", library_mode=library_mode)
            return False

        assert self._active_proc.stdout is not None
        def _drain_err(pipe):
            try:
                for ln in pipe:
                    t = ln.strip()
                    if t:
                        stderr_tail.append(t)
                        if len(stderr_tail) > 25: stderr_tail.pop(0)
            except Exception: pass
        if self._active_proc.stderr:
            threading.Thread(target=_drain_err, args=(self._active_proc.stderr,), daemon=True).start()
        last_progress_mono = time.monotonic()
        last_out_time_us = -1
        last_cpu_ticks = -1
        stalled_reason = ""
        while True:
            ready, _, _ = select.select([self._active_proc.stdout], [], [], 2.0)
            now = time.monotonic()
            elapsed_this_file = int(now - file_start_mono)
            self.status.file_elapsed_sec = elapsed_this_file
            self.status.batch_encode_sec = batch_sec_before_file + elapsed_this_file

            if ready:
                raw_line = self._active_proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.strip()
                if "=" in line:
                    key, val = line.split("=", 1)
                    if key == "out_time_us":
                        try:
                            cur_us = int(val)
                            if cur_us > last_out_time_us:
                                last_out_time_us = cur_us
                                last_progress_mono = now
                        except ValueError:
                            pass
                    elif key == "progress" and val == "end":
                        last_progress_mono = now
                    self._apply_progress_metric(key, val, plan.media.duration_sec)

            if self._active_proc.poll() is None and (self.status.frames_done > 0 or last_out_time_us > 0):
                try:
                    stat_fields = Path(f"/proc/{self._active_proc.pid}/stat").read_text().rsplit(")", 1)[-1].split()
                    cur_ticks = int(stat_fields[11]) + int(stat_fields[12])
                    if cur_ticks > last_cpu_ticks:
                        last_cpu_ticks = cur_ticks
                        last_progress_mono = now
                except Exception:
                    pass

            cold_vaapi = (
                not force_cpu
                and plan.preset.use_hw_accel
                and self.builder.vaapi_available()
                and plan.preset.video_codec in {"hevc", "h264"}
                and self.status.frames_done == 0
            )
            base_limit = 90.0 if (self.status.frames_done == 0 and last_out_time_us <= 0) else 900.0
            limit_sec = base_limit * (2.0 if self.status.system_throttled else 1.0)
            if now - last_progress_mono >= limit_sec and self._active_proc.poll() is None:
                stalled_reason = f"FFmpeg frozen with zero progress for {int(limit_sec)}s"
                try:
                    self._active_proc.kill()
                except Exception:
                    pass
                break

            if now - last_courtesy_check >= 4.0 and self._active_proc.poll() is None:
                self._adjust_system_courtesy(self._active_proc.pid)
                last_courtesy_check = now

            if now - last_status_flush >= 0.5:
                self._save_status()
                last_status_flush = now
        returncode = self._active_proc.wait()
        self._active_proc = None

        sigterm_exit = returncode in (-15, -2, 143, 130, 255) or any(
            "received signal 15" in ln or "received signal 2" in ln for ln in stderr_tail
        )
        if self._hard_stop_requested or sigterm_exit:
            self._cleanup_part_file(plan.temp_part_path)
            self.status.current_file = None
            self.status.state = EngineState.STOPPED
            self._save_status()
            return False

        if returncode != 0 and plan.action == JobAction.REMUX_CLEAN:
            self._cleanup_part_file(plan.temp_part_path)
            return self._run_direct_copy(plan, library_mode=library_mode, library_delete_original=library_delete_original)

        if returncode != 0 and not force_cpu and plan.preset.use_hw_accel and self.builder.vaapi_available():
            self._cleanup_part_file(plan.temp_part_path)
            va_err = stderr_tail[-1] if stderr_tail else f"exit code {returncode}"
            self.status.banner_message = f"VAAPI fallback to CPU for {plan.media.relative_path.name} ({va_err[:90]})"
            return self.execute_plan(
                plan, force_cpu=True, strip_problem_tracks=strip_problem_tracks,
                library_mode=library_mode, library_delete_original=library_delete_original,
            )

        if (returncode != 0 or stalled_reason) and not strip_problem_tracks and (
            plan.copy_subtitle_indices or plan.convert_subtitle_indices or len(plan.selected_audio_indices) > 1
        ):
            self._cleanup_part_file(plan.temp_part_path)
            self.status.banner_message = f"Retrying {plan.media.relative_path.name} without subtitle/extra audio tracks..."
            return self.execute_plan(
                plan, force_cpu=force_cpu, strip_problem_tracks=True,
                library_mode=library_mode, library_delete_original=library_delete_original,
            )

        if returncode != 0 or stalled_reason:
            self._cleanup_part_file(plan.temp_part_path)
            reason = stalled_reason or (" | ".join(stderr_tail) if stderr_tail else f"ffmpeg exited with code {returncode}")
            self.finalize_job(plan, passed=False, error_reason=reason, library_mode=library_mode)
            return False

        passed, qa_message = self.validate_output(plan)
        if not passed:
            self._cleanup_part_file(plan.temp_part_path)
            self.finalize_job(plan, passed=False, error_reason=qa_message, library_mode=library_mode)
            return False

        self.finalize_job(plan, passed=True, library_mode=library_mode, library_delete_original=library_delete_original)
        return True
    @staticmethod
    def _system_diagnostics(preset_hw: bool) -> str:
        import platform
        cpu = next((ln.split(":",1)[1].strip() for ln in Path("/proc/cpuinfo").read_text(errors="ignore").splitlines() if "model name" in ln), "unknown") if Path("/proc/cpuinfo").is_file() else "unknown"
        ram_gb = round(int(next((ln.split()[1] for ln in Path("/proc/meminfo").read_text(errors="ignore").splitlines() if ln.startswith("MemTotal:")), "0")) / 1048576, 1) if Path("/proc/meminfo").is_file() else 0.0
        dri = Path("/dev/dri/renderD128").exists()
        return f"Kernel: {platform.release()} | CPU: {cpu} ({os.cpu_count()}c) | RAM: {ram_gb} GB | VAAPI Device: {dri} | Preset HW Accel: {preset_hw}"

    def validate_output(self, plan: EncodePlan) -> tuple[bool, str]:
        part_path = plan.temp_part_path
        if not part_path.is_file():
            return False, "Encoded temporary output file is missing."
        size_bytes = part_path.stat().st_size
        if size_bytes <= 100 * 1024:
            return False, f"Encoded output is too small ({size_bytes} bytes; minimum 100 KB required)."
        try:
            out_media = self.validator_probe.probe(part_path, part_path.parent)
        except ProbeError as exc:
            return False, f"Output failed ffprobe validation: {exc}"
        if abs(out_media.duration_sec - plan.media.duration_sec) > max(5.0, plan.media.duration_sec * 0.01):
            return False, f"Duration mismatch: source={plan.media.duration_sec:.1f}s vs output={out_media.duration_sec:.1f}s"
        return True, "OK"

    def finalize_job(
        self,
        plan: EncodePlan,
        passed: bool,
        error_reason: str = "",
        library_mode: bool = False,
        library_delete_original: bool = False,
    ) -> None:
        # [NOTE] Promotes verified output and routes source safely for Option A (watch) or Option B (library).
        if passed:
            plan.output_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(plan.temp_part_path), str(plan.output_path))
            if library_mode:
                if library_delete_original and plan.media.source_path.exists():
                    plan.media.source_path.unlink(missing_ok=True)
            else:
                dest_original = self._unique_destination(self.originals_dir / plan.media.relative_path)
                dest_original.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(plan.media.source_path), str(dest_original))
            self.status.completed_count += 1
        else:
            dest_failed = self._unique_destination(self.failed_dir / plan.media.relative_path)
            dest_failed.parent.mkdir(parents=True, exist_ok=True)
            if plan.media.source_path.exists():
                if library_mode:
                    shutil.copy2(str(plan.media.source_path), str(dest_failed))
                else:
                    shutil.move(str(plan.media.source_path), str(dest_failed))
            rel_key = plan.media.relative_path.as_posix()
            attempt_num = self._record_retry_attempt(rel_key)
            stream_dump = self._probe_stream_summary(dest_failed) if dest_failed.is_file() else "(Source missing)"
            report_path = dest_failed.with_suffix(dest_failed.suffix + ".error.txt")
            report_text = (
                f"AVE Encode Failure Report\n"
                f"Timestamp: {datetime.now().isoformat(timespec='seconds')}\n"
                f"Source File: {rel_key}\n"
                f"Origin Path: {plan.media.source_path}\n"
                f"Intended Output: {plan.output_path}\n"
                f"Retry Count: {attempt_num}\n"
                f"Preset: {plan.preset.name} ({plan.preset.id})\n"
                f"Reason: {error_reason}\n{self._system_diagnostics(plan.preset.use_hw_accel)}\n\n--- Stream Inspection (ffprobe) ---\n{stream_dump}\n"
            )
            report_path.write_text(report_text, encoding="utf-8")
            self.status.failed_count += 1

        self.status.current_file = None
        self.status.frames_done = 0
        self.status.progress_percent = 0.0
        self.status.file_eta_sec = 0
        self._save_status()
    def _run_direct_copy(self, plan: EncodePlan, library_mode: bool = False, library_delete_original: bool = False) -> bool:
        try:
            shutil.copy2(str(plan.media.source_path), str(plan.temp_part_path))
        except OSError as exc:
            self._cleanup_part_file(plan.temp_part_path)
            self.finalize_job(plan, passed=False, error_reason=f"Passthrough copy failed: {exc}", library_mode=library_mode)
            return False
        passed, qa_message = self.validate_output(plan)
        if not passed:
            self._cleanup_part_file(plan.temp_part_path)
            self.finalize_job(plan, passed=False, error_reason=qa_message, library_mode=library_mode)
            return False
        self.finalize_job(plan, passed=True, library_mode=library_mode, library_delete_original=library_delete_original)
        return True

    def _apply_progress_metric(self, key: str, val: str, total_duration_sec: float) -> None:
        if key == "frame":
            try:
                cur_frame = int(val)
                self.status.frames_done = max(0, cur_frame)
                if cur_frame > 0 and self.status.fps > 0 and total_duration_sec > 0 and self.status.progress_percent == 0.0:
                    if self.status.file_elapsed_sec > 0:
                        est_media_sec = self.status.file_elapsed_sec * (self.status.fps / 24.0)
                        self.status.progress_percent = round(min(99.9, (est_media_sec / total_duration_sec) * 100.0), 1)
            except ValueError:
                pass
        elif key == "fps":
            try:
                self.status.fps = round(float(val), 1)
            except ValueError:
                pass
        elif key == "speed":
            try:
                self.status.speed_multiplier = round(float(val.rstrip("x").strip()), 2)
            except ValueError:
                pass
        elif key == "out_time_us":
            try:
                encoded_sec = max(0.0, int(val) / 1_000_000.0)
                if total_duration_sec > 0:
                    self.status.progress_percent = round(min(99.9, (encoded_sec / total_duration_sec) * 100.0), 1)
                    if self.status.speed_multiplier > 0:
                        rem_sec = max(0.0, total_duration_sec - encoded_sec)
                        self.status.file_eta_sec = int(rem_sec / self.status.speed_multiplier)
            except ValueError:
                pass
        elif key == "progress" and val == "end":
            self.status.progress_percent = 100.0
            self.status.file_eta_sec = 0

    def _adjust_system_courtesy(self, pid: int) -> None:
        # [NOTE] Yields CPU/IO when Quiet Mode is active OR when external host load spikes.
        try:
            load_1m, _, _ = os.getloadavg()
            cores = os.cpu_count() or 4
            overloaded = self.status.quiet_mode or (load_1m > (cores * 1.15))
            self.status.system_throttled = overloaded
            os.setpriority(os.PRIO_PROCESS, pid, 15 if overloaded else 5)
            if shutil.which("ionice"):
                io_cmd = ["ionice", "-c", "3", "-p", str(pid)] if overloaded else ["ionice", "-c", "2", "-n", "4", "-p", str(pid)]
                subprocess.run(io_cmd, capture_output=True, check=False)
        except OSError:
            pass

    def _probe_stream_summary(self, source_path: Path) -> str:
        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=index,codec_type,codec_name,profile,pix_fmt,channels,sample_rate:stream_tags=language,title",
            "-of", "default=noprint_wrappers=1", str(source_path),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15)
            return (proc.stdout or proc.stderr or "").strip() or "(No stream metadata)"
        except Exception as exc:
            return f"(ffprobe diagnostic failed: {exc})"
    def _record_retry_attempt(self, rel_key: str) -> int:
        hist_file = self.config_dir / "retry_history.json"
        now_ts = time.time()
        try:
            data = json.loads(hist_file.read_text(encoding="utf-8")) if hist_file.exists() else {}
            data = data if isinstance(data, dict) else {}
        except Exception:
            data = {}
        data = {k: v for k, v in data.items() if isinstance(v, dict) and (now_ts - float(v.get("ts", 0))) < 604800}
        new_count = int(data.get(rel_key, {}).get("count", 0)) + 1
        data[rel_key] = {"count": new_count, "ts": now_ts}
        tmp = self.config_dir / "retry_history.json.tmp"
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(hist_file))
        return new_count

    @staticmethod
    def _unique_destination(dest_path: Path) -> Path:
        if not dest_path.exists():
            return dest_path
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return dest_path.with_name(f"{dest_path.stem}_{stamp}{dest_path.suffix}")

    @staticmethod
    def _cleanup_part_file(part_path: Path) -> None:
        try:
            part_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _save_status(self) -> None:
        tmp_status = self.config_dir / "status.json.tmp"
        payload = asdict(self.status)
        payload["state"] = self.status.state.value
        tmp_status.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(str(tmp_status), str(self.status_file))
