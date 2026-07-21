#!/usr/bin/env python3
"""
ldng.py — Convert a photo archive to lossy DNG using Adobe DNG Converter.
Built for very large (multi-TB) archives: resumable, crash-safe, parallel,
and streaming — conversion starts as soon as the first folder is scanned,
while the scan keeps crawling the rest of the volume.

Defaults match Lightroom's "Convert Photo to DNG" dialog:
    Compatibility: Camera Raw 16.0 and later   (-cr16.0, JPEG XL lossy)
    JPEG Preview: Medium Size                  (-p1)
    Embed Fast Load Data: on                   (-fl)
    Use Lossy Compression: on                  (-lossy)
    Embed Original Raw File: off
    Delete originals after successful conversion: --delete-originals

Layout — originals live in "raw" subfolders (the usual archive layout) and
ARE NEVER MOVED. Converted DNGs go into a new sibling folder named "ldng".
Stray files inside a raw/ folder (a TIFF, JPG etc.) are COPIED into ldng/
too, so both folders hold the same number of files afterwards — count them
to confirm the job is fully done:

    dir/raw/img.ARW   ->  dir/raw/img.ARW          (original, stays put)
                          dir/ldng/img.dng         (lossy DNG)
    dir/raw/scan.tif  ->  dir/raw/scan.tif         (stays)
                      +   dir/ldng/scan.tif        (copy)

    dir/img.ARW       ->  dir/img.ARW              (loose file, stays put)
                          dir/ldng/img.dng

Lossy DNGs already sitting inside a raw/ folder are finished outputs parked
in the wrong place: they are MOVED to ldng/ (never re-compressed), and win
over converting the same frame's raw file again. When a frame exists as
both a raw file and a lossless DNG, the true raw is converted and the DNG
source is skipped.

With --delete-originals the original is deleted after its DNG is verified,
strays stay put, and no stray copies are made.

Resume: completed work is recorded in ROOT/.ldng-state/manifest.txt. Kill
the run at any point (Ctrl-C once = clean stop; in-flight conversions
finish) and re-run the same command to continue. Failures land in
ROOT/.ldng-state/failures.log, don't stop the run, and are retried on the
next run. Always resume with the same ROOT path, since the manifest stores
ROOT-relative paths. DNGs are written to a temp dir and moved into place
atomically, so a killed run never leaves a half-written DNG in the archive.

Never scanned: ldng/ output folders, legacy raw-<ext> folders, hidden dirs,
and app bundles (*.lrdata Lightroom previews/smart previews, *.lrcat-data,
*.photoslibrary, ...). Only one instance can work on a root at a time
(.ldng-state/lock.pid).

NOTE: the Adobe DNG Converter CLI only accepts raw files. Unlike Lightroom
with "Only convert Raw files" unchecked, it cannot wrap JPEG/TIFF/HEIC into
DNG; such files are counted and reported but never converted.

Usage:
    python3 ldng.py /Volumes/Archive --jobs 4
    python3 ldng.py /Volumes/Archive --background
    python3 ldng.py /Volumes/Archive --dry-run
"""

import argparse
import atexit
import os
import queue
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CONVERTER = "/Applications/Adobe DNG Converter.app/Contents/MacOS/Adobe DNG Converter"

# Raw formats Adobe DNG Converter accepts.
RAW_EXTS = {
    "3fr", "arw", "cr2", "cr3", "crw", "dcr", "dng", "erf", "fff", "gpr",
    "iiq", "kdc", "mos", "mrw", "nef", "nrw", "orf", "pef", "raf", "raw",
    "rw2", "rwl", "sr2", "srf", "srw", "x3f",
}

# Image formats Lightroom would convert with "Only convert Raw files" off,
# but the DNG Converter CLI rejects. Counted and reported, never converted.
NONRAW_EXTS = {"jpg", "jpeg", "png", "tif", "tiff", "heic", "heif", "psd", "webp", "bmp"}

STATE_DIR = ".ldng-state"
RAW_DIR_NAME = "raw"
LDNG_DIR_NAME = "ldng"
# never scanned: output folders and legacy stash folders from older layouts
PRUNE_DIR_NAMES = {LDNG_DIR_NAME} | {f"{RAW_DIR_NAME}-{e}" for e in RAW_EXTS}
# never scanned: app-internal bundles — Lightroom previews/smart-previews
# (Smart Previews.lrdata holds thousands of DNGs) and photo libraries
PRUNE_DIR_SUFFIXES = (".lrdata", ".lrcat-data", ".lrlibrary",
                      ".photoslibrary", ".aplibrary", ".migratedphotolibrary")

# TIFF/DNG Compression tag values that mean "already lossy-compressed"
LOSSY_COMPRESSION = {34892, 52546}  # lossy JPEG, JPEG XL

STOP = threading.Event()


