# [NOTE] Manages schema-versioned /config/config.json with safe upgrade merging.

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CONFIG_VERSION = 2


@dataclass
class AppConfig:
    # [NOTE] Persistent user settings stored in /config/config.json.
    config_version: int = CONFIG_VERSION
    default_preset_id: str = "builtin_hevc_balanced"
    enable_ram_scratch: bool = False
    thermal_cooldown_sec: int = 0
    thermal_trigger_temp_c: int = 0
    write_batch_summaries: bool = True
    theme: str = "dark"
    sidecar_mode: str = "leave"
    auto_retry_failed: bool = False
    retry_mode: str = "off"
    retry_max_count: int = 1
    quiet_mode: bool = False
    # [NOTE] Option A ("watch", default) vs Option B ("library" external folder).
    source_mode: str = "watch"
    library_source_dir: str = ""
    library_delete_original: bool = False
    # [NOTE] Maps relative watch/library path -> integer priority (1 = highest).
    priority_map: dict[str, int] = field(default_factory=dict)


class ConfigManager:
    # [NOTE] Loads, upgrades, and atomically saves config.json.

    def __init__(self, config_dir: Path) -> None:
        self.config_dir = Path(config_dir)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.config_file = self.config_dir / "config.json"

    def load(self) -> AppConfig:
        defaults = asdict(AppConfig())
        if not self.config_file.exists():
            cfg = AppConfig()
            self.save(cfg)
            return cfg
        try:
            raw: Any = json.loads(self.config_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("config.json must be a JSON object")
            merged = {**defaults, **{k: v for k, v in raw.items() if k in defaults}}
            if not isinstance(merged.get("priority_map"), dict):
                merged["priority_map"] = {}
            merged["config_version"] = CONFIG_VERSION
            cfg = AppConfig(**merged)
            if raw.get("config_version") != CONFIG_VERSION or set(defaults.keys()) - set(raw.keys()):
                self.save(cfg)
            return cfg
        except Exception:
            cfg = AppConfig()
            self.save(cfg)
            return cfg

    def save(self, cfg: AppConfig) -> None:
        tmp_file = self.config_dir / "config.json.tmp"
        payload = asdict(cfg)
        payload["config_version"] = CONFIG_VERSION
        tmp_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(str(tmp_file), str(self.config_file))

    def set_default_preset(self, preset_id: str) -> AppConfig:
        cfg = self.load()
        cfg.default_preset_id = preset_id
        self.save(cfg)
        return cfg
