# [NOTE] FastAPI Web GUI server for AVE (port 8488) with optional LAN Basic Auth, live telemetry, and presets.

from __future__ import annotations

import base64
import json
import os
import secrets
import shutil
import socket
import urllib.parse
import urllib.request
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from .auth import AuthManager

from .models import Preset
from .worker import BatchWorker

BASE_DIR = Path(os.environ.get("AVE_DATA_DIR", Path.home() / "containers" / "ave"))
TEMPLATES_DIR = Path(__file__).parent / "templates"
auth_mgr = AuthManager(BASE_DIR / "config", "ave", os.environ.get("AVE_WEB_USER", ""), os.environ.get("AVE_WEB_PASSWORD", ""))
BUILD_INFO_FILE = Path("/app/BUILD_INFO")

LANGUAGE_CHOICES = [
    ("all", "All Existing Tracks"),
    ("eng", "English"),
    ("jpn", "Japanese"),
    ("spa", "Spanish"),
    ("fre", "French"),
    ("ger", "German"),
    ("ita", "Italian"),
    ("kor", "Korean"),
    ("chi", "Chinese"),
    ("por", "Portuguese"),
    ("rus", "Russian"),
]

app = FastAPI(title="AVE — Automatic Video Encoder", version="1.0.0-beta")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
worker = BatchWorker(BASE_DIR)


@app.middleware("http")
async def session_auth_guard(request: Request, call_next):
    if not auth_mgr.is_enabled() or request.url.path in {"/login", "/logout"}:
        return await call_next(request)
    if request.session.get("ave_auth") is True:
        return await call_next(request)
    return RedirectResponse(url="/login", status_code=303)


app.add_middleware(SessionMiddleware, secret_key=secrets.token_hex(32), max_age=86400 * 7, same_site="strict")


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
        used_gb = (total_kb - avail_kb) / (1024 * 1024)
        total_gb = total_kb / (1024 * 1024)
        mem_str = f"{used_gb:.1f} / {total_gb:.1f} GB"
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
    boost_str = "N/A"
    try:
        cur_p = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
        base_p = Path("/sys/devices/system/cpu/cpu0/cpufreq/base_frequency")
        if cur_p.is_file() and base_p.is_file():
            cur_khz, base_khz = int(cur_p.read_text().strip()), int(base_p.read_text().strip())
            boost_str = f"Boost ({cur_khz/1e6:.2f}GHz)" if cur_khz > base_khz else f"Base ({cur_khz/1e6:.2f}GHz)"
        elif Path("/sys/devices/system/cpu/cpufreq/boost").is_file():
            boost_str = "Enabled" if Path("/sys/devices/system/cpu/cpufreq/boost").read_text().strip() == "1" else "Off"
    except Exception:
        pass
    throt_str = "N/A"
    throt_p = Path("/sys/devices/system/cpu/cpu0/thermal_throttle/package_throttle_count")
    if throt_p.is_file():
        try:
            throt_str = throt_p.read_text().strip()
        except Exception:
            pass
    disk = shutil.disk_usage(worker.output_dir)
    return {"cpu": f"{cpu_pct}%", "ram": mem_str, "disk_free": f"{disk.free / (1024**3):.1f} GB free", "temp": temp_str, "boost": boost_str, "throttles": throt_str}

def _dashboard_context(request: Request) -> dict[str, object]:
    cfg = worker.config_mgr.load()
    presets = worker.preset_mgr.load_all()
    pending_files = [
        p.relative_to(worker.watch_dir).as_posix()
        for p in worker.scanner.list_candidates(priority_top_folder=worker.active_top_folder)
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
            "github_url": f"https://github.com{issue_title}&body={issue_body}",
        })

    reclaimable_gb = worker.get_reclaimable_originals_bytes() / (1024**3)
    return {
        "request": request,
        "cfg": cfg,
        "status": worker.runner.status,
        "batch_timer": format_hhmmss(worker.runner.status.batch_encode_sec),
        "file_eta": format_hhmmss(worker.runner.status.file_eta_sec),
        "telemetry": get_system_telemetry(),
        "presets": presets,
        "language_choices": LANGUAGE_CHOICES,
        "pending_files": pending_files,
        "failed_reports": failed_reports,
        "batch_results": json.loads((worker.config_mgr.config_file.parent / "results.json").read_text(encoding="utf-8")) if (worker.config_mgr.config_file.parent / "results.json").exists() else [],
        "eligible_failed_count": eligible_failed_count,
        "reclaimable_gb": f"{reclaimable_gb:.2f}",
        "leftover_folders": worker.list_leftover_nonvideo_folders(),
        "hw_accel_available": Path("/dev/dri/renderD128").exists(),
        "auth_enabled": auth_mgr.is_enabled(),
        "auth_user": auth_mgr.current_username(),
    }


@app.post("/api/results/clear")
def clear_results() -> RedirectResponse:
    rf = worker.config_mgr.config_file.parent / "results.json"
    if rf.exists(): rf.unlink()
    return RedirectResponse(url="/", status_code=303)

@app.on_event("startup")
def on_startup() -> None:
    worker.start_background_loop()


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