def parse_args():
    p = argparse.ArgumentParser(
        description="Resumable raw -> lossy DNG conversion (Lightroom-equivalent "
                    "specs: -cr16.0 -lossy -p1 -fl). Originals stay in raw/; DNGs "
                    "go to a sibling ldng/ folder. Converts while it scans.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("root", type=Path, help="Archive root to scan recursively")
    p.add_argument("--jobs", type=int, default=4,
                   help="Parallel converter processes")
    bg = p.add_mutually_exclusive_group()
    bg.add_argument("--background", action="store_true",
                    help="Always run converters at background priority (low CPU and "
                         "disk-I/O priority via taskpolicy) so the machine stays "
                         "responsive while it grinds away")
    bg.add_argument("--auto-background", action="store_true",
                    help="Full speed while you're away, background priority while "
                         "you're using the Mac: converters drop to background the "
                         "moment there is keyboard/mouse activity and return to full "
                         "speed after --idle-minutes without any")
    p.add_argument("--idle-minutes", type=float, default=3.0,
                   help="With --auto-background: minutes without keyboard/mouse "
                        "activity before converters go back to full speed")
    p.add_argument("--delete-originals", action="store_true",
                   help="Delete each original after its DNG is verified (Lightroom: "
                        "'Delete originals after successful conversion'). Without "
                        "this flag originals are never touched.")
    p.add_argument("--compat", default="cr16.0",
                   help="Compatibility: cr16.0 = Camera Raw 16.0 (JPEG XL lossy, the "
                        "Lightroom default); cr7.1 = classic 8-bit JPEG lossy for "
                        "older software. Passed to the converter as -<value>.")
    p.add_argument("--preview", choices=["0", "1", "2"], default="1",
                   help="Embedded JPEG preview: 0=none, 1=medium (Lightroom default), 2=full")
    p.add_argument("--no-fastload", action="store_true",
                   help="Do not embed fast-load data (Lightroom embeds it)")
    p.add_argument("--side", type=int, default=None,
                   help="Optional long-edge pixel limit. Omit for full resolution.")
    p.add_argument("--ext", default=None,
                   help="Comma-separated extension whitelist overriding the built-in "
                        "raw list, e.g. 'cr2,nef,arw'")
    p.add_argument("--skip-dng", action="store_true",
                   help="Skip source .dng files entirely")
    p.add_argument("--dry-run", action="store_true",
                   help="Scan and report what would be converted, then exit")
    p.add_argument("--verify", action="store_true",
                   help="Convert nothing: validate every DNG already in ldng/ "
                        "folders (structural corruption check, catches truncated "
                        "files) and report the bad ones, plus any file in ldng/ "
                        "that is convertible but not lossy yet (a lossless DNG "
                        "or a raw copied in by hand)")
    p.add_argument("--fix", action="store_true",
                   help="With --verify: re-encode each corrupt output from its "
                        "original, and convert the not-yet-lossy files found in "
                        "ldng/ on the spot")
    p.add_argument("--no-caffeinate", action="store_true",
                   help="Do not hold the system awake for the duration of the run")
    p.add_argument("--converter", default=CONVERTER,
                   help="Path to the Adobe DNG Converter binary")
    return p.parse_args()


def is_lossy_dng(path: Path) -> bool:
    """True if the file's main image is already lossy-compressed
    (lossy JPEG or JPEG XL). Best-effort; False on any parse problem."""
    try:
        with open(path, "rb") as f:
            head = f.read(4)
            if head[:2] == b"II":
                en = "<"
            elif head[:2] == b"MM":
                en = ">"
            else:
                return False
            if struct.unpack(en + "H", head[2:4])[0] != 42:
                return False

            def read_ifd(off):
                f.seek(off)
                (n,) = struct.unpack(en + "H", f.read(2))
                entries = {}
                for _ in range(n):
                    tag, typ, cnt = struct.unpack(en + "HHI", f.read(8))
                    entries[tag] = (typ, cnt, f.read(4))
                return entries

            def ints(entry):
                typ, cnt, raw = entry
                size = {3: 2, 4: 4}.get(typ)
                if size is None or cnt == 0:
                    return []
                total = size * cnt
                if total <= 4:
                    buf = raw[:total]
                else:
                    f.seek(struct.unpack(en + "I", raw)[0])
                    buf = f.read(total)
                return list(struct.unpack(en + ("H" if typ == 3 else "I") * cnt, buf))

            (off0,) = struct.unpack(en + "I", f.read(4))
            ifd0 = read_ifd(off0)
            ifds = [ifd0]
            if 330 in ifd0:  # SubIFDs
                ifds += [read_ifd(o) for o in ints(ifd0[330])]
            for ifd in ifds:
                subtype = ints(ifd[254])[0] if 254 in ifd else 0
                comp = ints(ifd[259])[0] if 259 in ifd else 1
                if subtype == 0 and comp in LOSSY_COMPRESSION:
                    return True
            return False
    except Exception:
        return False


def validate_dng(path: Path, require_lossy: bool = True) -> "str | None":
    """Structural corruption check for a freshly converted DNG. Returns an
    error string, or None if the file looks sound: valid TIFF container, a
    main image IFD with lossy compression and real dimensions, and every
    strip/tile of image data lying fully inside the file (catches silent
    truncation, e.g. an interrupted network write).

    require_lossy=False checks structure only, so a sound-but-lossless DNG
    (e.g. one copied into ldng/ by hand) is not mistaken for corruption —
    it is convertible, not broken."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            head = f.read(4)
            if head[:2] == b"II":
                en = "<"
            elif head[:2] == b"MM":
                en = ">"
            else:
                return "not a TIFF/DNG container"
            if struct.unpack(en + "H", head[2:4])[0] != 42:
                return "bad TIFF magic"

            def read_ifd(off):
                if off + 2 > size:
                    return None
                f.seek(off)
                (n,) = struct.unpack(en + "H", f.read(2))
                entries = {}
                for _ in range(n):
                    raw = f.read(12)
                    if len(raw) < 12:
                        return None
                    tag, typ, cnt = struct.unpack(en + "HHI", raw[:8])
                    entries[tag] = (typ, cnt, raw[8:])
                return entries

            def ints(entry):
                typ, cnt, raw = entry
                sz = {3: 2, 4: 4}.get(typ)
                if sz is None or cnt == 0:
                    return []
                total = sz * cnt
                if total <= 4:
                    buf = raw[:total]
                else:
                    off = struct.unpack(en + "I", raw)[0]
                    if off + total > size:
                        return None  # value block truncated
                    f.seek(off)
                    buf = f.read(total)
                return list(struct.unpack(en + ("H" if typ == 3 else "I") * cnt, buf))

            (off0,) = struct.unpack(en + "I", f.read(4))
            ifd0 = read_ifd(off0)
            if ifd0 is None:
                return "primary IFD truncated"
            ifds = [ifd0]
            if 330 in ifd0:
                subs = ints(ifd0[330])
                if subs is None:
                    return "SubIFD table truncated"
                for o in subs:
                    sub = read_ifd(o)
                    if sub is None:
                        return "SubIFD truncated"
                    ifds.append(sub)

            for ifd in ifds:
                subtype = (ints(ifd[254]) or [0])[0] if 254 in ifd else 0
                if subtype != 0:
                    continue
                comp = (ints(ifd[259]) or [0])[0] if 259 in ifd else 1
                if require_lossy and comp not in LOSSY_COMPRESSION:
                    return f"main image compression {comp} is not lossy"
                w = (ints(ifd[256]) or [0])[0] if 256 in ifd else 0
                h = (ints(ifd[257]) or [0])[0] if 257 in ifd else 0
                if not w or not h:
                    return "main image has no dimensions"
                offs = ints(ifd[324]) if 324 in ifd else (
                    ints(ifd[273]) if 273 in ifd else [])
                cnts = ints(ifd[325]) if 325 in ifd else (
                    ints(ifd[279]) if 279 in ifd else [])
                if offs is None or cnts is None or not offs or len(offs) != len(cnts):
                    return "main image data extents missing or unreadable"
                end = max(o + c for o, c in zip(offs, cnts))
                if end > size:
                    return (f"image data truncated: extends to byte {end} "
                            f"but file is {size} bytes")
                return None
            return "no main image IFD found"
    except Exception as e:
        return f"validation error: {type(e).__name__}: {e}"


def ldng_dir_of(src: Path, root: Path) -> Path:
    """The ldng/ output folder for a source file: next to raw/ for files
    inside a raw/ folder, inside the file's own dir otherwise."""
    p = src.parent
    base = p.parent if p.name.lower() == RAW_DIR_NAME and p != root else p
    return base / LDNG_DIR_NAME


def background_prefix() -> list[str]:
    """Command prefix that runs a child at background priority: macOS
    taskpolicy throttles both CPU and disk I/O; nice is the fallback."""
    if os.path.exists("/usr/sbin/taskpolicy"):
        return ["/usr/sbin/taskpolicy", "-c", "background"]
    if os.path.exists("/usr/bin/nice"):
        return ["/usr/bin/nice", "-n", "19"]
    return []


def hid_idle_seconds() -> float:
    """Seconds since the last keyboard/mouse input. Returns a huge value
    (= treat as idle, run full speed) if it cannot be determined."""
    try:
        out = subprocess.run(["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "4"],
                             capture_output=True, text=True, timeout=5).stdout
        m = re.search(r'"HIDIdleTime" = (\d+)', out)
        return int(m.group(1)) / 1e9 if m else float("inf")
    except Exception:
        return float("inf")


class PriorityManager:
    """--auto-background: keeps converters at full speed while the Mac is
    idle, and retargets the *running* converter processes to background
    priority (taskpolicy -b -p PID) as soon as the user is active again."""

    def __init__(self, con: "Console", idle_secs: float):
        self.con = con
        self.idle_secs = idle_secs
        self.lock = threading.Lock()
        self.pids: set[int] = set()
        self.bg = hid_idle_seconds() < idle_secs

    def _apply(self, pid: int, bg: bool):
        subprocess.run(["/usr/sbin/taskpolicy", "-b" if bg else "-B", "-p", str(pid)],
                       capture_output=True)

    def register(self, pid: int):
        with self.lock:
            self.pids.add(pid)
            if self.bg:
                self._apply(pid, True)

    def unregister(self, pid: int):
        with self.lock:
            self.pids.discard(pid)

    def monitor(self):
        while True:
            time.sleep(10)
            want_bg = hid_idle_seconds() < self.idle_secs
            with self.lock:
                if want_bg == self.bg:
                    continue
                self.bg = want_bg
                for pid in self.pids:
                    self._apply(pid, want_bg)
            self.con.say(">>> user activity detected — converters to background "
                         "priority" if want_bg else
                         f">>> no activity for {self.idle_secs / 60:.0f}m — "
                         f"converters to full speed")


PRIO: "PriorityManager | None" = None


def acquire_lock(state_dir: Path) -> Path:
    """Refuse to run two instances against the same root: concurrent runs
    convert the same files twice and race each other. Stale locks (dead
    pid) are replaced automatically."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = state_dir / "lock.pid"
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return lock
        except FileExistsError:
            try:
                pid = int(lock.read_text().strip() or "0")
            except (OSError, ValueError):
                pid = 0
            alive = False
            if pid > 0:
                try:
                    os.kill(pid, 0)
                    alive = True
                except ProcessLookupError:
                    alive = False
                except PermissionError:
                    alive = True
            if alive:
                sys.exit(
                    f"error: another ldng.py (pid {pid}) is already working on this root.\n"
                    f"If you suspended it with Ctrl-Z it is still running — bring it back "
                    f"with 'fg' (then Ctrl-C once to stop it), or 'kill {pid}'.\n"
                    f"If you are certain it is gone, delete {lock} and re-run.")
            lock.unlink(missing_ok=True)  # stale lock from a dead process


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}PB"


def human_eta(hours: float) -> str:
    """A readable ETA that doesn't collapse to '0.0h' on short jobs."""
    secs = max(0.0, hours) * 3600
    if secs < 90:
        return "<2m"
    if secs < 3600:
        return f"{secs / 60:.0f}m"
    if secs < 36 * 3600:
        return f"{secs / 3600:.1f}h"
    return f"{secs / 86400:.1f}d"


class Console:
    """All output goes through here so the in-place scan status line and the
    per-file conversion lines don't garble each other. On a terminal the
    status updates in place; when piped/logged it prints a line every few
    seconds."""

    INTERVAL = 2.0

    def __init__(self):
        self.lock = threading.Lock()
        self.t0 = time.time()
        self.last = 0.0
        self.tty = sys.stdout.isatty()
        self.dirty = False

    def _clear(self):
        if self.dirty:
            print("\r\x1b[K", end="", flush=True)
            self.dirty = False

    def say(self, msg: str):
        with self.lock:
            self._clear()
            print(msg, flush=True)

    def status(self, msg: str):
        now = time.time()
        if now - self.last < self.INTERVAL:
            return
        with self.lock:
            self.last = now
            line = f"  ... {msg}  [{now - self.t0:.0f}s elapsed]"
            if self.tty:
                self._clear()
                print(f"\r\x1b[K{line}", end="", flush=True)
                self.dirty = True
            else:
                print(line, flush=True)

    def clear(self):
        with self.lock:
            self._clear()


class Job:
    __slots__ = ("src", "dst", "rel", "dst_rel", "size")

    def __init__(self, root: Path, src: Path):
        self.src = src
        self.rel = str(src.relative_to(root))
        self.dst = ldng_dir_of(src, root) / (src.stem + ".dng")
        self.dst_rel = str(self.dst.relative_to(root))
        self.size = src.stat().st_size


def clean_converter_output(text: str) -> str:
    """Tidy the Adobe DNG Converter's stderr/stdout for a failure message.
    On some machines the converter prints a benign 'GPU ... disabled' warning
    for every file; left in, it masquerades as the cause of an unrelated
    failure (e.g. a truncated source). Strip that warning, keep the real
    error text, and collapse whitespace."""
    if not text:
        return ""
    # Drop the GPU warning whether or not it's wrapped in the converter's
    # *** ... *** markers, then flatten remaining whitespace.
    cleaned = re.sub(r"\*\*\*\s*GPU\b[^*]*?\bdisabled[^*]*?\*\*\*", "", text, flags=re.I)
    cleaned = re.sub(r"GPU\b[^\n*]*?\bdisabled[^\n*]*", "", cleaned, flags=re.I)
    return " ".join(cleaned.split())


def converter_cmd(args, work: Path, out_name: str, src: Path) -> list[str]:
    """The Adobe DNG Converter invocation for one file: Lightroom-equivalent
    settings, writing out_name into the temp dir work."""
    cmd = (background_prefix() if args.background else []) + \
          [args.converter, "-" + args.compat, "-lossy", "-p" + args.preview]
    if not args.no_fastload:
        cmd.append("-fl")
    if args.side:
        cmd += ["-side", str(args.side)]
    return cmd + ["-d", str(work), "-o", out_name, str(src)]


def convert_one(args, job: Job, tmp_root: Path) -> tuple[Job, bool, str, int]:
    """Convert job.src -> job.dst via a temp dir; atomic move into place.
    Returns (job, success, message, output_size)."""
    if STOP.is_set():
        return (job, False, "cancelled", 0)
    if not job.src.exists():
        return (job, False, "source file disappeared mid-run (another process?)", 0)
    try:
        if job.src.stat().st_size == 0:
            # Empty source: the converter would just emit its generic GPU
            # warning and fail, which hides the real cause. Report it plainly.
            return (job, False, "source file is 0 bytes (empty) — nothing to "
                                "convert; restore the original and re-run", 0)
    except OSError as e:
        return (job, False, f"cannot read source: {e}", 0)
    if job.dst.exists():
        return (job, False, f"output appeared mid-run (another process?): {job.dst}", 0)

    work = tmp_root / uuid.uuid4().hex
    work.mkdir(parents=True)
    tmp_out = work / job.dst.name
    cmd = converter_cmd(args, work, job.dst.name, job.src)

    try:
        # new session: terminal Ctrl-C must not kill in-flight converters —
        # the SIGINT handler lets them finish and stops cleanly after.
        # Popen (not run) so --auto-background can retarget the live pid.
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
        if PRIO:
            PRIO.register(proc.pid)
        try:
            stdout, stderr = proc.communicate(timeout=1800)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return (job, False, "timeout after 1800s", 0)
        finally:
            if PRIO:
                PRIO.unregister(proc.pid)
        if proc.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size == 0:
            msg = clean_converter_output(stderr or stdout or "") or "no error output"
            return (job, False, f"exit={proc.returncode} {msg[:300]}", 0)

        err = validate_dng(tmp_out)
        if err:
            return (job, False, f"output failed validation ({err}); original kept, "
                                f"will retry on next run", 0)

        out_size = tmp_out.stat().st_size
        warn = ""
        job.dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp_out, job.dst)
        if args.delete_originals:
            try:
                os.remove(job.src)
            except OSError as e:
                warn = f"converted, but could not delete original: {e}"
        return (job, True, warn, out_size)
    except Exception as e:  # keep the run alive no matter what one file does
        return (job, False, f"{type(e).__name__}: {e}", 0)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def resolve_group(root: Path, files: set[Path], done_rels: set[str],
                  stats: dict, con: Console) -> tuple[list, list]:
    """Decide what to do with all candidate files that share one ldng/
    output folder. Returns (moves, sources_to_convert).

    One claimant per output file: an existing lossy DNG parked in raw/ wins
    (it just gets moved), then a true raw file, then a lossless DNG."""
    claims: dict[Path, tuple[int, Path]] = {}
    stats["found"] += len(files)
    for s in sorted(files):
        rel = str(s.relative_to(root))
        dst = ldng_dir_of(s, root) / (s.stem + ".dng")
        if rel in done_rels or str(dst.relative_to(root)) in done_rels:
            stats["skipped"] += 1
            continue
        is_dng = s.suffix.lower() == ".dng"
        if is_dng and is_lossy_dng(s):
            if s.parent.name.lower() == RAW_DIR_NAME and s.parent != root:
                pri = 2  # already-converted output living among the raws
            else:
                stats["already_lossy"] += 1
                continue
        else:
            pri = 1 if not is_dng else 0
        prev = claims.get(dst)
        if prev is None:
            claims[dst] = (pri, s)
        else:
            stats["dupes"] += 1
            if pri > prev[0]:
                claims[dst] = (pri, s)

    moves, srcs = [], []
    for dst, (pri, s) in sorted(claims.items()):
        if dst.exists():
            con.say(f"WARNING: {dst} already exists (and is not in the manifest); "
                    f"not touching {s}")
            stats["warned"] += 1
            continue
        if pri == 2:
            moves.append((s, dst))
        else:
            srcs.append(s)
    return moves, srcs


def estimate_workload(root: Path, exts: set[str], done_rels: set[str],
                      stats: dict, done_evt: threading.Event) -> None:
    """Fast metadata-only walk (no conversion) to size the remaining work,
    so an ETA can appear early. The real scan is throttled to the converter's
    pace by backpressure, so on its own it can't reveal the total until the
    very end; this runs alongside it, touching only stats['est_bytes'] /
    stats['est_files'], and sets done_evt when the total is final. Rough by
    design: it skips already-done frames but ignores dup/lossy-DNG nuances."""
    total = files = 0
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            if STOP.is_set():
                return
            dirnames[:] = [d for d in dirnames
                           if not d.startswith(".")
                           and d.lower() not in PRUNE_DIR_NAMES
                           and not d.lower().endswith(PRUNE_DIR_SUFFIXES)]
            p = Path(dirpath)
            for name in filenames:
                if name.startswith("."):
                    continue
                ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                if ext not in exts:
                    continue
                src = p / name
                rel = str(src.relative_to(root))
                dst_rel = str((ldng_dir_of(src, root) / (src.stem + ".dng"))
                              .relative_to(root))
                if rel in done_rels or dst_rel in done_rels:
                    continue
                try:
                    total += src.stat().st_size
                    files += 1
                except OSError:
                    pass
            stats["est_bytes"] = total
            stats["est_files"] = files
    finally:
        stats["est_bytes"] = total
        stats["est_files"] = files
        done_evt.set()


def scan(root: Path, exts: set[str], done_rels: set[str], stats: dict,
         con: Console, emit_move, emit_src) -> list[Path]:
    """Walk the tree, resolving each folder as soon as it is complete and
    emitting work immediately — conversion runs while the scan continues.
    Returns the raw/ dirs seen (for the stray sweep)."""
    open_groups: dict[Path, set[Path]] = {}
    raw_dirs: list[Path] = []

    def flush(current: Path | None):
        for g in [g for g in open_groups
                  if current is None or (g != current and g not in current.parents)]:
            moves, srcs = resolve_group(root, open_groups.pop(g), done_rels, stats, con)
            for mv in moves:
                emit_move(*mv)
            for s in srcs:
                emit_src(s)

    for dirpath, dirnames, filenames in os.walk(root):
        if STOP.is_set():
            break
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".")
                       and d.lower() not in PRUNE_DIR_NAMES
                       and not d.lower().endswith(PRUNE_DIR_SUFFIXES)]
        p = Path(dirpath)
        flush(p)
        stats["dirs"] += 1
        extra = ""
        if stats["est_bytes"]:
            extra = f", ~{human(stats['est_bytes'])} in {stats['est_files']} files to do"
            done = stats["ok"] + stats["failed"]
            elapsed = time.time() - con.t0
            if done >= 5 and elapsed > 0 and stats["done_bytes"]:
                rate = stats["done_bytes"] / elapsed
                left = max(0, stats["est_bytes"] - stats["done_bytes"])
                extra += f", eta ~{human_eta(left / rate / 3600)}"
        con.status(f"scanning: {stats['dirs']} folders walked, "
                   f"{stats['found']} candidates, {stats['ok'] + stats['failed']} "
                   f"converted{extra} — in {p.name or p}/")
        if p.name.lower() == RAW_DIR_NAME and p != root:
            raw_dirs.append(p)
        for name in filenames:
            if name.startswith("."):
                continue
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext in exts:
                # group by output folder; set() dedupes SMB double-listings
                open_groups.setdefault(ldng_dir_of(p / name, root).parent,
                                       set()).add(p / name)
            elif ext in NONRAW_EXTS:
                stats["nonraw"] += 1
    if not STOP.is_set():
        flush(None)
    return raw_dirs


