# [NOTE] Discovers video files using priority overrides, natural sort, and stability checks.

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Optional

IGNORED_DIRS = {"_originals", "_failed"}
INCOMPLETE_SUFFIXES = {".part", ".tmp", ".crdownload", ".!qb"}
VIDEO_EXTENSIONS = {
    ".mkv", ".mp4", ".avi", ".mov", ".m4v",
    ".ts", ".m2ts", ".webm", ".wmv", ".flv",
}

_NATURAL_SPLIT_RE = re.compile(r"(\d+)")


class QueueScanner:
    # [NOTE] Scans source directory so active folders and numbered priorities run first.

    def __init__(self, watch_dir: Path) -> None:
        self.watch_dir = Path(watch_dir)
        self.watch_dir.mkdir(parents=True, exist_ok=True)
        (self.watch_dir / "_originals").mkdir(exist_ok=True)
        (self.watch_dir / "_failed").mkdir(exist_ok=True)

    @staticmethod
    def natural_sort_key(rel_path: Path) -> list[object]:
        # [NOTE] Splits path strings into text and integer tokens so 'Ep 2' precedes 'Ep 10'.
        parts = _NATURAL_SPLIT_RE.split(rel_path.as_posix().lower())
        return [int(token) if token.isdigit() else token for token in parts]

    @staticmethod
    def _lookup_priority(rel: Path, priority_map: dict[str, int] | None) -> int:
        # [NOTE] Checks exact file match first, then top-level folder match (default 100).
        if not priority_map:
            return 100
        rel_str = rel.as_posix()
        if rel_str in priority_map:
            return int(priority_map[rel_str])
        if len(rel.parts) > 1:
            folder_key = f"{rel.parts[0]}/"
            if folder_key in priority_map:
                return int(priority_map[folder_key])
        return 100

    def list_candidates(
        self,
        priority_top_folder: str | None = None,
        source_root: Path | None = None,
        priority_map: dict[str, int] | None = None,
        skip_rel_paths: set[str] | None = None,
    ) -> list[Path]:
        # [NOTE] Walks source_root (defaults to /watch) and orders by active folder -> priority -> natural name.
        root_dir = Path(source_root) if source_root else self.watch_dir
        if not root_dir.is_dir():
            return []
        candidates: list[Path] = []
        skip_set = skip_rel_paths or set()
        for root, dirs, files in os.walk(root_dir):
            dirs[:] = [
                d for d in dirs
                if d not in IGNORED_DIRS and not d.startswith(".")
            ]
            root_path = Path(root)
            for filename in files:
                if filename.startswith("."):
                    continue
                file_path = root_path / filename
                lower_name = filename.lower()
                if any(lower_name.endswith(s) for s in INCOMPLETE_SUFFIXES):
                    continue
                if file_path.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                rel_posix = file_path.relative_to(root_dir).as_posix()
                if rel_posix in skip_set:
                    continue
                candidates.append(file_path)

        def _sort_key(p: Path) -> tuple[int, int, list[object]]:
            rel = p.relative_to(root_dir)
            in_active = 0 if (priority_top_folder and len(rel.parts) > 1 and rel.parts[0] == priority_top_folder) else 1
            prio = self._lookup_priority(rel, priority_map)
            return (in_active, prio, self.natural_sort_key(rel))

        candidates.sort(key=_sort_key)
        return candidates

    def is_file_stable(self, file_path: Path, wait_seconds: float = 3.0) -> bool:
        try:
            if not file_path.is_file():
                return False
            first_stat = file_path.stat()
            if first_stat.st_size <= 0:
                return False
            time.sleep(wait_seconds)
            if not file_path.is_file():
                return False
            second_stat = file_path.stat()
            return (
                first_stat.st_size == second_stat.st_size
                and first_stat.st_mtime_ns == second_stat.st_mtime_ns
            )
        except OSError:
            return False

    def next_ready_file(
        self,
        stability_wait: float = 3.0,
        priority_top_folder: str | None = None,
        source_root: Path | None = None,
        priority_map: dict[str, int] | None = None,
        skip_rel_paths: set[str] | None = None,
    ) -> Optional[Path]:
        for candidate in self.list_candidates(
            priority_top_folder=priority_top_folder,
            source_root=source_root,
            priority_map=priority_map,
            skip_rel_paths=skip_rel_paths,
        ):
            if self.is_file_stable(candidate, wait_seconds=stability_wait):
                return candidate
        return None

    def cleanup_empty_folders(self) -> int:
        removed_count = 0
        for root, dirs, files in os.walk(self.watch_dir, topdown=False):
            current = Path(root)
            if current == self.watch_dir:
                continue
            rel_parts = current.relative_to(self.watch_dir).parts
            if not rel_parts or rel_parts[0] in IGNORED_DIRS:
                continue
            visible = [e for e in current.iterdir() if not e.name.startswith(".") and e.name != "Thumbs.db"]
            if not visible:
                try:
                    for hidden in current.iterdir():
                        hidden.unlink(missing_ok=True)
                    current.rmdir()
                    removed_count += 1
                except OSError:
                    pass
        return removed_count
