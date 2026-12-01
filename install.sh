#!/bin/bash
# Install / update clip-notifier on a SentryUSB Pi. Run as root.
#   sudo ./install.sh            install ffmpeg (if missing) + clip-notifier, start
#   sudo ./install.sh uninstall  stop + remove (state in /mutable is kept;
#                                ffmpeg is left installed)
#
# Set CLIP_NOTIFIER_SKIP_FFMPEG=1 to skip installing ffmpeg (text-only alerts).
#
# Works from a checkout (uses the files next to it) or on its own: when
# clip_notifier.py / clip-notifier.service are not beside it, it downloads
# them from GitHub, so this also works:
#   curl -fsSL https://raw.githubusercontent.com/perpet99/tesla_clip-notifier/main/install.sh | sudo bash
set -euo pipefail

RAW_BASE="${CLIP_NOTIFIER_RAW_BASE:-https://raw.githubusercontent.com/perpet99/tesla_clip-notifier/main}"

if [ "$(id -u)" != 0 ]; then
  echo "run as root: sudo $0 $*" >&2
  exit 1
fi

# Directory holding this script; "." when piped into bash.
src="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || pwd)"
download_dir=""
root_was_ro=0

cleanup () {
  sync
  if [ "$root_was_ro" = 1 ]; then mount / -o remount,ro 2>/dev/null || true; fi
  if [ -n "$download_dir" ]; then rm -rf "$download_dir"; fi
}
trap cleanup EXIT

if [ "${1:-}" != uninstall ] && { [ ! -f "$src/clip_notifier.py" ] || [ ! -f "$src/clip-notifier.service" ]; }; then
  download_dir="$(mktemp -d)"
  echo "downloading clip-notifier from $RAW_BASE"
  for f in clip_notifier.py clip-notifier.service; do
    curl -fsSL --retry 3 "$RAW_BASE/$f" -o "$download_dir/$f"
  done
  python3 -m py_compile "$download_dir/clip_notifier.py"  # refuse a truncated download
  src="$download_dir"
fi

# The SentryUSB root filesystem is normally read-only.
if findmnt -no OPTIONS / | grep -qw ro; then
  root_was_ro=1
  mount / -o remount,rw
fi

if [ "${1:-}" = uninstall ]; then
  systemctl disable --now clip-notifier.service 2>/dev/null || true
  rm -f /etc/systemd/system/clip-notifier.service
  rm -rf /opt/clip-notifier
  systemctl daemon-reload
  echo "clip-notifier removed (state left in /mutable/clip-notifier)"
  exit 0
fi

# ffmpeg makes the photo/video attachments; without it only text is sent,
# so a failed install warns instead of aborting.
if command -v ffmpeg >/dev/null; then
  echo "ffmpeg already installed"
elif [ "${CLIP_NOTIFIER_SKIP_FFMPEG:-0}" = 1 ]; then
  echo "skipping ffmpeg (CLIP_NOTIFIER_SKIP_FFMPEG=1)"
else
  # Show apt's own output: on a fresh SD card ffmpeg pulls 100+ packages
  # (~150 MB), which over a slow link (e.g. an LTE dongle that took the
  # default route) can take many minutes and looked like a hang when the
  # output was hidden.
  route="$(ip route get 1.1.1.1 2>/dev/null | sed -n 's/.* dev \([^ ]*\).*/\1/p' | head -1)"
  echo "==> installing ffmpeg (downloads via ${route:-unknown interface}; can take several minutes)"
  # Wait for (and report) other apt/dpkg runs such as unattended-upgrades
  # instead of failing on the lock.
  apt_opts=(-o DPkg::Lock::Timeout=900 -o Dpkg::Use-Pty=0)
  echo "==> apt-get update"
  if DEBIAN_FRONTEND=noninteractive apt-get "${apt_opts[@]}" update &&
     echo "==> apt-get install ffmpeg" &&
     DEBIAN_FRONTEND=noninteractive apt-get "${apt_opts[@]}" install -y --no-install-recommends ffmpeg; then
    echo "==> ffmpeg installed"
  else
    echo "warning: ffmpeg install failed; only text notifications will work." >&2
    echo "         Retry later with: sudo apt-get install ffmpeg" >&2
  fi
fi

install -d /opt/clip-notifier
install -m 0755 "$src/clip_notifier.py" /opt/clip-notifier/clip_notifier.py
rm -rf /opt/clip-notifier/__pycache__
install -m 0644 "$src/clip-notifier.service" /etc/systemd/system/clip-notifier.service
mkdir -p /mutable/clip-notifier
systemctl daemon-reload
systemctl enable clip-notifier.service
systemctl restart clip-notifier.service
echo "clip-notifier installed; settings: http://<pi>:8091/  logs: journalctl -u clip-notifier -f"
