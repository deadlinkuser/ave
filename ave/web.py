# [NOTE] FastAPI Web GUI server for AVE (port 8488) with auth, live telemetry, and AID Hub APIs.

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .auth import AuthManager
from .models import Preset
from .worker import BatchWorker

BASE_DIR = Path(os.environ.get("AVE_DATA_DIR", Path.home() / "containers" / "ave"))
TEMPLATES_DIR = Path(__file__).parent / "templates"
CONFIG_DIR = BASE_DIR / "config"
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
auth_mgr = AuthManager(CONFIG_DIR, "ave", os.environ.get("AVE_WEB_USER", ""), os.environ.get("AVE_WEB_PASSWORD", ""))
BUILD_INFO_FILE = Path("/app/BUILD_INFO")

LANGUAGE_CHOICES = [
    ("all", "All Existing Tracks"), ("eng", "English"), ("jpn", "Japanese"),
    ("spa", "Spanish"), ("fre", "French"), ("ger", "German"),
    ("ita", "Italian"), ("kor", "Korean"), ("chi", "Chinese"),
    ("por", "Portuguese"), ("rus", "Russian"),
]


def _get_or_create_session_secret() -> str:
    # [NOTE] Persists session signing key in /data/config so restarts do not log users out.
    secret_file = CONFIG_DIR / ".session_secret"
    if secret_file.is_file():
        val = secret_file.read_text(encoding="utf-8").strip()
        if len(val) >= 32:
            return val
    val = secrets.token_hex(32)
    secret_file.write_text(val, encoding="utf-8")
    return val


worker = BatchWorker(BASE_DIR)


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    # [NOTE] Starts background worker on boot and stops active ffmpeg cleanly on SIGTERM (Rule #11).
    worker.start_background_loop()
    yield
    worker._shutdown_event.set()
    worker.request_stop(hard=True)


app = FastAPI(title="AVE — Automatic Video Encoder", version="1.2.0", lifespan=lifespan)
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+)(:\d+)?$",
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

@app.middleware("http")
async def session_auth_guard(request: Request, call_next):
    # [NOTE] Allows public login routes and AID Hub localhost status checks when auth is enabled.
    if not auth_mgr.is_enabled() or request.url.path in {"/login", "/logout", "/api/status"}:
        return await call_next(request)
    if request.session.get("ave_auth") is True:
        return await call_next(request)
    return RedirectResponse(url="/login", status_code=303)


app.add_middleware(
    SessionMiddleware,
    secret_key=_get_or_create_session_secret(),
    max_age=86400 * 7,
    same_site="strict",
)


def format_hhmmss(total_seconds: int) -> str:
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def get_system_telemetry() -> dict[str, str]:
    load_1m, _, _ = os.getloadavg()
    cores = os.cpu_count() or 1
    cpu_pct = min(100, int((load_1m / cores) * 100))
    mem_str = "N/A"
    try:
        meminfo = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, val = line.split(":", 1)
            meminfo[key.strip()] = int(val.strip().split()[0])
        total_kb = meminfo.get("MemTotal", 1)
        avail_kb = meminfo.get("MemAvailable", total_kb)
        mem_str = f"{(total_kb - avail_kb) / (1024**2):.1f} / {total_kb / (1024**2):.1f} GB"
    except Exception:
        pass
    temp_str = "N/A"
    for tz in sorted(Path("/sys/class/thermal").glob("thermal_zone*/temp")) if Path("/sys/class/thermal").exists() else []:
        try:
            mc = int(tz.read_text().strip())
            if 10000 < mc < 130000:
                temp_str = f"{mc / 1000.0:.0f}°C"
                break
        except Exception:
            pass
    disk = shutil.disk_usage(worker.output_dir)
    boost_str, throt_str = "N/A", "N/A"
    try:
        cp, bp = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq"), Path("/sys/devices/system/cpu/cpu0/cpufreq/base_frequency")
        if cp.is_file() and bp.is_file():
            ck, bk = int(cp.read_text().strip()), int(bp.read_text().strip())
            boost_str = f"Boost ({ck/1e6:.2f}GHz)" if ck > bk else f"Base ({ck/1e6:.2f}GHz)"
        tp = Path("/sys/devices/system/cpu/cpu0/thermal_throttle/package_throttle_count")
        if tp.is_file(): throt_str = tp.read_text().strip()
    except Exception: pass
    return {"cpu": f"{cpu_pct}%", "ram": mem_str, "disk_free": f"{disk.free / (1024**3):.1f} GB free", "temp": temp_str, "boost": boost_str, "throttles": throt_str}

