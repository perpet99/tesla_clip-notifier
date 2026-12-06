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


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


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
DEFAULT_IRIS_URL = ""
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
    "iris_url":        ("text", 500, None),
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
    "gdrive_client_id": ("text", 200, None),
    "gdrive_client_secret": ("text", 200, None),
    "gdrive_folder":   ("text", 100, None),
    "gdrive_share":    ("bool", None, None),
    "layout_sentry":   ("enum", ("grid", "front", "both"), None),
    "layout_saved":    ("enum", ("grid", "front", "both"), None),
    "power_check":     ("bool", None, None),
    "power_interval":  ("num", 2, 600),
    "power_cooldown":  ("num", 1, 120),
    "net_notify":      ("bool", None, None),
    "net_interval":    ("num", 10, 600),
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
        "iris_url": env("CLIP_NOTIFIER_IRIS_URL", DEFAULT_IRIS_URL),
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
        "gdrive_client_id": "",
        "gdrive_client_secret": "",
        "gdrive_folder": "SentryUSB",
        "gdrive_share": False,     # anyone with the link may view
        "power_check": True,
        "power_interval": 5.0,     # seconds between checks
        "power_cooldown": 10.0,    # minutes without undervoltage before "recovered"
        "net_notify": True,
        "net_interval": 30.0,      # seconds between connectivity checks
    }


