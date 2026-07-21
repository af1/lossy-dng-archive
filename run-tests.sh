#!/bin/bash
# Tests for ldng.py against real conversions of the fixture files in ./raw/.
# Fixtures are only ever COPIED into a scratch tree — never modified.
#
#   ./run-tests.sh                 # scratch tree in mktemp
#   LDNG_TEST_DIR=/path ./run-tests.sh
set -u
cd "$(dirname "$0")"

CONVERTER="/Applications/Adobe DNG Converter.app/Contents/MacOS/Adobe DNG Converter"
FIXTURES=(raw/*.ARW)
if [ ! -f "${FIXTURES[0]}" ] || [ "${#FIXTURES[@]}" -lt 14 ]; then
    echo "need at least 14 fixture raw files in ./raw/" >&2
    exit 1
fi

TESTROOT="${LDNG_TEST_DIR:-$(mktemp -d /tmp/ldng-test.XXXXXX)}"
mkdir -p "$TESTROOT"
echo "test root: $TESTROOT"

PASS=0
FAIL=0
ok()   { echo "  ok:   $1"; PASS=$((PASS + 1)); }
fail() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }
check() { # check <description> <command...>
    local desc="$1"; shift
    if "$@" >/dev/null 2>&1; then ok "$desc"; else fail "$desc"; fi
}

no_match() { ! grep -q "$1"; }   # true when stdin contains no matching line

is_lossy() { # MAIN image (SubfileType 0) compression is lossy JPEG (34892)
    # or JPEG XL (52546). Previews use JXL even in lossless DNGs, so only
    # the main-image IFD is meaningful.
    local grp comp
    grp=$(exiftool -a -G1 -n -SubfileType "$1" 2>/dev/null \
          | awk -F'[][]' '/: 0$/{print $2; exit}')
    [ -n "$grp" ] || return 1
    comp=$(exiftool -a -G1 -n -Compression "$1" 2>/dev/null \
           | grep -F "[$grp]" | awk '{print $NF}')
    [ "$comp" = "34892" ] || [ "$comp" = "52546" ]
}
has_preview() {
    [ "$(exiftool -b -PreviewImage "$1" 2>/dev/null | wc -c)" -gt 1000 ]
}
smaller_than() { # $1 smaller than $2
    [ "$(stat -f%z "$1")" -lt "$(stat -f%z "$2")" ]
}

run_ldng() { python3 ldng.py "$@" --no-caffeinate; }

echo
echo "=== t1: fresh run — DNGs into ldng/, originals untouched, strays copied ==="
T1="$TESTROOT/t1"
mkdir -p "$T1/A/B" "$T1/C/raw"
cp "${FIXTURES[0]}" "$T1/A/one.ARW"
cp "${FIXTURES[1]}" "$T1/A/B/two.ARW"
cp "${FIXTURES[2]}" "$T1/three.ARW"
cp "${FIXTURES[7]}" "$T1/C/raw/four.ARW"
head -c 50000 "${FIXTURES[7]}" > "$T1/C/raw/stray.tif"
head -c 40000 "${FIXTURES[7]}" > "$T1/C/raw/keeper.jpg"
out=$(run_ldng "$T1" --jobs 3)
echo "$out"
check "startup banner shows RUNNING"          grep -q ">>> RUNNING" <<<"$out"
check "per-file size report printed"          grep -q "% smaller)" <<<"$out"
check "one size report per converted file" \
    test "$(grep -c -- '-> .*(.*% smaller)' <<<"$out")" -eq 4
for f in A/one A/B/two three; do
    dir=$(dirname "$f"); base=$(basename "$f")
    check "$f: DNG in ldng/"              test -s "$T1/$dir/ldng/$base.dng"
    check "$f: original untouched"        test -f "$T1/$f.ARW"
    check "$f: DNG smaller than raw"      smaller_than "$T1/$dir/ldng/$base.dng" "$T1/$f.ARW"
    check "$f: DNG lossy-compressed"      is_lossy "$T1/$dir/ldng/$base.dng"
    check "$f: DNG has JPEG preview"      has_preview "$T1/$dir/ldng/$base.dng"
    check "$f: DNG readable by macOS"     sips -g pixelWidth "$T1/$dir/ldng/$base.dng"
done
check "raw/-located: DNG in sibling ldng/"    test -s "$T1/C/ldng/four.dng"
check "raw/-located: original stays in raw/"  test -f "$T1/C/raw/four.ARW"
check "raw/-located: DNG lossy-compressed"    is_lossy "$T1/C/ldng/four.dng"
check "stray.tif stays in raw/"               test -f "$T1/C/raw/stray.tif"
check "stray.tif copied to ldng/"             test -f "$T1/C/ldng/stray.tif"
check "keeper.jpg stays in raw/"              test -f "$T1/C/raw/keeper.jpg"
check "keeper.jpg copied to ldng/"            test -f "$T1/C/ldng/keeper.jpg"
check "raw/ and ldng/ hold equal file counts" \
    test "$(ls "$T1/C/raw" | wc -l)" -eq "$(ls "$T1/C/ldng" | wc -l)"
check "manifest has 8 lines (src+dst per file)" \
    test "$(wc -l < "$T1/.ldng-state/manifest.txt")" -eq 8

echo
echo "=== t2: re-run resumes — nothing to do, nothing re-converted ==="
before=$(find "$T1" -type f | sort | xargs stat -f'%N %z %m')
out=$(run_ldng "$T1")
check "reports nothing to do"      grep -q "nothing to do" <<<"$out"
after=$(find "$T1" -type f | sort | xargs stat -f'%N %z %m')
check "tree unchanged by re-run"   test "$before" = "$after"

echo
echo "=== t2b: new file later converts into the existing ldng/ folder ==="
cp "${FIXTURES[9]}" "$T1/C/raw/five.ARW"
run_ldng "$T1"
check "five.dng created in ldng/"      test -s "$T1/C/ldng/five.dng"
check "five original stays in raw/"    test -f "$T1/C/raw/five.ARW"

echo
echo "=== t3: --delete-originals — originals removed, strays stay, no copies ==="
T3="$TESTROOT/t3"
mkdir -p "$T3/E/raw"
cp "${FIXTURES[3]}" "$T3/del.ARW"
cp "${FIXTURES[8]}" "$T3/E/raw/del2.ARW"
head -c 50000 "${FIXTURES[8]}" > "$T3/E/raw/stray.tif"
run_ldng "$T3" --delete-originals
check "del.dng created in ldng/"       test -s "$T3/ldng/del.dng"
check "loose original deleted"         test ! -f "$T3/del.ARW"
check "raw/-located: DNG in ldng/"     test -s "$T3/E/ldng/del2.dng"
check "raw/-located: original deleted" test ! -f "$T3/E/raw/del2.ARW"
check "stray.tif left in raw/"         test -f "$T3/E/raw/stray.tif"
check "stray.tif NOT copied"           test ! -f "$T3/E/ldng/stray.tif"
check "del.dng lossy-compressed"       is_lossy "$T3/ldng/del.dng"

echo
echo "=== t4: --dry-run changes nothing ==="
T4="$TESTROOT/t4"
mkdir -p "$T4"
cp "${FIXTURES[4]}" "$T4/dry.ARW"
out=$(run_ldng "$T4" --dry-run)
check "dry-run lists the file"     grep -q "dry.ARW" <<<"$out"
check "original untouched"         test -f "$T4/dry.ARW"
check "no ldng dir produced"       test ! -d "$T4/ldng"
check "no state dir created"       test ! -d "$T4/.ldng-state"

echo
echo "=== t5: corrupt file fails without stopping the run ==="
T5="$TESTROOT/t5"
mkdir -p "$T5"
head -c 100000 "${FIXTURES[5]}" > "$T5/corrupt.ARW"
cp "${FIXTURES[6]}" "$T5/good.ARW"
run_ldng "$T5" --jobs 2
check "good file converted"        test -s "$T5/ldng/good.dng"
check "good original untouched"    test -f "$T5/good.ARW"
check "corrupt file not converted" test ! -f "$T5/ldng/corrupt.dng"
check "failure logged"             grep -q "corrupt.ARW" "$T5/.ldng-state/failures.log"
check "corrupt original untouched" test -f "$T5/corrupt.ARW"

echo
echo "=== t6: lossless source .dng converts into ldng/, source untouched ==="
T6="$TESTROOT/t6"
mkdir -p "$T6/raw"
"$CONVERTER" -cr16.0 -p1 -fl -d "$T6/raw" -o lossless.dng "$PWD/${FIXTURES[10]}" >/dev/null 2>&1
if [ -s "$T6/raw/lossless.dng" ]; then
    run_ldng "$T6"
    check "lossy DNG in ldng/"         test -s "$T6/ldng/lossless.dng"
    check "ldng copy is lossy"         is_lossy "$T6/ldng/lossless.dng"
    check "source dng untouched"       test -f "$T6/raw/lossless.dng"
    if is_lossy "$T6/raw/lossless.dng"; then
        fail "source dng still lossless"
    else
        ok "source dng still lossless"
    fi
    check "ldng copy smaller"          smaller_than "$T6/ldng/lossless.dng" "$T6/raw/lossless.dng"
else
    fail "could not create lossless fixture dng"
fi

echo
echo "=== t7: already-lossy DNG is never re-compressed ==="
T7="$TESTROOT/t7"
mkdir -p "$T7"
cp "$T3/ldng/del.dng" "$T7/lossy.dng"
out=$(run_ldng "$T7")
check "detected as already lossy"  grep -q "1 already lossy" <<<"$out"
check "reports nothing to do"      grep -q "nothing to do" <<<"$out"
check "file untouched"             cmp -s "$T3/ldng/del.dng" "$T7/lossy.dng"

echo
echo "=== t8: refuses a root that is itself a raw or ldng folder ==="
T8="$TESTROOT/t8parent/raw"
mkdir -p "$T8" "$TESTROOT/t8parent/ldng"
out=$(run_ldng "$T8" 2>&1)
check "refuses raw root"           grep -q "aim at its parent" <<<"$out"
out=$(run_ldng "$TESTROOT/t8parent/ldng" 2>&1)
check "refuses ldng root"          grep -q "aim at its parent" <<<"$out"

echo
echo "=== t9: mixed extensions all convert into one ldng/ ==="
T9="$TESTROOT/t9"
mkdir -p "$T9/M/raw"
cp "${FIXTURES[11]}" "$T9/M/raw/a1.ARW"
cp "${FIXTURES[12]}" "$T9/M/raw/a2.ARW"
cp "${FIXTURES[13]}" "$T9/M/raw/b.SR2"   # same Sony raw content, minority ext
run_ldng "$T9" --jobs 3
check "a1.dng in ldng/"                test -s "$T9/M/ldng/a1.dng"
check "a2.dng in ldng/"                test -s "$T9/M/ldng/a2.dng"
check "b.dng in ldng/"                 test -s "$T9/M/ldng/b.dng"
check "all originals stay in raw/"     test -f "$T9/M/raw/a1.ARW" -a -f "$T9/M/raw/a2.ARW" -a -f "$T9/M/raw/b.SR2"
check "equal file counts raw/ vs ldng/" \
    test "$(ls "$T9/M/raw" | wc -l)" -eq "$(ls "$T9/M/ldng" | wc -l)"

echo
echo "=== t10: refuses to run while another instance holds the lock ==="
T10="$TESTROOT/t10"
mkdir -p "$T10/.ldng-state"
cp "${FIXTURES[0]}" "$T10/locked.ARW"
echo $$ > "$T10/.ldng-state/lock.pid"      # this shell's pid = alive
out=$(run_ldng "$T10" 2>&1)
check "refuses while lock held"        grep -q "already working on this root" <<<"$out"
check "mentions Ctrl-Z suspend"        grep -q "Ctrl-Z" <<<"$out"
check "did not convert"                test ! -f "$T10/ldng/locked.dng"
sleep 0.1 &
DEAD=$!
wait $DEAD                                  # now certainly a dead pid
echo $DEAD > "$T10/.ldng-state/lock.pid"
run_ldng "$T10"
check "stale lock reclaimed, converted"  test -s "$T10/ldng/locked.dng"
check "lock released after run"          test ! -f "$T10/.ldng-state/lock.pid"

echo
echo "=== t11: --background converts at low priority ==="
T11="$TESTROOT/t11"
mkdir -p "$T11"
cp "${FIXTURES[1]}" "$T11/bg.ARW"
out=$(run_ldng "$T11" --background)
echo "$out" | grep "RUNNING\|smaller"
check "banner shows background mode"   grep -q "background priority" <<<"$out"
check "converted successfully"         test -s "$T11/ldng/bg.dng"
check "output lossy-compressed"        is_lossy "$T11/ldng/bg.dng"

echo
echo "=== t12: Lightroom preview bundles are never scanned ==="
T12="$TESTROOT/t12"
mkdir -p "$T12/cat Smart Previews.lrdata/1A" "$T12/cat Previews.lrdata" "$T12/raw"
cp "${FIXTURES[2]}" "$T12/cat Smart Previews.lrdata/1A/preview.dng.ARW"
cp "${FIXTURES[2]}" "$T12/cat Smart Previews.lrdata/1A/smart.ARW"
cp "${FIXTURES[3]}" "$T12/raw/real.ARW"
out=$(run_ldng "$T12")
check "only the real file was found"   grep -q "found 1 candidate" <<<"$out"
check "real file converted"            test -s "$T12/ldng/real.dng"
check "bundle contents untouched"      test ! -d "$T12/cat Smart Previews.lrdata/ldng"
check "no dng made from bundle files" \
    test -z "$(find "$T12/cat Smart Previews.lrdata" -name '*.dng')"

echo
echo "=== t13: frame present as raw + lossless DNG — raw wins, one output ==="
T13="$TESTROOT/t13"
mkdir -p "$T13/raw"
"$CONVERTER" -cr16.0 -p1 -fl -d "$T13/raw" -o pair.dng "$PWD/${FIXTURES[4]}" >/dev/null 2>&1
cp "${FIXTURES[4]}" "$T13/raw/pair.NEF"   # .dng sorts before .nef alphabetically
out=$(run_ldng "$T13")
check "duplicate summarized, not warned"  grep -q "1 frames exist as more than one file" <<<"$out"
check "no per-file collision warning"     bash -c "! grep -q 'both map to' <<<'$out'"
check "single output produced"            test -s "$T13/ldng/pair.dng"
check "converted from the raw (manifest)" grep -q "raw/pair.NEF" "$T13/.ldng-state/manifest.txt"
check "both sources untouched" test -f "$T13/raw/pair.NEF" -a -f "$T13/raw/pair.dng"

echo
echo "=== t14: lossy DNGs parked in raw/ are moved to ldng/, not re-converted ==="
T14="$TESTROOT/t14"
mkdir -p "$T14/raw"
cp "$T3/ldng/del.dng" "$T14/raw/parked.dng"        # lossy, alone
cp "$T3/E/ldng/del2.dng" "$T14/raw/same.dng"       # lossy, frame also has an ARW
cp "${FIXTURES[6]}" "$T14/raw/same.ARW"
cp "${FIXTURES[5]}" "$T14/raw/fresh.ARW"
out=$(run_ldng "$T14")
check "reports the moves"              grep -q "moved 2 existing lossy DNG" <<<"$out"
check "parked.dng moved to ldng/"      test -s "$T14/ldng/parked.dng"
check "parked.dng gone from raw/"      test ! -f "$T14/raw/parked.dng"
check "moved file identical"           cmp -s "$T14/ldng/parked.dng" "$T3/ldng/del.dng"
check "same.dng moved (won over ARW)"  cmp -s "$T14/ldng/same.dng" "$T3/E/ldng/del2.dng"
check "same.ARW untouched"             test -f "$T14/raw/same.ARW"
check "same.ARW was not converted"     bash -c "! grep -q 'raw/same.ARW' '$T14/.ldng-state/manifest.txt'"
check "fresh.ARW converted normally"   test -s "$T14/ldng/fresh.dng"

echo
echo "=== t15: --auto-background converts and reports its mode ==="
T15="$TESTROOT/t15"
mkdir -p "$T15"
cp "${FIXTURES[2]}" "$T15/auto.ARW"
out=$(run_ldng "$T15" --auto-background --idle-minutes 0.1)
check "banner shows auto background"   grep -q "auto background" <<<"$out"
check "converted successfully"         test -s "$T15/ldng/auto.dng"
out=$(run_ldng "$T15" --background --auto-background 2>&1)
check "flags are mutually exclusive"   grep -q "not allowed with" <<<"$out"

echo
echo "=== t16: output validation catches corrupt DNGs ==="
V="$TESTROOT/t16"
mkdir -p "$V"
cp "$T1/A/ldng/one.dng" "$V/good.dng"
head -c 200000 "$V/good.dng" > "$V/truncated.dng"     # cut mid image data
head -c 300000 /dev/urandom > "$V/garbage.dng"
cat > "$V/check.py" <<'EOF'
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("ldng", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
err = m.validate_dng(Path(sys.argv[2]))
if err:
    print(err)
sys.exit(0 if err is None else 1)
EOF
check "real output passes validation"  python3 "$V/check.py" "$PWD/ldng.py" "$V/good.dng"
check "truncated DNG rejected" \
    bash -c "! python3 '$V/check.py' '$PWD/ldng.py' '$V/truncated.dng'"
check "garbage file rejected" \
    bash -c "! python3 '$V/check.py' '$PWD/ldng.py' '$V/garbage.dng'"

echo
echo "=== t17: --verify audits existing outputs ==="
out=$(run_ldng "$T1" --verify)
check "all-good tree passes"           grep -q "verify OK: all" <<<"$out"
cp "$V/truncated.dng" "$T1/C/ldng/bad.dng"
out=$(run_ldng "$T1" --verify 2>&1)
rc=$?
check "corrupt output detected"        grep -q "CORRUPT.*bad.dng" <<<"$out"
check "verify exits nonzero"           test "$rc" -ne 0
check "verify failure logged"          grep -q "bad.dng" "$T1/.ldng-state/verify-failures.log"
rm "$T1/C/ldng/bad.dng"
out=$(run_ldng "$T1" --verify)
check "clean again after removal"      grep -q "verify OK: all" <<<"$out"

echo
echo "=== t18: --verify --fix re-encodes corrupt outputs in place ==="
head -c 200000 "$T9/M/ldng/a1.dng" > "$T9/M/ldng/a1.dng.tmp" \
    && mv "$T9/M/ldng/a1.dng.tmp" "$T9/M/ldng/a1.dng"        # corrupt a real output
cp "$V/truncated.dng" "$T9/M/ldng/orphan.dng"                # corrupt with no source
out=$(run_ldng "$T9" --verify --fix 2>&1)
check "both corruptions detected"      grep -q "2 of .* outputs corrupt" <<<"$out"
check "a1 re-encoded"                  grep -q "re-encoded.*a1.dng" <<<"$out"
check "a1 valid again"                 python3 "$V/check.py" "$PWD/ldng.py" "$T9/M/ldng/a1.dng"
check "a1 is lossy"                    is_lossy "$T9/M/ldng/a1.dng"
check "orphan reported unrecoverable"  grep -q "UNRECOVERABLE.*orphan.dng" <<<"$out"
check "orphan removed"                 test ! -f "$T9/M/ldng/orphan.dng"
out=$(run_ldng "$T9" --verify)
check "tree verifies clean after fix"  grep -q "verify OK: all" <<<"$out"
out=$(run_ldng "$T9" --fix 2>&1)
check "--fix alone is rejected"        grep -q "only makes sense" <<<"$out"

echo
echo "=== t19: --verify --fix converts not-yet-lossy files sitting in ldng/ ==="
T10="$TESTROOT/t10"
mkdir -p "$T10/S/raw"
cp "${FIXTURES[9]}" "$T10/S/raw/keep.ARW"
run_ldng "$T10" --jobs 2 >/dev/null 2>&1                 # normal run -> ldng/keep.dng
# the things an operator ends up hand-copying into ldng/:
"$CONVERTER" -cr16.0 -p1 -d "$T10/S/ldng" -o hand.dng \
    "${FIXTURES[10]}" >/dev/null 2>&1                    # a LOSSLESS dng
cp "${FIXTURES[11]}" "$T10/S/ldng/loose.ARW"             # raw, no matching dng
cp "${FIXTURES[12]}" "$T10/S/ldng/keep.ARW"              # raw shadowed by keep.dng
head -c 50000 "${FIXTURES[7]}" > "$T10/S/ldng/scan.tif"  # legit stray copy

out=$(run_ldng "$T10" --verify 2>&1)
check "lossless dng flagged convertible" grep -q "CONVERTIBLE.*hand.dng" <<<"$out"
check "lossless dng not called corrupt"  no_match "CORRUPT.*hand.dng" <<<"$out"
check "loose raw flagged convertible"    grep -q "CONVERTIBLE.*loose.ARW" <<<"$out"
check "stray tif ignored by verify"      no_match "scan.tif" <<<"$out"

out=$(run_ldng "$T10" --verify --fix 2>&1)
check "hand.dng converted in place"      grep -q "converted.*hand.dng" <<<"$out"
check "hand.dng is now lossy"            is_lossy "$T10/S/ldng/hand.dng"
check "loose raw gained a dng"           test -f "$T10/S/ldng/loose.dng"
check "loose.dng is lossy"               is_lossy "$T10/S/ldng/loose.dng"
check "loose raw itself kept"            test -f "$T10/S/ldng/loose.ARW"
check "shadowed raw reported skipped"    grep -q "SKIPPED.*keep.ARW" <<<"$out"
check "shadowed raw not deleted"         test -f "$T10/S/ldng/keep.ARW"
check "pre-existing output untouched"    is_lossy "$T10/S/ldng/keep.dng"
check "stray tif untouched"              test -f "$T10/S/ldng/scan.tif"

echo
echo "================================"
echo "passed: $PASS   failed: $FAIL"
[ "$FAIL" -eq 0 ]
