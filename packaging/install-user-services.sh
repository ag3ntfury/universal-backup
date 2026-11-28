#!/usr/bin/env bash
set -euo pipefail

ENABLE=0
if [[ "${1:-}" == "--enable" ]]; then
    ENABLE=1
elif [[ -n "${1:-}" ]]; then
    echo "Usage: $0 [--enable]" >&2
    exit 2
fi

BIN=""
if [[ -x "$HOME/.local/share/universal-backup/venv/bin/universal-backup" ]]; then
    BIN="$HOME/.local/share/universal-backup/venv/bin/universal-backup"
else
    BIN="$(command -v universal-backup || true)"
fi
if [[ -z "$BIN" || ! -x "$BIN" ]]; then
    echo "universal-backup executable not found. Reinstall the project into its runtime venv first." >&2
    exit 1
fi

TEMPLATE_DIR="$(cd "$(dirname "$0")/systemd" && pwd)"
SERVICE_DIR="$HOME/.config/systemd/user"
mkdir -p "$SERVICE_DIR"

python3 - "$TEMPLATE_DIR" "$BIN" "$SERVICE_DIR" <<'PY'
from pathlib import Path
import sys

template_dir = Path(sys.argv[1])
binary = sys.argv[2]
service_dir = Path(sys.argv[3])
quoted = '"' + binary.replace("\\", "\\\\").replace('"', '\\"') + '"'
for name in ("universal-backup.service", "universal-backup-monitor.service"):
    source = template_dir / (name + ".in")
    text = source.read_text(encoding="utf-8").replace("@UB_BIN@", quoted)
    target = service_dir / name
    target.write_text(text, encoding="utf-8")
    print(f"Installed {target}")
PY

systemctl --user daemon-reload
if (( ENABLE )); then
    systemctl --user enable --now universal-backup-monitor.service universal-backup.service
    echo "Universal Backup monitor and scheduler services enabled."
else
    echo "Services installed but not enabled. Enable them with:"
    echo "  systemctl --user enable --now universal-backup-monitor.service universal-backup.service"
fi