def _dashboard_context(request: Request) -> dict[str, object]:
    cfg = worker.config_mgr.load()
    presets = worker.preset_mgr.load_all()
    src_root, is_lib = worker.active_source_root(cfg)
    skip_set = worker._ledger_skip_set(src_root) if is_lib else set()
    pending_files = [
        p.relative_to(src_root).as_posix()
        for p in worker.scanner.list_candidates(
            priority_top_folder=worker.active_top_folder,
            source_root=src_root,
            priority_map=cfg.priority_map,
            skip_rel_paths=skip_set,
        )
    ]
    failed_reports = []
    eligible_failed_count = 0
    for item in worker.list_failed_items():
        content = str(item["details"])
        issue_title = urllib.parse.quote(f"Encode failure: {item['name']}")
        issue_body = urllib.parse.quote(f"```\n{content[:1200]}\n```")
        if not item["hard_dead"]:
            eligible_failed_count += 1
        failed_reports.append({
            "name": item["name"],
            "details": content,
            "hard_dead": item["hard_dead"],
            "github_url": f"https://github.com/deadlinkuser/ave/issues/new?title={issue_title}&body={issue_body}",
        })

    active_preset = worker.preset_mgr.get_preset(worker.runner.status.active_preset_id)
    reclaimable_gb = worker.get_reclaimable_originals_bytes() / (1024**3)
    results_file = CONFIG_DIR / "results.json"
    return {
        "request": request,
        "cfg": cfg,
        "status": worker.runner.status,
        "active_preset_name": active_preset.name,
        "batch_timer": format_hhmmss(worker.runner.status.batch_encode_sec),
        "file_eta": format_hhmmss(worker.runner.status.file_eta_sec),
        "telemetry": get_system_telemetry(),
        "presets": presets,
        "language_choices": LANGUAGE_CHOICES,
        "pending_files": pending_files,
        "priority_tree": worker.build_priority_tree(),
        "failed_reports": failed_reports,
        "batch_results": json.loads(results_file.read_text(encoding="utf-8")) if results_file.exists() else [],
        "eligible_failed_count": eligible_failed_count,
        "reclaimable_gb": f"{reclaimable_gb:.2f}",
        "leftover_folders": worker.list_leftover_nonvideo_folders() if not is_lib else [],
        "hw_accel_available": Path("/dev/dri/renderD128").exists(),
        "auth_enabled": auth_mgr.is_enabled(),
        "auth_user": auth_mgr.current_username(),
        "is_library_mode": is_lib,
        "active_source_path": str(src_root),
    }

@app.get("/api/status")
def api_status():
    # [NOTE] Standardized JSON telemetry endpoint for AID Hub status badges and health checks.
    st = worker.runner.status
    return JSONResponse({
        "app": "ave",
        "version": app.version,
        "state": st.state.value,
        "active_preset_id": st.active_preset_id,
        "current_file": st.current_file,
        "progress_percent": st.progress_percent,
        "pending_count": st.pending_count,
        "completed_count": st.completed_count,
        "failed_count": st.failed_count,
        "quiet_mode": st.quiet_mode,
        "system_throttled": st.system_throttled,
    })


@app.post("/api/quiet")
def api_quiet(enabled: bool = Form(...)):
    # [NOTE] Allows AID Hub or AVE UI to toggle low-CPU/IO Quiet Mode during calls or movie nights.
    cfg = worker.config_mgr.load()
    cfg.quiet_mode = enabled
    worker.config_mgr.save(cfg)
    worker.runner.status.quiet_mode = enabled
    worker.runner.status.banner_message = "Quiet Mode enabled (CPU/IO yielded)." if enabled else "Quiet Mode disabled (normal speed)."
    worker.runner._save_status()
    return JSONResponse({"ok": True, "quiet_mode": enabled})


@app.get("/api/browse")
def api_browse(path: str = "/"):
    # [NOTE] Safe read-only directory browser for Option B External Folder Picker (#3).
    allowed_roots = [Path("/data"), Path("/mnt"), Path("/media")]
    target = Path(path).resolve() if path else Path("/data")
    if not any(target == r or r in target.parents for r in allowed_roots):
        target = Path("/data")
    if not target.is_dir():
        target = Path("/data")
    parent = str(target.parent) if target != Path("/") and any(target.parent == r or r in target.parent.parents for r in allowed_roots) else ""
    dirs = []
    try:
        for entry in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_dir() and not entry.name.startswith(".") and entry.name not in {"_originals", "_failed"}:
                dirs.append({"name": entry.name, "path": str(entry)})
    except PermissionError:
        pass
    return JSONResponse({"current": str(target), "parent": parent, "dirs": dirs})