def sweep_strays(raw_dirs: list[Path], raw_ldng: dict[Path, Path],
                 con: Console) -> None:
    """Copy stray non-raw files (TIFF/JPG/...) from raw/ folders into the
    sibling ldng/ folder, so both hold the same number of files — an easy
    check that the job is fully done. Originals are NEVER moved or deleted
    here; strays stay in raw/ and only a copy is made. Runs only for raw/
    dirs that had conversions this run or already have an ldng/ sibling, and
    runs even after a Ctrl-C so an interrupted pass still copies strays for
    every folder it got through. Idempotent: skips any target already there,
    so re-running is safe and repeated resumes progressively fill the tree."""
    copied = 0
    for rd in sorted(set(raw_dirs) | set(raw_ldng)):
        ldng = raw_ldng.get(rd, rd.parent / LDNG_DIR_NAME)
        if not ldng.is_dir():
            continue
        try:
            entries = sorted(rd.iterdir())
        except OSError:
            continue
        for e in entries:
            if e.name.startswith(".") or e.is_dir():
                continue
            if e.suffix.lower().lstrip(".") in RAW_EXTS:
                continue  # originals and DNGs stay put, never copied
            tgt = ldng / e.name
            if tgt.exists():
                continue
            try:
                shutil.copy2(str(e), str(tgt))
                copied += 1
            except OSError as err:
                con.say(f"WARNING: could not copy stray {e}: {err}")
    if copied:
        con.say(f"copied {copied} stray file(s) from raw/ into ldng/ (originals kept)")


