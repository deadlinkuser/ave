# [NOTE] Executes ffmpeg with live progress telemetry, host-load throttling, stop handling, and post-encode QA.

from __future__ import annotations

import json
import os
import shutil
import signal
import select
import subprocess
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .analyzer import MediaAnalyzer, ProbeError
from .builder import CommandBuilder
from .models import BatchStatus, EncodePlan, EngineState, JobAction


class EncodeRunner:
    # [NOTE] Orchestrates job execution, status.json updates, renice/ionice yielding, and _originals/_failed routing.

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

    def start_new_batch(self, active_preset_id: str) -> None:
        # [NOTE] Resets per-batch HH:MM:SS timer and counters when a fresh batch begins from Idle/Stopped.
        self._stop_requested = False
        self._hard_stop_requested = False
        self.status = BatchStatus(
            state=EngineState.RUNNING,
            active_preset_id=active_preset_id,
            batch_encode_sec=0,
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

    def execute_plan(self, plan: EncodePlan, force_cpu: bool = False, strip_problem_tracks: bool = False) -> bool:
        # [NOTE] Runs ffmpeg subprocess, parses -progress pipe:1 into status.json, and handles graceful/hard stops.
        plan.temp_part_path.parent.mkdir(parents=True, exist_ok=True)
        plan.output_path.parent.mkdir(parents=True, exist_ok=True)

        self.status.current_file = str(plan.media.relative_path)
        self.status.current_initial_bytes = plan.media.size_bytes
        self.status.progress_percent = 0.0
        self.status.fps = 0.0
        self.status.speed_multiplier = 0.0
        self.status.file_elapsed_sec = 0
        self.status.file_eta_sec = 0
        if not self._stop_requested:
            self.status.state = EngineState.RUNNING
        self._save_status()

        # [NOTE] Direct passthrough copy (no remux requested).
        if plan.action == JobAction.PASSTHROUGH:
            return self._run_direct_copy(plan)

        cmd = self.builder.build_command(plan, force_cpu=force_cpu, strip_problem_tracks=strip_problem_tracks)
        file_start_mono = time.monotonic()
        batch_sec_before_file = self.status.batch_encode_sec
        last_courtesy_check = 0.0
        last_status_flush = 0.0
        stderr_tail: list[str] = []

        try:
            self._active_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except Exception as exc:
            self._cleanup_part_file(plan.temp_part_path)
            self.finalize_job(plan, passed=False, error_reason=f"Failed to launch ffmpeg: {exc}")
            return False

        # [NOTE] Non-blocking progress loop with 5-minute anti-stall watchdog so corrupt streams never hang forever.
        assert self._active_proc.stdout is not None
        last_progress_mono = time.monotonic()
        last_out_time_us = -1
        last_cpu_ticks = -1
        stalled_reason = ""
        BASE_STALL_SEC = 900.0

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

            # [NOTE] Check /proc/<pid>/stat CPU ticks so heavy 10-bit frames under Courtesy Yield are never false-killed.
            if self._active_proc.poll() is None:
                try:
                    stat_fields = Path(f"/proc/{self._active_proc.pid}/stat").read_text().rsplit(")", 1)[-1].split()
                    cur_ticks = int(stat_fields[11]) + int(stat_fields[12])
                    if cur_ticks > last_cpu_ticks:
                        last_cpu_ticks = cur_ticks
                        last_progress_mono = now
                except Exception:
                    pass
            cold_vaapi = (not force_cpu and plan.preset.use_hw_accel and self.builder.vaapi_available() and plan.preset.video_codec in {"hevc", "h264"} and self.status.frames_done == 0)
            base_limit = 120.0 if cold_vaapi else BASE_STALL_SEC
            limit_sec = base_limit * (2.0 if self.status.system_throttled else 1.0)
            if now - last_progress_mono >= limit_sec and self._active_proc.poll() is None:
                stalled_reason = f"FFmpeg frozen with zero CPU/frame progress for {int(limit_sec)}s (cold hang/deadlock)"
                try:
                    self._active_proc.kill()
                except Exception:
                    pass
                break

            # [NOTE] Periodically adjust CPU/IO niceness if external host load spikes.
            if now - last_courtesy_check >= 4.0 and self._active_proc.poll() is None:
                self._adjust_system_courtesy(self._active_proc.pid)
                last_courtesy_check = now

            # [NOTE] Flush status.json every ~0.5s to avoid unnecessary disk writes while keeping UI snappy.
            if now - last_status_flush >= 0.5:
                self._save_status()
                last_status_flush = now

        returncode = self._active_proc.wait()
        if self._active_proc.stderr:
            stderr_output = self._active_proc.stderr.read().strip()
            if stderr_output:
                stderr_tail = stderr_output.splitlines()[-25:]
        self._active_proc = None

        # [NOTE] Hard stop or external container SIGTERM/SIGINT: discard .part and leave source untouched.
        sigterm_exit = returncode in (-15, -2, 143, 130, 255) or any(
            "received signal 15" in ln or "received signal 2" in ln for ln in stderr_tail
        )
        if self._hard_stop_requested or sigterm_exit:
            self._cleanup_part_file(plan.temp_part_path)
            self.status.current_file = None
            self.status.state = EngineState.STOPPED
            self._save_status()
            return False

        # [NOTE] If error-cleanup remux failed on a passthrough file, fall back to direct copy per v1.0 spec.
        if returncode != 0 and plan.action == JobAction.REMUX_CLEAN:
            self._cleanup_part_file(plan.temp_part_path)
            return self._run_direct_copy(plan)

        if returncode != 0 and not force_cpu and plan.preset.use_hw_accel and self.builder.vaapi_available():
            self._cleanup_part_file(plan.temp_part_path)
            va_err = stderr_tail[-1] if stderr_tail else f"exit code {returncode}"
            self.status.banner_message = f"VAAPI fallback to CPU for {plan.media.relative_path.name} ({va_err[:90]})"
            return self.execute_plan(plan, force_cpu=True, strip_problem_tracks=strip_problem_tracks)

        if (returncode != 0 or stalled_reason) and not strip_problem_tracks and (
            plan.copy_subtitle_indices or plan.convert_subtitle_indices or len(plan.selected_audio_indices) > 1
        ):
            self._cleanup_part_file(plan.temp_part_path)
            self.status.banner_message = f"Retrying {plan.media.relative_path.name} without subtitle/extra audio tracks..."
            return self.execute_plan(plan, force_cpu=force_cpu, strip_problem_tracks=True)

        if returncode != 0 or stalled_reason:
            self._cleanup_part_file(plan.temp_part_path)
            reason = stalled_reason or (" | ".join(stderr_tail) if stderr_tail else f"ffmpeg exited with code {returncode}")
            self.finalize_job(plan, passed=False, error_reason=reason)
            return False

        # [NOTE] Post-encode QA validation (>100 KB, valid video stream, duration within 2s).
        passed, qa_message = self.validate_output(plan)
        if not passed:
            self._cleanup_part_file(plan.temp_part_path)
            self.finalize_job(plan, passed=False, error_reason=qa_message)
            return False

        self.finalize_job(plan, passed=True)
        return True

    def validate_output(self, plan: EncodePlan) -> tuple[bool, str]:
        # [NOTE] Verifies output > 100 KB, valid video stream exists, and duration matches source within 2 seconds.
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

        duration_diff = abs(out_media.duration_sec - plan.media.duration_sec)
        if duration_diff > 2.0:
            return (
                False,
                f"Duration mismatch: source={plan.media.duration_sec:.1f}s vs output={out_media.duration_sec:.1f}s",
            )

        return True, "OK"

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

    def finalize_job(self, plan: EncodePlan, passed: bool, error_reason: str = "") -> None:
        # [NOTE] Moves temp .part file to final output and routes source to /watch/_originals or /watch/_failed.
        if passed:
            plan.output_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(plan.temp_part_path), str(plan.output_path))

            dest_original = self._unique_destination(self.originals_dir / plan.media.relative_path)
            dest_original.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(plan.media.source_path), str(dest_original))

            self.status.completed_count += 1
        else:
            dest_failed = self._unique_destination(self.failed_dir / plan.media.relative_path)
            dest_failed.parent.mkdir(parents=True, exist_ok=True)
            if plan.media.source_path.exists():
                shutil.move(str(plan.media.source_path), str(dest_failed))

            rel_key = plan.media.relative_path.as_posix()
            attempt_num = self._record_retry_attempt(rel_key)
            stream_dump = self._probe_stream_summary(dest_failed) if dest_failed.is_file() else "(Source missing)"
            report_path = dest_failed.with_suffix(dest_failed.suffix + ".error.txt")
            report_text = (
                f"AVE Encode Failure Report\n"
                f"Timestamp: {datetime.now().isoformat(timespec='seconds')}\n"
                f"Source File: {rel_key}\n"
                f"Retry Count: {attempt_num}\n"
                f"Preset: {plan.preset.name} ({plan.preset.id})\n"
                f"Reason: {error_reason}\n\n--- Stream Inspection (ffprobe) ---\n{stream_dump}\n"
            )
            report_path.write_text(report_text, encoding="utf-8")
            self.status.failed_count += 1

        self.status.current_file = None
        self.status.progress_percent = 0.0
        self.status.file_eta_sec = 0
        self._save_status()

    def _run_direct_copy(self, plan: EncodePlan) -> bool:
        # [NOTE] Performs atomic file copy into .part path followed by standard QA validation.
        try:
            shutil.copy2(str(plan.media.source_path), str(plan.temp_part_path))
        except OSError as exc:
            self._cleanup_part_file(plan.temp_part_path)
            self.finalize_job(plan, passed=False, error_reason=f"Passthrough copy failed: {exc}")
            return False

        passed, qa_message = self.validate_output(plan)
        if not passed:
            self._cleanup_part_file(plan.temp_part_path)
            self.finalize_job(plan, passed=False, error_reason=qa_message)
            return False

        self.finalize_job(plan, passed=True)
        return True

    def _apply_progress_metric(self, key: str, val: str, total_duration_sec: float) -> None:
        # [NOTE] Updates progress %, fps, speed multiplier, and ETA from ffmpeg -progress key=value lines.
        if key == "frame":
            try:
                cur_frame = int(val)
                if cur_frame > 0 and self.status.fps > 0 and total_duration_sec > 0 and self.status.progress_percent == 0.0:
                    est_sec = cur_frame / max(self.status.fps, 1.0)
                    # Only used as fallback before out_time_us arrives
                    if self.status.file_elapsed_sec > 0:
                        est_media_sec = self.status.file_elapsed_sec * (self.status.fps / 24.0)
                        pct = min(99.9, (est_media_sec / total_duration_sec) * 100.0)
                        self.status.progress_percent = round(pct, 1)
            except ValueError:
                pass
        elif key == "fps":
            try:
                self.status.fps = round(float(val), 1)
            except ValueError:
                pass
        elif key == "speed":
            cleaned = val.rstrip("x").strip()
            try:
                self.status.speed_multiplier = round(float(cleaned), 2)
            except ValueError:
                pass
        elif key == "out_time_us":
            try:
                encoded_sec = max(0.0, int(val) / 1_000_000.0)
                if total_duration_sec > 0:
                    pct = min(99.9, (encoded_sec / total_duration_sec) * 100.0)
                    self.status.progress_percent = round(pct, 1)
                    if self.status.speed_multiplier > 0:
                        remaining_media_sec = max(0.0, total_duration_sec - encoded_sec)
                        self.status.file_eta_sec = int(remaining_media_sec / self.status.speed_multiplier)
            except ValueError:
                pass
        elif key == "progress" and val == "end":
            self.status.progress_percent = 100.0
            self.status.file_eta_sec = 0

    def _adjust_system_courtesy(self, pid: int) -> None:
        # [NOTE] Yields CPU/IO only when external host load spikes above AVE's own threads, and restores cleanly.
        try:
            load_1m, _, _ = os.getloadavg()
            cores = os.cpu_count() or 4
            # [NOTE] Threshold > 1.15x cores avoids self-throttling from ffmpeg's own runnable threads.
            overloaded = load_1m > (cores * 1.15)
            self.status.system_throttled = overloaded

            target_nice = 15 if overloaded else 5
            os.setpriority(os.PRIO_PROCESS, pid, target_nice)

            if shutil.which("ionice"):
                io_cmd = ["ionice", "-c", "3", "-p", str(pid)] if overloaded else ["ionice", "-c", "2", "-n", "4", "-p", str(pid)]
                subprocess.run(io_cmd, capture_output=True, check=False)
        except OSError:
            pass

    @staticmethod
    def _unique_destination(dest_path: Path) -> Path:
        # [NOTE] Appends a timestamp suffix if a file with the same name already exists in _originals or _failed.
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
        # [NOTE] Atomically writes status.json so the FastAPI/HTMX frontend never reads partial telemetry.
        tmp_status = self.config_dir / "status.json.tmp"
        payload = asdict(self.status)
        payload["state"] = self.status.state.value
        tmp_status.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(str(tmp_status), str(self.status_file))

