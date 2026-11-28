#!/bin/sh
# Put a stock NX729J back the way backup.sh found it. Reserved for undoing an install.
#
#   LOADER=... sudo tools/nx729j/restore-stock.sh /path/to/nx729j-backup          # dry run
#   LOADER=... sudo tools/nx729j/restore-stock.sh /path/to/nx729j-backup --write  # do it
#
# It writes the boot chain and the stock partition table, which between them take the phone off
# Kettle: boot_a holds Android's kernel again and the layout is the stock one. It does NOT
# restore Android's system and data partitions (super, userdata): those are not in the backup,
# because they are gigabytes. Flash the stock EDL package for a complete Android.
set -eu

dir=${1:-}
write=0
for a in "$@"; do
    case "$a" in
        --write) write=1 ;;
        --dry-run) write=0 ;;
    esac
done
[ -n "$dir" ] && [ -d "$dir" ] || { echo "usage: $0 <backup directory> [--write]" >&2; exit 2; }
: "${LOADER:?set LOADER to the firehose.elf from the stock EDL package}"
EDL=${EDL:-python3 edl/edl.py}
ss=${SECTORSIZE:-4096}
edl() { $EDL "$@" --loader="$LOADER" --memory=ufs; }

# the boot chain first: without it the phone has no kernel, with the stock table it is Android
ORDER="abl_a abl_b boot_a boot_b vbmeta_a vbmeta_b dtbo_a dtbo_b vendor_boot_a vendor_boot_b"

echo "backup: $dir"
missing=0
for p in $ORDER; do
    if [ -f "$dir/$p.img" ]; then
        echo "  would write $p  ($(du -h "$dir/$p.img" | cut -f1))"
    else
        echo "  $p is not in the backup: skipped"
        missing=$((missing + 1))
    fi
done
[ -f "$dir/gpt-primary.bin" ] || { echo "no gpt-primary.bin in the backup" >&2; exit 2; }

if [ "$write" -eq 0 ]; then
    echo
    echo "dry run: nothing was written. Add --write to restore."
    exit 0
fi

echo
echo "restoring"
for p in $ORDER; do
    [ -f "$dir/$p.img" ] || continue
    echo "  $p"
    edl w "$p" "$dir/$p.img" >/dev/null
    edl r "$p" "/tmp/$p.check" >/dev/null
    cmp "$dir/$p.img" "/tmp/$p.check" || { echo "$p did not read back identical; stopping" >&2; exit 1; }
    rm -f "/tmp/$p.check"
done

echo "  the partition table"
edl ws 0 "$dir/gpt-primary.bin" --sectorsize="$ss"
edl rs 0 34 /tmp/gpt.check --sectorsize="$ss"
cmp "$dir/gpt-primary.bin" /tmp/gpt.check || { echo "the table did not read back identical" >&2; exit 1; }
rm -f /tmp/gpt.check

echo
echo "Done. Android's own partitions were not touched: flash the stock EDL package to get Android back."
