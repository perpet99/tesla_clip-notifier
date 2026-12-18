#!/usr/bin/env python3
"""clip-notifier: push a notification within ~1 minute of the car adding a
new SentryClips / SavedClips event folder.

Standalone service; it does not touch SentryUSB's own code or state.

How it sees new events without snapshots
----------------------------------------
The USB mass-storage gadget writes the car's data straight into
/backingfiles/cam_disk.bin through the normal file write path, so a plain
read() of that same file goes through the same page cache and sees what the
car wrote. This program parses the MBR and the exFAT / FAT32 structures
itself and only ever *reads* the image. It never mounts it: even a read-only
kernel mount caches FAT metadata (stale listings) and puts a second
filesystem driver on a disk the car owns.

The car may be halfway through updating a directory when we read it, so a
scan can fail or come back partial. A failed scan is skipped, and a name
that vanishes for one scan is not forgotten, so it cannot fire twice.

Usage
-----
  clip_notifier.py run                 # the service loop + settings page
                                       # (http://<pi>:8091/)
  clip_notifier.py ls  [PATH]          # list a directory inside the image
  clip_notifier.py cat PATH            # print a (small) file inside the image
  clip_notifier.py scan                # print current event folders
  clip_notifier.py test-notify         # send one test notification

Standard library only (python3 is already a SentryUSB dependency).
"""

import argparse
import base64
import datetime
import http.server
import json
import os
import queue
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_IMAGE = "/backingfiles/cam_disk.bin"
DEFAULT_STATE = "/mutable/clip-notifier/state.json"
CONF_PATHS = ("/root/sentryusb.conf", "/boot/firmware/sentryusb.conf", "/boot/sentryusb.conf")
EVENT_DIRS = ("SentryClips", "SavedClips")
EVENT_NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$")

def _installed_version():
    """Commit written by install.sh next to this file ("unknown" otherwise)."""
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"


VERSION = _installed_version()

MAX_DIR_BYTES = 8 * 1024 * 1024     # guards against corrupt / looping chains
MAX_FILE_BYTES = 64 * 1024


LOG_DIR = None                       # set by `run`: one file per day for the log page
LOG_FILE_MAX = 2 * 1024 * 1024       # per day; /mutable is small
_log_lock = threading.Lock()


def log(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    if not LOG_DIR:
        return
    path = os.path.join(LOG_DIR, time.strftime("%Y-%m-%d") + ".log")
    with _log_lock:
        try:
            if os.path.exists(path) and os.path.getsize(path) > LOG_FILE_MAX:
                return
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


class FsError(Exception):
    pass


# --------------------------------------------------------------------------
# Raw, read-only image access
# --------------------------------------------------------------------------

class Image:
    def __init__(self, path):
        self.path = path
        self.fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))

    def close(self):
        os.close(self.fd)

    def read(self, offset, length):
        if hasattr(os, "pread"):
            data = os.pread(self.fd, length, offset)
        else:  # Windows, for local testing only
            os.lseek(self.fd, offset, os.SEEK_SET)
            data = os.read(self.fd, length)
        if len(data) != length:
            raise FsError("short read at %d (%d of %d bytes)" % (offset, len(data), length))
        return data


def partition_offset(img):
    """Byte offset of the CAM filesystem: partition 1 of the MBR, or 0 when
    the image has no partition table."""
    sector0 = img.read(0, 512)
    if sector0[3:11] == b"EXFAT   " or sector0[82:90] == b"FAT32   ":
        return 0
    if sector0[510:512] != b"\x55\xaa":
        raise FsError("no MBR signature")
    for i in range(4):
        entry = sector0[446 + 16 * i: 446 + 16 * (i + 1)]
        ptype = entry[4]
        lba = struct.unpack_from("<I", entry, 8)[0]
        if ptype != 0 and lba != 0:
            return lba * 512
    raise FsError("MBR has no partition")


class Entry:
    __slots__ = ("name", "is_dir", "first_cluster", "size", "contiguous")

    def __init__(self, name, is_dir, first_cluster, size, contiguous=False):
        self.name = name
        self.is_dir = is_dir
        self.first_cluster = first_cluster
        self.size = size
        self.contiguous = contiguous


class CamFs:
    """Common path walking; subclasses implement root/list_dir/read_entry."""

    def list_path(self, path):
        entries = self.root_entries()
        for part in [p for p in path.replace("\\", "/").split("/") if p]:
            match = next((e for e in entries if e.name.lower() == part.lower()), None)
            if match is None:
                raise FileNotFoundError(path)
            if not match.is_dir:
                raise NotADirectoryError(path)
            entries = self.list_dir(match)
        return entries

    def lookup(self, path):
        parts = [p for p in path.replace("\\", "/").split("/") if p]
        if not parts:
            raise FsError("empty path")
        parent = self.list_path("/".join(parts[:-1]))
        match = next((e for e in parent if e.name.lower() == parts[-1].lower()), None)
        if match is None:
            raise FileNotFoundError(path)
        return match

    def read_file(self, path, limit=MAX_FILE_BYTES):
        entry = self.lookup(path)
        if entry.is_dir:
            raise IsADirectoryError(path)
        if entry.size > limit:
            raise FsError("%s is larger than %d bytes" % (path, limit))
        if entry.size == 0 or entry.first_cluster == 0:
            return b""
        return self.read_clusters(entry.first_cluster, entry.size, entry.contiguous)[:entry.size]

    def copy_file(self, path, dest, chunk=4 * 1024 * 1024):
        """Stream a (large) file out of the image into `dest`; returns bytes."""
        entry = self.lookup(path)
        if entry.is_dir:
            raise IsADirectoryError(path)
        remaining = entry.size
        with open(dest, "wb") as out:
            if remaining == 0 or entry.first_cluster == 0:
                return 0
            for offset, length in self._runs(entry):
                while length > 0 and remaining > 0:
                    n = min(chunk, length, remaining)
                    out.write(self.img.read(offset, n))
                    offset += n
                    length -= n
                    remaining -= n
                if remaining <= 0:
                    break
        if remaining > 0:
            raise FsError("cluster chain shorter than file size for %s" % path)
        return entry.size

    def _runs(self, entry):
        """(offset, length) byte runs of a file, merging adjacent clusters."""
        if entry.contiguous:
            n = -(-entry.size // self.cluster_size)
            yield self.cluster_offset(entry.first_cluster), n * self.cluster_size
            return
        start = prev = entry.first_cluster
        count = 1
        seen = {start}
        limit = -(-entry.size // self.cluster_size)
        while count < limit:
            nxt = self.fat_next(prev)
            if nxt is None:
                break
            if nxt in seen:
                raise FsError("cluster loop at %d" % nxt)
            seen.add(nxt)
            if nxt != prev + 1:
                yield self.cluster_offset(start), (prev - start + 1) * self.cluster_size
                start = nxt
            prev = nxt
            count += 1
        yield self.cluster_offset(start), (prev - start + 1) * self.cluster_size

    # Shared cluster-chain reader --------------------------------------
    def read_clusters(self, first, length_hint, contiguous):
        """Read a cluster run. `length_hint` (bytes) bounds contiguous runs;
        FAT chains are followed until the end marker."""
        out = bytearray()
        if contiguous:
            n = max(1, -(-length_hint // self.cluster_size))
            return self.img.read(self.cluster_offset(first), n * self.cluster_size)
        cluster = first
        seen = set()
        while True:
            if cluster < 2 or cluster in seen:
                raise FsError("bad cluster chain at %d" % cluster)
            seen.add(cluster)
            out += self.img.read(self.cluster_offset(cluster), self.cluster_size)
            if len(out) > MAX_DIR_BYTES:
                raise FsError("cluster chain too long")
            if length_hint and len(out) >= length_hint:
                break
            nxt = self.fat_next(cluster)
            if nxt is None:
                break
            cluster = nxt
        return bytes(out)


class Fat32(CamFs):
    def __init__(self, img, base, boot):
        self.img = img
        bps = struct.unpack_from("<H", boot, 11)[0]
        spc = boot[13]
        reserved = struct.unpack_from("<H", boot, 14)[0]
        nfats = boot[16]
        fatsz = struct.unpack_from("<I", boot, 36)[0]
        self.root_cluster = struct.unpack_from("<I", boot, 44)[0]
        if bps not in (512, 1024, 2048, 4096) or spc == 0 or nfats == 0:
            raise FsError("implausible FAT32 boot sector")
        self.cluster_size = bps * spc
        self.fat_off = base + reserved * bps
        self.data_off = self.fat_off + nfats * fatsz * bps

    def cluster_offset(self, c):
        return self.data_off + (c - 2) * self.cluster_size

    def fat_next(self, c):
        val = struct.unpack("<I", self.img.read(self.fat_off + c * 4, 4))[0] & 0x0FFFFFFF
        if val >= 0x0FFFFFF8 or val in (0, 1, 0x0FFFFFF7):
            return None
        return val

    def root_entries(self):
        return self._parse(self.read_clusters(self.root_cluster, 0, False))

    def list_dir(self, entry):
        return self._parse(self.read_clusters(entry.first_cluster, 0, False))

    @staticmethod
    def _parse(data):
        entries = []
        lfn = {}
        for off in range(0, len(data) - 31, 32):
            e = data[off:off + 32]
            first = e[0]
            if first == 0x00:
                break
            if first == 0xE5:
                lfn = {}
                continue
            attr = e[11]
            if attr == 0x0F:
                seq = first & 0x1F
                chars = e[1:11] + e[14:26] + e[28:32]
                lfn[seq] = (chars, e[13])
                continue
            if attr & 0x08:  # volume label
                lfn = {}
                continue
            short = e[0:11]
            name = None
            if lfn:
                csum = 0
                for b in short:
                    csum = (((csum & 1) << 7) + (csum >> 1) + b) & 0xFF
                if all(v[1] == csum for v in lfn.values()):
                    raw = b"".join(lfn[k][0] for k in sorted(lfn))
                    name = raw.decode("utf-16-le", "replace").split("\x00")[0].rstrip("￿")
            if not name:
                base = short[0:8].decode("ascii", "replace").rstrip()
                ext = short[8:11].decode("ascii", "replace").rstrip()
                if e[12] & 0x08:
                    base = base.lower()
                if e[12] & 0x10:
                    ext = ext.lower()
                name = base + ("." + ext if ext else "")
            lfn = {}
            if name in (".", ".."):
                continue
            hi, lo = struct.unpack_from("<H", e, 20)[0], struct.unpack_from("<H", e, 26)[0]
            size = struct.unpack_from("<I", e, 28)[0]
            entries.append(Entry(name, bool(attr & 0x10), (hi << 16) | lo, size))
        return entries


class ExFat(CamFs):
    def __init__(self, img, base, boot):
        self.img = img
        fat_off = struct.unpack_from("<I", boot, 80)[0]
        heap_off = struct.unpack_from("<I", boot, 88)[0]
        self.root_cluster = struct.unpack_from("<I", boot, 96)[0]
        bps_shift, spc_shift = boot[108], boot[109]
        if not (9 <= bps_shift <= 12) or bps_shift + spc_shift > 25:
            raise FsError("implausible exFAT boot sector")
        bps = 1 << bps_shift
        self.cluster_size = bps << spc_shift
        self.fat_off = base + fat_off * bps
        self.heap_off = base + heap_off * bps

    def cluster_offset(self, c):
        return self.heap_off + (c - 2) * self.cluster_size

    def fat_next(self, c):
        val = struct.unpack("<I", self.img.read(self.fat_off + c * 4, 4))[0]
        if val >= 0xFFFFFFF7 or val < 2:
            return None
        return val

    def root_entries(self):
        return self._parse(self.read_clusters(self.root_cluster, 0, False))

    def list_dir(self, entry):
        return self._parse(self.read_clusters(entry.first_cluster, entry.size, entry.contiguous))

    @staticmethod
    def _parse(data):
        entries = []
        n = len(data) // 32
        i = 0
        while i < n:
            e = data[i * 32:(i + 1) * 32]
            etype = e[0]
            if etype == 0x00:
                break
            if etype != 0x85:  # only in-use File entries start a set
                i += 1
                continue
            secondary = e[1]
            attrs = struct.unpack_from("<H", e, 4)[0]
            if secondary < 2 or i + secondary >= n:
                i += 1
                continue
            stream = data[(i + 1) * 32:(i + 2) * 32]
            if stream[0] != 0xC0:
                i += 1
                continue
            flags = stream[1]
            name_len = stream[3]
            first_cluster = struct.unpack_from("<I", stream, 20)[0]
            size = struct.unpack_from("<Q", stream, 24)[0]
            name_raw = b""
            for k in range(2, secondary + 1):
                ne = data[(i + k) * 32:(i + k + 1) * 32]
                if ne[0] != 0xC1:
                    break
                name_raw += ne[2:32]
            name = name_raw.decode("utf-16-le", "replace")[:name_len]
            entries.append(Entry(name, bool(attrs & 0x10), first_cluster, size,
                                 contiguous=bool(flags & 0x02)))
            i += secondary + 1
        return entries


def open_camfs(img):
    base = partition_offset(img)
    boot = img.read(base, 512)
    if boot[3:11] == b"EXFAT   ":
        return ExFat(img, base, boot)
    if boot[82:90] == b"FAT32   ":
        return Fat32(img, base, boot)
    raise FsError("CAM partition is neither exFAT nor FAT32")


# --------------------------------------------------------------------------
# Config, state
# --------------------------------------------------------------------------

def read_conf():
    """KEY=value pairs from the first sentryusb.conf found (export/quotes
    stripped; no shell evaluation)."""
    conf = {}
    for path in CONF_PATHS:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
                    if not m:
                        continue
                    val = m.group(2).strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
                        val = val[1:-1]
                    conf[m.group(1)] = val
            break
        except OSError:
            continue
    return conf


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data.get("seen"), dict):
            return data
    except (OSError, ValueError):
        pass
    return None


def save_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def scan_disk(image_path):
    """(events, encrypted) currently on the cam disk. Raises on any
    read/parse problem so the caller can skip the round.

    events:    {"SentryClips/<YYYY-MM-DD_HH-MM-SS>", ...}
    encrypted: every entry (two levels deep) under any TeslaCam folder whose
               name contains "encrypt" -- e.g. TeslaCam/EncryptedClips, where
               firmware 2026.20+ stores clips when Dashcam Clip Encryption is
               on. Names are not assumed to follow any format."""
    img = Image(image_path)
    try:
        fs = open_camfs(img)
        found = set()
        for kind in EVENT_DIRS:
            try:
                entries = fs.list_path("TeslaCam/" + kind)
            except FileNotFoundError:
                continue
            for e in entries:
                if e.is_dir and EVENT_NAME_RE.match(e.name):
                    found.add(kind + "/" + e.name)
        encrypted = set()
        try:
            top = fs.list_path("TeslaCam")
        except FileNotFoundError:
            top = []
        for d in top:
            if not (d.is_dir and "encrypt" in d.name.lower()):
                continue
            for e in fs.list_path("TeslaCam/" + d.name):
                key = "%s/%s" % (d.name, e.name)
                encrypted.add(key)
                if e.is_dir:
                    for c in fs.list_dir(e):
                        encrypted.add("%s/%s" % (key, c.name))
        return found, encrypted
    finally:
        img.close()


def scan_events(image_path):
    return scan_disk(image_path)[0]


def event_time(key):
    """Event folder name YYYY-MM-DD_HH-MM-SS -> epoch seconds (local time)."""
    return time.mktime(time.strptime(key.split("/", 1)[1], "%Y-%m-%d_%H-%M-%S"))


def event_label(key):
    kind, name = key.split("/", 1)
    return "%s %s" % ("Sentry" if kind == "SentryClips" else "Saved",
                      name.split("_", 1)[1].replace("-", ":"))


def read_event_json(fs, key):
    """The event folder's event.json as a dict, or None if absent/unreadable."""
    try:
        data = json.loads(fs.read_file("TeslaCam/%s/event.json" % key).decode("utf-8", "replace"))
    except (OSError, FsError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# event.json timestamps further than this from the folder name are ignored:
# a different time zone (or a bogus value) would cut the wrong footage.
EVENT_JSON_MAX_SKEW = 15 * 60


def event_json_time(data, key):
    """Epoch of event.json's "timestamp" (ISO 8601; naive = car local time,
    like the folder names), or None when missing, unparsable or too far
    from the folder time."""
    value = (data or {}).get("timestamp")
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        t = time.mktime(dt.timetuple()) + dt.microsecond / 1e6
    else:
        t = dt.timestamp()
    if abs(t - event_time(key)) > EVENT_JSON_MAX_SKEW:
        log("%s: event.json timestamp %s is %.0f min from the folder time; ignoring it"
            % (key, value, abs(t - event_time(key)) / 60))
        return None
    return t


def event_reason(fs, key, data=None):
    """Short human reason from event.json, or None if the car wrote none."""
    data = data if data is not None else read_event_json(fs, key)
    if not data:
        return None
    reason = str(data.get("reason") or "").strip()
    city = str(data.get("city") or "").strip()
    reason = reason.replace("user_interaction_", "").replace("sentry_aware_", "") \
                   .replace("_", " ").strip()
    parts = [p for p in (reason, city) if p]
    return ", ".join(parts) if parts else None


# --------------------------------------------------------------------------
# Settings (editable from the web page, stored in /mutable)
# --------------------------------------------------------------------------

# Set from the web page (stored in settings.json) or CLIP_NOTIFIER_IRIS_URL.
DEFAULT_IRIS_SERVER = "https://217.142.147.219:5443"
IRIS_HOOK_PATH = "/api/webhooks/"
ROOM_RE = re.compile(r"^[A-Za-z0-9._~-]{1,200}$")


def split_iris_url(url):
    """'https://host:5443/api/webhooks/ROOM' -> (server, room); (None, None)
    when it is not a webhook URL."""
    m = re.match(r"^(https?://[^/?#]+)/api/webhooks/([^/?#]+)/?$", (url or "").strip())
    return (m.group(1), urllib.parse.unquote(m.group(2))) if m else (None, None)


def iris_url(settings):
    """Full webhook URL from the server and the room key ('' if no room)."""
    room = settings.get("iris_room") or ""
    if not room:
        return ""
    server = (settings.get("iris_server") or DEFAULT_IRIS_SERVER).rstrip("/")
    return server + IRIS_HOOK_PATH + urllib.parse.quote(room, safe="")
# Always these four, in 2x2 grid order: top-left, top-right, bottom-left, bottom-right.
CAMERAS = ("front", "back", "left_repeater", "right_repeater")
CAMERA_LABELS = {"front": "전면", "back": "후면", "left_repeater": "좌측",
                 "right_repeater": "우측"}
GRID_CAPTION = "↖전면 ↗후면 ↙좌측 ↘우측"
CLIP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})-([a-z_]+)\.mp4$")

# size level -> (photo width or None, photo jpeg q, grid tile (w, h), grid kbps)
# The merged video is 2x2 tiles: original 2560x1920, medium 1280x960, small 640x480.
SIZE_PRESETS = {
    "original": (None, 2, (1280, 960), 6000),
    "medium":   (960, 5, (640, 480), 2500),
    "small":    (640, 8, (320, 240), 900),
}
SIZE_ORDER = ("original", "medium", "small")

SETTINGS_SPEC = {
    # key: (kind, a, b) -- bool | num(min,max) | text(maxlen) | enum(choices) | list(choices)
    "enabled":         ("bool", None, None),
    "notify_sentry":   ("bool", None, None),
    "notify_saved":    ("bool", None, None),
    "encrypt_notify":  ("bool", None, None),
    "poll":            ("num", 2, 300),
    "quiet":           ("num", 0, 300),
    "max_wait":        ("num", 5, 600),
    "title":           ("text", 60, None),
    "iris_room":       ("text", 200, None),
    "iris_server":     ("text", 500, None),
    "iris_verify_tls": ("bool", None, None),
    "progress":        ("bool", None, None),
    "attach":          ("enum", ("photo", "video", "none"), None),
    "size_sentry":     ("enum", SIZE_ORDER, None),
    "size_saved":      ("enum", SIZE_ORDER, None),
    "video_seconds":   ("num", 5, 60),
    "max_upload_mb":   ("num", 1, 100),
    "file_wait":       ("num", 0, 300),
    "ffmpeg_cpu":      ("enum", ("max", "3", "2", "1"), None),
    "gdrive_enabled":  ("bool", None, None),
    "gdrive_webapp_url": ("text", 500, None),
    "gdrive_folder":   ("text", 100, None),
    "gdrive_share":    ("bool", None, None),
    "gdrive_keep_days": ("num", 0, 365),
    "gdrive_min_free_gb": ("num", 0, 1000),
    "layout_sentry":   ("enum", ("grid", "front", "both"), None),
    "layout_saved":    ("enum", ("grid", "front", "both"), None),
    "power_check":     ("bool", None, None),
    "power_interval":  ("num", 2, 600),
    "power_cooldown":  ("num", 1, 120),
    "net_notify":      ("bool", None, None),
    "net_interval":    ("num", 10, 600),
    "recent_check":    ("bool", None, None),
    "recent_minutes":  ("num", 1, 30),
    "metrics_enabled": ("bool", None, None),
    "metrics_interval": ("num", 10, 600),
    "metrics_keep_days": ("num", 1, 90),
}


def default_settings():
    env = os.environ.get
    return {
        "enabled": True,
        "notify_sentry": True,
        "notify_saved": True,
        "encrypt_notify": True,
        "poll": float(env("CLIP_NOTIFIER_POLL", 10)),
        "quiet": float(env("CLIP_NOTIFIER_QUIET", 15)),
        "max_wait": float(env("CLIP_NOTIFIER_MAX_WAIT", 40)),
        "title": "",
        # Webhook = iris_server + /api/webhooks/ + iris_room (the KakaoTalk room key).
        "iris_room": split_iris_url(env("CLIP_NOTIFIER_IRIS_URL", ""))[1] or "",
        "iris_server": split_iris_url(env("CLIP_NOTIFIER_IRIS_URL", ""))[0] or DEFAULT_IRIS_SERVER,
        "iris_verify_tls": False,
        "progress": True,
        "attach": "video",
        "size_sentry": "medium",   # per event type: original | medium | small
        "size_saved": "medium",
        "video_seconds": 20.0,
        "max_upload_mb": 45.0,
        "file_wait": 90.0,
        "ffmpeg_cpu": "3",         # cores ffmpeg may use: "max", "3", "2", "1"
        # What to attach per event type: "grid" (4-camera 2x2), "front"
        # (front camera only), "both".
        "layout_sentry": "grid",
        "layout_saved": "front",
        # Google Drive: upload there and notify only the link.
        "gdrive_enabled": False,
        "gdrive_webapp_url": "",    # the user's own Apps Script web app (…/exec)
        "gdrive_folder": "SentryUSB",
        "gdrive_share": False,     # anyone with the link may view
        # Before each upload the web app deletes the oldest files in the
        # folder while the Drive has less than this free (0 = off) ...
        "gdrive_min_free_gb": 1.0,
        "gdrive_keep_days": 0.0,   # ... and files older than this (0 = off)
        "power_check": True,
        "power_interval": 5.0,     # seconds between checks
        "power_cooldown": 10.0,    # minutes without undervoltage before "recovered"
        "net_notify": True,
        "net_interval": 30.0,      # seconds between connectivity checks
        # Alert when no RecentClips clip appears this many minutes after boot.
        "recent_check": True,
        "recent_minutes": 3.0,
        # Temperature / voltage / CPU history for the log page.
        "metrics_enabled": True,
        "metrics_interval": 60.0,  # seconds between samples
        "metrics_keep_days": 30.0, # metrics and log files older than this are deleted
    }


def validate_settings(raw, base):
    """Merge `raw` into a copy of `base`; raise ValueError on bad input.
    Unknown keys in a stored file are dropped (older/newer versions)."""
    if not isinstance(raw, dict):
        raise ValueError("settings must be an object")
    out = dict(base)
    pasted_server = None      # server from a whole webhook URL typed as the room key
    for key, val in raw.items():
        if key not in SETTINGS_SPEC:
            raise ValueError("unknown setting: %s" % key)
        kind, a, b = SETTINGS_SPEC[key]
        if kind == "bool":
            if not isinstance(val, bool):
                raise ValueError("%s must be true/false" % key)
        elif kind == "num":
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError("%s must be a number" % key)
            val = float(val)
            if not a <= val <= b:
                raise ValueError("%s must be between %g and %g" % (key, a, b))
        elif kind == "text":
            if not isinstance(val, str):
                raise ValueError("%s must be text" % key)
            val = val.strip()
            if len(val) > a:
                raise ValueError("%s is longer than %d characters" % (key, a))
            if key == "iris_room" and val:
                if val.startswith(("http://", "https://")):   # pasted the whole URL
                    server, room = split_iris_url(val)
                    if not room:
                        raise ValueError("방 키만 입력하세요 (웹훅 주소 맨 끝의 카카오톡 방 ID)")
                    val = room
                    pasted_server = server
                if not ROOM_RE.match(val):
                    raise ValueError("방 키에는 영문, 숫자, - _ . ~ 만 쓸 수 있습니다")
            if key == "iris_server":
                val = val.rstrip("/") or DEFAULT_IRIS_SERVER
                if not re.match(r"^https?://[^/?#\s]+$", val):
                    raise ValueError("서버 주소는 https://호스트:포트 형식이어야 합니다 (경로 없이)")
            if key == "gdrive_webapp_url" and val and not re.match(
                    r"^https://script\.google\.com/.+/exec$", val):
                raise ValueError("웹 앱 주소는 https://script.google.com/…/exec 형식이어야 합니다")
        elif kind == "enum":
            if val not in a:
                raise ValueError("%s must be one of %s" % (key, ", ".join(a)))
        elif kind == "list":
            if not isinstance(val, list) or any(v not in a for v in val):
                raise ValueError("%s must be a list of %s" % (key, ", ".join(a)))
            val = [c for c in a if c in val]
        out[key] = val
    if pasted_server:
        out["iris_server"] = pasted_server
    return out


# --------------------------------------------------------------------------
# Iris webhook (Discord-style: JSON text, multipart for files)
# --------------------------------------------------------------------------

class SendError(Exception):
    pass


def _ssl_context(verify):
    if verify:
        return ssl.create_default_context()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


# --- Monthly upload accounting -------------------------------------------

USAGE_FILE = os.path.join(os.path.dirname(DEFAULT_STATE), "usage.json")
REQUEST_OVERHEAD = 400      # request line + headers, roughly, per POST
_usage_lock = threading.Lock()


def _usage_read():
    try:
        with open(USAGE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _usage_rolled(data, month):
    """`data` moved to `month`, keeping the finished month as "prev"."""
    if data.get("month") == month:
        return data
    prev = {k: data[k] for k in ("month", "bytes", "requests", "files", "drive_bytes")
            if k in data}
    return {"month": month, "bytes": 0, "requests": 0, "files": 0, "drive_bytes": 0,
            "prev": prev if prev.get("month") else data.get("prev")}


def record_upload(nbytes, nfiles=0, drive=False):
    """Add one upload (webhook POST, or a Google Drive file when `drive`)
    to this month's totals (best effort)."""
    with _usage_lock:
        data = _usage_rolled(_usage_read(), time.strftime("%Y-%m"))
        data["bytes"] += nbytes
        data["requests"] += 1
        data["files"] += nfiles
        if drive:
            data["drive_bytes"] = data.get("drive_bytes", 0) + nbytes
        try:
            os.makedirs(os.path.dirname(USAGE_FILE), exist_ok=True)
            tmp = USAGE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, USAGE_FILE)
        except OSError:
            pass


def usage_this_month():
    with _usage_lock:
        return _usage_rolled(_usage_read(), time.strftime("%Y-%m"))


def usage_text():
    u = usage_this_month()
    text = "이번 달(%s) 전송량: %s (요청 %d건, 파일 %d개" % (
        u["month"], human_size(u["bytes"]) if u["bytes"] else "0KB", u["requests"], u["files"])
    if u.get("drive_bytes"):
        text += ", 구글 드라이브 %s 포함" % human_size(u["drive_bytes"])
    return text + ")"


def _post(url, verify, body, ctype, timeout, nfiles=0):
    if not url:
        raise SendError("Iris 방 키가 설정되지 않았습니다 (웹 설정 'Iris 전송')")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": ctype, "User-Agent": "clip-notifier"})
    ctx = _ssl_context(verify) if url.startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            resp.read()
            record_upload(len(body) + REQUEST_OVERHEAD, nfiles)
            return resp.status
    except urllib.error.HTTPError as exc:
        # The server answered, so the whole body went over the wire.
        record_upload(len(body) + REQUEST_OVERHEAD, nfiles)
        detail = exc.read(300).decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("error", detail)
        except (ValueError, AttributeError):
            pass
        raise SendError("HTTP %d: %s" % (exc.code, detail)) from None
    except (urllib.error.URLError, OSError) as exc:
        raise SendError(str(getattr(exc, "reason", exc))) from None


def iris_send_text(settings, text):
    body = json.dumps({"content": text[:4900]}).encode("utf-8")
    return _post(iris_url(settings), settings["iris_verify_tls"], body,
                 "application/json", 30)


def iris_send_files(settings, text, files):
    """files: [(filename, content_type, path)]"""
    boundary = "----clipnotifier%x" % int(time.time() * 1000)
    parts = [("--%s\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
              "Content-Type: application/json\r\n\r\n" % boundary).encode()
             + json.dumps({"content": text[:4900]}).encode("utf-8") + b"\r\n"]
    for i, (name, ctype, path) in enumerate(files):
        with open(path, "rb") as f:
            data = f.read()
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"files[%d]\"; "
                      "filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
                      % (boundary, i, name, ctype)).encode() + data + b"\r\n")
    parts.append(("--%s--\r\n" % boundary).encode())
    return _post(iris_url(settings), settings["iris_verify_tls"], b"".join(parts),
                 "multipart/form-data; boundary=%s" % boundary, 300, nfiles=len(files))


