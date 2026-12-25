#!/usr/bin/env bash
# [NOTE] Standalone lifecycle manager for AVE (--install, --upgrade, --backup, --uninstall).
# Users do NOT need to clone the Git repository—this script pulls the pre-built image directly.

set -euo pipefail
# [NOTE] Keep ~/ave-install.sh synced with latest main during --upgrade
if [[ "${1:-}" == "--upgrade" && -z "${AVE_SELF_SYNCED:-}" ]]; then
  RAW_URL="https://raw.githubusercontent.com/deadlinkuser/ave/main/ave-install.sh"
  if curl -fsSL "$RAW_URL" -o "$HOME/ave-install.sh.tmp" 2>/dev/null && grep -q "AVE" "$HOME/ave-install.sh.tmp"; then
    mv "$HOME/ave-install.sh.tmp" "$HOME/ave-install.sh" && chmod +x "$HOME/ave-install.sh"
    export AVE_SELF_SYNCED=1
    exec "$HOME/ave-install.sh" "$@"
  fi
  rm -f "$HOME/ave-install.sh.tmp"
fi
if [[ "${1:-}" == "--mount" ]]; then
  MNT_SRC="${2:?Usage: ./ave-install.sh --mount /path/to/media}"
  [[ -d "$MNT_SRC" ]] || { echo "[ERROR] Host directory does not exist: $MNT_SRC"; exit 1; }
  QUAD="$HOME/.config/containers/systemd/ave.container"
  [[ -f "$QUAD" ]] || { echo "[ERROR] Quadlet not found at $QUAD (run install first)."; exit 1; }
  sed -i '/^Volume=.*:\/mnt\/library/d' "$QUAD"
  sed -i "/^\[Container\]/a Volume=${MNT_SRC}:/mnt/library:Z" "$QUAD"
  systemctl --user daemon-reload && systemctl --user daemon-reload && systemctl --user restart ave.service
  echo "[OK] Mounted '$MNT_SRC' -> /mnt/library inside AVE and restarted ave.service."
  exit 0
fi

ACTION="${1:---install}"
IMAGE_REF="${AVE_IMAGE:-ghcr.io/deadlinkuser/ave:latest}"
DATA_DIR="${AVE_DATA_DIR:-$HOME/containers/ave}"
BACKUP_DIR="${AVE_BACKUP_DIR:-$HOME/backups/ave}"
QUADLET_FILE="$HOME/.config/containers/systemd/ave.container"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" && pwd)"

# Auto-save standalone script to ~/ave-install.sh when invoked via bash -c "$(curl ...)"
if [[ ! -f "${BASH_SOURCE[0]:-}" && ! -f "$HOME/ave-install.sh" ]]; then
    curl -fsSL "https://raw.githubusercontent.com/deadlinkuser/ave/main/ave-install.sh" -o "$HOME/ave-install.sh" && chmod +x "$HOME/ave-install.sh" || true
fi

detect_runtime() {
    if command -v podman >/dev/null 2>&1; then
        echo "podman"
    elif command -v docker >/dev/null 2>&1; then
        echo "docker"
    else
        echo "[ERROR] Neither Podman nor Docker was found."
        echo "Install Podman (https://podman.io) or Docker first."
        exit 1
    fi
}

fetch_or_build_image() {
    local runtime="$1"
    echo "[AVE] Pulling latest pre-built image ($IMAGE_REF)..."
    if "$runtime" pull "$IMAGE_REF"; then
        "$runtime" tag "$IMAGE_REF" localhost/ave:latest 2>/dev/null || true
        return 0
    fi

    if [[ -f "$SCRIPT_DIR/Containerfile" ]]; then
        echo "[WARN] Could not pull $IMAGE_REF; building locally from $SCRIPT_DIR/Containerfile..."
        local git_sha="unknown"
        if [[ -d "$SCRIPT_DIR/.git" ]]; then
            git_sha="$(git -C "$SCRIPT_DIR" rev-parse --short HEAD 2>/dev/null || echo 'unknown')"
        fi
        "$runtime" build --pull=newer \
            --build-arg GIT_SHA="$git_sha" \
            -t "$IMAGE_REF" \
            -f "$SCRIPT_DIR/Containerfile" "$SCRIPT_DIR"
        "$runtime" tag "$IMAGE_REF" localhost/ave:latest 2>/dev/null || true
        return 0
    fi

    echo "[ERROR] Failed to pull $IMAGE_REF and no local Containerfile was found."
    exit 1
}

backup_config() {
    if [[ ! -d "$DATA_DIR/config" ]]; then
        echo "[AVE] No config directory found at $DATA_DIR/config — nothing to back up."
        return 0
    fi
    mkdir -p "$BACKUP_DIR"
    local stamp archive
    stamp="$(date +%Y-%m-%d_%H%M%S)"
    archive="$BACKUP_DIR/ave-config-$stamp.tar.gz"
    tar -czf "$archive" -C "$DATA_DIR" config
    echo "[AVE] Saved lightweight config backup to: $archive"
}

