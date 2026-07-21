# lossy-dng-archive

Convert a photo archive to **lossy DNG, in place**, with the exact same specs
as Lightroom's *Convert Photo to DNG* dialog — as a long-running, resumable
CLI job you can aim at a multi-TB archive.

Uses the [Adobe DNG Converter](https://helpx.adobe.com/camera-raw/using/adobe-dng-converter.html)
CLI (shares its DNG SDK with Lightroom), driven by `ldng.py`.

## What it does

Originals are expected to (mostly) live in folders named `raw` and are
**never moved or modified**. Converted DNGs go into a new sibling folder
named `ldng`. Strays inside a `raw/` folder (a TIFF, JPG etc.) are
**copied** into `ldng/` too — afterwards both folders hold the same number
of files, so a simple count confirms the job is fully done:

```
# in a raw/ folder — the normal case:
2020/trip/raw/img.ARW   →   2020/trip/raw/img.ARW        (original, stays put)
                            2020/trip/ldng/img.dng       (lossy DNG)
2020/trip/raw/scan.tif  →   stays in raw/  +  a copy in ldng/

# loose file, not in a raw/ folder:
2020/trip/img.ARW       →   stays put  +  2020/trip/ldng/img.dng
```

With `--delete-originals` (the "Delete originals after successful
conversion" checkbox) each original is deleted once its DNG is verified;
strays stay put and no stray copies are made.

Conversion settings (defaults = the Lightroom dialog):

| Lightroom setting                  | Default              | Override            |
|------------------------------------|----------------------|---------------------|
| Compatibility: Camera Raw 16.0     | `-cr16.0` (JPEG XL)  | `--compat cr7.1` for classic 8-bit JPEG lossy / older software |
| JPEG Preview: Medium               | `-p1`                | `--preview 0/1/2`   |
| Embed Fast Load Data: on           | `-fl`                | `--no-fastload`     |
| Use Lossy Compression: on          | `-lossy`             | always on           |
| Embed Original Raw File: off       | (not embedded)       | —                   |
| Limit pixel size                   | full resolution      | `--side N`          |

On the test fixtures (61MP Sony ARW), output DNGs came out 60–75% smaller
than the originals.

## No warranty — verify before you delete anything

**This software comes with absolutely no warranty of any kind.** It is
provided as-is under the [MIT License](LICENSE). You run it against your own
irreplaceable photos entirely at your own risk, and the author accepts no
liability for lost, corrupted, or degraded data.

Read this before you point it at an archive:

- **Lossy DNG is lossy, and it is a one-way door.** The original raw cannot
  be reconstructed from the DNG. If you delete an original and later decide
  the conversion wasn't good enough, that image is gone in its original
  quality, permanently.
- **By default this script deletes nothing.** Originals are only ever read.
  Every run leaves your `raw/` files exactly where they were, and that is
  deliberate: the safe path is to convert, satisfy *yourself* that the DNGs
  are good, and then delete the originals with your own hands, once.
- **Verifying the outputs is your job, not the script's.** `--verify` audits
  every DNG and is a good first gate, but it checks *structure* — that the
  file parses, is lossy-compressed, has real dimensions, and isn't truncated.
  It cannot tell you the picture looks right. Nothing here substitutes for
  opening a real sample in Lightroom (or your editor of choice) and looking
  at it, across a spread of cameras and file types in your archive.
- **Have a backup that you have restored from.** An unverified backup is a
  rumour. This tool is not a backup strategy.

`--delete-originals` exists (it mirrors the Lightroom checkbox), but it is
strictly opt-in, and on an archive you cannot re-shoot I'd suggest not using
it: it removes each original the moment that one DNG passes validation, so
you never get to review the finished set before the sources are gone. Convert
first, `--verify`, look at the results, then delete on your own terms.

## Running it on a large archive

```bash
# see what it would do first
python3 ldng.py /Volumes/Archive --dry-run

# run it (inside tmux/screen so an SSH drop doesn't kill it)
python3 ldng.py /Volumes/Archive --jobs 4

# or let it grind away without hogging the machine
python3 ldng.py /Volumes/Archive --background

# full speed while you're away, background while you're at the keyboard
python3 ldng.py /Volumes/Archive --auto-background

# afterwards: audit every DNG in every ldng/ folder for corruption
python3 ldng.py /Volumes/Archive --verify
```

- **Conversion starts immediately.** The scan and the converters run
  simultaneously: each folder is resolved as soon as it has been walked and
  its files go straight to the workers, while the scan crawls on. No more
  waiting half an hour for a 700k-file volume to be indexed first — and no
  need to run subsets of folders separately.
- **Resume:** kill it whenever (one Ctrl-C = clean stop after in-flight files
  finish). Re-run the *same command with the same root path* and it continues.
  Completed work is tracked in `ROOT/.ldng-state/manifest.txt`.
- **Ctrl-Z does NOT stop it** — it suspends the process, which keeps holding
  the root. Use Ctrl-C. If you did Ctrl-Z, bring it back with `fg` first.
- **One instance per root:** a lock file (`.ldng-state/lock.pid`) makes a
  second invocation refuse to start while another is running (or suspended).
  Stale locks from dead processes are reclaimed automatically.
- **Network volumes are handled:** macOS SMB shares can list files twice in
  huge folders; the scan dedupes, one output is never queued twice, and
  workers re-check the source/output right before converting.
- **Crash-safe:** DNGs are written to a temp dir and moved into place
  atomically — a killed run never leaves a half-written DNG in your archive.
- **Every output is validated before it counts:** the finished DNG's TIFF
  structure is parsed and checked — main image present, lossy-compressed,
  real dimensions, and all image data lying inside the file (catches silent
  truncation from flaky network writes). A file that fails validation is
  discarded, logged as a failure, and retried next run; the original is
  never touched.
- **`--verify` audits after the fact:** converts nothing, re-reads every
  DNG in every `ldng/` folder and runs the same structural check against
  each (parallel readers). Corrupt files are listed, logged to
  `.ldng-state/verify-failures.log`, and the run exits non-zero. It also
  flags anything in `ldng/` that is *convertible but not lossy yet* — a
  lossless DNG or a raw you copied in by hand — as `CONVERTIBLE` rather
  than corrupt, so it is never mistaken for something to delete. Stray
  non-raw files (TIFF/JPG/xmp) are ignored: the sweep puts them there on
  purpose and the converter CLI cannot convert them anyway.
- **`--verify --fix` repairs what it finds:** each corrupt output is
  re-encoded from its original (located in the sibling `raw/` or loose
  next to `ldng/`), and each `CONVERTIBLE` file is converted to a lossy
  DNG in place — a lossless DNG replaces itself, a stray raw gains a
  `.dng` beside it and is itself left alone. A raw whose `.dng` already
  exists is reported `SKIPPED` for you to resolve, not deleted.
  A corrupt output is deleted only once an original to rebuild from has
  been found; with no original it is renamed to `<name>.corrupt` rather
  than destroyed, which also frees the `.dng` name so a future run can
  regenerate it once a source exists.
- **Failures** (corrupt/unsupported files) are logged to
  `ROOT/.ldng-state/failures.log`, don't stop the run, and are retried on the
  next run.
- The machine is held awake for the duration (`caffeinate`); progress lines
  show throughput, space saved, and ETA every 25 files.
- `--jobs 4` is a sane default on this 12-core machine; the converter is
  itself multithreaded, so more jobs mostly helps when files are small.
- `--background` runs the converters at macOS background priority
  (`taskpolicy -c background`): throttled CPU on efficiency cores and low
  disk-I/O priority, so the Mac stays fully responsive for other work. The
  conversion takes longer, but you won't notice it running.
- `--auto-background` is the best of both: converters run **full speed
  while you're away** and drop to background priority within ~10 seconds of
  any keyboard/mouse activity, returning to full speed after
  `--idle-minutes` (default 3) without input. Running processes are
  retargeted live (`taskpolicy -b/-B -p`), so the switch is instant — no
  waiting for the current files to finish.

## Things to know

- Aim the script at a folder that *contains* `raw/` folders, not at a `raw/`
  or `ldng/` folder itself (it refuses, since `ldng/` must be created next
  to `raw/`).
- **`ldng/` folders are never scanned** (nor are legacy `raw-<ext>` folders
  from earlier layouts) — outputs are never re-converted.
- **Lightroom and photo-library bundles are never scanned**: `*.lrdata`
  (Previews / Smart Previews — the latter is full of DNGs), `*.lrcat-data`,
  `*.lrlibrary`, `*.photoslibrary`, `*.aplibrary`. Catalog internals stay
  pristine.
- **Nothing in `raw/` is ever moved or modified** (unless you pass
  `--delete-originals`). Strays (TIFF/JPG/…) are *copied* into `ldng/` so
  the two folders' file counts match when the job is done.
- **Lossy DNGs found inside a `raw/` folder are moved to `ldng/`** — they're
  finished outputs parked in the wrong place, so they're relocated, never
  re-compressed. If the same frame's raw file is also present, the existing
  lossy DNG wins and the raw is not converted again.
- **Source `.dng` files** are converted too, with the lossy copy going to
  `ldng/` like everything else. DNGs whose main image is *already*
  lossy-compressed are detected and skipped — a lossy DNG is never
  re-compressed, which would degrade it further. `--skip-dng` skips all DNG
  sources.
- **Non-raw files (JPEG/TIFF/HEIC/PNG/…) cannot be converted.** Lightroom
  with "Only convert Raw files" unchecked wraps them into DNG; the DNG
  Converter CLI rejects them ("Not a supported raw file" — verified). The
  scan counts and reports them, and leaves them alone.
- The manifest stores root-relative paths — always resume with the same ROOT
  argument. It records sources, outputs, *and* kept originals, so re-scans
  skip everything already handled. Don't delete `.ldng-state/` mid-archive;
  finished DNGs would be re-examined (though still caught by the
  already-lossy detection).

## Tests

The test suite runs **real conversions**, so it needs sample raw files.
Drop a handful (at least 14) of your own raws into `./raw/` — it's
git-ignored, so they stay local and are never committed. Then run:

```bash
./run-tests.sh
```

It copies those fixtures into a scratch tree and converts there — your
files in `./raw/` are only read, never modified. (Don't point `ldng.py`
itself at the project folder.) Covers: raw/-located and loose sources, stray copying
and count parity, resume/no-op re-run, `--delete-originals`, `--dry-run`,
corrupt-file handling, lossless-DNG conversion, already-lossy detection,
lossy-DNG relocation, the instance lock, `--background` / `--auto-background`,
Lightroom preview-bundle exclusion, output validation, and `--verify` /
`--verify --fix`. Output specs are checked with exiftool (main-image JPEG XL
compression, embedded preview, macOS-readable).

## License

[MIT](LICENSE) — free to use, modify, and distribute, with **no warranty and
no liability whatsoever**. See [No warranty — verify before you delete
anything](#no-warranty--verify-before-you-delete-anything) before you run
this against photos you care about.
