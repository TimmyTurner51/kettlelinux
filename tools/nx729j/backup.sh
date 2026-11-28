#!/bin/sh
# Read the NX729J's own partition table and boot-critical partitions before installing Kettle.
#
# Read-only: nothing is written to the phone. What it collects is the only copy of the stock
# boot slots and of the Nubia-signed firmware, so copy the output folder somewhere else too.
#
#   LOADER=/path/to/firehose.elf sudo tools/nx729j/backup.sh /path/to/nx729j-backup
#
# Environment:
#   LOADER   the Firehose loader from the stock EDL package (required)
#   EDL      the edl.py command (default "python3 edl/edl.py")
#   SECTORSIZE  the phone's logical sector size (default 4096)
set -eu

out=${1:-}
[ -n "$out" ] || { echo "usage: $0 <output directory>" >&2; exit 2; }
: "${LOADER:?set LOADER to the firehose.elf from the stock EDL package}"
EDL=${EDL:-python3 edl/edl.py}
ss=${SECTORSIZE:-4096}

# the boot chain, plus the partitions Kettle keeps using
PARTS="abl_a abl_b boot_a boot_b vbmeta_a vbmeta_b dtbo_a dtbo_b vendor_boot_a vendor_boot_b persist modem dsp_a"

edl() { $EDL "$@" --loader="$LOADER" --memory=ufs; }

mkdir -p "$out"
[ -e "$out/gpt.txt" ] && { echo "$out already holds a backup; use another directory" >&2; exit 2; }

echo "== the device"
if ! edl printgpt > "$out/gpt.txt" 2>"$out/gpt.err"; then
    echo "EDL did not answer. Is the phone in EDL (both volume keys while plugging in)?" >&2
    sed "s/^/    /" "$out/gpt.err" >&2
    exit 1
fi
grep -E "^(Number|[[:space:]]+[0-9]+)" "$out/gpt.txt" | head -30
echo "    saved to $out/gpt.txt"

echo
echo "== the partition table itself"
# the primary table is the first 34 sectors; the backup sits at the end and is read back by
# restore-stock.sh, so save the primary only
edl rs 0 34 "$out/gpt-primary.bin" --sectorsize="$ss"

echo
echo "== the partitions"
for p in $PARTS; do
    if grep -qw "$p" "$out/gpt.txt"; then
        printf "   %-14s " "$p"
        if edl r "$p" "$out/$p.img" >/dev/null 2>&1; then
            printf "%8s\n" "$(du -h "$out/$p.img" | cut -f1)"
        else
            printf "could not read\n"
            rm -f "$out/$p.img"
        fi
    fi
done

echo
echo "== checksums"
( cd "$out" && sha256sum ./*.img gpt-primary.bin > SHA256SUMS 2>/dev/null ) || true
cat "$out/SHA256SUMS"

echo
echo "Backup written to $out."
echo "Copy that folder somewhere else before you write anything to the phone."