calc_shm() {
    if [[ -r /proc/meminfo ]]; then
        awk '/MemTotal/ {g=int($2/1024/1024/2); print (g>0?g:2)"g"}' /proc/meminfo
    else
        echo "4g"
    fi
}

case "$ACTION" in
    --backup)
        backup_config
        exit 0
        ;;

    --uninstall)
        RUNTIME="$(detect_runtime)"
        echo "=========================================="
        echo "  AVE — Uninstall Utility                 "
        echo "=========================================="
        read -r -p "Create a final config backup in $BACKUP_DIR before removing? (Y/n): " DO_BAK
        if [[ "${DO_BAK,,}" != "n" && "${DO_BAK,,}" != "no" ]]; then
            backup_config
        fi
        systemctl --user disable --now ave-upgrade.path 2>/dev/null || true
        rm -f "$HOME/.config/systemd/user/ave-upgrade.path" "$HOME/.config/systemd/user/ave-upgrade.service"
        rm -f "$DATA_DIR/config/.systemd_upgrade_ready" "$DATA_DIR/config/.upgrade_requested"
        if [[ -f "$QUADLET_FILE" ]]; then
            systemctl --user stop ave.service 2>/dev/null || true
            systemctl --user disable ave.service 2>/dev/null || true
            rm -f "$QUADLET_FILE"
        fi
        systemctl --user daemon-reload 2>/dev/null || true
        "$RUNTIME" stop ave >/dev/null 2>&1 || true
        "$RUNTIME" rm ave >/dev/null 2>&1 || true
        "$RUNTIME" rmi "$IMAGE_REF" localhost/ave:latest >/dev/null 2>&1 || true
        echo "[AVE] Container and service removed."
        echo "[AVE] Your media and config folders at $DATA_DIR were left untouched."
        exit 0
        ;;

    --upgrade)
        RUNTIME="$(detect_runtime)"
        echo "=========================================="
        echo "  AVE — Upgrade Utility                   "
        echo "=========================================="
        backup_config
        fetch_or_build_image "$RUNTIME"
        if [[ -f "$QUADLET_FILE" ]]; then
            sed -i "s|^Image=.*|Image=$IMAGE_REF|" "$QUADLET_FILE"
            mkdir -p "$HOME/.config/systemd/user"
            cp -f "$SCRIPT_DIR/ave-install.sh" "$HOME/ave-install.sh" 2>/dev/null || true
            chmod +x "$HOME/ave-install.sh" 2>/dev/null || true
            touch "$DATA_DIR/config/.systemd_upgrade_ready"
            cat > "$HOME/.config/systemd/user/ave-upgrade.path" <<UPATH
[Unit]
Description=Watch for AVE 1-click Web UI upgrade requests

[Path]
PathExists=$DATA_DIR/config/.upgrade_requested

[Install]
WantedBy=default.target
UPATH
            cat > "$HOME/.config/systemd/user/ave-upgrade.service" <<USVC
[Unit]
Description=Run AVE host upgrade triggered from Web UI