def verify_outputs(args, root: Path, con: Console) -> None:
    """--verify: read-only audit of every ldng/ folder. Reports outputs that
    are corrupt, and separately any file in ldng/ that is convertible but not
    lossy yet — a lossless DNG or a raw copied in by hand. Stray non-raw
    files (TIFF/JPG/xmp/...) are ignored: the sweep puts them there on
    purpose and the converter CLI cannot convert them anyway."""
    cands: list[Path] = []
    ndirs = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".")
                       and not d.lower().endswith(PRUNE_DIR_SUFFIXES)]
        p = Path(dirpath)
        ndirs += 1
        con.status(f"verify scan: {ndirs} folders walked, {len(cands)} outputs "
                   f"found — in {p.name or p}/")
        if p.name.lower() == LDNG_DIR_NAME:
            cands += [p / n for n in filenames
                      if not n.startswith(".")
                      and n.rsplit(".", 1)[-1].lower() in RAW_EXTS and "." in n]
    cands = sorted(set(cands))
    con.clear()
    print(f"verifying {len(cands)} DNG/raw file(s) in ldng/ folders ...", flush=True)

    bad: list[tuple[Path, str]] = []
    todo: list[tuple[Path, str]] = []   # sound, but not a lossy DNG yet
    done = 0
    lk = threading.Lock()

    def check(f: Path):
        nonlocal done
        err = why = None
        if f.suffix.lower() == ".dng":
            # structure first: a sound-but-lossless DNG is convertible, not
            # corrupt, and must never be treated as something to delete
            err = validate_dng(f, require_lossy=False)
            if not err and not is_lossy_dng(f):
                why = "valid DNG but not lossy yet"
        else:
            why = f"{f.suffix.lstrip('.').lower()} source sitting in ldng/"
        with lk:
            done += 1
            if err:
                bad.append((f, err))
                con.say(f"CORRUPT: {f} ({err})")
            elif why:
                todo.append((f, why))
                con.say(f"CONVERTIBLE: {f} ({why})")
            con.status(f"verify: {done}/{len(cands)} checked, {len(bad)} corrupt, "
                       f"{len(todo)} convertible")

    with ThreadPoolExecutor(max_workers=max(4, args.jobs * 4)) as pool:
        list(pool.map(check, cands))
    con.clear()

    if not bad and not todo:
        print(f"\nverify OK: all {len(cands)} outputs in ldng/ folders are "
              f"structurally valid lossy DNGs")
        return

    if bad:
        state = root / STATE_DIR
        state.mkdir(parents=True, exist_ok=True)
        vlog = state / "verify-failures.log"
        with open(vlog, "a") as fh:
            for f, err in bad:
                fh.write(f"{time.strftime('%F %T')}\t{f}\t{err}\n")
        print(f"\nverify FAILED: {len(bad)} of {len(cands)} outputs corrupt "
              f"(logged to {vlog})")
    if todo:
        print(f"\n{len(todo)} file(s) in ldng/ are convertible but not lossy "
              f"DNGs yet")
    if not args.fix:
        print("run again with --verify --fix to re-encode the corrupt outputs "
              "from their originals and convert the not-yet-lossy files")
        sys.exit(1)
    fix_corrupt(args, root, con, [f for f, _ in bad], [f for f, _ in todo])