def validate_settings(raw, base):
    """Merge `raw` into a copy of `base`; raise ValueError on bad input.
    Unknown keys in a stored file are dropped (older/newer versions)."""
    if not isinstance(raw, dict):
        raise ValueError("settings must be an object")
    out = dict(base)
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
            if key == "iris_url" and val and not re.match(r"^https?://", val):
                raise ValueError("iris_url must start with http:// or https://")
        elif kind == "enum":
            if val not in a:
                raise ValueError("%s must be one of %s" % (key, ", ".join(a)))
        elif kind == "list":
            if not isinstance(val, list) or any(v not in a for v in val):
                raise ValueError("%s must be a list of %s" % (key, ", ".join(a)))
            val = [c for c in a if c in val]
        out[key] = val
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
        raise SendError("Iris 웹훅 주소가 설정되지 않았습니다")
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
    return _post(settings["iris_url"], settings["iris_verify_tls"], body,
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
    return _post(settings["iris_url"], settings["iris_verify_tls"], b"".join(parts),
                 "multipart/form-data; boundary=%s" % boundary, 300, nfiles=len(files))


# --------------------------------------------------------------------------
# Google Drive (optional): upload to the user's own Drive, notify a link
# --------------------------------------------------------------------------
# OAuth "limited input device" flow: the web page shows a code that the user
# enters at google.com/device. Scope drive.file only lets clip-notifier see
# the files and folder it created itself, nothing else in the Drive.

GDRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
GDRIVE_TOKEN_FILE = os.path.join(os.path.dirname(DEFAULT_STATE), "gdrive_token.json")
OAUTH_DEVICE_URL = "https://oauth2.googleapis.com/device/code"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
OAUTH_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_MIME = "application/vnd.google-apps.folder"

_gdrive_lock = threading.Lock()
_gdrive_flow = {}       # device flow shown on the web page: state, user_code, url, ...


def _write_private_json(path, data):
    """Write JSON readable by root only (it holds OAuth secrets/tokens)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def gdrive_tokens():
    try:
        with open(GDRIVE_TOKEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _http_json(method, url, data=None, headers=None, timeout=30):
    """(status, response headers, parsed JSON or {}); HTTP errors return
    their status instead of raising, network errors raise SendError."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status, hdrs = resp.status, resp.headers
    except urllib.error.HTTPError as exc:
        raw, status, hdrs = exc.read(), exc.code, exc.headers
    except (urllib.error.URLError, OSError) as exc:
        raise SendError("구글 연결 실패: %s" % getattr(exc, "reason", exc)) from None
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        body = {"error": raw.decode("utf-8", "replace")[:200]}
    return status, hdrs, body


def _form(fields):
    return (urllib.parse.urlencode(fields).encode("ascii"),
            {"Content-Type": "application/x-www-form-urlencoded"})


def _google_error(body):
    err = body.get("error")
    if isinstance(err, dict):
        return err.get("message") or json.dumps(err)[:200]
    return body.get("error_description") or err or "알 수 없는 오류"


def gdrive_start_connect(client_id, client_secret):
    """Begin the device flow; a background thread waits for the user to
    approve and stores the refresh token. Returns the code to show."""
    if not client_id or not client_secret:
        raise ValueError("클라이언트 ID와 클라이언트 보안 비밀번호를 먼저 입력하고 저장하세요")
    body, hdrs = _form({"client_id": client_id, "scope": GDRIVE_SCOPE})
    status, _, d = _http_json("POST", OAUTH_DEVICE_URL, body, hdrs)
    if status != 200:
        raise ValueError("구글 연결 시작 실패: %s" % _google_error(d))
    flow = {"state": "pending", "user_code": d["user_code"],
            "url": d.get("verification_url") or d.get("verification_uri"),
            "expires": time.time() + int(d.get("expires_in", 1800)), "error": None}
    with _gdrive_lock:
        _gdrive_flow.clear()
        _gdrive_flow.update(flow)
    threading.Thread(target=_gdrive_poll, name="gdrive-auth", daemon=True,
                     args=(client_id, client_secret, d["device_code"],
                           int(d.get("interval", 5)), flow["expires"])).start()
    log("google drive: device flow started")
    return dict(flow)


def _gdrive_poll(client_id, client_secret, device_code, interval, expires):
    def finish(state, error=None):
        with _gdrive_lock:
            if _gdrive_flow.get("expires") == expires:   # not superseded
                _gdrive_flow.update(state=state, error=error)
    while time.time() < expires:
        time.sleep(interval)
        body, hdrs = _form({"client_id": client_id, "client_secret": client_secret,
                            "device_code": device_code,
                            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        try:
            status, _, d = _http_json("POST", OAUTH_TOKEN_URL, body, hdrs)
        except SendError:
            continue
        if status == 200 and d.get("refresh_token"):
            data = {"client_id": client_id, "refresh_token": d["refresh_token"],
                    "access_token": d.get("access_token"),
                    "expiry": time.time() + int(d.get("expires_in", 3600)) - 60,
                    "connected": time.time()}
            try:
                st, _, about = _http_json("GET", DRIVE_API + "/about?fields=user",
                                          headers={"Authorization": "Bearer " + d["access_token"]})
                if st == 200:
                    data["email"] = (about.get("user") or {}).get("emailAddress")
            except SendError:
                pass
            with _gdrive_lock:
                _write_private_json(GDRIVE_TOKEN_FILE, data)
            finish("connected")
            log("google drive: connected%s" % (" as " + data["email"] if data.get("email") else ""))
            return
        err = d.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        finish("error", {"access_denied": "사용자가 거부했습니다",
                         "expired_token": "코드가 만료됐습니다"}.get(err, _google_error(d)))
        return
    finish("error", "코드가 만료됐습니다")


def gdrive_disconnect():
    tok = gdrive_tokens()
    if tok.get("refresh_token"):
        try:
            body, hdrs = _form({"token": tok["refresh_token"]})
            _http_json("POST", OAUTH_REVOKE_URL, body, hdrs, timeout=10)
        except SendError:
            pass
    with _gdrive_lock:
        try:
            os.remove(GDRIVE_TOKEN_FILE)
        except FileNotFoundError:
            pass
        _gdrive_flow.clear()
    log("google drive: disconnected")


def gdrive_status():
    tok = gdrive_tokens()
    with _gdrive_lock:
        flow = dict(_gdrive_flow)
    if flow.get("state") == "pending" and time.time() > flow.get("expires", 0):
        flow.update(state="error", error="코드가 만료됐습니다")
    return {"connected": bool(tok.get("refresh_token")), "email": tok.get("email"),
            "folder": tok.get("folder_name"), "flow": flow or None}


def _gdrive_access_token(s):
    with _gdrive_lock:
        tok = gdrive_tokens()
        if not tok.get("refresh_token"):
            raise SendError("구글 드라이브가 연결되지 않았습니다 (웹 설정에서 '구글 계정 연결')")
        if tok.get("access_token") and time.time() < tok.get("expiry", 0):
            return tok["access_token"]
        body, hdrs = _form({"client_id": s["gdrive_client_id"],
                            "client_secret": s["gdrive_client_secret"],
                            "refresh_token": tok["refresh_token"],
                            "grant_type": "refresh_token"})
        status, _, d = _http_json("POST", OAUTH_TOKEN_URL, body, hdrs)
        if status != 200 or not d.get("access_token"):
            if d.get("error") == "invalid_grant":
                raise SendError("구글 연결이 만료됐습니다. 웹 설정에서 다시 연결하세요")
            raise SendError("구글 인증 갱신 실패: %s" % _google_error(d))
        tok.update(access_token=d["access_token"],
                   expiry=time.time() + int(d.get("expires_in", 3600)) - 60)
        _write_private_json(GDRIVE_TOKEN_FILE, tok)
        return tok["access_token"]


def _gdrive_folder(s, auth):
    """Id of the upload folder (created on first use, then cached)."""
    name = (s.get("gdrive_folder") or "SentryUSB").strip()
    tok = gdrive_tokens()
    if tok.get("folder_id") and tok.get("folder_name") == name:
        return tok["folder_id"]
    q = "name = '%s' and mimeType = '%s' and trashed = false" % (
        name.replace("\\", "\\\\").replace("'", "\\'"), FOLDER_MIME)
    status, _, d = _http_json("GET", DRIVE_API + "/files?" + urllib.parse.urlencode(
        {"q": q, "fields": "files(id)", "spaces": "drive"}), headers=auth)
    if status != 200:
        raise SendError("구글 드라이브 폴더 확인 실패: %s" % _google_error(d))
    if d.get("files"):
        folder = d["files"][0]["id"]
    else:
        status, _, d = _http_json("POST", DRIVE_API + "/files?fields=id",
                                  json.dumps({"name": name, "mimeType": FOLDER_MIME}).encode(),
                                  dict(auth, **{"Content-Type": "application/json"}))
        if status not in (200, 201):
            raise SendError("구글 드라이브 폴더 생성 실패: %s" % _google_error(d))
        folder = d["id"]
    with _gdrive_lock:
        tok = gdrive_tokens()
        if tok:
            tok.update(folder_id=folder, folder_name=name)
            _write_private_json(GDRIVE_TOKEN_FILE, tok)
    return folder


def gdrive_upload(s, path, name, ctype):
    """Upload one file to the Drive folder; returns its web link."""
    auth = {"Authorization": "Bearer " + _gdrive_access_token(s)}
    folder = _gdrive_folder(s, auth)
    with open(path, "rb") as f:
        data = f.read()
    meta = json.dumps({"name": name, "parents": [folder]}).encode("utf-8")
    status, hdrs, d = _http_json(
        "POST", DRIVE_UPLOAD + "?uploadType=resumable&fields=id,webViewLink", meta,
        dict(auth, **{"Content-Type": "application/json; charset=UTF-8",
                      "X-Upload-Content-Type": ctype,
                      "X-Upload-Content-Length": str(len(data))}))
    if status != 200 or not hdrs.get("Location"):
        raise SendError("구글 드라이브 업로드 시작 실패: %s" % _google_error(d))
    status, _, d = _http_json("PUT", hdrs["Location"], data, {"Content-Type": ctype},
                              timeout=600)
    if status not in (200, 201) or not d.get("id"):
        raise SendError("구글 드라이브 업로드 실패: %s" % _google_error(d))
    record_upload(len(data) + REQUEST_OVERHEAD, 1, drive=True)
    if s.get("gdrive_share"):
        st, _, e = _http_json("POST", DRIVE_API + "/files/%s/permissions" % d["id"],
                              json.dumps({"role": "reader", "type": "anyone"}).encode(),
                              dict(auth, **{"Content-Type": "application/json"}))
        if st not in (200, 201):
            log("google drive: share-by-link failed: %s" % _google_error(e))
    return d.get("webViewLink") or "https://drive.google.com/file/d/%s/view" % d["id"]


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
        }
        self.history = []   # newest first: {"time", "message", "ok", "detail"}

    def get_settings(self):
        with self.lock:
            return dict(self.settings)

    def update_settings(self, raw):
        if isinstance(raw, dict):  # an older open page may still send removed keys
            raw = {k: v for k, v in raw.items() if k in SETTINGS_SPEC}
            # The page never receives the secret, so an empty box means
            # "keep the stored one".
            if raw.get("gdrive_client_secret") == "":
                raw.pop("gdrive_client_secret")
        with self.lock:
            new = validate_settings(raw, self.settings)
            _write_private_json(self.settings_path, new)   # holds the client secret
            self.settings = new
        log("settings updated: %s" % json.dumps(public_settings(new)))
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
        gdrive = gdrive_status()
        with self.lock:
            return {"settings": public_settings(self.settings), "status": dict(self.status),
                    "history": list(self.history), "usage": usage, "gdrive": gdrive}


def public_settings(s):
    """Settings safe to show on the page or in logs: no OAuth secret."""
    out = dict(s)
    out["gdrive_secret_set"] = bool(out.pop("gdrive_client_secret", ""))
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


def settings_page_urls(port):
    """Links to this web page: <hostname>.local plus each global IPv4
    address with its interface (Wi-Fi / LTE dongle / ...)."""
    urls = []
    try:
        urls.append("http://%s.local:%d/" % (socket.gethostname(), port))
    except OSError:
        pass
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=5).stdout.decode()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[2] == "inet":
                urls.append("http://%s:%d/ (%s)" % (parts[3].split("/")[0], port, parts[1]))
    except (OSError, subprocess.TimeoutExpired):
        pass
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
        endpoint = webhook_endpoint(s["iris_url"])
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
    shared = Shared(args)
    start_web(shared, args.web_bind, args.web_port)
    threading.Thread(target=worker, args=(shared,), name="worker", daemon=True).start()
    threading.Thread(target=power_monitor, args=(shared,), name="power", daemon=True).start()
    threading.Thread(target=net_monitor, args=(shared,), name="net", daemon=True).start()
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
<h1>Clip Notifier</h1>
<form id="f">
<section class="card"><h2>감지</h2>
<div class="row"><label for="enabled">알림 켜기</label><input type="checkbox" id="enabled"></div>
<div class="row"><label for="notify_sentry">SentryClips<span class="hint">감시 모드 이벤트</span></label><input type="checkbox" id="notify_sentry"></div>
<div class="row"><label for="notify_saved">SavedClips<span class="hint">수동 저장, 경적 저장 등</span></label><input type="checkbox" id="notify_saved"></div>
<div class="row"><label for="encrypt_notify">암호화 영상 경고<span class="hint">TeslaCam/EncryptedClips에 암호화된 영상이 생기면 차량에서 암호화를 끄라고 알림 (최대 6시간에 1번)</span></label><input type="checkbox" id="encrypt_notify"></div>
<div class="row"><label for="poll">확인 주기 (초)<span class="hint">디스크를 읽는 간격, 2–300</span></label><input type="number" id="poll" min="2" max="300" step="1"></div>
<div class="row"><label for="quiet">묶음 대기 (초)<span class="hint">이어지는 이벤트를 모으는 시간, 0–300</span></label><input type="number" id="quiet" min="0" max="300" step="1"></div>
<div class="row"><label for="max_wait">최대 대기 (초)<span class="hint">첫 감지 후 이 시간이 지나면 파일 처리 시작, 5–600</span></label><input type="number" id="max_wait" min="5" max="600" step="1"></div>
</section>
<section class="card"><h2>Iris 전송</h2>
<div class="row stack"><label for="iris_url">웹훅 주소<span class="hint">https://서버:5443/api/webhooks/카카오톡_방_ID</span></label><input type="text" class="wide" id="iris_url" maxlength="500"></div>
<div class="row"><label for="iris_verify_tls">인증서 검증<span class="hint">자체 서명 인증서를 쓰는 서버면 끄세요</span></label><input type="checkbox" id="iris_verify_tls"></div>
<div class="row"><label for="progress">단계별 진행 알림<span class="hint">감지 → 준비 → 업로드 → 완료를 각각 알림</span></label><input type="checkbox" id="progress"></div>
<div class="row"><label for="title">알림 머리말<span class="hint">비우면 SentryUSB 설정의 제목 사용</span></label><input type="text" id="title" maxlength="60"></div>
</section>
<section class="card"><h2>구글 드라이브</h2>
<div class="row"><label for="gdrive_enabled">구글 드라이브에 업로드<span class="hint">켜면 영상·사진을 카카오톡에 첨부하지 않고 내 구글 드라이브에 올린 뒤, 알림에는 링크만 보냅니다. 업로드에 실패하면 첨부 대신 실패 이유를 알립니다</span></label><input type="checkbox" id="gdrive_enabled"></div>
<div class="row stack"><label for="gdrive_client_id">OAuth 클라이언트 ID<span class="hint">Google Cloud에서 만든 "TV 및 입력 제한 기기" 유형의 클라이언트 (만드는 방법은 README)</span></label><input type="text" class="wide" id="gdrive_client_id" maxlength="200" autocomplete="off"></div>
<div class="row stack"><label for="gdrive_client_secret">클라이언트 보안 비밀번호<span class="hint">저장한 뒤에는 화면에 다시 표시하지 않습니다. 비워 두면 저장된 값을 그대로 씁니다</span></label><input type="password" class="wide" id="gdrive_client_secret" maxlength="200" autocomplete="new-password"></div>
<div class="row"><label for="gdrive_folder">업로드 폴더<span class="hint">내 드라이브에 이 이름의 폴더를 만들어 올립니다</span></label><input type="text" id="gdrive_folder" maxlength="100"></div>
<div class="row"><label for="gdrive_share">링크가 있는 사람 누구나 보기<span class="hint">끄면(기본) 내 구글 계정으로 로그인해야 열립니다. 켜면 단톡방의 누구나 열 수 있지만, 영상이 링크만으로 공개됩니다</span></label><input type="checkbox" id="gdrive_share"></div>
<div class="row"><label>연결 상태<span class="hint" id="gdstat">확인 중…</span></label><span></span></div>
<div class="actions"><button type="button" id="gdconnect">구글 계정 연결</button><button type="button" id="gddisconnect">연결 해제</button><button type="button" id="gdtest">업로드 테스트</button></div>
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
<div class="card">
<div class="actions"><button type="button" id="test">텍스트 테스트</button><button class="primary" type="submit">저장</button></div>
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
const bools=["gdrive_enabled","gdrive_share","enabled","notify_sentry","notify_saved","encrypt_notify","iris_verify_tls","progress","power_check","net_notify"],nums=["poll","quiet","max_wait","video_seconds","max_upload_mb","file_wait","power_interval","power_cooldown","net_interval"],texts=["title","iris_url","gdrive_client_id","gdrive_folder"],sels=["attach","size_sentry","size_saved","ffmpeg_cpu","layout_sentry","layout_saved"];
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
  else if(!n.webhook_set)st=n.internet?'<span class="ok">인터넷 연결됨</span> · 웹훅 주소 없음':'<span class="bad">끊김</span>';
  else if(n.internet)st='<span class="bad">웹훅 서버 접속 불가</span> (인터넷은 연결됨, 서버 방화벽 확인)';
  else st='<span class="bad">끊김</span>';
  return `<dt>인터넷</dt><dd>${st} · ${esc(n.route)}${n.offline_since?" · "+fmt(n.offline_since)+"부터":""}</dd>`;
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
  gdSecretHint(d.settings.gdrive_secret_set);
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
    (s.failures?`<dt>연속 실패</dt><dd class="bad">${s.failures}회: ${esc(s.last_error||"")}</dd>`:"")+
    `<dt>서비스 시작</dt><dd>${fmt(s.started)}</dd>`+
    `<dt>버전</dt><dd>${esc(s.version||"unknown")}</dd>`+
    usageRow(d.usage);
  $("hist").innerHTML=d.history.length?d.history.map(h=>`<div class="hist"><time>${fmt(h.time)} ${h.ok?'<span class="ok">전송됨</span>':'<span class="bad">실패</span>'}${h.detail?" · "+esc(h.detail):""}</time>${esc(h.message)}</div>`).join(""):'<div class="hint">서비스가 시작된 뒤 보낸 메시지가 없습니다.</div>';
}
function collect(){
  const b={gdrive_client_secret:$("gdrive_client_secret").value};
  for(const k of bools)b[k]=$(k).checked;for(const k of nums)b[k]=Number($(k).value);for(const k of texts)b[k]=$(k).value;for(const k of sels)b[k]=$(k).value;
  return b;
}
async function post(path,body){
  const r=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body||{})});
  let d={};try{d=await r.json()}catch(e){}
  return [r.ok,d];
}
$("f").addEventListener("submit",async e=>{
  e.preventDefault();const typed=$("gdrive_client_secret").value!=="";const [ok,d]=await post("api/settings",collect());
  if(ok&&typed)gdSecretHint(true);
  say(ok?"저장했습니다. 바로 적용됩니다.":"저장 실패: "+d.error,ok);refresh();
});
// Test buttons save what is on screen first, so a test always uses the
// settings the user is looking at; a rejected setting stops the test.
function gdSecretHint(set){
  const i=$("gdrive_client_secret");i.value="";i.placeholder=set?"저장됨 (바꾸려면 새로 입력)":"";
}
function gdmsg(t,ok,html){const m=$("gdmsg");if(html)m.innerHTML=t;else m.textContent=t;m.className=ok?"ok":"bad"}
function gdRender(g){
  if(!g)return;
  const f=g.flow;let t;
  if(g.connected)t='<span class="ok">연결됨</span>'+(g.email?" · "+esc(g.email):"")+(g.folder?" · 폴더 "+esc(g.folder):"");
  else if(f&&f.state==="pending")t=`<span class="bad">승인 대기</span> · <a href="${esc(f.url)}" target="_blank" rel="noopener">${esc(f.url)}</a> 에서 코드 <b>${esc(f.user_code)}</b> 입력`;
  else if(f&&f.state==="error")t='<span class="bad">연결 실패: '+esc(f.error||"")+'</span>';
  else t='<span class="bad">연결 안 됨</span>';
  $("gdstat").innerHTML=t;
}
async function saveForGd(){
  const typed=$("gdrive_client_secret").value!=="";
  const ok=await saveForTest();
  if(ok&&typed)gdSecretHint(true);
  return ok;
}
$("gdconnect").addEventListener("click",async()=>{
  gdmsg("설정 저장 중…",true);if(!await saveForGd())return;
  const [ok,d]=await post("api/gdrive/connect");
  if(!ok){gdmsg("연결 시작 실패: "+(d.error||""),false);return}
  gdmsg(`휴대폰이나 PC에서 <a href="${esc(d.url)}" target="_blank" rel="noopener">${esc(d.url)}</a> 에 접속해 코드 <b>${esc(d.user_code)}</b> 를 입력하고 허용하세요. 승인되면 연결 상태가 "연결됨"으로 바뀝니다.`,true,true);
  refresh();
});
$("gddisconnect").addEventListener("click",async()=>{
  if(!confirm("구글 드라이브 연결을 해제할까요? 이미 올린 파일은 드라이브에 그대로 남습니다."))return;
  await post("api/gdrive/disconnect");gdmsg("연결을 해제했습니다.",true);refresh();
});
$("gdtest").addEventListener("click",async()=>{
  gdmsg("설정 저장 중…",true);if(!await saveForGd())return;
  gdmsg("작은 테스트 파일을 올리는 중…",true);
  const [ok,d]=await post("api/gdrive/test");
  if(d.ok)gdmsg(`업로드 성공: <a href="${esc(d.url)}" target="_blank" rel="noopener">${esc(d.url)}</a>`,true,true);
  else gdmsg("업로드 실패: "+(d.error||""),false);
  refresh();
});
async function saveForTest(){
  const [ok,d]=await post("api/settings",collect());
  if(!ok)say("설정 저장 실패로 테스트하지 않았습니다: "+(d.error||""),false);
  return ok;
}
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
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/status":
                self._send(200, shared.snapshot())
            elif path == "/api/update/check":
                self._send(200, check_update(force="force=1" in self.path))
            elif path == "/api/update/status":
                self._send(200, update_status())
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
            elif path == "/api/gdrive/connect":
                s = shared.get_settings()
                try:
                    self._send(200, gdrive_start_connect(s["gdrive_client_id"],
                                                         s["gdrive_client_secret"]))
                except (ValueError, SendError) as exc:
                    self._send(400, {"error": str(exc)})
            elif path == "/api/gdrive/disconnect":
                gdrive_disconnect()
                self._send(200, {"ok": True})
            elif path == "/api/gdrive/test":
                s = shared.get_settings()
                tmp = os.path.join(tempfile.gettempdir(), "clip-notifier-drive-test.txt")
                try:
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write("clip-notifier Google Drive upload test %s\n"
                                % time.strftime("%Y-%m-%d %H:%M:%S"))
                    url = gdrive_upload(s, tmp, "clip-notifier-test-%s.txt"
                                        % time.strftime("%Y%m%d-%H%M%S"), "text/plain")
                    self._send(200, {"ok": True, "url": url})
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
    t.add_argument("--url", default=os.environ.get("CLIP_NOTIFIER_IRIS_URL", DEFAULT_IRIS_URL))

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
        s["iris_url"] = args.url
        try:
            iris_send_text(s, title_prefix(s) + "clip-notifier 테스트 메시지")
            print("sent")
        except SendError as exc:
            print("failed: %s" % exc)
            sys.exit(1)


if __name__ == "__main__":
    main()