# --------------------------------------------------------------------------
# Google Drive (optional): upload to the user's own Drive, notify a link
# --------------------------------------------------------------------------
# Each user pastes gdrive-webapp.gs into their own Apps Script project and
# deploys it as a web app ("Execute as: Me", "Anyone"). The web app runs as
# them, so files land in their Drive; clip-notifier only needs its URL. The
# URL works like a password (anyone holding it can upload), so it is kept
# root-only and never shown back on the page.

GDRIVE_SCRIPT_VERSION = 4            # VERSION in gdrive-webapp.gs
GDRIVE_MAX_FILE = 35 * 1024 * 1024   # web app requests top out near 50 MB of base64
_gdrive_lock = threading.Lock()
_gdrive_last = {}                    # last call result, shown on the web page


def _write_private_json(path, data):
    """Write JSON readable by root only (settings hold the web app URL)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def _webapp_call(url, payload, timeout):
    """POST JSON to the Apps Script web app and return its JSON reply.
    The web app answers with a redirect that urllib follows as a GET, which
    is what Apps Script expects."""
    if not url:
        raise SendError("구글 드라이브 웹 앱 주소가 설정되지 않았습니다 (웹 설정 '구글 드라이브')")
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "clip-notifier"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        hint = {401: "배포의 접근 권한이 '모든 사용자'인지", 403: "배포의 접근 권한이 '모든 사용자'인지",
                404: "웹 앱 주소(…/exec)가 맞는지"}.get(exc.code, "웹 앱 배포 상태를")
        raise SendError("웹 앱 응답 HTTP %d — %s 확인하세요" % (exc.code, hint)) from None
    except (urllib.error.URLError, OSError) as exc:
        raise SendError("웹 앱 연결 실패: %s" % getattr(exc, "reason", exc)) from None
    try:
        reply = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise SendError("웹 앱이 JSON이 아닌 응답을 보냈습니다 — 배포 설정(실행 계정 '나', "
                        "접근 권한 '모든 사용자')과 주소를 확인하세요") from None
    return body, reply


def _remember(ok, **info):
    with _gdrive_lock:
        _gdrive_last.clear()
        _gdrive_last.update(ok=ok, time=time.time(), **info)


def _gb(n):
    return "?" if n is None else "%.1fGB" % (n / 1024 ** 3)


def _storage(reply):
    return {k: reply[k] for k in ("storage_free", "storage_limit") if reply.get(k) is not None}


def _cleanup_fields(s):
    return {"folder": (s.get("gdrive_folder") or "SentryUSB").strip(),
            "keepDays": float(s.get("gdrive_keep_days") or 0),
            "minFreeBytes": int(float(s.get("gdrive_min_free_gb") or 0) * 1024 ** 3)}


def gdrive_selftest(s):
    """Script v4+: delete a scratch file the way the cleanup does, confirm
    it is gone, and preview what the cleanup would delete now."""
    payload = dict(_cleanup_fields(s), action="test")
    _, reply = _webapp_call(s.get("gdrive_webapp_url"), payload, 120)
    if not reply.get("ok"):
        raise SendError("삭제 테스트 오류: %s" % reply.get("error"))
    log("google drive delete test: %s/%s%s; cleanup would delete %s file(s)%s"
        % (reply.get("delete_method"), reply.get("delete_state"),
           " (%s)" % reply["delete_error"] if reply.get("delete_error") else "",
           reply.get("plan_count") or 0,
           " (%s)" % human_size(reply["plan_bytes"]) if reply.get("plan_bytes") else ""))
    return reply


def gdrive_ping(s):
    """Check the web app answers; returns its script version."""
    try:
        _, reply = _webapp_call(s.get("gdrive_webapp_url"), {"action": "ping"}, 30)
    except SendError as exc:
        _remember(False, error=str(exc))
        raise
    if not reply.get("ok"):
        _remember(False, error=str(reply.get("error")))
        raise SendError("웹 앱 오류: %s" % reply.get("error"))
    _remember(True, version=reply.get("version"), **_storage(reply))
    return reply.get("version")


def gdrive_upload(s, path, name, ctype):
    """Upload one file through the web app; returns its Drive link."""
    size = os.path.getsize(path)
    if size > GDRIVE_MAX_FILE:
        raise SendError("파일이 %s로 웹 앱 한도(%s)를 넘습니다 — 파일 크기를 줄이세요"
                        % (human_size(size), human_size(GDRIVE_MAX_FILE)))
    with open(path, "rb") as f:
        data = base64.b64encode(f.read()).decode("ascii")
    try:
        body, reply = _webapp_call(
            s.get("gdrive_webapp_url"),
            {"action": "upload", "name": name, "mimeType": ctype, "data": data,
             "share": bool(s.get("gdrive_share")),
             **_cleanup_fields(s)}, 600)
    except SendError as exc:
        _remember(False, error=str(exc))
        raise
    if not reply.get("ok") or not reply.get("url"):
        _remember(False, error=str(reply.get("error")))
        raise SendError("구글 드라이브 저장 실패: %s" % reply.get("error"))
    record_upload(len(body) + REQUEST_OVERHEAD, 1, drive=True)
    if reply.get("deleted"):
        log("google drive: deleted %d old file(s) (%s freed, %s) in %s; free now %s"
            % (reply["deleted"], human_size(reply["freed"]) if reply.get("freed") else "nothing",
               {"space": "남은 용량 부족", "age": "보관 기간 지남"}.get(reply.get("reason"), "?"),
               reply.get("folder"), _gb(reply.get("storage_free"))))
    if reply.get("delete_failed") or reply.get("cleanup_error"):
        log("google drive cleanup problem: %s failed, %s"
            % (reply.get("delete_failed"), reply.get("cleanup_error")))
    _remember(True, version=reply.get("version"), folder=reply.get("folder"),
              cleanup_error=reply.get("cleanup_error"), **_storage(reply))
    return reply["url"]


def gdrive_status(s):
    with _gdrive_lock:
        last = dict(_gdrive_last)
    old = last.get("version") is not None and last["version"] < GDRIVE_SCRIPT_VERSION
    return {"url_set": bool(s.get("gdrive_webapp_url")), "last": last or None,
            "script_outdated": old, "expected_version": GDRIVE_SCRIPT_VERSION}


def attachment_label(filename):
    if filename.endswith("-4cam.mp4"):
        return "4분할 영상"
    if filename.endswith("-front.mp4"):
        return "전면 영상"
    cam = filename.rsplit("-", 1)[-1].split(".")[0]
    return "%s 사진" % CAMERA_LABELS.get(cam, cam)


# --------------------------------------------------------------------------
# Clip selection and ffmpeg
# --------------------------------------------------------------------------

def list_clips(fs, key):
    """{start_epoch: {camera: (name, size)}} for an event folder."""
    clips = {}
    for e in fs.list_path("TeslaCam/" + key):
        m = CLIP_RE.match(e.name)
        if e.is_dir or not m:
            continue
        start = time.mktime(time.strptime(m.group(1), "%Y-%m-%d_%H-%M-%S"))
        clips.setdefault(start, {})[m.group(2)] = (e.name, e.size)
    return clips


def pick_clip(clips, t_event):
    """Start time of the clip containing the event (latest start <= event),
    else the newest clip."""
    if not clips:
        return None
    starts = sorted(clips)
    before = [s for s in starts if s <= t_event]
    return before[-1] if before else starts[-1]


def wait_for_clip(image_path, key, cameras, deadline, stop):
    """Wait until the clip covering the event exists for the wanted cameras
    and its sizes stopped changing. The event time is event.json's
    timestamp when the folder has one (re-read every pass: the car may
    write it after the clips), else the folder name.

    Returns a dict {start, names: {camera: name}, clips, t_event, ts_src,
    data}; start is None when nothing usable appeared. Best effort at the
    deadline."""
    last_sizes = None
    settled_since = None
    best = {"start": None, "names": {}, "clips": {}, "t_event": event_time(key),
            "ts_src": "폴더 이름", "data": None}
    while True:
        data = None
        try:
            img = Image(image_path)
            try:
                fs = open_camfs(img)
                clips = list_clips(fs, key)
                data = read_event_json(fs, key)
            finally:
                img.close()
        except (OSError, FsError) as exc:
            log("clip listing failed for %s: %s" % (key, exc))
            clips = {}
        t_json = event_json_time(data, key)
        t_event = t_json if t_json is not None else event_time(key)
        ts_src = "event.json" if t_json is not None else "폴더 이름"
        start = pick_clip(clips, t_event)
        cams = {c: clips[start][c] for c in cameras if c in clips[start]} if start is not None else {}
        if cams:
            sizes = {c: v[1] for c, v in cams.items()}
            best = {"start": start, "names": {c: v[0] for c, v in cams.items()},
                    "clips": clips, "t_event": t_event, "ts_src": ts_src, "data": data}
            covers = t_event < start + 60
            settled = sizes == last_sizes and all(sizes.values())
            if settled:
                settled_since = settled_since or time.time()
                # A clip that ends before the event may still be followed
                # by a newer one; give the car a little longer for that.
                if covers or time.time() - settled_since >= 20:
                    return best
            else:
                settled_since = None
            last_sizes = sizes
        if time.time() >= deadline or stop():
            return best
        time.sleep(5)


def cpu_threads(cpu):
    """Thread count for a CPU limit setting ("max" keeps the old 3)."""
    return 3 if cpu == "max" else int(cpu)


def _cpu_limited(cmd, cpu):
    """Run `cmd` in a transient systemd scope with CPUQuota=<cores>*100%.
    The kernel enforces the cap, so a 4-camera merge cannot saturate the
    Pi (and its weak power supply) while the car is recording. Falls back
    to running directly where systemd-run is unavailable or not root."""
    if (cpu == "max" or not hasattr(os, "geteuid") or os.geteuid() != 0
            or not shutil.which("systemd-run")):
        return cmd
    return ["systemd-run", "--scope", "--quiet", "--collect",
            "-p", "CPUQuota=%d%%" % (int(cpu) * 100), "--"] + cmd


def run_ffmpeg(args, timeout=240, cpu="max"):
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"] + args
    if cpu != "max":
        timeout = int(timeout * 3 / int(cpu))  # a lower cap takes longer
    cmd = _cpu_limited(cmd, cpu)
    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                             timeout=timeout)
    except FileNotFoundError:
        raise SendError("ffmpeg가 설치되어 있지 않습니다") from None
    except subprocess.TimeoutExpired:
        raise SendError("ffmpeg 시간 초과") from None
    if res.returncode != 0:
        raise SendError("ffmpeg 실패: %s" % res.stderr.decode("utf-8", "replace").strip()[-300:])


def clip_duration(src):
    """Clip length in seconds (ffprobe); 60 when it cannot be read."""
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", src],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
        dur = float(res.stdout.decode().strip())
        if dur > 0:
            return dur
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return 60.0


def window_clips(clips, t_event, seconds, max_clips=3):
    """Start times of the clips overlapping [t_event - s/2, t_event + s/2],
    so a window near a clip boundary can borrow from the neighbour. A clip
    is taken to run until the next one starts (60 s for the last)."""
    starts = sorted(clips)
    if not starts:
        return []
    lo, hi = t_event - seconds / 2, t_event + seconds / 2
    picked = []
    for i, st in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else st + 60
        if st < hi and end > lo:
            picked.append(st)
    if not picked:
        picked = [pick_clip(clips, t_event)]
    # Keep the clips nearest the event when more than max_clips overlap.
    picked.sort(key=lambda st: abs(st - t_event))
    return sorted(picked[:max_clips])


def timeline_offset(starts, durations, t_event):
    """Position of t_event in the concatenation of clips that begin at
    `starts` and last `durations` seconds (gaps between clips collapse)."""
    pos = 0.0
    for i, (st, dur) in enumerate(zip(starts, durations)):
        last = i == len(starts) - 1
        if t_event < st:
            return pos
        if t_event < st + dur or last:
            return pos + min(max(0.0, t_event - st), dur)
        pos += dur
    return pos


def clip_window(offset, seconds, duration):
    """(start, length) of a `seconds` window centred on `offset`, kept inside
    the clip. Events often fall after the end of the last saved clip."""
    length = min(seconds, duration)
    start = min(max(0.0, offset - seconds / 2), max(0.0, duration - length))
    return start, length


def make_photo(src, dst, offset, size, cpu="max"):
    width, q, _, _ = SIZE_PRESETS[size]
    offset = min(offset, max(0.0, clip_duration(src) - 0.5))
    vf = ["-vf", "scale=%d:-2" % width] if width else []
    try:
        run_ffmpeg(["-ss", "%.2f" % offset, "-i", src, "-frames:v", "1"] + vf
                   + ["-q:v", str(q), dst], timeout=60, cpu=cpu)
    except SendError:
        pass
    if not os.path.exists(dst) or os.path.getsize(dst) == 0:
        # Offset past the end of a short clip: take the last frame instead.
        run_ffmpeg(["-sseof", "-1", "-i", src, "-frames:v", "1"] + vf
                   + ["-q:v", str(q), "-update", "1", dst], timeout=60, cpu=cpu)


CLOCK_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


def clock_overlay(epoch):
    """",drawtext=..." burning in a running dashcam-style clock
    (YYYY-MM-DD HH:MM:SS, local time) that starts at `epoch`; "" when
    no font is available, so the merge still works without it."""
    font = next((f for f in CLOCK_FONTS if os.path.exists(f)), None)
    if font is None:
        return ""
    # pts:localtime:<offset> prints the frame time + offset as local
    # "%Y-%m-%d %H:%M:%S"; colons inside the expression are escaped for
    # the filtergraph parser.
    return (",drawtext=fontfile=%s:text='%%{pts\\:localtime\\:%.3f}'"
            ":x=(w-tw)/2:y=h*0.012:fontsize=h/24:fontcolor=white"
            ":box=1:boxcolor=black@0.55:boxborderw=6" % (font, epoch))


# Front camera on its own: bigger than a grid tile so plates and faces are
# readable. Only the width is used; the height follows the camera's aspect.
FRONT_PRESETS = {
    "original": ((1280, 960), 4000),
    "medium":   ((960, 720), 1500),
    "small":    ((640, 480), 700),
}


def make_front_video(sources, starts, t_event, dst, seconds, size, cpu="max"):
    """The front camera alone, same window and clock as the grid."""
    (w, h), kbps = FRONT_PRESETS[size]
    make_grid_video({"front": sources["front"]}, starts, t_event, dst, seconds, size, cpu,
                    cams=("front",), tile=(w, h), kbps=kbps)


def make_grid_video(sources, starts, t_event, dst, seconds, size, cpu="max",
                    cams=CAMERAS, tile=None, kbps=None):
    """Merge the four cameras into one 2x2 video (CAMERAS order), cut to
    `seconds` around `t_event`. sources: {camera: [path per start]} for the
    consecutive clips beginning at `starts`; several clips per camera are
    joined with the concat demuxer so the window can span a boundary. A
    missing camera becomes a black tile. With a single camera in `cams`
    the output is just that camera at `tile` size."""
    _, _, grid_tile, grid_kbps = SIZE_PRESETS[size]
    tw, th = tile or grid_tile
    kbps = kbps or grid_kbps
    ref = next(sources[c] for c in cams if c in sources)
    durations = [clip_duration(p) for p in ref]
    offset = timeline_offset(starts, durations, t_event)
    start, length = clip_window(offset, seconds, sum(durations))
    # Which part of each clip the window covers. Seeking (-ss) on a concat
    # input decodes from the first file's start, so a cut 50 s in cost ~4x
    # the work; per-file inpoint/outpoint (or a plain seek when only one
    # clip is involved) reads just the window.
    segments = []     # (clip index, inpoint, outpoint)
    pos = 0.0
    for i, dur in enumerate(durations):
        lo, hi = max(start, pos), min(start + length, pos + dur)
        if hi - lo > 0.05:
            segments.append((i, lo - pos, hi - pos))
        pos += dur
    if not segments:
        segments = [(len(durations) - 1, max(0.0, durations[-1] - length), durations[-1])]
    # Wall-clock time of the first output frame, for the burned-in clock.
    clock_start = starts[segments[0][0]] + segments[0][1]
    args, labels, n = [], [], 0
    filters = []
    threads = cpu_threads(cpu)
    # Decoding the four 1280x960 inputs is most of the work; under a CPU
    # cap, fewer decoder threads avoid pointless contention.
    dec_threads = [] if cpu == "max" else ["-threads", str(threads)]
    for cam in cams:
        if cam in sources:
            paths = sources[cam]
            if len(segments) == 1:
                i, inp, _ = segments[0]
                src_args = ["-ss", "%.3f" % inp, "-i", paths[i]]
            else:
                listfile = os.path.join(os.path.dirname(dst), "concat-%s.txt" % cam)
                with open(listfile, "w", encoding="utf-8") as f:
                    for i, inp, outp in segments:
                        f.write("file '%s'\n" % paths[i].replace("'", "'\\''"))
                        if inp > 0.05:
                            f.write("inpoint %.3f\n" % inp)
                        if outp < durations[i] - 0.05:
                            f.write("outpoint %.3f\n" % outp)
                src_args = ["-f", "concat", "-safe", "0", "-i", listfile]
            # Finite inputs everywhere: an endless source next to a video
            # that yields no frames would never finish.
            args += dec_threads + ["-t", "%.2f" % length] + src_args
            if len(cams) == 1:
                # Single camera: keep its own aspect (the front camera is
                # wider than 4:3), so no letterbox bars; just cap the width.
                filters.append("[%d:v]scale=%d:-2,setsar=1,fps=30[v%d]" % (n, tw, n))
            else:
                filters.append("[%d:v]scale=%d:%d:force_original_aspect_ratio=decrease,"
                               "pad=%d:%d:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30[v%d]"
                               % (n, tw, th, tw, th, n))
        else:
            args += ["-f", "lavfi", "-t", "%.2f" % length, "-i",
                     "color=c=black:s=%dx%d:r=30" % (tw, th)]
            filters.append("[%d:v]setsar=1[v%d]" % (n, n))
        labels.append("[v%d]" % n)
        n += 1
    # Tesla clips have no audio and KakaoTalk may reject video without one,
    # so add a silent AAC track.
    args += ["-f", "lavfi", "-t", "%.2f" % length, "-i", "anullsrc=r=44100:cl=mono"]
    if len(labels) == 1:
        filters.append("%snull%s,format=yuv420p[v]" % (labels[0], clock_overlay(clock_start)))
    else:
        filters.append("%sxstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0%s,format=yuv420p[v]"
                       % ("".join(labels), clock_overlay(clock_start)))
    # Software x264 only: the Pi 4 hardware encoder (h264_v4l2m2m) wedged
    # its kernel driver in testing ("bcm2835-codec: Mutex fail") and every
    # later encode hung until reboot. ultrafast keeps a Pi 4 usable.
    run_ffmpeg(args + ["-filter_complex_threads", str(threads),
                       "-filter_complex", ";".join(filters),
                       "-map", "[v]", "-map", "%d:a" % n, "-t", "%.2f" % length,
                       "-c:v", "libx264", "-preset", "ultrafast",
                       "-b:v", "%dk" % kbps, "-maxrate", "%dk" % (kbps * 3 // 2),
                       "-bufsize", "%dk" % (kbps * 2), "-threads", str(threads),
                       "-c:a", "aac", "-b:a", "32k", "-shortest",
                       "-movflags", "+faststart", dst],
               timeout=400, cpu=cpu)


# --------------------------------------------------------------------------
# Shared state between scanner, worker and web server
# --------------------------------------------------------------------------

class Shared:
    def __init__(self, args):
        self.args = args
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.jobs = queue.Queue()
        self.settings_path = os.path.join(os.path.dirname(args.state), "settings.json")
        self.settings = default_settings()
        try:
            with open(self.settings_path, encoding="utf-8") as f:
                stored = json.load(f)
            # The single "size" setting became one per event type.
            if stored.get("size") in SIZE_ORDER:
                stored.setdefault("size_sentry", stored["size"])
                stored.setdefault("size_saved", stored["size"])
            # The full webhook URL became server + room key.
            if stored.get("iris_url") and "iris_room" not in stored:
                server, room = split_iris_url(stored["iris_url"])
                if room:
                    stored["iris_room"], stored["iris_server"] = room, server
            stored = {k: v for k, v in stored.items() if k in SETTINGS_SPEC}
            self.settings = validate_settings(stored, self.settings)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log("ignoring bad %s: %s" % (self.settings_path, exc))
        self.status = {
            "started": time.time(),
            "version": VERSION,
            "last_scan": None,
            "last_scan_ok": None,
            "last_error": None,
            "failures": 0,
            "events_on_disk": 0,
            "encrypted_on_disk": 0,
            "latest_event": None,
            "pending": [],
            "working": None,
            "ffmpeg": shutil.which("ffmpeg") is not None,
            "power": None,
            "net": None,
            "recent": None,
        }
        self.history = []   # newest first: {"time", "message", "ok", "detail"}

    def get_settings(self):
        with self.lock:
            return dict(self.settings)

    def update_settings(self, raw):
        if isinstance(raw, dict):  # an older open page may still send removed keys
            raw = {k: v for k, v in raw.items() if k in SETTINGS_SPEC}
            # The page never receives the web app URL back, so an empty box
            # means "keep the stored one".
            if raw.get("gdrive_webapp_url") == "":
                raw.pop("gdrive_webapp_url")
        with self.lock:
            new = validate_settings(raw, self.settings)
            _write_private_json(self.settings_path, new)   # holds the web app URL
            self.settings = new
        log("settings updated: %s" % json.dumps(public_settings(new)))
        self.wake.set()
        return new

    # Connection details survive a reset, so it does not cut the notifier off.
    RESET_KEEP = ("iris_room", "iris_server", "iris_verify_tls", "gdrive_webapp_url")

    def reset_settings(self):
        with self.lock:
            new = default_settings()
            for k in self.RESET_KEEP:
                new[k] = self.settings[k]
            _write_private_json(self.settings_path, new)
            self.settings = new
        log("settings reset to defaults (kept %s)" % ", ".join(self.RESET_KEEP))
        self.wake.set()
        return new

    def add_history(self, message, ok, detail=""):
        with self.lock:
            self.history.insert(0, {"time": time.time(), "message": message,
                                    "ok": ok, "detail": detail})
            del self.history[50:]

    def set_working(self, text):
        with self.lock:
            self.status["working"] = text

    def snapshot(self):
        usage = usage_this_month()
        gdrive = gdrive_status(self.get_settings())
        with self.lock:
            return {"settings": public_settings(self.settings), "status": dict(self.status),
                    "history": list(self.history), "usage": usage, "gdrive": gdrive}


def public_settings(s):
    """Settings safe to show on the page or in logs: the web app URL works
    like a password, so only whether it is set and its last characters."""
    out = dict(s)
    url = out.pop("gdrive_webapp_url", "")
    out["gdrive_url_set"] = bool(url)
    out["gdrive_url_tail"] = ("…" + url[-14:]) if url else ""
    return out


def human_size(n):
    return "%.1fMB" % (n / 1048576) if n >= 1048576 else "%dKB" % max(1, round(n / 1024))


def title_prefix(settings):
    custom = settings.get("title") or ""
    return "[%s] " % (custom or read_conf().get("NOTIFICATION_TITLE") or "SentryUSB")


def send_text(shared, settings, text):
    """Send one text message; log + record it. Returns True on success."""
    try:
        iris_send_text(settings, text)
        shared.add_history(text, True)
        log("sent: %s" % text.replace("\n", " | "))
        return True
    except SendError as exc:
        shared.add_history(text, False, str(exc))
        log("send failed (%s): %s" % (exc, text.replace("\n", " | ")))
        return False


# --------------------------------------------------------------------------
# Worker: progress messages, file preparation, upload
# --------------------------------------------------------------------------

def worker(shared):
    while True:
        job = shared.jobs.get()
        try:
            if job[0] == "detected":
                announce(shared, job[1])
            elif job[0] == "process":
                process(shared, job[1], test=job[2])
            elif job[0] == "text":
                send_text(shared, shared.get_settings(), job[1])
        except Exception as exc:  # noqa: BLE001 - never kill the worker
            log("worker error: %r" % exc)
            shared.add_history("내부 오류", False, repr(exc))
        finally:
            shared.set_working(None)


def announce(shared, keys):
    s = shared.get_settings()
    if not s["progress"]:
        return
    lines = ["🚨 %s이벤트 감지" % ("새 " if len(keys) == 1 else "%d건 " % len(keys))]
    lines += ["• " + event_label(k) for k in sorted(keys)]
    if s["attach"] != "none":
        lines.append("파일이 저장되기를 기다리는 중…")
    send_text(shared, s, title_prefix(s) + "\n".join(lines))


def process(shared, keys, test=False):
    s = shared.get_settings()
    prefix = title_prefix(s) + ("[테스트] " if test else "")
    keys = sorted(keys)
    if s["attach"] == "none":
        if not s["progress"] or test:
            send_text(shared, s, prefix + "🚨 이벤트: " + ", ".join(event_label(k) for k in keys))
        return
    # Attach files for the newest few events; mention the rest.
    for key in keys[-3:]:
        process_event(shared, s, prefix, key)
    if len(keys) > 3:
        send_text(shared, s, prefix + "ℹ️ 파일 없이 넘어간 이벤트: "
                  + ", ".join(event_label(k) for k in keys[:-3]))


def process_event(shared, s, prefix, key):
    label = event_label(key)
    kind_label = "사진" if s["attach"] == "photo" else "영상"
    cams = list(CAMERAS)
    progress = s["progress"]
    work = tempfile.mkdtemp(prefix="clip-notifier-")
    try:
        # 1. wait for the car to finish writing the clip
        shared.set_working("%s: 파일 저장 대기" % label)
        deadline = time.time() + s["file_wait"]
        found = wait_for_clip(shared.args.image, key, cams, deadline, lambda: False)
        start, names, clips = found["start"], found["names"], found["clips"]
        t_event, ts_src = found["t_event"], found["ts_src"]
        if start is None:
            send_text(shared, s, prefix + "⚠️ %s: 영상 파일을 찾지 못해 텍스트로만 알립니다" % label)
            return

        # 2. copy clips out of the image
        # Per-event-type layout: grid (4분할) | front (전면만) | both.
        is_sentry = key.startswith("SentryClips/")
        layout = s["layout_sentry"] if is_sentry else s["layout_saved"]
        size = s["size_sentry"] if is_sentry else s["size_saved"]
        if layout in ("front", "both") and "front" not in names:
            layout = "grid"   # no front clip: fall back to what exists
        want_grid = layout in ("grid", "both")
        want_front = layout in ("front", "both")
        if want_grid:
            cam_text = ", ".join(CAMERA_LABELS.get(c, c) for c in CAMERAS if c in names)
            missing = [CAMERA_LABELS[c] for c in CAMERAS if c not in names]
            if missing:
                cam_text += " (없음: %s)" % ", ".join(missing)
        else:
            cam_text = CAMERA_LABELS["front"]
        if s["attach"] == "video":
            kind_label = {"grid": "4분할 영상", "front": "영상",
                          "both": "4분할 영상 + 전면 영상"}[layout]
        elif layout == "front":
            kind_label = "사진"
        if progress:
            send_text(shared, s, prefix + "🎞️ %s: %s %s 준비 중 (%s)"
                      % (label, cam_text, kind_label,
                         {"original": "원본", "medium": "보통", "small": "작게"}[size]))
        shared.set_working("%s: 파일 추출" % label)
        # A photo needs only the clip holding the event; a video takes every
        # clip overlapping the window, so a cut near a boundary keeps both
        # sides. A camera missing any of those clips becomes a black tile.
        if s["attach"] == "photo":
            starts = [start]
        else:
            starts = window_clips(clips, t_event, s["video_seconds"])
        img = Image(shared.args.image)
        try:
            fs = open_camfs(img)
            reason = event_reason(fs, key, found["data"])
            sources = {}      # camera -> [local path per start]
            # Front-only needs just the front clip: a quarter of the copying
            # and decoding.
            for cam in (names if want_grid else ["front"]):
                if not all(cam in clips[st] for st in starts):
                    continue
                paths = []
                for i, st in enumerate(starts):
                    dst = os.path.join(work, "src-%s-%d.mp4" % (cam, i))
                    fs.copy_file("TeslaCam/%s/%s" % (key, clips[st][cam][0]), dst)
                    paths.append(dst)
                sources[cam] = paths
        finally:
            img.close()
        if not sources:
            send_text(shared, s, prefix + "⚠️ %s: 영상 파일을 찾지 못해 텍스트로만 알립니다" % label)
            return

        # 3. convert (shrinking further if over the upload limit)
        offset = max(0.0, t_event - start)
        limit = s["max_upload_mb"] * 1024 * 1024
        size_levels = list(SIZE_ORDER[SIZE_ORDER.index(size):])
        files = []
        conv_started = time.time()
        tries = 0
        for level in size_levels:
            tries += 1
            shared.set_working("%s: %s 변환 (%s)" % (label, kind_label, level))
            files = []
            stamp = key.split("/", 1)[1]
            if s["attach"] == "photo":
                for cam in CAMERAS:
                    if cam not in sources:
                        continue
                    out = os.path.join(work, "%s-%s.jpg" % (stamp, cam))
                    make_photo(sources[cam][0], out, offset, level, s["ffmpeg_cpu"])
                    files.append((os.path.basename(out), "image/jpeg", out))
            else:
                if want_grid:
                    out = os.path.join(work, "%s-4cam.mp4" % stamp)
                    make_grid_video(sources, starts, t_event, out, s["video_seconds"], level,
                                    s["ffmpeg_cpu"])
                    files.append((os.path.basename(out), "video/mp4", out))
                if want_front and "front" in sources:
                    out = os.path.join(work, "%s-front.mp4" % stamp)
                    make_front_video(sources, starts, t_event, out, s["video_seconds"], level,
                                     s["ffmpeg_cpu"])
                    files.append((os.path.basename(out), "video/mp4", out))
            total = sum(os.path.getsize(f[2]) for f in files)
            if total <= limit:
                break
            log("%s: %.1fMB over limit at size=%s" % (label, total / 1048576, level))
        conv_secs = time.time() - conv_started
        conv_text = "%s 변환 %s (CPU %s%s)" % (
            "영상" if s["attach"] == "video" else "사진", human_duration(conv_secs),
            "제한 없음" if s["ffmpeg_cpu"] == "max" else s["ffmpeg_cpu"] + "코어",
            ", 크기 줄여 %d번 시도" % tries if tries > 1 else "")
        log("%s: %s" % (label, conv_text))
        total = sum(os.path.getsize(f[2]) for f in files)
        if total > limit:
            send_text(shared, s, prefix + "⚠️ %s: 파일이 %.1fMB로 제한(%.0fMB)을 넘어 보내지 않았습니다"
                      % (label, total / 1048576, s["max_upload_mb"]))
            return

        # 4. upload
        to_drive = s["gdrive_enabled"]
        if progress:
            send_text(shared, s, prefix + "%s %s: %s %d개 %s 중 (%s, %s)"
                      % ("☁️" if to_drive else "⬆️", label, kind_label, len(files),
                         "구글 드라이브 업로드" if to_drive else "업로드",
                         human_size(total), conv_text))
        shared.set_working("%s: 업로드" % label)
        caption = "✅ %s%s\n%s %s" % (label, " (%s)" % reason if reason else "",
                                      cam_text, kind_label)
        if s["attach"] == "video" and want_grid:
            caption += "\n" + GRID_CAPTION
        caption += "\n기준 시각: %s (%s)%s" % (
            time.strftime("%H:%M:%S", time.localtime(t_event)), ts_src,
            ", 클립 %d개 이어 붙임" % len(starts) if len(starts) > 1 else "")
        caption += "\n%s" % conv_text
        if to_drive:
            # Drive only: upload, then notify the links (no attachment).
            # A Drive failure is reported, never sent as an attachment.
            try:
                kind = key.split("/", 1)[0]
                links = []
                for name, ctype, path in files:
                    url = gdrive_upload(s, path, "%s_%s" % (kind, name), ctype)
                    links.append("%s: %s" % (attachment_label(name), url))
                log("uploaded %s to Google Drive: %d file(s) %s"
                    % (label, len(files), human_size(total)))
                send_text(shared, s, prefix + caption + "\n☁️ 구글 드라이브 ("
                          + human_size(total) + ")\n" + "\n".join(links))
            except SendError as exc:
                log("google drive upload failed for %s: %s" % (label, exc))
                send_text(shared, s, prefix + "❌ %s: 구글 드라이브 업로드 실패 (%s)" % (label, exc))
            return
        try:
            iris_send_files(s, prefix + caption, files)
            shared.add_history(prefix + caption, True, "파일 %d개, %s" % (len(files), human_size(total)))
            log("uploaded %s: %d file(s) %s" % (label, len(files), human_size(total)))
        except SendError as exc:
            shared.add_history(prefix + caption, False, str(exc))
            log("upload failed for %s: %s" % (label, exc))
            send_text(shared, s, prefix + "❌ %s: 파일 전송 실패 (%s)" % (label, exc))
    except SendError as exc:
        send_text(shared, s, prefix + "❌ %s: 파일 준비 실패 (%s)" % (label, exc))
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------
# Power (undervoltage) monitor
# --------------------------------------------------------------------------

# vcgencmd get_throttled bits: 0-3 = now, 16-19 = occurred since boot
THROTTLE_BITS = {0: "전원 부족", 1: "CPU 클럭 제한", 2: "CPU 스로틀", 3: "온도 제한"}


def _rpi_volt_alarm_path():
    for h in sorted(os.listdir("/sys/class/hwmon")) if os.path.isdir("/sys/class/hwmon") else []:
        base = os.path.join("/sys/class/hwmon", h)
        try:
            with open(os.path.join(base, "name")) as f:
                if f.read().strip() == "rpi_volt":
                    path = os.path.join(base, "in0_lcrit_alarm")
                    if os.path.exists(path):
                        return path
        except OSError:
            continue
    return None


def read_power(alarm_path):
    """{"available", "undervoltage", "flags": int|None}; None fields when
    the source is missing (not a Pi)."""
    uv = None
    if alarm_path:
        try:
            with open(alarm_path) as f:
                uv = f.read().strip() == "1"
        except OSError:
            pass
    flags = None
    try:
        res = subprocess.run(["vcgencmd", "get_throttled"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=5)
        m = re.search(r"throttled=(0x[0-9a-fA-F]+)", res.stdout.decode())
        if m:
            flags = int(m.group(1), 16)
    except (OSError, subprocess.TimeoutExpired):
        pass
    if flags is not None and flags & 0x1:
        uv = True
    return {"available": uv is not None or flags is not None,
            "undervoltage": bool(uv), "flags": flags}


def describe_flags(flags, shift):
    if flags is None:
        return []
    return [name for bit, name in THROTTLE_BITS.items() if flags & (1 << (bit + shift))]


def power_monitor(shared):
    while True:
        try:
            _power_loop(shared)
        except Exception as exc:  # noqa: BLE001 - keep monitoring
            log("power monitor error: %r" % exc)
            time.sleep(30)


def _power_loop(shared):
    """Alert when undervoltage starts; while the supply keeps dipping only
    count, and report recovery once it stayed fine for `power_cooldown`
    minutes. The since-boot sticky bit catches dips shorter than a poll."""
    alarm_path = _rpi_volt_alarm_path()
    prev_uv = False
    prev_sticky = None
    in_alert = False
    count = 0
    first_at = last_at = 0.0
    total = 0
    while True:
        s = shared.get_settings()
        if not s["power_check"]:
            with shared.lock:
                shared.status["power"] = {"enabled": False}
            in_alert = False
            time.sleep(5)
            continue
        p = read_power(alarm_path)
        now = time.time()
        uv = p["undervoltage"]
        sticky = bool(p["flags"] & 0x10000) if p["flags"] is not None else None
        new_event = (uv and not prev_uv) or (
            prev_sticky is False and sticky and not uv)  # dip between polls
        if new_event:
            count += 1
            total += 1
            last_at = now
            log("undervoltage detected (flags=%s)" % (hex(p["flags"]) if p["flags"] is not None else "?"))
            if not in_alert:
                in_alert = True
                first_at = now
                extra = [n for n in describe_flags(p["flags"], 0) if n != "전원 부족"]
                send_text(shared, s, title_prefix(s) + "⚡ Pi 전원 부족 감지 (%s)\n"
                          "전압이 기준(약 4.63V) 아래로 떨어졌습니다. 전원 어댑터와 케이블을 확인하세요.%s"
                          % (time.strftime("%H:%M:%S", time.localtime(now)),
                             "\n현재: " + ", ".join(extra) if extra else ""))
        if uv:
            last_at = now
        elif in_alert and now - last_at >= s["power_cooldown"] * 60:
            send_text(shared, s, title_prefix(s) + "🔌 Pi 전원 정상화\n%s ~ %s 사이 전원 부족 %d회"
                      % (time.strftime("%H:%M:%S", time.localtime(first_at)),
                         time.strftime("%H:%M:%S", time.localtime(last_at)), count))
            in_alert = False
            count = 0
        prev_uv = uv
        if sticky is not None:
            prev_sticky = sticky
        with shared.lock:
            shared.status["power"] = {
                "enabled": True,
                "available": p["available"],
                "undervoltage": uv,
                "flags": hex(p["flags"]) if p["flags"] is not None else None,
                "now": describe_flags(p["flags"], 0),
                "since_boot": describe_flags(p["flags"], 16),
                "events": total,
                "last_event": last_at or None,
                "alert": in_alert,
            }
        time.sleep(s["power_interval"])


# --------------------------------------------------------------------------
# Internet connectivity monitor
# --------------------------------------------------------------------------

INTERNET_PROBES = (("1.1.1.1", 443), ("8.8.8.8", 53))


def tcp_ok(host, port, timeout=5.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def webhook_endpoint(url):
    m = re.match(r"^(https?)://([^/:?#]+)(?::(\d+))?", url or "")
    if not m:
        return None
    return m.group(2), int(m.group(3) or (443 if m.group(1) == "https" else 80))


def route_info(host):
    """(device, label) the kernel would use to reach `host`."""
    try:
        addr = socket.gethostbyname(host)
        out = subprocess.run(["ip", "route", "get", addr], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=5).stdout.decode()
        dev = re.search(r"\bdev (\S+)", out).group(1)
    except (OSError, AttributeError, subprocess.TimeoutExpired):
        return None, "알 수 없음"
    if dev.startswith("wl"):
        return dev, "Wi-Fi (%s)" % dev
    try:
        if "/usb" in os.path.realpath("/sys/class/net/%s/device" % dev):
            return dev, "USB 모뎀/LTE (%s)" % dev
    except OSError:
        pass
    if dev.startswith(("wwan", "ppp")):
        return dev, "모바일 (%s)" % dev
    return dev, "유선 (%s)" % dev


def local_ipv4():
    """[(address, interface)] for each global IPv4 address."""
    found = []
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=5).stdout.decode()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[2] == "inet":
                found.append((parts[3].split("/")[0], parts[1]))
    except (OSError, subprocess.TimeoutExpired):
        pass
    return found


def settings_page_urls(port):
    """Links to this web page: <hostname>.local plus each global IPv4
    address with its interface (Wi-Fi / LTE dongle / ...)."""
    urls = []
    try:
        urls.append("http://%s.local:%d/" % (socket.gethostname(), port))
    except OSError:
        pass
    urls += ["http://%s:%d/ (%s)" % (ip, port, dev) for ip, dev in local_ipv4()]
    return urls


def human_duration(sec):
    sec = int(sec)
    if sec < 60:
        return "%d초" % sec
    if sec < 3600:
        return "%d분 %d초" % (sec // 60, sec % 60)
    return "%d시간 %d분" % (sec // 3600, sec % 3600 // 60)


def net_monitor(shared):
    while True:
        try:
            _net_loop(shared)
        except Exception as exc:  # noqa: BLE001 - keep monitoring
            log("net monitor error: %r" % exc)
            time.sleep(30)


def _net_loop(shared):
    """Notify when the webhook becomes reachable: at first connection after
    start, and after every outage (two failed checks in a row). The message
    can only go out once we are online, so it reports the outage after the
    fact."""
    online = None          # None = not known yet
    fails = 0
    offline_since = None
    started = time.time()
    while True:
        s = shared.get_settings()
        if not s["net_notify"]:
            with shared.lock:
                shared.status["net"] = {"enabled": False}
            online, fails, offline_since = None, 0, None
            time.sleep(5)
            continue
        now = time.time()
        internet = any(tcp_ok(h, p) for h, p in INTERNET_PROBES)
        endpoint = webhook_endpoint(iris_url(s))
        hook = tcp_ok(*endpoint) if endpoint else False
        dev, route = route_info(endpoint[0] if endpoint else INTERNET_PROBES[0][0])

        if hook:
            if online is not True:
                if online is None:
                    text = "🌐 인터넷 연결됨 (clip-notifier 시작)\n경로: %s" % route
                    if offline_since is not None:
                        text += "\n시작 후 %s 동안 연결 없었음" % human_duration(now - offline_since)
                else:
                    down = now - offline_since
                    with shared.lock:
                        failed = sum(1 for h in shared.history
                                     if not h["ok"] and h["time"] >= offline_since)
                    text = ("🌐 인터넷 다시 연결됨\n경로: %s\n끊긴 시간: %s (%s부터)"
                            % (route, human_duration(down),
                               time.strftime("%H:%M:%S", time.localtime(offline_since))))
                    if failed:
                        text += "\n그동안 전송 실패 %d건" % failed
                text += "\n" + usage_text()
                text += "\n버전: %s" % VERSION
                links = settings_page_urls(getattr(shared.args, "web_port", 8091))
                if online is None:   # at start: also the SentryUSB page itself
                    links += ["http://%s/ (%s, SentryUSB)" % (ip, dev) for ip, dev in local_ipv4()]
                if links:
                    text += "\n설정 페이지:\n" + "\n".join(links)
                log("connectivity: webhook reachable via %s" % route)
                send_text(shared, s, title_prefix(s) + text)
            online, fails, offline_since = True, 0, None
        else:
            fails += 1
            if online is True and fails >= 2:
                online = False
                offline_since = now - s["net_interval"]  # first failed check
                log("connectivity: webhook unreachable (internet=%s, via %s)" % (internet, route))
            elif online is None and offline_since is None:
                offline_since = started
        with shared.lock:
            shared.status["net"] = {
                "enabled": True,
                "online": hook,
                "internet": internet,
                "webhook_set": endpoint is not None,
                "route": route,
                "offline_since": offline_since if not hook else None,
                "checked": now,
            }
        time.sleep(s["net_interval"])


# --------------------------------------------------------------------------
# Metrics history (temperature, voltage, CPU) for the log page
# --------------------------------------------------------------------------
# One CSV per local day under <state dir>/metrics, one row per sample.
# A Pi 4 cannot measure its 5 V input, only the core voltage and the
# undervoltage flag, so "dips" (undervoltage events the power monitor counted
# since the previous sample) is what shows supply trouble.

METRICS_DIR = None                   # set by `run`
METRICS_COLS = ("t", "temp", "volt", "cpu", "mem", "flags", "dips")
METRICS_MAX_POINTS = 720             # buckets returned to the chart
METRICS_RANGES = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "3d": 3 * 86400,
                  "7d": 7 * 86400, "30d": 30 * 86400}
_metrics_lock = threading.Lock()
_metrics_last = {}                   # latest sample, for the page header


def _read_first(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def _cpu_times():
    raw = _read_first("/proc/stat")
    if not raw:
        return None
    vals = [int(x) for x in raw.split("\n", 1)[0].split()[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return sum(vals), idle


def _vcgencmd(*args):
    try:
        res = subprocess.run(["vcgencmd"] + list(args), stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=5)
        return res.stdout.decode(errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return ""


def read_metrics(prev_cpu):
    """One sample; fields are None where the source is missing (not a Pi).
    Returns (sample, cpu_times) - CPU use is the change since prev_cpu."""
    out = {"t": round(time.time()), "temp": None, "volt": None, "cpu": None,
           "mem": None, "flags": None}
    raw = _read_first("/sys/class/thermal/thermal_zone0/temp")
    if raw and raw.strip().lstrip("-").isdigit():
        out["temp"] = round(int(raw) / 1000.0, 1)
    m = re.search(r"volt=([\d.]+)V", _vcgencmd("measure_volts", "core"))
    if m:
        out["volt"] = round(float(m.group(1)), 4)
    m = re.search(r"throttled=(0x[0-9a-fA-F]+)", _vcgencmd("get_throttled"))
    if m:
        out["flags"] = int(m.group(1), 16)
    cur = _cpu_times()
    if cur and prev_cpu:
        total, idle = cur[0] - prev_cpu[0], cur[1] - prev_cpu[1]
        if total > 0:
            out["cpu"] = round(100.0 * (total - idle) / total, 1)
    raw = _read_first("/proc/meminfo")
    if raw:
        info = dict((k, int(v.split()[0])) for k, v in
                    (ln.split(":", 1) for ln in raw.splitlines() if ":" in ln))
        if info.get("MemTotal") and "MemAvailable" in info:
            out["mem"] = round(100.0 * (info["MemTotal"] - info["MemAvailable"]) / info["MemTotal"], 1)
    return out, cur


def _metrics_path(t):
    return os.path.join(METRICS_DIR, time.strftime("%Y-%m-%d", time.localtime(t)) + ".csv")


def append_metrics(sample):
    path = _metrics_path(sample["t"])
    row = ",".join("" if sample.get(c) is None else str(sample[c]) for c in METRICS_COLS)
    with _metrics_lock:
        os.makedirs(METRICS_DIR, exist_ok=True)
        new = not os.path.exists(path)
        with open(path, "a", encoding="utf-8") as f:
            if new:
                f.write(",".join(METRICS_COLS) + "\n")
            f.write(row + "\n")


def prune_history(keep_days):
    """Delete metrics and log files older than keep_days (by file name)."""
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - keep_days * 86400))
    for d in (METRICS_DIR, LOG_DIR):
        if not d or not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            if re.match(r"^\d{4}-\d{2}-\d{2}\.(csv|log)$", name) and name[:10] < cutoff:
                try:
                    os.remove(os.path.join(d, name))
                    log("deleted old history file %s" % name)
                except OSError:
                    pass


def metrics_monitor(shared):
    while True:
        try:
            _metrics_loop(shared)
        except Exception as exc:  # noqa: BLE001 - keep sampling
            log("metrics error: %r" % exc)
            time.sleep(60)


def _metrics_loop(shared):
    prev_cpu = _cpu_times()
    prev_events = None
    prev_uv = False
    last_prune = 0.0
    time.sleep(5)                    # first CPU reading needs a gap
    while True:
        s = shared.get_settings()
        if not s["metrics_enabled"]:
            prev_cpu = _cpu_times()
            time.sleep(10)
            continue
        sample, prev_cpu = read_metrics(prev_cpu)
        with shared.lock:
            events = (shared.status.get("power") or {}).get("events")
        # New undervoltage events since the last sample: the power monitor's
        # count when it runs, else a rising edge of the "now" flag.
        uv_now = sample["flags"] is not None and bool(sample["flags"] & 0x1)
        if events is not None:
            dips = max(0, events - prev_events) if prev_events is not None else 0
            prev_events = events
        else:
            dips = 1 if uv_now and not prev_uv else 0
        prev_uv = uv_now
        sample["dips"] = dips
        try:
            append_metrics(sample)
        except OSError as exc:
            log("metrics write failed: %s" % exc)
        with _metrics_lock:
            _metrics_last.clear()
            _metrics_last.update(sample)
        if time.time() - last_prune > 6 * 3600:
            prune_history(s["metrics_keep_days"])
            last_prune = time.time()
        time.sleep(s["metrics_interval"])


def _num(v):
    if v == "":
        return None
    try:
        return float(v)
    except ValueError:
        return None


def load_metrics(t0, t1):
    """Raw samples with t0 <= t < t1, oldest first."""
    rows = []
    if not METRICS_DIR or not os.path.isdir(METRICS_DIR):
        return rows
    # A day either side: the clock may have been off when a file was named.
    first = time.strftime("%Y-%m-%d", time.localtime(t0 - 86400))
    last = time.strftime("%Y-%m-%d", time.localtime(t1 + 86400))
    for name in sorted(os.listdir(METRICS_DIR)):
        if not re.match(r"^\d{4}-\d{2}-\d{2}\.csv$", name) or not first <= name[:10] <= last:
            continue
        with _metrics_lock:
            try:
                with open(os.path.join(METRICS_DIR, name), encoding="utf-8") as f:
                    lines = f.read().splitlines()
            except OSError:
                continue
        cols = lines[0].split(",") if lines else []
        for ln in lines[1:]:
            vals = ln.split(",")
            if len(vals) != len(cols):
                continue                 # torn last line after a power cut
            r = dict(zip(cols, (_num(v) for v in vals)))
            if r.get("t") is not None and t0 <= r["t"] < t1:
                rows.append(r)
    rows.sort(key=lambda r: r["t"])
    return rows


def _agg(vals, fn):
    vals = [v for v in vals if v is not None]
    return round(fn(vals), 2) if vals else None


def bucket_metrics(rows, t0, t1, max_points=METRICS_MAX_POINTS):
    """Average/min/max per time bucket so a month fits one chart."""
    width = max(1.0, (t1 - t0) / max_points)
    buckets = {}
    for r in rows:
        buckets.setdefault(int((r["t"] - t0) // width), []).append(r)
    out = {k: [] for k in ("t", "n", "temp", "temp_min", "temp_max", "volt", "volt_min",
                           "volt_max", "cpu", "cpu_max", "mem", "dips", "uv", "throttle")}
    mean = lambda v: sum(v) / len(v)  # noqa: E731
    for i in sorted(buckets):
        b = buckets[i]
        flags = [int(r["flags"]) for r in b if r.get("flags") is not None]
        out["t"].append(round(mean([r["t"] for r in b])))
        out["n"].append(len(b))
        for key in ("temp", "volt"):
            vals = [r.get(key) for r in b]
            out[key].append(_agg(vals, mean))
            out[key + "_min"].append(_agg(vals, min))
            out[key + "_max"].append(_agg(vals, max))
        out["cpu"].append(_agg([r.get("cpu") for r in b], mean))
        out["cpu_max"].append(_agg([r.get("cpu") for r in b], max))
        out["mem"].append(_agg([r.get("mem") for r in b], mean))
        dips = sum(int(r.get("dips") or 0) for r in b)
        out["dips"].append(dips)
        out["uv"].append(1 if dips or any(f & 0x1 for f in flags) else 0)
        out["throttle"].append(1 if any(f & 0xE for f in flags) else 0)
    return out, width


def metrics_summary(rows):
    def pick(key, fn):
        return _agg([r.get(key) for r in rows], fn)
    return {"samples": len(rows), "temp_max": pick("temp", max), "temp_avg": pick("temp", lambda v: sum(v) / len(v)),
            "volt_min": pick("volt", min), "cpu_avg": pick("cpu", lambda v: sum(v) / len(v)),
            "dips": sum(int(r.get("dips") or 0) for r in rows),
            "throttled": sum(1 for r in rows if r.get("flags") is not None and int(r["flags"]) & 0xE)}


def metrics_api(query, interval):
    rng = (urllib.parse.parse_qs(query).get("range") or ["24h"])[0]
    span = METRICS_RANGES.get(rng, 86400)
    t1 = time.time() + 60
    t0 = t1 - span - 60
    rows = load_metrics(t0, t1)
    series, width = bucket_metrics(rows, t0, t1)
    with _metrics_lock:
        latest = dict(_metrics_last) or None
    return {"range": rng, "from": t0, "to": t1, "bucket": width, "interval": interval,
            "series": series, "summary": metrics_summary(rows), "latest": latest}


def metrics_csv(query):
    rng = (urllib.parse.parse_qs(query).get("range") or ["24h"])[0]
    span = METRICS_RANGES.get(rng, 86400)
    t1 = time.time() + 60
    rows = load_metrics(t1 - span - 60, t1)
    lines = ["time," + ",".join(METRICS_COLS[1:])]
    for r in rows:
        vals = []
        for c in METRICS_COLS[1:]:
            v = r.get(c)
            vals.append("" if v is None else ("%d" % v if c in ("flags", "dips") else "%g" % v))
        lines.append(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["t"])) + "," + ",".join(vals))
    return ("\n".join(lines) + "\n").encode("utf-8")


LOG_PAGE_LINES = 3000


def logs_api(query):
    dates = []
    if LOG_DIR and os.path.isdir(LOG_DIR):
        dates = sorted((n[:10] for n in os.listdir(LOG_DIR)
                        if re.match(r"^\d{4}-\d{2}-\d{2}\.log$", n)), reverse=True)
    want = (urllib.parse.parse_qs(query).get("date") or [""])[0]
    date = want if want in dates else (dates[0] if dates else None)
    lines, total = [], 0
    if date:
        with _log_lock:
            try:
                with open(os.path.join(LOG_DIR, date + ".log"), encoding="utf-8",
                          errors="replace") as f:
                    lines = f.read().splitlines()
            except OSError:
                pass
        total = len(lines)
        lines = lines[-LOG_PAGE_LINES:]
    return {"dates": dates, "date": date, "lines": lines, "total": total,
            "truncated": total > len(lines)}


# --------------------------------------------------------------------------
# RecentClips check after boot
# --------------------------------------------------------------------------
# The car writes a clip per camera to TeslaCam/RecentClips about every
# minute while the dashcam runs. After the Pi boots (the car woke up), a new
# or growing clip should show up within a few minutes; if none does, the car
# is not recording to this drive. Times use the uptime, not the clock, which
# is often unsynced right after boot.

RECENT_DIR = "TeslaCam/RecentClips"
RECENT_POLL = 20                     # seconds between checks
RECENT_GIVE_UP = 60 * 60             # stop waiting this long after boot


def read_uptime():
    with open("/proc/uptime") as f:
        return float(f.read().split()[0])


def recent_snapshot(image_path):
    """{name: size} of the clips in RecentClips (and in its newest dated
    subfolder, if the firmware uses them)."""
    img = Image(image_path)
    try:
        fs = open_camfs(img)
        out = {}
        entries = fs.list_path(RECENT_DIR)
        for e in entries:
            if not e.is_dir and e.name.lower().endswith(".mp4"):
                out[e.name] = e.size
        subdirs = sorted(e.name for e in entries if e.is_dir and not e.name.startswith("."))
        if subdirs:
            for e in fs.list_path(RECENT_DIR + "/" + subdirs[-1]):
                if not e.is_dir and e.name.lower().endswith(".mp4"):
                    out[subdirs[-1] + "/" + e.name] = e.size
        return out
    finally:
        img.close()


def _newest_clip(snap):
    names = [n.rsplit("/", 1)[-1] for n in snap]
    m = [CLIP_RE.match(n) for n in names]
    stamps = sorted(x.group(1) for x in m if x)
    return stamps[-1] if stamps else None


def _clip_label(stamp):
    """'2026-12-18_01-40-10' -> '2026-12-18 01:40:10 (차량 시각)'."""
    if not stamp:
        return "없음"
    day, _, hms = stamp.partition("_")
    return "%s %s (차량 시각)" % (day, hms.replace("-", ":"))


def recent_monitor(shared):
    try:
        _recent_check(shared)
    except Exception as exc:  # noqa: BLE001 - never take the service down
        log("RecentClips check error: %r" % exc)
        with shared.lock:
            shared.status["recent"] = {"state": "error", "error": str(exc)}


def _recent_check(shared):
    """Once per boot: alert when no RecentClips clip appears or grows within
    `recent_minutes` of boot; report when recording starts after an alert."""
    def set_status(**kw):
        with shared.lock:
            shared.status["recent"] = kw

    s = shared.get_settings()
    window = s["recent_minutes"] * 60
    up = read_uptime()
    if up > window + 120:
        # Started long after boot (an update or restart): nothing to judge.
        log("RecentClips check skipped: service started %s after boot" % human_duration(up))
        set_status(state="skipped", uptime=up)
        return
    baseline, last_error, alerted = None, None, False
    unsent = None          # the alert, until it gets through (network may be late)
    set_status(state="waiting", deadline_uptime=window)
    while True:
        s = shared.get_settings()
        up = read_uptime()
        if unsent and send_text(shared, s, unsent):
            unsent = None
        try:
            snap = recent_snapshot(shared.args.image)
            last_error = None
        except Exception as exc:  # noqa: BLE001 - car may be mid-write, image missing
            snap, last_error = None, str(exc)
        if snap is not None:
            if baseline is None:
                baseline = snap
            elif any(baseline.get(n) != size for n, size in snap.items()):
                newest = _newest_clip(snap)
                log("RecentClips recording confirmed %s after boot (newest %s)"
                    % (human_duration(up), newest))
                set_status(state="ok", confirmed_uptime=up, newest=newest)
                if unsent:
                    log("RecentClips: recording started before the alert could be sent; dropped it")
                elif alerted and s["recent_check"]:
                    text = (title_prefix(s) + "✅ 블랙박스 녹화 확인\n부팅 %s 뒤 RecentClips에 "
                            "새 영상이 올라왔습니다 (%s)" % (human_duration(up), _clip_label(newest)))
                    while not send_text(shared, s, text) and read_uptime() < RECENT_GIVE_UP:
                        time.sleep(RECENT_POLL)
                return
        if not s["recent_check"]:
            set_status(state="off")
        elif not alerted and up >= window:
            alerted = True
            newest = _newest_clip(baseline) if baseline else None
            text = (title_prefix(s) + "⚠️ 블랙박스 녹화가 확인되지 않습니다\n"
                    "부팅 후 %s 동안 RecentClips에 새 영상이 없습니다.\n" % human_duration(window))
            if last_error:
                text += "USB 디스크 이미지를 읽지 못했습니다: %s\n" % last_error
            else:
                text += "마지막 영상: %s\n" % _clip_label(newest)
            text += "Pi(SentryUSB)를 재부팅해 보세요."
            links = settings_page_urls(getattr(shared.args, "web_port", 8091))
            links += ["http://%s/ (%s, SentryUSB)" % (ip, dev) for ip, dev in local_ipv4()]
            if links:
                text += "\n설정 페이지:\n" + "\n".join(links)
            log("RecentClips: no new clip %s after boot" % human_duration(up))
            unsent = None if send_text(shared, s, text) else text
            set_status(state="alert", alert_uptime=up, newest=newest, error=last_error)
        elif not alerted:
            set_status(state="waiting", deadline_uptime=window, uptime=up, error=last_error)
        if up > RECENT_GIVE_UP:
            log("RecentClips: still no new clip %s after boot, stopped checking" % human_duration(up))
            return
        time.sleep(RECENT_POLL)


# --------------------------------------------------------------------------
# Encrypted dashcam clips (firmware 2026.20+ "Dashcam Clip Encryption")
# --------------------------------------------------------------------------

ENC_REMIND = 6 * 3600   # at most one reminder per 6 h while new ones keep coming

ENCRYPTED_ALERT = (
    "🔒 암호화된 블랙박스 영상 감지 (TeslaCam/%s, 새 항목 %d개)\n"
    "암호화된 영상은 알림 첨부, SentryUSB 백업, 웹 재생이 되지 않습니다.\n"
    "차량에서 끄기: 컨트롤 > 안전 > 블랙박스 녹화 암호화 → 끄기\n"
    "(끈 뒤 녹화되는 영상부터 일반 MP4로 저장됩니다)\n"
    "이미 암호화된 영상: 차량 블랙박스 뷰어에서 자물쇠 아이콘으로 해제하거나, "
    "PC에서 dashcam.tesla.com에서 복호화"
)


def handle_encrypted(shared, state, current_enc, now, s, forget_after):
    """Alert when new entries appear under TeslaCam/*Encrypt*. Returns True
    when `state` changed. Entries present at the very first scan count as
    new, so an install on a car that already encrypts is told at once."""
    enc_seen = state.setdefault("enc_seen", {})
    new = sorted(k for k in current_enc if k not in enc_seen)
    dirty = False
    for k in current_enc:
        enc_seen[k] = now
    if new:
        dirty = True
        log("encrypted clips: %d new (%s)" % (len(new), ", ".join(new[:3])))
        last = state.get("enc_alert", 0)
        if s["encrypt_notify"] and now - last >= ENC_REMIND:
            folder = new[0].split("/", 1)[0]
            shared.jobs.put(("text", title_prefix(s) + ENCRYPTED_ALERT % (folder, len(new))))
            state["enc_alert"] = now
    for k in [k for k, t in enc_seen.items() if now - t > forget_after]:
        del enc_seen[k]
        dirty = True
    return dirty


# --------------------------------------------------------------------------
# Service loop
# --------------------------------------------------------------------------

def run(args):
    global LOG_DIR, METRICS_DIR
    data_dir = os.path.dirname(os.path.abspath(args.state))
    LOG_DIR = os.path.join(data_dir, "logs")
    METRICS_DIR = os.path.join(data_dir, "metrics")
    for d in (LOG_DIR, METRICS_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    shared = Shared(args)
    start_web(shared, args.web_bind, args.web_port)
    threading.Thread(target=worker, args=(shared,), name="worker", daemon=True).start()
    threading.Thread(target=power_monitor, args=(shared,), name="power", daemon=True).start()
    threading.Thread(target=net_monitor, args=(shared,), name="net", daemon=True).start()
    threading.Thread(target=metrics_monitor, args=(shared,), name="metrics", daemon=True).start()
    threading.Thread(target=recent_monitor, args=(shared,), name="recent", daemon=True).start()
    s = shared.get_settings()
    log("clip-notifier %s starting: image=%s poll=%ss quiet=%ss max_wait=%ss web=%s:%d"
        % (VERSION, args.image, s["poll"], s["quiet"], s["max_wait"], args.web_bind, args.web_port))

    state = load_state(args.state)
    pending = {}            # key -> first-seen time
    last_new = 0.0
    failures = 0

    while True:
        s = shared.get_settings()
        now = time.time()
        try:
            if not os.path.exists(args.image):
                raise FileNotFoundError("cam disk image not found: %s" % args.image)
            current, current_enc = scan_disk(args.image)
            if failures:
                log("scan recovered after %d failure(s)" % failures)
            failures = 0
            with shared.lock:
                shared.status.update(last_scan=now, last_scan_ok=True, failures=0,
                                     events_on_disk=len(current),
                                     encrypted_on_disk=len(current_enc),
                                     latest_event=max(current, key=lambda k: k.split("/", 1)[1])
                                     if current else None,
                                     latest_sentry=max((k for k in current if k.startswith("SentryClips/")),
                                                       default=None),
                                     latest_saved=max((k for k in current if k.startswith("SavedClips/")),
                                                      default=None))
        except Exception as exc:  # noqa: BLE001 - car may be mid-write
            failures += 1
            if failures in (1, 10) or failures % 360 == 0:
                log("scan failed (%d in a row): %s" % (failures, exc))
            with shared.lock:
                shared.status.update(last_scan=now, last_scan_ok=False,
                                     last_error=str(exc), failures=failures)
            shared.wake.wait(s["poll"])
            shared.wake.clear()
            continue

        if state is None:
            state = {"seen": {k: now for k in current}}
            save_state(args.state, state)
            log("first run: recorded %d existing event(s) without notifying" % len(current))
        else:
            seen = state["seen"]
            new = [k for k in current if k not in seen and k not in pending]
            dirty = False
            announced = []
            for k in new:
                kind = k.split("/", 1)[0]
                wanted = s["enabled"] and (
                    (kind == "SentryClips" and s["notify_sentry"])
                    or (kind == "SavedClips" and s["notify_saved"]))
                if wanted:
                    pending[k] = now
                    last_new = now
                    announced.append(k)
                    log("new event: %s" % k)
                else:
                    # Record without notifying so re-enabling cannot replay it.
                    seen[k] = now
                    dirty = True
                    log("new event (notification off): %s" % k)
            if announced:
                shared.jobs.put(("detected", announced))
            for k in current:
                if k in seen:
                    seen[k] = now
            # Forget names gone for a long time (names are timestamps and
            # never come back); a short disappearance is a partial scan.
            for k in [k for k, t in seen.items() if now - t > args.forget_after]:
                del seen[k]
                dirty = True

            if pending and (now - last_new >= s["quiet"]
                            or now - min(pending.values()) >= s["max_wait"]):
                keys = list(pending)
                shared.jobs.put(("process", keys, False))
                for k in keys:
                    seen[k] = now
                pending.clear()
                dirty = True
            if dirty:
                save_state(args.state, state)

        # Runs on the first scan too: a car that already encrypts should be
        # reported right after install, not silently recorded.
        if handle_encrypted(shared, state, current_enc, now, s, args.forget_after):
            save_state(args.state, state)

        with shared.lock:
            shared.status["pending"] = sorted(pending)
        # Re-check sooner while a batch is waiting for its quiet period.
        delay = s["poll"]
        if pending:
            due = min(last_new + s["quiet"], min(pending.values()) + s["max_wait"])
            delay = max(1.0, min(delay, due - time.time()))
        shared.wake.wait(delay)
        shared.wake.clear()


# --------------------------------------------------------------------------
# Version check and self-update
# --------------------------------------------------------------------------

REPO = os.environ.get("CLIP_NOTIFIER_REPO", "perpet99/tesla_clip-notifier")
UPDATE_UNIT = "clip-notifier-update"
UPDATE_LOG = "/mutable/clip-notifier/update.log"
UPDATE_CHECK_TTL = 600          # GitHub allows 60 unauthenticated calls/hour
_update_cache = {"t": 0.0, "data": None}
_update_lock = threading.Lock()


def github_json(path):
    req = urllib.request.Request(
        "https://api.github.com/repos/%s/%s" % (REPO, path),
        headers={"Accept": "application/vnd.github+json", "User-Agent": "clip-notifier"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check_update(force=False):
    """Compare the installed commit (VERSION) with the latest on main.
    status: latest | outdated | unknown (installed version is not a
    commit, e.g. "local") | error."""
    with _update_lock:
        cached = _update_cache["data"]
        if cached and not force and time.time() - _update_cache["t"] < UPDATE_CHECK_TTL:
            return cached
    out = {"current": VERSION, "repo": REPO, "checked": time.time()}
    try:
        head = github_json("commits/main")
        sha = head["sha"]
        out.update(latest=sha[:7], latest_sha=sha,
                   latest_date=head["commit"]["committer"]["date"],
                   latest_message=head["commit"]["message"].split("\n", 1)[0])
        if not re.fullmatch(r"[0-9a-f]{7,40}", VERSION):
            out["status"] = "unknown"
        elif sha.startswith(VERSION):
            out["status"] = "latest"
        else:
            try:
                cmp = github_json("compare/%s...%s" % (VERSION, sha))
                out["behind"] = cmp.get("ahead_by", 0)
                out["commits"] = [{"sha": c["sha"][:7],
                                   "message": c["commit"]["message"].split("\n", 1)[0]}
                                  for c in cmp.get("commits", [])][-15:]
                out["status"] = "outdated" if out["behind"] else "latest"
            except (urllib.error.URLError, OSError, ValueError, KeyError):
                out["status"] = "outdated"
    except (urllib.error.URLError, OSError, ValueError, KeyError) as exc:
        out["status"] = "error"
        out["error"] = str(getattr(exc, "reason", exc))
    with _update_lock:
        _update_cache.update(t=time.time(), data=out)
    return out


def update_running():
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", UPDATE_UNIT],
                              timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def start_update():
    """Run install.sh for the latest commit in its own transient systemd
    unit: install.sh restarts this service, which would kill a child
    process. Output goes to UPDATE_LOG. Raises ValueError with a reason."""
    if update_running():
        raise ValueError("이미 업데이트 중입니다")
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or not shutil.which("systemd-run"):
        raise ValueError("이 환경에서는 웹 업데이트를 할 수 없습니다 (root와 systemd-run 필요)")
    info = check_update(force=True)
    sha = info.get("latest_sha")
    if not sha:
        raise ValueError("최신 버전을 확인하지 못했습니다: %s" % info.get("error", "알 수 없음"))
    base = "https://raw.githubusercontent.com/%s/%s" % (REPO, sha)
    os.makedirs(os.path.dirname(UPDATE_LOG), exist_ok=True)
    with open(UPDATE_LOG, "w", encoding="utf-8") as f:
        f.write("== %s -> %s (%s)\n" % (VERSION, sha[:7], time.strftime("%Y-%m-%d %H:%M:%S")))
    script = ("set -o pipefail; curl -fsSL --retry 3 '%s/install.sh' | "
              "CLIP_NOTIFIER_RAW_BASE='%s' bash; echo \"== exit $?\"" % (base, base))
    subprocess.run(["systemctl", "reset-failed", UPDATE_UNIT],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    res = subprocess.run(
        ["systemd-run", "--unit", UPDATE_UNIT, "--collect", "--quiet",
         "-p", "StandardOutput=append:" + UPDATE_LOG,
         "-p", "StandardError=append:" + UPDATE_LOG,
         "/bin/bash", "-c", script],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if res.returncode != 0:
        raise ValueError("업데이트를 시작하지 못했습니다: %s"
                         % res.stderr.decode("utf-8", "replace").strip()[-200:])
    log("update started: %s -> %s" % (VERSION, sha[:7]))
    return sha[:7]


def update_status():
    try:
        with open(UPDATE_LOG, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    return {"running": update_running(), "log": "\n".join(lines[-40:]), "current": VERSION}


# --------------------------------------------------------------------------
# Web settings page
# --------------------------------------------------------------------------

PAGE = r"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Clip Notifier</title>
<style>
:root{color-scheme:light dark;--bg:#f6f7f9;--card:#fff;--fg:#1d2330;--mute:#6b7280;--line:#e3e6eb;--acc:#2563eb;--ok:#15803d;--bad:#b91c1c}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#181b21;--fg:#e6e8ec;--mute:#9aa1ad;--line:#2a2f38;--acc:#60a5fa;--ok:#4ade80;--bad:#f87171}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:680px;margin:0 auto;padding:20px 16px 48px}h1{font-size:20px;margin:4px 0 16px}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.05em;color:var(--mute);margin:0 0 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:14px}
.row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:8px 0;border-top:1px solid var(--line)}
.card>.row:first-of-type{border-top:0}.row>label{flex:1}.hint{display:block;color:var(--mute);font-size:12.5px}
input[type=number],input[type=text],input[type=password],select{padding:6px 8px;border:1px solid var(--line);border-radius:8px;background:transparent;color:inherit;font:inherit}
input[type=number]{width:100px;text-align:right}input[type=text]{width:200px}input.wide{width:100%;margin-top:6px}
select{min-width:150px}select option{background:var(--card)}
input[type=checkbox]{width:20px;height:20px;accent-color:var(--acc)}
.cams{display:flex;flex-wrap:wrap;gap:6px 14px;justify-content:flex-end}.cams label{display:flex;align-items:center;gap:5px;font-size:14px}
.stack{flex-direction:column;align-items:stretch}
button{font:inherit;padding:8px 16px;border-radius:8px;border:1px solid var(--line);background:transparent;color:inherit;cursor:pointer}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}.actions{display:flex;flex-wrap:wrap;gap:8px;justify-content:flex-end;margin-top:4px}
dl{display:grid;grid-template-columns:auto 1fr;gap:4px 16px;margin:0}dt{color:var(--mute)}dd{margin:0;word-break:break-word}
.ok{color:var(--ok)}.bad{color:var(--bad)}#msg{min-height:1.5em;font-size:13.5px;text-align:right;margin-top:8px}
.hist{border-top:1px solid var(--line);padding:8px 0;white-space:pre-wrap;font-size:13.5px;word-break:break-word}.hist:first-child{border-top:0}
.hist time{color:var(--mute);font-size:12.5px;display:block}
h3.sub{font-size:14px;margin:14px 0 2px;padding-top:10px;border-top:1px solid var(--line)}
</style></head><body><main>
<h1 style="display:flex;justify-content:space-between;align-items:baseline">Clip Notifier <a href="logs" style="font-size:14px;font-weight:normal">그래프·로그 →</a></h1>
<form id="f">
<section class="card"><h2>감지</h2>
<div class="row"><label for="enabled">알림 켜기</label><input type="checkbox" id="enabled"></div>
<div class="row"><label for="notify_sentry">SentryClips<span class="hint">감시 모드 이벤트</span></label><input type="checkbox" id="notify_sentry"></div>
<div class="row"><label for="notify_saved">SavedClips<span class="hint">수동 저장, 경적 저장 등</span></label><input type="checkbox" id="notify_saved"></div>
<div class="row"><label for="encrypt_notify">암호화 영상 경고<span class="hint">TeslaCam/EncryptedClips에 암호화된 영상이 생기면 차량에서 암호화를 끄라고 알림 (최대 6시간에 1번)</span></label><input type="checkbox" id="encrypt_notify"></div>
<div class="row"><label for="recent_check">부팅 후 녹화 확인<span class="hint">Pi가 켜진 뒤 정해진 시간 안에 RecentClips에 새 영상이 올라오지 않으면 알림 (블랙박스 녹화가 안 되는 상황). 나중에 녹화가 시작되면 확인 알림</span></label><input type="checkbox" id="recent_check"></div>
<div class="row"><label for="recent_minutes">녹화 확인 시간 (분)<span class="hint">부팅 후 이 시간까지 기다림, 1–30</span></label><input type="number" id="recent_minutes" min="1" max="30" step="1"></div>
<div class="row"><label for="poll">확인 주기 (초)<span class="hint">디스크를 읽는 간격, 2–300</span></label><input type="number" id="poll" min="2" max="300" step="1"></div>
<div class="row"><label for="quiet">묶음 대기 (초)<span class="hint">이어지는 이벤트를 모으는 시간, 0–300</span></label><input type="number" id="quiet" min="0" max="300" step="1"></div>
<div class="row"><label for="max_wait">최대 대기 (초)<span class="hint">첫 감지 후 이 시간이 지나면 파일 처리 시작, 5–600</span></label><input type="number" id="max_wait" min="5" max="600" step="1"></div>
</section>
<section class="card"><h2>Iris 전송</h2>
<div class="row stack"><label for="iris_room">방 키<span class="hint">알림을 받을 카카오톡 방 ID. 웹훅 주소 전체를 붙여 넣어도 방 키만 골라 저장합니다 · <a href="https://myteslabot.netlify.app/howtokakao2" target="_blank" rel="noopener">방 키 얻는 방법 ↗</a></span></label><input type="text" class="wide" id="iris_room" maxlength="500" autocomplete="off" spellcheck="false"></div>
<details class="row stack" style="display:block"><summary class="hint" style="cursor:pointer">고급: 웹훅 서버 주소</summary>
<div style="margin-top:6px"><input type="text" class="wide" id="iris_server" maxlength="500" spellcheck="false" placeholder="__IRIS_DEFAULT__"><span class="hint">기본값: <code>__IRIS_DEFAULT__</code> · 다른 Iris 서버를 쓸 때만 바꾸세요. 비우면 기본값</span></div></details>
<div class="row"><label for="iris_verify_tls">인증서 검증<span class="hint">자체 서명 인증서를 쓰는 서버면 끄세요</span></label><input type="checkbox" id="iris_verify_tls"></div>
<div class="row"><label for="progress">단계별 진행 알림<span class="hint">감지 → 준비 → 업로드 → 완료를 각각 알림</span></label><input type="checkbox" id="progress"></div>
<div class="row"><label for="title">알림 머리말<span class="hint">비우면 SentryUSB 설정의 제목 사용</span></label><input type="text" id="title" maxlength="60"></div>
</section>
<section class="card"><h2>구글 드라이브</h2>
<div class="row"><label>설정 방법<span class="hint">처음 한 번, 내 구글 계정에 업로드용 웹 앱을 만들어 그 주소를 아래에 넣습니다 (약 5분)</span></label><a href="https://github.com/perpet99/tesla_clip-notifier/blob/main/GDRIVE_SETUP.md" target="_blank" rel="noopener">설정 방법 보기 ↗</a></div>
<div class="row"><label for="gdrive_enabled">구글 드라이브에 업로드<span class="hint">켜면 영상·사진을 카카오톡에 첨부하지 않고 내 구글 드라이브에 올린 뒤, 알림에는 링크만 보냅니다. 업로드에 실패하면 첨부 대신 실패 이유를 알립니다</span></label><input type="checkbox" id="gdrive_enabled"></div>
<div class="row stack"><label for="gdrive_webapp_url">구글 드라이브 웹 앱 주소<span class="hint"><a href="https://github.com/perpet99/tesla_clip-notifier/blob/main/GDRIVE_SETUP.md" target="_blank" rel="noopener">설정 방법</a>대로 내 Apps Script 프로젝트에 코드를 붙여 넣고 웹 앱으로 배포한 주소(https://script.google.com/…/exec). 비밀번호처럼 다루세요 — 저장 후에는 끝부분만 표시하고, 비워 두면 저장된 주소를 그대로 씁니다</span></label><input type="text" class="wide" id="gdrive_webapp_url" maxlength="500" autocomplete="off" spellcheck="false"></div>
<div class="row"><label for="gdrive_folder">업로드 폴더<span class="hint">내 드라이브에 이 이름의 폴더를 만들어 올립니다</span></label><input type="text" id="gdrive_folder" maxlength="100"></div>
<div class="row"><label for="gdrive_min_free_gb">최소 남은 용량 (GB)<span class="hint">업로드할 때 구글 계정의 남은 용량이 이보다 적으면, 업로드 폴더의 가장 오래된 파일부터 필요한 만큼만 지웁니다. 0이면 끔, 0–1000</span></label><input type="number" id="gdrive_min_free_gb" min="0" max="1000" step="0.5"></div>
<div class="row"><label for="gdrive_keep_days">보관 기간 (일)<span class="hint">남은 용량과 상관없이 이보다 오래된 파일도 지웁니다. 0이면 끔(기본), 0–365</span></label><input type="number" id="gdrive_keep_days" min="0" max="365" step="1"></div>
<div class="row"><label>정리 안내<span class="hint">지운 파일은 휴지통을 거치지 않고 완전히 삭제합니다(휴지통도 용량을 차지하므로). 업로드 폴더에는 다른 파일을 두지 마세요. 남은 용량은 Gmail·구글 포토와 함께 쓰는 계정 전체 기준입니다</span></label></div>
<div class="row"><label for="gdrive_share">링크가 있는 사람 누구나 보기<span class="hint">끄면(기본) 내 구글 계정으로 로그인해야 열립니다. 켜면 단톡방의 누구나 열 수 있지만, 영상이 링크만으로 공개됩니다</span></label><input type="checkbox" id="gdrive_share"></div>
<div class="row"><label>상태<span class="hint" id="gdstat">확인 중…</span></label><span></span></div>
<div class="actions"><button type="button" id="gdtest">업로드 테스트</button></div>
<div id="gdmsg" style="min-height:1.2em;font-size:13.5px;text-align:right;margin-top:6px;word-break:break-all"></div>
</section>
<section class="card"><h2>첨부 파일</h2>
<div class="row"><label for="attach">보낼 파일</label><select id="attach"><option value="video">영상 클립 (4분할)</option><option value="photo">사진 (이벤트 시점)</option><option value="none">보내지 않음</option></select></div>
<div class="row"><label>카메라<span class="hint">사진은 4장, 영상은 4분할 1개 (↖전면 ↗후면 ↙좌측 ↘우측)</span></label><span>전면 · 후면 · 좌측 · 우측</span></div>
<div class="row"><label for="ffmpeg_cpu">영상 변환 CPU 제한<span class="hint">4코어 중 ffmpeg가 쓸 최대치. 낮추면 변환은 느려지지만 전력 소모와 전원 부족 위험이 줄어듭니다 (Pi 4, 보통·20초 실측: 제한 없음 약 40초, 2코어 약 100초)</span></label><select id="ffmpeg_cpu"><option value="max">제한 없음</option><option value="3">3코어 (75%)</option><option value="2">2코어 (50%)</option><option value="1">1코어 (25%)</option></select></div>
<h3 class="sub">SentryClips <span class="hint" style="display:inline">감시 모드 이벤트</span></h3>
<div class="row"><label for="layout_sentry">영상 구성</label><select id="layout_sentry"><option value="grid">4분할</option><option value="front">전면만</option><option value="both">4분할 + 전면</option></select></div>
<div class="row"><label for="size_sentry">파일 크기</label><select id="size_sentry"><option value="original">원본</option><option value="medium">보통</option><option value="small">작게</option></select></div>
<div class="row"><label>테스트<span class="hint" id="latest_sentry_hint">최근 SentryClips 이벤트로, 현재 설정을 저장하고 보냄</span></label><button type="button" id="testev_sentry">SentryClips 테스트</button></div>
<h3 class="sub">SavedClips <span class="hint" style="display:inline">수동 저장·경적 저장 이벤트</span></h3>
<div class="row"><label for="layout_saved">영상 구성</label><select id="layout_saved"><option value="grid">4분할</option><option value="front">전면만</option><option value="both">4분할 + 전면</option></select></div>
<div class="row"><label for="size_saved">파일 크기</label><select id="size_saved"><option value="original">원본</option><option value="medium">보통</option><option value="small">작게</option></select></div>
<div class="row"><label>테스트<span class="hint" id="latest_saved_hint">최근 SavedClips 이벤트로, 현재 설정을 저장하고 보냄</span></label><button type="button" id="testev_saved">SavedClips 테스트</button></div>
<div class="row"><label>안내<span class="hint">파일 크기 — 사진: 원본 / 960px / 640px · 4분할: 2560×1920 / 1280×960 / 640×480 · 전면만: 가로 1280 / 960 / 640 (원래 비율). 전면만이 변환이 가장 빠르고, 4분할 + 전면은 두 영상을 함께 보냄. 사진일 때 전면만이면 전면 사진 1장. 테스트 버튼은 화면의 설정을 먼저 저장한 뒤 실행합니다.</span></label></div>
<div class="row"><label for="video_seconds">영상 길이 (초)<span class="hint">이벤트 시점 앞뒤로 자를 길이, 5–60</span></label><input type="number" id="video_seconds" min="5" max="60" step="1"></div>
<div class="row"><label for="max_upload_mb">최대 전송 크기 (MB)<span class="hint">넘으면 한 단계씩 더 줄여 봄, 1–100</span></label><input type="number" id="max_upload_mb" min="1" max="100" step="1"></div>
<div class="row"><label for="file_wait">파일 저장 대기 (초)<span class="hint">차가 클립 쓰기를 마칠 때까지 기다리는 최대 시간, 0–300</span></label><input type="number" id="file_wait" min="0" max="300" step="1"></div>
</section>
<section class="card"><h2>인터넷 연결</h2>
<div class="row"><label for="net_notify">연결 알림<span class="hint">시작 후 처음 연결될 때와 끊겼다 다시 연결될 때 알림 (경로, 끊긴 시간 포함)</span></label><input type="checkbox" id="net_notify"></div>
<div class="row"><label for="net_interval">확인 주기 (초)<span class="hint">10–600, 2회 연속 실패하면 끊김으로 판단</span></label><input type="number" id="net_interval" min="10" max="600" step="1"></div>
</section>
<section class="card"><h2>전원 감시</h2>
<div class="row"><label for="power_check">전원 부족 알림<span class="hint">전압이 떨어지면 바로 알리고, 안정되면 횟수를 요약</span></label><input type="checkbox" id="power_check"></div>
<div class="row"><label for="power_interval">확인 주기 (초)<span class="hint">2–600</span></label><input type="number" id="power_interval" min="2" max="600" step="1"></div>
<div class="row"><label for="power_cooldown">정상화 판단 (분)<span class="hint">이 시간 동안 다시 안 떨어지면 정상화 알림, 1–120</span></label><input type="number" id="power_cooldown" min="1" max="120" step="1"></div>
</section>
<section class="card"><h2>기록</h2>
<div class="row"><label for="metrics_enabled">온도·전압 기록<span class="hint">CPU 온도, 코어 전압, CPU·메모리 사용률, 전원 부족을 주기적으로 저장해 로그 페이지에서 그래프로 보여 줍니다</span></label><input type="checkbox" id="metrics_enabled"></div>
<div class="row"><label for="metrics_interval">기록 주기 (초)<span class="hint">10–600</span></label><input type="number" id="metrics_interval" min="10" max="600" step="1"></div>
<div class="row"><label for="metrics_keep_days">보관 기간 (일)<span class="hint">이보다 오래된 기록과 로그 파일은 지웁니다, 1–90</span></label><input type="number" id="metrics_keep_days" min="1" max="90" step="1"></div>
<div class="row"><label>로그 페이지<span class="hint">온도·전압 그래프와 서비스 로그</span></label><a href="logs">그래프와 로그 보기 →</a></div>
</section>
<div class="card">
<div class="actions"><button type="button" id="reset" style="margin-right:auto">기본값으로 되돌리기</button><button type="button" id="test">텍스트 테스트</button><button class="primary" type="submit">저장</button></div>
<div id="msg"></div>
</div>
</form>
<section class="card"><h2>버전</h2>
<dl id="ver"><dt>확인 중…</dt><dd></dd></dl>
<ul id="vcommits" class="hint" style="margin:8px 0 0;padding-left:18px"></ul>
<div class="actions" style="margin-top:10px"><button type="button" id="vcheck">다시 확인</button><button type="button" class="primary" id="vupdate" style="display:none">업데이트</button></div>
<div id="vmsg" style="min-height:1.2em;font-size:13.5px;text-align:right;margin-top:6px"></div>
<pre id="vlog" style="display:none;max-height:260px;overflow:auto;white-space:pre-wrap;font-size:12px;background:rgba(127,127,127,.12);border-radius:8px;padding:8px;margin:8px 0 0"></pre>
</section>
<section class="card"><h2>상태</h2><dl id="st"></dl></section>
<section class="card"><h2>최근 전송</h2><div id="hist"></div></section>
</main><script>
const $=id=>document.getElementById(id);
const LABEL={front:"전면",back:"후면",left_repeater:"좌측",right_repeater:"우측",left_pillar:"좌측 필러",right_pillar:"우측 필러"};
const bools=["gdrive_enabled","gdrive_share","enabled","notify_sentry","notify_saved","encrypt_notify","iris_verify_tls","progress","power_check","net_notify","metrics_enabled","recent_check"],nums=["poll","quiet","max_wait","video_seconds","max_upload_mb","file_wait","power_interval","power_cooldown","net_interval","metrics_interval","metrics_keep_days","gdrive_keep_days","gdrive_min_free_gb","recent_minutes"],texts=["title","iris_room","iris_server","gdrive_folder"],sels=["attach","size_sentry","size_saved","ffmpeg_cpu","layout_sentry","layout_saved"];
let loaded=false;
const fmt=t=>t?new Date(t*1000).toLocaleString():"–";
function say(text,ok){const m=$("msg");m.textContent=text;m.className=ok?"ok":"bad"}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]))}
function hsize(b){return b>=1048576?(b/1048576).toFixed(1)+"MB":Math.max(b?1:0,Math.round(b/1024))+"KB"}
function usageRow(u){
  if(!u)return "";
  let h=`<dt>이번 달 전송량</dt><dd>${hsize(u.bytes||0)} · 요청 ${u.requests||0}건, 파일 ${u.files||0}개 (${esc(u.month)})</dd>`;
  if(u.prev&&u.prev.month)h+=`<dt>지난달 전송량</dt><dd>${hsize(u.prev.bytes||0)} · 요청 ${u.prev.requests||0}건, 파일 ${u.prev.files||0}개 (${esc(u.prev.month)})</dd>`;
  return h;
}
function netRow(n){
  if(!n)return `<dt>인터넷</dt><dd>확인 중…</dd>`;
  if(!n.enabled)return `<dt>인터넷</dt><dd>감시 꺼짐</dd>`;
  let st;
  if(n.online)st='<span class="ok">연결됨</span>';
  else if(!n.webhook_set)st=n.internet?'<span class="ok">인터넷 연결됨</span> · 방 키 없음':'<span class="bad">끊김</span>';
  else if(n.internet)st='<span class="bad">웹훅 서버 접속 불가</span> (인터넷은 연결됨, 서버 방화벽 확인)';
  else st='<span class="bad">끊김</span>';
  return `<dt>인터넷</dt><dd>${st} · ${esc(n.route)}${n.offline_since?" · "+fmt(n.offline_since)+"부터":""}</dd>`;
}
function recentRow(r){
  if(!r)return "";
  const up=x=>x==null?"":(x>=60?Math.floor(x/60)+"분 ":"")+Math.round(x%60)+"초";
  const t={waiting:`확인 중 (부팅 후 ${up(r.deadline_uptime)}까지)`,ok:`<span class="ok">정상</span> · 부팅 ${up(r.confirmed_uptime)} 뒤 새 영상 확인`,
    alert:`<span class="bad">새 영상 없음</span> · 부팅 ${up(r.alert_uptime)} 뒤 알림 보냄`,skipped:"이번 부팅에는 확인하지 않음 (서비스가 늦게 시작됨)",
    off:"꺼짐",error:`<span class="bad">오류: ${esc(r.error||"")}</span>`}[r.state]||esc(r.state);
  return `<dt>부팅 후 녹화</dt><dd>${t}${r.error&&r.state!=="error"?' <span class="bad">('+esc(r.error)+')</span>':""}</dd>`;
}
function powerRow(p){
  if(!p)return `<dt>전원</dt><dd>확인 중…</dd>`;
  if(!p.enabled)return `<dt>전원</dt><dd>감시 꺼짐</dd>`;
  if(!p.available)return `<dt>전원</dt><dd class="bad">상태를 읽을 수 없음</dd>`;
  let h=`<dt>전원</dt><dd>${p.undervoltage?'<span class="bad">전원 부족</span>':'<span class="ok">정상</span>'}`+
    (p.now.filter(x=>x!=="전원 부족").length?` · <span class="bad">${esc(p.now.filter(x=>x!=="전원 부족").join(", "))}</span>`:"")+
    (p.flags?` <span class="hint" style="display:inline">(${esc(p.flags)})</span>`:"")+`</dd>`;
  h+=`<dt>부팅 후 기록</dt><dd>${p.since_boot.length?'<span class="bad">'+esc(p.since_boot.join(", "))+'</span>':"없음"}</dd>`;
  h+=`<dt>감지 횟수</dt><dd>${p.events}회${p.last_event?" · 마지막 "+fmt(p.last_event):""} (서비스 시작 후)</dd>`;
  return h;
}
function load(d){
  gdUrlHint(d.settings);
  const s=d.settings;
  for(const k of bools)$(k).checked=s[k];for(const k of nums)$(k).value=s[k];for(const k of texts)$(k).value=s[k];for(const k of sels)$(k).value=s[k];
}
async function refresh(){
  const r=await fetch("api/status");const d=await r.json();
  if(!loaded){load(d);loaded=true}
  const s=d.status;
  gdRender(d.gdrive);
  const evname=k=>k?k.split("/")[1]:"없음";
  $("latest_sentry_hint").textContent="최근 SentryClips: "+evname(s.latest_sentry)+" · 누르면 현재 설정을 저장하고 보냄";
  $("latest_saved_hint").textContent="최근 SavedClips: "+evname(s.latest_saved)+" · 누르면 현재 설정을 저장하고 보냄";
  $("st").innerHTML=
    `<dt>마지막 확인</dt><dd>${fmt(s.last_scan)} ${s.last_scan_ok===false?'<span class="bad">실패</span>':s.last_scan_ok?'<span class="ok">정상</span>':""}</dd>`+
    `<dt>디스크의 이벤트</dt><dd>${s.events_on_disk}개${s.latest_event?" · 최근 "+esc(s.latest_event):""}</dd>`+
    (s.encrypted_on_disk?`<dt>암호화 영상</dt><dd class="bad">${s.encrypted_on_disk}개 · 차량에서 블랙박스 녹화 암호화를 끄세요</dd>`:"")+
    `<dt>처리 중</dt><dd>${s.working?esc(s.working):"없음"}</dd>`+
    `<dt>발송 대기</dt><dd>${s.pending.length?esc(s.pending.join(", ")):"없음"}</dd>`+
    `<dt>ffmpeg</dt><dd>${s.ffmpeg?'<span class="ok">설치됨</span>':'<span class="bad">없음 (첨부 불가)</span>'}</dd>`+
    netRow(s.net)+
    powerRow(s.power)+
    recentRow(s.recent)+
    (s.failures?`<dt>연속 실패</dt><dd class="bad">${s.failures}회: ${esc(s.last_error||"")}</dd>`:"")+
    `<dt>서비스 시작</dt><dd>${fmt(s.started)}</dd>`+
    `<dt>버전</dt><dd>${esc(s.version||"unknown")}</dd>`+
    usageRow(d.usage);
  $("hist").innerHTML=d.history.length?d.history.map(h=>`<div class="hist"><time>${fmt(h.time)} ${h.ok?'<span class="ok">전송됨</span>':'<span class="bad">실패</span>'}${h.detail?" · "+esc(h.detail):""}</time>${esc(h.message)}</div>`).join(""):'<div class="hint">서비스가 시작된 뒤 보낸 메시지가 없습니다.</div>';
}
function collect(){
  const b={gdrive_webapp_url:$("gdrive_webapp_url").value.trim()};
  for(const k of bools)b[k]=$(k).checked;for(const k of nums)b[k]=Number($(k).value);for(const k of texts)b[k]=$(k).value;for(const k of sels)b[k]=$(k).value;
  return b;
}
async function post(path,body){
  const r=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body||{})});
  let d={};try{d=await r.json()}catch(e){}
  return [r.ok,d];
}
$("f").addEventListener("submit",async e=>{
  e.preventDefault();const [ok,d]=await post("api/settings",collect());
  if(ok)gdUrlHint(d.settings);
  say(ok?"저장했습니다. 바로 적용됩니다.":"저장 실패: "+d.error,ok);refresh();
});
// Test buttons save what is on screen first, so a test always uses the
// settings the user is looking at; a rejected setting stops the test.
function gdUrlHint(st){
  const i=$("gdrive_webapp_url");i.value="";
  i.placeholder=st&&st.gdrive_url_set?"저장됨 ("+st.gdrive_url_tail+") · 바꾸려면 새 주소 입력":"https://script.google.com/macros/s/…/exec";
}
function gdmsg(t,ok,html){const m=$("gdmsg");if(html)m.innerHTML=t;else m.textContent=t;m.className=ok?"ok":"bad"}
function gdRender(g){
  if(!g)return;
  let t=g.url_set?'<span class="ok">웹 앱 주소 설정됨</span>':'<span class="bad">웹 앱 주소 없음</span>';
  const l=g.last;
  if(l)t+=" · 마지막 "+fmt(l.time)+" "+(l.ok?'<span class="ok">성공</span>'+(l.folder?" (폴더 "+esc(l.folder)+")":"")+(l.cleanup_error?' <span class="bad">· 오래된 파일 정리 실패: '+esc(l.cleanup_error)+' — 편집기에서 setup 함수를 한 번 실행해 권한을 승인하세요</span>':""):'<span class="bad">실패: '+esc(l.error||"")+'</span>');
  if(l&&l.storage_free!=null)t+=` · 드라이브 남은 용량 ${(l.storage_free/1073741824).toFixed(1)}GB`+(l.storage_limit?` / ${(l.storage_limit/1073741824).toFixed(0)}GB`:"");
  if(g.script_outdated)t+=` · <span class="bad">웹 앱 스크립트가 오래됐습니다 (v${esc(l.version)} → v${g.expected_version}). <a href="https://github.com/perpet99/tesla_clip-notifier/blob/main/GDRIVE_SETUP.md" target="_blank" rel="noopener">설정 방법</a>의 최신 코드로 바꾸고 다시 배포하세요</span>`;
  $("gdstat").innerHTML=t;
}
function gdDeleteText(x){
  if(!x)return "";
  if(x.error)return `<br><span class="bad">삭제 테스트 실패: ${esc(x.error)}</span>`;
  let t;
  if(x.delete_method==="deleted"&&x.delete_state==="gone")t='<br><span class="ok">삭제 확인: 테스트 파일을 휴지통을 거치지 않고 완전히 지웠습니다</span>';
  else if(x.delete_method==="trashed")t=`<br><span class="bad">완전 삭제가 안 되어 휴지통으로만 옮겼습니다 (휴지통도 용량을 차지함). Apps Script에서 setup 함수를 실행해 권한을 승인한 뒤 새 버전으로 다시 배포하세요${x.delete_error?" · "+esc(x.delete_error):""}</span>`;
  else t=`<br><span class="bad">삭제 실패 (${esc(x.delete_method||"")}/${esc(x.delete_state||"")})${x.delete_error?": "+esc(x.delete_error):""}</span>`;
  const why={space:"남은 용량 부족",age:"보관 기간 지남"}[x.plan_reason]||"";
  t+=x.plan_count?`<br>지금 업로드하면 오래된 파일 ${x.plan_count}개(${hsize(x.plan_bytes||0)})를 지웁니다 · ${why}`:"<br>지금은 정리할 파일이 없습니다";
  if(x.storage_free!=null)t+=` · 남은 용량 ${(x.storage_free/1073741824).toFixed(1)}GB`;
  return t;
}
async function saveForGd(){
  const [ok,d]=await post("api/settings",collect());
  if(!ok){gdmsg("설정 저장 실패: "+(d.error||""),false);return false}
  gdUrlHint(d.settings);return true;
}
$("gdtest").addEventListener("click",async()=>{
  gdmsg("설정 저장 중…",true);if(!await saveForGd())return;
  gdmsg("웹 앱 확인 후 작은 테스트 파일을 올리고, 파일 삭제가 되는지 확인하는 중…",true);
  const [ok,d]=await post("api/gdrive/test");
  if(d.ok)gdmsg(`업로드 성공: <a href="${esc(d.url)}" target="_blank" rel="noopener">${esc(d.url)}</a>`+(d.outdated?' <span class="bad">(웹 앱 스크립트를 최신 코드로 다시 배포하세요'+(d.version<4?" — 삭제 확인은 v4부터":"")+')</span>':"")+gdDeleteText(d.delete),true,true);
  else gdmsg("업로드 실패: "+(d.error||""),false);
  refresh();
});
async function saveForTest(){
  const [ok,d]=await post("api/settings",collect());
  if(!ok)say("설정 저장 실패로 테스트하지 않았습니다: "+(d.error||""),false);
  return ok;
}
$("reset").addEventListener("click",async()=>{
  if(!confirm("모든 설정을 기본값으로 되돌릴까요?\n\nIris 웹훅 주소, 인증서 검증, 구글 드라이브 웹 앱 주소는 그대로 둡니다.\n저장하지 않은 화면의 변경 내용도 사라집니다."))return;
  const [ok,d]=await post("api/settings/reset");
  if(ok)load(d);
  say(ok?"기본값으로 되돌렸습니다. 바로 적용됩니다.":"되돌리기 실패: "+(d.error||""),ok);refresh();
});
$("test").addEventListener("click",async()=>{
  say("설정 저장 중…",true);if(!await saveForTest())return;
  say("저장했습니다. 보내는 중…",true);const [ok,d]=await post("api/test");
  say(d.ok?"설정을 저장하고 테스트 메시지를 보냈습니다.":"전송 실패: "+(d.error||""),d.ok);refresh();
});
for(const kind of ["SentryClips","SavedClips"])$(kind==="SentryClips"?"testev_sentry":"testev_saved").addEventListener("click",async()=>{
  say("설정 저장 중…",true);if(!await saveForTest())return;
  const [ok,d]=await post("api/test-event",{kind});
  say(ok?`설정을 저장하고 ${d.event} 이벤트로 테스트를 시작했습니다. 진행 상황은 아래에 표시됩니다.`:"시작 실패: "+d.error,ok);refresh();
});
function vsay(t,ok){const m=$("vmsg");m.textContent=t;m.className=ok?"ok":"bad"}
let vlatest=null,vpoll=null;
async function vcheck(force){
  $("vupdate").style.display="none";
  let d;try{d=await (await fetch("api/update/check"+(force?"?force=1":""))).json()}catch(e){vsay("버전 확인 실패",false);return}
  vlatest=d.latest;
  const st={latest:'<span class="ok">최신 버전입니다</span>',outdated:`<span class="bad">새 버전이 있습니다${d.behind?" ("+d.behind+"개 커밋)":""}</span>`,unknown:'<span class="bad">설치 버전을 알 수 없어 비교할 수 없습니다</span>',error:'<span class="bad">GitHub 확인 실패: '+esc(d.error||"")+'</span>'}[d.status]||"";
  $("ver").innerHTML=`<dt>설치된 버전</dt><dd>${esc(d.current)}</dd>`+
    (d.latest?`<dt>최신 버전</dt><dd>${esc(d.latest)} · ${esc((d.latest_date||"").replace("T"," ").replace("Z"," UTC"))}<br><span class="hint" style="display:inline">${esc(d.latest_message||"")}</span></dd>`:"")+
    `<dt>상태</dt><dd>${st}</dd>`;
  $("vcommits").innerHTML=(d.commits||[]).slice().reverse().map(c=>`<li><code>${esc(c.sha)}</code> ${esc(c.message)}</li>`).join("");
  if(d.status==="outdated"||d.status==="unknown")$("vupdate").style.display="";
}
async function vwatch(){
  let d;try{d=await (await fetch("api/update/status")).json()}catch(e){vsay("서비스 재시작 중…",true);return}
  if(!("running" in d)){  // now running a version without this API: it was installed
    clearInterval(vpoll);vpoll=null;vsay("업데이트 완료. 잠시 후 새로 고칩니다.",true);setTimeout(()=>location.reload(),4000);return}
  $("vlog").style.display="";$("vlog").textContent=d.log;$("vlog").scrollTop=1e9;
  if(d.running){vsay("업데이트 중…",true);return}
  clearInterval(vpoll);vpoll=null;
  const okDone=/clip-notifier \S+ installed/.test(d.log)&&/== exit 0/.test(d.log);
  vsay(okDone?`업데이트 완료 (${d.current}). 잠시 후 새로 고칩니다.`:"업데이트가 실패했거나 중단됐습니다. 로그를 확인하세요.",okDone);
  if(okDone)setTimeout(()=>location.reload(),4000);
}
$("vcheck").addEventListener("click",()=>{vsay("",true);vcheck(true)});
$("vupdate").addEventListener("click",async()=>{
  if(!confirm(`${vlatest||"최신"} 버전으로 업데이트할까요?\n설치 중 clip-notifier가 잠시 재시작됩니다.`))return;
  $("vupdate").style.display="none";vsay("업데이트를 시작합니다…",true);
  const [ok,d]=await post("api/update/run");
  if(!ok){vsay("시작 실패: "+(d.error||""),false);$("vupdate").style.display="";return}
  vpoll=setInterval(vwatch,2000);vwatch();
});
vcheck(false);
fetch("api/update/status").then(r=>r.json()).then(d=>{if(d.running){vpoll=setInterval(vwatch,2000);vwatch()}}).catch(()=>{});
refresh();setInterval(refresh,3000);
</script></body></html>
"""

PAGE = PAGE.replace("__IRIS_DEFAULT__", DEFAULT_IRIS_SERVER)

LOGS_PAGE = r"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Clip Notifier · 로그</title>
<style>
:root{color-scheme:light dark;--bg:#f6f7f9;--card:#fff;--fg:#1d2330;--mute:#6b7280;--line:#e3e6eb;--grid:#eef0f3;--acc:#2563eb;--ok:#15803d;--bad:#dc2626;--warn:#d97706}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#181b21;--fg:#e6e8ec;--mute:#9aa1ad;--line:#2a2f38;--grid:#22262e;--acc:#60a5fa;--ok:#4ade80;--bad:#f87171;--warn:#fbbf24}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:960px;margin:0 auto;padding:20px 16px 48px}
h1{font-size:20px;margin:4px 0 16px;display:flex;justify-content:space-between;align-items:baseline}h1 a{font-size:14px;font-weight:normal}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.05em;color:var(--mute);margin:0 0 10px}
a{color:var(--acc)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:14px}
.bar{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.bar button{font:inherit;font-size:14px;padding:5px 12px;border-radius:8px;border:1px solid var(--line);background:transparent;color:inherit;cursor:pointer}
.bar button[aria-pressed=true]{background:var(--acc);border-color:var(--acc);color:#fff}
.bar .sp{flex:1}.hint{color:var(--mute);font-size:12.5px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin-top:12px}
.tile{border:1px solid var(--line);border-radius:10px;padding:8px 12px}
.tile .k{font-size:12.5px;color:var(--mute)}.tile .v{font-size:22px;font-weight:600;font-variant-numeric:tabular-nums}
.tile .s{font-size:12px;color:var(--mute)}
.chart{position:relative;margin-top:6px}.chart+h3{margin-top:18px}
h3{font-size:14px;margin:0;display:flex;justify-content:space-between;gap:8px}h3 span{font-weight:normal;color:var(--mute);font-size:12.5px}
svg{display:block;width:100%;overflow:visible;touch-action:pan-y}
svg text{fill:var(--mute);font-size:11px;font-variant-numeric:tabular-nums}
.tip{position:absolute;pointer-events:none;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:6px 9px;font-size:12.5px;white-space:nowrap;box-shadow:0 2px 8px rgba(0,0,0,.15);display:none;z-index:2}
.tip b{font-variant-numeric:tabular-nums}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12.5px;color:var(--mute);margin-top:8px}
.legend i{display:inline-block;width:12px;height:12px;border-radius:3px;vertical-align:-2px;margin-right:5px}
.empty{color:var(--mute);padding:30px 0;text-align:center}
#log{max-height:520px;overflow:auto;font:12px/1.45 ui-monospace,SFMono-Regular,Consolas,monospace;white-space:pre-wrap;word-break:break-all;background:rgba(127,127,127,.08);border-radius:8px;padding:8px;margin-top:10px}
#log .e{color:var(--bad)}#log .w{color:var(--warn)}#log .o{color:var(--ok)}
select,input[type=search]{padding:5px 8px;border:1px solid var(--line);border-radius:8px;background:transparent;color:inherit;font:inherit;font-size:14px}
select option{background:var(--card)}
</style></head><body><main>
<h1>그래프 · 로그 <a href="./">← 설정</a></h1>
<section class="card">
<div class="bar" id="ranges"></div>
<div class="tiles" id="tiles"></div>
</section>
<section class="card" id="charts"><h2>온도 · 전압</h2><div class="empty">불러오는 중…</div></section>
<section class="card"><h2>서비스 로그</h2>
<div class="bar"><select id="date"></select><input type="search" id="q" placeholder="검색 (예: undervoltage, sent)"><label class="hint"><input type="checkbox" id="onlyimp"> 중요한 줄만</label><span class="sp"></span><span class="hint" id="lcount"></span></div>
<div id="log"></div>
</section>
</main><script>
const $=id=>document.getElementById(id);
const RANGES=[["1h","1시간"],["6h","6시간"],["24h","24시간"],["3d","3일"],["7d","7일"],["30d","30일"]];
let range=localStorage.getItem("cn_range")||"24h",data=null,hoverI=null;
const esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const pad=n=>String(n).padStart(2,"0");
function tlabel(t,span){const d=new Date(t*1000);const hm=pad(d.getHours())+":"+pad(d.getMinutes());return span>2*86400?(d.getMonth()+1)+"/"+d.getDate()+(span<=7*86400?" "+pad(d.getHours())+"시":""):hm}
function tfull(t){const d=new Date(t*1000);return (d.getMonth()+1)+"/"+d.getDate()+" "+pad(d.getHours())+":"+pad(d.getMinutes())}
const CHARTS=[
 {key:"temp",min:"temp_min",max:"temp_max",title:"CPU 온도",unit:"°C",dec:1,floor:30,ceil:85,ref:[80,"온도 제한 80°C"]},
 {key:"volt",min:"volt_min",max:"volt_max",title:"코어 전압",unit:"V",dec:3,note:"Pi 4는 5V 입력 전압을 직접 잴 수 없어, 빨간 구간(전원 부족 플래그)이 입력 전원 상태입니다"},
 {key:"cpu",max:"cpu_max",title:"CPU 사용률",unit:"%",dec:0,floor:0,ceil:100,fixed:true},
 {key:"mem",title:"메모리 사용률",unit:"%",dec:0,floor:0,ceil:100,fixed:true},
];
function renderRanges(){
  $("ranges").innerHTML=RANGES.map(([k,l])=>`<button type="button" data-r="${k}" aria-pressed="${k===range}">${l}</button>`).join("")+
    `<span class="sp"></span><a class="hint" id="csv" href="api/metrics.csv?range=${range}" download="clip-notifier-${range}.csv">CSV 받기</a>`;
  for(const b of $("ranges").querySelectorAll("button"))b.onclick=()=>{range=b.dataset.r;localStorage.setItem("cn_range",range);renderRanges();loadMetrics()};
}
function tile(k,v,s,cls){return `<div class="tile"><div class="k">${k}</div><div class="v ${cls||""}">${v}</div>${s?`<div class="s">${s}</div>`:""}</div>`}
function fmtv(v,dec,unit){return v==null?"–":Number(v).toFixed(dec)+unit}
function renderTiles(){
  const L=data.latest||{},S=data.summary;const rl=RANGES.find(r=>r[0]===range)[1];
  const thr=L.flags!=null&&(L.flags&0xE),uv=L.flags!=null&&(L.flags&1);
  $("tiles").innerHTML=
    tile("현재 온도",fmtv(L.temp,1,"°C"),L.t?tfull(L.t)+" 기준":"기록 없음",L.temp>=80?"bad":"")+
    tile("코어 전압",fmtv(L.volt,3,"V"),uv?'<span style="color:var(--bad)">⚠ 지금 전원 부족</span>':(thr?'<span style="color:var(--warn)">⚠ 스로틀 중</span>':"전원 정상"))+
    tile("CPU · 메모리",fmtv(L.cpu,0,"%")+" · "+fmtv(L.mem,0,"%"),"")+
    tile(rl+" 최고 온도",fmtv(S.temp_max,1,"°C"),"평균 "+fmtv(S.temp_avg,1,"°C"),S.temp_max>=80?"bad":"")+
    tile(rl+" 전원 부족",S.dips+"회",S.throttled?"스로틀 기록 "+S.throttled+"회":"스로틀 없음",S.dips?"bad":"");
}
function niceTicks(lo,hi,n){const span=hi-lo||1;const step0=span/n;const mag=Math.pow(10,Math.floor(Math.log10(step0)));const step=[1,2,2.5,5,10].map(m=>m*mag).find(s=>s>=step0);const out=[];for(let v=Math.ceil(lo/step)*step;v<=hi+1e-9;v+=step)out.push(+v.toFixed(6));return out}
function timeTicks(t0,t1,w){const span=t1-t0;const n=Math.max(2,Math.floor(w/90));const steps=[600,1800,3600,7200,10800,21600,43200,86400,172800,604800];const st=steps.find(s=>span/s<=n)||604800;const off=new Date().getTimezoneOffset()*60;const out=[];for(let t=Math.ceil((t0-off)/st)*st+off;t<t1;t+=st)out.push(t);return out}
function chartsHTML(){
  if(!data.series.t.length)return `<h2>온도 · 전압</h2><div class="empty">이 기간에 기록이 없습니다. 설정의 '기록'이 켜져 있으면 ${Math.round(data.interval)}초마다 쌓입니다.</div>`;
  return `<h2>온도 · 전압</h2>`+CHARTS.map((c,i)=>`<h3>${c.title} <span id="cv${i}"></span></h3><div class="chart" id="c${i}"><svg></svg><div class="tip"></div></div>`+(c.note?`<div class="hint" style="margin:2px 0 6px">${c.note}</div>`:"")).join("")+
    `<div class="legend"><span><i style="background:var(--acc)"></i>평균</span><span><i style="background:var(--acc);opacity:.2"></i>구간 최소–최대</span><span><i style="background:var(--bad);opacity:.35"></i>전원 부족</span><span><i style="background:var(--warn);opacity:.35"></i>스로틀(클럭·온도 제한)</span><span>· 끊긴 선 = 기록 없음(Pi 꺼짐)</span></div>`;
}
const H=150,M={l:44,r:8,t:8,b:22};
function draw(){
  $("charts").innerHTML=chartsHTML();
  if(!data.series.t.length)return;
  const S=data.series,T=S.t,t0=data.from,t1=data.to;
  const gap=Math.max(data.interval*3,data.bucket*2.5);
  CHARTS.forEach((c,i)=>{
    const box=$("c"+i),svg=box.querySelector("svg"),W=box.clientWidth||600;
    svg.setAttribute("viewBox",`0 0 ${W} ${H}`);svg.setAttribute("height",H);
    const vals=[].concat(S[c.key],c.min?S[c.min]:[],c.max?S[c.max]:[]).filter(v=>v!=null);
    let lo=Math.min(...vals),hi=Math.max(...vals);
    if(!vals.length){lo=0;hi=1}
    if(c.fixed){lo=c.floor;hi=c.ceil}else{const p=(hi-lo)*.15||Math.max(Math.abs(hi)*.02,.5);lo-=p;hi+=p;if(c.ref&&hi>=c.ref[0]-8)hi=Math.max(hi,c.ref[0]+2)}
    const ticks=niceTicks(lo,hi,4);lo=Math.min(lo,ticks[0]);hi=Math.max(hi,ticks[ticks.length-1]);
    const x=t=>M.l+(t-t0)/(t1-t0)*(W-M.l-M.r),y=v=>M.t+(1-(v-lo)/(hi-lo))*(H-M.t-M.b);
    let g="";
    // flag bands first, under everything
    const bw=Math.max(2,(W-M.l-M.r)*data.bucket/(t1-t0));
    T.forEach((t,j)=>{if(S.uv[j])g+=`<rect x="${x(t)-bw/2}" y="${M.t}" width="${bw}" height="${H-M.t-M.b}" fill="var(--bad)" opacity=".3"/>`;else if(S.throttle[j])g+=`<rect x="${x(t)-bw/2}" y="${M.t}" width="${bw}" height="${H-M.t-M.b}" fill="var(--warn)" opacity=".3"/>`});
    for(const v of ticks)g+=`<line x1="${M.l}" x2="${W-M.r}" y1="${y(v)}" y2="${y(v)}" stroke="var(--grid)"/><text x="${M.l-6}" y="${y(v)+4}" text-anchor="end">${+v.toFixed(c.dec>1?2:c.dec)}</text>`;
    for(const t of timeTicks(t0,t1,W))g+=`<text x="${x(t)}" y="${H-6}" text-anchor="middle">${tlabel(t,t1-t0)}</text>`;
    g+=`<line x1="${M.l}" x2="${W-M.r}" y1="${H-M.b}" y2="${H-M.b}" stroke="var(--line)"/>`;
    if(c.ref&&c.ref[0]<=hi)g+=`<line x1="${M.l}" x2="${W-M.r}" y1="${y(c.ref[0])}" y2="${y(c.ref[0])}" stroke="var(--bad)" stroke-dasharray="4 4" opacity=".7"/><text x="${W-M.r}" y="${y(c.ref[0])-4}" text-anchor="end">${c.ref[1]}</text>`;
    // segments split at gaps / missing values
    const segs=[];let cur=[];
    T.forEach((t,j)=>{const v=S[c.key][j];if(v==null||(cur.length&&t-T[cur[cur.length-1]]>gap)){if(cur.length)segs.push(cur);cur=[]}if(v!=null)cur.push(j)});
    if(cur.length)segs.push(cur);
    for(const sg of segs){
      if(c.min||c.max){const top=sg.map(j=>`${x(T[j])},${y(c.max?S[c.max][j]:S[c.key][j])}`),bot=sg.slice().reverse().map(j=>`${x(T[j])},${y(c.min?S[c.min][j]:S[c.key][j])}`);g+=`<polygon points="${top.concat(bot).join(" ")}" fill="var(--acc)" opacity=".18"/>`}
      if(sg.length===1)g+=`<circle cx="${x(T[sg[0]])}" cy="${y(S[c.key][sg[0]])}" r="2.5" fill="var(--acc)"/>`;
      else g+=`<polyline points="${sg.map(j=>`${x(T[j])},${y(S[c.key][j])}`).join(" ")}" fill="none" stroke="var(--acc)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
    }
    g+=`<line class="xh" y1="${M.t}" y2="${H-M.b}" stroke="var(--fg)" opacity=".35" style="display:none"/><circle class="dot" r="4" fill="var(--acc)" stroke="var(--card)" stroke-width="2" style="display:none"/>`;
    svg.innerHTML=g;svg._x=x;svg._y=y;svg._W=W;
    const move=e=>{const r=svg.getBoundingClientRect();const px=(e.clientX-r.left)*W/r.width;const t=t0+(px-M.l)/(W-M.l-M.r)*(t1-t0);
      let best=0,bd=1e18;T.forEach((tt,j)=>{const d=Math.abs(tt-t);if(d<bd){bd=d;best=j}});hover(bd<=gap?best:null)};
    svg.onpointermove=move;svg.onpointerdown=move;svg.onpointerleave=()=>hover(null);
  });
  hover(hoverI);
}
function hover(j){
  hoverI=j;const S=data.series;
  CHARTS.forEach((c,i)=>{
    const box=$("c"+i);if(!box)return;const svg=box.querySelector("svg"),tip=box.querySelector(".tip"),xh=svg.querySelector(".xh"),dot=svg.querySelector(".dot");
    if(j==null||j>=S.t.length){xh.style.display=dot.style.display=tip.style.display="none";$("cv"+i).textContent="";return}
    const t=S.t[j],v=S[c.key][j],X=svg._x(t);
    xh.setAttribute("x1",X);xh.setAttribute("x2",X);xh.style.display="";
    if(v!=null){dot.setAttribute("cx",X);dot.setAttribute("cy",svg._y(v));dot.style.display=""}else dot.style.display="none";
    let h=`${tfull(t)}<br><b>${fmtv(v,c.dec,c.unit)}</b>`;
    if(S.n[j]>1&&(c.min||c.max))h+=` <span class="hint">(${c.min?fmtv(S[c.min][j],c.dec,""):""}${c.min&&c.max?"–":""}${c.max?(c.min?"":"최고 ")+fmtv(S[c.max][j],c.dec,c.unit):""})</span>`;
    if(i===0){if(S.uv[j])h+=`<br><span style="color:var(--bad)">⚠ 전원 부족${S.dips[j]?" "+S.dips[j]+"회":""}</span>`;if(S.throttle[j])h+=`<br><span style="color:var(--warn)">⚠ 스로틀</span>`}
    tip.innerHTML=h;tip.style.display="block";
    const rw=box.clientWidth,px=X*rw/svg._W;tip.style.top="4px";
    tip.style.left=(px>rw*.6?px-tip.offsetWidth-10:px+10)+"px";
    $("cv"+i).textContent=fmtv(v,c.dec,c.unit);
  });
}
async function loadMetrics(){
  try{data=await (await fetch("api/metrics?range="+range)).json()}catch(e){$("charts").innerHTML='<h2>온도 · 전압</h2><div class="empty">불러오기 실패</div>';return}
  hoverI=null;renderTiles();draw();
}
let lastW=0;window.addEventListener("resize",()=>{const w=$("charts").clientWidth;if(data&&w!==lastW){lastW=w;draw()}});
// ---- log viewer
let logData=null;
const IMP=/(fail|error|undervoltage|offline|online|recovered|sent|new event|starting|encrypt|update|실패|오류)/i;
function lineClass(l){return /(fail|error|traceback|실패|오류)/i.test(l)?"e":/(undervoltage|offline|encrypt)/i.test(l)?"w":/(sent|recovered|online|starting)/i.test(l)?"o":""}
function renderLog(){
  if(!logData)return;
  const q=$("q").value.trim().toLowerCase(),imp=$("onlyimp").checked;
  const lines=logData.lines.filter(l=>(!q||l.toLowerCase().includes(q))&&(!imp||IMP.test(l)));
  const el=$("log"),atEnd=el.scrollTop+el.clientHeight>=el.scrollHeight-20;
  el.innerHTML=lines.length?lines.map(l=>{const c=lineClass(l);return c?`<span class="${c}">${esc(l)}</span>`:esc(l)}).join("\n"):'<span class="hint">'+(logData.date?"일치하는 줄이 없습니다":"아직 로그 파일이 없습니다 (이 버전 설치 후부터 저장)")+'</span>';
  $("lcount").textContent=logData.date?`${lines.length}줄`+(logData.truncated?` (마지막 ${logData.lines.length}줄만, 전체 ${logData.total}줄)`:""):"";
  if(atEnd||!el._init){el.scrollTop=el.scrollHeight;el._init=1}
}
async function loadLogs(keep){
  const sel=$("date");const want=keep&&sel.value?"?date="+sel.value:"";
  try{logData=await (await fetch("api/logs"+want)).json()}catch(e){return}
  sel.innerHTML=logData.dates.map(d=>`<option${d===logData.date?" selected":""}>${d}</option>`).join("")||"<option>로그 없음</option>";
  renderLog();
}
$("date").onchange=()=>{$("log")._init=0;loadLogs(true)};$("q").oninput=renderLog;$("onlyimp").onchange=renderLog;
renderRanges();loadMetrics();loadLogs(false);
setInterval(()=>{if(["1h","6h","24h"].includes(range))loadMetrics();if(logData&&logData.date===(logData.dates[0]||null))loadLogs(true)},30000);
</script></body></html>
"""


def start_web(shared, bind, port):
    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "clip-notifier"

        def log_message(self, fmt, *a):  # keep the journal quiet
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path in ("/", "/index.html"):
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/status":
                self._send(200, shared.snapshot())
            elif path == "/api/update/check":
                self._send(200, check_update(force="force=1" in self.path))
            elif path == "/api/update/status":
                self._send(200, update_status())
            elif path in ("/logs", "/logs.html"):
                self._send(200, LOGS_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/metrics":
                self._send(200, metrics_api(query, shared.get_settings()["metrics_interval"]))
            elif path == "/api/metrics.csv":
                self._send(200, metrics_csv(query), "text/csv; charset=utf-8")
            elif path == "/api/logs":
                self._send(200, logs_api(query))
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length") or 0)
            if length > 16384:
                self._send(413, {"error": "request too large"})
                return
            body = self.rfile.read(length)
            if path == "/api/settings":
                try:
                    new = shared.update_settings(json.loads(body or b"{}"))
                    self._send(200, {"settings": public_settings(new)})
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
            elif path == "/api/settings/reset":
                self._send(200, {"settings": public_settings(shared.reset_settings())})
            elif path == "/api/test":
                s = shared.get_settings()
                text = title_prefix(s) + "clip-notifier 테스트 메시지"
                try:
                    iris_send_text(s, text)
                    shared.add_history(text, True)
                    self._send(200, {"ok": True})
                except SendError as exc:
                    shared.add_history(text, False, str(exc))
                    self._send(200, {"ok": False, "error": str(exc)})
            elif path == "/api/test-event":
                # Optional {"kind": "SentryClips" | "SavedClips"}: the newest
                # event of that type; otherwise the newest of any type.
                try:
                    kind = (json.loads(body or b"{}") or {}).get("kind")
                except ValueError:
                    kind = None
                st = shared.snapshot()["status"]
                latest = {"SentryClips": st.get("latest_sentry"),
                          "SavedClips": st.get("latest_saved")}.get(kind, st["latest_event"])
                if not latest:
                    self._send(400, {"error": "디스크에 %s 이벤트가 없습니다" % (kind or "")})
                    return
                shared.jobs.put(("process", [latest], True))
                self._send(200, {"event": latest})
            elif path == "/api/gdrive/test":
                s = shared.get_settings()
                tmp = os.path.join(tempfile.gettempdir(), "clip-notifier-drive-test.txt")
                try:
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write("clip-notifier Google Drive upload test %s\n"
                                % time.strftime("%Y-%m-%d %H:%M:%S"))
                    version = gdrive_ping(s)
                    url = gdrive_upload(s, tmp, "clip-notifier-test-%s.txt"
                                        % time.strftime("%Y%m%d-%H%M%S"), "text/plain")
                    res = {"ok": True, "url": url, "version": version,
                           "outdated": (version or 0) < GDRIVE_SCRIPT_VERSION}
                    if (version or 0) >= 4:
                        try:
                            res["delete"] = gdrive_selftest(s)
                        except SendError as exc:
                            res["delete"] = {"error": str(exc)}
                    self._send(200, res)
                except SendError as exc:
                    self._send(200, {"ok": False, "error": str(exc)})
                finally:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
            elif path == "/api/update/run":
                try:
                    self._send(200, {"started": True, "target": start_update()})
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
            else:
                self._send(404, {"error": "not found"})

    server = http.server.ThreadingHTTPServer((bind, port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
    return server


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--image", default=os.environ.get("CLIP_NOTIFIER_IMAGE", DEFAULT_IMAGE))
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run")
    r.add_argument("--state", default=os.environ.get("CLIP_NOTIFIER_STATE", DEFAULT_STATE))
    r.add_argument("--forget-after", type=float, default=7 * 86400)
    r.add_argument("--web-bind", default=os.environ.get("CLIP_NOTIFIER_WEB_BIND", "0.0.0.0"))
    r.add_argument("--web-port", type=int, default=int(os.environ.get("CLIP_NOTIFIER_WEB_PORT", 8091)))

    ls = sub.add_parser("ls")
    ls.add_argument("path", nargs="?", default="")
    cat = sub.add_parser("cat")
    cat.add_argument("path")
    sub.add_parser("scan")
    t = sub.add_parser("test-notify")
    t.add_argument("--url", default=os.environ.get("CLIP_NOTIFIER_IRIS_URL", ""),
                   help="full webhook URL: https://host:5443/api/webhooks/ROOM")

    args = p.parse_args()
    if args.cmd == "run":
        run(args)
    elif args.cmd == "ls":
        img = Image(args.image)
        try:
            fs = open_camfs(img)
            print("# %s" % type(fs).__name__)
            for e in sorted(fs.list_path(args.path), key=lambda e: e.name):
                print("%s %12d %s" % ("d" if e.is_dir else "-", e.size, e.name))
        finally:
            img.close()
    elif args.cmd == "cat":
        img = Image(args.image)
        try:
            sys.stdout.buffer.write(open_camfs(img).read_file(args.path))
        finally:
            img.close()
    elif args.cmd == "scan":
        for k in sorted(scan_events(args.image)):
            print(k)
    elif args.cmd == "test-notify":
        s = default_settings()
        s["iris_server"], s["iris_room"] = split_iris_url(args.url)
        try:
            iris_send_text(s, title_prefix(s) + "clip-notifier 테스트 메시지")
            print("sent")
        except SendError as exc:
            print("failed: %s" % exc)
            sys.exit(1)


if __name__ == "__main__":
    main()