@app.post("/api/storage")
def api_storage(
    source_mode: str = Form("watch"),
    library_source_dir: str = Form(""),
    library_delete_original: bool = Form(False),
) -> RedirectResponse:
    # [NOTE] Switches between Option A (Standard /watch) and Option B (External Library Folder) (#3).
    cfg = worker.config_mgr.load()
    raw_dir = library_source_dir.strip()
    if source_mode == "library":
        if raw_dir and Path(raw_dir).is_dir():
            cfg.source_mode = "library"
            cfg.library_source_dir = raw_dir
            cfg.library_delete_original = library_delete_original
            worker.runner.status.banner_message = f"Switched to Option B External Folder: {cfg.library_source_dir}"
        else:
            cfg.source_mode = "watch"
            cfg.library_delete_original = False
            worker.runner.status.banner_message = (
                f"Folder '{raw_dir or '(blank)'}' is not visible inside AVE's container yet. "
                f"Mount it first on your host with: ./ave-install.sh --mount \"{raw_dir or '/your/zfs/path'}\" "
                f"then click Browse and select /mnt/library."
            )
    else:
        cfg.source_mode = "watch"
        cfg.library_delete_original = False
        worker.runner.status.banner_message = "Switched to Option A Standard /watch folder mode."
    worker.config_mgr.save(cfg)
    worker.runner._save_status()
    return RedirectResponse(url="/", status_code=303)

@app.post("/api/priority/set")
def api_priority_set(item_key: str = Form(...), priority: int = Form(100)) -> RedirectResponse:
    # [NOTE] Assigns a numbered priority (1-99) to a folder or individual file (#1).
    cfg = worker.config_mgr.load()
    clean_prio = max(1, min(999, int(priority)))
    if clean_prio >= 100:
        cfg.priority_map.pop(item_key, None)
    else:
        cfg.priority_map[item_key] = clean_prio
    worker.config_mgr.save(cfg)
    worker.runner.status.banner_message = f"Updated queue priority for '{item_key}' to #{clean_prio}."
    worker.runner._save_status()
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/priority/reset")
def api_priority_reset() -> RedirectResponse:
    # [NOTE] Clears all custom priority overrides back to default alphabetical order.
    cfg = worker.config_mgr.load()
    cfg.priority_map.clear()
    worker.config_mgr.save(cfg)
    worker.runner.status.banner_message = "Reset all queue priorities to default alphabetical order."
    worker.runner._save_status()
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/presets/select")
def api_select_batch_preset(preset_id: str = Form(...)) -> RedirectResponse:
    # [NOTE] Selects a preset for the active/next batch WITHOUT overwriting the saved default (#2).
    preset = worker.preset_mgr.get_preset(preset_id)
    worker.runner.status.active_preset_id = preset.id
    worker.runner.status.banner_message = f"Selected '{preset.name}' for this batch (default unchanged)."
    worker.runner._save_status()
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/presets/default")
def api_set_default_preset(preset_id: str = Form(...)) -> RedirectResponse:
    worker.config_mgr.set_default_preset(preset_id)
    worker.runner.status.active_preset_id = preset_id
    worker.runner.status.banner_message = "Updated default preset."
    worker.runner._save_status()
    return RedirectResponse(url="/", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, err: str = ""):
    return templates.TemplateResponse(request, "login.html", {"request": request, "err": err})


@app.post("/login")
def login_submit(request: Request, username: str = Form(""), password: str = Form("")):
    if auth_mgr.verify(username, password):
        request.session["ave_auth"] = True
        return RedirectResponse(url="/", status_code=303)
    return RedirectResponse(url="/login?err=Invalid+credentials", status_code=303)


@app.post("/logout")
def logout_submit(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=303)

@app.post("/api/auth/update")
def api_auth_update(request: Request, current_pw: str = Form(""), new_user: str = Form("ave"), new_pw: str = Form("")):
    ok, msg = auth_mgr.update_credentials(current_pw, new_user, new_pw)
    if ok and auth_mgr.is_enabled():
        request.session["ave_auth"] = True
    worker.runner.status.banner_message = msg
    worker.runner._save_status()
    return RedirectResponse(url="/", status_code=303)


@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "index.html", _dashboard_context(request))


@app.get("/partials/live", response_class=HTMLResponse)
def live_partial(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "partials/live.html", _dashboard_context(request))