def find_source_for(dst: Path) -> "Path | None":
    """Locate the original for an ldng/ output: same stem, raw extension,
    in the sibling raw/ folder or loose next to ldng/. True raws win over
    DNG sources."""
    base = dst.parent.parent
    cands = []
    for d in (base / RAW_DIR_NAME, base):
        try:
            cands += [f for f in d.iterdir()
                      if f.is_file() and f.stem.lower() == dst.stem.lower()
                      and f.suffix.lower().lstrip(".") in RAW_EXTS
                      and f.parent.name.lower() != LDNG_DIR_NAME]
        except OSError:
            continue
    if not cands:
        return None
    return sorted(cands, key=lambda f: (f.suffix.lower() == ".dng", str(f)))[0]


def convert_to_lossy_in_place(args, path: Path,
                              tmp_root: Path) -> tuple[bool, str, int]:
    """Convert a file already sitting inside an ldng/ folder into a lossy DNG
    in that same folder — for sources put there by hand. A lossless DNG
    replaces itself; a raw of another extension gains a .dng beside it and
    the raw itself is left alone (never deleted). Written to a temp dir and
    moved in atomically, so a failure leaves the existing file untouched.
    Returns (status, message, output_size) where status is "ok", "skip"
    (nothing to do / needs a human, not an error) or "fail"."""
    target = path.parent / (path.stem + ".dng")
    if target != path and target.exists():
        return ("skip", f"{target.name} is already here, so this raw is a "
                        f"leftover duplicate; leaving {path.name} in place", 0)
    work = tmp_root / uuid.uuid4().hex
    work.mkdir(parents=True)
    tmp_out = work / target.name
    try:
        proc = subprocess.Popen(converter_cmd(args, work, target.name, path),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
        try:
            stdout, stderr = proc.communicate(timeout=1800)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return ("fail", "timeout after 1800s", 0)
        if proc.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size == 0:
            msg = clean_converter_output(stderr or stdout or "") or "no error output"
            return ("fail", f"exit={proc.returncode} {msg[:300]}", 0)
        err = validate_dng(tmp_out)
        if err:
            return ("fail", f"output failed validation ({err}); left unchanged", 0)
        out_size = tmp_out.stat().st_size
        os.replace(tmp_out, target)
        return ("ok", "", out_size)
    except Exception as e:
        return ("fail", f"{type(e).__name__}: {e}", 0)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def fix_corrupt(args, root: Path, con: Console, bad: list[Path],
                convertible: "list[Path] | None" = None) -> None:
    """--verify --fix: re-encode corrupt outputs from their originals, and
    convert any not-yet-lossy file found in an ldng/ folder. A corrupt output
    is deleted only once an original to rebuild it from has been found; with
    no original it is renamed to <name>.corrupt rather than destroyed, which
    also frees the .dng name for a future rebuild. Anything unrecoverable is
    scrubbed from the manifest so a normal run picks it up once a source
    exists."""
    convertible = convertible or []
    state_dir = root / STATE_DIR
    lock_path = acquire_lock(state_dir)
    atexit.register(lambda p=lock_path: p.unlink(missing_ok=True))
    tmp_root = state_dir / "tmp"
    shutil.rmtree(tmp_root, ignore_errors=True)
    tmp_root.mkdir(parents=True)

    redo: list[Job] = []
    unrecoverable: list[Path] = []
    for f in bad:
        src = find_source_for(f)
        if src is None:
            # Nothing to rebuild from, so don't destroy what may be the only
            # surviving rendition of the frame: park it under a .corrupt
            # suffix. That keeps the bytes for inspection and frees the .dng
            # name, so a normal run regenerates it once the original is back
            # (an output left sitting there would block that).
            keep = f.with_name(f.name + ".corrupt")
            try:
                os.replace(f, keep)
                note = f"set aside as {keep.name}"
            except OSError as e:
                note = f"could not set it aside ({e}); left in place"
            unrecoverable.append(f)
            con.say(f"UNRECOVERABLE: {f} — no original found to re-encode "
                    f"from; {note}")
            continue
        f.unlink(missing_ok=True)
        redo.append(Job(root, src))

    fixed = failed = 0
    if redo:
        print(f"re-encoding {len(redo)} corrupt output(s) from their originals ...",
              flush=True)
        lk = threading.Lock()

        def one(job: Job):
            nonlocal fixed, failed
            job2, success, msg, out_size = convert_one(args, job, tmp_root)
            with lk:
                if success:
                    fixed += 1
                    con.say(f"re-encoded {job2.dst}  ({human(out_size)})")
                else:
                    failed += 1
                    unrecoverable.append(job2.dst)
                    con.say(f"FAILED to re-encode {job2.src} ({msg})")

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            list(pool.map(one, redo))

    converted = conv_failed = conv_skipped = 0
    if convertible:
        print(f"converting {len(convertible)} file(s) already in ldng/ to "
              f"lossy DNG ...", flush=True)
        clk = threading.Lock()

        def one_convertible(f: Path):
            nonlocal converted, conv_failed, conv_skipped
            status, msg, out_size = convert_to_lossy_in_place(args, f, tmp_root)
            with clk:
                if status == "ok":
                    converted += 1
                    con.say(f"converted {f}  ({human(out_size)})")
                elif status == "skip":
                    # nothing broken, but needs a human to decide
                    conv_skipped += 1
                    con.say(f"SKIPPED {f} ({msg})")
                else:
                    conv_failed += 1
                    con.say(f"FAILED to convert {f} ({msg})")

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            list(pool.map(one_convertible, convertible))

    if unrecoverable:
        scrub_manifest(state_dir / "manifest.txt", root, unrecoverable, con)
    shutil.rmtree(tmp_root, ignore_errors=True)
    print(f"\nfix done: {fixed} re-encoded, {failed} re-encode failures, "
          f"{converted} converted in ldng/, {conv_failed} convert failures, "
          f"{conv_skipped} skipped for review, {len(unrecoverable)} left in "
          f"place and removed from the manifest for a future run")
    if failed or conv_failed or unrecoverable:
        sys.exit(1)


def scrub_manifest(manifest_path: Path, root: Path, dsts: list[Path],
                   con: Console) -> None:
    """Remove every manifest line belonging to the given outputs (both the
    output rel and its source rel) so a normal run re-converts them."""
    if not manifest_path.exists():
        return
    kill = {(d.parent, d.stem.lower()) for d in dsts}

    def key(rel: str):
        p = root / rel
        g = p.parent if p.parent.name.lower() == LDNG_DIR_NAME else ldng_dir_of(p, root)
        return (g, p.stem.lower())

    lines = [ln for ln in manifest_path.read_text().splitlines() if ln.strip()]
    kept = [ln for ln in lines if key(ln) not in kill]
    if len(kept) != len(lines):
        tmp = manifest_path.with_suffix(".tmp")
        tmp.write_text("\n".join(kept) + ("\n" if kept else ""))
        os.replace(tmp, manifest_path)
        con.say(f"scrubbed {len(lines) - len(kept)} manifest line(s) so the "
                f"affected frames convert again on the next run")


def main():
    args = parse_args()
    root = args.root.resolve()
    if not root.is_dir():
        sys.exit(f"error: {root} is not a directory")
    if root.name.lower() in ({RAW_DIR_NAME} | PRUNE_DIR_NAMES):
        sys.exit(f"error: {root} is itself a '{root.name}' folder — aim at its "
                 f"parent so the ldng/ folder can be created next to it")
    if not Path(args.converter).exists():
        sys.exit(f"error: Adobe DNG Converter not found at {args.converter}")

    exts = ({e.strip().lower().lstrip(".") for e in args.ext.split(",")}
            if args.ext else set(RAW_EXTS))
    if args.skip_dng:
        exts.discard("dng")

    state_dir = root / STATE_DIR
    manifest_path = state_dir / "manifest.txt"
    fail_log_path = state_dir / "failures.log"

    done_rels: set[str] = set()
    if manifest_path.exists():
        done_rels = {line.rstrip("\n") for line in manifest_path.open() if line.strip()}

    if args.fix and not args.verify:
        sys.exit("error: --fix only makes sense together with --verify")

    con = Console()
    if args.verify:
        verify_outputs(args, root, con)
        return

    stats = {k: 0 for k in ("dirs", "found", "skipped", "already_lossy", "dupes",
                            "warned", "nonraw", "queued", "queued_bytes", "moved",
                            "ok", "failed", "done_bytes", "saved_bytes",
                            "converted_src_bytes", "est_bytes", "est_files")}
    est_done = threading.Event()      # set once the ETA workload estimate is final
    raw_ldng: dict[Path, Path] = {}   # raw dir -> its ldng dir (for the sweep)
    scanning = threading.Event()
    scanning.set()

    # ---------- dry run: scan only, list what would happen ----------
    if args.dry_run:
        sample_moves: list = []
        sample_jobs: list = []

        def dry_move(src, dst):
            stats["moved"] += 1
            if len(sample_moves) < 10:
                sample_moves.append((src, dst))

        def dry_src(s):
            job = Job(root, s)
            stats["queued"] += 1
            stats["queued_bytes"] += job.size
            if len(sample_jobs) < 40:
                sample_jobs.append(job)

        print(f"scanning {root} ...", flush=True)
        scan(root, exts, done_rels, stats, con, dry_move, dry_src)
        con.clear()
        report_scan(stats, con)
        for s, d in sample_moves:
            print(f"  MOVE {s}  ->  {d}")
        if stats["moved"] > len(sample_moves):
            print(f"  ... and {stats['moved'] - len(sample_moves)} more moves")
        for j in sample_jobs:
            print(f"  {j.src}  ->  {j.dst}")
        if stats["queued"] > len(sample_jobs):
            print(f"  ... and {stats['queued'] - len(sample_jobs)} more")
        return

    # ---------- real run: convert while scanning ----------
    lock_path = acquire_lock(state_dir)
    atexit.register(lambda p=lock_path: p.unlink(missing_ok=True))
    tmp_root = state_dir / "tmp"
    shutil.rmtree(tmp_root, ignore_errors=True)
    tmp_root.mkdir(parents=True)

    global PRIO
    mode = ("delete originals after conversion" if args.delete_originals
            else "originals untouched in raw/")
    if args.background:
        mode += " | background priority (low CPU/disk)"
    elif args.auto_background:
        PRIO = PriorityManager(con, args.idle_minutes * 60)
        threading.Thread(target=PRIO.monitor, daemon=True).start()
        mode += (f" | auto background (full speed after {args.idle_minutes:g}m idle, "
                 f"currently {'background' if PRIO.bg else 'full speed'})")
    settings = f"{args.compat}, lossy, preview p{args.preview}"
    if not args.no_fastload:
        settings += ", fast-load"
    if args.side:
        settings += f", max side {args.side}px"
    print(f">>> RUNNING: scanning and converting simultaneously "
          f"with {args.jobs} parallel converters", flush=True)
    print(f">>> settings: {settings} | {mode}", flush=True)
    print(f">>> one line prints per finished file; Ctrl-C once stops cleanly and "
          f"re-running resumes (Ctrl-Z only suspends — avoid)\n", flush=True)

    caff = None
    if sys.platform == "darwin" and not args.no_caffeinate:
        try:
            caff = subprocess.Popen(
                ["caffeinate", "-i", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            pass

    def on_sigint(signum, frame):
        if STOP.is_set():  # second Ctrl-C: hard exit
            os._exit(130)
        STOP.set()
        con.say("\nstopping after in-flight conversions finish "
                "(Ctrl-C again to force quit; re-run to resume)...")

    signal.signal(signal.SIGINT, on_sigint)

    q: queue.Queue = queue.Queue(maxsize=max(2, args.jobs) * 2)
    slock = threading.Lock()
    t0 = time.time()
    manifest = open(manifest_path, "a")
    flog = open(fail_log_path, "a")

    def report(job: Job, success: bool, msg: str, out_size: int):
        if msg == "cancelled":
            return
        with slock:
            stats["done_bytes"] += job.size
            n = stats["ok"] + stats["failed"] + 1
            total = f"{stats['queued']}{'' if not scanning.is_set() else '+'}"
            if success:
                stats["ok"] += 1
                stats["saved_bytes"] += job.size - out_size
                stats["converted_src_bytes"] += job.size
                for r in sorted({job.rel, job.dst_rel}):
                    manifest.write(r + "\n")
                    done_rels.add(r)
                manifest.flush()
                if job.size and out_size <= job.size:
                    pct = f"{(1 - out_size / job.size) * 100:.0f}% smaller"
                else:
                    pct = f"{(out_size / job.size - 1) * 100:.0f}% LARGER" \
                          if job.size else "?"
                con.say(f"[{n}/{total}] {job.rel}  "
                        f"{human(job.size)} -> {human(out_size)}  ({pct})")
                if msg:
                    con.say(f"WARNING: {job.src}: {msg}")
            else:
                stats["failed"] += 1
                flog.write(f"{time.strftime('%F %T')}\t{job.src}\t{msg}\n")
                flog.flush()
                con.say(f"[{n}/{total}] FAILED: {job.src} ({msg})")
            if n % 50 == 0:
                elapsed = time.time() - t0
                rate = stats["done_bytes"] / elapsed if elapsed else 0
                avg = (f"{stats['saved_bytes'] / stats['converted_src_bytes'] * 100:.0f}%"
                       if stats["converted_src_bytes"] else "n/a")
                if not scanning.is_set():
                    # scan finished: queued_bytes is the exact remaining work
                    left = stats["queued_bytes"] - stats["done_bytes"]
                    eta = f"eta {human_eta(left / rate / 3600)}" if rate else "eta ?"
                elif stats["est_bytes"] and rate:
                    # still scanning: lean on the background estimate; mark it
                    # rough until the estimate walk has covered the whole tree
                    left = max(0, stats["est_bytes"] - stats["done_bytes"])
                    eta = (f"eta ~{human_eta(left / rate / 3600)}"
                           f"{'' if est_done.is_set() else ' (rough, refining)'}")
                else:
                    eta = "eta pending (estimating)"
                con.say(f"[{n}/{total}] ok={stats['ok']} failed={stats['failed']} "
                        f"{human(rate)}/s  saved {human(stats['saved_bytes'])} "
                        f"(avg {avg} smaller)  {eta}")

    def worker():
        while True:
            job = q.get()
            if job is None:
                q.task_done()
                return
            try:
                report(*convert_one(args, job, tmp_root))
            except Exception as e:
                con.say(f"WARNING: internal error on {job.src}: {e}")
            q.task_done()

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(args.jobs)]
    for t in threads:
        t.start()

    def emit_move(src, dst):
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            with slock:
                stats["moved"] += 1
        except OSError as e:
            con.say(f"WARNING: could not move {src}: {e}")

    def emit_src(s):
        try:
            job = Job(root, s)
        except OSError as e:
            con.say(f"WARNING: cannot read {s}: {e}")
            return
        if s.parent.name.lower() == RAW_DIR_NAME:
            raw_ldng[s.parent] = job.dst.parent
        with slock:
            stats["queued"] += 1
            stats["queued_bytes"] += job.size
        q.put(job)  # blocks when converters are behind: natural backpressure

    print(f"scanning {root} (conversion starts immediately) ...", flush=True)
    threading.Thread(target=estimate_workload,
                     args=(root, exts, done_rels, stats, est_done),
                     daemon=True).start()
    raw_dirs = scan(root, exts, done_rels, stats, con, emit_move, emit_src)
    scanning.clear()
    con.clear()
    report_scan(stats, con)

    for _ in threads:
        q.put(None)
    for t in threads:
        t.join()
    manifest.close()
    flog.close()

    shutil.rmtree(tmp_root, ignore_errors=True)
    if caff:
        caff.terminate()

    if stats["moved"]:
        con.say(f"moved {stats['moved']} existing lossy DNG(s) from raw/ into ldng/")
    # Sweep strays even after a Ctrl-C: it only copies missing strays into
    # ldng/ folders that already exist, so an interrupted run still catches
    # up every folder it finished scanning, and repeated resumes progressively
    # complete the whole tree. (A folder whose ldng/ isn't there yet is simply
    # skipped now and swept once its conversions land.)
    if not args.delete_originals:
        sweep_strays(raw_dirs, raw_ldng, con)
    if not stats["queued"] and not stats["moved"]:
        print("nothing to do")

    avg = (f", {stats['saved_bytes'] / stats['converted_src_bytes'] * 100:.0f}% smaller"
           if stats["converted_src_bytes"] else "")
    print(f"\ndone: {stats['ok']} converted ({human(stats['saved_bytes'])} saved{avg}), "
          f"{stats['failed']} failed, {stats['skipped']} previously done")
    if stats["failed"]:
        print(f"failures logged to {fail_log_path}; re-run to retry them")
    if STOP.is_set():
        print("run was interrupted; re-run the same command to resume")
        sys.exit(1)


def report_scan(stats: dict, con: Console):
    con.say(f"found {stats['found']} candidate files: {stats['skipped']} already "
            f"converted, {stats['already_lossy']} already lossy DNG, "
            f"{stats['warned']} skipped with warnings, {stats['queued']} to do "
            f"({human(stats['queued_bytes'])} of source data)")
    if stats["dupes"]:
        con.say(f"note: {stats['dupes']} frames exist as more than one file "
                f"(raw + DNG); one output is made per frame — an existing lossy "
                f"DNG wins, then the true raw")
    if stats["moved"]:
        con.say(f"note: {stats['moved']} lossy DNGs were sitting in raw/ folders; "
                f"moving them into ldng/ (not re-converted)")
    if stats["nonraw"]:
        con.say(f"note: {stats['nonraw']} non-raw image files (JPEG/TIFF/HEIC/...) "
                f"present; the DNG Converter CLI cannot convert these")


if __name__ == "__main__":
    main()