[Service]
Type=oneshot
ExecStart=/usr/bin/env bash -c 'rm -f "$DATA_DIR/config/.upgrade_requested" && "$HOME/ave-install.sh" --upgrade'
USVC
            systemctl --user daemon-reload
            systemctl --user enable --now ave-upgrade.path
            systemctl --user daemon-reload && systemctl --user restart ave.service
            echo "[AVE] Upgraded and restarted systemd Quadlet service (ave.service)."
        else
            echo "[AVE] Image updated. Re-run ./ave-install.sh to recreate the container with your preferred options."
        fi
        exit 0
        ;;

    --install|*)
        if [[ -f "$QUADLET_FILE" || -d "$DATA_DIR/config" ]]; then
            echo "[AVE] Existing installation detected at $DATA_DIR."
            read -r -p "Switch to --upgrade to back up config and preserve your settings? (Y/n): " USE_UPG
            if [[ "${USE_UPG,,}" != "n" && "${USE_UPG,,}" != "no" ]]; then
                exec "${BASH_SOURCE[0]:-$HOME/ave-install.sh}" --upgrade
            fi
            backup_config
        fi
        RUNTIME="$(detect_runtime)"
        echo "=========================================="
        echo "  AVE — Automatic Video Encoder Installer "
        echo "=========================================="
        echo "[AVE] Runtime detected: $RUNTIME"

        read -r -p "Host data path [$DATA_DIR]: " INPUT_DATA_DIR
        DATA_DIR="${INPUT_DATA_DIR:-$DATA_DIR}"
        DATA_DIR="${DATA_DIR/#\~/$HOME}"
        mkdir -p "$DATA_DIR"/{watch,output,incomplete,config}

        WEB_PORT="8488"
        read -r -p "Web GUI port [$WEB_PORT]: " INPUT_PORT
        WEB_PORT="${INPUT_PORT:-8488}"

        read -r -p "Allow access from other devices on your LAN? (y/N): " ALLOW_LAN
        BIND_IP="127.0.0.1"
        WEB_USER="ave"
        WEB_PASS=""
        if [[ "${ALLOW_LAN,,}" == "y" || "${ALLOW_LAN,,}" == "yes" ]]; then
            BIND_IP="0.0.0.0"
            read -r -p "Set a Web GUI username [ave]: " INPUT_USER
            WEB_USER="${INPUT_USER:-ave}"
            read -r -s -p "Set a Web GUI password (leave blank for none): " WEB_PASS
            echo ""
        fi

        GPU_ENABLED="false"
        if [[ -e /dev/dri/renderD128 ]]; then
            CPU_INFO="$(grep -m1 'model name' /proc/cpuinfo 2>/dev/null || echo 'Unknown CPU')"
            echo ""
            echo "[AVE] GPU render device detected (/dev/dri/renderD128)."
            echo "[AVE] Detected CPU: ${CPU_INFO#*: }"
            echo "[AVE] Note: Intel 8th-Gen+ is recommended for 10-bit HEVC VAAPI; AMD quality varies."
            read -r -p "Enable optional GPU hardware acceleration pass-through? (y/N): " ENABLE_GPU
            if [[ "${ENABLE_GPU,,}" == "y" || "${ENABLE_GPU,,}" == "yes" ]]; then
                GPU_ENABLED="true"
                for grp in render video; do
                    if getent group "$grp" >/dev/null 2>&1 && ! id -nG "$USER" | grep -qw "$grp"; then
                        echo "[WARN] User '$USER' is not in the '$grp' group (required for /dev/dri/renderD128)."
                        echo "       Run: sudo usermod -aG render,video $USER  (then log out and back in)"
                    fi
                done
            fi
        fi

        SHM_GB="$(calc_shm)"
        fetch_or_build_image "$RUNTIME"

        "$RUNTIME" stop ave >/dev/null 2>&1 || true
        "$RUNTIME" rm ave >/dev/null 2>&1 || true

        if [[ "$RUNTIME" == "podman" && "$(uname -s)" == "Linux" ]]; then
            read -r -p "Start AVE automatically on system boot? (Y/n): " AUTO_BOOT
            mkdir -p "$(dirname "$QUADLET_FILE")"
            {
                echo "[Unit]"
                echo "Description=AVE — Automatic Video Encoder"
                echo "After=network-online.target"
                echo ""
                echo "[Container]"
                echo "Image=$IMAGE_REF"
                echo "ContainerName=ave"
                echo "DNS=1.1.1.1"
                echo "DNS=9.9.9.9"
                echo "PublishPort=$BIND_IP:$WEB_PORT:8488"
                echo "Volume=$DATA_DIR:/data:Z"
                echo "ShmSize=$SHM_GB"
                if [[ -n "$WEB_PASS" ]]; then
                    echo "Environment=AVE_WEB_USER=$WEB_USER"
                    echo "Environment=AVE_WEB_PASSWORD=$WEB_PASS"
                fi
                if [[ "$GPU_ENABLED" == "true" ]]; then
                    echo "AddDevice=/dev/dri:/dev/dri"
                    echo "GroupAdd=keep-groups"
                fi
                echo ""
                echo "[Service]"
                echo "Restart=on-failure"
                echo "TimeoutStartSec=120"
                echo "MemoryHigh=75%"
                echo "MemoryMax=85%"
                if [[ "${AUTO_BOOT,,}" != "n" && "${AUTO_BOOT,,}" != "no" ]]; then
                    echo ""
                    echo "[Install]"
                    echo "WantedBy=default.target"
                fi
            } > "$QUADLET_FILE"

            systemctl --user daemon-reload
            systemctl --user daemon-reload && systemctl --user restart ave.service
            if [[ "${AUTO_BOOT,,}" != "n" && "${AUTO_BOOT,,}" != "no" ]]; then
                loginctl enable-linger "$USER" 2>/dev/null || true
                echo "[AVE] Enabled and started ave.service (auto-starts on boot)."
            else
                echo "[AVE] Started ave.service (manual start only; will not auto-start on boot)."
            fi
        else
            RUN_ARGS=(-d --name ave --restart unless-stopped -p "$BIND_IP:$WEB_PORT:8488" -v "$DATA_DIR:/data" --shm-size="$SHM_GB")
            [[ -n "$WEB_PASS" ]] && RUN_ARGS+=(-e "AVE_WEB_USER=$WEB_USER" -e "AVE_WEB_PASSWORD=$WEB_PASS")
            [[ "$GPU_ENABLED" == "true" ]] && RUN_ARGS+=(--device /dev/dri:/dev/dri)
            "$RUNTIME" run "${RUN_ARGS[@]}" "$IMAGE_REF" >/dev/null
        fi

        LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
        echo ""
        echo "=========================================="
        echo "  AVE is ready!                           "
        echo "  This computer: http://127.0.0.1:$WEB_PORT"
        if [[ "$BIND_IP" == "0.0.0.0" && -n "$LAN_IP" ]]; then
            echo "  LAN devices:   http://$LAN_IP:$WEB_PORT"
        else
            echo "  LAN access:    Disabled (localhost only — re-run installer and answer 'y' to enable)"
        fi
        echo "  Watch folder:  $DATA_DIR/watch          "
        echo "  (Use http://, not https://)             "
        echo "=========================================="
        ;;
esac