@app.post("/api/start")
def api_start(preset_id: str | None = Form(default=None)) -> RedirectResponse:
    worker.trigger_start(preset_id=preset_id)
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/stop")
def api_stop(mode: str = Form(default="graceful")) -> RedirectResponse:
    worker.request_stop(hard=(mode == "hard"))
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/results/clear")
def clear_results() -> RedirectResponse:
    rf = CONFIG_DIR / "results.json"
    if rf.exists():
        rf.unlink()
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/presets/create")
def api_create_preset(
    name: str = Form(...),
    container: str = Form("mkv"),
    max_height: str = Form("1080"),
    video_codec: str = Form("hevc"),
    bit_depth: int = Form(10),
    crf: int = Form(22),
    speed_preset: str = Form("fast"),
    audio_codec: str = Form("aac"),
    audio_languages: list[str] = Form(default=["eng"]),
    subtitle_languages: list[str] = Form(default=["eng"]),
    passthrough_max_mb: str = Form(""),
    error_cleanup_remux: bool = Form(False),
    use_hw_accel: bool = Form(False),
    strip_extras: bool = Form(False),
    make_default: bool = Form(False),
) -> RedirectResponse:
    height_val = None if max_height == "original" else int(max_height)
    pt_val = int(passthrough_max_mb) if passthrough_max_mb.strip().isdigit() else None
    final_audio = ["all"] if "all" in audio_languages else (audio_languages or ["eng"])
    final_subs = ["all"] if "all" in subtitle_languages else (subtitle_languages or ["eng"])
    new_preset = Preset(
        id="", name=name.strip(), container=container, max_height=height_val,  # type: ignore[arg-type]
        video_codec=video_codec, bit_depth=10 if bit_depth == 10 else 8, crf=crf,  # type: ignore[arg-type]
        speed_preset=speed_preset if speed_preset in {"slow", "medium", "fast"} else "fast",
        audio_codec=audio_codec, audio_languages=final_audio, subtitle_languages=final_subs,  # type: ignore[arg-type]
        passthrough_max_mb=pt_val, error_cleanup_remux=error_cleanup_remux, use_hw_accel=use_hw_accel, strip_extras=strip_extras,
    )
    saved = worker.preset_mgr.save_custom_preset(new_preset)
    if make_default:
        worker.config_mgr.set_default_preset(saved.id)
    worker.runner.status.active_preset_id = saved.id
    worker.runner._save_status()
    return RedirectResponse(url="/", status_code=303)

@app.post("/api/presets/delete")
def api_delete_preset(preset_id: str = Form(...)) -> RedirectResponse:
    worker.preset_mgr.delete_custom_preset(preset_id)
    cfg = worker.config_mgr.load()
    if cfg.default_preset_id == preset_id:
        worker.config_mgr.set_default_preset("builtin_hevc_balanced")
    if worker.runner.status.active_preset_id == preset_id:
        worker.runner.status.active_preset_id = cfg.default_preset_id
        worker.runner._save_status()
    return RedirectResponse(url="/", status_code=303)


@app.get("/api/presets/export")
def api_export_presets() -> Response:
    return Response(
        content=worker.preset_mgr.export_json(),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="ave-custom-presets.json"'},
    )


@app.post("/api/presets/import")
async def api_import_presets(file: UploadFile = File(...)) -> RedirectResponse:
    raw_bytes = await file.read()
    try:
        count = worker.preset_mgr.import_json(raw_bytes.decode("utf-8"), merge=True)
        worker.runner.status.banner_message = f"Imported {count} custom preset(s) successfully."
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid preset file: {exc}") from exc
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/originals/clear")
def api_clear_originals() -> RedirectResponse:
    if worker.runner.status.state.value not in {"idle", "stopped"}:
        worker.runner.status.banner_message = "Cannot clear originals while a batch is running."
        return RedirectResponse(url="/", status_code=303)
    count, reclaimed = worker.clear_originals()
    worker.runner.status.banner_message = f"Cleared {count} original file(s) ({reclaimed / (1024**3):.2f} GB reclaimed)."
    return RedirectResponse(url="/", status_code=303)


