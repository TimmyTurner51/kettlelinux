#!/usr/bin/env python3
"""Read what Mu captured on the ESP. One bulk read, then everything happens locally.

Mu writes two files at the start of every boot, before anything draws:

  \\kettle\\last-screen.bmp    the framebuffer, i.e. what the user last saw (garble included)
  \\kettle\\last-ramoops.bin   the ramoops DRAM window, i.e. the kernel's own console

Why one bulk read: walking the FAT over EDL opens a session per fragment, and every session
re-uploads the firehose loader -- minutes of work for a few hundred kilobytes. Reading the whole
partition once is a single session and only takes about half a minute. The FAT is then parsed
locally, where a filesystem read is free.

Usage: read-logs.py [--loader PATH] [--keep-image]
"""
import argparse
import os
import struct
import subprocess
import sys
import tempfile

# EDL is the edl.py command line, so a wrapper path or "python3 /path/edl.py" both work.
EDL = os.environ.get('EDL', 'edl.py')
LOADER = os.environ.get('LOADER', '')
PARTITION = 'KETTLE'
LUN = 0

# persistent_ram: struct persistent_ram_buffer { u32 sig; s32 start; s32 size; u8 data[]; }
PR_SIG = 0x43474244           # "DBGC"
PR_HDR = 12

# ramoops layout with record_size=0x10000 and console_size=0x1f0000 in a 2 MiB window.
ZONES = (
    ('dmesg record', 0x000000, 0x010000),
    ('console', 0x010000, 0x1F0000),
)


def log(msg=''):
    print(msg, flush=True)


def run(cmd, timeout):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def read_partition(loader, image_path):
    log('=== reading %s (one session)' % PARTITION)
    cmd = EDL.split() + ['r', PARTITION, image_path,
           '--lun=%d' % LUN, '--memory=ufs', '--loader=' + loader]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    last = ''
    try:
        for line in proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            last = line
            # The loader emits a progress line per 256 sectors. Only surface real messages.
            low = line.lower()
            if 'progress' in low or 'sector 0x' in low:
                continue
            log('   ' + line[-160:])
        proc.wait(timeout=600)
    except subprocess.TimeoutExpired:
        proc.kill()
        log('   read timed out')
        return False

    # This loader returns an unparseable status packet even on success, so judge by the file.
    if not os.path.exists(image_path) or os.path.getsize(image_path) == 0:
        log('   no data returned (last line: %s)' % last)
        return False
    log('   %d bytes' % os.path.getsize(image_path))
    return True


def extract(image_path, names, dest):
    """Mount the captured partition locally and copy the wanted files out of \\kettle."""
    mnt = tempfile.mkdtemp(prefix='kettle-esp-')
    mounted = False
    try:
        r = run(['mount', '-t', 'vfat', '-o', 'loop,ro', image_path, mnt], timeout=60)
        if r.returncode != 0:
            log('   cannot mount the capture: %s' % (r.stderr.strip() or 'mount failed'))
            return {}
        mounted = True

        kettle = os.path.join(mnt, 'kettle')
        if not os.path.isdir(kettle):
            log('   no \\kettle directory in the capture')
            return {}

        log('   contents of \\kettle:')
        for f in sorted(os.listdir(kettle)):
            p = os.path.join(kettle, f)
            if os.path.isfile(p):
                log('     %-28s %10d bytes' % (f, os.path.getsize(p)))

        out = {}
        for name in names:
            src = os.path.join(kettle, name)
            if not os.path.isfile(src):
                continue
            dst = os.path.join(dest, name)
            with open(src, 'rb') as fi, open(dst, 'wb') as fo:
                fo.write(fi.read())
            out[name] = dst
        return out
    finally:
        if mounted:
            run(['umount', mnt], timeout=60)
        os.rmdir(mnt)


def decode_bmp(path, out_png):
    """Convert the captured BMP to PNG using only the standard library."""
    import zlib

    d = open(path, 'rb').read()
    if len(d) < 54 or d[:2] != b'BM':
        return 'not a BMP (first bytes %r)' % d[:4]
    off = struct.unpack('<I', d[10:14])[0]
    w = struct.unpack('<i', d[18:22])[0]
    h = struct.unpack('<i', d[22:26])[0]
    bpp = struct.unpack('<H', d[28:30])[0]
    if bpp != 32:
        return 'unexpected %d bpp' % bpp

    bottom_up = h > 0
    h = abs(h)
    if w <= 0 or h <= 0:
        return 'bad dimensions %dx%d' % (w, h)

    stride = w * 4
    px = d[off:off + stride * h]
    if len(px) < stride * h:
        return 'truncated pixel data (%d of %d)' % (len(px), stride * h)

    rows = []
    for y in range(h):
        src = (h - 1 - y) if bottom_up else y
        row = px[src * stride:(src + 1) * stride]
        rgb = bytearray(w * 3)
        rgb[0::3] = row[2::4]
        rgb[1::3] = row[1::4]
        rgb[2::3] = row[0::4]
        rows.append(bytes(rgb))
    raw = b''.join(b'\x00' + r for r in rows)

    def chunk(tag, data):
        return (struct.pack('>I', len(data)) + tag + data +
                struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = b'\x89PNG\r\n\x1a\n'
    png += chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0))
    png += chunk(b'IDAT', zlib.compress(raw, 6))
    png += chunk(b'IEND', b'')
    open(out_png, 'wb').write(png)
    return None


