#!/usr/bin/env bash
# Copy Nubia's GPU and video firmware (zap shader, SQE microcode, Iris) and the ADSP images out of
# the stock EDL package into this directory as nubia-*, the local sources the PKGBUILD names. Run
# once before building the package.
#
# Usage: packages/kettle-firmware-nx729j/extract-stock.sh <stock EDL dir with super.img and modem.img>
# Needs simg2img, lpunpack, debugfs and mtools, and about 13 GB free under $TMPDIR for the raw
# super image, which is deleted afterwards.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
stock="${1:?usage: $0 <stock EDL dir with super.img and modem.img>}"
[ -f "$stock/super.img" ] || { echo "no super.img in $stock" >&2; exit 1; }
[ -f "$stock/modem.img" ] || { echo "no modem.img in $stock" >&2; exit 1; }
for t in simg2img lpunpack debugfs mdir mcopy; do
  command -v $t >/dev/null || { echo "missing $t" >&2; exit 1; }
done
work="$(mktemp -d "${TMPDIR:-/var/tmp}/nx729j-stock.XXXXXX")"
trap 'rm -rf "$work"' EXIT

# lpunpack only reads raw images
simg2img "$stock/super.img" "$work/super.raw"
lpunpack -p vendor_a "$work/super.raw" "$work" >/dev/null
rm -f "$work/super.raw"
[ -s "$work/vendor_a.img" ] || { echo "no vendor_a in super.img" >&2; exit 1; }
debugfs -R "dump /firmware/a740_zap.mbn $here/nubia-a740_zap.mbn" "$work/vendor_a.img" 2>/dev/null
debugfs -R "dump /firmware/a740_sqe.fw $here/nubia-a740_sqe.fw" "$work/vendor_a.img" 2>/dev/null
debugfs -R "dump /firmware/vpu30_4v.mbn $here/nubia-vpu30_4v.mbn" "$work/vendor_a.img" 2>/dev/null

# The ADSP (charger, battery and audio firmware), split .mdt images from the modem partition's
# FAT: one tar, made reproducibly so the PKGBUILD can pin it
mkdir "$work/adsp"
for f in $(mdir -b -i "$stock/modem.img" ::/image | sed 's#.*/##' | grep -E '^adsp(_dtb)?\.(mdt|b[0-9]{2})$'); do
  mcopy -n -i "$stock/modem.img" "::/image/$f" "$work/adsp/$f"
done
chmod 755 "$work/adsp"; chmod 644 "$work"/adsp/*
tar -C "$work" --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner --format=gnu \
  -cf "$here/nubia-adsp.tar" adsp

# the PKGBUILD pins these; a different stock build fails here rather than in makepkg
(cd "$here" && sha256sum -c <<'EOF'
b6b0baa2992c4fc280ae7bff0b0f436289f4a93bd348b0161eac1243324e2873  nubia-a740_zap.mbn
2b49a17244c0527a2d9728af2e255d4b26d18111bb595f010f167823ce5c5c1f  nubia-a740_sqe.fw
8a504b69864e3d9b95fa4a0c4dbffa309fbb181ed961259876de66a93ca8d7ea  nubia-vpu30_4v.mbn
ec1501258d895eca9f7961b6921ad64e941263b26a4ba94c53300f04f4da3866  nubia-adsp.tar
EOF
)