@app.get("/api/check-updates")
def api_check_updates():
    local_sha = BUILD_INFO_FILE.read_text(encoding="utf-8").strip() if BUILD_INFO_FILE.is_file() else ""
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/deadlinkuser/ave/commits/main",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "AVE-UpdateCheck"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        remote_sha = str(data.get("sha", ""))[:7]
        lines = str((data.get("commit") or {}).get("message", "")).splitlines()
        msg = (lines[0] if lines else "")[:65]
        can_1click = (CONFIG_DIR / ".systemd_upgrade_ready").is_file()
        if not local_sha or local_sha == "unknown":
            return JSONResponse({"ok": True, "update_available": True, "can_1click": can_1click, "message": f"Latest commit: {remote_sha} ({msg})."})
        if local_sha.startswith(remote_sha) or remote_sha.startswith(local_sha):
            return JSONResponse({"ok": True, "update_available": False, "can_1click": can_1click, "message": f"You are up to date ({local_sha})."})
        return JSONResponse({"ok": True, "update_available": True, "can_1click": can_1click, "message": f"Update available: {local_sha} -> {remote_sha} ({msg})."})
    except Exception as exc:
        return JSONResponse({"ok": False, "message": f"Check failed: {exc}"})

@app.post("/api/upgrade")
def api_trigger_upgrade():
    if worker.runner.status.state.value not in {"idle", "stopped"}:
        (CONFIG_DIR / ".pending_upgrade").write_text("pending\n", encoding="utf-8")
        worker.request_stop(hard=False)
        worker.runner.status.banner_message = "Soft stop triggered — AVE will automatically upgrade as soon as the current video finishes."
        worker.runner._save_status()
        return JSONResponse({"ok": True, "deferred": True, "message": "Soft stop triggered — AVE will automatically upgrade right after the current file finishes!"})
    (CONFIG_DIR / ".pending_upgrade").unlink(missing_ok=True)
    (CONFIG_DIR / ".upgrade_requested").write_text("upgrade\n", encoding="utf-8")
    worker.runner.status.banner_message = "Upgrade started — AVE is backing up config and restarting (~15s)..."
    worker.runner._save_status()
    return JSONResponse({"ok": True, "message": "Upgrade triggered! AVE will restart automatically in ~15 seconds."})


@app.post("/api/failed/retry")
def api_retry_failed() -> RedirectResponse:
    requeued, skipped = worker.retry_eligible_failed(max_prior_retries=1)
    if requeued > 0:
        worker.runner.status.banner_message = f"Re-queued {requeued} transient failure(s) ({skipped} hard-dead excluded)."
        worker.trigger_start()
    else:
        worker.runner.status.banner_message = f"No eligible transient failures to retry ({skipped} hard-dead excluded)."
        worker.runner._save_status()
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/sidecars/clean")
def api_clean_sidecars() -> RedirectResponse:
    moved, removed = worker.process_leftover_sidecars(mode="keep_media_dump_clutter")
    worker.runner.status.banner_message = f"Cleaned {removed} finished folder(s) ({moved} media/txt file(s) moved)."
    worker.runner._save_status()
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/settings")
def api_update_settings(
    enable_ram_scratch: bool = Form(False),
    thermal_cooldown_sec: int = Form(0),
    thermal_trigger_temp_c: int = Form(0),
    write_batch_summaries: bool = Form(False),
    theme: str = Form("dark"),
    sidecar_mode: str = Form("leave"),
    auto_retry_failed: bool = Form(False),
    retry_mode: str = Form("off"),
    retry_max_count: int = Form(1),
) -> RedirectResponse:
    cfg = worker.config_mgr.load()
    cfg.enable_ram_scratch = enable_ram_scratch
    cfg.thermal_cooldown_sec = max(0, min(120, thermal_cooldown_sec))
    cfg.thermal_trigger_temp_c = 0 if thermal_trigger_temp_c <= 0 else max(50, min(100, thermal_trigger_temp_c))
    cfg.write_batch_summaries = write_batch_summaries
    cfg.theme = "light" if theme == "light" else "dark"
    if sidecar_mode in {"leave", "keep_media_dump_clutter", "dump_all"}:
        cfg.sidecar_mode = sidecar_mode
    cfg.retry_mode = retry_mode if retry_mode in {"off", "loop", "count", "once_stop"} else ("once_stop" if auto_retry_failed else "off")
    cfg.retry_max_count = max(1, min(10, retry_max_count))
    cfg.auto_retry_failed = cfg.retry_mode != "off"
    worker.config_mgr.save(cfg)
    if cfg.sidecar_mode != "leave":
        worker.process_leftover_sidecars(mode=cfg.sidecar_mode)
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/banner/dismiss", response_class=PlainTextResponse)
def api_dismiss_banner() -> str:
    worker.runner.status.banner_message = None
    worker.runner._save_status()
    return ""


def find_available_port(preferred: int = 8488) -> int:
    port = preferred
    while port < preferred + 50:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
        port += 1
    return preferred

