#!/bin/bash
# Install / update clip-notifier on a SentryUSB Pi. Run as root from this folder.
#   sudo ./install.sh            install + start
#   sudo ./install.sh uninstall  stop + remove (state in /mutable is kept)
set -euo pipefail
cd "$(dirname "$0")"

# The SentryUSB root filesystem is normally read-only.
root_was_ro=0
if findmnt -no OPTIONS / | grep -qw ro; then
  root_was_ro=1
  mount / -o remount,rw
fi
restore_ro () {
  sync
  if [ "$root_was_ro" = 1 ]; then mount / -o remount,ro 2>/dev/null || true; fi
}
trap restore_ro EXIT

if [ "${1:-}" = uninstall ]; then
  systemctl disable --now clip-notifier.service 2>/dev/null || true
  rm -f /etc/systemd/system/clip-notifier.service
  rm -rf /opt/clip-notifier
  systemctl daemon-reload
  echo "clip-notifier removed (state left in /mutable/clip-notifier)"
  exit 0
fi

install -d /opt/clip-notifier
install -m 0755 clip_notifier.py /opt/clip-notifier/clip_notifier.py
install -m 0644 clip-notifier.service /etc/systemd/system/clip-notifier.service
mkdir -p /mutable/clip-notifier
systemctl daemon-reload
systemctl enable clip-notifier.service
systemctl restart clip-notifier.service
echo "clip-notifier installed; logs: journalctl -u clip-notifier -f"
