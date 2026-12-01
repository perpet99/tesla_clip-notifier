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
#
# Downloads are pinned to the latest commit of main (looked up through the
# GitHub API), which also sidesteps raw.githubusercontent.com caching an
# old "main". The commit goes into /opt/clip-notifier/VERSION, and the
# service reports it in its notifications. CLIP_NOTIFIER_RAW_BASE
# overrides the download location (e.g. a specific commit).
set -euo pipefail

REPO="${CLIP_NOTIFIER_REPO:-perpet99/tesla_clip-notifier}"
RAW_BASE="${CLIP_NOTIFIER_RAW_BASE:-}"
version=""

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
  if [ -z "$RAW_BASE" ]; then
    sha="$(curl -fsSL --max-time 15 "https://api.github.com/repos/$REPO/commits/main" 2>/dev/null \
           | grep -m1 -o '"sha": *"[0-9a-f]\{40\}"' | grep -o '[0-9a-f]\{40\}' || true)"
    if [ -n "$sha" ]; then
      RAW_BASE="https://raw.githubusercontent.com/$REPO/$sha"
      version="${sha:0:7}"
    else
      echo "note: could not look up the latest commit; using main (may be a cached older copy)"
      RAW_BASE="https://raw.githubusercontent.com/$REPO/main"
      version="main"
    fi
  else
    version="$(basename "$RAW_BASE")"
    if [[ "$version" =~ ^[0-9a-f]{7,40}$ ]]; then version="${version:0:7}"; fi
  fi
  echo "downloading clip-notifier $version from $RAW_BASE"
  for f in clip_notifier.py clip-notifier.service; do
    curl -fsSL --retry 3 "$RAW_BASE/$f" -o "$download_dir/$f"
  done
  python3 -m py_compile "$download_dir/clip_notifier.py"  # refuse a truncated download
  src="$download_dir"
elif [ "${1:-}" != uninstall ]; then
  # Installing from a checkout next to this script.
  version="$(git -C "$src" rev-parse --short=7 HEAD 2>/dev/null || true)"
  if [ -n "$version" ] && [ -n "$(git -C "$src" status --porcelain 2>/dev/null)" ]; then
    version="$version-modified"
  fi
  version="${version:-local}"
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
printf '%s\n' "$version" > /opt/clip-notifier/VERSION
rm -rf /opt/clip-notifier/__pycache__
install -m 0644 "$src/clip-notifier.service" /etc/systemd/system/clip-notifier.service
mkdir -p /mutable/clip-notifier
systemctl daemon-reload
systemctl enable clip-notifier.service
systemctl restart clip-notifier.service

# Tell the user where the settings page is, once the service answers.
port=8091
if [ -f /mutable/clip-notifier/env ]; then
  p="$(sed -n 's/^[[:space:]]*CLIP_NOTIFIER_WEB_PORT=//p' /mutable/clip-notifier/env | tail -1)"
  [ -n "$p" ] && port="$p"
fi
up=0
for _ in $(seq 1 20); do
  if curl -s -o /dev/null --max-time 2 "http://127.0.0.1:$port/api/status"; then up=1; break; fi
  sleep 1
done

echo
echo "==> clip-notifier $version installed"
if [ "$up" = 1 ]; then
  echo "    Settings page:"
  echo "      http://$(hostname).local:$port/"
  ip -4 -o addr show scope global 2>/dev/null | while read -r _ dev _ cidr _; do
    echo "      http://${cidr%/*}:$port/   ($dev)"
  done
  echo "    Enter the Iris webhook URL there and press Save, then use the test buttons."
else
  echo "    warning: the service is not answering on port $port yet." >&2
  echo "    Check: systemctl status clip-notifier; journalctl -u clip-notifier -n 50" >&2
fi
echo "    Logs: journalctl -u clip-notifier -f"