def ramoops_zone(blob, off, zone_size):
    """Unpack one persistent_ram zone, honouring its ring layout."""
    if off + PR_HDR > len(blob):
        return None, 'zone outside the capture'
    sig, start, size = struct.unpack('<Iii', blob[off:off + PR_HDR])
    if sig != PR_SIG:
        return None, 'no persistent_ram signature (found 0x%08X)' % sig

    data = blob[off + PR_HDR:off + PR_HDR + (zone_size - PR_HDR)]
    if not data:
        return None, 'zone is empty'
    size = max(0, min(size, len(data)))
    if size == 0:
        return None, 'signature present but nothing was written'

    start %= len(data)
    if start + size <= len(data):
        raw = data[start:start + size]
    else:
        raw = data[start:] + data[:(start + size) % len(data)]
    return raw.decode('utf-8', 'replace').lstrip('\x00'), None


def find_zones(blob):
    """Locate every persistent_ram header in the capture.

    Scanning beats assuming offsets: the kernel lays the zones out after each one's 12-byte
    header, may align them, and the sizes in the cmdline then have to agree exactly. If they
    drift, a fixed offset decodes garbage that looks like a decode failure. The signature is
    four specific bytes, so finding it is unambiguous.
    """
    hits = []
    needle = struct.pack('<I', PR_SIG)
    i = blob.find(needle)
    while i >= 0:
        # Sanity: the declared write count must fit in the remaining window.
        if i + PR_HDR <= len(blob):
            sig, start, size = struct.unpack('<Iii', blob[i:i + PR_HDR])
            if 0 <= size <= len(blob) - i - PR_HDR:
                hits.append(i)
        i = blob.find(needle, i + 1)
    return hits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--loader', default=LOADER,
                    help='the Firehose loader (default $LOADER)')
    ap.add_argument('--dest', default=os.getcwd(), help='where to put the files (default .)')
    ap.add_argument('--keep-image', action='store_true')
    args = ap.parse_args()
    if not args.loader:
        ap.error('set LOADER or pass --loader: the firehose.elf from the stock EDL package')

    dest = args.dest
    image = os.path.join(tempfile.mkdtemp(), 'esp-capture.bin')

    try:
        ok = read_partition(args.loader, image)
    except Exception as e:
        log('   read failed: %s' % e)
        ok = False
    if not ok:
        log('')
        log('   The phone needs to be in EDL. If it was just reset, give it a moment,')
        log('   then check that EDL answers before retrying.')
        return 1

    files = extract(image, ['last-boot.txt', 'last-screen.bmp', 'last-ramoops.bin',
                            'last-boot.log'], dest)
    if not files:
        log('')
        log('   No capture files at all. Mu writes last-boot.txt on EVERY boot, so')
        log('   its absence means Mu has not run since the flash -- not that a capture')
        log('   failed. Boot the device once and re-read.')
        return 1

    if 'last-boot.txt' in files:
        log('')
        log('=== last-boot.txt')
        raw = open(files['last-boot.txt'], 'rb').read()
        log('   ' + raw.decode('utf-8', 'replace').strip())

    # last-boot.log is the ONLY signal here that lives in flash rather than DRAM. The initramfs
    # premount hook writes it, so once it exists it stays until the ESP is rewritten. Everything
    # else in this report can be erased by a cold power cycle: the framebuffer and the ramoops
    # window are both DRAM, and a battery pull zeroes them. So judge "did the kernel get this far"
    # by this file, never by an empty ramoops window.
    log('')
    log('=== last-boot.log  (flash-persistent: the reliable progress marker)')
    if 'last-boot.log' in files:
        raw = open(files['last-boot.log'], 'rb').read()
        lines = [l for l in raw.decode('utf-8', 'replace').splitlines() if l.strip()]
        log('   PRESENT, %d line(s) -- the initramfs premount hook RAN.' % len(lines))
        for l in lines[-20:]:
            log('   | ' + l[:200])
    else:
        log('   ABSENT -- the kernel has NOT reached the initramfs premount hook since')
        log('   this ESP was written. It is written there, so this is a real negative.')


    status = 0
    if 'last-screen.bmp' in files:
        log('')
        log('=== last-screen.bmp')
        png = os.path.join(dest, 'last-screen.png')
        e = decode_bmp(files['last-screen.bmp'], png)
        if e:
            log('   decode failed: %s' % e)
            status = 1
        else:
            log('   written as %s' % png)

    if 'last-ramoops.bin' in files:
        blob = open(files['last-ramoops.bin'], 'rb').read()
        log('')
        log('=== last-ramoops.bin (%d bytes)' % len(blob))

        zones = find_zones(blob)
        if not zones:
            nonnull = sum(1 for b in blob if b)
            log('   No persistent_ram zone found. Non-zero bytes: %d of %d.'
                % (nonnull, len(blob)))
            log('')
            log('   CAUTION: this window is DRAM. A cold power cycle zeroes it, so an')
            log('   empty window is NOT proof that ramoops failed to register or that the')
            log('   kernel died early. Only trust it when the previous boot ended in a')
            log('   WARM reset (a kernel panic with panic=10, or a watchdog bite).')
            log('   For "how far did the kernel get", use last-boot.log above instead.')
        else:
            log('   %d zone(s) at %s' % (
                len(zones), ', '.join('0x%X' % z for z in zones)))
            span = (zones[1] - zones[0]) if len(zones) > 1 else (len(blob) - zones[0])
            for n, off in enumerate(zones):
                size = (zones[n + 1] - off) if n + 1 < len(zones) else (len(blob) - off)
                text, e = ramoops_zone(blob, off, size)
                log('')
                log('   --- zone %d at 0x%X (span 0x%X) ---' % (n, off, size))
                if e:
                    log('   %s' % e)
                    continue
                lines = [l for l in text.splitlines() if l.strip()]
                log('   %d line(s); last 50:' % len(lines))
                for l in lines[-50:]:
                    log('   | ' + l[:200])

    if not args.keep_image and os.path.exists(image):
        os.remove(image)
    return status


if __name__ == '__main__':
    sys.exit(main())
