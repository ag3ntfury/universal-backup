#!/usr/bin/env bash
set -euo pipefail
systemctl --user disable --now universal-backup-monitor.service universal-backup.service 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/universal-backup-monitor.service" \
      "$HOME/.config/systemd/user/universal-backup.service"
systemctl --user daemon-reload
echo "Universal Backup user services removed. Jobs and backup data were not touched."
