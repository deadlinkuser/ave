# [NOTE] Salted PBKDF2-SHA256 credential manager stored in /data/config/auth.json with optional env-var fallback.

from __future__ import annotations

import hashlib
import json
import os
import secrets
from pathlib import Path


class AuthManager:
    def __init__(self, config_dir: Path, default_user: str, env_user: str = "", env_pass: str = "") -> None:
        self.config_dir = Path(config_dir)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.auth_file = self.config_dir / "auth.json"
        self.default_user = default_user
        self.env_user = env_user.strip() or default_user
        self.env_pass = env_pass.strip()

    def _read_file(self) -> dict | None:
        if not self.auth_file.is_file():
            return None
        try:
            data = json.loads(self.auth_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def is_enabled(self) -> bool:
        data = self._read_file()
        if data is not None:
            return bool(data.get("pw_hash"))
        return bool(self.env_pass)

    def current_username(self) -> str:
        data = self._read_file()
        if data is not None and data.get("username"):
            return str(data["username"])
        return self.env_user

    def verify(self, username: str, password: str) -> bool:
        if not self.is_enabled():
            return True
        data = self._read_file()
        if data is not None and data.get("pw_hash"):
            expected_user = str(data.get("username", self.default_user))
            salt = bytes.fromhex(str(data.get("salt", "")))
            digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000).hex()
            return secrets.compare_digest(username, expected_user) and secrets.compare_digest(digest, str(data["pw_hash"]))
        return secrets.compare_digest(username, self.env_user) and secrets.compare_digest(password, self.env_pass)

    def update_credentials(self, current_pw: str, new_user: str, new_pw: str) -> tuple[bool, str]:
        if self.is_enabled() and not self.verify(self.current_username(), current_pw):
            return False, "Current password is incorrect."
        clean_user = new_user.strip() or self.default_user
        clean_pw = new_pw.strip()
        tmp = self.config_dir / "auth.json.tmp"
        if not clean_pw:
            payload = {"username": clean_user, "salt": "", "pw_hash": ""}
            msg = f"Login protection disabled (username saved as '{clean_user}', password cleared)."
        else:
            salt = secrets.token_bytes(16)
            digest = hashlib.pbkdf2_hmac("sha256", clean_pw.encode("utf-8"), salt, 200_000).hex()
            payload = {"username": clean_user, "salt": salt.hex(), "pw_hash": digest}
            msg = f"Login credentials updated for user '{clean_user}'."
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(self.auth_file))
        return True, msg