@app.post("/api/presets/default")
def api_set_default_preset(preset_id: str = Form(...)) -> RedirectResponse:
    worker.config_mgr.set_default_preset(preset_id)
    worker.runner.status.active_preset_id = preset_id
    worker.runner._save_status()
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
    make_default: bool = Form(False),
) -> RedirectResponse:
    height_val = None if max_height == "original" else int(max_height)
    pt_val = int(passthrough_max_mb) if passthrough_max_mb.strip().isdigit() else None

    final_audio = ["all"] if "all" in audio_languages else (audio_languages or ["eng"])
    final_subs = ["all"] if "all" in subtitle_languages else (subtitle_languages or ["eng"])

    new_preset = Preset(
        id="",
        name=name.strip(),
        container=container,  # type: ignore[arg-type]
        max_height=height_val,
        video_codec=video_codec,  # type: ignore[arg-type]
        bit_depth=10 if bit_depth == 10 else 8,
        crf=crf,
        speed_preset=speed_preset if speed_preset in {"slow", "medium", "fast"} else "fast",
        audio_codec=audio_codec,  # type: ignore[arg-type]
        audio_languages=final_audio,
        subtitle_languages=final_subs,
        passthrough_max_mb=pt_val,
        error_cleanup_remux=error_cleanup_remux,
        use_hw_accel=use_hw_accel,
    )
    saved = worker.preset_mgr.save_custom_preset(new_preset)
    if make_default:
        worker.config_mgr.set_default_preset(saved.id)
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/presets/delete")
def api_delete_preset(preset_id: str = Form(...)) -> RedirectResponse:
    worker.preset_mgr.delete_custom_preset(preset_id)
    cfg = worker.config_mgr.load()
    if cfg.default_preset_id == preset_id:
        worker.config_mgr.set_default_preset("builtin_hevc_balanced")
    return RedirectResponse(url="/", status_code=303)


@app.get("/api/presets/export")
def api_export_presets() -> Response:
    raw = worker.preset_mgr.export_json()
    return Response(
        content=raw,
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
    gb = reclaimed / (1024**3)
    worker.runner.status.banner_message = f"Cleared {count} original file(s) ({gb:.2f} GB reclaimed)."
    return RedirectResponse(url="/", status_code=303)


@app.get("/api/check-updates")
def api_check_updates():
    local_sha = BUILD_INFO_FILE.read_text(encoding="utf-8").strip() if BUILD_INFO_FILE.is_file() else ""
    try:
        req = urllib.request.Request("/".join(["https:/", "api.github.com", "repos", "deadlinkuser", "ave", "commits", "main"]), headers={"Accept": "application/vnd.github+json", "User-Agent": "AVE-UpdateCheck"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        remote_sha = str(data.get("sha", ""))[:7]
        lines = str((data.get("commit") or {}).get("message", "")).splitlines(); msg = (lines[0] if lines else "")[:65]
        can_1click = (BASE_DIR / "config" / ".systemd_upgrade_ready").is_file()
        if not local_sha or local_sha == "unknown":
            return JSONResponse({"ok": True, "update_available": True, "can_1click": can_1click, "message": f"Latest GitHub commit: {remote_sha} ({msg})."})
        if local_sha.startswith(remote_sha) or remote_sha.startswith(local_sha):
            return JSONResponse({"ok": True, "update_available": False, "can_1click": can_1click, "message": f"You are up to date ({local_sha})."})
        return JSONResponse({"ok": True, "update_available": True, "can_1click": can_1click, "message": f"Update available: {local_sha} -> {remote_sha} ({msg})."})
    except Exception as exc:
        return JSONResponse({"ok": False, "message": f"Check failed: {exc}"})


@app.post("/api/upgrade")
def api_trigger_upgrade():
    if worker.runner.status.state.value not in {"idle", "stopped"}:
        return JSONResponse({"ok": False, "message": "Please pause or stop the active encode queue before upgrading."}, status_code=409)
    flag = BASE_DIR / "config" / ".upgrade_requested"
    flag.write_text("upgrade\n", encoding="utf-8")
    worker.runner.status.banner_message = "Upgrade started — AVE is backing up config, pulling the latest image, and restarting (~15s)..."
    worker.runner._save_status()
    return JSONResponse({"ok": True, "message": "Upgrade triggered! AVE will restart automatically in ~15 seconds."})


@app.post("/api/failed/retry")
def api_retry_failed() -> RedirectResponse:
    requeued, skipped = worker.retry_eligible_failed(max_prior_retries=1)
    if requeued > 0:
        worker.runner.status.banner_message = f"Re-queued {requeued} transient failure(s) into exact watch/ subfolders ({skipped} hard-dead excluded)."
        worker.trigger_start()
    else:
        worker.runner.status.banner_message = f"No eligible transient failures to retry ({skipped} hard-dead excluded)."
        worker.runner._save_status()
    return RedirectResponse(url="/", status_code=303)

@app.post("/api/sidecars/clean")
def api_clean_sidecars() -> RedirectResponse:
    moved, removed = worker.process_leftover_sidecars(mode="keep_media_dump_clutter")
    worker.runner.status.banner_message = (
        f"Cleaned {removed} finished folder(s) from watch/ ({moved} image/txt/audio file(s) moved to output/)."
    )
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
